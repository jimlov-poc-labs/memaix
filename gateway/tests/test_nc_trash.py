# SPDX-License-Identifier: AGPL-3.0-or-later
"""nc_files_move / nc_files_delete / trash_list / trash_restore (trash phase 1):
acceptance tests from the spec plus attacks (.trash variants, traversal, roles,
protected paths, caps, rollback), against an in-memory fake Nextcloud."""

from __future__ import annotations

import io
import json
from datetime import datetime, timedelta
from urllib.parse import quote, unquote

import pytest

from memaix_gateway import server
from memaix_gateway.acl import AccessDenied, Acl
from memaix_gateway.connectors.adapters import files_webdav as fw
from memaix_gateway.connectors.adapters.files_webdav import WebDavFilesAdapter
from memaix_gateway.search.store import EmbeddingStore
from memaix_gateway.timeline.inverse import TOOL_HANDLERS
from memaix_gateway.tools import nc_files as t_nc
from memaix_gateway.tools import nc_trash as t
from memaix_gateway.trash_store import TrashStore

BASE = "https://h/remote.php/dav/files/u/"
OCS = "https://h/ocs/v2.php/apps/files_sharing/api/v1/shares"
SECRET = "not-a-secret-only-a-marker"  # test marker: must never show up in an error or a log line


class _Resp:
    def __init__(self, status=200, text="", body=None):
        self.status_code = status
        self.text = text
        self._body = body
        self.headers = {}

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code} https://h/remote.php/dav/files/u/")

    def json(self):
        return self._body

    def iter_content(self, _n):
        yield self.text.encode()

    def close(self):
        pass


class _Nc:
    """Fake Nextcloud: WebDAV (PROPFIND/MKCOL/PUT/GET/MOVE) plus OCS shares."""

    def __init__(self, base: str = BASE, share_root: str = "/"):
        self.base = base  # the encoded URL the "server" lives at
        self.share_root = share_root  # OCS paths are relative to the user's root: the folder part of the base, if any
        self.files: dict[str, bytes] = {}
        self.dirs: set[str] = set()
        self.shares: list[dict] = []
        self.calls: list[tuple[str, str, dict]] = []
        self.ocs_params: list[dict | None] = []
        self.fail_move = False
        self.fail_mkcol = False
        self.posted: list = []
        self.defer_status: int | None = None  # with defer_move: answer with this HTTP status instead of timing out
        self.defer_move = False  # the client times out and the server carries the MOVE out LATER (complete_deferred)
        self.deferred: tuple[str, dict] | None = None
        self.fail_share_delete_after: int | None = None
        self._deleted_shares = 0
        self.dead_after_status = False  # the storage stops answering right after the status was sent
        self.status_after_move: int | None = None  # MOVE done by storage, but the gateway answers with this status
        self.timeout_after_move: str | None = None  # "ok": MOVE done, then a timeout; "dead": ... and storage stays unreachable
        self.propfind_dead = False
        self.after_move = None  # callable run after a successful MOVE (simulates a race)
        self.timeouts: list[tuple[str, object]] = []
        self.timeout_on_moves: set[int] | None = None  # 1-based MOVE numbers that time out (None = all)
        self.move_count = 0
        self.before_move = None  # callable run before a MOVE is handled (simulates a racing request)

    # -- helpers
    def put(self, rel: str, data: bytes = b"x") -> None:
        parts = rel.split("/")
        for i in range(1, len(parts)):
            self.dirs.add("/".join(parts[:i]))
        self.files[rel] = data

    def add_share(self, path: str, expires: str | None = "2026-12-24 00:00:00", share_type: int = 3) -> str:
        sid = str(100 + len(self.shares))
        self.shares.append({"id": sid, "share_type": share_type, "path": self.share_root + path, "expiration": expires, "token": "TOK" + sid})
        return sid

    def exists(self, rel: str) -> bool:
        return rel in self.files or rel in self.dirs

    def _children(self, rel: str) -> list[str]:
        pre = rel + "/" if rel else ""
        names = {k[len(pre):].split("/", 1)[0] for k in [*self.files, *self.dirs] if k.startswith(pre) and k != rel}
        return sorted(names)

    def _xml(self, rel: str, depth: str) -> _Resp:
        def entry(r: str, is_dir: bool) -> str:
            href = "/remote.php/dav/files/u/" + quote(r, safe="/") + ("/" if is_dir and r else "")
            if r == "":
                href = "/remote.php/dav/files/u/"
            size = len(self.files.get(r, b""))
            typ = "<d:resourcetype><d:collection/></d:resourcetype>"
            if not is_dir:
                typ = f"<d:resourcetype/><d:getcontentlength>{size}</d:getcontentlength>"
            return f"<d:response><d:href>{href}</d:href><d:propstat><d:prop>{typ}</d:prop></d:propstat></d:response>"

        is_dir = rel == "" or rel in self.dirs
        out = [entry(rel, is_dir)]
        if depth == "1":
            for name in self._children(rel):
                child = f"{rel}/{name}" if rel else name
                out.append(entry(child, child in self.dirs))
        return _Resp(207, '<?xml version="1.0"?><d:multistatus xmlns:d="DAV:">' + "".join(out) + "</d:multistatus>")

    def request(self, method, url, **kw):
        self.calls.append((method, url, kw.get("headers", {})))
        # what requests would need to send it: URL and header values encode as ASCII/latin-1 (no UnicodeEncodeError)
        assert url.isascii(), url
        assert all(str(v).isascii() for v in kw.get("headers", {}).values()), kw.get("headers")
        self.timeouts.append((method, kw.get("timeout")))
        if "/ocs/" in url:
            if method == "GET":
                self.ocs_params.append(kw.get("params"))
            return self._ocs(method, url, **kw)
        rel = unquote(url[len(self.base):]).rstrip("/") if url.startswith(self.base) else None
        assert rel is not None, url
        if method == "PROPFIND":
            if self.propfind_dead:
                raise OSError("connection reset https://h/remote.php/dav/files/u/")
            if rel and not self.exists(rel):
                return _Resp(404)
            return self._xml(rel, kw["headers"]["Depth"])
        if method == "MKCOL":
            if self.fail_mkcol:
                return _Resp(500)
            if self.exists(rel):
                return _Resp(405)
            self.dirs.add(rel)
            return _Resp(201)
        if method == "PUT":
            self.put(rel, kw["data"] if isinstance(kw["data"], bytes) else kw["data"].read())
            return _Resp(201)
        if method == "GET":
            if rel not in self.files:
                return _Resp(404)
            return _Resp(200, self.files[rel].decode("utf-8", "replace"))
        if method == "MOVE":
            if self.defer_move:
                self.deferred = (rel, kw["headers"])
                if self.defer_status is not None:
                    return _Resp(self.defer_status)
                raise TimeoutError("timed out https://h/remote.php/dav/files/u/")
            return self._move(rel, kw["headers"])
        raise AssertionError(f"unexpected {method}")

    def _move(self, rel: str, headers: dict) -> _Resp:
        if self.before_move is not None:
            self.before_move(rel)
        assert headers["Destination"].startswith(self.base), headers["Destination"]
        dst = unquote(headers["Destination"][len(self.base):])
        assert headers["Overwrite"] == "F"
        if self.fail_move:
            return _Resp(500 if self.fail_move is True else self.fail_move)
        if not self.exists(rel):
            return _Resp(404)
        if self.exists(dst):
            return _Resp(412)
        parent = dst.rsplit("/", 1)[0] if "/" in dst else ""
        if parent and parent not in self.dirs:
            return _Resp(409)
        for key in sorted(k for k in [*self.files, *self.dirs] if k == rel or k.startswith(rel + "/")):
            new = dst + key[len(rel):]
            if key in self.files:
                self.files[new] = self.files.pop(key)
            else:
                self.dirs.discard(key)
                self.dirs.add(new)
        for sh in self.shares:  # a share follows the file
            root = self.share_root
            if sh["path"] == root + rel or sh["path"].startswith(root + rel + "/"):
                sh["path"] = root + dst + sh["path"][len(root) + len(rel):]
        if self.after_move is not None:
            self.after_move(dst)
        self.move_count += 1
        timed_out = self.timeout_on_moves is None or self.move_count in self.timeout_on_moves
        if self.timeout_after_move and timed_out:
            self.propfind_dead = self.timeout_after_move == "dead"
            raise TimeoutError("timed out https://h/remote.php/dav/files/u/")
        if self.status_after_move is not None:
            self.propfind_dead = self.dead_after_status
            return _Resp(self.status_after_move)
        return _Resp(201)

    def complete_deferred(self) -> None:
        assert self.deferred is not None
        self.defer_move = False
        rel, headers = self.deferred
        self.deferred = None
        self._move(rel, headers)

    def _ocs(self, method, url, **kw):
        if method == "GET":
            return _Resp(200, body={"ocs": {"meta": {"statuscode": 200}, "data": [dict(s) if isinstance(s, dict) else s for s in self.shares]}})
        if method == "POST":
            self.posted.append(kw.get("data"))
            return _Resp(200, body={"ocs": {"meta": {"statuscode": 200}, "data": {"url": "https://h/s/TOK", "token": "TOK"}}})
        assert method == "DELETE"
        if self.fail_share_delete_after is not None and self._deleted_shares >= self.fail_share_delete_after:
            return _Resp(500)
        sid = url.rsplit("/", 1)[1]
        self.shares = [s for s in self.shares if s["id"] != sid]
        self._deleted_shares += 1
        return _Resp(200, body={"ocs": {"meta": {"statuscode": 200}}})

    def dav_methods(self) -> list[str]:
        return [m for m, u, _ in self.calls if "/remote.php/dav/" in u]


@pytest.fixture()
def acl():
    return Acl(
        users={
            "alice": {"grants": {"p": "owner", "q": "owner"}},
            "carl": {"grants": {"p": "collaborator"}},
            "cora": {"grants": {"p": "collaborator"}},
            "rae": {"grants": {"p": "reader"}},
            "qowner": {"grants": {"q": "owner"}},
        },
        projects={"p": {"vault": "/nonexistent"}, "q": {"vault": "/nonexistent"}},
    )


@pytest.fixture()
def nc():
    return _Nc()


@pytest.fixture()
def ad(nc):
    return WebDavFilesAdapter(BASE, "u", "pw", _http=nc)


@pytest.fixture()
def trash(tmp_path):
    return TrashStore(tmp_path / "trash.db")


def mv(acl, ad, trash, user, src, dst, **kw):
    return t.nc_files_move(acl, user, "p", src, dst, _files=ad, _trash=trash, **kw)


def rm(acl, ad, trash, user, path, reason="cleanup", **kw):
    return t.nc_files_delete(acl, user, "p", path, reason, _files=ad, _trash=trash, **kw)


# ---------------------------------------------------------------- acceptance

def test_delete_goes_to_trash_with_purge_after_14_days(acl, ad, nc, trash):
    nc.put("docs/a.md", b"hello")
    out = rm(acl, ad, trash, "carl", "/docs/a.md", "old draft")
    assert out["deleted"] is True
    assert "docs/a.md" not in nc.files
    items = t.trash_list(acl, "carl", "p", _trash=trash)
    assert [i["trash_id"] for i in items] == [out["trash_id"]]
    deleted = datetime.strptime(items[0]["deleted_at"], "%Y-%m-%dT%H:%M:%SZ")
    purge = datetime.strptime(items[0]["purge_after"], "%Y-%m-%dT%H:%M:%SZ")
    assert purge - deleted == timedelta(days=14)
    assert items[0]["reason"] == "old draft"
    assert items[0]["deleted_by"] == "carl"
    assert items[0]["original_path"] == "/docs/a.md"


def test_restore_gives_identical_bytes(acl, ad, nc, trash):
    raw = bytes(range(256))
    nc.put("docs/a.bin", raw)
    out = rm(acl, ad, trash, "carl", "/docs/a.bin")
    res = t.trash_restore(acl, "carl", "p", out["trash_id"], _files=ad, _trash=trash)
    assert res["restored"] is True
    assert nc.files["docs/a.bin"] == raw
    assert t.trash_list(acl, "carl", "p", _trash=trash) == []


def test_move_moves_and_reports(acl, ad, nc, trash):
    nc.put("a/x.md", b"1")
    out = mv(acl, ad, trash, "carl", "/a/x.md", "/b/c/y.md")
    assert nc.files["b/c/y.md"] == b"1"
    assert "a/x.md" not in nc.files
    assert out["from"] == "/a/x.md"
    assert out["to"] == "/b/c/y.md"


