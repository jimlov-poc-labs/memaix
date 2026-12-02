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

import re
import time
import unicodedata
from dataclasses import dataclass
from datetime import date, timedelta, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import quote, quote_from_bytes, unquote, unquote_to_bytes, urlsplit

import defusedxml.ElementTree as ET

from ... import vault_fs
from ...paths import validate_relative_path

# Search skips any file above this size — avoids downloading huge binaries
# just to grep them (FEATURE-NEXTCLOUD-BACKEND.md §4 acceptance criteria).
SEARCH_MAX_BYTES = 200_000


MAX_DOWNLOAD_BYTES = 50 * 1024 * 1024
# nc_files_read refuses anything larger (binary content goes through nc_files_read_binary);
# a text write is capped like the vault's files_write (vault_fs.MAX_WRITE_BYTES), counted in bytes.
MAX_TEXT_READ_BYTES = 5 * 1024 * 1024
MAX_TEXT_WRITE_BYTES = vault_fs.MAX_WRITE_BYTES

# files_search caps: a search walks one folder per PROPFIND and reads one file per GET, so a big tree must
# be refused (never a silent partial result). Reads stay sequential on purpose: they are the rate limit.
SEARCH_MAX_FOLDERS = 200
SEARCH_MAX_FILES = 500
SEARCH_MAX_SECONDS = 30.0
MAX_QUERY_CHARS = 200
_MSG_TOO_LARGE = "too_large: narrow the path"

# (connect, read) seconds. Every request carries one; a PUT body gets longer to be sent.
DEFAULT_TIMEOUT = (10, 15)
WRITE_TIMEOUT = (10, 120)
# Idempotent calls (GET/PROPFIND) are retried this many times in total, with exponential backoff.
RETRY_ATTEMPTS = 3
_RETRY_BASE_DELAY = 0.2
_RETRY_STATUS = frozenset({429, 502, 503, 504})
_IDEMPOTENT = frozenset({"GET", "PROPFIND", "HEAD"})
_MSG_NOT_FOUND = "not found"
_MSG_STORAGE = "storage request failed"
_MSG_SHARE_UNREADABLE = "unreadable share response"
_MSG_DEST_FOLDERS = "cannot create the destination folders"
# Server-supplied metadata is untrusted data: bounded and printable-ASCII only (an ETag is sent back
# in a header, so a CR/LF in it would be header injection).
MAX_ETAG_CHARS = 128
_ETAG_RE = re.compile(r'(?:W/)?"?[\x21\x23-\x7e]{1,%d}"?' % MAX_ETAG_CHARS, re.ASCII)
_PROPS_BODY = (
    '<?xml version="1.0"?><d:propfind xmlns:d="DAV:" xmlns:oc="http://owncloud.org/ns"><d:prop>'
    "<d:resourcetype/><d:getcontentlength/><d:getetag/><d:getlastmodified/><oc:fileid/></d:prop></d:propfind>"
)

_QUOTA_BODY = (
    '<?xml version="1.0"?><d:propfind xmlns:d="DAV:"><d:prop><d:quota-used-bytes/><d:quota-available-bytes/></d:prop></d:propfind>'
)
_PROBE_TOKEN_RE = re.compile(r"[0-9a-f]{32}", re.ASCII)

# MKCOL on a folder another request is creating right now answers 423 Locked on
# Nextcloud; retry briefly (the next MKCOL then reports 405 = exists).
_MKCOL_ATTEMPTS = 5
_PREPARED_MAX = 1000  # bound on the remembered "trash folders already created" hints
_sleep = time.sleep


class FileTooLarge(ValueError):
    """Download exceeds MAX_DOWNLOAD_BYTES (or the cap the caller passed)."""


class FileExists(Exception):
    """put_stream refused to overwrite an existing file."""


class PreconditionFailed(Exception):
    """A PUT with If-Match was answered 412: the file changed since the caller read it (a definite answer,
    nothing was written)."""


# --- Trash (FEATURE-NEXTCLOUD-BACKEND.md "Flytt, radering och soptunna") ----
# ".trash" at the root of the project's Nextcloud folder is reserved: only the
# private trash_* adapter methods below may address it. Every public method
# funnels its path through _safe_rel, which refuses it, so no tool (read, write,
# search, share, move, delete, upload, report) can reach or write into it.
TRASH_DIR = ".trash"
PROBE_FILE = f"{TRASH_DIR}/_probe/health.txt"  # the only path the health probe ever writes

# Hard caps: a runaway tree must fail closed, never be walked without limit.
MAX_TREE_ENTRIES = 10_000
MAX_TREE_DEPTH = 64

_SHARE_ID_RE = re.compile(r"\d{1,20}")
# A Nextcloud user id as the provisioning and the share accept it (ASCII letters, digits and . _ @ -, never a leading dot or dash).
_SHARE_USER_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._@-]{0,63}", re.ASCII)
SHARE_PERMISSIONS = frozenset({1, 15, 31})  # the role bitmasks of nextcloud_folder.ROLE_PERMISSIONS and nothing else
SHARE_KINDS = {"0": "user", "1": "group", "3": "public", "4": "email"}  # anything else (federated, circle, ...) = "other"
_MOVE_ATTEMPTS = 5
_MSG_UNREADABLE_STORAGE = "unreadable storage response"
_MSG_UNREADABLE_SHARES = "unreadable share listing"
# (connect, read): moving a big folder can take far longer than the 15 s default.
# MOVE only; every other request keeps the default.
MOVE_TIMEOUT = (10, 120)


def _nfc(text: str) -> str:
    return unicodedata.normalize("NFC", text)


class AdapterError(Exception):
    """Fixed-message backend error. Never carries a server URL, account name,
    path or file content (the text reaches the client and the audit log)."""


class AuthRefused(AdapterError):
    """The server answered 401/403. Callers that poll in the background stop at once: a repeated wrong login
    trips Nextcloud's brute-force protection. *status* tells them apart: 401 is a refused login; 403 on one file
    can be a virus scanner or a file lock, on a folder or the root it is a refusal of the account."""

    def __init__(self, message: str, status: int = 401) -> None:
        super().__init__(message)
        self.status = status


class ServerError(AdapterError):
    """The storage answered with a 5xx that is not a transport error (500, 501, ...): a fault of the storage, which
    the write breaker counts. 423 and 413 are not this: they are about the request."""


class TransportError(AdapterError):
    """The storage did not answer (timeout, connection error, unusable URL). A
    request that ended like this may or may not have been carried out."""


class Unreachable(TransportError):
    """The connection to the storage never came through (nothing was sent, so nothing was carried out)."""


