# SPDX-License-Identifier: AGPL-3.0-or-later
"""TrashStore -- the records behind the Nextcloud trash (.trash/).

One row per object moved to the trash by nc_files_delete (or by an
overwriting nc_files_move). The rows live in the gateway's own SQLite file,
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
RESTORE_STALE_SECONDS = 300

_COLUMNS = (
    "id", "project", "store", "original_path", "trash_path", "kind", "file_count", "deleted_by",
    "client_id", "deleted_at", "reason", "purge_after", "shares_revoked", "status", "restored_at", "restored_by",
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
    ) -> dict:
        """Insert an active record. deleted_at/purge_after come from the
        server clock; the retention period is not a parameter."""
        when = deleted_at or _now()
        row = {
            "id": trash_id, "project": project, "store": store, "original_path": original_path,
            "trash_path": trash_path, "kind": kind, "file_count": file_count, "deleted_by": deleted_by,
            "client_id": client_id, "deleted_at": _iso(when), "reason": reason,
            "purge_after": _iso(when + timedelta(days=RETENTION_DAYS)),
            "shares_revoked": json.dumps(shares_revoked, sort_keys=True), "status": STATUS_ACTIVE,
            "restored_at": None, "restored_by": None,
        }
        cols = ", ".join(_COLUMNS)
        marks = ", ".join("?" for _ in _COLUMNS)
        with self._lock, self._connect() as conn:
            conn.execute(f"INSERT INTO trash ({cols}) VALUES ({marks})", tuple(row[c] for c in _COLUMNS))  # noqa: S608 - fixed column names
            conn.commit()
        return self._public(row)

    # A record is "available" when it is active, or when a restore claimed it
    # more than RESTORE_STALE_SECONDS ago and never finished (the claim time is
    # kept in restored_at while status is 'restoring'; a NULL one is stale too).
    _AVAILABLE = "(status=? OR (status=? AND (restored_at IS NULL OR restored_at < ?)))"

    @staticmethod
    def _stale_cutoff() -> str:
        return _iso(_now() - timedelta(seconds=RESTORE_STALE_SECONDS))

    def get_active(self, project: str, trash_id: str) -> dict | None:
        """The active (or stale-restoring) record for this project and id, or
        None. A record of another project is indistinguishable from a missing one."""
        with self._lock, self._connect() as conn:
            row = conn.execute(
                f"SELECT * FROM trash WHERE project=? AND id=? AND {self._AVAILABLE}",  # noqa: S608 - fixed text
                (project, trash_id, STATUS_ACTIVE, STATUS_RESTORING, self._stale_cutoff()),
            ).fetchone()
        return self._full(row) if row else None

    def list_active(self, project: str, limit: int, offset: int) -> list[dict]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM trash WHERE project=? AND {self._AVAILABLE} "  # noqa: S608 - fixed text
                "ORDER BY deleted_at DESC, id LIMIT ? OFFSET ?",
                (project, STATUS_ACTIVE, STATUS_RESTORING, self._stale_cutoff(), limit, offset),
            ).fetchall()
        return [self._public(self._full(r)) for r in rows]

    def claim_restore(self, project: str, trash_id: str) -> bool:
        """active (or stale restoring) -> restoring, atomically, stamping the
        claim time; False if someone else got there first."""
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                f"UPDATE trash SET status=?, restored_at=? WHERE project=? AND id=? AND {self._AVAILABLE}",  # noqa: S608
                (STATUS_RESTORING, _iso(_now()), project, trash_id, STATUS_ACTIVE, STATUS_RESTORING, self._stale_cutoff()),
            )
            conn.commit()
            return cur.rowcount == 1

    def release_restore(self, project: str, trash_id: str) -> None:
        """restoring -> active again (the move back did not happen)."""
        with self._lock, self._connect() as conn:
            conn.execute(
                "UPDATE trash SET status=?, restored_at=NULL WHERE project=? AND id=? AND status=?",
                (STATUS_ACTIVE, project, trash_id, STATUS_RESTORING),
            )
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
        """What trash_list returns: no store/trash_path internals."""
        try:
            shares = json.loads(row["shares_revoked"])
        except (TypeError, ValueError):
            shares = {}
        return {
            "trash_id": row["id"], "original_path": row["original_path"], "kind": row["kind"],
            "file_count": row["file_count"], "deleted_by": row["deleted_by"], "client_id": row["client_id"],
            "deleted_at": row["deleted_at"], "reason": row["reason"], "purge_after": row["purge_after"],
            "shares_revoked": shares,
            "status": STATUS_RESTORING_STALE if row["status"] == STATUS_RESTORING else STATUS_ACTIVE,
        }