def test_other_projects_trash_never_visible_or_restorable(acl, ad, nc, trash):
    nc.put("a.md", b"1")
    out = rm(acl, ad, trash, "alice", "/a.md")
    assert t.trash_list(acl, "qowner", "q", _trash=trash) == []
    with pytest.raises(ValueError, match="no such trash entry"):
        t.trash_restore(acl, "qowner", "q", out["trash_id"], _files=ad, _trash=trash)
    assert "a.md" not in nc.files


# ------------------------------------------------------------- .trash guard

TRASH_VARIANTS = [
    ".trash/x", ".TRASH/x", ".Trash/x", "/.trash/x", "//.trash/x", ".trash", " .trash/x", ".trash /x",
    ".trash./x", "．trash/x", ".tra​sh/x", ".trash:stream/x", "a/../.trash/x", "\\.trash\\x", ".trash\\x",
    ".trash/x",
]


@pytest.mark.parametrize("bad", TRASH_VARIANTS)
def test_trash_unreachable_through_every_adapter_method(ad, nc, bad):
    nc.put(".trash/20260101T000000Z-aaaa/x", b"secret")
    calls = [
        lambda: ad.read_file(bad), lambda: ad.read_binary(bad), lambda: ad.write_file(bad, "z"),
        lambda: ad.write_binary(bad, b"z"), lambda: ad.put_stream(bad, io.BytesIO(b"z"), 1), lambda: ad.list_files(bad), lambda: ad.search_files("s", bad),
        lambda: ad.move(bad, "ok.md"), lambda: ad.move("ok.md", bad), lambda: ad.stat(bad), lambda: ad.walk_tree(bad),
        lambda: ad.list_shares(bad), lambda: ad.create_share_link(bad, expire_days=3),
        lambda: ad.move_to_trash(bad, ".trash/s/x"), lambda: ad.restore_from_trash(".trash/s/x", bad),
    ]
    for call in calls:
        with pytest.raises(ValueError):
            call()
    assert [m for m in nc.calls if m[0] in ("PUT", "MOVE", "GET")] == []


def test_trash_hidden_from_root_listing_walk_and_search(ad, nc):
    nc.put("a.md", b"needle")
    nc.put(".trash/20260101T000000Z-aaaa/b.md", b"needle")
    assert [e["name"] for e in ad.list_files("/")] == ["a.md"]
    assert [e["path"] for e in ad.iter_tree("/", allow_root=True)] == ["a.md"]
    assert [r["path"] for r in ad.search_files("needle")] == ["/a.md"]
    assert [e["path"] for e in ad.walk_tree("/", allow_root=True)] == ["a.md"]


@pytest.mark.parametrize("bad", [".trash/x", ".TRASH/x", "//.trash/x", ".trash\\x", "a/../.trash/x", "．trash/x"])
def test_trash_unreachable_through_every_tool(acl, ad, nc, trash, bad):
    nc.put("ok.md", b"1")
    nc.put(".trash/20260101T000000Z-aaaa/x", b"secret")
    before = dict(nc.files)
    for call in (
        lambda: t_nc.nc_files_read(acl, "carl", "p", bad, _files=ad),
        lambda: t_nc.nc_files_write(acl, "carl", "p", bad, "z", _files=ad),
        lambda: t_nc.nc_files_read_binary(acl, "carl", "p", bad, _files=ad),
        lambda: t_nc.nc_files_list(acl, "carl", "p", bad, _files=ad),
        lambda: t_nc.nc_files_search(acl, "carl", "p", "s", bad, _files=ad),
        lambda: t_nc.nc_share_link(acl, "alice", "p", bad, _files=ad),
        lambda: mv(acl, ad, trash, "carl", bad, "ok2.md"),
        lambda: mv(acl, ad, trash, "carl", "ok.md", bad),
        lambda: rm(acl, ad, trash, "carl", bad),
        lambda: t.trash_restore(acl, "carl", "p", "0" * 16, bad, _files=ad, _trash=trash),
    ):
        with pytest.raises((ValueError, AccessDenied)):
            call()
    assert nc.files == before


def test_restore_to_path_inside_trash_refused(acl, ad, nc, trash):
    nc.put("a.md", b"1")
    out = rm(acl, ad, trash, "carl", "/a.md")
    with pytest.raises(ValueError, match="reserved path"):
        t.trash_restore(acl, "carl", "p", out["trash_id"], ".Trash/y", _files=ad, _trash=trash)


def test_trash_never_indexed(monkeypatch):
    assert server._index_nc_files_write(None, "u", "p", (".TRASH/x", "text"), {}, None) is None
    assert server._index_nc_files_write(None, "u", "p", ("ok.md", "text"), {}, None) is not None


# ------------------------------------------------------------------- move

def test_move_into_itself_and_same_and_root_refused(acl, ad, nc, trash):
    nc.put("d/f.md", b"1")
    for src, dst in (("d", "d/sub"), ("d/f.md", "d/f.md")):
        with pytest.raises(ValueError, match="same|inside"):
            mv(acl, ad, trash, "carl", src, dst)
    for bad in ("", "/", "//"):
        with pytest.raises(ValueError, match="invalid path"):
            mv(acl, ad, trash, "carl", bad, "x")
        with pytest.raises(ValueError, match="invalid path"):
            rm(acl, ad, trash, "carl", bad)
    assert nc.files == {"d/f.md": b"1"}


def test_move_refuses_existing_target_without_overwrite(acl, ad, nc, trash):
    nc.put("a.md", b"new")
    nc.put("b.md", b"old")
    with pytest.raises(ValueError, match="already exists"):
        mv(acl, ad, trash, "carl", "a.md", "b.md")
    assert nc.files["b.md"] == b"old"
    assert nc.files["a.md"] == b"new"


def test_overwrite_puts_old_target_in_trash_first(acl, ad, nc, trash):
    nc.put("a.md", b"new")
    nc.put("b.md", b"old")
    out = mv(acl, ad, trash, "carl", "a.md", "b.md", overwrite=True)
    assert nc.files["b.md"] == b"new"
    items = t.trash_list(acl, "carl", "p", _trash=trash)
    assert [i["trash_id"] for i in items] == [out["replaced_trash_id"]]
    assert items[0]["original_path"] == "/b.md"
    t.trash_restore(acl, "carl", "p", out["replaced_trash_id"], "b-old.md", _files=ad, _trash=trash)
    assert nc.files["b-old.md"] == b"old"


def test_overwrite_only_file_over_file(acl, ad, nc, trash):
    nc.put("a/x.md", b"1")
    nc.put("b/y.md", b"2")
    with pytest.raises(ValueError, match="overwrite only"):
        mv(acl, ad, trash, "carl", "a", "b", overwrite=True)
    assert nc.files == {"a/x.md": b"1", "b/y.md": b"2"}


def test_every_move_carries_overwrite_f_and_adapter_has_no_delete(acl, ad, nc, trash):
    nc.put("a.md", b"1")
    nc.put("b.md", b"2")
    nc.put("c/d.md", b"3")
    mv(acl, ad, trash, "carl", "a.md", "b.md", overwrite=True)
    rm(acl, ad, trash, "carl", "/c", recursive=True, expected_count=1)
    moves = [h for m, _u, h in nc.calls if m == "MOVE"]
    assert moves
    assert {h["Overwrite"] for h in moves} == {"F"}
    assert "DELETE" not in nc.dav_methods()
    assert not hasattr(ad, "delete")
    assert not hasattr(ad, "delete_file")


def test_move_reports_shares_without_secrets_and_share_follows(acl, ad, nc, trash):
    nc.put("a.md", b"1")
    nc.add_share("a.md", "2026-12-24 00:00:00")
    out = mv(acl, ad, trash, "carl", "a.md", "z/a.md")
    assert out["shares"] == {"count": 1, "public": 1, "user": 0, "group": 0, "email": 0, "other": 0, "expires": ["2026-12-24"]}
    assert "TOK" not in json.dumps(out)
    assert nc.shares[0]["path"] == "/z/a.md"
    assert "DELETE" not in [m for m, _u, _h in nc.calls]


def test_move_reports_references_with_caps(acl, ad, nc, trash):
    nc.put("a.md", b"1")
    nc.put("notes/n.md", b"see /a.md for details")
    nc.put("notes/other.md", b"nothing")
    nc.put("notes/big.md", b"a.md" + b"x" * 200_000)
    out = mv(acl, ad, trash, "carl", "a.md", "b.md", check_references=True)
    assert out["references"]["files"] == ["/notes/n.md"]
    assert out["references"]["partial"] is False


def test_reference_scan_marks_partial_at_hit_cap(acl, ad, nc, trash):
    nc.put("a.md", b"1")
    for i in range(t.REF_MAX_HITS + 5):
        nc.put(f"n/{i:03d}.md", b"mentions a.md")
    out = mv(acl, ad, trash, "carl", "a.md", "b.md", check_references=True)
    assert len(out["references"]["files"]) == t.REF_MAX_HITS
    assert out["references"]["partial"] is True


def test_reference_scan_off(acl, ad, nc, trash):
    nc.put("a.md", b"1")
    nc.put("n.md", b"a.md")
    out = mv(acl, ad, trash, "carl", "a.md", "b.md", check_references=False)
    assert out["references"]["files"] == []
    assert out["references"]["checked"] is False


def test_move_source_missing(acl, ad, trash):
    with pytest.raises(ValueError, match="not found"):
        mv(acl, ad, trash, "carl", "nope.md", "b.md")


def test_move_folder(acl, ad, nc, trash):
    nc.put("d/a.md", b"1")
    nc.put("d/s/b.md", b"2")
    mv(acl, ad, trash, "carl", "d", "e/d2")
    assert nc.files == {"e/d2/a.md": b"1", "e/d2/s/b.md": b"2"}


# ------------------------------------------------------------------ delete

def test_folder_delete_without_flags_does_nothing(acl, ad, nc, trash):
    for i in range(25):
        nc.put(f"d/f{i:02d}.md", b"1")
    out = rm(acl, ad, trash, "carl", "/d")
    assert out["deleted"] is False
    assert out["count"] == 25
    assert len(out["sample"]) == 20
    assert out["needs"] == "recursive=true and expected_count=25"
    assert len(nc.files) == 25
    assert t.trash_list(acl, "carl", "p", _trash=trash) == []


@pytest.mark.parametrize("kw", [{"recursive": True}, {"expected_count": 25}, {"recursive": True, "expected_count": 24},
                                {"recursive": True, "expected_count": 26}, {"recursive": False, "expected_count": 25}])
def test_folder_delete_needs_both_exact(acl, ad, nc, trash, kw):
    for i in range(25):
        nc.put(f"d/f{i:02d}.md", b"1")
    out = rm(acl, ad, trash, "carl", "/d", **kw)
    assert out["deleted"] is False
    assert len(nc.files) == 25


def test_folder_delete_with_exact_count(acl, ad, nc, trash):
    nc.put("d/a.md", b"1")
    nc.put("d/s/b.md", b"2")
    out = rm(acl, ad, trash, "carl", "/d", recursive=True, expected_count=2)
    assert out["deleted"] is True
    assert out["file_count"] == 2
    assert out["kind"] == "dir"
    t.trash_restore(acl, "carl", "p", out["trash_id"], _files=ad, _trash=trash)
    assert nc.files == {"d/a.md": b"1", "d/s/b.md": b"2"}


def test_delete_over_cap_fails_closed(acl, ad, nc, trash, monkeypatch):
    monkeypatch.setattr(fw, "MAX_TREE_ENTRIES", 5)
    for i in range(8):
        nc.put(f"d/f{i}.md", b"1")
    with pytest.raises(ValueError, match="too many entries"):
        rm(acl, ad, trash, "carl", "/d", recursive=True, expected_count=8)
    assert len(nc.files) == 8
    assert "MOVE" not in [m for m, _u, _h in nc.calls]


@pytest.mark.parametrize("reason", ["", "   ", None, 5, "x" * 501])
def test_reason_required_and_capped(acl, ad, nc, trash, reason):
    nc.put("a.md", b"1")
    with pytest.raises(ValueError, match="reason"):
        rm(acl, ad, trash, "carl", "a.md", reason)
    assert "a.md" in nc.files


