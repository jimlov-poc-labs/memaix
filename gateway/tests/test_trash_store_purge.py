# SPDX-License-Identifier: AGPL-3.0-or-later
"""TrashStore, phase 3: the columns and their migration, the statuses, the atomic purge claim
and the clock test that is part of it (docs/FEATURE-NEXTCLOUD-BACKEND.md "Rensa soptunnan")."""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from memaix_gateway import trash_store as ts
from memaix_gateway.trash_store import TrashStore

T0 = datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
DAY = timedelta(days=1)
H16 = "0123456789abcdef"

# CREATE TABLE exactly as phase 1/2 shipped it (main a94b320): no purged_at / purged_by.
OLD_SCHEMA = """
CREATE TABLE trash (
    id             TEXT PRIMARY KEY,
    project        TEXT NOT NULL,
    store          TEXT NOT NULL,
    original_path  TEXT NOT NULL,
    trash_path     TEXT NOT NULL,
    kind           TEXT NOT NULL CHECK (kind IN ('file', 'dir')),
    file_count     INTEGER NOT NULL,
    deleted_by     TEXT NOT NULL,
    client_id      TEXT NOT NULL DEFAULT '',
    deleted_at     TEXT NOT NULL,
    reason         TEXT NOT NULL,
    purge_after    TEXT NOT NULL,
    shares_revoked TEXT NOT NULL DEFAULT '{}',
    status         TEXT NOT NULL DEFAULT 'active',
    claim_at       TEXT,
    restored_at    TEXT,
    restored_by    TEXT
)
"""


@pytest.fixture()
def store(tmp_path):
    return TrashStore(tmp_path / "t.db")


def add(store, tid=H16, *, project="p", deleted_at=T0, status=ts.STATUS_ACTIVE, store_name="vault"):
    return store.add(
        trash_id=tid, project=project, store=store_name, original_path="/a.md",
        trash_path=f".trash/20260101T120000Z-{tid}/a.md", kind="file", file_count=1, deleted_by="carl", client_id="",
        reason="r", shares_revoked={}, deleted_at=deleted_at, status=status,
    )


def raw_status(store, tid=H16):
    with sqlite3.connect(store._path) as conn:
        return conn.execute("SELECT status FROM trash WHERE id=?", (tid,)).fetchone()[0]


_INSERT_OLD = (
    "INSERT INTO trash (id, project, store, original_path, trash_path, kind, file_count, deleted_by, deleted_at, "
    "reason, purge_after, status, restored_at, restored_by) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)"
)


def test_migration_adds_columns_to_an_old_database_and_keeps_every_row(tmp_path):
    path = tmp_path / "old.db"
    stamp = ".trash/20260101T000000Z-"
    day1, day15 = "2026-01-01T00:00:00Z", "2026-01-15T00:00:00Z"
    with sqlite3.connect(path) as conn:
        conn.execute(OLD_SCHEMA)
        a, b = "a" * 16, "b" * 16
        conn.execute(_INSERT_OLD, (a, "p", "vault", "/x", f"{stamp}{a}/x", "file", 1, "c", day1, "r", day15, "active", None, None))
        conn.execute(_INSERT_OLD, (b, "p", "nextcloud", "/y", f"{stamp}{b}/y", "dir", 3, "c", day1, "r", day15, "restored", day1, "c"))
    for _ in range(2):  # opened twice: the second migration is a no-op
        TrashStore(path)
    with sqlite3.connect(path) as conn:
        cols = [r[1] for r in conn.execute("PRAGMA table_info(trash)")]
        rows = conn.execute("SELECT id, status, restored_by, purged_at, purged_by FROM trash ORDER BY id").fetchall()
    assert cols.count("purged_at") == 1
    assert cols.count("purged_by") == 1
    assert rows == [("aaaaaaaaaaaaaaaa", "active", None, None, None), ("bbbbbbbbbbbbbbbb", "restored", "c", None, None)]
    migrated = TrashStore(path)
    assert [r["trash_id"] for r in migrated.list_active("p", 10, 0)] == ["aaaaaaaaaaaaaaaa"]  # the old row works


class Broken:
    """A connection whose ALTER fails for a reason that is not "duplicate column"."""

    def execute(self, sql, *a):
        if sql.startswith("PRAGMA"):
            return []
        raise sqlite3.OperationalError("disk I/O error")


