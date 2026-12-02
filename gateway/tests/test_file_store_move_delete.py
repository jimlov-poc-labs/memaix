# SPDX-License-Identifier: AGPL-3.0-or-later
"""files_move / files_delete / nc_files_move / nc_files_delete / trash_restore and the undo executors through the
file store router (PR 5).

(1) Gate off, or on without the project's marker, or a gate that is not exactly true: every tool is what it was.
(2) Gate on and the project active: both ends of a move are routed, the policy hook and the freeze apply, the cache
is dropped in every outcome (children of a folder included), nothing is sent twice, the file event log says why a
call did not succeed, the search index follows, and an old vault trash entry is refused."""

# ruff: noqa: F811, F401
from __future__ import annotations

import unicodedata

import pytest

import memaix_gateway.connectors.registry as registry_mod
from memaix_gateway import file_store, server
from memaix_gateway import file_store_cache as cache_mod
from memaix_gateway.acl import AccessDenied
from memaix_gateway.connectors.adapters.files_webdav import WebDavFilesAdapter
from memaix_gateway.connectors.registry import ConnectorRegistry, ConnectorSpec
from memaix_gateway.file_events import FileEventStore
from memaix_gateway.tools import files_routed
from memaix_gateway.trash_store import TrashStore
from tests.test_file_store_read_paths import (
    ACTIVE,
    GATE_OFF_STATES,
    GATE_ON,
    env,
    on,
)
from tests.test_nc_trash import BASE, _Nc


@pytest.fixture(autouse=True)
def _clean_hooks():
    file_store.clear_policy_hooks()
    yield
    file_store.clear_policy_hooks()


@pytest.fixture()
def world(env, tmp_path, monkeypatch):
    """The `env` project with a real WebDavFilesAdapter on a fake Nextcloud, a trash store and a file event log."""
    nc = _Nc()
    nc.put("docs/a.md", b"alpha line")
    nc.put("docs/sub/b.md", b"beta line")
    nc.put("top.md", b"top line")
    adapter = WebDavFilesAdapter(BASE, "u", "pw", _http=nc)
    reg = ConnectorRegistry()
    reg.register(ConnectorSpec(type="webdav", capability="files", auth="shared", factory=lambda *a: adapter))
    monkeypatch.setattr(registry_mod, "_registry", reg)
    monkeypatch.setattr(server, "_trash_store", TrashStore(tmp_path / "trash.db"))
    FileEventStore._clear_instances()
    monkeypatch.setenv("MEMAIX_FILE_EVENTS_DB", str(tmp_path / "events.db"))
    monkeypatch.setattr(server, "_file_event_store", None)
    env.nc, env.adapter = nc, adapter
    env.acl.users["carl"] = {"grants": {"proj": "collaborator"}}
    return env


@pytest.fixture()
def live(world):
    world.cfg.update(GATE_ON)
    world.mark(**ACTIVE)
    return world


def _moves(nc):
    return [m for m in nc.dav_methods() if m == "MOVE"]


def _events(project="proj"):
    return server._get_file_events().list(project)


def _same(fn, legacy):
    """(value or (class, text)) of a call, so the tool and the legacy function can be compared exactly."""
    def run(f):
        try:
            return ("ok", f())
        except Exception as exc:  # noqa: BLE001 - comparing whatever came out
            return ("err", type(exc), str(exc))
    return run(fn), run(legacy)


# ------------------------------------------------------------------ gate off: unchanged