def test_reason_500_ok(acl, ad, nc, trash):
    nc.put("a.md", b"1")
    assert rm(acl, ad, trash, "carl", "a.md", "x" * 500)["deleted"] is True


def test_delete_revokes_all_public_shares_including_below_folder(acl, ad, nc, trash):
    nc.put("d/a.md", b"1")
    nc.put("d/deep/er/b.md", b"2")
    nc.put("keep.md", b"3")
    nc.add_share("d")
    nc.add_share("d/deep/er/b.md", None)
    nc.add_share("d/a.md", share_type=0)
    keep = nc.add_share("keep.md")
    out = rm(acl, ad, trash, "carl", "d", recursive=True, expected_count=2)
    assert out["shares_revoked"]["count"] == 3
    assert [s["id"] for s in nc.shares] == [keep]
    dumped = json.dumps(t.trash_list(acl, "carl", "p", _trash=trash))
    assert "TOK" not in dumped
    assert "https" not in dumped


def test_file_delete_revokes_its_share(acl, ad, nc, trash):
    nc.put("a.md", b"1")
    nc.add_share("a.md")
    out = rm(acl, ad, trash, "carl", "a.md")
    assert out["shares_revoked"]["count"] == 1
    assert nc.shares == []


def test_share_revoke_failure_aborts_before_move_and_says_state(acl, ad, nc, trash):
    nc.put("d/a.md", b"1")
    nc.add_share("d/a.md")
    nc.add_share("d")
    nc.fail_share_delete_after = 1
    with pytest.raises(ValueError, match="1 of 2 share links were revoked"):
        rm(acl, ad, trash, "carl", "d", recursive=True, expected_count=1)
    assert "d/a.md" in nc.files
    assert t.trash_list(acl, "carl", "p", _trash=trash) == []


def test_move_failure_reports_state(acl, ad, nc, trash):
    nc.put("a.md", b"1")
    nc.add_share("a.md")
    nc.fail_move = True
    with pytest.raises(ValueError, match="1 share links were revoked; the move"):
        rm(acl, ad, trash, "carl", "a.md")
    assert "a.md" in nc.files
    assert t.trash_list(acl, "carl", "p", _trash=trash) == []


class _BrokenTrash(TrashStore):
    """The record is written (pending) but cannot be activated after the MOVE."""

    def activate(self, *a, **kw):
        raise RuntimeError(f"disk full {SECRET}")


class _NoInsertTrash(TrashStore):
    def add(self, **kw):
        raise RuntimeError(f"disk full {SECRET}")


def test_db_insert_failure_rolls_the_move_back(acl, ad, nc, tmp_path):
    nc.put("a/b.md", b"1")
    broken = _BrokenTrash(tmp_path / "broken.db")
    with pytest.raises(ValueError, match="rolled back") as exc:
        rm(acl, ad, broken, "carl", "a/b.md")
    assert nc.files == {"a/b.md": b"1"}
    assert SECRET not in str(exc.value)


# ----------------------------------------------------------------- protected

PROTECTED = ["decisions/x.md", "Decisions/x.md", "agent/notes.md", "docs/plan-approved.md", "docs/Plan-APPROVED.md", "docs/a-draft-2.md",
             "docs/x-approved/y.md"]


@pytest.mark.parametrize("path", PROTECTED)
def test_protected_source_needs_flag_move_and_delete(acl, ad, nc, trash, path):
    nc.put(path, b"1")
    with pytest.raises(ValueError, match="protected"):
        mv(acl, ad, trash, "carl", path, "free/moved.md")
    with pytest.raises(ValueError, match="protected"):
        rm(acl, ad, trash, "carl", path)
    assert path in nc.files
    assert mv(acl, ad, trash, "carl", path, "free/moved.md", protected=True)["protected"] is True
    assert "free/moved.md" in nc.files


@pytest.mark.parametrize("dst", ["decisions/new.md", "x/final-approved.md", "agent/z.md"])
def test_protected_destination_needs_flag(acl, ad, nc, trash, dst):
    nc.put("a.md", b"1")
    with pytest.raises(ValueError, match="protected"):
        mv(acl, ad, trash, "carl", "a.md", dst)
    assert "a.md" in nc.files


def test_protected_overwrite_target(acl, ad, nc, trash):
    nc.put("a.md", b"1")
    nc.put("x-approved.md", b"2")
    with pytest.raises(ValueError, match="protected"):
        mv(acl, ad, trash, "carl", "a.md", "x-approved.md", overwrite=True)
    assert nc.files["x-approved.md"] == b"2"


def test_protected_file_inside_deleted_folder(acl, ad, nc, trash):
    nc.put("d/ok.md", b"1")
    nc.put("d/final-approved.md", b"2")
    with pytest.raises(ValueError, match="protected"):
        rm(acl, ad, trash, "carl", "d", recursive=True, expected_count=2)
    assert len(nc.files) == 2
    assert rm(acl, ad, trash, "carl", "d", recursive=True, expected_count=2, protected=True)["deleted"] is True


@pytest.mark.parametrize("flag", [1, "yes", None, "true"])
def test_flags_must_be_real_booleans(acl, ad, nc, trash, flag):
    nc.put("decisions/x.md", b"1")
    with pytest.raises(ValueError, match="true or false"):
        rm(acl, ad, trash, "carl", "decisions/x.md", protected=flag)
    with pytest.raises(ValueError, match="true or false"):
        mv(acl, ad, trash, "carl", "decisions/x.md", "y.md", overwrite=flag)


def test_restore_to_other_path_cannot_enter_protected(acl, ad, nc, trash):
    nc.put("a.md", b"1")
    out = rm(acl, ad, trash, "carl", "a.md")
    with pytest.raises(ValueError, match="protected"):
        t.trash_restore(acl, "carl", "p", out["trash_id"], "decisions/a.md", _files=ad, _trash=trash)


# --------------------------------------------------------------------- roles

def test_reader_denied_everything(acl, ad, nc, trash):
    nc.put("a.md", b"1")
    with pytest.raises(AccessDenied):
        mv(acl, ad, trash, "rae", "a.md", "b.md")
    with pytest.raises(AccessDenied):
        rm(acl, ad, trash, "rae", "a.md")
    with pytest.raises(AccessDenied):
        t.trash_list(acl, "rae", "p", _trash=trash)
    with pytest.raises(AccessDenied):
        t.trash_restore(acl, "rae", "p", "0" * 16, _files=ad, _trash=trash)
    assert nc.files == {"a.md": b"1"}


def test_collaborator_restores_own_but_not_others_owner_restores_all(acl, ad, nc, trash):
    nc.put("a.md", b"1")
    nc.put("b.md", b"2")
    own = rm(acl, ad, trash, "carl", "a.md")["trash_id"]
    other = rm(acl, ad, trash, "cora", "b.md")["trash_id"]
    with pytest.raises(AccessDenied):
        t.trash_restore(acl, "carl", "p", other, _files=ad, _trash=trash)
    assert "b.md" not in nc.files
    assert t.trash_restore(acl, "carl", "p", own, _files=ad, _trash=trash)["restored"] is True
    assert t.trash_restore(acl, "alice", "p", other, _files=ad, _trash=trash)["restored"] is True
    assert set(nc.files) == {"a.md", "b.md"}


def test_restore_occupied_target_refused_and_entry_stays_active(acl, ad, nc, trash):
    nc.put("a.md", b"old")
    tid = rm(acl, ad, trash, "carl", "a.md")["trash_id"]
    nc.put("a.md", b"newer")
    with pytest.raises(ValueError, match="occupied"):
        t.trash_restore(acl, "carl", "p", tid, _files=ad, _trash=trash)
    assert nc.files["a.md"] == b"newer"
    assert len(t.trash_list(acl, "carl", "p", _trash=trash)) == 1


def test_restore_twice_second_fails(acl, ad, nc, trash):
    nc.put("a.md", b"1")
    tid = rm(acl, ad, trash, "carl", "a.md")["trash_id"]
    t.trash_restore(acl, "carl", "p", tid, _files=ad, _trash=trash)
    with pytest.raises(ValueError, match="no such trash entry"):
        t.trash_restore(acl, "carl", "p", tid, _files=ad, _trash=trash)


@pytest.mark.parametrize("bad", ["", "../x", "ZZZ", None, 5, "0" * 17, "0" * 16])
def test_bad_trash_ids_fail_closed(acl, ad, trash, bad):
    with pytest.raises(ValueError, match="no such trash entry"):
        t.trash_restore(acl, "alice", "p", bad, _files=ad, _trash=trash)


def test_forged_trash_record_path_outside_trash_refused(acl, ad, nc, trash):
    nc.put("victim.md", b"precious")
    trash.add(
        trash_id="a" * 16, project="p", store="nextcloud", original_path="/restored.md", trash_path="victim.md", kind="file",
        file_count=1, deleted_by="carl", client_id="", reason="x", shares_revoked={},
    )
    with pytest.raises(ValueError):
        t.trash_restore(acl, "carl", "p", "a" * 16, _files=ad, _trash=trash)
    assert nc.files == {"victim.md": b"precious"}


@pytest.mark.parametrize(("limit", "offset"), [(0, 0), (501, 0), (-1, 0), (10, -1), (True, 0), ("5", 0)])
def test_trash_list_paging_validated(acl, trash, limit, offset):
    with pytest.raises(ValueError, match="out of range"):
        t.trash_list(acl, "carl", "p", limit, offset, _trash=trash)


def test_trash_list_paging(acl, ad, nc, trash):
    for i in range(5):
        nc.put(f"f{i}.md", b"1")
        rm(acl, ad, trash, "carl", f"f{i}.md")
    assert len(t.trash_list(acl, "carl", "p", 2, 0, _trash=trash)) == 2
    assert len(t.trash_list(acl, "carl", "p", 10, 3, _trash=trash)) == 2


def test_client_id_recorded_from_server_side(acl, ad, nc, trash):
    nc.put("a.md", b"1")
    t.nc_files_delete(acl, "carl", "p", "a.md", "r", _files=ad, _trash=trash, _client_id="claude-desktop")
    assert t.trash_list(acl, "carl", "p", _trash=trash)[0]["client_id"] == "claude-desktop"


def test_purge_after_is_server_side_only(trash):
    import inspect

    assert "purge_after" not in inspect.signature(TrashStore.add).parameters
    assert "purge_after" not in inspect.signature(t.nc_files_delete).parameters


# ------------------------------------------------------- error text / audit

def test_errors_never_contain_argument_values(acl, ad, nc, trash):
    nc.put("a.md", b"1")
    attempts = [
        lambda: mv(acl, ad, trash, "carl", f"{SECRET}.md", "b.md"),
        lambda: mv(acl, ad, trash, "carl", "a.md", f"x/../{SECRET}"),
        lambda: mv(acl, ad, trash, "carl", "a.md", f".trash/{SECRET}"),
        lambda: mv(acl, ad, trash, "carl", f"{SECRET}\x00", "b.md"),
        lambda: mv(acl, ad, trash, "carl", "a.md", f"decisions/{SECRET}"),
        lambda: rm(acl, ad, trash, "carl", f"{SECRET}.md"),
        lambda: rm(acl, ad, trash, "carl", f"..\\{SECRET}"),
        lambda: rm(acl, ad, trash, "carl", "a.md", SECRET * 40),
        lambda: rm(acl, ad, trash, "carl", f"decisions/{SECRET}"),
        lambda: t.trash_restore(acl, "carl", "p", SECRET, _files=ad, _trash=trash),
        lambda: t.trash_restore(acl, "carl", "p", "0" * 16, f".trash/{SECRET}", _files=ad, _trash=trash),
    ]
    for call in attempts:
        with pytest.raises(ValueError) as exc:
            call()
        assert SECRET not in str(exc.value)
        assert "https://" not in str(exc.value)


def test_backend_transport_error_text_is_not_leaked(acl, nc, trash):
    class Boom:
        def request(self, method, url, **kw):
            raise OSError(f"connection to {url} failed for user u")

    ad = WebDavFilesAdapter(BASE, "u", "pw", _http=Boom())
    with pytest.raises(ValueError) as exc:
        mv(acl, ad, trash, "carl", "a.md", "b.md")
    assert "https://" not in str(exc.value)
    assert "remote.php" not in str(exc.value)


