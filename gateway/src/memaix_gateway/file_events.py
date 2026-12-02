# SPDX-License-Identifier: AGPL-3.0-or-later
"""file_events -- who wrote which file, when (docs/DESIGN-SINGLE-MASTER-FILE-STORE.md, 7.1, PR 4).

One row per write through the gateway to a project on the Nextcloud file store, success or refusal
(`ok`). The table lives in its own SQLite file (MEMAIX_FILE_EVENTS_DB), created on first use with
CREATE TABLE IF NOT EXISTS: no existing table or database is touched. Never stores file content: `bytes`
is a length, `path` the client's own path, clipped. All SQL is parametrised.
"""

from __future__ import annotations

import asyncio
import logging
import sqlite3
import threading
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import NamedTuple

RETENTION_DAYS = 400
MAX_PATH_CHARS = 1024
MAX_FIELD_CHARS = 200
OP_WRITE = "write"
OPS = frozenset({OP_WRITE, "create", "move", "delete", "restore", "purge", "summary"})  # summary: the sync dropped events past its cap (bytes = how many)
SOURCES = frozenset({"gateway", "human", "external"})  # external: seen by the Nextcloud sync, made outside the gateway
# Why an event has ok=0: the call was refused (denied), its outcome is unknown and must be checked by hand
# (uncertain), or it failed for another reason (failed). None for ok=1.
CAUSE_DENIED, CAUSE_UNCERTAIN, CAUSE_FAILED = "denied", "uncertain", "failed"
CAUSES = frozenset({CAUSE_DENIED, CAUSE_UNCERTAIN, CAUSE_FAILED})


def no_cause_counts() -> dict[str, int]:
    """Every cause with a count of zero."""
    return dict.fromkeys(sorted(CAUSES), 0)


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
    cause: str | None = None  # only with ok=False; one of CAUSES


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
            columns = {r["name"] for r in conn.execute("PRAGMA table_info(file_events)")}
            if "cause" not in columns:  # a database made by PR 4: add the column, keep every row
                self._add_cause_column(conn)
            conn.commit()

    @staticmethod
    def _add_cause_column(conn: sqlite3.Connection) -> None:
        """ALTER TABLE ... ADD COLUMN cause. Another process may have added it between our check and the ALTER:
        that one error is the expected outcome of the race; any other database error is raised."""
        try:
            conn.execute("ALTER TABLE file_events ADD COLUMN cause TEXT")
        except sqlite3.OperationalError as exc:
            if "duplicate column name" not in str(exc).lower():
                raise

    def record(self, event: FileEvent) -> None:
        """Append one event. A row that does not fit the schema's vocabulary is refused (ValueError)."""
        if event.op not in OPS or event.source not in SOURCES:
            raise ValueError("unknown file event op or source")
        size = event.bytes if isinstance(event.bytes, int) and not isinstance(event.bytes, bool) and event.bytes >= 0 else None
        cause = event.cause if not event.ok and event.cause in CAUSES else None
        row = (
            _iso(_now()), _clip(event.project, MAX_FIELD_CHARS), _clip(event.user, MAX_FIELD_CHARS),
            _clip(event.client_id, MAX_FIELD_CHARS) or "", _clip(event.tool, MAX_FIELD_CHARS), event.op,
            _clip(event.path, MAX_PATH_CHARS) or "", _clip(event.to_path, MAX_PATH_CHARS), size,
            _clip(event.etag, MAX_FIELD_CHARS), event.source, 1 if event.ok else 0, cause,
        )
        with self._lock, closing(self._connect()) as conn:
            conn.execute(
                "INSERT INTO file_events (ts, project, user, client_id, tool, op, path, to_path, bytes, etag, source, ok, cause) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                row,
            )
            conn.commit()

    def list(self, project: str, limit: int = 100) -> list[dict]:
        """The newest events of one project, newest first (limit capped at 1000)."""
        limit = max(1, min(int(limit), 1000))
        with self._lock, closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT id, ts, project, user, client_id, tool, op, path, to_path, bytes, etag, source, ok, cause "
                "FROM file_events WHERE project = ? ORDER BY id DESC LIMIT ?",
                (project, limit),
            ).fetchall()
        return [dict(r) for r in rows]

    def cause_counts(self, project: str, window_s: int) -> dict[str, int]:
        """How many failed events (ok=0) of one project in the last *window_s* seconds, by cause (every cause is present).
        A row without a cause (an old one) counts as failed."""
        since = _iso(_now() - timedelta(seconds=window_s))
        counts = no_cause_counts()
        with self._lock, closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT COALESCE(cause, ?) AS c, COUNT(*) FROM file_events WHERE project=? AND ok=0 AND ts>=? GROUP BY c",
                (CAUSE_FAILED, project, since),
            ).fetchall()
        for cause, n in rows:
            if cause in counts:
                counts[cause] += n
        return counts

    def has_recent_gateway(self, project: str, path: str, window_s: int) -> bool:
        """True when the gateway itself touched *path*, a folder above it or something below it within the last
        *window_s* seconds (the sync uses this to tell its own gateway's writes from changes made outside)."""
        since = _iso(_now() - timedelta(seconds=window_s))
        bare = path.strip("/")
        if not bare:
            return False
        shapes = (bare, "/" + bare)
        with self._lock, closing(self._connect()) as conn:
            for shape in shapes:
                row = conn.execute(
                    "SELECT 1 FROM file_events WHERE project=? AND source='gateway' AND (ok=1 OR cause='uncertain') AND ts>=? AND ("
                    "path=? OR to_path=? OR (path<>'' AND substr(?,1,length(path)+1)=path||'/') "
                    "OR (to_path<>'' AND substr(?,1,length(to_path)+1)=to_path||'/') "
                    "OR substr(path,1,?)=? OR substr(to_path,1,?)=?) LIMIT 1",
                    (project, since, shape, shape, shape, shape, len(shape) + 1, shape + "/", len(shape) + 1, shape + "/"),
                ).fetchone()
                if row is not None:
                    return True
        return False

    def purge(self, retention_days: int = RETENTION_DAYS) -> int:
        """Delete events older than the retention (400 days); the number of rows removed. Called when the store
        opens and by purge_loop (once a day)."""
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
    to_path: object = None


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


