# SPDX-License-Identifier: AGPL-3.0-or-later
# ruff: noqa: F811
"""The Nextcloud sync wired into the server (PR 6): it only exists for an active project, search_reindex covers
Nextcloud files, search hides stale rows and marks Nextcloud text as untrusted, external changes reach file_events."""

from __future__ import annotations

import asyncio
import sqlite3

import pytest

import memaix_gateway.connectors.registry as registry_mod
from memaix_gateway import server
from memaix_gateway.acl import AccessDenied
from memaix_gateway.connectors.adapters import files_webdav as dav
from memaix_gateway.connectors.adapters.files_webdav import WebDavFilesAdapter
from memaix_gateway.connectors.registry import ConnectorRegistry, ConnectorSpec
from memaix_gateway.file_events import FileEvent, FileEventStore
from memaix_gateway.search import nc_sync
from memaix_gateway.search.index import index_upsert
from tests.fake_nc_tree import URL, FakeNcTree
from tests.test_file_store_move_delete import _clean_hooks, live, world  # noqa: F401 - fixtures
from tests.test_file_store_read_paths import ACTIVE, GATE_ON, env  # noqa: F401 - fixtures


@pytest.fixture(autouse=True)
def _fast(monkeypatch):
    monkeypatch.setattr(dav, "_sleep", lambda _s: None)
    monkeypatch.setattr(server, "_nc_sync", None)
    monkeypatch.setattr(server, "_file_event_store", None)


@pytest.fixture()
def tree_env(env, tmp_path, monkeypatch):
    """The `env` project with the tree fake as its Nextcloud, and the sync manager on the same index file."""
    nc = FakeNcTree()
    nc.put("docs/a.md", "alpha text")
    nc.put("top.md", "top text")
    reg = ConnectorRegistry()
    reg.register(ConnectorSpec(type="webdav", capability="files", auth="shared",
                               factory=lambda *a: WebDavFilesAdapter(URL, "memaix-proj", "pw", _http=nc)))
    monkeypatch.setattr(registry_mod, "_registry", reg)
    FileEventStore._clear_instances()
    monkeypatch.setenv("MEMAIX_FILE_EVENTS_DB", str(tmp_path / "events.db"))
    monkeypatch.setattr(server, "_file_event_store", None)
    monkeypatch.setattr(nc_sync, "MIN_CALL_INTERVAL_S", 0.0)
    env.nc, env.db = nc, tmp_path / "index.db"
    return env


def _tables(db) -> set[str]:
    with sqlite3.connect(db) as conn:
        return {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}


# ------------------------------------------------------------------ nothing runs unless exactly on and active


@pytest.mark.parametrize("gate", [None, False, "true", 1, "yes"])
def test_the_gate_not_exactly_true_means_nothing_is_polled(tree_env, gate):
    tree_env.mark(**ACTIVE)
    tree_env.cfg.update({"file_store_routing": gate})
    assert server._nc_sync_projects() == []
    assert server._nc_sync_tick("proj") == "off"
    assert tree_env.nc.calls == []
    assert "nc_tree" not in _tables(tree_env.db)


def test_a_project_without_the_marker_is_not_polled(tree_env):
    tree_env.cfg.update(GATE_ON)
    tree_env.mark(single_file_store=True)  # flagged, not active
    assert server._nc_sync_projects() == []
    assert server._nc_sync_tick("proj") == "off"
    assert tree_env.nc.calls == []
    assert "nc_tree" not in _tables(tree_env.db)


def test_a_broken_marker_is_not_polled(tree_env):
    tree_env.cfg.update(GATE_ON)
    tree_env.mark(single_file_store=True, file_store_active="yes")
    assert server._nc_sync_projects() == []


def test_only_the_active_project_is_polled(tree_env):
    tree_env.cfg.update(GATE_ON)
    tree_env.mark(**ACTIVE)
    assert server._nc_sync_projects() == ["proj"]
    assert server._nc_sync_tick("other") == "off"
    assert tree_env.nc.calls == []