def test_audit_logs_no_content_or_reason(acl, ad, nc, trash, tmp_path, monkeypatch):
    from memaix_gateway.safety.audit import AuditLog

    audit = AuditLog.for_path(tmp_path / "audit.db")
    monkeypatch.setattr(server, "_get_audit", lambda: audit)
    monkeypatch.setattr(server, "_get_timeline", lambda: pytest.fail("recorded"))
    monkeypatch.setattr(server, "_maybe_record_timeline", lambda *a, **k: None)
    monkeypatch.setattr(server, "_maybe_index_for_search", lambda *a, **k: None)
    nc.put("a.md", SECRET.encode())
    server._audited("carl", "p", "nc_files_delete", t.nc_files_delete, acl, "carl", "p", "a.md", f"why {SECRET}", _files=ad, _trash=trash)
    with pytest.raises(ValueError):
        server._audited("carl", "p", "nc_files_move", t.nc_files_move, acl, "carl", "p", f"{SECRET}.md", "b.md", _files=ad, _trash=trash)
    rows = audit.tail(10)
    assert len(rows) == 2
    assert SECRET not in json.dumps(rows, default=str)


# ------------------------------------------------------- timeline / undo / index

def test_timeline_inverses():
    summ, inv = TOOL_HANDLERS["nc_files_move"]
    res = {"moved": True, "from": "/a.md", "to": "/b.md", "protected": True}
    assert inv((), {}, res) == {"tool": "nc_files_move", "args": {"from_path": "/b.md", "to_path": "/a.md", "protected": True}}
    assert "/a.md" in summ((), {}, res)
    assert inv((), {}, {"moved": False}) is None
    _, dinv = TOOL_HANDLERS["nc_files_delete"]
    assert dinv((), {}, {"deleted": True, "trash_id": "ab" * 8}) == {"tool": "trash_restore", "args": {"trash_id": "ab" * 8}}
    assert dinv((), {}, {"deleted": False, "count": 3}) is None


def test_dry_run_delete_not_recorded_in_timeline(monkeypatch):
    rec = []
    monkeypatch.setattr(server, "_get_timeline", lambda: type("T", (), {"record": lambda self, *a: rec.append(a)})())
    server._maybe_record_timeline("u", "p", "nc_files_delete", (), {}, {"deleted": False, "count": 3})
    assert rec == []
    server._maybe_record_timeline("u", "p", "nc_files_delete", (), {}, {"deleted": True, "trash_id": "ab" * 8, "original_path": "/a"})
    assert len(rec) == 1


def test_undo_delete_and_move_via_timeline(acl, ad, nc, trash, tmp_path, monkeypatch):
    from memaix_gateway.timeline.store import ActionsStore
    from memaix_gateway.timeline.undo import undo

    tl = ActionsStore.for_path(tmp_path / "tl.db")
    monkeypatch.setattr(server, "_get_timeline", lambda: tl)
    monkeypatch.setattr(server, "_get_nc_files", lambda project, user: ad)
    monkeypatch.setattr(server, "_get_trash", lambda: trash)
    monkeypatch.setattr(server, "_maybe_index_for_search", lambda *a, **k: None)
    nc.put("a.md", b"1")
    res = t.nc_files_move(acl, "carl", "p", "a.md", "b.md", _files=ad, _trash=trash)
    server._maybe_record_timeline("carl", "p", "nc_files_move", ("a.md", "b.md"), {}, res)
    act = tl.list(["p"], 10)[0]
    assert act["reversible"] is True
    assert undo(tl, acl, "carl", act["id"])["ok"] is True
    assert "a.md" in nc.files
    dres = t.nc_files_delete(acl, "carl", "p", "a.md", "r", _files=ad, _trash=trash)
    server._maybe_record_timeline("carl", "p", "nc_files_delete", ("a.md", "r"), {}, dres)
    dact = next(a for a in tl.list(["p"], 10) if a["tool"] == "nc_files_delete")
    assert "a.md" not in nc.files
    assert undo(tl, acl, "carl", dact["id"])["ok"] is True
    assert "a.md" in nc.files
    # another collaborator may not use the undo as a back door to restore it
    dres2 = t.nc_files_delete(acl, "carl", "p", "a.md", "r", _files=ad, _trash=trash)
    server._maybe_record_timeline("carl", "p", "nc_files_delete", ("a.md", "r"), {}, dres2)
    dact2 = next(a for a in tl.list(["p"], 10) if a["tool"] == "nc_files_delete" and a["status"] == "done")
    with pytest.raises(AccessDenied):
        undo(tl, acl, "cora", dact2["id"])
    assert "a.md" not in nc.files
    assert undo(tl, acl, "carl", dact2["id"])["ok"] is True


def test_search_index_follows_move_and_delete(acl, ad, nc, trash, tmp_path, monkeypatch):
    store = EmbeddingStore.for_path(tmp_path / "idx.db")
    monkeypatch.setattr(server, "_get_search_store", lambda: store)
    monkeypatch.setattr(server, "_get_search_embedder", lambda: None)
    monkeypatch.setattr(server, "_get_nc_files", lambda project, user: ad)
    nc.put("d/a.md", b"alpha text")
    from memaix_gateway.search.index import index_upsert

    index_upsert(store, None, "p", "nc_file", "/d/a.md", "/d/a.md", "alpha text")
    index_upsert(store, None, "p", "nc_file", "d/s/b.md", "d/s/b.md", "beta")
    nc.put("d/s/b.md", b"beta")
    res = t.nc_files_move(acl, "carl", "p", "d", "e", _files=ad, _trash=trash)
    server._maybe_index_for_search("carl", "p", "nc_files_move", ("d", "e"), {}, res)
    assert sorted(store.refs("p", "nc_file")) == ["/e/a.md", "e/s/b.md"]
    dres = t.nc_files_delete(acl, "carl", "p", "e", "r", recursive=True, expected_count=2, _files=ad, _trash=trash)
    server._maybe_index_for_search("carl", "p", "nc_files_delete", ("e", "r"), {}, dres)
    assert store.refs("p", "nc_file") == []


def test_server_registers_tools_and_catalog():
    names = server.all_tool_names()
    assert {"nc_files_move", "nc_files_delete", "trash_list", "trash_restore"} <= names


def test_share_listing_asks_for_reshares(acl, ad, nc, trash):
    nc.put("a.md", b"1")
    rm(acl, ad, trash, "carl", "a.md")
    assert nc.ocs_params == [{"reshares": "true"}, {"reshares": "true"}]  # before the move and the re-check after it


def test_refused_undo_does_not_consume_the_action(acl, ad, nc, trash, tmp_path, monkeypatch):
    from memaix_gateway.timeline.store import ActionsStore
    from memaix_gateway.timeline.undo import undo

    tl = ActionsStore.for_path(tmp_path / "tl2.db")
    monkeypatch.setattr(server, "_get_nc_files", lambda project, user: ad)
    monkeypatch.setattr(server, "_get_trash", lambda: trash)
    nc.put("a.md", b"1")
    dres = t.nc_files_delete(acl, "carl", "p", "a.md", "r", _files=ad, _trash=trash)
    tl.record("carl", "p", "nc_files_delete", "x", {"tool": "trash_restore", "args": {"trash_id": dres["trash_id"]}})
    action = tl.list(["p"], 10)[0]
    with pytest.raises(AccessDenied):
        undo(tl, acl, "cora", action["id"])
    assert undo(tl, acl, "carl", action["id"])["ok"] is True
    assert "a.md" in nc.files


def test_through_the_real_server_wrappers(acl, ad, nc, trash, tmp_path, monkeypatch):
    from memaix_gateway.safety.audit import AuditLog
    from memaix_gateway.search.index import index_upsert
    from memaix_gateway.timeline.store import ActionsStore

    AuditLog._clear_instances()
    store = EmbeddingStore.for_path(tmp_path / "idx2.db")
    monkeypatch.setattr(server, "_acl", acl)
    monkeypatch.setattr(server, "_audit", AuditLog.for_path(tmp_path / "audit2.db"))
    monkeypatch.setattr(server, "_timeline_store", ActionsStore.for_path(tmp_path / "tl3.db"))
    monkeypatch.setattr(server, "_search_store", store)
    monkeypatch.setattr(server, "_search_embedder", None)
    monkeypatch.setattr(server, "_search_embedder_loaded", True)
    monkeypatch.setattr(server, "_trash_store", trash)
    monkeypatch.setattr(server, "_get_nc_files", lambda project, user: ad)
    monkeypatch.setenv("MEMAIX_USER", "carl")
    server._rate_limiter._windows.clear()
    nc.put("d/a.md", b"alpha")
    index_upsert(store, None, "p", "nc_file", "d/a.md", "d/a.md", "alpha")

    moved = server.nc_files_move("p", "d/a.md", "e/a.md")
    assert moved["moved"] is True
    assert store.refs("p", "nc_file") == ["e/a.md"]
    gone = server.nc_files_delete("p", "e/a.md", "not needed")
    assert gone["deleted"] is True
    assert store.refs("p", "nc_file") == []
    assert [i["trash_id"] for i in server.trash_list("p")] == [gone["trash_id"]]
    tools = [e["tool"] for e in server._get_audit().tail(20)]
    assert {"nc_files_move", "nc_files_delete", "trash_list"} <= set(tools)
    actions = server.timeline_list("p")
    assert {a["tool"] for a in actions} == {"nc_files_move", "nc_files_delete"}
    assert all(a["reversible"] for a in actions)
    delete_action = next(a for a in actions if a["tool"] == "nc_files_delete")
    assert server.timeline_undo(delete_action["id"])["ok"] is True
    assert "e/a.md" in nc.files
    assert server.trash_list("p") == []
    # a reader going through the wrapper is refused
    monkeypatch.setenv("MEMAIX_USER", "rae")
    with pytest.raises(AccessDenied):
        server.nc_files_delete("p", "e/a.md", "nope")
    assert "e/a.md" in nc.files


# ======================================================== review round (Simon) ==
# A / F: shares found across unicode forms, type 4 revoked, re-check after the MOVE

import unicodedata  # noqa: E402


def _nfc(s: str) -> str:
    return unicodedata.normalize("NFC", s)


class _NfcNc(_Nc):
    """Like real Nextcloud: incoming DAV paths are stored/looked up as NFC."""

    def request(self, method, url, **kw):
        if url.startswith(BASE):
            url = BASE + quote(_nfc(unquote(url[len(BASE):])), safe="/")
        headers = kw.get("headers")
        if headers and "Destination" in headers:
            kw = {**kw, "headers": {**headers, "Destination": BASE + quote(_nfc(unquote(headers["Destination"][len(BASE):])), safe="/")}}
        return super().request(method, url, **kw)


@pytest.fixture()
def ncu():
    return _NfcNc()


@pytest.fixture()
def adu(ncu):
    return WebDavFilesAdapter(BASE, "u", "pw", _http=ncu)


def test_list_shares_matches_across_unicode_forms(ad, nc):
    nfc = _nfc("Åsa/rapport.md")
    nc.add_share(nfc)
    found = ad.list_shares(unicodedata.normalize("NFD", nfc))
    assert len(found) == 1


def test_list_shares_matches_nfd_share_path_and_trailing_slash(ad, nc):
    nc.add_share(unicodedata.normalize("NFD", "Åsa") + "/")
    found = ad.list_shares("Åsa")
    assert len(found) == 1


def test_list_shares_lists_every_share_type_with_a_kind(ad, nc):
    for share_type in (3, 4, 0, 1, 6):
        nc.add_share("a.md", share_type=share_type)
    found = ad.list_shares("a.md")
    assert [s["kind"] for s in found] == ["public", "email", "user", "group", "other"]


def test_delete_with_nfd_path_still_revokes_the_share(acl, adu, ncu, trash):
    nfc = _nfc("Åsa/rapport.md")
    ncu.put(nfc, b"1")
    ncu.add_share(nfc)
    out = rm(acl, adu, trash, "carl", unicodedata.normalize("NFD", nfc))
    assert out["shares_revoked"]["count"] == 1
    assert ncu.shares == []


def test_move_reports_shares_across_unicode_forms(acl, adu, ncu, trash):
    nfc = _nfc("Åsa/rapport.md")
    ncu.put(nfc, b"1")
    ncu.add_share(nfc)
    out = mv(acl, adu, trash, "carl", unicodedata.normalize("NFD", nfc), "Åsa/ny.md")
    assert out["shares"]["count"] == 1


