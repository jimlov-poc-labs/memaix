# SPDX-License-Identifier: AGPL-3.0-or-later
"""Single file store: Nextcloud create-only/binary/parents, the files_write
guard, auto-flag at project creation, and the vault -> Nextcloud migration."""

from __future__ import annotations

import base64
import hashlib

import pytest

from memaix_gateway.acl import AccessDenied, Acl
from memaix_gateway.connectors.adapters.files_webdav import FileExists, WebDavFilesAdapter
from memaix_gateway.files_migrate import migrate, vault_user_files
from memaix_gateway.tools import files as t_files
from memaix_gateway.tools import nc_files as t_nc


class _Resp:
    def __init__(self, status=201):
        self.status_code = status
        self.text = ""
        self.headers = {}

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")

    def iter_content(self, _n):
        yield b""

    def close(self):
        pass


class _Dav:
    """Tiny in-memory WebDAV honouring MKCOL and If-None-Match: *."""

    def __init__(self):
        self.files: dict[str, bytes] = {}
        self.dirs: set[str] = set()
        self.calls: list[tuple[str, str]] = []

    def request(self, method, url, **kw):
        rel = url.split("/dav/", 1)[1]
        self.calls.append((method, rel))
        if method == "MKCOL":
            if rel in self.dirs:
                return _Resp(405)
            self.dirs.add(rel)
            return _Resp(201)
        if method == "PUT":
            parent = rel.rsplit("/", 1)[0] if "/" in rel else ""
            if parent and parent not in self.dirs:
                return _Resp(409)
            if kw.get("headers", {}).get("If-None-Match") == "*" and rel in self.files:
                return _Resp(412)
            data = kw["data"]
            self.files[rel] = data if isinstance(data, bytes) else data.read()
            return _Resp(201)
        if method == "GET":
            if rel not in self.files:
                return _Resp(404)
            r = _Resp(200)
            r.text = self.files[rel].decode("utf-8", "replace")
            r.content = self.files[rel]
            r.iter_content = lambda _n, c=r.content: iter([c])
            return r
        raise AssertionError(method)


def _adapter():
    dav = _Dav()
    return WebDavFilesAdapter("https://h/dav/", "u", "p", _http=dav), dav


# ---------------------------------------------------------------- adapter

def test_write_creates_missing_parent_folders():
    ad, dav = _adapter()
    ad.write_file("/a/b/c.md", "hi")
    assert dav.files["a/b/c.md"] == b"hi"
    assert {"a", "a/b"} <= dav.dirs


def test_create_only_refuses_overwrite_for_text_and_binary():
    ad, dav = _adapter()
    ad.write_file("/m/v1.md", "one", create_only=True)
    with pytest.raises(FileExists):
        ad.write_file("/m/v1.md", "two", create_only=True)
    assert dav.files["m/v1.md"] == b"one"
    ad.write_binary("/m/x.pdf", b"%PDF-1", create_only=True)
    with pytest.raises(FileExists):
        ad.write_binary("/m/x.pdf", b"%PDF-2", create_only=True)
    assert dav.files["m/x.pdf"] == b"%PDF-1"


def test_default_write_still_overwrites():
    ad, dav = _adapter()
    ad.write_file("/n.md", "one")
    ad.write_file("/n.md", "two")
    assert dav.files["n.md"] == b"two"


# ------------------------------------------------------------------ tools

@pytest.fixture()
def acl():
    return Acl(
        users={"alice": {"grants": {"p": "owner"}}, "rae": {"grants": {"p": "reader"}}},
        projects={"p": {"vault": "/nonexistent", "files": {"url": "https://h/dav/"}}},
    )


def test_binary_roundtrip_with_sha(acl):
    ad, _ = _adapter()
    raw = b"%PDF-1.4\n\x00\xff binary"
    out = t_nc.nc_files_write_binary(acl, "alice", "p", "/b/doc.pdf", base64.b64encode(raw).decode(), _files=ad)
    assert out == {"path": "/b/doc.pdf", "size": len(raw), "sha256": hashlib.sha256(raw).hexdigest()}
    back = t_nc.nc_files_read_binary(acl, "alice", "p", "/b/doc.pdf", _files=ad)
    assert base64.b64decode(back["content_base64"]) == raw and back["sha256"] == out["sha256"]