def test_migration_survives_a_concurrent_add_column(store):
    """Another process added the columns between our PRAGMA and our ALTER: "duplicate column" is fine."""
    class Blind:
        def __init__(self, conn):
            self._conn = conn

        def execute(self, sql, *a):
            return [] if sql.startswith("PRAGMA") else self._conn.execute(sql, *a)  # "no columns yet"

    with store._connect() as conn:
        TrashStore._migrate(Blind(conn))  # must not raise
        with pytest.raises(sqlite3.OperationalError):
            TrashStore._migrate(Broken())


def test_new_database_has_the_columns(store):
    with sqlite3.connect(store._path) as conn:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(trash)")}
    assert {"purged_at", "purged_by"} <= cols


def test_claim_is_refused_before_day_14_and_granted_on_day_14(store):
    add(store)
    assert store.claim_purge("p", H16, T0 + 14 * DAY - timedelta(seconds=1)) is None
    assert raw_status(store) == "active"
    assert store.claim_purge("p", H16, T0 + 14 * DAY) == ("active", ts._iso(T0 + 14 * DAY))
    assert raw_status(store) == "purging"


def test_a_shortened_purge_after_does_not_shorten_the_wait(store):
    add(store)
    with sqlite3.connect(store._path) as conn:
        conn.execute("UPDATE trash SET purge_after='2026-01-01T12:00:00Z'")
    assert store.claim_purge("p", H16, T0 + 13 * DAY) is None
    assert store.claim_purge("p", H16, T0 + 14 * DAY) is not None


def test_claim_margin_is_added_on_top(store):
    add(store)
    margin = timedelta(hours=24)
    assert store.claim_purge("p", H16, T0 + 14 * DAY + margin - timedelta(seconds=1), margin) is None
    assert store.claim_purge("p", H16, T0 + 14 * DAY + margin, margin) is not None


def test_claim_is_project_scoped(store):
    add(store)
    assert store.claim_purge("q", H16, T0 + 30 * DAY) is None
    assert store.get_for_purge("q", H16) is None
    assert store.get_for_purge("p", H16)["trash_path"].startswith(".trash/")


@pytest.mark.parametrize("status", ["restored", "restoring", "purged"])
def test_claim_refuses_statuses_that_may_not_be_purged(store, status):
    add(store, status=ts.STATUS_ACTIVE)
    with sqlite3.connect(store._path) as conn:
        conn.execute("UPDATE trash SET status=?, claim_at=?", (status, ts._iso(ts._now())))
    assert store.claim_purge("p", H16, T0 + 30 * DAY) is None
    assert store.get_for_purge("p", H16) is None


def test_claim_is_taken_once(store):
    add(store)
    assert store.claim_purge("p", H16, T0 + 14 * DAY) is not None
    assert store.claim_purge("p", H16, T0 + 14 * DAY) is None


def test_restore_is_refused_for_every_purge_status(store):
    add(store)
    for status in ("purging", "purged", "purge_incomplete"):
        with sqlite3.connect(store._path) as conn:
            conn.execute("UPDATE trash SET status=?, claim_at=NULL", (status,))
        assert store.get_active("p", H16) is None
        assert store.claim_restore("p", H16) is False
        assert raw_status(store) == status


def test_stale_purging_claim(store):
    add(store)
    store.claim_purge("p", H16, T0 + 14 * DAY)
    later = T0 + 14 * DAY + timedelta(hours=1)  # the claim (T0 + 14 d) is far older than 5 minutes
    assert store.get_active("p", H16) is None
    assert store.claim_restore("p", H16) is False
    assert store.get_for_purge("p", H16, later) is not None
    assert [r["status"] for r in store.list_active("p", 10, 0, include_incomplete=True)] == ["purge_incomplete"]
    assert store.claim_purge("p", H16, later) == ("purging", ts._iso(later))
    assert store.claim_purge("p", H16, later) is None  # now it is a fresh claim again


def test_fresh_purging_claim_is_not_purgeable_and_is_shown_as_purging(store):
    add(store)
    store.claim_purge("p", H16, ts._now() + 20 * DAY)
    with sqlite3.connect(store._path) as conn:
        conn.execute("UPDATE trash SET claim_at=?", (ts._iso(ts._now()),))
    assert store.get_for_purge("p", H16) is None
    assert [r["status"] for r in store.list_active("p", 10, 0, include_incomplete=True)] == ["purging"]
    assert store.list_active("p", 10, 0) == []