def test_delete_revokes_every_share_type_and_counts_per_type(acl, ad, nc, trash):
    nc.put("a.md", b"1")
    for share_type in (3, 3, 4, 0, 1, 6):
        nc.add_share("a.md", share_type=share_type)
    out = rm(acl, ad, trash, "carl", "a.md")
    summary = out["shares_revoked"]
    assert summary["count"] == 6
    assert (summary["public"], summary["email"], summary["user"], summary["group"], summary["other"]) == (2, 1, 1, 1, 1)
    assert nc.shares == []


def test_user_share_on_a_folder_is_revoked_on_delete(acl, ad, nc, trash):
    nc.put("d/sub/a.md", b"1")
    nc.add_share("d", share_type=0)
    nc.add_share("d/sub/a.md", share_type=1)
    out = rm(acl, ad, trash, "carl", "d", recursive=True, expected_count=1)
    assert out["shares_revoked"]["user"] == 1
    assert out["shares_revoked"]["group"] == 1
    assert nc.shares == []


def test_share_of_the_parent_folder_is_not_touched(acl, ad, nc, trash):
    nc.put("d/a.md", b"1")
    nc.add_share("d", share_type=0)
    nc.add_share("d/a.md", share_type=3)
    rm(acl, ad, trash, "carl", "d/a.md")
    assert [s["path"] for s in nc.shares] == ["/d"]


def _late_share(nc, share_type=3):
    """A public link that appears AFTER the first listing (a race with another user)."""
    done = []

    def hook(dst):
        if not done:
            done.append(1)
            nc.add_share(dst, share_type=share_type)

    nc.after_move = hook


def test_public_share_appearing_during_the_move_is_revoked_afterwards(acl, ad, nc, trash):
    nc.put("a.md", b"1")
    _late_share(nc)
    out = rm(acl, ad, trash, "carl", "a.md")
    assert nc.shares == []
    assert out["shares_revoked"]["count"] == 1


def test_late_share_that_cannot_be_revoked_moves_the_object_back(acl, ad, nc, trash):
    nc.put("a.md", b"1")
    _late_share(nc)
    nc.fail_share_delete_after = 0
    with pytest.raises(ValueError, match="share links could not be verified") as exc:
        rm(acl, ad, trash, "carl", "a.md")
    assert "a.md" in nc.files
    assert t.trash_list(acl, "carl", "p", _trash=trash) == []
    assert ".trash" not in str(exc.value)


def test_late_user_share_is_also_revoked_after_the_move(acl, ad, nc, trash):
    nc.put("a.md", b"1")
    _late_share(nc, share_type=0)
    out = rm(acl, ad, trash, "carl", "a.md")
    assert nc.shares == []
    assert out["shares_revoked"]["user"] == 1


def test_late_folder_share_below_is_found_with_subfiles(acl, ad, nc, trash):
    nc.put("d/sub/a.md", b"1")
    _late_share(nc, share_type=4)
    rm(acl, ad, trash, "carl", "d", recursive=True, expected_count=1)
    assert nc.shares == []


def test_unverifiable_share_state_after_the_move_moves_the_object_back(acl, ad, nc, trash, monkeypatch):
    nc.put("a.md", b"1")

    def boom(*a, **k):
        raise fw.AdapterError("share listing failed (HTTP 500)")

    monkeypatch.setattr(ad, "list_trash_shares", boom)
    with pytest.raises(ValueError, match="share links could not be verified"):
        rm(acl, ad, trash, "carl", "a.md")
    assert "a.md" in nc.files
    assert t.trash_list(acl, "carl", "p", _trash=trash) == []


def test_trash_share_listing_is_only_for_trash_paths(ad):
    with pytest.raises(ValueError):
        ad.list_trash_shares("docs/a.md")


# D: a timeout AFTER a successful MOVE must end in the true state, not "nothing was moved"

def test_move_uses_a_long_timeout_for_move_only(acl, ad, nc, trash):
    nc.put("d/a.md", b"1")
    mv(acl, ad, trash, "carl", "d", "e")
    move_timeouts = [to for m, to in nc.timeouts if m == "MOVE"]
    other = [to for m, to in nc.timeouts if m != "MOVE"]
    assert move_timeouts == [(10, 120)]
    assert (10, 120) not in other


def test_delete_timeout_after_successful_move_is_recorded(acl, ad, nc, trash):
    nc.put("a.md", b"1")
    nc.timeout_after_move = "ok"
    out = rm(acl, ad, trash, "carl", "a.md")
    assert out["deleted"] is True
    assert "a.md" not in nc.files
    assert [i["trash_id"] for i in t.trash_list(acl, "carl", "p", _trash=trash)] == [out["trash_id"]]


def test_delete_folder_timeout_after_successful_move_is_recorded(acl, ad, nc, trash):
    nc.put("d/a.md", b"1")
    nc.timeout_after_move = "ok"
    out = rm(acl, ad, trash, "carl", "d", recursive=True, expected_count=1)
    assert out["deleted"] is True
    assert len(t.trash_list(acl, "carl", "p", _trash=trash)) == 1


def test_delete_with_unknown_state_says_so_and_never_claims_nothing_moved(acl, ad, nc, trash):
    nc.put("a.md", b"1")
    nc.timeout_after_move = "dead"
    with pytest.raises(ValueError, match="uncertain") as exc:
        rm(acl, ad, trash, "carl", "a.md")
    assert "nothing was moved" not in str(exc.value)
    assert ".trash" not in str(exc.value)


@pytest.mark.parametrize("status", [408, 502, 503, 504, 520, 524])
def test_gateway_timeout_status_while_the_storage_finishes_the_move_later_is_uncertain(acl, ad, nc, trash, status):
    nc.put("a.md", b"1")
    nc.add_share("a.md")
    nc.defer_move = True
    nc.defer_status = status
    with pytest.raises(ValueError, match="uncertain") as exc:
        rm(acl, ad, trash, "carl", "a.md")
    assert "nothing was moved" not in str(exc.value)
    (row,) = _rows(trash)
    assert row["status"] == "pending"  # kept: the storage may still do it

    nc.complete_deferred()  # the storage finally does it
    assert [k for k in nc.files if k.startswith(".trash/")]
    _age(trash, row["id"], "deleted_at", 301)
    (entry,) = t.trash_list(acl, "carl", "p", _trash=trash)
    assert entry["original_path"] == "/a.md" and entry["status"] == "pending_stale"


@pytest.mark.parametrize("status", [400, 405, 500])
def test_definite_refusals_still_say_nothing_was_moved(acl, ad, nc, trash, status):
    nc.put("a.md", b"1")
    nc.fail_move = status
    with pytest.raises(ValueError, match="nothing was moved"):
        rm(acl, ad, trash, "carl", "a.md")
    assert "a.md" in nc.files


def test_delete_failed_move_still_says_nothing_was_moved(acl, ad, nc, trash):
    nc.put("a.md", b"1")
    nc.fail_move = True
    with pytest.raises(ValueError, match="nothing was moved"):
        rm(acl, ad, trash, "carl", "a.md")


def test_plain_move_timeout_after_success_reports_moved(acl, ad, nc, trash):
    nc.put("a.md", b"1")
    nc.timeout_after_move = "ok"
    out = mv(acl, ad, trash, "carl", "a.md", "b.md")
    assert out["moved"] is True
    assert "b.md" in nc.files


def test_plain_move_with_unknown_state_says_uncertain(acl, ad, nc, trash):
    nc.put("a.md", b"1")
    nc.timeout_after_move = "dead"
    with pytest.raises(ValueError, match="uncertain"):
        mv(acl, ad, trash, "carl", "a.md", "b.md")


def test_plain_move_failure_keeps_its_own_message(acl, ad, nc, trash):
    nc.put("a.md", b"1")
    nc.fail_move = True
    with pytest.raises(ValueError, match="HTTP 500"):
        mv(acl, ad, trash, "carl", "a.md", "b.md")


def test_overwrite_final_move_timeout_after_success_reports_moved_and_replaced(acl, ad, nc, trash):
    nc.put("a.md", b"new")
    nc.put("b.md", b"old")
    nc.timeout_after_move = "ok"
    nc.timeout_on_moves = {2}  # 1 = old target to the trash, 2 = the move itself
    out = mv(acl, ad, trash, "carl", "a.md", "b.md", overwrite=True)
    assert out["moved"] is True
    assert out["replaced_trash_id"] is not None
    assert nc.files["b.md"] == b"new"


def test_overwrite_final_move_unknown_state_mentions_the_trashed_old_target(acl, ad, nc, trash):
    nc.put("a.md", b"new")
    nc.put("b.md", b"old")
    nc.timeout_after_move = "dead"
    nc.timeout_on_moves = {2}
    with pytest.raises(ValueError, match="uncertain.*trash"):
        mv(acl, ad, trash, "carl", "a.md", "b.md", overwrite=True)


def test_restore_timeout_after_successful_move_finishes_the_restore(acl, ad, nc, trash):
    nc.put("a.md", b"1")
    out = rm(acl, ad, trash, "carl", "a.md")
    nc.timeout_after_move = "ok"
    res = t.trash_restore(acl, "carl", "p", out["trash_id"], _files=ad, _trash=trash)
    assert res["restored"] is True
    assert "a.md" in nc.files
    assert t.trash_list(acl, "carl", "p", _trash=trash) == []


def test_restore_with_unknown_state_says_uncertain(acl, ad, nc, trash):
    nc.put("a.md", b"1")
    out = rm(acl, ad, trash, "carl", "a.md")
    nc.timeout_after_move = "dead"
    with pytest.raises(ValueError, match="uncertain"):
        t.trash_restore(acl, "carl", "p", out["trash_id"], _files=ad, _trash=trash)


def test_restore_failed_move_releases_the_entry(acl, ad, nc, trash):
    nc.put("a.md", b"1")
    out = rm(acl, ad, trash, "carl", "a.md")
    nc.fail_move = True
    with pytest.raises(ValueError, match="HTTP 500"):
        t.trash_restore(acl, "carl", "p", out["trash_id"], _files=ad, _trash=trash)
    assert [i["trash_id"] for i in t.trash_list(acl, "carl", "p", _trash=trash)] == [out["trash_id"]]


# E: an entry never stays stuck in "restoring"

def _age_restoring(trash, trash_id, seconds):
    from memaix_gateway import trash_store as ts

    old = ts._iso(ts._now() - timedelta(seconds=seconds))
    with trash._connect() as conn:
        conn.execute("UPDATE trash SET claim_at=? WHERE id=?", (old, trash_id))
        conn.commit()


def test_unexpected_exception_mid_restore_leaves_the_entry_restorable(acl, ad, nc, trash, monkeypatch):
    nc.put("a.md", b"1")
    out = rm(acl, ad, trash, "carl", "a.md")

    def boom(*a, **k):
        raise RuntimeError(f"disk exploded {SECRET}")

    with monkeypatch.context() as m:
        m.setattr(ad, "restore_from_trash", boom)
        with pytest.raises(ValueError, match="restore") as exc:
            t.trash_restore(acl, "carl", "p", out["trash_id"], _files=ad, _trash=trash)
    assert SECRET not in str(exc.value)
    assert [i["status"] for i in t.trash_list(acl, "carl", "p", _trash=trash)] == ["active"]
    res = t.trash_restore(acl, "carl", "p", out["trash_id"], _files=ad, _trash=trash)
    assert res["restored"] is True


def test_unknown_restore_state_keeps_the_claim_until_it_goes_stale(acl, ad, nc, trash, monkeypatch):
    nc.put("a.md", b"1")
    out = rm(acl, ad, trash, "carl", "a.md")
    nc.fail_move = True
    nc.propfind_dead = False
    real = ad.stat_trash
    calls = []

    def flaky(trash_path):
        calls.append(1)
        if len(calls) > 1:  # the first call is the pre-claim existence check
            raise RuntimeError("probe died")
        return real(trash_path)

    monkeypatch.setattr(ad, "stat_trash", flaky)
    with pytest.raises(ValueError):
        t.trash_restore(acl, "carl", "p", out["trash_id"], _files=ad, _trash=trash)
    monkeypatch.setattr(ad, "stat_trash", real)
    nc.fail_move = False
    assert t.trash_list(acl, "carl", "p", _trash=trash) == []
    _age_restoring(trash, out["trash_id"], 301)
    assert t.trash_restore(acl, "carl", "p", out["trash_id"], _files=ad, _trash=trash)["restored"] is True