def test_binary_never_overwrites_by_default(acl):
    ad, dav = _adapter()
    b64 = base64.b64encode(b"%PDF-1.7 A").decode()
    t_nc.nc_files_write_binary(acl, "alice", "p", "/d.pdf", b64, _files=ad)
    with pytest.raises(ValueError, match="already exists"):
        t_nc.nc_files_write_binary(acl, "alice", "p", "/d.pdf", base64.b64encode(b"%PDF-1.7 B").decode(), _files=ad)
    assert dav.files["d.pdf"] == b"%PDF-1.7 A"


def test_text_create_only_error_is_clear(acl):
    ad, _ = _adapter()
    t_nc.nc_files_write(acl, "alice", "p", "/t.md", "1", True, _files=ad)
    with pytest.raises(ValueError, match="already exists"):
        t_nc.nc_files_write(acl, "alice", "p", "/t.md", "2", True, _files=ad)


@pytest.mark.parametrize("bad", ["not base64!!", "QQ="])
def test_binary_rejects_invalid_base64(acl, bad):
    ad, _ = _adapter()
    with pytest.raises(ValueError, match="base64"):
        t_nc.nc_files_write_binary(acl, "alice", "p", "/x.pdf", bad, _files=ad)


def test_binary_size_cap(acl):
    ad, dav = _adapter()
    big = base64.b64encode(b"\0" * (t_nc.MAX_MCP_BINARY_BYTES + 1)).decode()
    with pytest.raises(ValueError) as caught:
        t_nc.nc_files_write_binary(acl, "alice", "p", "/big.pdf", big, _files=ad)
    assert str(caught.value) == "File too large for MCP (max 5 MiB); use the web upload (max 10 MiB)."
    assert dav.files == {}


def test_binary_tools_enforce_roles(acl):
    ad, _ = _adapter()
    with pytest.raises(AccessDenied):
        t_nc.nc_files_write_binary(acl, "rae", "p", "/x.pdf", "QQ==", _files=ad)
    with pytest.raises(AccessDenied):
        t_nc.nc_files_read_binary(acl, "rae", "p", "/x.pdf", _files=ad)
    with pytest.raises(AccessDenied):
        t_nc.nc_files_write_binary(acl, "nobody", "p", "/x.pdf", "QQ==", _files=ad)


# ------------------------------------------------------------------ guard

def _guard_acl(tmp_path, *, flag, files=True):
    vault = tmp_path / "v"
    (vault / "memory").mkdir(parents=True)
    proj = {"vault": str(vault)}
    if files:
        proj["files"] = {"url": "https://h/dav/"}
    if flag:
        proj["single_file_store"] = True
    return Acl(users={"alice": {"grants": {"p": "owner"}}}, projects={"p": proj}), vault


def test_guard_blocks_user_files_when_single_store(tmp_path):
    acl, vault = _guard_acl(tmp_path, flag=True)
    for path in ("notes.md", "/agent/x.md", "a/../b.md"):
        with pytest.raises(ValueError, match="Nextcloud"):
            t_files.write_file(acl, "alice", "p", path, "x")
    with pytest.raises(ValueError):  # escapes the vault: refused by the path check
        t_files.write_file(acl, "alice", "p", "../escape.md", "x")
    assert not (vault / "notes.md").exists()


@pytest.mark.parametrize(
    "bad",
    ["mem~1/x.pdf", "m~1/x.pdf", "p~1/x.pdf", "\uff4demory/x.pdf", "mem\u200bory/x.pdf",
     "memory\\x.pdf", "Memory/x.pdf", "MEMORY/x.pdf", "memory", "shared/om-alice.md/../x.pdf"],
)
def test_guard_state_exception_is_exact_for_owner(tmp_path, bad):
    acl, vault = _guard_acl(tmp_path, flag=True)
    with pytest.raises(ValueError):
        t_files.write_file(acl, "alice", "p", bad, "x")
    assert [f for f in vault.rglob("*") if f.is_file()] == []


