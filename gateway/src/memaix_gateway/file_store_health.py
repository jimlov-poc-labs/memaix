# SPDX-License-Identifier: AGPL-3.0-or-later
"""Health probe, alarm and report for projects on the Nextcloud file store
(docs/DESIGN-SINGLE-MASTER-FILE-STORE.md 6.4 and 7.2, PR 7).

Once a minute, per ACTIVE project (server._file_health_tick re-reads the gate and the project marker first), the
monitor looks at what the sync already knows (auth pause, failures in a row): that costs no call to Nextcloud. Every
15 minutes it also probes the storage: one quota PROPFIND, a write of a random token to one fixed file in the
reserved .trash area and a read back (never a delete). All three calls go one after the other through the sync's
process-wide rate gate. While the project is paused for a refused login, or the process has stopped syncing after
three refusals, there is no call at all: Nextcloud's brute-force protection counts wrong logins. A refusal seen by
the probe pauses the project at once through the sync manager (one request, never a second).

State (when the problem began, what kind, when it was announced, the last probe, the quota) is in the table
`file_store_health` in the search index database, created with CREATE TABLE IF NOT EXISTS the first time an active
project is looked at (no table for a project that is not active, no existing table touched). A problem is announced
after five minutes (a refused login at once), repeated after six hours, and its end is announced once. The message
holds the project name, the class of the problem and the time: never a URL, an account, a path, a secret or content.

This module does not import file_store: it only looks at what is stored and at the sync manager."""

from __future__ import annotations

import logging
import secrets
import sqlite3
import threading
import time
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass, fields
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import write_breaker
from .connectors.adapters import files_webdav as dav

logger = logging.getLogger(__name__)

OK = "ok"
AUTH = "auth"  # the storage refused the login: the project is paused until someone resumes it
UNREACHABLE = "unreachable"  # no answer, a timeout or a gateway error
STORAGE = "storage"  # the storage answered with an error, or the sync keeps failing
PROBE_WRITE = "probe_write"  # what was written was not what was read back
KINDS = frozenset({AUTH, UNREACHABLE, STORAGE, PROBE_WRITE})

TICK_S = 60.0
PROBE_INTERVAL_S = 900
PROBE_RETRY_S = 60
ALERT_AFTER_S = 300
REALERT_S = 6 * 3600
ATTEMPT_SPACING_S = 300  # after an alarm that could not be sent (no channel, channel down)
DOWN_FAILURES = 3  # passes of the sync that failed in a row

SendFn = Callable[[str, str], object]  # (subject, body) -> truthy when sent, None/False when there is no channel

_WHAT = {
    AUTH: "the file store refused the login; syncing is paused until it is resumed by hand",
    UNREACHABLE: "the file store does not answer",
    STORAGE: "the file store answers with errors, or syncing keeps failing",
    PROBE_WRITE: "a test file written to the file store could not be read back",
}


@dataclass(frozen=True)
class HealthRow:
    """One row of file_store_health (all None for a project not seen before). Times are epoch seconds."""

    down_since: int | None = None
    kind: str | None = None
    alerted_at: int | None = None
    last_ok: int | None = None
    last_probe: int | None = None
    probe_ok: int | None = None
    probe_kind: str | None = None
    quota_used: int | None = None
    quota_available: int | None = None


_FIELDS = frozenset(f.name for f in fields(HealthRow))


