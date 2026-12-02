# SPDX-License-Identifier: AGPL-3.0-or-later
"""file_store: gate, marker, router, VaultStore/NcStore (PR 2 of the single master
file store). Gate off must leave every existing behaviour untouched."""

from __future__ import annotations

import pytest
import requests

from memaix_gateway import file_store as fs
from memaix_gateway.acl import AccessDenied, Acl
from memaix_gateway.connectors.adapters import files_webdav as dav
from memaix_gateway.file_store import FileStoreError, NcStore, VaultStore, route, route_move
from memaix_gateway.tools import files as t_files

ON = {"file_store_routing": True}
OFF: dict = {}


def _acl(vault, **proj) -> Acl:
    p = {"vault": str(vault), "files": {"url": "https://h/dav/"}}
    p.update(proj)
    return Acl(
        users={"alice": {"grants": {"p": "owner", "q": "owner"}}, "bob": {"grants": {"q": "owner"}}},
        projects={"p": p, "q": {"vault": str(vault), "files": {"url": "https://h/dav/"}}},
    )


ACTIVE = {"single_file_store": True, "file_store_active": True}


@pytest.fixture()
def vault(tmp_path):
    v = tmp_path / "vault"
    v.mkdir()
    return v


class FakeNc:
    """Duck-typed FilesBackend: just enough of the adapter for NcStore."""

    def __init__(self):
        self.files: dict[str, bytes] = {}
        self.calls: list[tuple] = []
        self.raise_on: Exception | None = None

    def _maybe(self):
        if self.raise_on is not None:
            raise self.raise_on

    def stat(self, path):
        self.calls.append(("stat", path))
        self._maybe()
        if path in self.files:
            return {"type": "file", "size": len(self.files[path])}
        if any(k.startswith(path + "/") for k in self.files):
            return {"type": "dir", "size": None}
        return None

    def list_files(self, path):
        self.calls.append(("list", path))
        self._maybe()
        base = path.strip("/")
        pre = base + "/" if base else ""
        names = {k[len(pre):].split("/")[0] for k in self.files if k.startswith(pre)}
        return [
            {"name": n, "type": "file" if pre + n in self.files else "dir", "size": len(self.files[pre + n]) if pre + n in self.files else None}
            for n in sorted(names)
        ]

    def read_binary(self, path, max_bytes=None):
        self.calls.append(("read", path))
        self._maybe()
        if path not in self.files:
            raise dav.NotFound(path)
        if max_bytes is not None and len(self.files[path]) > max_bytes:
            raise dav.FileTooLarge(path)
        return self.files[path]

    def write_file(self, path, content, *, create_only=False):
        self.calls.append(("write", path, create_only))
        self._maybe()
        if create_only and path in self.files:
            raise dav.FileExists(path)
        self.files[path] = content.encode()
        return f"ok: {path}"

    def search_files(self, query, path):
        self.calls.append(("search", path))
        self._maybe()
        return [
            {"path": "/" + k, "matches": [{"line": 1, "text": v.decode()}]}
            for k, v in sorted(self.files.items())
            if query in v.decode()
        ]


def _nc(acl, backend, cfg=ON):
    return NcStore(acl, "alice", "p", backend, memaix_cfg=lambda: cfg)


def _vs(acl, cfg=ON):
    return VaultStore(acl, "alice", "p", memaix_cfg=lambda: cfg)


# ----------------------------------------------------------------- gate and mode


def test_gate_defaults_off_and_mode_is_vault(vault):
    acl = _acl(vault, **ACTIVE)
    assert fs.gate_on(OFF) is False
    assert fs.file_store_mode(acl, "p", OFF) == "vault"


@pytest.mark.parametrize("bad", ["true", "yes", 1, 0, [], {}, "false"])
def test_garbage_gate_fails_closed(vault, bad):
    acl = _acl(vault, **ACTIVE)
    with pytest.raises(FileStoreError) as e:
        fs.file_store_mode(acl, "p", {"file_store_routing": bad})
    assert e.value.code == "invalid_config"


