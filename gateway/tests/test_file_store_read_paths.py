# SPDX-License-Identifier: AGPL-3.0-or-later
"""files_list/read/search/stat and nc_files_list/read/search through the file store router (PR 3).

Two halves: (1) with the gate off, or on without the project's marker, every existing tool is
byte-for-byte what it was (same value, same exception class and text, backend never touched);
(2) with the gate on and the project active, the router picks the layer and the cache works."""

from __future__ import annotations

import pytest

import memaix_gateway.config as config_mod
import memaix_gateway.connectors.registry as registry_mod
from memaix_gateway import file_store, server
from memaix_gateway import file_store_cache as cache_mod
from memaix_gateway.acl import AccessDenied, Acl
from memaix_gateway.connectors.adapters import files_webdav as dav
from memaix_gateway.connectors.registry import ConnectorRegistry, ConnectorSpec
from memaix_gateway.notify.store import NotifyStore
from memaix_gateway.outbox.queue import ActionQueue
from memaix_gateway.rules.store import RulesStore
from memaix_gateway.safety.audit import AuditLog
from memaix_gateway.search.store import EmbeddingStore
from memaix_gateway.timeline.store import ActionsStore
from memaix_gateway.tools import files as t_files
from memaix_gateway.tools import files_routed
from memaix_gateway.tools import nc_files as t_nc

ACTIVE = {"single_file_store": True, "file_store_active": True}
FLAGGED_ONLY = {"single_file_store": True}
GATE_ON = {"file_store_routing": True}
MOD = "2026-12-01T10:00:00+00:00"
ETAG1 = '"etag-1"'


class SpyNc:
    """A Nextcloud backend that counts what it is asked, with the metadata methods of the adapter."""

    def __init__(self):
        self.files: dict[str, str] = {"docs/a.md": "alpha line", "docs/sub/b.md": "beta line", "top.md": "top line"}
        self.etags: dict[str, str] = {}
        self.calls: list[tuple] = []
        self.fail: Exception | None = None
        self.write_error: Exception | None = None
        self.write_kwargs: list[dict] = []
        self.extra_rows: list[dict] = []
        self.extra_hits: list[dict] = []

    def _etag(self, path):
        return self.etags.get(path, ETAG1)

    def _go(self, *call):
        self.calls.append(call)
        if self.fail is not None:
            raise self.fail

    def stat_info(self, path):
        self._go("stat", path)
        if not path:
            return {"type": "dir", "size": None, "etag": '"root"', "modified": MOD}
        if path in self.files:
            return {"type": "file", "size": len(self.files[path]), "etag": self._etag(path), "modified": MOD}
        if any(k.startswith(path + "/") for k in self.files):
            return {"type": "dir", "size": None, "etag": '"dir"', "modified": MOD}
        return None

    def list_info(self, path):
        self._go("list", path)
        base = path.strip("/")
        pre = base + "/" if base else ""
        names = sorted({k[len(pre):].split("/")[0] for k in self.files if k.startswith(pre)})
        rows = [
            {
                "name": n, "type": "file" if pre + n in self.files else "dir",
                "size": len(self.files[pre + n]) if pre + n in self.files else None,
                "etag": '"x"', "modified": MOD,
            }
            for n in names
        ]
        return rows + [r for r in self.extra_rows if not base]

    def read_text_conditional(self, path, max_bytes, if_none_match=None):
        self._go("read", path, if_none_match)
        if path not in self.files:
            raise dav.NotFound("nf")
        etag = self._etag(path)
        if if_none_match is not None and if_none_match == etag:
            return None, etag
        return self.files[path].encode(), etag

    def write_file(self, path, content, *, create_only=False, if_match=None):
        self._go("write", path)
        self.write_kwargs.append({"create_only": create_only, "if_match": if_match})
        if self.write_error is not None:
            raise self.write_error
        if create_only and path in self.files:
            raise dav.FileExists(path)
        if if_match is not None and self._etag(path) != if_match:
            raise dav.PreconditionFailed(path)
        self.files[path] = content
        self.etags[path] = '"etag-2"'
        return f"ok: {path}"

    def write_binary(self, path, data, *, create_only=False):
        self._go("write_binary", path)
        self.write_kwargs.append({"create_only": create_only})
        if create_only and path in self.files:
            raise dav.FileExists(path)
        self.files[path] = data.decode("latin-1")
        return f"ok: {path}"

    def search_files(self, query, path):
        self._go("search", path)
        base = path.strip("/")
        hits = [
            {"path": "/" + k, "matches": [{"line": 1, "text": v}]}
            for k, v in sorted(self.files.items())
            if query in v and (not base or k.startswith(base + "/"))
        ]
        return hits + self.extra_hits

    # legacy (non-metadata) surface used by the gate-off nc_files_* tools
    def list_files(self, path):
        self._go("legacy_list", path)
        return [{"name": "legacy.txt", "type": "file", "size": 3}]

    def read_file(self, path):
        self._go("legacy_read", path)
        return "legacy text"