def test_the_loop_ticks_each_active_project_and_nothing_else():
    ticked: list[str] = []

    async def go(projects):
        rounds = 0

        async def stop_after_one(_s):
            nonlocal rounds
            rounds += 1
            raise asyncio.CancelledError

        with pytest.raises(asyncio.CancelledError):
            await nc_sync.sync_loop(lambda: projects, ticked.append, sleep=stop_after_one)

    asyncio.run(go([]))
    assert ticked == []
    asyncio.run(go(["a", "b"]))
    assert ticked == ["a", "b"]


def test_a_failing_tick_does_not_end_the_loop():
    async def go():
        sleeps = 0

        async def stop_after_two(_s):
            nonlocal sleeps
            sleeps += 1
            if sleeps == 2:
                raise asyncio.CancelledError

        def boom(_p):
            raise RuntimeError("tick failed")

        with pytest.raises(asyncio.CancelledError):
            await nc_sync.sync_loop(lambda: ["a"], boom, sleep=stop_after_two)
        return sleeps

    assert asyncio.run(go()) == 2


def test_the_loop_is_registered_for_the_background_loops():
    from memaix_gateway import server_http

    assert ("file_store", "sync_enabled", server_http._file_store_sync_loop) in server_http._BACKGROUND_LOOPS


# ------------------------------------------------------------------ external changes into file_events


def test_an_outside_change_is_logged_as_external_but_a_gateway_write_is_not(tree_env):
    tree_env.cfg.update(GATE_ON)
    tree_env.mark(**ACTIVE)
    assert server._nc_sync_tick("proj") == "complete"
    while server._nc_sync_tick("proj") != "idle":
        pass
    assert not server._file_events_path().exists() or server._get_file_events().list("proj") == []
    tree_env.nc.put("human.md", "written in the browser")
    tree_env.nc.put("viagateway.md", "written by the gateway")
    server._get_file_events().record(FileEvent(project="proj", user="alice", tool="files_write", op="write", path="/viagateway.md", ok=True))
    while server._nc_sync_tick("proj") != "idle":
        pass
    events = server._get_file_events().list("proj")
    external = [(e["path"], e["op"], e["source"], e["tool"]) for e in events if e["source"] == "external"]
    assert external == [("human.md", "create", "external", "nc_sync")]
    assert all(e["bytes"] is not None for e in events if e["source"] == "external")


# ------------------------------------------------------------------ search_reindex


def _active(env):
    env.cfg.update(GATE_ON)
    env.mark(**ACTIVE)


def _seed_stale(env):
    store = server._get_search_store()
    index_upsert(store, None, "proj", "nc_file", "docs/a.md", "docs/a.md", "legacy copy")
    index_upsert(store, None, "proj", "file", "docs/v.md", "docs/v.md", "vault line")  # an old vault copy
    return store


def test_reindex_of_an_active_project_takes_files_from_nextcloud_only(tree_env):
    _active(tree_env)
    store = _seed_stale(tree_env)
    out = server.search_reindex("proj")
    while out["partial"]:
        out = server.search_reindex("proj", out["next"])
    assert out["next"] is None and out["nextcloud"]["state"] == "complete"
    assert sorted(store.refs("proj", "file")) == ["docs/a.md", "top.md"]  # the vault copy docs/v.md is gone
    assert store.refs("proj", "nc_file") == []
    assert "vault line" not in repr(store.fts_search(["proj"], ["file"], "vault", 5))
    assert [h["text"] for h in store.fts_search(["proj"], ["file"], "alpha", 5)] == ["alpha text"]


def test_the_first_reindex_call_is_partial_when_there_is_more_to_read(tree_env, monkeypatch):
    _active(tree_env)
    for i in range(5):
        tree_env.nc.put(f"n{i}.md", "x")
    monkeypatch.setattr(nc_sync, "REINDEX_FILES_PER_CALL", 2)
    first = server.search_reindex("proj")
    assert first["partial"] is True and first["next"] == "continue"
    rounds = 0
    out = first
    while out["partial"]:
        out = server.search_reindex("proj", "continue")
        rounds += 1
        assert rounds < 10
    assert len(server._get_search_store().refs("proj", "file")) == 7