def test_non_mapping_config_fails_closed(vault):
    with pytest.raises(FileStoreError):
        fs.gate_on(["file_store_routing"])  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "proj, expected",
    [
        ({}, "vault"),
        ({"single_file_store": True}, "vault"),  # flagged but not activated: today's guard stays
        ({"file_store_active": True}, "vault"),  # marker without the flag
        ({"single_file_store": True, "file_store_active": False}, "vault"),
        ({"single_file_store": True, "file_store_active": True}, "nextcloud"),
    ],
)
def test_mode_needs_gate_flag_and_marker(vault, proj, expected):
    assert fs.file_store_mode(_acl(vault, **proj), "p", ON) == expected


def test_mode_needs_files_resource(vault):
    acl = _acl(vault, **ACTIVE)
    acl.projects["p"].pop("files")
    assert fs.file_store_mode(acl, "p", ON) == "vault"


@pytest.mark.parametrize("bad", ["true", 1, "yes", []])
def test_garbage_marker_fails_closed_when_gate_on(vault, bad):
    acl = _acl(vault, single_file_store=True, file_store_active=bad)
    with pytest.raises(FileStoreError) as e:
        fs.file_store_mode(acl, "p", ON)
    assert e.value.code == "invalid_config"


def test_garbage_single_file_store_fails_closed_when_gate_on(vault):
    acl = _acl(vault, single_file_store="true", file_store_active=True)
    with pytest.raises(FileStoreError):
        fs.file_store_mode(acl, "p", ON)


def test_gate_off_ignores_markers_entirely(vault):
    acl = _acl(vault, single_file_store=True, file_store_active="garbage")
    assert fs.file_store_mode(acl, "p", OFF) == "vault"


def test_validate_config_reports_problems(vault):
    acl = _acl(vault, file_store_active="yes", file_store_freeze=1)
    problems = fs.validate_config(acl, {"file_store_routing": "on"})
    assert len(problems) == 3
    assert fs.validate_config(_acl(vault, **ACTIVE), ON) == []


def test_validate_config_flags_active_without_single_file_store(vault):
    problems = fs.validate_config(_acl(vault, file_store_active=True), ON)
    assert len(problems) == 1


# ------------------------------------------------------------------------ router


def test_gate_off_routes_everything_to_vault_unchanged(vault):
    acl = _acl(vault, **ACTIVE)
    for path in ("notes/a.md", "memory/x.md", "Memory/x", "../x", "a\\b", "", "/"):
        r = route(acl, "p", path, op="write", memaix_cfg=OFF)
        assert r.layer == "vault"
        assert r.rel == path


def test_gate_off_ignores_freeze(vault):
    acl = _acl(vault, file_store_freeze=True)
    assert route(acl, "p", "a.md", op="write", memaix_cfg=OFF).layer == "vault"


@pytest.mark.parametrize("path", ["notes/a.md", "/notes/a.md", "a.md", "docs//".rstrip("/"), "decisions/d.md"])
def test_active_project_user_paths_go_to_nextcloud(vault, path):
    r = route(_acl(vault, **ACTIVE), "p", path, op="write", memaix_cfg=ON)
    assert r.layer == "nextcloud"


@pytest.mark.parametrize("path", ["memory/x.md", "backlog/a/b.md", "pm/p.md", "shared/onboarding-interview.md", "shared/om-alice.md"])
def test_exact_state_goes_to_vault(vault, path):
    assert route(_acl(vault, **ACTIVE), "p", path, op="write", memaix_cfg=ON).layer == "vault"


def test_state_dir_itself_is_vault_for_reads_and_refused_for_writes(vault):
    acl = _acl(vault, **ACTIVE)
    assert route(acl, "p", "memory", op="list", memaix_cfg=ON).layer == "vault"
    with pytest.raises(FileStoreError) as e:
        route(acl, "p", "memory", op="write", memaix_cfg=ON)
    assert e.value.code == "reserved"


@pytest.mark.parametrize(
    "path",
    ["Memory/x.md", "MEMORY/x.md", "memory~1/x.md", "MEMORY~1", "Backlog/a.md", "PM/a.md", "Shared/Onboarding-Interview.md",
     "memory​/x.md", "_system/x", "calendar_sources/a", ".trash/a", "a/.trash/b", "a/.TRASH", "booking_settings/x"],
)
def test_lookalikes_and_reserved_names_are_refused_never_nextcloud(vault, path):
    with pytest.raises(FileStoreError) as e:
        route(_acl(vault, **ACTIVE), "p", path, op="write", memaix_cfg=ON)
    assert e.value.code == "reserved"