class HealthStore:
    """Thread-safe `file_store_health` in the search index database file."""

    def __init__(self, db_path: Path) -> None:
        self._path = Path(db_path)
        self._lock = threading.Lock()
        with self._lock, closing(self._connect()) as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS file_store_health (
                    project         TEXT PRIMARY KEY,
                    down_since      INTEGER,
                    kind            TEXT,
                    alerted_at      INTEGER,
                    last_ok         INTEGER,
                    last_probe      INTEGER,
                    probe_ok        INTEGER,
                    probe_kind      TEXT,
                    quota_used      INTEGER,
                    quota_available INTEGER
                )
                """
            )
            conn.commit()

    def _connect(self) -> sqlite3.Connection:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self._path))
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        return conn

    def get(self, project: str) -> HealthRow:
        columns = ", ".join(sorted(_FIELDS))
        with self._lock, closing(self._connect()) as conn:
            row = conn.execute(f"SELECT {columns} FROM file_store_health WHERE project=?", (project,)).fetchone()  # nosec B608 -- column names come from the dataclass
        return HealthRow(**dict(row)) if row else HealthRow()

    def save(self, project: str, **fields: object) -> None:
        if not fields or not set(fields) <= _FIELDS:
            raise ValueError("unknown file_store_health column")
        names = list(fields)
        with self._lock, closing(self._connect()) as conn:
            conn.execute("INSERT OR IGNORE INTO file_store_health (project) VALUES (?)", (project,))
            conn.execute(
                f"UPDATE file_store_health SET {', '.join(n + '=?' for n in names)} WHERE project=?",  # nosec B608 -- column names come from the allow-list above
                (*[fields[n] for n in names], project),
            )
            conn.commit()


def sender_from_config(config_fn: Callable[[], dict], acl_fn: Callable[[], object]) -> SendFn | None:
    """The alarm channel of memaix.yaml: `memaix.file_store.alert_to` (an address) sent from the mailbox of
    `memaix.file_store.alert_project`, the same way as the booking watch. None unless both are set as text."""
    section = (config_fn().get("memaix") or {}).get("file_store")
    cfg = section if isinstance(section, dict) else {}
    to, project = cfg.get("alert_to"), cfg.get("alert_project")
    if not (isinstance(to, str) and to.strip() and isinstance(project, str) and project.strip()):
        return None
    from .notify.channels import EmailChannel

    channel = EmailChannel(acl_fn(), {"to": to.strip(), "project": project.strip()})

    def send(subject: str, body: str) -> bool:
        channel.send(subject, body, body)
        return True

    return send


def lazy_sender(config_fn: Callable[[], dict], acl_fn: Callable[[], object]) -> SendFn:
    """A sender that reads the configuration each time it is used (an address added later needs no restart)."""

    def send(subject: str, body: str) -> object:
        real = sender_from_config(config_fn, acl_fn)
        return real(subject, body) if real is not None else None

    return send


def _age(iso: object, now: float) -> int | None:
    """Seconds since an ISO time (None when it is missing or unreadable)."""
    if not isinstance(iso, str):
        return None
    try:
        then = datetime.fromisoformat(iso)
    except ValueError:
        return None
    if then.tzinfo is None:
        then = then.replace(tzinfo=timezone.utc)
    return max(0, int(now - then.timestamp()))


def _since(epoch: int | None, now: float) -> int | None:
    return None if epoch is None else max(0, int(now - epoch))


def _kind_of(exc: BaseException) -> str:
    """The class of a probe failure: only this word is ever stored or sent, never the error's own text."""
    if isinstance(exc, (dav.TransportError, OSError)):
        return UNREACHABLE
    return STORAGE