@pytest.fixture()
def env(tmp_path, monkeypatch):
    vault = tmp_path / "vault"
    (vault / "docs").mkdir(parents=True)
    (vault / "docs" / "v.md").write_text("vault line")
    (vault / "memory").mkdir()
    (vault / "memory" / "m.md").write_text("memory line")
    acl = Acl(
        users={
            "alice": {"grants": {"proj": "owner", "other": "owner"}},
            "bob": {"grants": {"proj": "reader"}},
        },
        projects={
            "proj": {"vault": str(vault), "files": {"url": "https://nc.example.com/files/"}},
            "other": {"vault": str(vault), "files": {"url": "https://nc.example.com/files/"}},
        },
    )
    AuditLog._clear_instances()
    monkeypatch.setattr(server, "_acl", acl)
    monkeypatch.setattr(server, "_audit", AuditLog.for_path(tmp_path / "audit.db"))
    monkeypatch.setattr(server, "_outbox_queue", ActionQueue.for_path(tmp_path / "outbox.db"))
    monkeypatch.setattr(server, "_timeline_store", ActionsStore.for_path(tmp_path / "actions.db"))
    monkeypatch.setattr(server, "_search_store", EmbeddingStore.for_path(tmp_path / "index.db"))
    monkeypatch.setattr(server, "_search_embedder", None)
    monkeypatch.setattr(server, "_search_embedder_loaded", True)
    monkeypatch.setattr(server, "_notify_store", NotifyStore.for_path(tmp_path / "notify.db"))
    monkeypatch.setattr(server, "_rules_store", RulesStore.for_path(tmp_path / "rules.db"))
    monkeypatch.setenv("MEMAIX_USER", "alice")
    server._rate_limiter._windows.clear()
    cache_mod.DEFAULT_CACHE.clear()

    backend = SpyNc()
    reg = ConnectorRegistry()
    reg.register(ConnectorSpec(type="webdav", capability="files", auth="shared", factory=lambda *a: backend))
    monkeypatch.setattr(registry_mod, "_registry", reg)

    cfg: dict = {}
    real_load = config_mod.load

    def fake_load():
        data = real_load()
        data["memaix"] = cfg
        return data

    monkeypatch.setattr(config_mod, "load", fake_load)

    class Env:
        pass

    e = Env()
    e.vault, e.acl, e.backend, e.cfg = vault, acl, backend, cfg
    e.mark = lambda project="proj", **kw: acl.projects[project].update(kw)
    return e


def _outcome(fn, *args):
    """(value, None) or (None, (exception class, text)) so two calls can be compared exactly."""
    try:
        return fn(*args), None
    except Exception as exc:  # noqa: BLE001 - the whole point is to compare whatever came out
        return None, (type(exc), str(exc))


def _legacy_calls(env, user="alice"):
    acl = env.acl
    return {
        "files_list": lambda p, *a: t_files.list_files(acl, user, p, *a),
        "files_read": lambda p, *a: t_files.read_file(acl, user, p, *a),
        "files_search": lambda p, *a: t_files.search_files(acl, user, p, *a),
        "nc_files_list": lambda p, *a: t_nc.nc_files_list(acl, user, p, *a, _files=env.backend),
        "nc_files_read": lambda p, *a: t_nc.nc_files_read(acl, user, p, *a, _files=env.backend),
        "nc_files_search": lambda p, *a: t_nc.nc_files_search(acl, user, p, *a, _files=env.backend),
    }