@pytest.mark.parametrize("path", ["../x", "a/../b", "a/./b", "a//b", "a\\b", "a\x00b", "a\nb", "x" * 1025, "", "/", "//"])
def test_malformed_paths_are_refused_for_writes(vault, path):
    with pytest.raises(FileStoreError) as e:
        route(_acl(vault, **ACTIVE), "p", path, op="write", memaix_cfg=ON)
    assert e.value.code == "invalid_path"


def test_non_string_path_and_unknown_op_are_refused(vault):
    acl = _acl(vault, **ACTIVE)
    for bad in (None, 5, b"a", ["a"]):
        with pytest.raises(FileStoreError):
            route(acl, "p", bad, op="read", memaix_cfg=ON)
        with pytest.raises(FileStoreError):
            route(acl, "p", bad, op="read", memaix_cfg=OFF)
    with pytest.raises(FileStoreError):
        route(acl, "p", "a", op="chmod", memaix_cfg=ON)


def test_root_only_for_list_stat_search(vault):
    acl = _acl(vault, **ACTIVE)
    for op in ("list", "stat", "search"):
        r = route(acl, "p", "/", op=op, memaix_cfg=ON)
        assert (r.layer, r.rel) == ("nextcloud", "")
    for op in ("read", "write", "move", "delete", "restore"):
        with pytest.raises(FileStoreError):
            route(acl, "p", "/", op=op, memaix_cfg=ON)


def test_unknown_project_is_refused(vault):
    with pytest.raises(FileStoreError) as e:
        route(_acl(vault), "nope", "a", op="read", memaix_cfg=OFF)
    assert e.value.code == "not_found"


def test_freeze_blocks_writes_in_every_mode_but_not_reads(vault):
    for proj in ({"file_store_freeze": True}, {**ACTIVE, "file_store_freeze": True}):
        acl = _acl(vault, **proj)
        for op in ("write", "move", "delete", "restore"):
            with pytest.raises(FileStoreError) as e:
                route(acl, "p", "a.md", op=op, memaix_cfg=ON)
            assert e.value.code == "frozen"
        assert route(acl, "p", "a.md", op="read", memaix_cfg=ON).layer in ("vault", "nextcloud")


def test_garbage_freeze_fails_closed(vault):
    acl = _acl(vault, file_store_freeze="false")
    with pytest.raises(FileStoreError) as e:
        route(acl, "p", "a.md", op="write", memaix_cfg=ON)
    assert e.value.code == "invalid_config"


def test_move_across_layers_is_refused(vault):
    acl = _acl(vault, **ACTIVE)
    with pytest.raises(FileStoreError) as e:
        route_move(acl, "p", "memory/x.md", "notes/x.md", memaix_cfg=ON)
    assert e.value.code == "cross_store"
    a, b = route_move(acl, "p", "a.md", "b/c.md", memaix_cfg=ON)
    assert (a.layer, b.layer) == ("nextcloud", "nextcloud")


def test_move_refuses_reserved_destination(vault):
    with pytest.raises(FileStoreError):
        route_move(_acl(vault, **ACTIVE), "p", "a.md", "Memory/a.md", memaix_cfg=ON)


def test_other_projects_are_independent(vault):
    acl = _acl(vault, **ACTIVE)
    assert route(acl, "q", "a.md", op="write", memaix_cfg=ON).layer == "vault"  # q is not activated


# -------------------------------------------------------------------- VaultStore


def test_vaultstore_roundtrip_gate_off_matches_tools(vault):
    acl = _acl(vault)
    st = _vs(acl, OFF)
    st.write_text("n/a.md", "hello")
    assert st.read_text("n/a.md").text == "hello"
    assert t_files.read_file(acl, "alice", "p", "n/a.md") == "hello"
    assert [e.as_dict() for e in st.list("n")] == [{"name": "a.md", "type": "file", "size": 5}]
    assert st.stat("n/a.md").size == 5
    assert st.stat("n").type == "dir"
    assert st.stat("zzz") is None
    assert st.list("zzz") == []
    assert st.search("ell").matches[0]["path"] == "n/a.md"