class NotFound(AdapterError):
    """The source does not exist."""


class TargetExists(AdapterError):
    """The destination already exists (a MOVE never overwrites)."""


class Redirected(AdapterError):
    """The storage answered a request with a redirect (never followed for a DELETE): nothing was done."""


class TreeTooLarge(AdapterError):
    """A folder holds more entries than MAX_TREE_ENTRIES (or is too deep)."""


class NotText(AdapterError):
    """The file is not valid UTF-8 text (read it with nc_files_read_binary)."""


class SearchTooLarge(AdapterError):
    """A search would walk more folders/files/time than the caps allow."""


class ReservedPath(ValueError):
    """The path addresses the reserved .trash area."""


# Error types that show a request had already gone out (or an answer had started) when the connection failed.
_SENT_NAMES = frozenset({
    "ProtocolError", "RemoteDisconnected", "ReadTimeout", "ReadTimeoutError", "ConnectionResetError", "ConnectionAbortedError",
    "BrokenPipeError", "ChunkedEncodingError", "IncompleteRead", "ResponseError", "TimeoutError",
})
_CHAIN_DEPTH = 8


def _linked_errors(exc: BaseException):
    """The errors an error wraps: its arguments, its `reason` (urllib3's MaxRetryError), its cause and its context."""
    yield from (a for a in exc.args if isinstance(a, BaseException))
    for link in (getattr(exc, "reason", None), exc.__cause__, exc.__context__):
        if isinstance(link, BaseException):
            yield link


def _chain_has(exc: BaseException, test) -> bool:
    """True when the error, or one it wraps, satisfies `test`."""
    todo, seen = [exc], 0
    while todo and seen < _CHAIN_DEPTH * 4:
        current = todo.pop()
        seen += 1
        if test(current):
            return True
        todo.extend(_linked_errors(current))
    return False


def _shows_sent(exc: BaseException) -> bool:
    """True when the error, or one it wraps, says the request may have been sent."""
    return _chain_has(exc, lambda err: type(err).__name__ in _SENT_NAMES)


def _shows_never_connected(exc: BaseException) -> bool:
    """True when urllib3 itself says no connection came up: a refused connection, an unresolvable
    host or a connect timeout (NewConnectionError and its NameResolutionError, ConnectTimeoutError)."""
    from urllib3.exceptions import ConnectTimeoutError, NewConnectionError

    return _chain_has(exc, lambda err: isinstance(err, (NewConnectionError, ConnectTimeoutError)))


def never_sent(exc: BaseException) -> bool:
    """True ONLY when the failure positively happened while connecting, before any request left: a connect
    timeout, a refused connection, or a requests ConnectionError whose urllib3 cause is NewConnectionError /
    ConnectTimeoutError (and shows no request in flight). Everything else (a read timeout, a TLS error that may
    come after the request went out, a proxy error, a reset, a plain ConnectionError without that cause) may have
    been carried out by the server and is NOT never_sent: the safe direction is "it may have happened"."""
    import requests

    if isinstance(exc, (requests.ConnectTimeout, ConnectionRefusedError)):
        return True
    if isinstance(exc, requests.ConnectionError):
        return _shows_never_connected(exc) and not _shows_sent(exc)
    return False


def is_trash_name(component: str) -> bool:
    """True if one path component names the reserved trash folder (exactly the
    normalised name ".trash"; "trash", ".trashbin", "my.trash" are fine), however it
    is spelled (case, unicode compatibility forms, zero-width characters,
    trailing dots/spaces, NTFS stream suffix) -- same folding as vault_fs."""
    return vault_fs._fold(component.strip()) == TRASH_DIR


# Longer than the 15 s default: a 10 MB upload over a slow link legitimately
# takes a while. (connect, read) as requests expects.
PUT_STREAM_TIMEOUT = (10, 120)
MAX_STREAM_BYTES = 10 * 1024 * 1024  # put_stream cap, the same as the web upload's MAX_UPLOAD_BYTES


MAX_PATH_CHARS = 1024
# The only path purge_trash deletes: ".trash/<UTC stamp>-<16 hex>" (the entry folder the server built in
# nc_files_delete). [0-9], not \d: unicode digits must not match.
# \d with re.ASCII is [0-9]: unicode digits must not match.
_MSG_INVALID_TRASH_PATH = "invalid trash path"
_PURGE_PATH_RE = re.compile(r"\.trash/\d{8}T\d{6}Z-[0-9a-f]{16}", re.ASCII)


def _safe_rel(path: str, *, allow_root: bool = False, allow_trash: bool = False) -> str:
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
    if not allow_trash and any(is_trash_name(seg) for seg in p.split("/")):
        raise ReservedPath("reserved path")
    return quote(p, safe="/")


def clean_path(path: str, *, allow_root: bool = False) -> str:
    """Validated, normalised relative path ("a/b/c", no leading/trailing
    slash, not percent-encoded) for the move/delete/trash tools. Errors carry
    a fixed message only -- never the offending path."""
    try:
        return unquote(_safe_rel(path, allow_root=allow_root))
    except ReservedPath:
        raise ValueError("reserved path: the trash area is not accessible") from None
    except ValueError:
        raise ValueError("invalid path") from None


_URL_RE = re.compile(r"(?P<head>[A-Za-z][A-Za-z0-9+.\-]*://[^/]*)(?P<path>/.*)?", re.DOTALL)


def _normalise_base(base_url: str) -> str:
    """The base URL with its path percent-encoded exactly once. A hand-written
    base with spaces, dashes, a-ring/umlauts or '#' ("…/files/u/Memaix – proj/") and
    an already encoded one ("…/Memaix%20%E2%80%93%20proj/") end up identical, so
    every URL and the MOVE Destination header built from it is plain ASCII (requests
    refuses a non-latin-1 header and cuts a URL at a literal '#'). A literal '%XX' in
    a folder name is read as already encoded."""
    m = _URL_RE.fullmatch(base_url.strip())
    if m is None:
        return base_url.rstrip("/") + "/"
    path = quote_from_bytes(unquote_to_bytes(m["path"] or "/"), safe="/:@!$&'()*+,;=~")  # RFC 3986 sub-delims stay as they are
    return m["head"] + path.rstrip("/") + "/"


def _check_tree_limits(listed: int, depth: int, max_folders: int | None) -> None:
    """The per-folder guards of iter_tree: the folder-count cap, then the depth cap."""
    if max_folders is not None and listed > max_folders:
        raise TreeTooLarge("too many folders")
    if depth > MAX_TREE_DEPTH:
        raise TreeTooLarge("folder tree too deep")