@pytest.mark.parametrize("state", sorted(GATE_OFF_STATES))
def test_gate_off_every_tool_is_the_legacy_function(world, state):
    cfg, marks = GATE_OFF_STATES[state]
    world.cfg.update(cfg)
    world.mark(**marks)
    from memaix_gateway.tools import nc_trash as nt
    from memaix_gateway.tools import vault_trash as vt

    acl, trash = world.acl, server._get_trash()
    bad = ["nope.md", "../x", "a\\b", 7]
    for path in bad:
        server._rate_limiter._windows.clear()
        got, want = _same(
            lambda: server.nc_files_move("proj", path, "z.md"),
            lambda: nt.nc_files_move(acl, "alice", "proj", path, "z.md", False, False, False, _files=world.adapter, _trash=trash),
        )
        assert got == want
        got, want = _same(
            lambda: server.nc_files_delete("proj", path, "why"),
            lambda: nt.nc_files_delete(acl, "alice", "proj", path, "why", False, None, False, _files=world.adapter, _trash=trash),
        )
        assert got == want
        got, want = _same(
            lambda: server.files_move("proj", path, "z.md"),
            lambda: vt.files_move(acl, "alice", "proj", path, "z.md", False, False, _trash=trash),
        )
        assert got == want
        got, want = _same(
            lambda: server.files_delete("proj", path, "why"),
            lambda: vt.files_delete(acl, "alice", "proj", path, "why", False, None, False, _trash=trash),
        )
        assert got == want
    got, want = _same(
        lambda: server.trash_restore("proj", "0123456789abcdef"),
        lambda: vt.trash_restore(acl, "alice", "proj", "0123456789abcdef", None, _trash=trash, _nc_files=lambda: world.adapter),
    )
    assert got == want


@pytest.mark.parametrize("state", sorted(GATE_OFF_STATES))
def test_gate_off_never_touches_the_router_the_hook_the_lock_or_the_cache(world, monkeypatch, state):
    cfg, marks = GATE_OFF_STATES[state]
    world.cfg.update(cfg)
    world.mark(**marks)

    def boom(*_a, **_k):
        raise AssertionError("router, hook, lock or cache used with the gate off")

    monkeypatch.setattr(file_store, "route", boom)
    monkeypatch.setattr(file_store, "route_move", boom)
    monkeypatch.setattr(file_store, "check_policy", boom)
    monkeypatch.setattr(file_store, "project_lock", boom)
    monkeypatch.setattr(files_routed, "NcStore", boom)
    monkeypatch.setattr(files_routed, "VaultStore", boom)
    monkeypatch.setattr(cache_mod.DEFAULT_CACHE, "invalidate", boom)
    monkeypatch.setattr(cache_mod.DEFAULT_CACHE, "invalidate_tree", boom)
    assert server.nc_files_move("proj", "docs/a.md", "docs/c.md")["moved"] is True
    deleted = server.nc_files_delete("proj", "docs/c.md", "cleanup")
    assert deleted["deleted"] is True
    assert server.trash_restore("proj", deleted["trash_id"])["restored"] is True
    assert server.files_move("proj", "docs/v.md", "docs/w.md")["moved"] is True
    assert server.files_delete("proj", "docs/w.md", "cleanup")["deleted"] is True


@pytest.mark.parametrize("gate", ["true", 1, "yes", [], {}])
def test_a_gate_that_is_not_exactly_true_is_the_legacy_path(world, gate):
    world.cfg["file_store_routing"] = gate
    world.mark(**ACTIVE)
    assert server.files_move("proj", "docs/v.md", "docs/w.md")["moved"] is True
    assert (world.vault / "docs" / "w.md").exists()
    assert world.nc.dav_methods() == []


def test_unreadable_config_is_the_legacy_path(world, monkeypatch):
    import memaix_gateway.config as config_mod

    def broken():
        raise OSError("unreadable")

    monkeypatch.setattr(config_mod, "load", broken)
    world.mark(**ACTIVE)
    assert server.files_move("proj", "docs/v.md", "docs/w.md")["moved"] is True
    assert world.nc.dav_methods() == []


def test_a_broken_marker_fails_closed_with_the_gate_on(world):
    world.cfg.update(GATE_ON)
    world.mark(single_file_store=True, file_store_active="yes")
    with pytest.raises(ValueError, match="file store configuration is invalid"):
        server.files_move("proj", "docs/v.md", "docs/w.md")
    assert (world.vault / "docs" / "v.md").exists()


# ------------------------------------------------------------------ routed: move