def test_vaultstore_errors_have_fixed_codes(vault):
    st = _vs(_acl(vault), OFF)
    with pytest.raises(FileStoreError) as e:
        st.read_text("missing.md")
    assert e.value.code == "not_found"
    with pytest.raises(FileStoreError) as e:
        st.write_text("../x.md", "x")
    assert e.value.code == "invalid_path"
    with pytest.raises(FileStoreError) as e:
        st.write_text("a.md", "x" * (fs.MAX_WRITE_BYTES + 1))
    assert e.value.code == "too_large"
    with pytest.raises(FileStoreError) as e:
        st.write_text("a.md", "x", if_match="abc")
    assert e.value.code == "unsupported"


def test_vaultstore_create_only_and_protected(vault):
    st = _vs(_acl(vault), OFF)
    st.write_text("a.md", "one", create_only=True)
    with pytest.raises(FileStoreError) as e:
        st.write_text("a.md", "two", create_only=True)
    assert e.value.code == "exists"
    assert st.read_text("a.md").text == "one"
    st.write_text("decisions/d.md", "v1")
    with pytest.raises(FileStoreError) as e:
        st.write_text("decisions/d.md", "v2")
    assert e.value.code == "protected"
    st.write_text("decisions/d.md", "v2", protected=True)
    assert st.read_text("decisions/d.md").text == "v2"


def test_vaultstore_read_cap(vault):
    st = _vs(_acl(vault), OFF)
    st.write_text("a.md", "x" * 100)
    with pytest.raises(FileStoreError) as e:
        st.read_text("a.md", max_bytes=10)
    assert e.value.code == "too_large"


def test_vaultstore_refuses_user_paths_in_active_project(vault):
    acl = _acl(vault, **ACTIVE)
    st = _vs(acl)
    for op in (lambda: st.write_text("notes.md", "x"), lambda: st.read_text("notes.md"), lambda: st.list("notes"), lambda: st.stat("notes.md")):
        with pytest.raises(FileStoreError) as e:
            op()
        assert e.value.code == "wrong_layer"
    assert not (vault / "notes.md").exists()


def test_vaultstore_still_handles_state_in_active_project(vault):
    st = _vs(_acl(vault, **ACTIVE))
    st.write_text("memory/x.md", "m")
    assert (vault / "memory" / "x.md").read_text() == "m"


def test_vaultstore_write_rechecks_mode_inside_the_lock(vault):
    """The project is activated between the first route() and the write: nothing may reach the vault."""
    acl = _acl(vault)
    calls = []

    def cfg():
        calls.append(1)
        if len(calls) == 2:  # the recheck inside the vault lock
            acl.projects["p"].update(ACTIVE)
        return ON

    st = VaultStore(acl, "alice", "p", memaix_cfg=cfg)
    with pytest.raises(FileStoreError) as e:
        st.write_text("notes.md", "x")
    assert e.value.code == "wrong_layer"
    assert not (vault / "notes.md").exists()


def test_vaultstore_denies_without_grant(vault):
    st = VaultStore(_acl(vault), "bob", "p", memaix_cfg=lambda: OFF)
    with pytest.raises(AccessDenied):
        st.read_text("a.md")
    assert not (vault / "a.md").exists()


# ----------------------------------------------------------------------- NcStore


def test_ncstore_refuses_everything_when_gate_off(vault):
    nc = FakeNc()
    st = _nc(_acl(vault, **ACTIVE), nc, OFF)
    for op in (lambda: st.list("a"), lambda: st.stat("a"), lambda: st.read_text("a.md"), lambda: st.write_text("a.md", "x"), lambda: st.search("x")):
        with pytest.raises(FileStoreError) as e:
            op()
        assert e.value.code == "wrong_layer"
    assert nc.calls == []


