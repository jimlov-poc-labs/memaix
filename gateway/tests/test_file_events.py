# SPDX-License-Identifier: AGPL-3.0-or-later
"""file_events store (PR 4): own database, idempotent creation, no content, parametrised SQL, retention."""

from __future__ import annotations

import sqlite3

import pytest

from memaix_gateway import file_events
from memaix_gateway.file_events import FILE_EVENT_HANDLERS, FileEvent, FileEventStore


@pytest.fixture()
def store(tmp_path):
    FileEventStore._clear_instances()
    return FileEventStore.for_path(tmp_path / "events.db")


def _event(**over):
    base = dict(project="p", user="alice", tool="files_write", op="write", path="a.md", ok=True)
    base.update(over)
    return FileEvent(**base)


def test_record_and_list_newest_first(store):
    store.record(_event(path="one.md", bytes=3, client_id="c1"))
    store.record(_event(path="two.md", ok=False))
    rows = store.list("p")
    assert [(r["path"], r["ok"], r["bytes"], r["client_id"]) for r in rows] == [("two.md", 0, None, ""), ("one.md", 1, 3, "c1")]
    assert store.list("other") == []


def test_creating_the_store_twice_is_idempotent_and_touches_no_other_table(tmp_path):
    db = tmp_path / "shared.db"
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE trash (id TEXT PRIMARY KEY, note TEXT)")
        conn.execute("INSERT INTO trash VALUES ('1', 'keep')")
    FileEventStore._clear_instances()
    FileEventStore.for_path(db).record(_event())
    FileEventStore._clear_instances()
    FileEventStore.for_path(db).record(_event(path="b.md"))
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT note FROM trash").fetchall() == [("keep",)]
        assert conn.execute("SELECT COUNT(*) FROM file_events").fetchone() == (2,)
        names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert {"trash", "file_events"} <= names


def test_hostile_text_is_stored_as_data_and_control_characters_are_cleaned(store):
    nasty = "x'); DROP TABLE file_events; --\n\x00\x1b[31m"
    store.record(_event(path=nasty, user=nasty, tool=nasty))
    row = store.list("p")[0]
    assert "DROP TABLE" in row["path"]
    assert "\n" not in row["path"] and "\x00" not in row["path"] and "\x1b" not in row["path"]
    assert len(store.list("p")) == 1


def test_a_long_path_is_clipped(store):
    store.record(_event(path="a" * 5000))
    assert len(store.list("p")[0]["path"]) == file_events.MAX_PATH_CHARS


@pytest.mark.parametrize("size", [-1, True, "7", 1.5, None])
def test_a_bytes_value_that_is_not_a_count_is_stored_as_null(store, size):
    store.record(_event(bytes=size))
    assert store.list("p")[0]["bytes"] is None


def test_an_unknown_op_or_source_is_refused(store):
    with pytest.raises(ValueError):
        store.record(_event(op="rename"))
    with pytest.raises(ValueError):
        store.record(_event(source="robot"))
    assert store.list("p") == []


def test_purge_removes_only_events_older_than_the_retention(store):
    store.record(_event(path="new.md"))
    with sqlite3.connect(store._path) as conn:
        conn.execute("UPDATE file_events SET ts = '2020-01-01T00:00:00Z'")
        conn.execute(
            "INSERT INTO file_events (ts, project, user, tool, op, path, ok) VALUES ('2999-01-01T00:00:00Z', 'p', 'u', 't', 'write', 'future.md', 1)"
        )
    assert store.purge() == 1
    assert [r["path"] for r in store.list("p")] == ["future.md"]


def test_the_list_limit_is_capped(store):
    for i in range(3):
        store.record(_event(path=f"{i}.md"))
    assert len(store.list("p", limit=2)) == 2
    assert len(store.list("p", limit=-5)) == 1


def test_handlers_read_the_tools_argument_order():
    ok = {"size": 9, "bytes": 11}
    assert FILE_EVENT_HANDLERS["files_write"](("a.md", "héj", False, True, None), {}, "ok", True) == ("create", "a.md", 4, None)
    assert FILE_EVENT_HANDLERS["nc_files_write"](("a.md", "abc", False, False, None), {}, "ok", True) == ("write", "a.md", 3, None)
    assert FILE_EVENT_HANDLERS["nc_files_write_binary"](("a.pdf", "x"), {}, ok, True) == ("create", "a.pdf", 9, None)
    assert FILE_EVENT_HANDLERS["nc_files_write_binary"](("a.pdf", "x", False), {}, None, False) == ("write", "a.pdf", None, None)
    assert FILE_EVENT_HANDLERS["nc_generate_report"](("r.odt",), {}, ok, True) == ("write", "r.odt", 11, None)


def test_every_connection_is_really_closed(store, monkeypatch):
    opened = []
    real = sqlite3.connect

    class Spy(sqlite3.Connection):
        closed = False

        def close(self):
            Spy.closed = True
            super().close()

    def connect(*a, **k):
        conn = real(*a, factory=Spy, **k)
        opened.append(conn)
        return conn

    monkeypatch.setattr(sqlite3, "connect", connect)
    store.record(_event())
    store.list("p")
    store.purge()
    assert len(opened) == 3
    with pytest.raises(sqlite3.ProgrammingError):
        opened[0].execute("SELECT 1")


