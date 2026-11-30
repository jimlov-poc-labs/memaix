# SPDX-License-Identifier: AGPL-3.0-or-later
"""WebDAV FilesBackend — Nextcloud (or any WebDAV server) file storage,
behind the connector framework (FEATURE-NEXTCLOUD-BACKEND.md §4).

An *additional* files source, not a replacement for the local vault
(tools/files.py) — see connectors/registry.py's RESOURCE_KEYS note. Exposed
via the nc_files_* MCP tools, never the existing files_* ones.

Listing/search use PROPFIND + local filtering (the same "fetch, then filter
in Python" shape connectors/adapters/contacts_carddav.py uses) rather than
a server-side search REPORT — simple and testable without a real Nextcloud
in CI. Every path is validated with paths.validate_relative_path before it
reaches an HTTP call — traversal ("../") is rejected the same way it would
be for the local vault.
"""

from __future__ import annotations

import time
from datetime import date, timedelta
from urllib.parse import quote, unquote, urlsplit

import defusedxml.ElementTree as ET

from ...paths import validate_relative_path

# Search skips any file above this size — avoids downloading huge binaries
# just to grep them (FEATURE-NEXTCLOUD-BACKEND.md §4 acceptance criteria).
SEARCH_MAX_BYTES = 200_000


MAX_DOWNLOAD_BYTES = 50 * 1024 * 1024

# MKCOL on a folder another request is creating right now answers 423 Locked on
# Nextcloud; retry briefly (the next MKCOL then reports 405 = exists).
_MKCOL_ATTEMPTS = 5
_sleep = time.sleep


class FileTooLarge(ValueError):
    """Download exceeds MAX_DOWNLOAD_BYTES."""


class FileExists(Exception):
    """put_stream refused to overwrite an existing file."""


# Longer than the 15 s default: a 10 MB upload over a slow link legitimately
# takes a while. (connect, read) as requests expects.
PUT_STREAM_TIMEOUT = (10, 120)


MAX_PATH_CHARS = 1024


def _safe_rel(path: str, *, allow_root: bool = False) -> str:
    """Validate a WebDAV path and return it percent-encoded for the URL.

    Only a listing may address the collection root (allow_root); read/write
    of "" or "/" is refused. Backslash, control characters, NUL, empty,
    "." and ".." segments and over-long paths are refused. Every other
    character -- including literal %, ? and # -- is legitimate in a file name
    and is encoded (quote), so a client-sent "%2e%2e" becomes the literal
    name "%252e%252e" and can never act as traversal.
    """
    if not isinstance(path, str):
        raise ValueError("path must be a string")
    if len(path) > MAX_PATH_CHARS:
        raise ValueError("path too long")
    p = (path or "/").strip("/")
    if not p:
        if allow_root:
            return ""
        raise ValueError("path cannot be empty")
    validate_relative_path(p)
    if "\\" in p or any(ord(c) < 32 or ord(c) == 127 for c in p):
        raise ValueError(f"path contains forbidden characters: {path!r}")
    if any(seg in ("", ".", "..") for seg in p.split("/")):
        raise ValueError(f"invalid path segment: {path!r}")
    return quote(p, safe="/")