def _arg_sets(tool):
    paths = ["/", "docs", "docs/v.md", "missing.md", "../x", "memory", "memory/m.md", "docs/sub", "a\\b", 7, ""]
    if tool.endswith("search"):
        return [("hello", p) for p in paths] + [("line",), ("line", "/"), ("", "/"), ("line", "docs")]
    if tool.endswith("list"):
        return [(p,) for p in paths] + [()]
    return [(p,) for p in paths]


GATE_OFF_STATES = {
    "no_gate": ({}, {}),
    "gate_false": ({"file_store_routing": False}, ACTIVE),
    "gate_on_without_marker": (GATE_ON, FLAGGED_ONLY),  # what access_admin writes on every new project
    "gate_on_marker_false": (GATE_ON, {"single_file_store": True, "file_store_active": False}),
    "gate_on_plain_project": (GATE_ON, {}),
    "gate_off_marker_garbage": ({}, {"single_file_store": True, "file_store_active": "yes"}),
}


@pytest.mark.parametrize("state", sorted(GATE_OFF_STATES))
@pytest.mark.parametrize("tool", ["files_list", "files_read", "files_search", "nc_files_list", "nc_files_read", "nc_files_search"])
def test_gate_off_is_identical_to_the_legacy_tool(env, state, tool):
    cfg, marks = GATE_OFF_STATES[state]
    env.cfg.update(cfg)
    env.mark(**marks)
    legacy = _legacy_calls(env)[tool]
    routed = getattr(server, tool)
    for args in _arg_sets(tool):
        server._rate_limiter._windows.clear()
        assert _outcome(routed, "proj", *args) == _outcome(legacy, "proj", *args)


@pytest.mark.parametrize("tool", ["files_list", "files_read", "files_search", "nc_files_list", "nc_files_read", "nc_files_search"])
def test_gate_on_without_marker_reader_matches_legacy(env, monkeypatch, tool):
    env.cfg.update(GATE_ON)
    env.mark(**FLAGGED_ONLY)
    monkeypatch.setenv("MEMAIX_USER", "bob")
    args = ("hello",) if tool.endswith("search") else ("docs",)
    legacy = _legacy_calls(env, "bob")[tool]
    assert _outcome(getattr(server, tool), "proj", *args) == _outcome(legacy, "proj", *args)


@pytest.mark.parametrize("tool", ["files_list", "files_read", "files_search"])
def test_gate_on_unknown_project_matches_legacy(env, tool):
    env.cfg.update(GATE_ON)
    args = ("hello",) if tool.endswith("search") else ("docs",)
    legacy = _legacy_calls(env)[tool]
    assert _outcome(getattr(server, tool), "nope", *args) == _outcome(legacy, "nope", *args)


@pytest.mark.parametrize("tool", ["nc_files_list", "nc_files_read", "nc_files_search"])
def test_unknown_project_in_nc_tools_fails_where_it_always_did(env, tool):
    env.cfg.update(GATE_ON)
    args = ("hello",) if tool.endswith("search") else ("docs",)
    with pytest.raises(ValueError, match="has no files configured"):
        getattr(server, tool)("nope", *args)


@pytest.mark.parametrize("state", sorted(GATE_OFF_STATES))
def test_gate_off_never_touches_the_router_or_the_metadata_backend(env, monkeypatch, state):
    cfg, marks = GATE_OFF_STATES[state]
    env.cfg.update(cfg)
    env.mark(**marks)

    def boom(*_a, **_k):
        raise AssertionError("router or NcStore used with the gate off")

    monkeypatch.setattr(file_store, "route", boom)
    monkeypatch.setattr(files_routed, "NcStore", boom)
    server.files_list("proj", "docs")
    server.files_read("proj", "docs/v.md")
    server.files_search("proj", "vault")
    server.nc_files_list("proj")
    server.nc_files_read("proj", "x")
    server.nc_files_search("proj", "alpha")
    assert [c for c in env.backend.calls if c[0] in ("stat", "list", "read")] == []
    assert [c[0] for c in env.backend.calls if c[0] == "search"] == ["search"]  # only nc_files_search's own call


def test_gate_off_nc_tools_still_use_the_legacy_adapter_calls(env):
    assert server.nc_files_list("proj") == [{"name": "legacy.txt", "type": "file", "size": 3}]
    assert server.nc_files_read("proj", "x") == "legacy text"