def _tree_entry(path: str, is_dir: bool, size: int | None) -> dict:
    return {"path": path, "type": "dir" if is_dir else "file", "size": None if is_dir else size}


def encode_text(content: str) -> bytes:
    """*content* as UTF-8 bytes, refused (fail closed) when it is not a string, cannot be encoded or is
    larger than MAX_TEXT_WRITE_BYTES. The size is the encoded one: characters are not bytes."""
    if not isinstance(content, str):
        raise ValueError("content must be a string")
    try:
        data = content.encode("utf-8")
    except UnicodeEncodeError:
        raise ValueError("content is not valid text") from None
    if len(data) > MAX_TEXT_WRITE_BYTES:
        raise ValueError(f"content exceeds {MAX_TEXT_WRITE_BYTES} bytes")
    return data


def clean_etag(value: object) -> str | None:
    """An ETag as the server sent it (quotes kept: it goes back verbatim in If-None-Match), or None
    when it is missing, over-long or holds anything but printable ASCII."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if len(text) > MAX_ETAG_CHARS + 4 or not _ETAG_RE.fullmatch(text):
        return None
    return text


def clean_if_match(value: object) -> str | None:
    """An If-Match value: ONE clean ETag. A comma (a list) or a star (a wildcard) anywhere refuses it."""
    text = clean_etag(value)
    return None if text is None or "," in text or "*" in text else text


def _clean_modified(value: object) -> str | None:
    """getlastmodified (RFC 1123) as an ISO-8601 UTC string; None when it does not parse."""
    if not isinstance(value, str) or len(value) > 64:
        return None
    try:
        parsed = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc).isoformat()


def _clean_fileid(value: object) -> str | None:
    return value if isinstance(value, str) and value.isascii() and value.isdigit() and len(value) <= 20 else None


def _clean_quota(value: object) -> int | None:
    return int(value) if isinstance(value, str) and value.isascii() and value.isdigit() and len(value) <= 18 else None


def _prop_text(response, name: str) -> str | None:
    el = next((e for e in response.iter() if e.tag.rsplit("}", 1)[-1] == name), None)
    return el.text.strip() if el is not None and el.text else None


@dataclass(frozen=True)
class _MetaRow:
    """One PROPFIND answer with the properties the file store wants (each None when absent or malformed)."""

    href: str
    is_dir: bool
    size: int | None
    etag: str | None
    modified: str | None
    fileid: str | None

    def info(self) -> dict:
        return {
            "type": "dir" if self.is_dir else "file", "size": self.size, "etag": self.etag,
            "modified": self.modified, "fileid": self.fileid,
        }


class WebDavFilesAdapter:
    """Implements connectors.base.FilesBackend against a WebDAV collection."""

    def __init__(self, base_url: str, username: str, password: str, *, _http=None) -> None:
        self._base_url = _normalise_base(base_url)
        self._prepared: set[str] = set()  # trash paths whose parent folders prepare_trash_move already created
        self._username = username
        self._password = password
        self._http = _http  # injected for tests: object with .request(method, url, **kw)

    def _request(self, method: str, path: str = "", **kwargs):
        url = self._base_url + path if path else self._base_url
        kwargs.setdefault("timeout", DEFAULT_TIMEOUT)
        if self._http is not None:
            return self._http.request(method, url, **kwargs)
        import requests

        return requests.request(method, url, auth=(self._username, self._password), **kwargs)

    @staticmethod
    def _fail_status(code: int):
        """The fixed-text error for an unusable HTTP status (a requests HTTPError text carries the URL)."""
        if code == 404:
            return NotFound(_MSG_NOT_FOUND)
        if code in (401, 403):
            return AuthRefused("storage refused the request", code)
        if code == 423:
            return AdapterError("the file is locked, try again")
        if code == 507:
            return AdapterError("storage is full")  # about this request (the quota is in the health report), not a fault
        if code in (408, 429, 502, 503, 504) or code >= 520:
            return TransportError(f"storage returned HTTP {code}")  # the outcome of a write may be uncertain
        if code >= 500:
            return ServerError(f"storage returned HTTP {code}")
        return AdapterError(f"storage returned HTTP {code}")

    def _expect(self, resp, ok: tuple[int, ...]) -> None:
        """Raise the fixed-text error unless the status is one of *ok* (anything unexpected, 3xx included, fails closed)."""
        if resp.status_code not in ok:
            self._close(resp)
            raise self._fail_status(resp.status_code)

    @staticmethod
    def _close(resp) -> None:
        close = getattr(resp, "close", None)
        if close is not None:
            close()

    def _dav_retry(self, method: str, rel: str, **kwargs):
        """_dav with bounded retry and backoff. GET/PROPFIND are idempotent: a transport error or a
        429/502/503/504 answer is retried. Any other method (PUT) is retried ONLY when the request provably never
        left (Unreachable): after an ambiguous outcome a repeat could double-write or report a false 412."""
        idempotent = method in _IDEMPOTENT
        for attempt in range(RETRY_ATTEMPTS):
            last = attempt == RETRY_ATTEMPTS - 1
            try:
                resp = self._dav(method, rel, **kwargs)
            except TransportError as exc:  # Unreachable is a TransportError
                if last or not (idempotent or isinstance(exc, Unreachable)):
                    raise
            else:
                if last or not (idempotent and resp.status_code in _RETRY_STATUS):
                    return resp
                self._close(resp)
            _sleep(_RETRY_BASE_DELAY * 2**attempt)
        raise TransportError(_MSG_STORAGE)  # unreachable: the last attempt returns or raises

    def _get_bytes(self, rel: str, cap: int) -> bytes:
        """GET a file's bytes: Content-Length is checked before the body is read and the stream again while reading."""
        data, _etag = self._fetch(rel, cap)
        if data is None:  # cannot happen without If-None-Match; fail closed anyway
            raise AdapterError(_MSG_UNREADABLE_STORAGE)
        return data

    def _fetch(self, rel: str, cap: int, if_none_match: str | None = None) -> tuple[bytes | None, str | None]:
        """(bytes, etag) of a file. With *if_none_match* an unchanged file answers 304 and the bytes are
        None (the caller keeps its copy). A 304 to a request that carried no validator is refused."""
        kwargs: dict = {"stream": True}
        if if_none_match is not None:
            kwargs["headers"] = {"If-None-Match": if_none_match}
        resp = self._dav_retry("GET", rel, **kwargs)
        try:
            if resp.status_code == 304 and if_none_match is not None:
                return None, if_none_match
            self._expect(resp, (200,))
            declared = resp.headers.get("Content-Length")
            if declared and declared.isdigit() and int(declared) > cap:
                raise FileTooLarge("file too large")
            etag = clean_etag(resp.headers.get("ETag"))
            try:
                return b"".join(self._chunks(resp, cap)), etag
            except (OSError, UnicodeError):  # a timeout mid-stream: the requests text carries the host
                raise TransportError(_MSG_STORAGE) from None
        finally:
            self._close(resp)

    def read_text_conditional(
        self, path: str, max_bytes: int, if_none_match: str | None = None
    ) -> tuple[bytes | None, str | None]:
        """For file_store.NcStore: (bytes, etag), or (None, etag) when *if_none_match* still matches."""
        cap = min(max_bytes, MAX_DOWNLOAD_BYTES)
        validator = clean_etag(if_none_match) if if_none_match is not None else None
        return self._fetch(_safe_rel(path), cap, validator)

    def list_files(self, path: str = "/") -> list[dict]:
        rel = _safe_rel(path, allow_root=True)
        entries = [
            {"name": name, "type": "dir" if is_dir else "file", "size": None if is_dir else size}
            for name, is_dir, size in self._children(rel)
        ]
        return sorted(entries, key=lambda e: (e["type"] == "file", e["name"]))

    def read_file(self, path: str) -> str:
        """The file as text: strict UTF-8, at most MAX_TEXT_READ_BYTES. Anything else is refused with a
        pointer to read_binary (a looser decode would hand the caller silently altered text)."""
        data = self._get_bytes(_safe_rel(path), MAX_TEXT_READ_BYTES)
        try:
            return data.decode("utf-8")
        except UnicodeDecodeError:
            raise NotText("file is not valid UTF-8 text; use nc_files_read_binary") from None

    def read_binary(self, path: str, max_bytes: int | None = None) -> bytes:
        """Raw bytes of a file — read_file's text decode would corrupt
        non-text downloads. max_bytes (default MAX_DOWNLOAD_BYTES) is checked
        against Content-Length before the body is read and again while
        streaming, so an oversized file is refused without being downloaded."""
        cap = MAX_DOWNLOAD_BYTES if max_bytes is None else min(max_bytes, MAX_DOWNLOAD_BYTES)
        return self._get_bytes(_safe_rel(path), cap)

    @staticmethod
    def _chunks(resp, cap: int = MAX_DOWNLOAD_BYTES):
        total = 0
        for chunk in resp.iter_content(65536):
            total += len(chunk)
            if total > cap:
                raise FileTooLarge("file too large")
            yield chunk

    def _mkcol(self, rel: str, **extra) -> None:
        for attempt in range(_MKCOL_ATTEMPTS):
            resp = self._dav("MKCOL", rel, **extra)
            if resp.status_code == 423 and attempt < _MKCOL_ATTEMPTS - 1:
                _sleep(0.05 * 2**attempt)
                continue
            if resp.status_code != 405:  # 405 = the collection already exists
                self._expect(resp, (200, 201, 204))
            return

    def _ensure_parents(self, rel: str, *, timeout=None) -> None:
        """Create missing parent collections of *rel* with MKCOL."""
        parts = rel.split("/")
        extra = {"timeout": timeout} if timeout is not None else {}
        for i in range(1, len(parts)):
            self._mkcol("/".join(parts[:i]), **extra)

    @staticmethod
    def _put_headers(create_only: bool, if_match: str | None) -> dict:
        """The precondition header of a PUT. create_only and if_match exclude each other, and an If-Match
        that is not a clean ETag is refused: dropping it would turn a guarded write into an unconditional one."""
        if if_match is None:
            return {"If-None-Match": "*"} if create_only else {}
        validated = clean_if_match(if_match)
        if create_only or validated is None:
            raise ValueError("if_match must be an ETag from files_stat or files_list, and cannot be combined with create_only")
        return {"If-Match": validated}

    def _put(self, rel: str, data: bytes, path: str, create_only: bool, if_match: str | None = None) -> str:
        """PUT first; only when the parent folder is missing (409/404) create the
        folders and retry once, so a write into an existing folder is one request.
        Errors are fixed text: no server URL, account name or path. With if_match a 412 raises
        PreconditionFailed (the file changed since it was read)."""
        headers = self._put_headers(create_only, if_match)

        def attempt():
            return self._dav_retry("PUT", rel, data=data, headers=headers, timeout=WRITE_TIMEOUT)

        resp = attempt()
        if resp.status_code in (404, 409) and if_match is not None:
            raise PreconditionFailed(rel)  # no file there to match: never make folders for a guarded write
        if resp.status_code in (404, 409) and "/" in rel:
            self._prepare_parents(rel)
            resp = attempt()
        if resp.status_code == 412:
            if create_only:
                raise FileExists(rel)
            if if_match is not None:
                raise PreconditionFailed(rel)
        if resp.status_code in (404, 409):
            raise ValueError("cannot write: a parent folder is missing or a file is in the way")
        self._expect(resp, (200, 201, 204))
        return f"ok: {path}"

    def _prepare_parents(self, rel: str, *, timeout=None) -> None:
        try:
            self._ensure_parents(rel, timeout=timeout)
        except AuthRefused:
            raise
        except Exception:  # noqa: BLE001 - requests errors embed the server URL
            raise AdapterError(_MSG_DEST_FOLDERS) from None

    def write_file(self, path: str, content: str, *, create_only: bool = False, if_match: str | None = None) -> str:
        """Write text (at most MAX_TEXT_WRITE_BYTES, counted in UTF-8 bytes). Missing parent folders are
        created. With create_only the PUT carries If-None-Match: * and an existing file raises FileExists.
        With if_match it carries If-Match and a changed file raises PreconditionFailed."""
        return self._put(_safe_rel(path), encode_text(content), path, create_only, if_match)

    def write_binary(self, path: str, data: bytes, *, create_only: bool = False) -> str:
        """Same as write_file but for raw bytes (e.g. a generated .odt or a PDF) —
        write_file's `content: str` would corrupt non-text data by forcing
        a UTF-8 encode. The default overwrites; nc_files_write_binary and docgen pass
        create_only=True for a protected path unless the caller confirmed it. Capped at MAX_DOWNLOAD_BYTES."""
        if not isinstance(data, (bytes, bytearray)):
            raise ValueError("data must be bytes")
        if len(data) > MAX_DOWNLOAD_BYTES:
            raise ValueError("content too large")
        return self._put(_safe_rel(path), bytes(data), path, create_only)

    def put_stream(self, path: str, fileobj, size: int) -> str:
        """Create a new file from a seekable binary file object, never
        overwriting: missing parent folders are created with MKCOL and the PUT
        carries ``If-None-Match: *``, so an existing file makes the server answer
        412 and this raises FileExists. The body is streamed from *fileobj* with
        an explicit Content-Length (not chunked), never loaded into memory.
        write_binary is the overwriting counterpart (guarded per path by its callers)."""
        rel = _safe_rel(path)
        if not isinstance(size, int) or size < 0:
            raise ValueError("size must be a non-negative integer")
        if size > MAX_STREAM_BYTES:
            raise ValueError("content too large")
        fileobj.seek(0, 2)
        if fileobj.tell() != size:  # the declared length must be the real one
            raise ValueError("size does not match the data")
        self._prepare_parents(rel, timeout=PUT_STREAM_TIMEOUT)
        fileobj.seek(0)
        resp = self._dav(
            "PUT",
            rel,
            data=fileobj,
            headers={"If-None-Match": "*", "Content-Length": str(size)},
            timeout=PUT_STREAM_TIMEOUT,
        )
        if resp.status_code == 412:
            raise FileExists(rel)
        self._expect(resp, (200, 201, 204))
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
        resp = self._ocs_request("POST", endpoint, data=data)
        if resp.status_code == 404:
            raise ValueError(_MSG_NOT_FOUND)
        self._expect(resp, (200,))
        try:
            ocs = resp.json()["ocs"]
            meta = ocs.get("meta", {})
            refused = None
            if meta.get("statuscode") not in (100, 200):
                refused = meta.get("message") or "unknown error"
            else:
                out = ocs["data"]
                url, token = out["url"], out.get("token")
        except (ValueError, KeyError, TypeError, AttributeError):
            raise AdapterError(_MSG_SHARE_UNREADABLE) from None
        if refused is not None:
            raise ValueError(f"share refused by Nextcloud: {refused}")
        return {"url": url, "token": token, "expires": expires}

    def make_folder(self, path: str) -> None:
        """Create one folder (MKCOL; parents as needed). A folder that already exists is fine. Used once, by the
        project's provisioning, for the `Memaix – <project>` folder; errors carry fixed text only."""
        rel = _safe_rel(path)
        try:
            self._ensure_parents(rel)
            self._mkcol(rel)
        except AuthRefused:
            raise
        except AdapterError:
            raise
        except Exception:  # noqa: BLE001 - requests errors embed the server URL
            raise AdapterError(_MSG_STORAGE) from None

    def share_with_user(self, path: str, user: str, permissions: int) -> dict:
        """Share a folder with one Nextcloud user (OCS shareType=0). *permissions* must be exactly one of the role
        bitmasks (1 read, 15 read/change/create/delete, 31 and share): any other number, a bool or a float is refused
        before a request is made, so a caller cannot ask for a right no role has. Returns {"id"}."""
        _safe_rel(path)
        if not isinstance(user, str) or not _SHARE_USER_RE.fullmatch(user):
            raise ValueError("invalid user")
        if type(permissions) is not int or permissions not in SHARE_PERMISSIONS:
            raise ValueError("invalid permissions")
        endpoint, folder = self._ocs_context()
        full = "/" + "/".join(x for x in (folder, path.strip("/")) if x)
        resp = self._ocs_request("POST", endpoint, data={"path": full, "shareType": 0, "shareWith": user, "permissions": permissions})
        self._expect(resp, (200,))
        try:
            ocs = resp.json()["ocs"]
            code, data = ocs["meta"]["statuscode"], ocs["data"]
        except (ValueError, KeyError, TypeError, AttributeError):
            raise AdapterError(_MSG_SHARE_UNREADABLE) from None
        if code not in (100, 200):
            raise ValueError("share refused by Nextcloud")
        sid = str(data.get("id", "")) if isinstance(data, dict) else ""
        if not _SHARE_ID_RE.fullmatch(sid):
            raise AdapterError(_MSG_SHARE_UNREADABLE)
        return {"id": sid}

    # ------------------------------------------------------------------
    # Move / trash / shares (FEATURE-NEXTCLOUD-BACKEND.md "Flytt, radering och
    # soptunna"). The only method here that destroys data is purge_trash (phase 3, below),
    # which accepts exactly one path form. A MOVE always carries "Overwrite: F", so an
    # existing destination makes the server refuse (412) instead of replacing it.
    # ------------------------------------------------------------------

    def _dav(self, method: str, rel: str, **kwargs):
        """_request with transport errors reduced to a fixed message (a
        requests exception text carries the full server URL)."""
        try:
            return self._request(method, rel, **kwargs)
        except (OSError, UnicodeError) as exc:  # UnicodeError: a URL or header requests cannot encode
            if never_sent(exc):
                raise Unreachable("storage unreachable") from None
            raise TransportError(_MSG_STORAGE) from None

    def _propfind_root(self, rel: str, depth: str, body: str):
        resp = self._dav_retry("PROPFIND", rel, headers={"Depth": depth, "Content-Type": "application/xml"}, data=body)
        self._expect(resp, (200, 207))
        try:
            return ET.fromstring(resp.text)
        except (ET.ParseError, ValueError):  # ValueError: defusedxml refuses entities and DTDs
            raise AdapterError(_MSG_UNREADABLE_STORAGE) from None

    def _propfind(self, rel: str, depth: str) -> list[tuple[str, bool, int | None]]:
        """Strict PROPFIND: any non-207 answer or unreadable body raises (a
        silent empty result would undercount a tree). Returns (href, is_dir, size)."""
        body = (
            '<?xml version="1.0"?><d:propfind xmlns:d="DAV:">'
            "<d:prop><d:resourcetype/><d:getcontentlength/></d:prop></d:propfind>"
        )
        root = self._propfind_root(rel, depth, body)
        parsed: list[tuple[str, bool, int | None]] = []
        for response in root:
            if not response.tag.endswith("response"):
                continue
            href_el = next((e for e in response.iter() if e.tag.endswith("href")), None)
            if href_el is None or not href_el.text:
                raise AdapterError(_MSG_UNREADABLE_STORAGE)
            is_dir = any(e.tag.endswith("collection") for e in response.iter())
            size_el = next((e for e in response.iter() if e.tag.endswith("getcontentlength")), None)
            size = int(size_el.text) if size_el is not None and size_el.text and size_el.text.isdigit() else None
            parsed.append((unquote(href_el.text.rstrip("/")), is_dir, size))
        return parsed

    def _propfind_meta(self, rel: str, depth: str) -> list[_MetaRow]:
        """Like _propfind, with etag / modified / fileid."""
        root = self._propfind_root(rel, depth, _PROPS_BODY)
        rows: list[_MetaRow] = []
        for response in root:
            if not response.tag.endswith("response"):
                continue
            href = _prop_text(response, "href")
            if not href:
                raise AdapterError(_MSG_UNREADABLE_STORAGE)
            is_dir = any(e.tag.endswith("collection") for e in response.iter())
            size_text = _prop_text(response, "getcontentlength")
            rows.append(
                _MetaRow(
                    unquote(href.rstrip("/")),
                    is_dir,
                    int(size_text) if size_text and size_text.isdigit() and not is_dir else None,
                    clean_etag(_prop_text(response, "getetag")),
                    _clean_modified(_prop_text(response, "getlastmodified")),
                    _clean_fileid(_prop_text(response, "fileid")),
                )
            )
        return rows

    def stat_info(self, path: str) -> dict | None:
        """{"type", "size", "etag", "modified", "fileid"} of a file or folder (the project root included),
        or None when absent. For file_store.NcStore; stat() is unchanged."""
        rel = _safe_rel(path, allow_root=True)
        try:
            rows = self._propfind_meta(rel, "0")
        except NotFound:
            return None
        if not rows:
            raise AdapterError(_MSG_UNREADABLE_STORAGE)
        return rows[0].info()

    def list_info(self, path: str = "/") -> list[dict]:
        """list_files with etag and modified per entry (a missing folder raises NotFound)."""
        rel = _safe_rel(path, allow_root=True)
        rows = self._propfind_meta(rel, "1")
        if not rows:
            return []
        self_href = min(rows, key=lambda r: r.href.count("/")).href
        entries = []
        for row in rows:
            name = row.href.rsplit("/", 1)[-1]
            if row.href == self_href or not name or (rel == "" and is_trash_name(name)):
                continue
            entries.append({"name": name, **{k: v for k, v in row.info().items() if k != "fileid"}})
        return sorted(entries, key=lambda e: (e["type"] == "file", e["name"]))

    def list_dir_meta(self, path: str = "/") -> tuple[dict, list[dict]]:
        """(the folder itself, its children) from ONE Depth:1 PROPFIND, each with type/size/etag/modified/fileid
        (list_info drops the fileid; this is for the sync poller). The root listing hides .trash. A missing
        folder raises NotFound; an answer without the folder's own row raises AdapterError."""
        rel = _safe_rel(path, allow_root=True)
        rows = self._propfind_meta(rel, "1")
        if not rows:
            raise AdapterError(_MSG_UNREADABLE_STORAGE)
        own = min(rows, key=lambda r: r.href.count("/"))
        children = []
        for row in rows:
            name = row.href.rsplit("/", 1)[-1]
            if row is own or not name or (rel == "" and is_trash_name(name)):
                continue
            children.append({"name": name, **row.info()})
        return own.info(), children

    # -- health probe (PR 7): fixed path, fixed shape, no caller-supplied path ----------------------------------

    def quota_info(self) -> dict:
        """{"used", "available"} in bytes of the project's root (one Depth:0 PROPFIND); None for a value that is
        missing, not a plain number or negative (Nextcloud answers a negative number for 'unknown/unlimited')."""
        root = self._propfind_root("", "0", _QUOTA_BODY)
        response = next((r for r in root if r.tag.endswith("response")), None)
        if response is None:
            raise AdapterError(_MSG_UNREADABLE_STORAGE)
        return {"used": _clean_quota(_prop_text(response, "quota-used-bytes")), "available": _clean_quota(_prop_text(response, "quota-available-bytes"))}

    def probe_put(self, token: str) -> None:
        """Write *token* (32 lower-case hex characters, nothing else) to the one fixed probe file inside the
        reserved .trash area, which is never listed, indexed or shown in a timeline. The same file is overwritten
        every time: no delete (Nextcloud may keep a copy of each deleted file in its own recycle bin)."""
        if not isinstance(token, str) or not _PROBE_TOKEN_RE.fullmatch(token):
            raise ValueError("invalid probe token")
        self._put(PROBE_FILE, token.encode("ascii"), PROBE_FILE, False)

    def probe_get(self) -> str:
        """What the probe file holds now (at most 64 bytes of ASCII); anything else is an error."""
        data = self._get_bytes(PROBE_FILE, 64)
        try:
            return data.decode("ascii")
        except UnicodeDecodeError:
            raise AdapterError(_MSG_UNREADABLE_STORAGE) from None

    def _stat_rel(self, rel: str) -> dict | None:
        try:
            parsed = self._propfind(rel, "0")
        except NotFound:
            return None
        if not parsed:
            raise AdapterError(_MSG_UNREADABLE_STORAGE)
        _href, is_dir, size = parsed[0]
        return {"type": "dir" if is_dir else "file", "size": None if is_dir else size}

    def stat(self, path: str) -> dict | None:
        """{"type": "file"|"dir", "size": n|None}, or None when absent."""
        return self._stat_rel(_safe_rel(path))

    def _children(self, rel: str) -> list[tuple[str, bool, int | None]]:
        parsed = self._propfind(rel, "1")
        if not parsed:
            return []
        self_href = min(parsed, key=lambda t: t[0].count("/"))[0]
        out = []
        for href, is_dir, size in parsed:
            name = href.rsplit("/", 1)[-1]
            if href == self_href or not name:
                continue
            if rel == "" and is_trash_name(name):
                continue
            out.append((name, is_dir, size))
        return out

    def iter_tree(self, path: str, *, allow_root: bool = False, max_folders: int | None = None):
        """Lazily yield every file and folder below *path* (depth-first,
        Depth-1 PROPFIND per folder). Strict: any error propagates, so a caller
        never mistakes a failed listing for an empty folder. max_folders caps
        the number of folders listed (one PROPFIND each): more raises
        TreeTooLarge. Entries:
        {"path": "a/b/c", "type": "file"|"dir", "size": n|None}."""
        top = _safe_rel(path, allow_root=allow_root)
        stack: list[tuple[str, int]] = [(unquote(top), 0)]
        listed = 0
        while stack:
            rel, depth = stack.pop()
            listed += 1
            _check_tree_limits(listed, depth, max_folders)
            for name, is_dir, size in self._children(quote(rel, safe="/")):
                child = f"{rel}/{name}" if rel else name
                yield _tree_entry(child, is_dir, size)
                if is_dir:
                    stack.append((child, depth + 1))

    def walk_tree(
        self, path: str, *, max_entries: int | None = None, allow_root: bool = False, max_folders: int | None = None,
    ) -> list[dict]:
        """The whole tree below *path* as a list. More than *max_entries*
        entries (or a tree deeper than MAX_TREE_DEPTH) raises TreeTooLarge: a
        count that might be short is never returned."""
        cap = MAX_TREE_ENTRIES if max_entries is None else max_entries
        entries: list[dict] = []
        for entry in self.iter_tree(path, allow_root=allow_root, max_folders=max_folders):
            entries.append(entry)
            if len(entries) > cap:
                raise TreeTooLarge("folder holds too many entries")
        return entries

    def _destination(self, dst_rel: str) -> str:
        """The MOVE Destination URL, checked before anything is changed: the base
        is already normalised and dst_rel is percent-encoded, so it must be plain
        printable ASCII; anything else is refused (fail closed)."""
        url = self._base_url + dst_rel
        if not url.isascii() or any(ord(c) < 33 or ord(c) == 127 for c in url):
            raise AdapterError("invalid destination")
        return url

    def _move_rel(self, src_rel: str, dst_rel: str, *, parents_ready: bool = False) -> None:
        destination = self._destination(dst_rel)
        if not parents_ready:
            try:
                self._ensure_parents(dst_rel)
            except AuthRefused:
                raise  # a refused login is a different answer from a folder that cannot be made
            except Exception:  # noqa: BLE001 - requests errors embed the server URL
                raise AdapterError(_MSG_DEST_FOLDERS) from None
        headers = {"Destination": destination, "Overwrite": "F"}
        for attempt in range(_MOVE_ATTEMPTS):
            resp = self._dav("MOVE", src_rel, headers=headers, timeout=MOVE_TIMEOUT)
            if resp.status_code == 423 and attempt < _MOVE_ATTEMPTS - 1:
                _sleep(0.05 * 2**attempt)
                continue
            break
        code = resp.status_code
        if code in (201, 204):
            return
        raise self._move_failure(code)

    def _move_failure(self, code: int) -> AdapterError:
        """The fixed-text error for a MOVE answer that is not a success."""
        if code == 401:
            return self._fail_status(401)  # AuthRefused: the same answer as for every other request
        fixed = {
            404: NotFound(_MSG_NOT_FOUND),
            412: TargetExists("destination already exists"),
            409: AdapterError("cannot move: a destination folder is missing or a file is in the way"),
            423: AdapterError("cannot move: source or destination is locked, try again"),
            403: AdapterError("move refused by storage"),
        }
        if code in fixed:
            return fixed[code]
        if code in (408, 502, 503, 504) or code >= 520:
            # A gateway, proxy or origin timeout can fire after the storage accepted the
            # MOVE and keeps working on it: that is an uncertain outcome, never a refusal.
            return TransportError(f"storage returned HTTP {code}")
        return self._fail_status(code)

    def move(self, from_path: str, to_path: str) -> None:
        """Rename/move a file or folder. Creates missing destination folders.
        Never overwrites (Overwrite: F): an existing destination raises
        TargetExists, so callers that replace a file must move the old one to the
        trash first. Neither path may address .trash."""
        self._move_rel(_safe_rel(from_path), _safe_rel(to_path))

    @staticmethod
    def _trash_rel(trash_path: str) -> str:
        rel = _safe_rel(trash_path, allow_trash=True)
        parts = rel.split("/")
        # Exactly ".trash/<stamp-id>/<original path...>": the server builds this
        # string; anything else (other casing, no entry folder) is refused.
        if len(parts) < 3 or parts[0] != TRASH_DIR:
            raise ValueError(_MSG_INVALID_TRASH_PATH)
        return rel

    def prepare_trash_move(self, path: str, trash_path: str) -> None:
        """Everything a move_to_trash needs, done BEFORE anything is changed
        (before a caller revokes shares): both paths validated, the Destination
        built and checked, the trash folders created. Raises on any problem."""
        _safe_rel(path)
        dst = self._trash_rel(trash_path)
        self._destination(dst)
        try:
            self._ensure_parents(dst)
        except Exception:  # noqa: BLE001 - requests errors embed the server URL
            raise AdapterError(_MSG_DEST_FOLDERS) from None
        if len(self._prepared) >= _PREPARED_MAX:
            self._prepared.clear()  # only a hint that the folders exist; a failed delete never forgets its entry
        self._prepared.add(dst)

    def move_to_trash(self, path: str, trash_path: str) -> None:
        """Move *path* (never inside .trash) to *trash_path* (always inside it)."""
        dst = self._trash_rel(trash_path)
        ready = dst in self._prepared
        self._prepared.discard(dst)
        self._move_rel(_safe_rel(path), dst, parents_ready=ready)

    def restore_from_trash(self, trash_path: str, to_path: str) -> None:
        """Move *trash_path* back out to *to_path* (never inside .trash)."""
        self._move_rel(self._trash_rel(trash_path), _safe_rel(to_path))

    def stat_trash(self, trash_path: str) -> dict | None:
        return self._stat_rel(self._trash_rel(trash_path))

    def purge_trash(self, trash_path: str) -> bool:
        """Delete one trash entry for good (WebDAV DELETE): ``.trash/<UTC YYYYMMDDTHHMMSSZ>-<16 hex>``,
        exactly that and nothing else (not ``.trash``, not a parent, not a path below the entry, no other
        case, no ``..``, no ``//``, no unicode digits). The caller (tools/trash_purge.py) has already
        checked the record, the 14 days and the human approval. Returns True when the entry was deleted,
        False when it was already gone (404). Nextcloud's own recycle bin (files_trashbin) may keep a
        copy of what a DELETE removes, depending on Nextcloud's settings; the gateway does not control that.
        Errors are fixed text, and a gateway/proxy timeout is a TransportError: the outcome is uncertain."""
        if not isinstance(trash_path, str) or not _PURGE_PATH_RE.fullmatch(trash_path):
            raise ValueError(_MSG_INVALID_TRASH_PATH)
        rel = _safe_rel(trash_path, allow_trash=True)  # the same validation as every path; the pattern above is the real gate
        if rel != trash_path:
            raise ValueError(_MSG_INVALID_TRASH_PATH)
        # allow_redirects=False: a 301/307/308 must never make requests send this DELETE to another URL.
        code = self._dav("DELETE", rel, timeout=MOVE_TIMEOUT, allow_redirects=False).status_code
        if code in (200, 202, 204):
            return True
        if code == 404:
            return False
        if code == 401:
            raise self._fail_status(401)  # a refused login: AuthRefused, like every other request
        if 300 <= code < 400:
            raise Redirected("cannot delete: the storage redirected the request")  # a redirect is an answer: nothing was deleted
        if code in (408, 502, 503, 504) or code >= 520:
            raise TransportError(f"storage returned HTTP {code}")  # may have been carried out: uncertain
        if code == 423:
            raise AdapterError("cannot delete: the entry is locked, try again")
        raise self._fail_status(code)

    def _ocs_request(self, method: str, url: str, **kwargs):
        headers = {"OCS-APIRequest": "true", "Accept": "application/json"}
        try:
            if self._http is not None:
                return self._http.request(method, url, headers=headers, **kwargs)
            import requests

            return requests.request(method, url, headers=headers, auth=(self._username, self._password), timeout=15, **kwargs)
        except (OSError, UnicodeError):
            raise TransportError("share request failed") from None

    def list_shares(self, path: str, *, subfiles: bool = False) -> list[dict]:
        """EVERY share on *path* (user 0, group 1, link 3, e-mail link 4,
        federated/other), and with subfiles on everything below it. A share
        follows its file into .trash, so a delete must see and revoke all of
        them, not only the public ones. Shares of a parent folder are not
        matched. Lists the account's own shares and filters by path here: OCS's
        own subfiles filter is not recursive, so relying on it could miss a
        share deep in a folder. reshares=true so shares made by other users on
        files in this folder are listed too. Paths are compared as NFC with no
        trailing slash on BOTH sides. Returns {"id", "expires", "kind"} -- never
        the token or URL. Any error raises: a share that might be missed must
        stop the caller."""
        return self._shares_at(unquote(_safe_rel(path)), subfiles)

    def list_trash_shares(self, trash_path: str, *, subfiles: bool = False) -> list[dict]:
        """list_shares for an object already in .trash (the re-check after the
        MOVE). Only reachable with a server-built trash path."""
        return self._shares_at(unquote(self._trash_rel(trash_path)), subfiles)

    def _shares_at(self, rel: str, subfiles: bool) -> list[dict]:
        endpoint, folder = self._ocs_context()
        base = "/" + "/".join(x for x in (folder, rel) if x)
        resp = self._ocs_request("GET", endpoint, params={"reshares": "true"})
        if resp.status_code != 200:
            raise AdapterError(f"share listing failed (HTTP {resp.status_code})")
        try:
            payload = resp.json()["ocs"]
            ok = payload["meta"]["statuscode"] in (100, 200)
            rows = payload["data"]
        except (ValueError, KeyError, TypeError):
            raise AdapterError(_MSG_UNREADABLE_SHARES) from None
        if not ok or not isinstance(rows, list):
            raise AdapterError("share listing refused by storage")
        return [self._share_summary(r) for r in rows if self._share_matches(r, base, subfiles)]

    @staticmethod
    def _share_matches(row, base: str, subfiles: bool) -> bool:
        # A row that cannot be read might be a share on this very object: stop, never skip it.
        if not isinstance(row, dict) or not isinstance(row.get("path"), str) or not row["path"]:
            raise AdapterError(_MSG_UNREADABLE_SHARES)
        shared = _nfc(row["path"]).rstrip("/")
        want = _nfc(base).rstrip("/")
        return shared == want or (subfiles and shared.startswith(want + "/"))

    @staticmethod
    def _share_summary(row: dict) -> dict:
        sid = str(row.get("id", ""))
        if not _SHARE_ID_RE.fullmatch(sid):
            raise AdapterError(_MSG_UNREADABLE_SHARES)
        expiry = row.get("expiration")
        return {
            "id": sid, "expires": expiry[:10] if isinstance(expiry, str) and expiry else None,
            "kind": SHARE_KINDS.get(str(row.get("share_type")), "other"),
        }

    def delete_share(self, share_id: str) -> None:
        """Revoke one share (OCS). This is the only HTTP DELETE that targets the OCS
        shares API, never a file (the one WebDAV DELETE is purge_trash). An already
        revoked share (404) counts as done."""
        sid = str(share_id)
        if not _SHARE_ID_RE.fullmatch(sid):
            raise ValueError("invalid share id")
        endpoint, _folder = self._ocs_context()
        resp = self._ocs_request("DELETE", f"{endpoint}/{sid}")
        if resp.status_code == 404:
            return
        if resp.status_code != 200:
            raise AdapterError(f"share revoke failed (HTTP {resp.status_code})")

    def _grep(self, path: str, lowered_query: str) -> list[dict]:
        """The matching lines of one file, or [] for a file that is not searchable text (binary, gone since the
        listing, or a name no tool could open). Any other error (transport, HTTP) propagates."""
        try:
            text = self.read_file(path)
        except (NotText, NotFound, ValueError):  # ValueError: FileTooLarge, an unopenable name
            return []
        return [
            {"line": i + 1, "text": line}
            for i, line in enumerate(text.splitlines())
            if lowered_query in line.lower()
        ]

    def search_files(self, query: str, path: str = "/") -> list[dict]:
        """Case-insensitive line search below *path*. Errors are never swallowed: a listing or read that fails
        raises, and a tree beyond SEARCH_MAX_FOLDERS / SEARCH_MAX_FILES / SEARCH_MAX_SECONDS is refused with
        "too_large: narrow the path" (a partial result would look complete). Files over SEARCH_MAX_BYTES are
        skipped by their declared size, as are files that are not UTF-8 text."""
        if not isinstance(query, str) or not query.strip() or len(query) > MAX_QUERY_CHARS:
            raise ValueError(f"query must be 1-{MAX_QUERY_CHARS} characters")
        _safe_rel(path, allow_root=True)  # bad start path fails loudly
        lowered = query.lower()
        deadline = time.monotonic() + SEARCH_MAX_SECONDS
        results: list[dict] = []
        read = 0
        try:
            for entry in self.iter_tree(path, allow_root=True, max_folders=SEARCH_MAX_FOLDERS):
                if time.monotonic() > deadline:
                    raise SearchTooLarge(_MSG_TOO_LARGE)
                if entry["type"] != "file" or (entry["size"] is not None and entry["size"] > SEARCH_MAX_BYTES):
                    continue
                read += 1
                if read > SEARCH_MAX_FILES:
                    raise SearchTooLarge(_MSG_TOO_LARGE)
                hits = self._grep("/" + entry["path"], lowered)
                if hits:
                    results.append({"path": "/" + entry["path"], "matches": hits})
        except TreeTooLarge:
            raise SearchTooLarge(_MSG_TOO_LARGE) from None
        return results