def test_finish_purge_keeps_the_row_and_records_who(store):
    add(store)
    _prev, stamp = store.claim_purge("p", H16, T0 + 14 * DAY)
    assert store.finish_purge("p", H16, stamp, "alice") is True
    with sqlite3.connect(store._path) as conn:
        row = conn.execute("SELECT status, purged_by, purged_at, original_path, trash_path FROM trash").fetchone()
    assert row[0] == "purged"
    assert row[1] == "alice"
    assert row[2]
    assert row[3] == "/a.md"
    assert row[4].startswith(".trash/")
    assert store.list_active("p", 10, 0, include_incomplete=True) == []
    shown = store.list_active("p", 10, 0, include_purged=True)
    assert shown[0]["status"] == "purged"
    assert shown[0]["purged_by"] == "alice"
    assert shown[0]["purge_eligible"] is False


def test_finish_with_a_stale_stamp_does_not_overwrite_a_newer_claim(store):
    add(store)
    _prev, old = store.claim_purge("p", H16, T0 + 14 * DAY)
    with sqlite3.connect(store._path) as conn:
        conn.execute("UPDATE trash SET claim_at=?", (ts._iso(T0),))
    assert store.finish_purge("p", H16, old, "alice") is False
    assert raw_status(store) == "purging"


def test_settle_nothing_deleted_returns_the_previous_status(store):
    add(store, status=ts.STATUS_PENDING, deleted_at=T0)  # pending for a long time = pending_stale
    prev, stamp = store.claim_purge("p", H16, T0 + 14 * DAY)
    assert prev == "pending"
    assert store.settle_purge("p", H16, stamp, incomplete=False, previous=prev) is True
    assert raw_status(store) == "pending"


def test_settle_incomplete(store):
    add(store)
    prev, stamp = store.claim_purge("p", H16, T0 + 14 * DAY)
    assert store.settle_purge("p", H16, stamp, incomplete=True, previous=prev)
    assert raw_status(store) == "purge_incomplete"
    assert store.claim_purge("p", H16, T0 + 15 * DAY) == ("purge_incomplete", ts._iso(T0 + 15 * DAY))  # a new purge is allowed
    assert store.get_active("p", H16) is None  # restore is not


def test_every_status_is_shown_explicitly(store):
    add(store)
    shown = {}
    for status in ("active", "restoring", "pending", "purging", "purged", "purge_incomplete", "weird"):
        with sqlite3.connect(store._path) as conn:
            conn.execute("UPDATE trash SET status=?, claim_at=NULL", (status,))
        with store._lock, store._connect() as conn:
            row = conn.execute("SELECT * FROM trash").fetchone()
        shown[status] = store._public(store._full(row))["status"]
    assert shown == {
        "active": "active", "restoring": "restoring_stale", "pending": "pending_stale", "purging": "purge_incomplete",
        "purged": "purged", "purge_incomplete": "purge_incomplete", "weird": "unknown",
    }


def test_list_shows_purge_eligible_and_purge_after(store):
    add(store, "aaaaaaaaaaaaaaaa", deleted_at=ts._now() - 15 * DAY)
    add(store, "bbbbbbbbbbbbbbbb", deleted_at=ts._now() - 13 * DAY)
    got = {r["trash_id"]: r for r in store.list_active("p", 10, 0)}
    assert got["aaaaaaaaaaaaaaaa"]["purge_eligible"] is True
    assert got["bbbbbbbbbbbbbbbb"]["purge_eligible"] is False
    assert got["bbbbbbbbbbbbbbbb"]["purge_after"].endswith("Z")


def test_auto_purge_candidates(store):
    margin = timedelta(hours=24)
    now = T0 + 20 * DAY
    add(store, "aaaaaaaaaaaaaaaa", deleted_at=T0)  # long due
    add(store, "bbbbbbbbbbbbbbbb", deleted_at=now - 14 * DAY - timedelta(hours=23))  # due, but inside the margin
    add(store, "cccccccccccccccc", deleted_at=T0, project="q")
    add(store, "dddddddddddddddd", deleted_at=T0 + timedelta(seconds=1))
    with sqlite3.connect(store._path) as conn:
        conn.execute("UPDATE trash SET status='purge_incomplete' WHERE id='dddddddddddddddd'")
    got = store.auto_purge_candidates("p", now, margin, 50)
    assert [r["id"] for r in got] == ["aaaaaaaaaaaaaaaa", "dddddddddddddddd"]  # purge_incomplete is a candidate too (it is retried)
    assert store.auto_purge_candidates("p", now, margin, 0) == []