def test_a_failed_event_keeps_its_cause_and_an_ok_event_has_none(store):
    store.record(_event(path="a", ok=False, cause="uncertain"))
    store.record(_event(path="b", ok=True, cause="denied"))
    store.record(_event(path="c", ok=False, cause="made up"))
    rows = {r["path"]: r["cause"] for r in store.list("p")}
    assert rows == {"a": "uncertain", "b": None, "c": None}


def test_a_database_from_pr_4_gets_the_cause_column_and_keeps_its_rows(tmp_path):
    db = tmp_path / "old.db"
    with sqlite3.connect(db) as conn:
        conn.execute(
            "CREATE TABLE file_events (id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL, project TEXT NOT NULL, "
            "user TEXT NOT NULL, client_id TEXT NOT NULL DEFAULT '', tool TEXT NOT NULL, op TEXT NOT NULL, path TEXT NOT NULL, "
            "to_path TEXT, bytes INTEGER, etag TEXT, source TEXT NOT NULL DEFAULT 'gateway', ok INTEGER NOT NULL)"
        )
        conn.execute("INSERT INTO file_events (ts, project, user, tool, op, path, ok) VALUES ('2999-01-01T00:00:00Z', 'p', 'u', 't', 'write', 'old.md', 1)")
    FileEventStore._clear_instances()
    s = FileEventStore.for_path(db)
    s.record(_event(path="new.md", ok=False, cause="denied"))
    FileEventStore._clear_instances()
    s = FileEventStore.for_path(db)  # opened a second time: the column is not added twice
    assert [(r["path"], r["cause"]) for r in s.list("p")] == [("new.md", "denied"), ("old.md", None)]


def test_move_delete_and_restore_handlers():
    assert FILE_EVENT_HANDLERS["files_move"](("a", "b", False, False), {}, None, False) == ("move", "a", None, "b")
    assert FILE_EVENT_HANDLERS["nc_files_move"](("a", "b", False, False, False), {}, None, False) == ("move", "a", None, "b")
    assert FILE_EVENT_HANDLERS["files_delete"](("a", "why"), {}, None, False) == ("delete", "a", None, None)
    assert FILE_EVENT_HANDLERS["trash_restore"](("0123456789abcdef", None), {}, {"path": "/x"}, True) == ("restore", "/x", None, None)
    assert FILE_EVENT_HANDLERS["trash_restore"](("0123456789abcdef", "y"), {}, None, False) == ("restore", "y", None, None)


def test_the_retention_purge_never_creates_the_database_and_deletes_old_rows(tmp_path):
    missing = tmp_path / "nothing.db"
    assert file_events.purge_existing(missing) == 0
    assert not missing.exists()
    db = tmp_path / "events.db"
    FileEventStore._clear_instances()
    s = FileEventStore.for_path(db)
    s.record(_event(path="keep.md"))
    with sqlite3.connect(db) as conn:
        conn.execute("UPDATE file_events SET ts = '2000-01-01T00:00:00Z'")
    s.record(_event(path="new.md"))
    assert file_events.purge_existing(db) == 1
    assert [r["path"] for r in s.list("p")] == ["new.md"]


def test_the_retention_purge_never_raises(tmp_path):
    bad = tmp_path / "dir.db"
    bad.mkdir()
    assert file_events.purge_existing(bad) == 0


def test_the_purge_loop_runs_a_tick_and_survives_a_failing_one(tmp_path):
    import asyncio

    calls = []

    def path_fn():
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("first tick fails")
        return tmp_path / "none.db"

    async def run():
        task = asyncio.create_task(file_events.purge_loop(path_fn, interval_s=0.01))
        await asyncio.sleep(0.2)
        task.cancel()

    asyncio.run(run())
    assert len(calls) >= 2


def test_the_loop_is_installed_by_default():
    from memaix_gateway import server_http

    assert any(section == "file_events" for section, _flag, _make in server_http._BACKGROUND_LOOPS)


def test_two_connections_adding_the_cause_column_do_not_race(tmp_path):
    db = tmp_path / "race.db"
    with sqlite3.connect(db) as conn:
        conn.execute(
            "CREATE TABLE file_events (id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL, project TEXT NOT NULL, "
            "user TEXT NOT NULL, client_id TEXT NOT NULL DEFAULT '', tool TEXT NOT NULL, op TEXT NOT NULL, path TEXT NOT NULL, "
            "to_path TEXT, bytes INTEGER, etag TEXT, source TEXT NOT NULL DEFAULT 'gateway', ok INTEGER NOT NULL)"
        )
    first, second = sqlite3.connect(db), sqlite3.connect(db)
    try:
        first.execute("ALTER TABLE file_events ADD COLUMN cause TEXT")  # the other process was faster
        first.commit()
        FileEventStore._add_cause_column(second)  # still believes the column is missing: must carry on
        names = [r[1] for r in second.execute("PRAGMA table_info(file_events)")]
    finally:
        first.close()
        second.close()
    assert names.count("cause") == 1


def test_another_database_error_while_adding_the_column_is_not_swallowed(tmp_path):
    conn = sqlite3.connect(tmp_path / "none.db")  # no file_events table: the ALTER fails for another reason
    try:
        with pytest.raises(sqlite3.OperationalError):
            FileEventStore._add_cause_column(conn)
    finally:
        conn.close()
