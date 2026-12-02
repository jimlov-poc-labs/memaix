# SPDX-License-Identifier: AGPL-3.0-or-later
"""The Nextcloud ETag sync (PR 6): what one tick asks Nextcloud, what it indexes, and how it stops."""

from __future__ import annotations

import pytest

from memaix_gateway.connectors.adapters import files_webdav as dav
from memaix_gateway.connectors.adapters.files_webdav import WebDavFilesAdapter
from memaix_gateway.search import nc_sync
from memaix_gateway.search import nc_tree as nt
from memaix_gateway.search.nc_sync import RateGate, SyncManager
from memaix_gateway.search.store import EmbeddingStore
from tests.fake_nc_tree import URL, FakeNcTree

P = "proj"


class Clock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t

    def sleep(self, seconds: float) -> None:
        self.t += seconds


class Rig:
    def __init__(self, tmp_path) -> None:
        self.nc = FakeNcTree()
        self.db = tmp_path / "index.db"
        self.store = EmbeddingStore(self.db)
        self.tree = nt.NcTreeStore(self.db)
        self.clock = Clock()
        self.events: list[tuple] = []
        self.manager = self.new_manager()

    def new_manager(self) -> SyncManager:
        return SyncManager(
            lambda project: WebDavFilesAdapter(URL, "memaix-proj", "pw", _http=self.nc), self.store, lambda: None,
            nt.NcTreeStore(self.db), lambda project: lambda *a: self.events.append(a), clock=self.clock, sleep=self.clock.sleep,
        )

    def settle(self, project: str = P, max_ticks: int = 20) -> str:
        state = "partial"
        for _ in range(max_ticks):
            state = self.manager.tick(project)
            if state in ("idle", "paused", "failed"):
                return state
        return state

    def refs(self, source: str = "file") -> list[str]:
        return sorted(self.store.refs(P, source))


@pytest.fixture(autouse=True)
def _no_adapter_sleep(monkeypatch):
    monkeypatch.setattr(dav, "_sleep", lambda _s: None)


@pytest.fixture()
def rig(tmp_path):
    return Rig(tmp_path)


def _tree(nc: FakeNcTree) -> None:
    nc.put("top.md", "top text")
    nc.put("a/b/deep.md", "deep text")
    nc.put("a/side.txt", "side text")


# ------------------------------------------------------------------ the first sync and the idle tick


def test_the_first_sync_indexes_every_text_file_and_announces_nothing(rig):
    _tree(rig.nc)
    assert rig.settle() == "idle"
    assert rig.refs() == ["a/b/deep.md", "a/side.txt", "top.md"]
    assert rig.events == []  # no baseline yet: a first pass is not 'external changes'


def test_an_idle_tick_is_one_propfind_and_nothing_else(rig):
    _tree(rig.nc)
    rig.settle()
    rig.nc.calls.clear()
    assert rig.manager.tick(P) == "idle"
    assert rig.nc.calls == [("PROPFIND", "")]


def test_a_change_deep_down_lists_only_the_folders_on_its_branch(rig):
    _tree(rig.nc)
    rig.settle()
    rig.nc.put("a/b/deep.md", "deep text, changed")
    rig.nc.calls.clear()
    assert rig.manager.tick(P) == "complete"
    assert [c for c in rig.nc.calls if c[0] == "PROPFIND"] == [("PROPFIND", ""), ("PROPFIND", ""), ("PROPFIND", "a"), ("PROPFIND", "a/b")]
    assert rig.nc.count("GET") == 1  # the one changed file; the sibling folders were never listed
    assert [c for c in rig.nc.calls if c[0] == "GET"] == [("GET", "a/b/deep.md")]
    assert rig.manager.tick(P) == "idle"


def test_the_changed_text_is_what_the_index_holds(rig):
    rig.nc.put("n.md", "first version")
    rig.settle()
    rig.nc.put("n.md", "second version mentioning pineapples")
    rig.settle()
    hits = rig.store.fts_search([P], ["file"], "pineapples", 5)
    assert [h["ref"] for h in hits] == ["n.md"]
    assert rig.store.fts_search([P], ["file"], "first", 5) == []


# ------------------------------------------------------------------ external changes


def test_a_later_change_is_one_external_event_without_content(rig):
    _tree(rig.nc)
    rig.settle()
    rig.nc.put("new.md", "a brand new secret text")
    rig.settle()
    assert [e[:2] for e in rig.events] == [("create", "new.md")]
    assert "secret" not in repr(rig.events)