def test_gate_off_nc_search_has_no_untrusted_field(env):
    hits = server.nc_files_search("proj", "alpha")
    assert all("untrusted" not in h for h in hits)


def test_gate_off_files_stat_is_a_vault_stat(env):
    out = server.files_stat("proj", "docs/v.md")
    assert out == {"exists": True, "path": "docs/v.md", "type": "file", "size": len("vault line")}


def test_garbage_marker_fails_closed_when_the_gate_is_on(env):
    env.cfg.update(GATE_ON)
    env.mark(single_file_store=True, file_store_active="yes")
    with pytest.raises(ValueError, match="file store configuration is invalid"):
        server.files_read("proj", "docs/a.md")


# ------------------------------------------------------------------- routed (gate on, active)


@pytest.fixture()
def on(env):
    env.cfg.update(GATE_ON)
    env.mark(**ACTIVE)
    return env


def test_files_list_root_comes_from_nextcloud_with_etag_and_modified(on):
    rows = server.files_list("proj", "/")
    assert {"name": "docs", "type": "dir", "size": None, "etag": '"x"', "modified": MOD} in rows


def test_files_list_root_hides_state_and_reserved_names(on):
    on.backend.extra_rows = [
        {"name": "memory", "type": "dir", "size": None, "etag": '"x"', "modified": MOD},
        {"name": "Memory", "type": "dir", "size": None, "etag": '"x"', "modified": MOD},
        {"name": "backlog", "type": "dir", "size": None, "etag": '"x"', "modified": MOD},
        {"name": "_system", "type": "dir", "size": None, "etag": '"x"', "modified": MOD},
        {"name": "ok.md", "type": "file", "size": 1, "etag": '"x"', "modified": MOD},
    ]
    names = [r["name"] for r in server.files_list("proj", "/")]
    assert names == ["docs", "top.md", "ok.md"]


@pytest.mark.parametrize("bad", ["a/b", "..", "x\x00y", "", ".trash", "q\\r"])
def test_server_names_that_are_not_clean_are_skipped(on, bad):
    on.backend.extra_rows = [{"name": bad, "type": "file", "size": 1, "etag": None, "modified": None}]
    assert bad not in [r["name"] for r in server.files_list("proj", "/")]


def test_files_list_of_a_state_dir_goes_to_the_vault(on):
    assert [r["name"] for r in server.files_list("proj", "memory")] == ["m.md"]
    assert [c for c in on.backend.calls if c[0] == "list"] == []


def test_files_list_of_a_missing_path_is_empty(on):
    assert server.files_list("proj", "nope") == []


def test_files_list_of_a_file_is_one_entry(on):
    rows = server.files_list("proj", "docs/a.md")
    assert [r["name"] for r in rows] == ["a.md"]


def test_second_list_is_cached_and_marked(on):
    server.files_list("proj", "docs")
    again = server.files_list("proj", "docs")
    assert again[0]["cached"] is True
    assert [c for c in on.backend.calls if c[0] == "list"] == [("list", "docs")]


def test_a_fresh_list_carries_no_cached_marker(on):
    assert "cached" not in server.files_list("proj", "docs")[0]


def test_files_read_returns_text_and_stays_a_str(on):
    out = server.files_read("proj", "docs/a.md")
    assert out == "alpha line"
    assert type(out) is str


def test_second_read_is_validated_with_the_etag_and_served_from_cache(on):
    server.files_read("proj", "docs/a.md")
    out = server.files_read("proj", "docs/a.md")
    reads = [c for c in on.backend.calls if c[0] == "read"]
    assert out == "alpha line"
    assert reads == [("read", "docs/a.md", None), ("read", "docs/a.md", ETAG1)]


def test_a_changed_file_is_never_served_stale(on):
    server.files_read("proj", "docs/a.md")
    on.backend.files["docs/a.md"] = "changed"
    on.backend.etags["docs/a.md"] = '"etag-9"'
    assert server.files_read("proj", "docs/a.md") == "changed"


def test_outage_with_a_warm_cache_is_a_hard_error_not_stale_text(on):
    server.files_read("proj", "docs/a.md")
    on.backend.fail = dav.TransportError("down")
    with pytest.raises(ValueError, match="unavailable: 'docs/a.md': file storage unavailable"):
        server.files_read("proj", "docs/a.md")


