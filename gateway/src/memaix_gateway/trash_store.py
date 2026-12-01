# SPDX-License-Identifier: AGPL-3.0-or-later
"""TrashStore -- the records behind the Nextcloud and vault trash (.trash/).

One row per object moved to the trash by nc_files_delete / files_delete (or by an
overwriting nc_files_move / files_move); the `store` column says which layer. The rows live in the gateway's own SQLite file,
never in the vault or in Nextcloud, so no file tool can edit or forge them.
purge_after is computed here, on the server, from its own clock; callers
cannot supply it. See docs/FEATURE-NEXTCLOUD-BACKEND.md "Flytt, radering och
soptunna".
"""

from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

RETENTION_DAYS = 14
STATUS_ACTIVE = "active"
STATUS_RESTORING = "restoring"
STATUS_RESTORED = "restored"
STATUS_RESTORING_STALE = "restoring_stale"  # shown for a restoring entry whose claim is older than RESTORE_STALE_SECONDS
# "pending": written BEFORE the MOVE to .trash, so a MOVE the server finishes after the client gave up never leaves an
# object in .trash without a record. nc_files_delete makes it active after the MOVE is confirmed and drops it when the
# MOVE certainly did not happen; an entry left pending for more than RESTORE_STALE_SECONDS is shown as pending_stale.
STATUS_PENDING = "pending"
STATUS_PENDING_STALE = "pending_stale"
RESTORE_STALE_SECONDS = 300
# Phase 3 (purge, FEATURE-NEXTCLOUD-BACKEND.md "Rensa soptunnan"): the only real deletion.
# purging: claimed by a purge that is deleting right now; a claim older than PURGING_STALE_SECONDS is
# shown (and treated) as purge_incomplete: it can be purged again, never restored.
# purged: the object is gone for good; the row is KEPT (traceability). purge_incomplete: a purge
# failed half way, so the content may be incomplete: restore is refused, a new purge is allowed.
STATUS_PURGING = "purging"
STATUS_PURGED = "purged"
STATUS_PURGE_INCOMPLETE = "purge_incomplete"
PURGING_STALE_SECONDS = 300
PURGE_MIN_DAYS = 14  # earliest purge, counted from deleted_at; a constant, never configurable, never from a client

_STORE = "store"  # column: which layer the object is in ("nextcloud" or "vault")
_STATUS = "status"
_PURGE_AFTER = "purge_after"
_PURGED_AT = "purged_at"
_PURGED_BY = "purged_by"

_COLUMNS = (
    "id", "project", _STORE, "original_path", "trash_path", "kind", "file_count", "deleted_by",
    "client_id", "deleted_at", "reason", _PURGE_AFTER, "shares_revoked", _STATUS, "claim_at", "restored_at", "restored_by",
    _PURGED_AT, _PURGED_BY,
)

# Columns added after phase 1/2 shipped (/data/memaix-trash.db exists in production with the old schema):
# applied to an existing database by _migrate, idempotently. Fixed statements, no interpolation.
_MIGRATIONS = {
    _PURGED_AT: "ALTER TABLE trash ADD COLUMN purged_at TEXT",
    _PURGED_BY: "ALTER TABLE trash ADD COLUMN purged_by TEXT",
}


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(microsecond=0)


