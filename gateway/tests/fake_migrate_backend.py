# SPDX-License-Identifier: AGPL-3.0-or-later
"""A fake Nextcloud backend with just the adapter methods files_migrate and file_store_switch use. It counts every call,
so a test can show that something was never sent, was sent once, or was paced."""

from __future__ import annotations

from memaix_gateway.connectors.adapters import files_webdav as dav


class FakeBackend:
    """Just the adapter methods files_migrate uses; counts every call so pacing and 'nothing written' can be asserted."""

    def __init__(self) -> None:
        self.files: dict[str, bytes] = {}
        self.calls: list[tuple] = []
        self.etag = '"root-1"'
        self.fail_read: set[str] = set()
        self.tree_error: Exception | None = None
        self.refuse_login = False
        self.on_read = None  # a callable run at every read: lets a test change the server mid-run
        self.probe_ok = True
        self.probe_token = ""

    def put(self, rel: str, data: bytes) -> None:
        self.files[rel] = data

    def walk_tree(self, path, *, max_entries=None, allow_root=False, max_folders=None):
        self.calls.append(("walk", path))
        if self.tree_error is not None:
            raise self.tree_error
        out, seen = [], set()
        for rel in sorted(self.files):
            parts = rel.split("/")
            for i in range(1, len(parts)):
                d = "/".join(parts[:i])
                if d not in seen:
                    seen.add(d)
                    out.append({"path": d, "type": "dir", "size": None})
            out.append({"path": rel, "type": "file", "size": len(self.files[rel])})
        return out

    def read_binary(self, path, max_bytes=None):
        self.calls.append(("read", path))
        if self.on_read is not None:
            self.on_read()
        rel = path.strip("/")
        if rel in self.fail_read:
            raise dav.AdapterError("storage request failed")
        if rel not in self.files:
            raise dav.NotFound("nf")
        return self.files[rel]

    def write_binary(self, path, data, *, create_only=False):
        self.calls.append(("write", path))
        rel = path.strip("/")
        if create_only and rel in self.files:
            raise dav.FileExists(rel)
        self.files[rel] = bytes(data)
        return "ok"

    def stat_info(self, path):
        self.calls.append(("stat", path))
        return {"type": "dir", "size": None, "etag": self.etag, "modified": None}

    def methods(self) -> list[str]:
        return [c[0] for c in self.calls]

    # -- the health probe (quota, write, read back)
    def quota_info(self) -> dict:
        self.calls.append(("quota", ""))
        if self.refuse_login:
            raise dav.AuthRefused("login refused", 401)
        return {"used": 1, "available": 100}

    def probe_put(self, token: str) -> None:
        self.calls.append(("probe_put", token))
        self.probe_token = token

    def probe_get(self) -> str:
        self.calls.append(("probe_get", ""))
        return self.probe_token if self.probe_ok else "0" * 32
