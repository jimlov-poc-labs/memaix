# SPDX-License-Identifier: AGPL-3.0-or-later
"""file_events -- who wrote which file, when (docs/DESIGN-SINGLE-MASTER-FILE-STORE.md, 7.1, PR 4).

One row per write through the gateway to a project on the Nextcloud file store, success or refusal
(`ok`). The table lives in its own SQLite file (MEMAIX_FILE_EVENTS_DB), created on first use with
CREATE TABLE IF NOT EXISTS: no existing table or database is touched. Never stores file content: `bytes`
is a length, `path` the client's own path, clipped. All SQL is parametrised.
"""

from __future__ import annotations

import sqlite3
import threading
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import NamedTuple

RETENTION_DAYS = 400
MAX_PATH_CHARS = 1024
MAX_FIELD_CHARS = 200
OP_WRITE = "write"
OPS = frozenset({OP_WRITE, "create", "move", "delete", "restore", "purge"})  # move/delete/restore/purge: PR 5
SOURCES = frozenset({"gateway", "human"})


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(microsecond=0)


def _iso(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _clip(value: object, limit: int) -> str | None:
    """A text for a column: control characters become '?', the length is capped, anything but a string is None."""
    if not isinstance(value, str):
        return None
    return "".join("?" if ord(c) < 32 or ord(c) == 127 else c for c in value[:limit])


@dataclass(frozen=True)
class FileEvent:
    project: str
    user: str
    tool: str
    op: str
    path: str
    ok: bool
    client_id: str = ""
    to_path: str | None = None
    bytes: int | None = None
    etag: str | None = None
    source: str = "gateway"


class FileEventStore:
    """Thread-safe file event log, one instance per database file."""

    _instances: dict[Path, FileEventStore] = {}
    _class_lock = threading.Lock()

    def __init__(self, db_path: Path) -> None:
        self._path = db_path
        self._lock = threading.Lock()
        self._init_db()
        self.purge()

    @classmethod
    def for_path(cls, db_path: Path) -> FileEventStore:
        resolved = db_path.resolve()
        with cls._class_lock:
            if resolved not in cls._instances:
                cls._instances[resolved] = cls(resolved)
            return cls._instances[resolved]

    @classmethod
    def _clear_instances(cls) -> None:
        with cls._class_lock:
            cls._instances.clear()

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
                CREATE TABLE IF NOT EXISTS file_events (
                    id        INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts        TEXT NOT NULL,
                    project   TEXT NOT NULL,
                    user      TEXT NOT NULL,
                    client_id TEXT NOT NULL DEFAULT '',
                    tool      TEXT NOT NULL,
                    op        TEXT NOT NULL,
                    path      TEXT NOT NULL,
                    to_path   TEXT,
                    bytes     INTEGER,
                    etag      TEXT,
                    source    TEXT NOT NULL DEFAULT 'gateway',
                    ok        INTEGER NOT NULL
                )
                """
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_file_events_project_ts ON file_events (project, ts)")
            conn.commit()

    def record(self, event: FileEvent) -> None:
        """Append one event. A row that does not fit the schema's vocabulary is refused (ValueError)."""
        if event.op not in OPS or event.source not in SOURCES:
            raise ValueError("unknown file event op or source")
        size = event.bytes if isinstance(event.bytes, int) and not isinstance(event.bytes, bool) and event.bytes >= 0 else None
        row = (
            _iso(_now()), _clip(event.project, MAX_FIELD_CHARS), _clip(event.user, MAX_FIELD_CHARS),
            _clip(event.client_id, MAX_FIELD_CHARS) or "", _clip(event.tool, MAX_FIELD_CHARS), event.op,
            _clip(event.path, MAX_PATH_CHARS) or "", _clip(event.to_path, MAX_PATH_CHARS), size,
            _clip(event.etag, MAX_FIELD_CHARS), event.source, 1 if event.ok else 0,
        )
        with self._lock, closing(self._connect()) as conn:
            conn.execute(
                "INSERT INTO file_events (ts, project, user, client_id, tool, op, path, to_path, bytes, etag, source, ok) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                row,
            )
            conn.commit()

    def list(self, project: str, limit: int = 100) -> list[dict]:
        """The newest events of one project, newest first (limit capped at 1000)."""
        limit = max(1, min(int(limit), 1000))
        with self._lock, closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT id, ts, project, user, client_id, tool, op, path, to_path, bytes, etag, source, ok "
                "FROM file_events WHERE project = ? ORDER BY id DESC LIMIT ?",
                (project, limit),
            ).fetchall()
        return [dict(r) for r in rows]

    def purge(self, retention_days: int = RETENTION_DAYS) -> int:
        """Delete events older than the retention (400 days); the number of rows removed. Called when the store
        opens; a background loop is not part of this PR."""
        cutoff = _iso(_now() - timedelta(days=retention_days))
        with self._lock, closing(self._connect()) as conn:
            n = conn.execute("DELETE FROM file_events WHERE ts < ?", (cutoff,)).rowcount
            conn.commit()
        return n


# --- What each write tool tells the log (tool -> fields), used by server._audited ---------------------------
# (tail, kwargs, result, ok) -> EventFields; `tail` is the tool's arguments after (acl, user, project).


class EventFields(NamedTuple):
    op: str
    path: object
    bytes: int | None


def _text_len(value: object) -> int | None:
    return len(value.encode("utf-8", "replace")) if isinstance(value, str) else None


def _arg(tail: tuple, index: int, default: object = None) -> object:
    return tail[index] if len(tail) > index else default


def _op_for(create_only: object) -> str:
    return "create" if create_only is True else OP_WRITE


def _fields_files_write(tail: tuple, kwargs: dict, result: object, ok: bool) -> EventFields:  # (path, content, protected, create_only, if_match)
    return EventFields(_op_for(_arg(tail, 3)), _arg(tail, 0), _text_len(_arg(tail, 1)))


def _fields_nc_files_write(tail: tuple, kwargs: dict, result: object, ok: bool) -> EventFields:  # (path, content, create_only, protected, if_match)
    return EventFields(_op_for(_arg(tail, 2)), _arg(tail, 0), _text_len(_arg(tail, 1)))


def _result_int(result: object, key: str, ok: bool) -> int | None:
    value = result.get(key) if ok and isinstance(result, dict) else None
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _fields_nc_files_write_binary(tail: tuple, kwargs: dict, result: object, ok: bool) -> EventFields:  # (path, b64, create_only=True, protected)
    return EventFields(_op_for(_arg(tail, 2, True)), _arg(tail, 0), _result_int(result, "size", ok))


def _fields_nc_generate_report(tail: tuple, kwargs: dict, result: object, ok: bool) -> EventFields:
    return EventFields(OP_WRITE, _arg(tail, 0), _result_int(result, "bytes", ok))


FILE_EVENT_HANDLERS = {
    "files_write": _fields_files_write,
    "nc_files_write": _fields_nc_files_write,
    "nc_files_write_binary": _fields_nc_files_write_binary,
    "nc_generate_report": _fields_nc_generate_report,
}