def test_a_new_folder_is_announced_once_not_per_file(rig):
    rig.nc.put("top.md", "t")
    rig.settle()
    for i in range(5):
        rig.nc.put(f"newdir/f{i}.md", "x")
    rig.settle()
    assert [e[:2] for e in rig.events] == [("create", "newdir")]
    assert len(rig.refs()) == 6  # all of them are still indexed


def test_events_are_capped_per_pass(rig, monkeypatch):
    monkeypatch.setattr(nc_sync, "MAX_EVENTS_PER_PASS", 3)
    rig.nc.put("seed.md", "s")
    rig.settle()
    for i in range(10):
        rig.nc.put(f"f{i}.md", "x")
    rig.settle()
    assert len(rig.events) == 3
    assert len(rig.refs()) == 11


# ------------------------------------------------------------------ removal and moves


def test_a_removed_file_leaves_the_index_and_the_tree(rig):
    _tree(rig.nc)
    rig.settle()
    rig.nc.delete("a/side.txt")
    rig.settle()
    assert "a/side.txt" not in rig.refs()
    assert rig.tree.get(P, "a/side.txt") is None
    assert [e[:2] for e in rig.events] == [("delete", "a/side.txt")]


def test_a_removed_folder_takes_its_files_with_it(rig):
    _tree(rig.nc)
    rig.settle()
    rig.nc.delete("a")
    rig.settle()
    assert rig.refs() == ["top.md"]
    assert rig.tree.subtree(P, "a") == []
    assert [e[:2] for e in rig.events] == [("delete", "a")]


def test_a_moved_file_keeps_its_index_rows_and_costs_no_download(rig):
    _tree(rig.nc)
    rig.settle()
    rig.nc.move("a/side.txt", "moved.txt")
    rig.nc.calls.clear()
    rig.settle()
    assert "moved.txt" in rig.refs() and "a/side.txt" not in rig.refs()
    assert rig.nc.count("GET") == 0  # same ETag: renamed in the index, not read again
    assert [e[:3] for e in rig.events] == [("move", "a/side.txt", "moved.txt")]
    assert rig.store.fts_search([P], ["file"], "side", 5)[0]["ref"] == "moved.txt"


def test_a_moved_folder_moves_its_whole_subtree(rig):
    _tree(rig.nc)
    rig.settle()
    rig.nc.move("a", "z/a2")
    rig.nc.calls.clear()
    rig.settle()
    assert rig.refs() == ["top.md", "z/a2/b/deep.md", "z/a2/side.txt"]
    assert rig.nc.count("GET") == 0
    assert rig.tree.get(P, "a") is None and rig.tree.get(P, "z/a2/b/deep.md") is not None


# ------------------------------------------------------------------ what is not indexed


def test_binary_and_large_files_are_skipped_without_a_download(rig):
    rig.nc.put("pic.png", b"\x89PNG")
    rig.nc.put("big.txt", b"x" * (nc_sync.MAX_FILE_BYTES + 1))
    rig.nc.put("ok.md", "fine")
    rig.settle()
    assert rig.refs() == ["ok.md"]
    assert rig.nc.count("GET") == 1
    assert rig.tree.get(P, "pic.png")["status"] == nt.STATUS_BINARY
    assert rig.tree.get(P, "big.txt")["status"] == nt.STATUS_LARGE


def test_text_that_is_not_utf8_is_skipped_and_not_retried(rig):
    rig.nc.put("bad.txt", b"\xff\xfe\x00bad")
    rig.settle()
    assert rig.refs() == []
    assert rig.tree.get(P, "bad.txt")["status"] == nt.STATUS_BINARY
    rig.nc.calls.clear()
    assert rig.manager.tick(P) == "idle"
    assert rig.nc.count("GET") == 0


def test_trash_state_names_and_unusable_names_never_become_refs(rig):
    rig.nc.put(".trash/x.md", "trashed")
    rig.nc.put("memory/m.md", "state")
    rig.nc.put("Memory/m2.md", "look-alike of state")
    rig.nc.put("bad\x01name.md", "control character")
    rig.nc.put("good.md", "good")
    rig.settle()
    assert rig.refs() == ["good.md"]
    assert rig.tree.get(P, "bad\x01name.md") is None


def test_names_are_stored_in_nfc(rig):
    rig.nc.put("å.md", "ring")  # "a" + combining ring: the NFD spelling of an a-ring
    rig.settle()
    assert rig.refs() == ["å.md"]
    assert rig.tree.get(P, "å.md") is not None