def _iso(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


class TrashStore:
    """Thread-safe trash records, one instance per database file."""

    _instances: dict[Path, "TrashStore"] = {}
    _class_lock = threading.Lock()

    def __init__(self, db_path: Path) -> None:
        self._path = db_path
        self._lock = threading.Lock()
        self._init_db()

    @classmethod
    def for_path(cls, db_path: Path) -> "TrashStore":
        resolved = db_path.resolve()
        with cls._class_lock:
            if resolved not in cls._instances:
                cls._instances[resolved] = cls(resolved)
            return cls._instances[resolved]

    def _connect(self) -> sqlite3.Connection:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self._path))
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        return conn

    def _init_db(self) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS trash (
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
                    restored_by    TEXT,
                    purged_at      TEXT,
                    purged_by      TEXT
                )
                """
            )
            self._migrate(conn)
            conn.execute("CREATE INDEX IF NOT EXISTS idx_trash_project_status ON trash (project, status)")
            conn.commit()

    @staticmethod
    def _migrate(conn: sqlite3.Connection) -> None:
        """Add the phase 3 columns to a database made by phase 1/2. Idempotent; rows are untouched."""
        have = {r["name"] for r in conn.execute("PRAGMA table_info(trash)")}
        for column, statement in _MIGRATIONS.items():
            if column in have:
                continue
            try:
                conn.execute(statement)
            except sqlite3.OperationalError as exc:
                if "duplicate column" not in str(exc).lower():  # another process migrated first: fine
                    raise

    def add(
        self, *, trash_id: str, project: str, store: str, original_path: str, trash_path: str, kind: str,
        file_count: int, deleted_by: str, client_id: str, reason: str, shares_revoked: dict, deleted_at: datetime | None = None,
        status: str = STATUS_ACTIVE,
    ) -> dict:
        """Insert a record (active, or pending until the MOVE is confirmed).
        deleted_at/purge_after come from the server clock; the retention
        period is not a parameter."""
        if status not in (STATUS_ACTIVE, STATUS_PENDING):
            raise ValueError("a new record is active or pending")
        when = deleted_at or _now()
        row = {
            "id": trash_id, "project": project, _STORE: store, "original_path": original_path,
            "trash_path": trash_path, "kind": kind, "file_count": file_count, "deleted_by": deleted_by,
            "client_id": client_id, "deleted_at": _iso(when), "reason": reason,
            _PURGE_AFTER: _iso(when + timedelta(days=RETENTION_DAYS)),
            "shares_revoked": json.dumps(shares_revoked, sort_keys=True), _STATUS: status,
            "claim_at": None, "restored_at": None, "restored_by": None, _PURGED_AT: None, _PURGED_BY: None,
        }
        cols = ", ".join(_COLUMNS)
        marks = ", ".join("?" for _ in _COLUMNS)
        with self._lock, self._connect() as conn:
            conn.execute(f"INSERT INTO trash ({cols}) VALUES ({marks})", tuple(row[c] for c in _COLUMNS))  # noqa: S608 - fixed column names  # nosec B608 - constants only, every value is a bound parameter
            conn.commit()
        return self._public(row)

    # A record is "available" when it is active, when a restore claimed it more
    # than RESTORE_STALE_SECONDS ago and never finished (claim_at; a NULL one is
    # stale too), or when it has been pending for that long (deleted_at: the
    # delete's MOVE was left in an uncertain state).
    _AVAILABLE = "(status=? OR (status=? AND (claim_at IS NULL OR claim_at < ?)) OR (status=? AND deleted_at < ?))"

    @classmethod
    def _available_params(cls) -> tuple:
        cutoff = _iso(_now() - timedelta(seconds=RESTORE_STALE_SECONDS))
        return (STATUS_ACTIVE, STATUS_RESTORING, cutoff, STATUS_PENDING, cutoff)

    def get_active(self, project: str, trash_id: str) -> dict | None:
        """The active (or stale-restoring) record for this project and id, or
        None. A record of another project is indistinguishable from a missing one."""
        with self._lock, self._connect() as conn:
            row = conn.execute(
                f"SELECT * FROM trash WHERE project=? AND id=? AND {self._AVAILABLE}",  # noqa: S608 - fixed text  # nosec B608 - constants only, every value is a bound parameter
                (project, trash_id, *self._available_params()),
            ).fetchone()
        return self._full(row) if row else None

    def list_active(
        self, project: str, limit: int, offset: int, *, include_incomplete: bool = False, include_purged: bool = False,
    ) -> list[dict]:
        """The listable records of this project. Always: the restorable ones (_AVAILABLE).
        With include_incomplete (the owner): also a purge that failed half way or that is
        running. With include_purged: also the purged rows (kept for traceability)."""
        clause = self._AVAILABLE
        params: list = list(self._available_params())
        if include_incomplete:
            clause += " OR status=? OR status=?"
            params += [STATUS_PURGE_INCOMPLETE, STATUS_PURGING]
        if include_purged:
            clause += " OR status=?"
            params.append(STATUS_PURGED)
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM trash WHERE project=? AND ({clause}) "  # noqa: S608 - fixed text  # nosec B608 - constants only, every value is a bound parameter
                "ORDER BY deleted_at DESC, id LIMIT ? OFFSET ?",
                (project, *params, limit, offset),
            ).fetchall()
        return [self._public(self._full(r)) for r in rows]

    def claim_restore(self, project: str, trash_id: str) -> bool:
        """active (or stale restoring/pending) -> restoring, atomically, stamping
        the claim time; False if someone else got there first."""
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                f"UPDATE trash SET status=?, claim_at=? WHERE project=? AND id=? AND {self._AVAILABLE}",  # noqa: S608  # nosec B608 - constants only, every value is a bound parameter
                (STATUS_RESTORING, _iso(_now()), project, trash_id, *self._available_params()),
            )
            conn.commit()
            return cur.rowcount == 1

    def release_restore(self, project: str, trash_id: str) -> None:
        """restoring -> active again (the move back did not happen)."""
        with self._lock, self._connect() as conn:
            conn.execute(
                "UPDATE trash SET status=?, claim_at=NULL WHERE project=? AND id=? AND status=?",
                (STATUS_ACTIVE, project, trash_id, STATUS_RESTORING),
            )
            conn.commit()

    def activate(self, project: str, trash_id: str, shares_revoked: dict) -> dict | None:
        """pending -> active once the MOVE is confirmed (with the final share
        summary). Returns the public record, or None if it was not pending."""
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                "UPDATE trash SET status=?, shares_revoked=? WHERE project=? AND id=? AND status=?",
                (STATUS_ACTIVE, json.dumps(shares_revoked, sort_keys=True), project, trash_id, STATUS_PENDING),
            )
            conn.commit()
            if cur.rowcount != 1:
                return None
            row = conn.execute("SELECT * FROM trash WHERE project=? AND id=?", (project, trash_id)).fetchone()
        return self._public(self._full(row))

    def discard_pending(self, project: str, trash_id: str) -> None:
        """Drop a PENDING record whose MOVE certainly did not happen (or was
        moved back). Only a pending row can be removed here, never an active one."""
        with self._lock, self._connect() as conn:
            conn.execute("DELETE FROM trash WHERE project=? AND id=? AND status=?", (project, trash_id, STATUS_PENDING))
            conn.commit()

    def finish_restore(self, project: str, trash_id: str, user: str) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                "UPDATE trash SET status=?, restored_at=?, restored_by=? WHERE project=? AND id=? AND status=?",
                (STATUS_RESTORED, _iso(_now()), user, project, trash_id, STATUS_RESTORING),
            )
            conn.commit()

    # ------------------------------------------------------------------ purge (phase 3)

    # A record may be purged when it is active, pending for more than RESTORE_STALE_SECONDS (the delete's MOVE was
    # left uncertain), left incomplete by an earlier purge, or claimed by a purge that never finished (older than
    # PURGING_STALE_SECONDS). A restoring entry, a purged one and a fresh purge claim are never purgeable.
    _PURGEABLE = (
        "(status=? OR (status=? AND deleted_at < ?) OR status=? OR (status=? AND (claim_at IS NULL OR claim_at < ?)))"
    )

    @staticmethod
    def _purgeable_params(now: datetime) -> tuple:
        cutoff = _iso(now - timedelta(seconds=RESTORE_STALE_SECONDS))
        stale_claim = _iso(now - timedelta(seconds=PURGING_STALE_SECONDS))
        return (STATUS_ACTIVE, STATUS_PENDING, cutoff, STATUS_PURGE_INCOMPLETE, STATUS_PURGING, stale_claim)

    def get_for_purge(self, project: str, trash_id: str, now: datetime | None = None) -> dict | None:
        """The purgeable record for this project and id (full row, with trash_path), or None.
        A record of another project is indistinguishable from a missing one."""
        with self._lock, self._connect() as conn:
            row = conn.execute(
                f"SELECT * FROM trash WHERE project=? AND id=? AND {self._PURGEABLE}",  # noqa: S608 - fixed text  # nosec B608 - constants only, every value is a bound parameter
                (project, trash_id, *self._purgeable_params(now or _now())),
            ).fetchone()
        return self._full(row) if row else None

    def claim_purge(self, project: str, trash_id: str, now: datetime, margin: timedelta = timedelta(0)) -> tuple[str, str] | None:
        """Atomically: purgeable -> purging, stamping the claim time. The clock test is part of the
        claim: purge_after AND deleted_at + PURGE_MIN_DAYS must both be <= now - margin, so a row
        whose purge_after was shortened still waits the full period. Returns (previous status, claim
        stamp) or None when the row is missing, not purgeable, too young or claimed by someone else."""
        due = _iso(now - margin)
        oldest = _iso(now - margin - timedelta(days=PURGE_MIN_DAYS))
        stamp = _iso(now)
        with self._lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                f"SELECT status FROM trash WHERE project=? AND id=? AND purge_after <= ? AND deleted_at <= ? AND {self._PURGEABLE}",  # noqa: S608 - fixed text  # nosec B608 - constants only, every value is a bound parameter
                (project, trash_id, due, oldest, *self._purgeable_params(now)),
            ).fetchone()
            if row is None:
                conn.rollback()
                return None
            previous = row["status"]
            conn.execute(
                "UPDATE trash SET status=?, claim_at=? WHERE project=? AND id=? AND status=?",
                (STATUS_PURGING, stamp, project, trash_id, previous),
            )
            conn.commit()
        return previous, stamp

    def finish_purge(self, project: str, trash_id: str, stamp: str, user: str) -> bool:
        """purging -> purged (the row is kept), only for the claim that was made with *stamp*."""
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                "UPDATE trash SET status=?, purged_at=?, purged_by=? WHERE project=? AND id=? AND status=? AND claim_at=?",
                (STATUS_PURGED, _iso(_now()), user, project, trash_id, STATUS_PURGING, stamp),
            )
            conn.commit()
            return cur.rowcount == 1

    def settle_purge(self, project: str, trash_id: str, stamp: str, *, incomplete: bool, previous: str) -> bool:
        """A purge that did not finish: purge_incomplete when something may have been deleted, else back to the status
        the entry had before the claim. An entry that was `purging` before (a claim left behind by a purge that never
        finished) always becomes purge_incomplete: an earlier purge may have deleted part of it, and a claim_at of NULL
        must not be left on a `purging` row."""
        status = STATUS_PURGE_INCOMPLETE if incomplete or previous == STATUS_PURGING else previous
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                "UPDATE trash SET status=?, claim_at=NULL WHERE project=? AND id=? AND status=? AND claim_at=?",
                (status, project, trash_id, STATUS_PURGING, stamp),
            )
            conn.commit()
            return cur.rowcount == 1

    def auto_purge_candidates(self, project: str, now: datetime, margin: timedelta, limit: int) -> list[dict]:
        """Active, purge_incomplete (a purge that failed half way: the automatic purge tries it again) or pending
        (for more than 5 minutes) entries whose purge_after passed more than *margin* ago, oldest first, at most
        *limit* (full rows). Never a purging, restoring or purged one."""
        due = _iso(now - margin)
        oldest = _iso(now - margin - timedelta(days=PURGE_MIN_DAYS))
        cutoff = _iso(now - timedelta(seconds=RESTORE_STALE_SECONDS))
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM trash WHERE project=? AND purge_after <= ? AND deleted_at <= ? "
                "AND (status=? OR status=? OR (status=? AND deleted_at < ?)) ORDER BY purge_after, id LIMIT ?",
                (project, due, oldest, STATUS_ACTIVE, STATUS_PURGE_INCOMPLETE, STATUS_PENDING, cutoff, limit),
            ).fetchall()
        return [self._full(r) for r in rows]

    @staticmethod
    def _full(row: sqlite3.Row) -> dict:
        return {c: row[c] for c in _COLUMNS}

    @staticmethod
    def _public_status(row: dict) -> str:
        """The status shown to a client. Explicit for every status: an unknown one is never shown as active."""
        status = row[_STATUS]
        if status == STATUS_PURGING:
            stale = _iso(_now() - timedelta(seconds=PURGING_STALE_SECONDS))
            return STATUS_PURGE_INCOMPLETE if not row["claim_at"] or row["claim_at"] < stale else STATUS_PURGING
        shown = {
            STATUS_RESTORING: STATUS_RESTORING_STALE, STATUS_PENDING: STATUS_PENDING_STALE, STATUS_ACTIVE: STATUS_ACTIVE,
            STATUS_PURGED: STATUS_PURGED, STATUS_PURGE_INCOMPLETE: STATUS_PURGE_INCOMPLETE,
        }
        return shown.get(status, "unknown")

    @classmethod
    def _purge_eligible(cls, row: dict, shown: str) -> bool:
        """True when a purge of this entry would pass the clock test now (the real check is made again, atomically, at the claim)."""
        if shown not in (STATUS_ACTIVE, STATUS_PENDING_STALE, STATUS_PURGE_INCOMPLETE):
            return False
        now = _iso(_now())
        return row[_PURGE_AFTER] <= now and row["deleted_at"] <= _iso(_now() - timedelta(days=PURGE_MIN_DAYS))

    @classmethod
    def _public(cls, row: dict) -> dict:
        """What trash_list returns: the store ("nextcloud" or "vault") but no trash_path internals."""
        try:
            shares = json.loads(row["shares_revoked"])
        except (TypeError, ValueError):
            shares = {}
        shown = cls._public_status(row)
        out = {
            "trash_id": row["id"], _STORE: row[_STORE], "original_path": row["original_path"], "kind": row["kind"],
            "file_count": row["file_count"], "deleted_by": row["deleted_by"], "client_id": row["client_id"],
            "deleted_at": row["deleted_at"], "reason": row["reason"], _PURGE_AFTER: row[_PURGE_AFTER],
            "shares_revoked": shares, _STATUS: shown, "purge_eligible": cls._purge_eligible(row, shown),
        }
        if shown == STATUS_PURGED:
            out.update({_PURGED_AT: row[_PURGED_AT], _PURGED_BY: row[_PURGED_BY]})
        return out
