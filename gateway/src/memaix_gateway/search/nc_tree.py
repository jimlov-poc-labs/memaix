# SPDX-License-Identifier: AGPL-3.0-or-later
"""nc_tree / nc_sync_state -- what the Nextcloud sync knows about a project's file tree
(docs/DESIGN-SINGLE-MASTER-FILE-STORE.md 4.3, PR 6).

Two new tables in the search index database (memaix-index.db), created with CREATE TABLE IF NOT EXISTS: no existing
table is touched. All SQL is parametrised. A path is the cleaned project-relative path in NFC without a leading "/"
("" is the project root). Server names are untrusted: nothing is stored that did not pass file_store.clean_rel.
"""

from __future__ import annotations

import sqlite3
import threading
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

STATUS_OK = "ok"
STATUS_DIRTY = "dirty"  # a file whose index entry is out of date
STATUS_GONE = "gone"  # seen removed in this pass; deleted for good when the pass completes (a move may still claim it)
STATUS_BINARY = "skipped_binary"
STATUS_LARGE = "skipped_large"
STATUS_ERROR = "error"  # indexing failed repeatedly; retried when the ETag changes or on a reindex

_COLUMNS = "path, fileid, etag, is_dir, size, modified, indexed_etag, first_seen_dirty, status"


def now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