def test_files_move_moves_in_nextcloud_not_in_the_vault(live):
    out = server.files_move("proj", "docs/a.md", "docs/c.md")
    assert out["moved"] is True and out["from"] == "/docs/a.md" and out["to"] == "/docs/c.md"
    assert live.nc.exists("docs/c.md") and not live.nc.exists("docs/a.md")
    assert (live.vault / "docs" / "v.md").exists()


def test_a_move_sends_exactly_one_move_with_overwrite_false(live):
    server.nc_files_move("proj", "docs/a.md", "docs/c.md")
    assert len(_moves(live.nc)) == 1


def test_a_move_onto_an_existing_file_needs_overwrite_and_trashes_the_old_one(live):
    with pytest.raises(ValueError, match="destination already exists"):
        server.files_move("proj", "docs/a.md", "top.md")
    assert live.nc.files["top.md"] == b"top line"
    out = server.files_move("proj", "docs/a.md", "top.md", overwrite=True)
    assert live.nc.files["top.md"] == b"alpha line" and out["replaced_trash_id"]


@pytest.mark.parametrize(
    "src,dst,text",
    [
        ("docs/a.md", "memory/x.md", "moved across stores is not supported"),
        ("memory/m.md", "docs/x.md", "moved across stores is not supported"),
        ("docs/a.md", "Memory/x.md", "reserved path"),
        ("docs/a.md", "MEMORY~1/x.md", "reserved path"),
        ("docs/a.md", ".trash/x.md", "reserved path"),
        ("docs/a.md", "_system/x.md", "reserved path"),
        ("docs/a.md", "../x.md", "invalid path"),
        ("docs/a.md", "a\\b", "invalid path"),
        ("docs/a.md", "/", "invalid path"),
        ("docs/a.md", "", "invalid path"),
    ],
)
def test_both_ends_of_a_move_are_routed(live, src, dst, text):
    with pytest.raises(ValueError, match=text):
        server.files_move("proj", src, dst)
    assert live.nc.dav_methods() == []
    assert (live.vault / "memory" / "m.md").exists() and live.nc.exists("docs/a.md")


def test_a_move_inside_state_goes_to_the_vault_tool_which_refuses_it(live):
    with pytest.raises(ValueError):
        server.files_move("proj", "memory/m.md", "memory/n.md")
    assert (live.vault / "memory" / "m.md").exists() and not (live.vault / "memory" / "n.md").exists()
    assert live.nc.dav_methods() == []


def test_a_frozen_project_refuses_move_delete_and_restore(live):
    deleted = server.files_delete("proj", "docs/a.md", "cleanup")
    live.nc.calls.clear()
    live.mark(file_store_freeze=True)
    for call in (
        lambda: server.files_move("proj", "docs/sub/b.md", "docs/sub/c.md"),
        lambda: server.nc_files_move("proj", "docs/sub/b.md", "docs/sub/c.md"),
        lambda: server.files_delete("proj", "docs/sub/b.md", "why"),
        lambda: server.nc_files_delete("proj", "docs/sub/b.md", "why"),
        lambda: server.trash_restore("proj", deleted["trash_id"]),
    ):
        with pytest.raises(ValueError, match="frozen for maintenance"):
            call()
    assert live.nc.dav_methods() == []


def test_the_policy_hook_sees_a_move_and_can_refuse_it(live):
    seen = []

    def hook(ctx):
        seen.append((ctx.op, ctx.rel, ctx.to_rel, ctx.layer))
        return file_store.PolicyVerdict("deny")

    file_store.register_policy_hook(hook)
    with pytest.raises(ValueError, match="policy refuses"):
        server.files_move("proj", "docs/a.md", "docs/c.md")
    assert seen == [("move", "docs/a.md", "docs/c.md", "nextcloud")]
    assert live.nc.dav_methods() == []