def test_guard_flag_must_be_a_boolean(tmp_path):
    for i, bad in enumerate(("true", 1, "yes")):
        acl, _ = _guard_acl(tmp_path / str(i), flag=False)
        acl.projects["p"]["single_file_store"] = bad
        with pytest.raises(ValueError, match="boolean"):
            t_files.write_file(acl, "alice", "p", "x.md", "x")


def test_guard_still_allows_owner_state_paths(tmp_path):
    acl, vault = _guard_acl(tmp_path, flag=True)
    assert t_files.write_file(acl, "alice", "p", "memory/n.md", "x") == "ok: memory/n.md"
    assert (vault / "memory" / "n.md").read_text() == "x"


def test_guard_is_opt_in_and_needs_a_files_resource(tmp_path):
    acl, vault = _guard_acl(tmp_path, flag=False)
    t_files.write_file(acl, "alice", "p", "ok1.md", "x")
    acl2, vault2 = _guard_acl(tmp_path / "2", flag=True, files=False)
    t_files.write_file(acl2, "alice", "p", "ok2.md", "x")
    assert (vault / "ok1.md").exists() and (vault2 / "ok2.md").exists()


def test_guard_does_not_block_reads(tmp_path):
    acl, vault = _guard_acl(tmp_path, flag=True)
    (vault / "old.md").write_text("legacy")
    assert t_files.read_file(acl, "alice", "p", "old.md") == "legacy"


# -------------------------------------------------------------- migration

def _vault(tmp_path):
    v = tmp_path / "vault"
    (v / "memory").mkdir(parents=True)
    (v / "backlog").mkdir()
    (v / "agent" / "inbox").mkdir(parents=True)
    (v / "README.md").write_text("# book")
    (v / "agent" / "AGENT.md").write_text("agent")
    (v / "agent" / "inbox" / "r1.md").write_text("rec")
    (v / "memory" / "note.md").write_text("state")
    (v / "backlog" / ".gitkeep").write_text("")
    (v / "figure.pdf").write_bytes(b"%PDF\x00\xff")
    return v


def test_plan_excludes_owner_state(tmp_path):
    assert vault_user_files(_vault(tmp_path)) == ["README.md", "agent/AGENT.md", "agent/inbox/r1.md", "figure.pdf"]


def test_dry_run_writes_nothing(tmp_path):
    ad, dav = _adapter()
    rep = migrate(_vault(tmp_path), ad)
    assert rep["counts"] == {"would_migrate": 4} and dav.files == {} and rep["apply"] is False


def test_apply_copies_verifies_and_keeps_source(tmp_path):
    v = _vault(tmp_path)
    ad, dav = _adapter()
    rep = migrate(v, ad, apply=True)
    assert rep["counts"] == {"migrated": 4}
    assert dav.files["figure.pdf"] == b"%PDF\x00\xff" and dav.files["agent/AGENT.md"] == b"agent"
    assert (v / "agent" / "AGENT.md").exists() and (v / "figure.pdf").exists()
    assert "memory/note.md" not in dav.files


def test_rerun_is_idempotent_and_conflict_is_never_overwritten(tmp_path):
    v = _vault(tmp_path)
    ad, dav = _adapter()
    migrate(v, ad, apply=True)
    assert migrate(v, ad, apply=True)["counts"] == {"already": 4}
    dav.files["README.md"] = b"someone edited this"
    rep = migrate(v, ad, apply=True)
    assert rep["counts"] == {"already": 3, "conflict": 1}
    assert dav.files["README.md"] == b"someone edited this"


