# SPDX-License-Identifier: AGPL-3.0-or-later
"""A fake Nextcloud for the sync tests: a tree with ETags that propagate to the root, opaque numeric file ids
(kept by a move), PROPFIND Depth 0/1 and GET. Plugs into WebDavFilesAdapter as `_http`."""

from __future__ import annotations

import unicodedata
from urllib.parse import quote, unquote

from tests.test_nc_files_hardening import Resp

URL = "https://nc.example.com/remote.php/dav/files/memaix-proj/"
BASE = "/remote.php/dav/files/memaix-proj/"
NS = 'xmlns:d="DAV:" xmlns:oc="http://owncloud.org/ns"'
MOD = "Tue, 01 Dec 2026 10:00:00 GMT"


class FakeNcTree:
    def __init__(self) -> None:
        self.nodes: dict[str, dict] = {"": {"dir": True, "etag": 1, "id": 1, "data": b""}}
        self._seq = 1
        self.calls: list[tuple[str, str]] = []
        self.status_for_all: int | None = None  # e.g. 401: every request is answered with this status
        self.fail_get_for: set[str] = set()
        self.get_status_for: dict[str, int] = {}  # per file: answer a GET of that file with this status
        self.get_raise_for: dict[str, BaseException] = {}  # per file: the connection fails while reading it
        self.hide_children_of: set[str] = set()  # these folders list as valid but empty (a storage that is not mounted)
        self.status_for_get: int | None = None  # GET only: PROPFIND still works
        self.status_for_put: int | None = None  # PUT only: everything else still works
        self.get_body_for: dict[str, bytes] = {}  # per file: a GET answers with this instead of what was stored
        self.quota: tuple[str, str] | None = None  # (used, available) as the server writes them, for a quota PROPFIND

    # -- changing the tree (each change bumps the ETag of the node and every folder above it)
    def _bump(self, path: str) -> None:
        while True:
            self._seq += 1
            self.nodes[path]["etag"] = self._seq
            if not path:
                return
            path = path.rpartition("/")[0]

    def _new_id(self) -> int:
        self._seq += 1
        return self._seq + 1000

    def mkdir(self, path: str) -> None:
        parts = path.split("/")
        for i in range(1, len(parts) + 1):
            sub = "/".join(parts[:i])
            if sub not in self.nodes:
                self.nodes[sub] = {"dir": True, "etag": 0, "id": self._new_id(), "data": b""}
                self._bump(sub)

    def put(self, path: str, data: bytes | str = b"x") -> None:
        if isinstance(data, str):
            data = data.encode()
        parent = path.rpartition("/")[0]
        if parent:
            self.mkdir(parent)
        node = self.nodes.get(path)
        if node is None:
            node = self.nodes[path] = {"dir": False, "etag": 0, "id": self._new_id(), "data": data}
        node["data"] = data
        self._bump(path)

    def delete(self, path: str) -> None:
        for p in [p for p in self.nodes if p == path or p.startswith(path + "/")]:
            del self.nodes[p]
        self._bump(path.rpartition("/")[0])

    def move(self, src: str, dst: str) -> None:
        moved = {p: n for p, n in self.nodes.items() if p == src or p.startswith(src + "/")}
        for p in moved:
            del self.nodes[p]
        parent = dst.rpartition("/")[0]
        if parent:
            self.mkdir(parent)
        for p, n in moved.items():
            self.nodes[dst + p[len(src):]] = n
        self._bump(src.rpartition("/")[0])
        self._bump(dst.rpartition("/")[0])

    def count(self, method: str) -> int:
        return sum(1 for m, _ in self.calls if m == method)

    # -- the HTTP side
    def _entry(self, path: str) -> str:
        node = self.nodes[path]
        href = BASE + quote(path, safe="/") + ("/" if node["dir"] and path else "")
        common = f'<d:getetag>"e{node["etag"]}"</d:getetag><d:getlastmodified>{MOD}</d:getlastmodified><oc:fileid>{node["id"]:08d}</oc:fileid>'
        size = len(node["data"])
        kind = "<d:resourcetype><d:collection/></d:resourcetype>" if node["dir"] else f"<d:resourcetype/><d:getcontentlength>{size}</d:getcontentlength>"
        return f"<d:response><d:href>{href}</d:href><d:propstat><d:prop>{kind}{common}</d:prop></d:propstat></d:response>"

    def _quota(self, rel: str) -> Resp:
        used, avail = self.quota or ("0", "-3")
        props = f"<d:quota-used-bytes>{used}</d:quota-used-bytes><d:quota-available-bytes>{avail}</d:quota-available-bytes>"
        href = BASE + quote(rel, safe="/")
        entry = f"<d:response><d:href>{href}</d:href><d:propstat><d:prop>{props}</d:prop></d:propstat></d:response>"
        body = f'<?xml version="1.0"?><d:multistatus {NS}>{entry}</d:multistatus>'
        return Resp(207, body)

    def _propfind(self, rel: str, depth: str, body: str = "") -> Resp:
        if rel not in self.nodes:
            return Resp(404)
        if "quota-used-bytes" in body:
            return self._quota(rel)
        out = [self._entry(rel)]
        if depth == "1" and rel not in self.hide_children_of:
            pre = rel + "/" if rel else ""
            kids = sorted(p for p in self.nodes if p and p.startswith(pre) and "/" not in p[len(pre):] and p != rel)
            out += [self._entry(k) for k in kids]
        return Resp(207, f'<?xml version="1.0"?><d:multistatus {NS}>' + "".join(out) + "</d:multistatus>")

    def request(self, method, url, **kw):
        rel = unquote(url[len(URL):]).strip("/") if url.startswith(URL) else None
        if rel is not None:  # like Nextcloud, a name is found whatever its Unicode form (NFC or NFD)
            rel = {unicodedata.normalize("NFC", k): k for k in self.nodes}.get(unicodedata.normalize("NFC", rel), rel)
        self.calls.append((method, rel if rel is not None else url))
        if self.status_for_all is not None:
            return Resp(self.status_for_all)
        if rel is None:
            return Resp(404)
        if method == "PROPFIND":
            return self._propfind(rel, kw.get("headers", {}).get("Depth", "0"), str(kw.get("data") or ""))
        if method == "MKCOL":
            if rel in self.nodes:
                return Resp(405)
            if rel.rpartition("/")[0] not in self.nodes:
                return Resp(409)
            self.mkdir(rel)
            return Resp(201)
        if method == "PUT":
            if self.status_for_put is not None:
                return Resp(self.status_for_put)
            if rel.rpartition("/")[0] not in self.nodes:
                return Resp(409)
            self.put(rel, kw.get("data") or b"")
            return Resp(201)
        if method == "GET":
            if rel in self.get_raise_for:
                raise self.get_raise_for[rel]
            if rel in self.get_status_for:
                return Resp(self.get_status_for[rel])
            if self.status_for_get is not None:
                return Resp(self.status_for_get)
            node = self.nodes.get(rel)
            if node is None or node["dir"] or rel in self.fail_get_for:
                return Resp(404 if node is None else 500)
            if rel in self.get_body_for:
                return Resp(200, content=self.get_body_for[rel], headers={"Content-Length": str(len(self.get_body_for[rel]))})
            return Resp(200, content=node["data"], headers={"ETag": f'"e{node["etag"]}"', "Content-Length": str(len(node["data"]))})
        return Resp(405)