class NcTreeStore:
    """Thread-safe access to nc_tree and nc_sync_state in the search index database file."""

    def __init__(self, db_path: Path) -> None:
        self._path = db_path
        self._lock = threading.Lock()
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self._path))
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        return conn

    def _init_db(self) -> None:
        with self._lock, closing(self._connect()) as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS nc_tree (
                    project          TEXT NOT NULL,
                    path             TEXT NOT NULL,
                    fileid           TEXT,
                    etag             TEXT,
                    is_dir           INTEGER NOT NULL,
                    size             INTEGER,
                    modified         TEXT,
                    indexed_etag     TEXT,
                    first_seen_dirty TEXT,
                    status           TEXT NOT NULL,
                    PRIMARY KEY (project, path)
                )
                """
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_nc_tree_fileid ON nc_tree (project, fileid)")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS nc_sync_state (
                    project              TEXT PRIMARY KEY,
                    root_etag            TEXT,
                    last_ok              TEXT,
                    last_full            TEXT,
                    consecutive_failures INTEGER NOT NULL DEFAULT 0,
                    paused_reason        TEXT
                )
                """
            )
            conn.commit()

    # -- rows ---------------------------------------------------------------------------------

    def get(self, project: str, path: str) -> dict | None:
        with self._lock, closing(self._connect()) as conn:
            row = conn.execute(
                f"SELECT {_COLUMNS} FROM nc_tree WHERE project=? AND path=?", (project, path)  # nosec B608 -- constant column list
            ).fetchone()
        return dict(row) if row else None

    def children(self, project: str, path: str) -> dict[str, dict]:
        """The direct children of folder *path* by name (rows being removed included)."""
        prefix = path + "/" if path else ""
        with self._lock, closing(self._connect()) as conn:
            rows = conn.execute(
                f"SELECT {_COLUMNS} FROM nc_tree WHERE project=? AND path<>'' AND substr(path,1,?)=? "  # nosec B608 -- constant column list
                "AND instr(substr(path,?),'/')=0",
                (project, len(prefix), prefix, len(prefix) + 1),
            ).fetchall()
        return {r["path"][len(prefix):]: dict(r) for r in rows}

    def subtree(self, project: str, path: str) -> list[dict]:
        """*path* and everything below it."""
        with self._lock, closing(self._connect()) as conn:
            rows = conn.execute(
                f"SELECT {_COLUMNS} FROM nc_tree WHERE project=? AND (path=? OR substr(path,1,?)=?)",  # nosec B608 -- constant column list
                (project, path, len(path) + 1, path + "/"),
            ).fetchall()
        return [dict(r) for r in rows]

    def put(self, project: str, row: dict) -> None:
        """Insert or replace one row (keys as in _COLUMNS)."""
        with self._lock, closing(self._connect()) as conn:
            conn.execute(
                f"INSERT OR REPLACE INTO nc_tree (project, {_COLUMNS}) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",  # nosec B608 -- constant column list
                (
                    project, row["path"], row.get("fileid"), row.get("etag"), 1 if row["is_dir"] else 0, row.get("size"),
                    row.get("modified"), row.get("indexed_etag"), row.get("first_seen_dirty"), row["status"],
                ),
            )
            conn.commit()

    def set_status(self, project: str, path: str, status: str, **fields: object) -> None:
        """Update status and, optionally, etag / indexed_etag / first_seen_dirty of one row."""
        allowed = {"etag", "indexed_etag", "first_seen_dirty"}
        sets = ["status=?"]
        values: list[object] = [status]
        for key, value in fields.items():
            if key not in allowed:
                raise ValueError("unknown nc_tree column")
            sets.append(f"{key}=?")
            values.append(value)
        with self._lock, closing(self._connect()) as conn:
            conn.execute(
                f"UPDATE nc_tree SET {', '.join(sets)} WHERE project=? AND path=?",  # nosec B608 -- column names come from the allow-list above
                (*values, project, path),
            )
            conn.commit()

    def mark_subtree_gone(self, project: str, path: str) -> list[dict]:
        """Mark *path* and everything below it gone; the rows as they were."""
        rows = self.subtree(project, path)
        with self._lock, closing(self._connect()) as conn:
            conn.execute(
                "UPDATE nc_tree SET status=? WHERE project=? AND (path=? OR substr(path,1,?)=?)",
                (STATUS_GONE, project, path, len(path) + 1, path + "/"),
            )
            conn.commit()
        return rows

    def delete_subtree(self, project: str, path: str) -> None:
        with self._lock, closing(self._connect()) as conn:
            conn.execute(
                "DELETE FROM nc_tree WHERE project=? AND (path=? OR substr(path,1,?)=?)",
                (project, path, len(path) + 1, path + "/"),
            )
            conn.commit()

    def rename_subtree(self, project: str, old: str, new: str) -> None:
        """Move the rows of *old* (and below) to *new*; a gone row becomes ok again."""
        cut = len(old) + 1
        with self._lock, closing(self._connect()) as conn:
            conn.execute("DELETE FROM nc_tree WHERE project=? AND (path=? OR substr(path,1,?)=?)", (project, new, len(new) + 1, new + "/"))
            conn.execute(
                "UPDATE nc_tree SET path=?||substr(path,?), status=CASE WHEN status=? THEN ? ELSE status END "
                "WHERE project=? AND (path=? OR substr(path,1,?)=?)",
                (new, cut, STATUS_GONE, STATUS_OK, project, old, cut, old + "/"),
            )
            conn.commit()

    def revive_subtree(self, project: str, path: str) -> None:
        """A row seen again after it was marked gone: back to ok, and its folders are listed again (their
        content is not known to be unchanged)."""
        with self._lock, closing(self._connect()) as conn:
            conn.execute(
                "UPDATE nc_tree SET status=?, indexed_etag=CASE WHEN is_dir=1 THEN NULL ELSE indexed_etag END "
                "WHERE project=? AND status=? AND (path=? OR substr(path,1,?)=?)",
                (STATUS_OK, project, STATUS_GONE, path, len(path) + 1, path + "/"),
            )
            conn.commit()

    def find_by_fileid(self, project: str, fileid: str, not_path: str) -> dict | None:
        """The row of this file id at another path: one already marked gone first, else one not yet listed again
        (a move is seen at its new place before, or after, its old place)."""
        with self._lock, closing(self._connect()) as conn:
            row = conn.execute(
                f"SELECT {_COLUMNS} FROM nc_tree WHERE project=? AND fileid=? AND path<>? AND path<>'' "  # nosec B608 -- constant column list
                "ORDER BY status=? DESC LIMIT 1",
                (project, fileid, not_path, STATUS_GONE),
            ).fetchone()
        return dict(row) if row else None

    def gone(self, project: str) -> list[dict]:
        with self._lock, closing(self._connect()) as conn:
            rows = conn.execute(
                f"SELECT {_COLUMNS} FROM nc_tree WHERE project=? AND status=? ORDER BY path",  # nosec B608 -- constant column list
                (project, STATUS_GONE),
            ).fetchall()
        return [dict(r) for r in rows]

    def pending_dirs(self, project: str, limit: int) -> list[dict]:
        """Folders whose ETag is not yet diffed (shallowest first). Folders being removed are left out."""
        with self._lock, closing(self._connect()) as conn:
            rows = conn.execute(
                f"SELECT {_COLUMNS} FROM nc_tree WHERE project=? AND is_dir=1 AND status<>? "  # nosec B608 -- constant column list
                "AND (indexed_etag IS NULL OR indexed_etag<>etag) ORDER BY length(path), path LIMIT ?",
                (project, STATUS_GONE, limit),
            ).fetchall()
        return [dict(r) for r in rows]

    def dirty_files(self, project: str, limit: int) -> list[dict]:
        with self._lock, closing(self._connect()) as conn:
            rows = conn.execute(
                f"SELECT {_COLUMNS} FROM nc_tree WHERE project=? AND is_dir=0 AND status=? "  # nosec B608 -- constant column list
                "ORDER BY first_seen_dirty, path LIMIT ?",
                (project, STATUS_DIRTY, limit),
            ).fetchall()
        return [dict(r) for r in rows]

    def mark_all_files_dirty(self, project: str) -> int:
        """Reindex: every file is stale again (indexed_etag cleared), including ones skipped or failed before."""
        with self._lock, closing(self._connect()) as conn:
            n = conn.execute(
                "UPDATE nc_tree SET status=?, indexed_etag=NULL, first_seen_dirty=COALESCE(first_seen_dirty, ?) "
                "WHERE project=? AND is_dir=0 AND status<>?",
                (STATUS_DIRTY, now_iso(), project, STATUS_GONE),
            ).rowcount
            conn.execute(
                "UPDATE nc_tree SET indexed_etag=NULL WHERE project=? AND is_dir=1 AND status<>?", (project, STATUS_GONE)
            )
            conn.commit()
        return n

    def count(self, project: str) -> int:
        with self._lock, closing(self._connect()) as conn:
            return conn.execute("SELECT COUNT(*) FROM nc_tree WHERE project=?", (project,)).fetchone()[0]

    def file_paths(self, project: str) -> set[str]:
        """Paths of the files the index should hold (everything not gone)."""
        with self._lock, closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT path FROM nc_tree WHERE project=? AND is_dir=0 AND status<>?", (project, STATUS_GONE)
            ).fetchall()
        return {r[0] for r in rows}

    def oldest_dirty(self, project: str) -> str | None:
        with self._lock, closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT MIN(first_seen_dirty) FROM nc_tree WHERE project=? AND status=?", (project, STATUS_DIRTY)
            ).fetchone()
        return row[0]

    # -- per-project state --------------------------------------------------------------------

    def state(self, project: str) -> dict:
        with self._lock, closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT root_etag, last_ok, last_full, consecutive_failures, paused_reason FROM nc_sync_state WHERE project=?",
                (project,),
            ).fetchone()
        if row is None:
            return {"root_etag": None, "last_ok": None, "last_full": None, "consecutive_failures": 0, "paused_reason": None}
        return dict(row)

    def update_state(self, project: str, **fields: object) -> None:
        allowed = {"root_etag", "last_ok", "last_full", "consecutive_failures", "paused_reason"}
        if not fields or not set(fields) <= allowed:
            raise ValueError("unknown nc_sync_state column")
        names = list(fields)
        with self._lock, closing(self._connect()) as conn:
            conn.execute("INSERT OR IGNORE INTO nc_sync_state (project) VALUES (?)", (project,))
            conn.execute(
                f"UPDATE nc_sync_state SET {', '.join(n + '=?' for n in names)} WHERE project=?",  # nosec B608 -- column names come from the allow-list above
                (*[fields[n] for n in names], project),
            )
            conn.commit()