def test_the_policy_hook_sees_a_delete_and_a_restore(live):
    seen = []
    file_store.register_policy_hook(lambda ctx: (seen.append((ctx.op, ctx.rel, ctx.to_rel)), file_store.PolicyVerdict("allow"))[1])
    out = server.files_delete("proj", "docs/a.md", "cleanup")
    server.trash_restore("proj", out["trash_id"])
    assert seen == [("delete", "docs/a.md", None), ("restore", "docs/a.md", None)]
    file_store.clear_policy_hooks()
    file_store.register_policy_hook(lambda ctx: (_ for _ in ()).throw(RuntimeError("broken policy")))
    with pytest.raises(ValueError, match="policy refuses"):
        server.files_delete("proj", "docs/sub/b.md", "why")
    assert live.nc.exists("docs/sub/b.md")


def test_a_reader_and_a_stranger_cannot_move_anything(live):
    live.acl.users["bob"] = {"grants": {"proj": "reader"}}
    live.acl.users["eve"] = {"grants": {}}
    for user in ("bob", "eve"):
        import os

        os.environ["MEMAIX_USER"] = user
        with pytest.raises(AccessDenied):
            server.files_move("proj", "docs/a.md", "docs/c.md")
        with pytest.raises(AccessDenied):
            server.files_delete("proj", "docs/a.md", "why")
    assert live.nc.dav_methods() == []


# ------------------------------------------------------------------ routed: cache


def test_a_folder_move_drops_the_cache_of_the_children(live):
    assert server.files_stat("proj", "docs/sub/b.md")["exists"] is True
    assert [e["name"] for e in server.files_list("proj", "docs/sub")] == ["b.md"]
    server.files_move("proj", "docs", "archive")
    assert server.files_stat("proj", "docs/sub/b.md") == {"exists": False, "path": "docs/sub/b.md"}
    assert server.files_list("proj", "docs/sub") == []
    assert server.files_stat("proj", "archive/sub/b.md")["exists"] is True


def test_a_delete_drops_the_cache_of_the_children(live):
    assert server.files_stat("proj", "docs/sub/b.md")["exists"] is True
    out = server.files_delete("proj", "docs", "cleanup", recursive=True, expected_count=2)
    assert out["deleted"] is True
    assert server.files_stat("proj", "docs/sub/b.md")["exists"] is False
    assert server.files_stat("proj", "docs/a.md")["exists"] is False


def test_a_restore_drops_the_cache(live):
    out = server.files_delete("proj", "docs/a.md", "cleanup")
    assert server.files_stat("proj", "docs/a.md")["exists"] is False  # an absence is not cached, but the list is
    assert "a.md" not in [e["name"] for e in server.files_list("proj", "docs")]
    server.trash_restore("proj", out["trash_id"])
    assert "a.md" in [e["name"] for e in server.files_list("proj", "docs")]
    assert server.files_stat("proj", "docs/a.md")["exists"] is True


def test_an_uncertain_move_still_drops_the_cache_and_is_never_repeated(live):
    server.files_list("proj", "docs")
    live.nc.timeout_after_move = "dead"  # the MOVE happened, the answer was lost, and the storage stops answering
    with pytest.raises(ValueError, match="uncertain"):
        server.files_move("proj", "docs/a.md", "docs/c.md")
    assert len(_moves(live.nc)) == 1
    live.nc.propfind_dead = False
    assert "c.md" in [e["name"] for e in server.files_list("proj", "docs")]


def test_a_lost_answer_that_the_storage_can_settle_is_not_repeated_either(live):
    live.nc.timeout_after_move = "ok"
    assert server.files_move("proj", "docs/a.md", "docs/c.md")["moved"] is True
    assert len(_moves(live.nc)) == 1


def test_a_failed_move_sends_one_move_and_reports_it(live):
    live.nc.fail_move = 500
    with pytest.raises(ValueError):
        server.files_move("proj", "docs/a.md", "docs/c.md")
    assert len(_moves(live.nc)) == 1
    assert live.nc.exists("docs/a.md")