def test_a_file_that_keeps_failing_to_index_stops_after_three_tries(rig, monkeypatch):
    rig.nc.put("x.md", "text")

    def boom(*a, **k):
        raise RuntimeError("embedder down")

    monkeypatch.setattr(nc_sync, "index_upsert", boom)
    for _ in range(6):
        rig.manager.tick(P)
    assert rig.tree.get(P, "x.md")["status"] == nt.STATUS_ERROR
    rig.nc.calls.clear()
    rig.manager.tick(P)
    assert rig.nc.count("GET") == 0


# ------------------------------------------------------------------ refusals, failures, limits


def test_a_refusal_pauses_the_project_for_good_and_stops_at_the_first_call(rig):
    _tree(rig.nc)
    rig.settle()
    rig.nc.status_for_all = 401
    rig.nc.calls.clear()
    assert rig.manager.tick(P) == "paused"
    assert len(rig.nc.calls) == 1  # one refused call, never a second login attempt
    assert rig.tree.state(P)["paused_reason"] == "auth"
    rig.nc.status_for_all = None
    rig.nc.calls.clear()
    assert rig.manager.tick(P) == "paused"
    assert rig.new_manager().tick(P) == "paused"  # a restart does not forget it
    assert rig.nc.calls == []


def test_a_refusal_while_reading_files_stops_after_the_first_read(rig):
    for i in range(5):
        rig.nc.put(f"f{i}.md", f"text {i}")
    rig.nc.status_for_get = 401  # the listing works, every file read is refused
    assert rig.manager.tick(P) == "paused"
    assert rig.nc.count("GET") == 1  # one refused read, never one per file
    assert rig.tree.state(P)["paused_reason"] == "auth"
    rig.nc.status_for_get = None
    rig.nc.calls.clear()
    assert rig.manager.tick(P) == "paused"
    assert rig.nc.calls == []


def test_one_broken_file_does_not_stop_the_others(rig):
    rig.nc.put("a.md", "aaa")
    rig.nc.put("broken.md", "bbb")
    rig.nc.put("c.md", "ccc")
    rig.nc.fail_get_for = {"broken.md"}  # the server answers 500 for this file only
    states = [rig.manager.tick(P) for _ in range(6)]
    assert "failed" not in states
    assert rig.refs() == ["a.md", "c.md"]
    assert rig.tree.get(P, "broken.md")["status"] == nt.STATUS_ERROR
    assert states[-1] == "idle"


def test_three_refusals_stop_all_syncing_in_the_process(rig):
    rig.nc.put("a.md", "x")
    rig.nc.status_for_all = 401
    for project in ("p1", "p2", "p3"):
        assert rig.manager.tick(project) == "paused"
    assert rig.manager.stopped()
    rig.nc.status_for_all = None
    rig.nc.calls.clear()
    assert rig.manager.tick("p4") == "paused"
    assert rig.nc.calls == []


def test_server_errors_back_off_and_the_wait_grows(rig):
    rig.nc.put("a.md", "x")
    rig.settle()
    rig.nc.put("b.md", "y")
    rig.nc.status_for_all = 503
    assert rig.manager.tick(P) == "failed"
    calls = len(rig.nc.calls)
    assert rig.manager.tick(P) == "backoff"  # no call while waiting
    assert len(rig.nc.calls) == calls
    rig.clock.t += nc_sync.BACKOFF_BASE_S + 1
    assert rig.manager.tick(P) == "failed"
    rig.clock.t += nc_sync.BACKOFF_BASE_S + 1
    assert rig.manager.tick(P) == "backoff"  # the second wait is twice as long
    rig.clock.t += nc_sync.BACKOFF_BASE_S
    assert rig.manager.tick(P) == "failed"
    assert rig.tree.state(P)["consecutive_failures"] == 3
    rig.nc.status_for_all = None
    rig.clock.t += nc_sync.BACKOFF_MAX_S + 1
    assert rig.settle() == "idle"
    assert rig.tree.state(P)["consecutive_failures"] == 0


def test_a_missing_project_folder_is_a_failure_never_an_empty_tree(rig):
    _tree(rig.nc)
    rig.settle()
    rig.nc.status_for_all = 404
    assert rig.manager.tick(P) == "failed"
    assert len(rig.refs()) == 3  # nothing was deleted from the index