def test_ncstore_refuses_unactivated_project(vault):
    nc = FakeNc()
    st = _nc(_acl(vault, single_file_store=True), nc, ON)
    with pytest.raises(FileStoreError):
        st.write_text("a.md", "x")
    assert nc.calls == []


def test_ncstore_never_sees_state_or_lookalikes(vault):
    nc = FakeNc()
    st = _nc(_acl(vault, **ACTIVE), nc)
    for path in ("memory/x.md", "Memory/x.md", ".trash/a", "_system/a", "../a"):
        with pytest.raises(FileStoreError):
            st.write_text(path, "x")
    assert nc.calls == []


def test_ncstore_roundtrip(vault):
    nc = FakeNc()
    st = _nc(_acl(vault, **ACTIVE), nc)
    st.write_text("/docs/a.md", "hello ä")
    assert st.read_text("docs/a.md").text == "hello ä"
    assert [e.as_dict() for e in st.list("docs")] == [{"name": "a.md", "type": "file", "size": 8}]
    assert [e.name for e in st.list("/")] == ["docs"]
    assert st.stat("docs").type == "dir"
    assert st.stat("nope") is None
    assert st.list("nope") == []
    assert st.search("hello").matches[0]["path"] == "docs/a.md"  # no leading slash, as in the vault


def test_ncstore_list_of_a_file_is_one_entry(vault):
    nc = FakeNc()
    nc.files["docs/a.md"] = b"abc"
    entries = _nc(_acl(vault, **ACTIVE), nc).list("docs/a.md")
    assert [e.as_dict() for e in entries] == [{"name": "a.md", "type": "file", "size": 3}]


def test_ncstore_create_only_and_protected(vault):
    nc = FakeNc()
    st = _nc(_acl(vault, **ACTIVE), nc)
    st.write_text("a.md", "one", create_only=True)
    with pytest.raises(FileStoreError) as e:
        st.write_text("a.md", "two", create_only=True)
    assert e.value.code == "exists"
    st.write_text("decisions/d.md", "v1")
    with pytest.raises(FileStoreError) as e:
        st.write_text("decisions/d.md", "v2")
    assert e.value.code == "protected"
    assert nc.files["decisions/d.md"] == b"v1"
    st.write_text("decisions/d.md", "v2", protected=True)
    assert nc.files["decisions/d.md"] == b"v2"


def test_ncstore_write_size_cap_and_bad_arguments(vault):
    nc = FakeNc()
    st = _nc(_acl(vault, **ACTIVE), nc)
    with pytest.raises(FileStoreError) as e:
        st.write_text("a.md", "x" * (fs.MAX_WRITE_BYTES + 1))
    assert e.value.code == "too_large"
    with pytest.raises(FileStoreError) as e:
        st.write_text("a.md", "x", protected="yes")  # type: ignore[arg-type]
    assert e.value.code == "invalid_argument"
    assert nc.calls == []


def test_ncstore_read_is_strict_utf8_and_capped(vault):
    nc = FakeNc()
    nc.files["bin.dat"] = b"\xff\xfe\x00"
    nc.files["big.md"] = b"x" * 50
    st = _nc(_acl(vault, **ACTIVE), nc)
    with pytest.raises(FileStoreError) as e:
        st.read_text("bin.dat")
    assert e.value.code == "not_text"
    with pytest.raises(FileStoreError) as e:
        st.read_text("big.md", max_bytes=10)
    assert e.value.code == "too_large"
    with pytest.raises(FileStoreError) as e:
        st.read_text("missing.md")
    assert e.value.code == "not_found"


def test_ncstore_errors_never_leak_url_or_account(vault):
    nc = FakeNc()
    nc.raise_on = requests.ConnectionError("HTTPSConnectionPool(host='nc.example.org'): https://nc.example.org/remote.php/dav/files/memaix-p/a.md")
    st = _nc(_acl(vault, **ACTIVE), nc)
    for op in (lambda: st.read_text("a.md"), lambda: st.list("a"), lambda: st.stat("a"), lambda: st.search("x"), lambda: st.write_text("a.md", "x")):
        with pytest.raises(FileStoreError) as e:
            op()
        text = f"{e.value} {e.value.message} {e.value!r}"
        assert "://" not in text
        assert "memaix-p" not in text
        assert "example" not in text