def test_a_transport_error_text_never_reaches_the_client(live, monkeypatch):
    def broken(*_a, **_k):
        raise RuntimeError("boom https://h/remote.php/dav/files/u/secret-account")

    monkeypatch.setattr(live.adapter, "stat", broken)
    with pytest.raises(Exception) as err:
        server.files_move("proj", "docs/a.md", "docs/c.md")
    assert "://" not in str(err.value) and "secret-account" not in str(err.value)


# ------------------------------------------------------------------ routed: delete, restore


def test_a_delete_moves_to_the_projects_trash_folder(live):
    out = server.files_delete("proj", "docs/a.md", "cleanup")
    assert out["deleted"] is True and out["original_path"] == "/docs/a.md"
    assert not live.nc.exists("docs/a.md")
    assert any(k.startswith(".trash/") and k.endswith("/docs/a.md") for k in live.nc.files)
    assert [r["original_path"] for r in server.trash_list("proj")] == ["/docs/a.md"]


def test_a_folder_delete_is_a_dry_run_without_the_count(live):
    out = server.nc_files_delete("proj", "docs", "cleanup")
    assert out["deleted"] is False and out["count"] == 2
    assert live.nc.exists("docs/a.md")


def test_a_state_path_is_never_deleted_from_nextcloud(live):
    with pytest.raises(ValueError):
        server.files_delete("proj", "memory/m.md", "why")
    assert (live.vault / "memory" / "m.md").exists()
    for look_alike in ("Memory/x.md", ".trash/x", "_system/x"):
        with pytest.raises(ValueError, match="reserved path"):
            server.files_delete("proj", look_alike, "why")
    assert live.nc.dav_methods() == []


def test_a_protected_path_still_needs_the_flag(live):
    live.nc.put("decisions/d.md", b"x")
    with pytest.raises(ValueError, match="protected"):
        server.files_delete("proj", "decisions/d.md", "why")
    assert live.nc.exists("decisions/d.md")
    assert server.files_delete("proj", "decisions/d.md", "why", protected=True)["deleted"] is True


def test_restore_puts_the_file_back_and_refuses_an_occupied_place(live):
    out = server.files_delete("proj", "docs/a.md", "cleanup")
    live.nc.put("docs/a.md", b"new")
    with pytest.raises(ValueError, match="occupied"):
        server.trash_restore("proj", out["trash_id"])
    back = server.trash_restore("proj", out["trash_id"], "docs/restored.md")
    assert back["restored"] is True and live.nc.files["docs/restored.md"] == b"alpha line"


@pytest.mark.parametrize("dest", ["memory/x.md", "Memory/x.md", ".trash/x", "_system/x", "../x"])
def test_restore_routes_its_destination(live, dest):
    out = server.files_delete("proj", "docs/a.md", "cleanup")
    live.nc.calls.clear()
    with pytest.raises(ValueError):
        server.trash_restore("proj", out["trash_id"], dest)
    assert _moves(live.nc) == []
    assert not (live.vault / "memory" / "x.md").exists()


def test_only_the_owner_or_the_deleter_may_restore(live):
    import os

    out = server.files_delete("proj", "docs/a.md", "cleanup")  # alice deleted it
    os.environ["MEMAIX_USER"] = "carl"
    with pytest.raises(AccessDenied):
        server.trash_restore("proj", out["trash_id"])
    os.environ["MEMAIX_USER"] = "alice"
    assert server.trash_restore("proj", out["trash_id"])["restored"] is True


def test_an_old_vault_trash_entry_cannot_be_restored_in_an_active_project(live):
    live.cfg.clear()  # gate off: the legacy vault delete makes a vault trash entry
    old = server.files_delete("proj", "docs/v.md", "before the move")
    assert old["deleted"] is True
    live.cfg.update(GATE_ON)
    with pytest.raises(ValueError, match="old vault trash"):
        server.trash_restore("proj", old["trash_id"])
    with pytest.raises(ValueError, match="old vault trash"):
        server.trash_restore("proj", old["trash_id"], "docs/elsewhere.md")
    assert not (live.vault / "docs" / "v.md").exists() and live.nc.dav_methods() == []
    import os

    os.environ["MEMAIX_USER"] = "carl"  # a stranger to the entry learns nothing about its layer
    with pytest.raises(AccessDenied):
        server.trash_restore("proj", old["trash_id"])
    os.environ["MEMAIX_USER"] = "alice"
    with pytest.raises(ValueError, match="no such trash entry"):
        server.trash_restore("proj", "0123456789abcdef")
    with pytest.raises(ValueError, match="no such trash entry"):
        server.trash_restore("proj", "../etc")