def test_fresh_restoring_entry_is_hidden_and_not_claimable(acl, ad, nc, trash):
    nc.put("a.md", b"1")
    out = rm(acl, ad, trash, "carl", "a.md")
    assert trash.claim_restore("p", out["trash_id"]) is True
    assert t.trash_list(acl, "carl", "p", _trash=trash) == []
    with pytest.raises(ValueError, match="no such trash entry"):
        t.trash_restore(acl, "carl", "p", out["trash_id"], _files=ad, _trash=trash)


def test_stale_restoring_entry_is_listed_and_can_be_taken_over(acl, ad, nc, trash):
    nc.put("a.md", b"1")
    out = rm(acl, ad, trash, "carl", "a.md")
    assert trash.claim_restore("p", out["trash_id"]) is True
    _age_restoring(trash, out["trash_id"], 301)
    assert [i["status"] for i in t.trash_list(acl, "carl", "p", _trash=trash)] == ["restoring_stale"]
    res = t.trash_restore(acl, "carl", "p", out["trash_id"], _files=ad, _trash=trash)
    assert res["restored"] is True
    assert "a.md" in nc.files


def test_takeover_of_a_stale_claim_is_atomic(acl, ad, nc, trash):
    nc.put("a.md", b"1")
    out = rm(acl, ad, trash, "carl", "a.md")
    trash.claim_restore("p", out["trash_id"])
    _age_restoring(trash, out["trash_id"], 301)
    assert trash.claim_restore("p", out["trash_id"]) is True
    assert trash.claim_restore("p", out["trash_id"]) is False


def test_restoring_for_under_five_minutes_is_not_stale(acl, ad, nc, trash):
    nc.put("a.md", b"1")
    out = rm(acl, ad, trash, "carl", "a.md")
    trash.claim_restore("p", out["trash_id"])
    _age_restoring(trash, out["trash_id"], 240)
    assert t.trash_list(acl, "carl", "p", _trash=trash) == []
    assert trash.claim_restore("p", out["trash_id"]) is False


def test_stale_entry_of_another_project_stays_invisible(acl, ad, nc, trash):
    nc.put("a.md", b"1")
    out = rm(acl, ad, trash, "carl", "a.md")
    trash.claim_restore("p", out["trash_id"])
    _age_restoring(trash, out["trash_id"], 400)
    assert t.trash_list(acl, "qowner", "q", _trash=trash) == []
    with pytest.raises(ValueError, match="no such trash entry"):
        t.trash_restore(acl, "qowner", "q", out["trash_id"], _files=ad, _trash=trash)


# D (race): the loser of two deletes of the same file says "not found", not something about shares

def test_racing_delete_loser_says_not_found_and_mentions_no_shares(acl, ad, nc, trash):
    nc.put("a.md", b"1")
    nc.before_move = lambda rel: nc.files.pop(rel, None)  # the winner took the file first
    with pytest.raises(ValueError, match="^not found$"):
        rm(acl, ad, trash, "carl", "a.md")
    assert t.trash_list(acl, "carl", "p", _trash=trash) == []


def test_two_deletes_of_the_same_file_one_wins_one_not_found(acl, ad, nc, trash):
    nc.put("a.md", b"1")
    first = rm(acl, ad, trash, "carl", "a.md")
    with pytest.raises(ValueError, match="^not found$"):
        rm(acl, ad, trash, "cora", "a.md")
    assert [i["trash_id"] for i in t.trash_list(acl, "carl", "p", _trash=trash)] == [first["trash_id"]]


def test_failed_move_without_revoked_shares_does_not_talk_about_shares(acl, ad, nc, trash):
    nc.put("a.md", b"1")
    nc.fail_move = True
    with pytest.raises(ValueError, match="^the move to the trash failed; nothing was moved$"):
        rm(acl, ad, trash, "carl", "a.md")


def test_racing_plain_move_loser_says_not_found(acl, ad, nc, trash):
    nc.put("a.md", b"1")
    nc.before_move = lambda rel: nc.files.pop(rel, None)
    with pytest.raises(ValueError, match="^not found$"):
        mv(acl, ad, trash, "carl", "a.md", "b.md")


# B: moving a parent must not bypass the protected-path rule

def test_move_folder_holding_a_protected_file_needs_the_flag(acl, ad, nc, trash):
    nc.put("reports/q1-approved.md", b"x")
    with pytest.raises(ValueError, match="protected"):
        mv(acl, ad, trash, "carl", "reports", "archive/reports")
    assert "reports/q1-approved.md" in nc.files


def test_move_folder_holding_a_protected_file_goes_with_the_flag(acl, ad, nc, trash):
    nc.put("reports/sub/q1-draft-2.md", b"x")
    out = mv(acl, ad, trash, "carl", "reports", "archive/reports", protected=True)
    assert out["moved"] is True
    assert "archive/reports/sub/q1-draft-2.md" in nc.files


def test_move_folder_without_protected_files_needs_no_flag(acl, ad, nc, trash):
    nc.put("reports/q1.md", b"x")
    assert mv(acl, ad, trash, "carl", "reports", "archive/reports")["moved"] is True


def test_move_folder_too_big_to_check_fails_closed(acl, ad, nc, trash, monkeypatch):
    monkeypatch.setattr(fw, "MAX_TREE_ENTRIES", 2)
    for name in ("a", "b", "c"):
        nc.put(f"d/{name}.md", b"x")
    with pytest.raises(ValueError, match="too many entries"):
        mv(acl, ad, trash, "carl", "d", "e")
    assert "d/a.md" in nc.files


# NESTLAD: .trash is reserved at ANY depth

@pytest.mark.parametrize("bad", ["docs/.trash/x", "a/b/.TRASH", "a/．trash/b", "docs/.trash./x", "a/.trash:s/b", "x/ .trash/y"])
def test_nested_trash_name_is_refused_by_the_adapter(ad, nc, bad):
    nc.put("docs/ok.md", b"1")
    for call in (lambda: ad.stat(bad), lambda: ad.read_file(bad), lambda: ad.write_file(bad, "z"), lambda: ad.move("docs/ok.md", bad)):
        with pytest.raises(ValueError):
            call()
    assert [m for m in nc.calls if m[0] in ("PUT", "MOVE", "GET")] == []


@pytest.mark.parametrize("bad", ["docs/.trash/x", "a/b/.TRASH"])
def test_nested_trash_name_is_refused_by_move_and_delete(acl, ad, nc, trash, bad):
    nc.put("ok.md", b"1")
    with pytest.raises(ValueError, match="reserved"):
        mv(acl, ad, trash, "carl", "ok.md", bad)
    with pytest.raises(ValueError, match="reserved"):
        rm(acl, ad, trash, "carl", bad)


@pytest.mark.parametrize("fine", ["trash", ".trashbin", "my.trash", "trash.md", "a/trash/b", "a/.trashed", "a/not.trash.d", "dot.trash/x"])
def test_similar_names_are_not_false_positives(ad, fine):
    assert fw.clean_path(fine) == fine
    assert ad.stat(fine) is None


# R: an over-long trash path fails before any side effect

def test_overlong_trash_path_fails_without_side_effects(acl, ad, nc, trash):
    deep = "/".join(["d" * 99] * 10) + "/f.md"
    assert len(deep) <= fw.MAX_PATH_CHARS
    nc.put(deep, b"1")
    nc.add_share(deep)
    with pytest.raises(ValueError, match="too long"):
        rm(acl, ad, trash, "carl", deep)
    assert deep in nc.files
    assert len(nc.shares) == 1
    assert t.trash_list(acl, "carl", "p", _trash=trash) == []
    assert "MOVE" not in nc.dav_methods()


def test_overlong_overwrite_target_fails_before_anything_moves(acl, ad, nc, trash):
    deep = "/".join(["d" * 99] * 10) + "/f.md"
    nc.put("a.md", b"new")
    nc.put(deep, b"old")
    with pytest.raises(ValueError, match="too long"):
        mv(acl, ad, trash, "carl", "a.md", deep, overwrite=True)
    assert "a.md" in nc.files
    assert nc.files[deep] == b"old"


# C: case-only renames are real moves; "inside" means a real component prefix

def test_case_only_rename_of_a_file_works(acl, ad, nc, trash):
    nc.put("Rapport.md", b"1")
    out = mv(acl, ad, trash, "carl", "Rapport.md", "rapport.md")
    assert out["moved"] is True
    assert list(nc.files) == ["rapport.md"]


def test_case_only_rename_of_a_folder_works(acl, ad, nc, trash):
    nc.put("Docs/a.md", b"1")
    out = mv(acl, ad, trash, "carl", "Docs", "docs")
    assert out["moved"] is True
    assert "docs/a.md" in nc.files


def test_unicode_form_only_difference_is_the_same_path(acl, ad, nc, trash):
    nc.put(_nfc("Åsa.md"), b"1")
    with pytest.raises(ValueError, match="same"):
        mv(acl, ad, trash, "carl", _nfc("Åsa.md"), unicodedata.normalize("NFD", "Åsa.md"))


@pytest.mark.parametrize("dst", ["ab", "a-b/x", "a.b", "ab/c"])
def test_name_that_merely_starts_like_the_source_is_not_inside_it(acl, ad, nc, trash, dst):
    nc.put("a/f.md", b"1")
    assert mv(acl, ad, trash, "carl", "a", dst)["moved"] is True


def test_real_prefix_is_inside_and_the_message_is_clear(acl, ad, nc, trash):
    nc.put("a/f.md", b"1")
    with pytest.raises(ValueError, match="inside the source folder"):
        mv(acl, ad, trash, "carl", "a", "a/b/c")


# T: cost caps; the expensive modes are opt-in and small

def test_check_references_is_off_by_default(acl, ad, nc, trash):
    nc.put("a.md", b"1")
    nc.put("n.md", b"see a.md")
    out = mv(acl, ad, trash, "carl", "a.md", "b.md")
    assert out["references"] == {"checked": False, "files": [], "partial": False}
    assert "GET" not in nc.dav_methods()


def test_reference_scan_reads_at_most_100_files(acl, ad, nc, trash):
    assert t.REF_MAX_FILES == 100
    nc.put("a.md", b"1")
    for i in range(130):
        nc.put(f"n/{i:03d}.md", b"nothing")
    out = mv(acl, ad, trash, "carl", "a.md", "b.md", check_references=True)
    assert out["references"]["partial"] is True
    assert nc.dav_methods().count("GET") <= 100


def test_reference_scan_lists_at_most_100_folders(acl, ad, nc, trash):
    assert t.REF_MAX_FOLDERS == 100
    nc.put("a.md", b"1")
    for i in range(150):
        nc.put(f"f{i:03d}/x.bin", b"1")
    out = mv(acl, ad, trash, "carl", "a.md", "b.md", check_references=True)
    assert out["references"]["partial"] is True
    assert nc.dav_methods().count("PROPFIND") < 150


def test_delete_dry_run_over_500_folders_is_too_large(acl, ad, nc, trash, monkeypatch):
    assert t.DELETE_MAX_FOLDERS == 500
    monkeypatch.setattr(t, "DELETE_MAX_FOLDERS", 3)
    for i in range(5):
        nc.put(f"d/f{i}/x.md", b"1")
    with pytest.raises(ValueError, match="too_large"):
        rm(acl, ad, trash, "carl", "d")
    assert "d/f0/x.md" in nc.files


# SMALL: fixed error text, timeline branch

def test_rollback_failure_message_has_no_server_generated_path(acl, ad, nc, tmp_path):
    nc.put("a.md", b"1")
    broken = _BrokenTrash(tmp_path / "broken2.db")
    nc.before_move = lambda rel: setattr(nc, "fail_move", nc.move_count >= 1)
    with pytest.raises(ValueError, match="ask an admin") as exc:
        rm(acl, ad, broken, "carl", "a.md")
    assert ".trash" not in str(exc.value)
    assert "2026" not in str(exc.value)


def test_deleted_false_only_skips_recording_for_nc_files_delete(monkeypatch):
    rec = []
    monkeypatch.setattr(server, "_get_timeline", lambda: type("T", (), {"record": lambda self, *a: rec.append(a)})())
    res = {"moved": True, "from": "/a.md", "to": "/b.md", "protected": False, "deleted": False}
    server._maybe_record_timeline("u", "p", "nc_files_move", (), {}, res)
    assert len(rec) == 1


# Review round 2: undo of a protected folder move, "inside" is case sensitive, rollback with a timeout