def _fields_move(tail: tuple, kwargs: dict, result: object, ok: bool) -> EventFields:  # (from_path, to_path, ...)
    return EventFields("move", _arg(tail, 0), None, _arg(tail, 1))


def _fields_delete(tail: tuple, kwargs: dict, result: object, ok: bool) -> EventFields:  # (path, reason, ...)
    return EventFields("delete", _arg(tail, 0), None)


def _fields_restore(tail: tuple, kwargs: dict, result: object, ok: bool) -> EventFields:  # (trash_id, to_path)
    shown = result.get("path") if ok and isinstance(result, dict) else _arg(tail, 1)
    return EventFields("restore", shown, None)  # the trash id is not a path: a failed restore without to_path logs ""


FILE_EVENT_HANDLERS = {
    "files_move": _fields_move,
    "nc_files_move": _fields_move,
    "files_delete": _fields_delete,
    "nc_files_delete": _fields_delete,
    "trash_restore": _fields_restore,
    "files_write": _fields_files_write,
    "nc_files_write": _fields_nc_files_write,
    "nc_files_write_binary": _fields_nc_files_write_binary,
    "nc_generate_report": _fields_nc_generate_report,
}


PURGE_INTERVAL_S = 24 * 3600


def purge_existing(db_path: Path) -> int:
    """Purge the retention of the database at *db_path* if it exists; a missing file is NOT created. Never raises."""
    try:
        if not db_path.exists():
            return 0
        return FileEventStore.for_path(db_path).purge()
    except Exception:  # noqa: BLE001
        logging.getLogger(__name__).warning("file events: retention purge failed")
        return 0


async def purge_loop(db_path_fn: Callable[[], Path], *, interval_s: int = PURGE_INTERVAL_S) -> None:
    """Background loop (server_http.py): once a day, delete events older than the retention. The database is only
    touched when it exists (a gateway without a project on the Nextcloud file store never makes it). A failing tick
    is logged and the next one runs; the loop ends when it is cancelled."""
    while True:
        try:
            await asyncio.to_thread(lambda: purge_existing(db_path_fn()))
        except Exception:  # noqa: BLE001
            logging.getLogger(__name__).warning("file events: retention tick failed")
        await asyncio.sleep(interval_s)