class WebDavFilesAdapter:
    """Implements connectors.base.FilesBackend against a WebDAV collection."""

    def __init__(self, base_url: str, username: str, password: str, *, _http=None) -> None:
        self._base_url = base_url.rstrip("/") + "/"
        self._username = username
        self._password = password
        self._http = _http  # injected for tests: object with .request(method, url, **kw)

    def _request(self, method: str, path: str = "", **kwargs):
        url = self._base_url + path if path else self._base_url
        if self._http is not None:
            return self._http.request(method, url, **kwargs)
        import requests

        kwargs.setdefault("timeout", 15)
        return requests.request(method, url, auth=(self._username, self._password), **kwargs)

    def list_files(self, path: str = "/") -> list[dict]:
        rel = _safe_rel(path, allow_root=True)
        body = (
            '<?xml version="1.0"?><d:propfind xmlns:d="DAV:">'
            "<d:prop><d:resourcetype/><d:getcontentlength/></d:prop></d:propfind>"
        )
        resp = self._request("PROPFIND", rel, headers={"Depth": "1", "Content-Type": "application/xml"}, data=body)
        resp.raise_for_status()
        root = ET.fromstring(resp.text)

        parsed = []
        for response in root:
            if not response.tag.endswith("response"):
                continue
            href_el = next((e for e in response.iter() if e.tag.endswith("href")), None)
            if href_el is None or not href_el.text:
                continue
            href = unquote(href_el.text.rstrip("/"))
            is_dir = any(e.tag.endswith("collection") for e in response.iter())
            size_el = next((e for e in response.iter() if e.tag.endswith("getcontentlength")), None)
            size = int(size_el.text) if size_el is not None and size_el.text else None
            parsed.append((href, is_dir, size))

        if not parsed:
            return []
        # Depth:1 always returns the collection itself plus its direct
        # children; the collection is the shortest href (fewest segments).
        self_href = min(parsed, key=lambda t: t[0].count("/"))[0]
        entries = [
            {"name": href.rsplit("/", 1)[-1], "type": "dir" if is_dir else "file", "size": None if is_dir else size}
            for href, is_dir, size in parsed
            if href != self_href
        ]
        return sorted(entries, key=lambda e: (e["type"] == "file", e["name"]))

    def read_file(self, path: str) -> str:
        rel = _safe_rel(path)
        resp = self._request("GET", rel)
        resp.raise_for_status()
        return resp.text

    def read_binary(self, path: str, max_bytes: int | None = None) -> bytes:
        """Raw bytes of a file — read_file's text decode would corrupt
        non-text downloads. max_bytes (default MAX_DOWNLOAD_BYTES) is checked
        against Content-Length before the body is read and again while
        streaming, so an oversized file is refused without being downloaded."""
        cap = MAX_DOWNLOAD_BYTES if max_bytes is None else min(max_bytes, MAX_DOWNLOAD_BYTES)
        rel = _safe_rel(path)
        resp = self._request("GET", rel, stream=True)
        try:
            resp.raise_for_status()
            declared = resp.headers.get("Content-Length")
            if declared and declared.isdigit() and int(declared) > cap:
                raise FileTooLarge(rel)
            data = b"".join(self._chunks(resp, cap))
        finally:
            resp.close()
        return data

    @staticmethod
    def _chunks(resp, cap: int = MAX_DOWNLOAD_BYTES):
        total = 0
        for chunk in resp.iter_content(65536):
            total += len(chunk)
            if total > cap:
                raise FileTooLarge("download")
            yield chunk

    def _mkcol(self, rel: str, **extra) -> None:
        for attempt in range(_MKCOL_ATTEMPTS):
            resp = self._request("MKCOL", rel, **extra)
            if resp.status_code == 423 and attempt < _MKCOL_ATTEMPTS - 1:
                _sleep(0.05 * 2**attempt)
                continue
            if resp.status_code != 405:  # 405 = the collection already exists
                resp.raise_for_status()
            return

    def _ensure_parents(self, rel: str, *, timeout=None) -> None:
        """Create missing parent collections of *rel* with MKCOL."""
        parts = rel.split("/")
        extra = {"timeout": timeout} if timeout is not None else {}
        for i in range(1, len(parts)):
            self._mkcol("/".join(parts[:i]), **extra)

    def _put(self, rel: str, data: bytes, path: str, create_only: bool) -> str:
        """PUT first; only when the parent folder is missing (409/404) create the
        folders and retry once, so a write into an existing folder is one request."""

        def attempt():
            if create_only:
                return self._request("PUT", rel, data=data, headers={"If-None-Match": "*"})
            return self._request("PUT", rel, data=data)

        resp = attempt()
        if resp.status_code in (404, 409) and "/" in rel:
            self._ensure_parents(rel)
            resp = attempt()
        if create_only and resp.status_code == 412:
            raise FileExists(rel)
        if resp.status_code in (404, 409):
            # No server URL or account name: the message reaches the client and the audit log.
            raise ValueError(f"cannot write {path}: a parent folder is missing or a file is in the way")
        resp.raise_for_status()
        return f"ok: {path}"

    def write_file(self, path: str, content: str, *, create_only: bool = False) -> str:
        """Write text. Missing parent folders are created. With create_only the
        PUT carries If-None-Match: * and an existing file raises FileExists."""
        return self._put(_safe_rel(path), content.encode("utf-8"), path, create_only)

    def write_binary(self, path: str, data: bytes, *, create_only: bool = False) -> str:
        """Same as write_file but for raw bytes (e.g. a generated .odt or a PDF) —
        write_file's `content: str` would corrupt non-text data by forcing
        a UTF-8 encode. docgen overwrites on purpose (default); nc_files_write_binary
        passes create_only=True."""
        return self._put(_safe_rel(path), data, path, create_only)

    def put_stream(self, path: str, fileobj, size: int) -> str:
        """Create a new file from a seekable binary file object, never
        overwriting: missing parent folders are created with MKCOL and the PUT
        carries ``If-None-Match: *``, so an existing file makes the server answer
        412 and this raises FileExists. The body is streamed from *fileobj* with
        an explicit Content-Length (not chunked), never loaded into memory.
        write_binary stays as it was (docgen overwrites on purpose)."""
        rel = _safe_rel(path)
        if not isinstance(size, int) or size < 0:
            raise ValueError("size must be a non-negative integer")
        self._ensure_parents(rel, timeout=PUT_STREAM_TIMEOUT)
        fileobj.seek(0)
        resp = self._request(
            "PUT",
            rel,
            data=fileobj,
            headers={"If-None-Match": "*", "Content-Length": str(size)},
            timeout=PUT_STREAM_TIMEOUT,
        )
        if resp.status_code == 412:
            raise FileExists(rel)
        resp.raise_for_status()
        return f"ok: {path}"

    def _ocs_context(self) -> tuple[str, str]:
        """(OCS shares endpoint, folder prefix inside the user's Nextcloud root).

        The WebDAV base URL is https://host[/sub]/remote.php/dav/files/<user>[/<folder>]/ —
        the share API lives at the same origin and addresses paths relative to
        the user's root, so any configured <folder> must be prepended."""
        parts = urlsplit(self._base_url)
        marker = "/remote.php/dav/files/"
        if marker not in parts.path:
            raise ValueError("share links need a Nextcloud WebDAV URL (…/remote.php/dav/files/<user>/)")
        head, tail = parts.path.split(marker, 1)
        folder = unquote(tail.strip("/").split("/", 1)[1]) if "/" in tail.strip("/") else ""
        endpoint = f"{parts.scheme}://{parts.netloc}{head}/ocs/v2.php/apps/files_sharing/api/v1/shares"
        return endpoint, folder

    def create_share_link(self, path: str, *, expire_days: int, password: str | None = None) -> dict:
        """Create a public, READ-ONLY link share (OCS shareType=3, permissions=1).
        The permission bits are fixed here on purpose — callers cannot ask for
        edit/upload. Returns {url, token, expires}."""
        _safe_rel(path)  # same traversal/forbidden-character rules as every other call
        if not isinstance(expire_days, int) or not 1 <= expire_days <= 365:
            raise ValueError("expire_days must be between 1 and 365")
        endpoint, folder = self._ocs_context()
        full = "/" + "/".join(x for x in (folder, path.strip("/")) if x)
        expires = (date.today() + timedelta(days=expire_days)).isoformat()
        data = {"path": full, "shareType": 3, "permissions": 1, "expireDate": expires}
        if password:
            data["password"] = password
        headers = {"OCS-APIRequest": "true", "Accept": "application/json"}
        if self._http is not None:
            resp = self._http.request("POST", endpoint, data=data, headers=headers)
        else:
            import requests

            resp = requests.post(endpoint, data=data, headers=headers, auth=(self._username, self._password), timeout=15)
        if resp.status_code == 404:
            raise ValueError(f"not found: {path}")
        resp.raise_for_status()
        meta = resp.json().get("ocs", {}).get("meta", {})
        if meta.get("statuscode") not in (100, 200):
            raise ValueError(f"share refused by Nextcloud: {meta.get('message') or 'unknown error'}")
        out = resp.json()["ocs"]["data"]
        return {"url": out["url"], "token": out.get("token"), "expires": expires}

    def _walk(self, path: str):
        try:
            entries = self.list_files(path)
        except Exception:
            return  # one unreadable/invalid directory never kills the search
        for entry in entries:
            child = f"{path.rstrip('/')}/{entry['name']}" if path not in ("", "/") else f"/{entry['name']}"
            if entry["type"] == "dir":
                yield from self._walk(child)
            else:
                yield {"path": child, "size": entry["size"]}

    def search_files(self, query: str, path: str = "/") -> list[dict]:
        _safe_rel(path, allow_root=True)  # bad start path fails loudly
        lq = query.lower()
        results = []
        for entry in self._walk(path):
            if entry["size"] is not None and entry["size"] > SEARCH_MAX_BYTES:
                continue
            try:
                text = self.read_file(entry["path"])
            except Exception:
                continue
            hits = [
                {"line": i + 1, "text": line}
                for i, line in enumerate(text.splitlines())
                if lq in line.lower()
            ]
            if hits:
                results.append({"path": entry["path"], "matches": hits})
        return results