def test_protected_folder_move_reports_protected_so_its_undo_passes(acl, ad, nc, trash):
    nc.put("reports/q1-approved.md", b"x")
    res = mv(acl, ad, trash, "carl", "reports", "archive/reports", protected=True)
    assert res["protected"] is True
    inverse = TOOL_HANDLERS["nc_files_move"][1]((), {}, res)
    assert inverse["args"]["protected"] is True
    back = mv(acl, ad, trash, "carl", inverse["args"]["from_path"], inverse["args"]["to_path"], protected=True)
    assert back["moved"] is True
    assert "reports/q1-approved.md" in nc.files


def test_folder_with_protected_file_inside_a_plain_looking_target_is_still_flagged(acl, ad, nc, trash):
    nc.put("a/sub/x-approved.md", b"x")
    res = mv(acl, ad, trash, "carl", "a", "b", protected=True)
    assert res["protected"] is True


def test_folder_move_into_a_differently_cased_folder_is_not_inside_the_source(acl, ad, nc, trash):
    nc.put("d/f.md", b"1")
    out = mv(acl, ad, trash, "carl", "d", "D/sub")
    assert out["moved"] is True
    assert "D/sub/f.md" in nc.files


def test_rollback_move_that_times_out_after_success_is_reported_as_moved_back(acl, ad, nc, trash):
    nc.put("a.md", b"1")
    _late_share(nc)
    nc.fail_share_delete_after = 0
    nc.timeout_after_move = "ok"
    nc.timeout_on_moves = {2}  # 1 = the move to the trash, 2 = the move back
    with pytest.raises(ValueError, match="moved back and nothing was deleted") as exc:
        rm(acl, ad, trash, "carl", "a.md")
    assert "ask an admin" not in str(exc.value)
    assert "a.md" in nc.files


# ===================================================================== review round 3 (varv 2)
# 1. A hand-written base URL (spaces, en dash, a-ring/umlauts, '#') must work as well as the encoded one.

LIT_BASE = "https://h/remote.php/dav/files/u/Memaix – proj åäö #1/"
ENC_BASE = "https://h/remote.php/dav/files/u/Memaix%20%E2%80%93%20proj%20%C3%A5%C3%A4%C3%B6%20%231/"
SHARE_ROOT = "/Memaix – proj åäö #1/"
BASES = [pytest.param((BASE, "/"), id="plain"), pytest.param((LIT_BASE, SHARE_ROOT), id="literal"), pytest.param((ENC_BASE, SHARE_ROOT), id="encoded")]


@pytest.fixture(params=BASES)
def nc2(request):
    base, root = request.param
    fake = _Nc(base=ENC_BASE if base != BASE else BASE, share_root=root)
    fake.configured_base = base
    return fake


@pytest.fixture()
def ad2(nc2):
    return WebDavFilesAdapter(nc2.configured_base, "u", "pw", _http=nc2)


def test_move_delete_restore_with_literal_and_encoded_base(acl, ad2, nc2, trash):
    nc2.put("a/x.md", b"1")
    out = mv(acl, ad2, trash, "carl", "/a/x.md", "/b/ö #y.md")
    assert nc2.files["b/ö #y.md"] == b"1"
    nc2.add_share("b/ö #y.md")
    gone = rm(acl, ad2, trash, "carl", "b/ö #y.md")
    assert nc2.shares == []
    assert not [k for k in nc2.files if not k.startswith(".trash")]
    t.trash_restore(acl, "carl", "p", gone["trash_id"], _files=ad2, _trash=trash)
    assert nc2.files["b/ö #y.md"] == b"1"
    assert out["moved"] is True


def test_folder_delete_revokes_shares_below_with_literal_and_encoded_base(acl, ad2, nc2, trash):
    nc2.put("d/å/f.md", b"1")
    nc2.add_share("d/å/f.md")
    nc2.add_share("d", share_type=0)
    out = rm(acl, ad2, trash, "carl", "d", recursive=True, expected_count=1)
    assert nc2.shares == []
    assert out["shares_revoked"]["count"] == 2


def test_share_link_with_literal_and_encoded_base(ad2, nc2):
    nc2.put("a.md", b"1")
    res = ad2.create_share_link("a.md", expire_days=3)
    assert res["token"] == "TOK"
    assert nc2.posted[-1]["path"] == nc2.share_root + "a.md"  # the folder part of the base, decoded, in front


def test_normalised_base_is_the_same_for_literal_and_encoded():
    a = WebDavFilesAdapter(LIT_BASE, "u", "pw")
    b = WebDavFilesAdapter(ENC_BASE, "u", "pw")
    assert a._base_url == b._base_url == ENC_BASE
    assert WebDavFilesAdapter(BASE.rstrip("/"), "u", "pw")._base_url == BASE


def test_literal_base_through_real_requests_reaches_the_server_encoded():
    """requests itself refuses a non-latin-1 header and cuts a URL at '#': drive a real
    socket, not the fake, so the Unicode failure of the first review round cannot return."""
    import http.server
    import threading

    seen: list[tuple[str, str, str | None]] = []

    class H(http.server.BaseHTTPRequestHandler):
        def _any(self):
            seen.append((self.command, self.path, self.headers.get("Destination")))
            self.send_response(405 if self.command == "MKCOL" else 201)
            self.send_header("Content-Length", "0")
            self.end_headers()

        do_MOVE = do_MKCOL = _any

        def log_message(self, *a):
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        host = f"http://127.0.0.1:{srv.server_port}"
        adapter = WebDavFilesAdapter(host + "/remote.php/dav/files/u/Memaix – proj åäö #1/", "u", "pw")
        adapter.move("a.md", "b.md")
        adapter.move_to_trash("c.md", ".trash/20260101T000000Z-aaaaaaaaaaaaaaaa/c.md")
    finally:
        srv.shutdown()
    enc = "/remote.php/dav/files/u/Memaix%20%E2%80%93%20proj%20%C3%A5%C3%A4%C3%B6%20%231/"
    moves = [(p, d) for m, p, d in seen if m == "MOVE"]
    assert moves[0] == (enc + "a.md", host + enc + "b.md")
    assert moves[1] == (enc + "c.md", host + enc + ".trash/20260101T000000Z-aaaaaaaaaaaaaaaa/c.md")


def test_unicode_error_in_the_transport_layer_becomes_the_fixed_transport_error():
    class Http:
        def request(self, *a, **k):
            raise UnicodeEncodeError("latin-1", "https://secret.example/Memaix – x", 0, 1, "boom https://secret.example")

    adapter = WebDavFilesAdapter(BASE, "u", "pw", _http=Http())
    for call in (
        lambda: adapter.move("a.md", "b.md"), lambda: adapter.stat("a.md"), lambda: adapter.list_shares("a.md"),
        lambda: adapter.delete_share("5"), lambda: adapter.create_share_link("a.md", expire_days=3),
    ):
        with pytest.raises(fw.TransportError) as exc:
            call()
        assert "secret" not in str(exc.value)
        assert str(exc.value) in ("storage request failed", "share request failed")


def test_unicode_error_during_a_delete_move_says_uncertain_and_leaks_nothing(acl, ad, nc, trash, monkeypatch):
    nc.put("a.md", b"1")
    real = nc.request

    def request(method, url, **kw):
        if method == "MOVE":
            raise UnicodeEncodeError("latin-1", "https://secret.example", 0, 1, "boom https://secret.example")
        return real(method, url, **kw)

    monkeypatch.setattr(nc, "request", request)
    with pytest.raises(ValueError, match="uncertain") as exc:
        rm(acl, ad, trash, "carl", "a.md")
    assert "secret" not in str(exc.value)
    assert "a.md" in nc.files
    assert [r["status"] for r in _rows(trash)] == ["pending"]


def test_destination_and_trash_folders_are_prepared_before_any_share_is_revoked(acl, ad, nc, trash):
    nc.put("a.md", b"1")
    nc.add_share("a.md")
    nc.fail_mkcol = True
    with pytest.raises(ValueError):
        rm(acl, ad, trash, "carl", "a.md")
    assert len(nc.shares) == 1  # nothing revoked
    assert "a.md" in nc.files
    assert not [c for c in nc.calls if c[0] in ("DELETE", "MOVE")]
    assert t.trash_list(acl, "carl", "p", _trash=trash) == []


def test_unusable_destination_is_refused_before_any_share_is_revoked(acl, ad, nc, trash, monkeypatch):
    nc.put("a.md", b"1")
    nc.add_share("a.md")

    def refuse(rel):
        raise fw.AdapterError("invalid destination")

    monkeypatch.setattr(ad, "_destination", refuse)
    with pytest.raises(ValueError, match="invalid destination"):
        rm(acl, ad, trash, "carl", "a.md")
    assert len(nc.shares) == 1
    assert not [c for c in nc.calls if c[0] in ("DELETE", "MOVE")]
    assert t.trash_list(acl, "carl", "p", _trash=trash) == []


@pytest.mark.parametrize("base", ["https://h/remote.php/dav/files/u/Memaix – x/", "https://h/a b/", "https://h/a\nb/"])
def test_destination_that_is_not_plain_ascii_is_refused(base):
    adapter = WebDavFilesAdapter(BASE, "u", "pw")
    adapter._base_url = base  # bypass the normalisation
    with pytest.raises(fw.AdapterError, match="invalid destination"):
        adapter._destination("x.md")


# 5. An unreadable share row stops the caller (fail closed)

@pytest.mark.parametrize("row", ["junk", None, 7, {"id": "5"}, {"id": "5", "path": None}, {"id": "5", "path": ""}, {"id": "5", "path": 3}])
def test_unreadable_share_row_fails_the_first_listing_before_anything_is_changed(acl, ad, nc, trash, row):
    nc.put("a.md", b"1")
    nc.add_share("a.md")
    nc.shares.append(row)
    with pytest.raises(ValueError, match="unreadable share listing"):
        rm(acl, ad, trash, "carl", "a.md")
    assert "a.md" in nc.files
    assert len([s for s in nc.shares if isinstance(s, dict) and s.get("id") == "100"]) == 1
    assert not [c for c in nc.calls if c[0] in ("DELETE", "MOVE")]


def test_unreadable_share_row_after_the_move_puts_the_object_back(acl, ad, nc, trash):
    nc.put("a.md", b"1")
    nc.after_move = lambda dst: nc.shares.append({"id": "9"})  # a row without a path appears after the MOVE
    with pytest.raises(ValueError, match="moved back"):
        rm(acl, ad, trash, "carl", "a.md")
    assert "a.md" in nc.files
    assert t.trash_list(acl, "carl", "p", _trash=trash) == []


def test_insert_failure_before_the_move_changes_nothing_but_the_shares(acl, ad, nc, tmp_path):
    nc.put("a/b.md", b"1")
    broken = _NoInsertTrash(tmp_path / "noinsert.db")
    with pytest.raises(ValueError, match="nothing was moved") as exc:
        rm(acl, ad, broken, "carl", "a/b.md")
    assert nc.files == {"a/b.md": b"1"}
    assert "MOVE" not in nc.dav_methods()
    assert SECRET not in str(exc.value)


# ===================================================== 2-4, 6: MOVE state, pending record, reconcile

def _age(trash, trash_id, column, seconds):
    from memaix_gateway import trash_store as ts

    old = ts._iso(ts._now() - timedelta(seconds=seconds))
    sql = {"deleted_at": "UPDATE trash SET deleted_at=? WHERE id=?", "claim_at": "UPDATE trash SET claim_at=? WHERE id=?"}[column]
    with trash._connect() as conn:
        conn.execute(sql, (old, trash_id))
        conn.commit()


def _rows(trash):
    with trash._connect() as conn:
        return [dict(r) for r in conn.execute("SELECT id, status, claim_at, restored_at FROM trash")]


def test_server_finishes_the_move_after_the_client_timed_out(acl, ad, nc, trash):
    nc.put("a.md", b"1")
    nc.add_share("a.md")
    nc.defer_move = True
    with pytest.raises(ValueError, match="uncertain") as exc:
        rm(acl, ad, trash, "carl", "a.md")
    assert "nothing was moved" not in str(exc.value)
    assert "pending" in str(exc.value)
    assert nc.shares == []
    (row,) = _rows(trash)
    assert row["status"] == "pending"
    assert t.trash_list(acl, "carl", "p", _trash=trash) == []  # in flight: not shown for the first 5 minutes

    nc.complete_deferred()  # the server finally does it
    assert "a.md" not in nc.files
    assert [k for k in nc.files if k.startswith(".trash/")]
    _age(trash, row["id"], "deleted_at", 301)
    (item,) = t.trash_list(acl, "carl", "p", _trash=trash)
    assert item["status"] == "pending_stale"
    assert item["original_path"] == "/a.md"
    assert item["trash_id"] == row["id"]
    res = t.trash_restore(acl, "carl", "p", row["id"], _files=ad, _trash=trash)
    assert res["restored"] is True
    assert nc.files["a.md"] == b"1"
    assert t.trash_list(acl, "carl", "p", _trash=trash) == []