def test_read_of_a_state_file_goes_to_the_vault(on):
    assert server.files_read("proj", "memory/m.md") == "memory line"
    assert [c for c in on.backend.calls if c[0] == "read"] == []


def test_read_of_a_missing_file_is_a_fixed_text(on):
    with pytest.raises(ValueError, match="^not found$"):
        server.files_read("proj", "nope.md")


@pytest.mark.parametrize("bad", ["../x", "a\\b", "docs/../x", "Memory/x", ".trash/x", "docs/.trash/x"])
def test_unclean_or_lookalike_paths_are_refused_before_any_backend_call(on, bad):
    with pytest.raises(ValueError):
        server.files_read("proj", bad)
    assert on.backend.calls == []


def test_non_string_path_is_refused(on):
    with pytest.raises(ValueError, match="^invalid path$"):
        server.files_read("proj", 7)  # type: ignore[arg-type]


def test_acl_is_checked_before_a_warm_cache(on, monkeypatch):
    server.files_read("proj", "docs/a.md")
    monkeypatch.setenv("MEMAIX_USER", "bob")
    with pytest.raises(AccessDenied):
        server.files_read("proj", "docs/a.md")


def test_acl_is_checked_before_a_warm_list_cache(on, monkeypatch):
    server.files_list("proj", "docs")
    monkeypatch.setenv("MEMAIX_USER", "bob")
    with pytest.raises(AccessDenied):
        server.files_list("proj", "docs")


def test_cache_does_not_cross_projects(on):
    on.mark("other", **ACTIVE)
    server.files_read("proj", "docs/a.md")
    server.files_read("other", "docs/a.md")
    reads = [c for c in on.backend.calls if c[0] == "read"]
    assert reads == [("read", "docs/a.md", None), ("read", "docs/a.md", None)]


def test_other_spellings_of_the_path_share_one_entry(on):
    server.files_read("proj", "docs/a.md")
    server.files_read("proj", "/docs/a.md/")
    assert [c[2] for c in on.backend.calls if c[0] == "read"] == [None, ETAG1]


def test_a_write_through_the_store_invalidates_the_entry(on):
    server.files_read("proj", "docs/a.md")
    store = file_store.NcStore(on.acl, "alice", "proj", on.backend, memaix_cfg=lambda: on.cfg)
    store.write_text("docs/a.md", "rewritten")
    assert server.files_read("proj", "docs/a.md") == "rewritten"


def test_a_failed_write_still_invalidates(on):
    server.files_read("proj", "docs/a.md")
    store = file_store.NcStore(on.acl, "alice", "proj", on.backend, memaix_cfg=lambda: on.cfg)
    on.backend.fail = dav.TransportError("boom")
    with pytest.raises(file_store.FileStoreError):
        store.write_text("docs/a.md", "x")
    on.backend.fail = None
    server.files_read("proj", "docs/a.md")
    assert [c[2] for c in on.backend.calls if c[0] == "read"] == [None, None]


def test_files_stat_of_a_file(on):
    out = server.files_stat("proj", "docs/a.md")
    assert out == {"exists": True, "path": "docs/a.md", "type": "file", "size": 10, "etag": ETAG1, "modified": MOD}


def test_files_stat_second_call_is_cached(on):
    server.files_stat("proj", "docs/a.md")
    out = server.files_stat("proj", "docs/a.md")
    assert out["cached"] is True
    assert "age_s" in out


def test_files_stat_of_a_missing_path_says_so_and_is_not_cached(on):
    assert server.files_stat("proj", "nope") == {"exists": False, "path": "nope"}
    server.files_stat("proj", "nope")
    assert [c for c in on.backend.calls if c[0] == "stat"] == [("stat", "nope"), ("stat", "nope")]


def test_files_stat_of_a_state_path_goes_to_the_vault(on):
    out = server.files_stat("proj", "memory/m.md")
    assert out["type"] == "file"
    assert [c for c in on.backend.calls if c[0] == "stat"] == []


@pytest.mark.parametrize("bad", ["../x", "Memory/x", ".trash", 5])
def test_files_stat_refuses_bad_paths(on, bad):
    with pytest.raises(ValueError):
        server.files_stat("proj", bad)