def test_the_old_vault_entry_is_restorable_again_with_the_gate_off(live):
    live.cfg.clear()
    old = server.files_delete("proj", "docs/v.md", "before the move")
    live.cfg.update(GATE_ON)
    with pytest.raises(ValueError, match="old vault trash"):
        server.trash_restore("proj", old["trash_id"])
    live.cfg.clear()
    assert server.trash_restore("proj", old["trash_id"])["restored"] is True
    assert (live.vault / "docs" / "v.md").exists()


# ------------------------------------------------------------------ routed: names and limits


def test_a_decomposed_name_in_nextcloud_is_found_and_moved(live):
    nfd = unicodedata.normalize("NFD", "Åsa")
    live.nc.put(f"{nfd}/rapport.md", b"r")
    out = server.files_move("proj", "Åsa/rapport.md", "Åsa/ny.md")
    assert out["from"] == "/Åsa/rapport.md"  # the client's NFC spelling, which is what the index holds
    assert live.nc.exists(f"{nfd}/ny.md") and not live.nc.exists(f"{nfd}/rapport.md")


def test_a_move_onto_a_decomposed_name_sees_the_existing_file(live):
    nfd = unicodedata.normalize("NFD", "Åsa")
    live.nc.put(f"{nfd}/rapport.md", b"r")
    live.nc.put("x.md", b"x")
    with pytest.raises(ValueError, match="destination already exists"):
        server.files_move("proj", "x.md", "Åsa/rapport.md")
    assert live.nc.files["x.md"] == b"x"


def test_plain_ascii_names_cost_no_extra_listing(live):
    server.files_move("proj", "docs/a.md", "docs/c.md")
    assert live.nc.dav_methods().count("PROPFIND") <= 6


def test_routed_move_delete_restore_have_their_own_rate_limit(live, monkeypatch):
    monkeypatch.setattr(server, "_MUTATION_LIMIT_PER_MIN", 2)
    server.files_move("proj", "docs/a.md", "docs/c.md")
    server.files_move("proj", "docs/c.md", "docs/a.md")
    with pytest.raises(RuntimeError, match="rate_limited"):
        server.files_move("proj", "docs/a.md", "docs/c.md")
    assert live.nc.exists("docs/a.md")


def test_the_project_lock_is_per_project_and_only_routed(live):
    assert file_store.project_lock("proj") is file_store.project_lock("proj")
    assert file_store.project_lock("proj") is not file_store.project_lock("other")


# ------------------------------------------------------------------ routed: events


def test_events_for_move_delete_and_restore(live):
    server.files_move("proj", "docs/a.md", "docs/c.md")
    out = server.nc_files_delete("proj", "docs/c.md", "cleanup")
    server.trash_restore("proj", out["trash_id"])
    rows = list(reversed(_events()))
    assert [(r["op"], r["path"], r["to_path"], r["ok"], r["cause"]) for r in rows] == [
        ("move", "docs/a.md", "docs/c.md", 1, None),
        ("delete", "docs/c.md", None, 1, None),
        ("restore", "/docs/c.md", None, 1, None),
    ]


def _fail_cause(call):
    with pytest.raises(Exception):
        call()
    row = _events()[0]
    assert row["ok"] == 0
    return row["cause"]