def test_ncstore_http_404_is_not_found_and_other_http_is_unavailable(vault):
    class Resp:
        def __init__(self, code):
            self.status_code = code

    nc = FakeNc()
    st = _nc(_acl(vault, **ACTIVE), nc)
    nc.raise_on = requests.HTTPError("x", response=Resp(404))
    with pytest.raises(FileStoreError) as e:
        st.read_text("a.md")
    assert e.value.code == "not_found"
    nc.raise_on = requests.HTTPError("x", response=Resp(503))
    with pytest.raises(FileStoreError) as e:
        st.read_text("a.md")
    assert e.value.code == "unavailable"


def test_ncstore_write_after_possible_send_is_uncertain_not_retried(vault):
    nc = FakeNc()
    nc.raise_on = requests.ReadTimeout("boom")  # the PUT may have reached the server
    st = _nc(_acl(vault, **ACTIVE), nc)
    with pytest.raises(FileStoreError) as e:
        st.write_text("a.md", "x")
    assert e.value.code == "uncertain"
    assert [c for c in nc.calls if c[0] == "write"] == [("write", "a.md", False)]


def test_ncstore_write_never_sent_is_unavailable(vault):
    nc = FakeNc()
    nc.raise_on = requests.ConnectTimeout("boom")
    st = _nc(_acl(vault, **ACTIVE), nc)
    with pytest.raises(FileStoreError) as e:
        st.write_text("a.md", "x")
    assert e.value.code == "unavailable"


def test_ncstore_frozen_project_refuses_writes_but_reads(vault):
    nc = FakeNc()
    nc.files["a.md"] = b"x"
    st = _nc(_acl(vault, file_store_freeze=True, **ACTIVE), nc)
    with pytest.raises(FileStoreError) as e:
        st.write_text("b.md", "y")
    assert e.value.code == "frozen"
    assert st.read_text("a.md").text == "x"


def test_ncstore_denies_without_grant(vault):
    nc = FakeNc()
    st = NcStore(_acl(vault, **ACTIVE), "bob", "p", nc, memaix_cfg=lambda: ON)
    with pytest.raises(AccessDenied):
        st.read_text("a.md")
    assert nc.calls == []


def test_error_codes_all_have_fixed_text_without_urls():
    for code, msg in fs._MESSAGES.items():
        assert "://" not in msg, code
    assert FileStoreError("bogus").code == "unavailable"


def test_only_the_routed_read_tools_import_file_store():
    """PR 3 wires the read paths and nothing else: every other module stays off the router until its PR."""
    import pathlib
    import re

    src = pathlib.Path(fs.__file__).parent
    pattern = re.compile(r"^\s*(from\s+\S*file_store\s+import|import\s+\S*file_store\b|from\s+\.+\s+import[^\n]*\bfile_store\b)", re.M)
    offenders = sorted(p.name for p in src.rglob("*.py") if p.name != "file_store.py" and pattern.search(p.read_text()))
    # PR 6: the sync classifies server names like a listing does. PR 8: the migration reports ask the router which names are
    # user files (file_store.nextcloud_owns), and file_store_switch reads the gate, the marker and the freeze.
    assert offenders == ["file_store_switch.py", "files_migrate.py", "files_routed.py", "nc_sync.py"]


def test_vault_store_os_errors_map_to_fixed_text(vault, monkeypatch):
    """IsADirectoryError/PermissionError must never travel on with an absolute path in str(exc)."""
    (vault / "d").mkdir()
    st = VaultStore(_acl(vault), "alice", "p", memaix_cfg=lambda: {})

    def boom(*_a, **_k):
        raise PermissionError(13, "denied", str(vault / "secret-path"))

    monkeypatch.setattr(t_files, "read_file", boom)
    monkeypatch.setattr(t_files, "write_file", boom)
    monkeypatch.setattr(t_files, "search_files", boom)
    for call in (lambda: st.read_text("d"), lambda: st.write_text("x.md", "hi"), lambda: st.search("q")):
        with pytest.raises(FileStoreError) as ei:
            call()
        assert ei.value.code == "unavailable"
        assert str(vault) not in str(ei.value)