def _message(project: str, kind: str, down_since: int) -> tuple[str, str]:
    since = datetime.fromtimestamp(down_since, tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    return (
        f"File store problem: {project} ({kind})",
        f"Project: {project}\nProblem: {kind}\nSince: {since}\nWhat: {_WHAT.get(kind, _WHAT[STORAGE])}",
    )


class HealthMonitor:
    """The probe, the problem state and the alarm of the active projects. One instance per process."""

    def __init__(
        self, *, sync, files_for: Callable[[str], Any], store: HealthStore, send: SendFn | None,
        clock: Callable[[], float] = time.time, token: Callable[[], str] = lambda: secrets.token_hex(16),
    ) -> None:
        self._sync = sync
        self._files_for = files_for
        self._store = store
        self._send = send
        self._clock = clock
        self._token = token
        self._last_attempt: dict[str, float] = {}

    # -- one tick ---------------------------------------------------------------------------------

    def tick(self, project: str) -> str:
        """Look at one active project; returns OK or the class of the problem."""
        now = int(self._clock())
        kind = self._kind(project, now)
        self._settle(project, kind, now)
        return kind

    def _kind(self, project: str, now: int) -> str:
        view = self._sync.health_view(project)
        if view.paused_reason:
            return AUTH  # no probe, no call: a login that was refused is never tried again from here
        if view.consecutive_failures >= DOWN_FAILURES:
            return STORAGE
        return self._probe_if_due(project, now)

    def _probe_if_due(self, project: str, now: int) -> str:
        row = self._store.get(project)
        failing = row.probe_ok == 0
        last = row.last_probe
        if last is not None and now - last < (PROBE_RETRY_S if failing else PROBE_INTERVAL_S):
            return (row.probe_kind or STORAGE) if failing else OK
        return self._probe(project, now)

    def _probe(self, project: str, now: int) -> str:
        """Quota, write, read back: three requests, each behind the rate gate. Anything that goes wrong is a class,
        never the error text (it can carry the server address). A refusal of the root (401/403) or a 401 anywhere
        pauses the project; a 403 on the probe file alone is a fault of the storage, not of the login."""
        found: dict = {}
        try:
            files = self._files_for(project)
            self._sync.throttle()
            found = files.quota_info()
            kind = self._probe_file(files)
        except dav.AuthRefused:
            self._sync.report_refusal(project)  # pauses the project and counts (once) towards stopping all syncing
            kind = AUTH
        except Exception as exc:  # noqa: BLE001
            kind = _kind_of(exc)
        if kind != OK:
            logger.warning("file store health: the probe failed (%s)", kind)
        quota = {"quota_used": found.get("used"), "quota_available": found.get("available")} if found else {}
        self._store.save(project, last_probe=now, probe_ok=1 if kind == OK else 0, probe_kind=None if kind == OK else kind, **quota)
        return kind

    def _probe_file(self, files: Any) -> str:
        token = self._token()
        try:
            self._sync.throttle()
            files.probe_put(token)
            self._sync.throttle()
            back = files.probe_get()
        except dav.AuthRefused as exc:
            if exc.status == 401:
                raise
            raise dav.AdapterError("the probe file was refused") from None
        return OK if back == token else PROBE_WRITE

    # -- state and alarm ---------------------------------------------------------------------------

    def _settle(self, project: str, kind: str, now: int) -> None:
        row = self._store.get(project)
        if kind == OK:
            was_announced = row.alerted_at is not None
            self._store.save(project, down_since=None, kind=None, alerted_at=None, last_ok=now)
            self._last_attempt.pop(project, None)
            if was_announced:
                self._announce(project, f"File store recovered: {project}", f"Project: {project}\nThe file store answers again.")
            return
        down_since = row.down_since or now
        self._store.save(project, down_since=down_since, kind=kind)
        if self._alert_due(kind, down_since, row.alerted_at, now) and self._may_try(project, now):
            subject, body = _message(project, kind, down_since)
            if self._announce(project, subject, body):
                self._store.save(project, alerted_at=now)

    @staticmethod
    def _alert_due(kind: str, down_since: int, alerted_at: int | None, now: int) -> bool:
        if alerted_at is not None:
            return now - alerted_at >= REALERT_S
        return kind == AUTH or now - down_since >= ALERT_AFTER_S

    def _may_try(self, project: str, now: int) -> bool:
        """An alarm that could not be sent is tried again only after a while (not every minute)."""
        last = self._last_attempt.get(project)
        if last is not None and now - last < ATTEMPT_SPACING_S:
            return False
        self._last_attempt[project] = now
        return True

    def _announce(self, project: str, subject: str, body: str) -> bool:
        """Send one message; True only when a channel took it. No channel is a warning, a failing one too: the
        class of the error is logged, never its text (it can carry an address)."""
        if self._send is None:
            logger.warning("file store health: a problem was found but no alert channel is configured")
            return False
        try:
            return bool(self._send(subject, body))
        except Exception as exc:  # noqa: BLE001
            logger.warning("file store health: the alert could not be sent (%s)", type(exc).__name__)
            return False

    # -- the report ---------------------------------------------------------------------------------

    def report(self, project: str) -> dict:
        """The stored state of one ACTIVE project, for its owner. Makes no call to Nextcloud and holds no secret."""
        now = self._clock()
        row = self._store.get(project)
        view = self._sync.health_view(project)
        if row.down_since is not None:
            storage = "down"
        else:
            storage = "up" if row.probe_ok == 1 else "unknown"
        return {
            "active": True, "storage": storage, "kind": row.kind,
            "down_for_s": _since(row.down_since, now), "announced": row.alerted_at is not None,
            "probe": {"ok": None if row.probe_ok is None else bool(row.probe_ok), "age_s": _since(row.last_probe, now), "kind": row.probe_kind},
            "quota": {"used": row.quota_used, "available": row.quota_available},
            "sync": {
                "paused_reason": view.paused_reason, "stopped": view.stopped, "consecutive_failures": view.consecutive_failures,
                "last_ok_age_s": _age(view.last_ok, now), "backoff_s": view.backoff_s, "index_lag_s": _age(view.oldest_dirty, now),
            },
            "write_breaker": write_breaker.DEFAULT.state(project),
        }