def test_pending_entry_with_no_object_in_the_trash_is_kept_never_dropped(acl, ad, nc, trash):
    nc.put("a.md", b"1")
    nc.defer_move = True
    with pytest.raises(ValueError, match="uncertain"):
        rm(acl, ad, trash, "carl", "a.md")
    (row,) = _rows(trash)
    _age(trash, row["id"], "deleted_at", 301)
    assert [i["status"] for i in t.trash_list(acl, "carl", "p", _trash=trash)] == ["pending_stale"]
    with pytest.raises(ValueError, match="the entry is kept"):
        t.trash_restore(acl, "carl", "p", row["id"], _files=ad, _trash=trash)
    assert nc.files == {"a.md": b"1"}
    assert [r["status"] for r in _rows(trash)] == ["pending"]
    nc.complete_deferred()  # the slow server MOVE lands after all: the kept entry is what makes it restorable
    t.trash_restore(acl, "carl", "p", row["id"], _files=ad, _trash=trash)
    assert nc.files == {"a.md": b"1"}
    assert [r["status"] for r in _rows(trash)] == ["restored"]


def test_pending_entry_restore_revokes_a_share_made_in_the_trash_meanwhile(acl, ad, nc, trash):
    nc.put("a.md", b"1")
    nc.defer_move = True
    with pytest.raises(ValueError, match="uncertain"):
        rm(acl, ad, trash, "carl", "a.md")
    nc.complete_deferred()
    (row,) = _rows(trash)
    nc.add_share([k for k in nc.files if k.startswith(".trash/")][0])
    _age(trash, row["id"], "deleted_at", 301)
    t.trash_restore(acl, "carl", "p", row["id"], _files=ad, _trash=trash)
    assert nc.shares == []


def test_certain_failure_drops_the_pending_record_and_says_nothing_was_moved(acl, ad, nc, trash):
    nc.put("a.md", b"1")
    nc.fail_move = True
    with pytest.raises(ValueError, match="nothing was moved"):
        rm(acl, ad, trash, "carl", "a.md")
    assert _rows(trash) == []


def test_successful_delete_leaves_one_active_record(acl, ad, nc, trash):
    nc.put("a.md", b"1")
    out = rm(acl, ad, trash, "carl", "a.md")
    assert out["status"] == "active"
    assert [r["status"] for r in _rows(trash)] == ["active"]


def test_vanished_source_after_an_http_error_drops_the_pending_record(acl, ad, nc, trash):
    nc.put("a.md", b"1")
    nc.before_move = lambda rel: (nc.files.pop("a.md"), None)[1]  # someone else got it first: MOVE answers 404
    with pytest.raises(ValueError, match="not found"):
        rm(acl, ad, trash, "carl", "a.md")
    assert _rows(trash) == []


def test_timeout_with_source_still_there_is_unknown_not_nothing_moved(acl, ad, nc, trash):
    nc.put("a.md", b"1")
    nc.defer_move = True
    with pytest.raises(ValueError) as exc:
        rm(acl, ad, trash, "carl", "a.md")
    assert "nothing was moved" not in str(exc.value)
    assert "a.md" in nc.files


def test_plain_move_timeout_with_source_still_there_is_unknown(acl, ad, nc, trash):
    nc.put("a.md", b"1")
    nc.defer_move = True
    with pytest.raises(ValueError, match="uncertain"):
        mv(acl, ad, trash, "carl", "a.md", "b.md")


# 3. both source and target present

def test_probe_both_present_is_unknown_unless_the_target_is_unique():
    here = {"type": "file", "size": 1}
    assert t._probe_move(lambda: here, lambda: here) == t.UNKNOWN
    assert t._probe_move(lambda: here, lambda: here, dst_unique=True) == t.MOVED
    assert t._probe_move(lambda: here, lambda: None) == t.NOT_MOVED
    assert t._probe_move(lambda: here, lambda: None, uncertain=True) == t.UNKNOWN
    assert t._probe_move(lambda: None, lambda: None) == t.GONE
    assert t._probe_move(lambda: None, lambda: None, uncertain=True) == t.UNKNOWN
    assert t._probe_move(lambda: None, lambda: here, uncertain=True) == t.MOVED


def test_delete_move_whose_source_reappeared_is_recorded_as_moved(acl, ad, nc, trash):
    nc.put("a.md", b"1")
    nc.timeout_after_move = "ok"
    nc.after_move = lambda dst: nc.put("a.md", b"new")  # the source name is back when the client checks
    out = rm(acl, ad, trash, "carl", "a.md")
    assert out["deleted"] is True
    assert [i["trash_id"] for i in t.trash_list(acl, "carl", "p", _trash=trash)] == [out["trash_id"]]


def test_plain_move_with_source_and_target_both_present_is_uncertain(acl, ad, nc, trash):
    nc.put("a.md", b"1")
    nc.timeout_after_move = "ok"
    nc.after_move = lambda dst: nc.put("a.md", b"new")
    with pytest.raises(ValueError, match="uncertain"):
        mv(acl, ad, trash, "carl", "a.md", "b.md")


# 4. the rollback after a failed activation verifies like every other move back

def test_rollback_after_failed_record_that_times_out_is_reported_as_rolled_back(acl, ad, nc, tmp_path):
    nc.put("a.md", b"1")
    broken = _BrokenTrash(tmp_path / "broken3.db")
    nc.timeout_after_move = "ok"
    nc.timeout_on_moves = {2}  # 1 = the move to the trash, 2 = the move back
    with pytest.raises(ValueError, match="rolled back") as exc:
        rm(acl, ad, broken, "carl", "a.md")
    assert "ask an admin" not in str(exc.value)
    assert "a.md" in nc.files
    assert _rows(broken) == []


# 6. an unknown restore that did move the object is finished by the next try

def test_unknown_restore_that_moved_is_finished_by_the_next_restore(acl, ad, nc, trash):
    nc.put("a.md", b"1")
    out = rm(acl, ad, trash, "carl", "a.md")
    nc.timeout_after_move = "dead"
    with pytest.raises(ValueError, match="uncertain"):
        t.trash_restore(acl, "carl", "p", out["trash_id"], _files=ad, _trash=trash)
    nc.propfind_dead = False
    nc.timeout_after_move = None
    assert "a.md" in nc.files
    _age(trash, out["trash_id"], "claim_at", 301)
    assert [i["status"] for i in t.trash_list(acl, "carl", "p", _trash=trash)] == ["restoring_stale"]
    res = t.trash_restore(acl, "carl", "p", out["trash_id"], _files=ad, _trash=trash)
    assert res["restored"] is True
    assert t.trash_list(acl, "carl", "p", _trash=trash) == []
    (row,) = _rows(trash)
    assert row["status"] == "restored"
    assert row["restored_at"]


def test_active_entry_with_missing_trash_object_is_not_finished_even_if_the_target_exists(acl, ad, nc, trash):
    nc.put("a.md", b"1")
    out = rm(acl, ad, trash, "carl", "a.md")
    for key in [k for k in nc.files if k.startswith(".trash/")]:
        nc.files.pop(key)
    nc.put("a.md", b"other")
    with pytest.raises(ValueError, match="occupied"):
        t.trash_restore(acl, "carl", "p", out["trash_id"], _files=ad, _trash=trash)
    assert [r["status"] for r in _rows(trash)] == ["active"]
    nc.files.pop("a.md")
    with pytest.raises(ValueError, match="missing from storage"):
        t.trash_restore(acl, "carl", "p", out["trash_id"], _files=ad, _trash=trash)


# 10. claim_at is the claim time, restored_at only the real restore time

def test_claim_time_is_kept_apart_from_the_restore_time(acl, ad, nc, trash):
    nc.put("a.md", b"1")
    out = rm(acl, ad, trash, "carl", "a.md")
    assert trash.claim_restore("p", out["trash_id"]) is True
    (row,) = _rows(trash)
    assert row["claim_at"]
    assert row["restored_at"] is None
    trash.release_restore("p", out["trash_id"])
    (row,) = _rows(trash)
    assert row["claim_at"] is None
    assert row["status"] == "active"


# 7. text

def test_restore_note_says_no_shares_of_any_kind_are_restored(acl, ad, nc, trash):
    nc.put("a.md", b"1")
    out = rm(acl, ad, trash, "carl", "a.md")
    res = t.trash_restore(acl, "carl", "p", out["trash_id"], _files=ad, _trash=trash)
    assert res["shares_restored"] is False
    assert "no share links of any kind are restored" in res["note"]
    assert "Public share links are not restored" not in (t.trash_restore.__doc__ or "")
    assert "are not restored" not in (server.trash_restore.__doc__ or "")


# 9. folder move over the folder cap

def test_move_of_a_folder_over_the_folder_cap_gives_an_honest_message(acl, ad, nc, trash, monkeypatch):
    monkeypatch.setattr(t, "DELETE_MAX_FOLDERS", 2)
    for name in ("a", "b", "c"):
        nc.put(f"d/{name}/x.md", b"1")
    with pytest.raises(ValueError, match="move its contents in parts or ask an owner") as exc:
        mv(acl, ad, trash, "carl", "d", "e")
    assert "smaller parts" not in str(exc.value)
    assert "d/a/x.md" in nc.files
    with pytest.raises(ValueError, match="smaller parts"):  # delete keeps its own wording
        rm(acl, ad, trash, "carl", "d")


# 8. the search re-index after a folder move is capped

def test_reindex_after_a_folder_move_reads_at_most_the_cap(acl, ad, nc, trash, tmp_path, monkeypatch):
    from memaix_gateway.search.index import index_upsert

    store = EmbeddingStore.for_path(tmp_path / "idx2.db")
    monkeypatch.setattr(server, "_get_search_store", lambda: store)
    monkeypatch.setattr(server, "_get_search_embedder", lambda: None)
    monkeypatch.setattr(server, "_get_nc_files", lambda project, user: ad)
    monkeypatch.setattr(server, "REINDEX_MOVE_MAX", 3)
    for i in range(7):
        nc.put(f"d/f{i}.md", b"text")
        index_upsert(store, None, "p", "nc_file", f"/d/f{i}.md", f"/d/f{i}.md", "text")
    index_upsert(store, None, "p", "nc_file", "/other/x.md", "/other/x.md", "keep")
    res = t.nc_files_move(acl, "carl", "p", "d", "e", _files=ad, _trash=trash)
    reads_before = len([c for c in nc.calls if c[0] == "GET"])
    server._maybe_index_for_search("carl", "p", "nc_files_move", ("d", "e"), {}, res)
    assert len([c for c in nc.calls if c[0] == "GET"]) - reads_before == 3
    refs = store.refs("p", "nc_file")
    assert len(refs) == 4  # 3 re-indexed + the unrelated one
    assert not [r for r in refs if r.startswith("/d/")]  # no stale ref under the old path is left


def test_base_with_at_sign_and_plus_in_the_account_name_is_left_alone():
    for base in ("https://h/remote.php/dav/files/jimmy@x.se/", "https://h/remote.php/dav/files/a+b/Ärende%20x/".replace("Ä", "%C3%84")):
        assert WebDavFilesAdapter(base, "u", "pw")._base_url == base
    assert WebDavFilesAdapter("https://h/remote.php/dav/files/jimmy@x.se/Ärende #1", "u", "pw")._base_url == (
        "https://h/remote.php/dav/files/jimmy@x.se/%C3%84rende%20%231/"
    )


def test_prepared_hints_stay_bounded_when_deletes_fail_after_the_preparation(ad):
    from memaix_gateway.connectors.adapters import files_webdav as fw

    for i in range(fw._PREPARED_MAX + 50):
        ad.prepare_trash_move("a.md", f".trash/2026{i:05d}-x/a.md")
    assert len(ad._prepared) <= fw._PREPARED_MAX