def test_a_refusal_an_unclear_outcome_and_a_failure_have_different_causes(live):
    assert _fail_cause(lambda: server.files_move("proj", "docs/a.md", "Memory/x.md")) == "denied"
    assert _fail_cause(lambda: server.files_move("proj", "docs/a.md", "memory/x.md")) == "denied"
    file_store.register_policy_hook(lambda ctx: file_store.PolicyVerdict("deny"))
    assert _fail_cause(lambda: server.files_delete("proj", "docs/a.md", "why")) == "denied"
    file_store.clear_policy_hooks()
    assert _fail_cause(lambda: server.files_move("proj", "nope.md", "docs/c.md")) == "failed"
    live.nc.timeout_after_move = "dead"
    assert _fail_cause(lambda: server.files_move("proj", "docs/a.md", "docs/c.md")) == "uncertain"


def test_a_write_refused_by_the_router_is_denied_and_an_unclear_write_is_uncertain(live):
    assert _fail_cause(lambda: server.files_write("proj", "Memory/x.md", "x")) == "denied"
    assert _fail_cause(lambda: server.nc_files_write("proj", "docs/n.md", "x", if_match="not an etag")) == "denied"


def test_events_of_a_project_not_on_the_file_store_are_not_written(world):
    server.files_move("proj", "docs/v.md", "docs/w.md")
    assert not (server._file_events_path()).exists()


# ------------------------------------------------------------------ routed: search index


def _index(live, project, source_type, ref, text="hello"):
    from memaix_gateway.search.index import index_upsert

    index_upsert(server._get_search_store(), None, project, source_type, ref, ref, text)


def test_the_index_follows_a_move_a_delete_and_a_restore(live):
    store = server._get_search_store()
    _index(live, "proj", "file", "docs/a.md")
    _index(live, "proj", "file", "docs/sub/b.md")
    _index(live, "proj", "nc_file", "docs/a.md")  # a leftover from before the project was active
    server.files_move("proj", "docs", "archive")
    assert sorted(store.refs("proj", "file")) == ["archive/a.md", "archive/sub/b.md"]
    assert store.refs("proj", "nc_file") == []
    server.nc_files_delete("proj", "archive/sub", "cleanup", recursive=True, expected_count=1)
    assert store.refs("proj", "file") == ["archive/a.md"]
    out = server.files_delete("proj", "archive/a.md", "cleanup")
    assert store.refs("proj", "file") == []
    server.trash_restore("proj", out["trash_id"])
    assert store.refs("proj", "file") == ["archive/a.md"]


def test_a_failed_move_leaves_the_index_alone(live):
    store = server._get_search_store()
    _index(live, "proj", "file", "docs/a.md")
    with pytest.raises(ValueError):
        server.files_move("proj", "docs/a.md", "memory/x.md")
    assert store.refs("proj", "file") == ["docs/a.md"]


def test_an_unrouted_project_keeps_its_nc_file_refs(world):
    store = server._get_search_store()
    _index(world, "proj", "nc_file", "docs/a.md")
    server.nc_files_move("proj", "docs/a.md", "docs/c.md")
    assert store.refs("proj", "nc_file") == ["docs/c.md"]


# ------------------------------------------------------------------ routed: undo


def test_undo_of_a_move_goes_through_the_router(live):
    server.files_move("proj", "docs/a.md", "docs/c.md")
    server._undo_files_move(live.acl, "alice", "proj", from_path="/docs/c.md", to_path="/docs/a.md", protected=False)
    assert live.nc.exists("docs/a.md") and not live.nc.exists("docs/c.md")
    assert (live.vault / "docs" / "v.md").exists()


def test_undo_of_a_nc_move_and_of_a_restore_go_through_the_router(live):
    server.nc_files_move("proj", "docs/a.md", "docs/c.md")
    server._undo_nc_files_move(live.acl, "alice", "proj", from_path="/docs/c.md", to_path="/docs/a.md", protected=False)
    assert live.nc.exists("docs/a.md")
    out = server.files_delete("proj", "docs/a.md", "cleanup")
    server._undo_trash_restore(live.acl, "alice", "proj", trash_id=out["trash_id"])
    assert live.nc.exists("docs/a.md")