def test_files_stat_needs_a_collaborator(on, monkeypatch):
    monkeypatch.setenv("MEMAIX_USER", "bob")
    with pytest.raises(AccessDenied):
        server.files_stat("proj", "docs/a.md")


def test_files_stat_unknown_project_is_denied(on):
    with pytest.raises(AccessDenied):
        server.files_stat("nope", "x")


def test_search_hits_from_nextcloud_are_marked_untrusted(on):
    hits = server.files_search("proj", "alpha")
    assert hits == [{"path": "docs/a.md", "matches": [{"line": 1, "text": "alpha line"}], "untrusted": True}]


def test_search_drops_hits_under_shadowed_or_unclean_paths(on):
    on.backend.extra_hits = [
        {"path": "/memory/evil.md", "matches": [{"line": 1, "text": "alpha"}]},
        {"path": "/Memory/evil.md", "matches": [{"line": 1, "text": "alpha"}]},
        {"path": "/a/../b", "matches": [{"line": 1, "text": "alpha"}]},
    ]
    assert [h["path"] for h in server.files_search("proj", "alpha")] == ["docs/a.md"]


def test_search_of_a_state_dir_goes_to_the_vault_without_the_marker(on):
    hits = server.files_search("proj", "memory", "memory")
    assert [h["path"] for h in hits] == ["memory/m.md"]
    assert "untrusted" not in hits[0]


def test_a_too_large_search_keeps_its_legacy_text(on):
    on.backend.fail = dav.SearchTooLarge("too_large: narrow the path")
    with pytest.raises(ValueError, match="^too_large: narrow the path$"):
        server.files_search("proj", "alpha")


def test_a_too_large_tree_keeps_its_legacy_text(on):
    on.backend.fail = dav.TreeTooLarge("many")
    with pytest.raises(ValueError, match="^too_large: narrow the path$"):
        server.files_search("proj", "alpha")


def test_a_transport_failure_in_search_is_unavailable_with_the_clients_path(on):
    on.backend.fail = dav.TransportError("down")
    with pytest.raises(ValueError, match="^unavailable: '/': file storage unavailable$"):
        server.files_search("proj", "alpha")


@pytest.mark.parametrize("bad", ["", "   ", "x" * 201])
def test_routed_search_refuses_an_empty_or_long_query_with_the_adapters_text(on, bad):
    with pytest.raises(ValueError, match="^query must be 1-200 characters$"):
        server.files_search("proj", bad)
    assert on.backend.calls == []


def test_nextcloud_search_has_its_own_lower_rate_limit(on):
    for _ in range(server._SEARCH_LIMIT_PER_MIN):
        server.files_search("proj", "alpha")
        server._rate_limiter._windows.pop("user:alice", None)
        server._rate_limiter._windows.pop("project:proj", None)
    with pytest.raises(RuntimeError, match="rate_limited: search quota exceeded"):
        server.files_search("proj", "alpha")


def test_the_search_limit_does_not_apply_to_a_vault_search(on):
    for _ in range(server._SEARCH_LIMIT_PER_MIN + 3):
        server._rate_limiter._windows.clear()
        server.files_search("proj", "memory", "memory")


def test_nc_tools_use_the_same_routed_path_when_active(on):
    assert [r["name"] for r in server.nc_files_list("proj", "docs")] == ["a.md", "sub"]
    assert server.nc_files_read("proj", "docs/a.md") == "alpha line"
    assert server.nc_files_search("proj", "alpha")[0]["untrusted"] is True


def test_nc_tools_refuse_lookalike_paths_when_active(on):
    with pytest.raises(ValueError):
        server.nc_files_read("proj", "Memory/x")
    assert on.backend.calls == []


def test_files_tools_are_audited(on):
    server.files_list("proj", "docs")
    server.files_stat("proj", "docs/a.md")
    tools = [e["tool"] for e in server._get_audit().tail(5)]
    assert "files_list" in tools
    assert "files_stat" in tools


def test_error_texts_never_carry_urls_accounts_or_content(on):
    on.backend.fail = dav.TransportError("https://nc.example.com/remote.php/dav/files/memaix-proj/secret.txt")
    with pytest.raises(ValueError) as e:
        server.files_read("proj", "docs/a.md")
    assert "://" not in str(e.value)
    assert "memaix-proj" not in str(e.value)