def test_verify_failure_is_reported(tmp_path):
    v = _vault(tmp_path)
    ad, dav = _adapter()
    real = dav.request

    def corrupting(method, url, **kw):
        r = real(method, url, **kw)
        if method == "PUT" and r.status_code < 300:
            dav.files[url.split("/dav/", 1)[1]] = b"corrupt"
        return r

    dav.request = corrupting
    assert migrate(v, ad, apply=True)["counts"] == {"verify_failed": 4}


def test_plan_excludes_profiles_and_symlinks(tmp_path):
    v = _vault(tmp_path)
    (v / "shared").mkdir()
    (v / "shared" / "om-alice.md").write_text("profile")
    (v / "link.md").symlink_to(v / "README.md")
    plan = vault_user_files(v)
    assert "shared/om-alice.md" not in plan and "link.md" not in plan


def test_too_large_file_is_reported_not_uploaded(tmp_path, monkeypatch):
    from memaix_gateway import files_migrate

    monkeypatch.setattr(files_migrate, "MAX_MIGRATE_BYTES", 3)
    ad, dav = _adapter()
    rep = migrate(_vault(tmp_path), ad, apply=True)
    assert rep["counts"].get("too_large", 0) >= 1
    assert "README.md" not in dav.files or len(dav.files["README.md"]) <= 3


def test_one_failing_file_does_not_abort_report(tmp_path):
    v = _vault(tmp_path)
    ad, _ = _adapter()
    real = ad.write_binary

    def flaky(path, data, **kw):
        if path.endswith("README.md"):
            raise RuntimeError("boom")
        return real(path, data, **kw)

    ad.write_binary = flaky
    rep = migrate(v, ad, apply=True)
    assert rep["counts"] == {"error": 1, "migrated": 3}


def test_write_into_existing_folder_is_one_request():
    ad, dav = _adapter()
    ad.write_file("/d/a.md", "1")
    dav.calls.clear()
    ad.write_file("/d/b.md", "2")
    assert dav.calls == [("PUT", "d/b.md")]


def test_mkcol_423_is_retried(monkeypatch):
    from memaix_gateway.connectors.adapters import files_webdav as fw

    monkeypatch.setattr(fw, "_sleep", lambda _s: None)
    ad, dav = _adapter()
    real = dav.request
    state = {"n": 0}

    def locked_once(method, url, **kw):
        if method == "MKCOL" and state["n"] == 0:
            state["n"] += 1
            return _Resp(423)
        return real(method, url, **kw)

    dav.request = locked_once
    ad.write_file("/d/a.md", "1")
    assert dav.files["d/a.md"] == b"1"


def test_parent_is_file_gives_clean_error():
    ad, dav = _adapter()
    dav.files["d"] = b"i am a file"
    dav.dirs.add("d")  # fake answers 405 for MKCOL, then PUT still 409? make PUT 409
    real = dav.request

    def always_409(method, url, **kw):
        if method == "PUT":
            return _Resp(409)
        return real(method, url, **kw)

    dav.request = always_409
    with pytest.raises(ValueError) as e:
        ad.write_file("/d/a.md", "1")
    assert "dav" not in str(e.value) and "https" not in str(e.value)


def test_read_binary_cap_refuses_before_download():
    ad, dav = _adapter()
    dav.files["big.bin"] = b"\0" * 10
    from memaix_gateway.connectors.adapters.files_webdav import FileTooLarge

    with pytest.raises(FileTooLarge):
        ad.read_binary("/big.bin", max_bytes=5)


def test_binary_accepts_wrapped_base64_and_rejects_empty(acl):
    ad, dav = _adapter()
    wrapped = base64.encodebytes(b"hello world" * 10).decode()  # contains newlines
    out = t_nc.nc_files_write_binary(acl, "alice", "p", "/w.txt", wrapped, _files=ad)
    assert out["size"] == 110
    for empty in ("", "  \n"):
        with pytest.raises(ValueError) as caught:
            t_nc.nc_files_write_binary(acl, "alice", "p", "/e.txt", empty, _files=ad)
        assert str(caught.value) == "The file is empty."