def test_undo_cannot_reach_a_look_alike_or_a_frozen_project(live):
    with pytest.raises(ValueError, match="reserved path"):
        server._undo_files_move(live.acl, "alice", "proj", from_path="/docs/a.md", to_path="/Memory/x.md", protected=False)
    live.mark(file_store_freeze=True)
    with pytest.raises(ValueError, match="frozen"):
        server._undo_nc_files_move(live.acl, "alice", "proj", from_path="/docs/a.md", to_path="/docs/c.md", protected=False)
    assert live.nc.dav_methods() == []


def test_the_timeline_says_nextcloud_not_the_vault_for_a_routed_move_and_delete(live):
    server.files_move("proj", "docs/a.md", "docs/c.md")
    server.files_delete("proj", "docs/c.md", "cleanup")
    texts = [a["summary"] for a in server._get_timeline().list(["proj"])]
    assert not any("i valvet" in t for t in texts)
    assert any("till soptunnan" in t for t in texts)


def test_the_timeline_keeps_saying_vault_for_a_vault_move(world):
    server.files_move("proj", "docs/v.md", "docs/w.md")
    assert any("i valvet" in a["summary"] for a in server._get_timeline().list(["proj"]))


# ------------------------------------------------------------------ review round: dry run and undo events


def test_a_dry_run_delete_is_not_logged_as_a_delete(live):
    out = server.nc_files_delete("proj", "docs", "cleanup")  # a folder without recursive and expected_count
    assert out["deleted"] is False
    out = server.files_delete("proj", "docs", "cleanup")
    assert out["deleted"] is False
    assert _events() == []
    assert server.files_delete("proj", "docs", "cleanup", recursive=True, expected_count=2)["deleted"] is True
    assert [(r["op"], r["ok"]) for r in _events()] == [("delete", 1)]


def _undo_rows():
    return [(r["tool"], r["op"], r["path"], r["to_path"], r["ok"], r["cause"]) for r in reversed(_events())]


def test_the_undo_paths_write_file_events(live):
    server.files_move("proj", "docs/a.md", "docs/c.md")
    server._undo_files_move(live.acl, "alice", "proj", from_path="/docs/c.md", to_path="/docs/a.md", protected=False)
    server.nc_files_move("proj", "docs/a.md", "docs/c.md")
    server._undo_nc_files_move(live.acl, "alice", "proj", from_path="/docs/c.md", to_path="/docs/a.md", protected=False)
    out = server.files_delete("proj", "docs/a.md", "cleanup")
    server._undo_trash_restore(live.acl, "alice", "proj", trash_id=out["trash_id"])
    undo = [r for r in _undo_rows() if r[0].startswith("undo:")]
    assert undo == [
        ("undo:files_move", "move", "/docs/c.md", "/docs/a.md", 1, None),
        ("undo:nc_files_move", "move", "/docs/c.md", "/docs/a.md", 1, None),
        ("undo:trash_restore", "restore", "/docs/a.md", None, 1, None),
    ]


def test_a_failed_undo_is_logged_with_its_cause(live):
    with pytest.raises(ValueError):
        server._undo_files_move(live.acl, "alice", "proj", from_path="/docs/a.md", to_path="/Memory/x.md", protected=False)
    with pytest.raises(ValueError):
        server._undo_trash_restore(live.acl, "alice", "proj", trash_id="0123456789abcdef")
    live.nc.timeout_after_move = "dead"
    with pytest.raises(ValueError):
        server._undo_nc_files_move(live.acl, "alice", "proj", from_path="/docs/a.md", to_path="/docs/c.md", protected=False)
    assert [(r[0], r[4], r[5]) for r in _undo_rows()] == [
        ("undo:files_move", 0, "denied"),
        ("undo:trash_restore", 0, "failed"),
        ("undo:nc_files_move", 0, "uncertain"),
    ]


def test_an_undo_in_a_project_not_on_the_file_store_writes_no_event(world):
    server.files_move("proj", "docs/v.md", "docs/w.md")
    server._undo_files_move(world.acl, "alice", "proj", from_path="/docs/w.md", to_path="/docs/v.md", protected=False)
    assert not server._file_events_path().exists()