def test_old_vault_copies_stay_until_a_pass_is_complete(tree_env, monkeypatch):
    _active(tree_env)
    store = _seed_stale(tree_env)
    for i in range(5):
        tree_env.nc.put(f"n{i}.md", "x")
    monkeypatch.setattr(nc_sync, "REINDEX_FILES_PER_CALL", 1)
    first = server.search_reindex("proj")
    assert first["partial"] is True
    assert "docs/v.md" in store.refs("proj", "file")  # only dropped after the complete pass


def test_reindex_arguments_and_roles(tree_env):
    _active(tree_env)
    with pytest.raises(ValueError, match="cursor"):
        server.search_reindex("proj", "page-2")
    server._rate_limiter._windows.clear()
    tree_env.mark("other", single_file_store=False)
    with pytest.raises(ValueError, match="only applies"):
        server.search_reindex("other", "continue")
    import os
    os.environ["MEMAIX_USER"] = "bob"
    with pytest.raises(AccessDenied):
        server.search_reindex("proj")
    assert tree_env.nc.calls == []


def test_a_project_off_the_file_store_reindexes_exactly_as_before(tree_env):
    store = server._get_search_store()
    out = server.search_reindex("proj")
    assert set(out) == {"chunks", "sources"}
    assert "docs/v.md" in store.refs("proj", "file")  # the vault is still what is indexed
    assert tree_env.nc.calls == []
    assert "nc_tree" not in _tables(tree_env.db)


def test_reindex_of_a_paused_project_refuses_without_a_call(tree_env):
    _active(tree_env)
    tree_env.nc.status_for_all = 401
    assert server._nc_sync_tick("proj") == "paused"
    tree_env.nc.calls.clear()
    tree_env.nc.status_for_all = None
    with pytest.raises(ValueError, match="paused"):
        server.search_reindex("proj")
    assert tree_env.nc.calls == []


def test_a_busy_project_gives_the_callers_own_cursor_back(tree_env):
    _active(tree_env)
    lock = server._get_nc_sync()._lock_for("proj")
    with lock:
        out = server.search_reindex("proj", "")
    assert out["partial"] is True and out["next"] == ""  # the reset did not run: ask again from the start
    assert tree_env.nc.calls == []
    with lock:
        again = server.search_reindex("proj", "continue")
    assert again["next"] == "continue"


def test_reindex_that_cannot_reach_the_store_keeps_the_index(tree_env, monkeypatch):
    _active(tree_env)
    monkeypatch.setattr(nc_sync, "REINDEX_COOLDOWN_S", 0.0)  # this test starts over twice on purpose
    server.search_reindex("proj")
    store = server._get_search_store()
    before = sorted(store.refs("proj", "file"))
    tree_env.nc.status_for_all = 503
    with pytest.raises(ValueError, match="did not answer"):
        server.search_reindex("proj")
    assert sorted(store.refs("proj", "file")) == before


# ------------------------------------------------------------------ search_all


def test_search_hides_nc_file_rows_of_an_active_project_and_marks_file_hits_untrusted(tree_env):
    store = server._get_search_store()
    index_upsert(store, None, "proj", "nc_file", "old.md", "old.md", "pineapple legacy")
    index_upsert(store, None, "proj", "file", "new.md", "new.md", "pineapple current")
    before = server.search_all("pineapple")
    assert {r["source_type"] for r in before["results"]} == {"nc_file", "file"}  # not active: as before
    assert all("untrusted" not in r for r in before["results"])
    _active(tree_env)
    after = server.search_all("pineapple")
    assert [(r["source_type"], r["ref"], r.get("untrusted")) for r in after["results"]] == [("file", "new.md", True)]


def test_other_projects_keep_their_nc_file_hits(tree_env):
    store = server._get_search_store()
    index_upsert(store, None, "other", "nc_file", "o.md", "o.md", "pineapple elsewhere")
    _active(tree_env)
    out = server.search_all("pineapple")
    assert [(r["project"], r["source_type"]) for r in out["results"]] == [("other", "nc_file")]


# ------------------------------------------------------------------ PR 5 checklist: move with overwrite


