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

_STORE = "store"  # column: which layer the object is in ("nextcloud" or "vault")

_COLUMNS = (
    "id", "project", _STORE, "original_path", "trash_path", "kind", "file_count", "deleted_by",
    "client_id", "deleted_at", "reason", "purge_after", "shares_revoked", "status", "claim_at", "restored_at", "restored_by",
)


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
                    restored_by    TEXT
                )
                """
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_trash_project_status ON trash (project, status)")
            conn.commit()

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
            "purge_after": _iso(when + timedelta(days=RETENTION_DAYS)),
            "shares_revoked": json.dumps(shares_revoked, sort_keys=True), "status": status,
            "claim_at": None, "restored_at": None, "restored_by": None,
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

    def list_active(self, project: str, limit: int, offset: int) -> list[dict]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM trash WHERE project=? AND {self._AVAILABLE} "  # noqa: S608 - fixed text  # nosec B608 - constants only, every value is a bound parameter
                "ORDER BY deleted_at DESC, id LIMIT ? OFFSET ?",
                (project, *self._available_params(), limit, offset),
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

    @staticmethod
    def _full(row: sqlite3.Row) -> dict:
        return {c: row[c] for c in _COLUMNS}

    @staticmethod
    def _public(row: dict) -> dict:
        """What trash_list returns: the store ("nextcloud" or "vault") but no trash_path internals."""
        try:
            shares = json.loads(row["shares_revoked"])
        except (TypeError, ValueError):
            shares = {}
        return {
            "trash_id": row["id"], _STORE: row[_STORE], "original_path": row["original_path"], "kind": row["kind"],
            "file_count": row["file_count"], "deleted_by": row["deleted_by"], "client_id": row["client_id"],
            "deleted_at": row["deleted_at"], "reason": row["reason"], "purge_after": row["purge_after"],
            "shares_revoked": shares,
            "status": {STATUS_RESTORING: STATUS_RESTORING_STALE, STATUS_PENDING: STATUS_PENDING_STALE}.get(row["status"], STATUS_ACTIVE),
        }