def test_calls_are_paced_by_the_rate_gate():
    clock = Clock()
    gate = RateGate(0.25, clock=clock, sleep=clock.sleep)
    start = clock.t
    for _ in range(5):
        gate.wait()
    assert clock.t - start == pytest.approx(1.0)  # 5 calls: the first is free, then 4 x 0.25 s


def test_a_pass_that_runs_out_of_time_resumes_next_tick(rig, monkeypatch):
    for i in range(6):
        rig.nc.put(f"d{i}/f.md", "x")
    monkeypatch.setattr(nc_sync, "DIRS_PER_PASS", 2)
    assert rig.manager.tick(P) == "partial"
    assert rig.tree.state(P)["root_etag"] is None  # written only when the whole diff is done
    assert rig.settle() == "idle"
    assert rig.tree.state(P)["root_etag"] is not None
    assert len(rig.refs()) == 6


# ------------------------------------------------------------------ the tables


def test_creating_the_tables_twice_keeps_every_row(tmp_path):
    db = tmp_path / "i.db"
    store = EmbeddingStore(db)
    store.replace_chunks("p", "file", "a.md", [{"chunk_ix": 0, "text": "hello", "vector": None}])
    tree = nt.NcTreeStore(db)
    tree.put("p", {"path": "a.md", "is_dir": False, "etag": '"e"', "status": nt.STATUS_OK})
    again = nt.NcTreeStore(db)
    assert again.get("p", "a.md")["etag"] == '"e"'
    assert store.refs("p", "file") == ["a.md"]


def test_rename_ref_moves_rows_without_new_vectors(tmp_path):
    store = EmbeddingStore(tmp_path / "i.db")
    store.replace_chunks("p", "file", "old.md", [{"chunk_ix": 0, "text": "alpha", "vector": [1.0, 0.0]}], updated_at="2026-01-01T00:00:00+00:00")
    store.replace_chunks("p", "file", "new.md", [{"chunk_ix": 0, "text": "stale", "vector": None}])
    assert store.rename_ref("p", "file", "old.md", "new.md") == 1
    assert store.refs("p", "file") == ["new.md"]
    assert store.fts_search(["p"], ["file"], "alpha", 5)[0]["ref"] == "new.md"
    assert store.fts_search(["p"], ["file"], "stale", 5) == []
    assert store.get_ref_updated_at("p", "file", "new.md") == "2026-01-01T00:00:00+00:00"
    assert len(store.candidates(["p"], ["file"], 10)) == 1


class _Refusing:
    def request(self, method, url, **kw):
        return type("R", (), {"status_code": 401, "text": "", "headers": {}, "close": lambda self: None})()


def test_a_refusal_is_its_own_adapter_error_class():
    ad = WebDavFilesAdapter(URL, "u", "p", _http=_Refusing())
    with pytest.raises(dav.AuthRefused):
        ad.stat_info("/")
    assert issubclass(dav.AuthRefused, dav.AdapterError)


# ------------------------------------------------------------------ a file that stops being indexable leaves the index


def _indexed(rig, text: str = "findme old text"):
    rig.nc.put("a.md", text)
    rig.settle()
    assert rig.refs() == ["a.md"]


def test_a_file_that_becomes_too_large_leaves_the_index(rig):
    _indexed(rig)
    rig.nc.put("a.md", b"x" * (nc_sync.MAX_FILE_BYTES + 1))
    rig.settle()
    assert rig.refs() == []
    assert rig.store.fts_search([P], ["file"], "findme", 5) == []


def test_a_file_that_stops_being_text_leaves_the_index(rig):
    _indexed(rig)
    rig.nc.put("a.md", b"\xff\xfe\x00 not utf-8")
    rig.settle()
    assert rig.refs() == []


def test_a_file_that_is_replaced_by_a_folder_leaves_the_index(rig):
    _indexed(rig)
    rig.nc.delete("a.md")
    rig.nc.mkdir("a.md")
    rig.nc.put("a.md/inner.md", "inside")
    rig.settle()
    assert rig.refs() == ["a.md/inner.md"]
    assert rig.store.fts_search([P], ["file"], "findme", 5) == []


def test_a_file_that_fails_three_times_leaves_the_index(rig):
    _indexed(rig)
    rig.nc.put("a.md", "changed but the server cannot hand it over")
    rig.nc.fail_get_for = {"a.md"}
    for _ in range(5):
        rig.manager.tick(P)
    assert rig.refs() == []
    assert rig.tree.get(P, "a.md")["status"] == nt.STATUS_ERROR