def test_a_move_over_an_indexed_target_drops_the_stale_row(live):
    store = server._get_search_store()
    index_upsert(store, None, "proj", "file", "top.md", "top.md", "the old content of the target")
    index_upsert(store, None, "proj", "nc_file", "top.md", "top.md", "an even older leftover")
    server.files_move("proj", "docs/a.md", "top.md", overwrite=True)  # the source itself was never indexed
    assert store.refs("proj", "file") == []
    assert store.refs("proj", "nc_file") == []


def test_only_gateway_events_that_went_through_or_are_unclear_count_as_the_gateways_own(tmp_path):
    events = FileEventStore(tmp_path / "e.db")
    events.record(FileEvent(project="p", user="u", tool="files_write", op="write", path="denied.md", ok=False, cause="denied"))
    events.record(FileEvent(project="p", user="u", tool="files_write", op="write", path="failed.md", ok=False, cause="failed"))
    events.record(FileEvent(project="p", user="u", tool="files_write", op="write", path="unclear.md", ok=False, cause="uncertain"))
    events.record(FileEvent(project="p", user="u", tool="files_write", op="write", path="done.md", ok=True))
    assert events.has_recent_gateway("p", "denied.md", 120) is False
    assert events.has_recent_gateway("p", "failed.md", 120) is False
    assert events.has_recent_gateway("p", "unclear.md", 120) is True
    assert events.has_recent_gateway("p", "done.md", 120) is True


# ------------------------------------------------------------------ cooldown of a reindex from the start (PR 7)


def _finish_reindex(first):
    out = first
    while out["partial"]:
        out = server.search_reindex("proj", "continue")
    return out


def test_a_second_reindex_from_the_start_is_refused_for_a_while_before_anything_runs(tree_env, monkeypatch):
    _active(tree_env)
    _finish_reindex(server.search_reindex("proj"))
    calls_before = len(tree_env.nc.calls)
    from memaix_gateway.search import index as index_mod

    def boom(*_a, **_k):
        raise AssertionError("the vault part must not run during the cooldown")

    monkeypatch.setattr(index_mod, "reindex_project", boom)
    server._rate_limiter._windows.clear()
    with pytest.raises(ValueError, match="a few minutes"):
        server.search_reindex("proj")
    assert len(tree_env.nc.calls) == calls_before


def test_continue_is_not_held_by_the_cooldown(tree_env, monkeypatch):
    _active(tree_env)
    for i in range(5):
        tree_env.nc.put(f"n{i}.md", "x")
    monkeypatch.setattr(nc_sync, "REINDEX_FILES_PER_CALL", 2)
    first = server.search_reindex("proj")
    assert first["partial"] is True
    assert _finish_reindex(first)["partial"] is False


def test_the_cooldown_ends(tree_env):
    _active(tree_env)
    _finish_reindex(server.search_reindex("proj"))
    sync = server._get_nc_sync()
    assert 0 < sync.reindex_cooldown_left("proj") <= nc_sync.REINDEX_COOLDOWN_S
    real = sync._clock
    sync._clock = lambda: real() + nc_sync.REINDEX_COOLDOWN_S + 1
    server._rate_limiter._windows.clear()
    assert sync.reindex_cooldown_left("proj") == 0
    assert _finish_reindex(server.search_reindex("proj"))["partial"] is False


def test_a_busy_project_does_not_use_up_the_cooldown(tree_env):
    _active(tree_env)
    sync = server._get_nc_sync()
    with sync._lock_for("proj"):
        assert server.search_reindex("proj", "")["next"] == ""
    assert sync.reindex_cooldown_left("proj") == 0
    _finish_reindex(server.search_reindex("proj"))


def test_the_cooldown_is_per_project(tree_env):
    _active(tree_env)
    tree_env.mark("other", **ACTIVE)
    _finish_reindex(server.search_reindex("proj"))
    sync = server._get_nc_sync()
    assert sync.reindex_cooldown_left("proj") > 0
    assert sync.reindex_cooldown_left("other") == 0


def test_a_project_off_the_file_store_has_no_cooldown(tree_env):
    first = server.search_reindex("proj")
    second = server.search_reindex("proj")
    assert set(first) == set(second) == {"chunks", "sources"}
