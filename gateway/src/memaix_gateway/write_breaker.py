# SPDX-License-Identifier: AGPL-3.0-or-later
"""Write breaker for a project on the Nextcloud file store (docs/DESIGN-SINGLE-MASTER-FILE-STORE.md 6.1, PR 7).

After THRESHOLD storage failures in a row, writes to the project fail at once with the fixed error code
`write_paused` and nothing is sent, so a storage that is down is not asked again by every client. A refused login
(401/403) opens it at once and for longer: Nextcloud's brute-force protection counts wrong logins, so the gateway
must not try again and again with credentials that were just refused. After the open time exactly one trial write
goes through; its result closes the breaker or opens it again. Reads are never stopped by it.

Only failures of the storage count (transport errors, a refused login). Answers about the request itself (exists,
changed since read, not found, protected, ...) are neutral: one client's bad requests must not lock out the others.
In process memory, per project, bounded: a restart starts closed (fail-open on restart is accepted, the first
failures open it again within a few calls)."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable

from .connectors.adapters import files_webdav as dav

THRESHOLD = 5
OPEN_S = 30.0
AUTH_OPEN_S = 300.0
MAX_PROJECTS = 500

NEUTRAL, FAILURE, AUTH = "neutral", "failure", "auth"


class BreakerOpen(Exception):
    """Writes to the project are paused (fixed text: nothing about the storage)."""


def classify(exc: BaseException) -> str:
    """How a failed write counts: AUTH (a refused login), FAILURE (the storage did not answer) or NEUTRAL."""
    if isinstance(exc, dav.AuthRefused):
        return AUTH
    if isinstance(exc, dav.TransportError):  # Unreachable is a TransportError
        return FAILURE
    if isinstance(exc, (dav.AdapterError, ValueError, dav.FileExists, dav.PreconditionFailed)):
        return NEUTRAL
    return FAILURE if isinstance(exc, OSError) else NEUTRAL  # requests' errors are OSErrors


def proves_the_storage_answers(exc: BaseException) -> bool:
    """A definite answer from the server about the request (exists, 412) shows the storage is up."""
    return isinstance(exc, (dav.FileExists, dav.PreconditionFailed, dav.TargetExists))


class WriteBreaker:
    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._failures: dict[str, int] = {}
        self._open_until: dict[str, float] = {}

    def check(self, project: str) -> None:
        """Raise BreakerOpen while the project is paused. When the open time is over exactly one caller gets
        through (the trial); the others wait for its result."""
        with self._lock:
            until = self._open_until.get(project)
            if until is None:
                return
            now = self._clock()
            if now < until:
                raise BreakerOpen
            self._open_until[project] = now + OPEN_S  # the trial is out: everyone else waits for it

    def record_success(self, project: str) -> None:
        with self._lock:
            self._failures.pop(project, None)
            self._open_until.pop(project, None)

    def record_failure(self, project: str, *, auth: bool = False) -> None:
        with self._lock:
            if project not in self._failures and len(self._failures) >= MAX_PROJECTS:
                self._evict()
            count = self._failures.get(project, 0) + 1
            self._failures[project] = count
            if auth:
                self._open_until[project] = self._clock() + AUTH_OPEN_S
            elif count >= THRESHOLD:
                self._open_until[project] = self._clock() + OPEN_S

    def _evict(self) -> None:
        """Make room: drop a project that is not open (closed ones lose only a count), else the oldest."""
        victim = next((p for p in self._failures if p not in self._open_until), next(iter(self._failures)))
        self._failures.pop(victim, None)
        self._open_until.pop(victim, None)

    def settle(self, project: str, exc: BaseException | None) -> None:
        """Count the end of one write: None is a success, an exception counts as classify() says."""
        if exc is None or proves_the_storage_answers(exc):
            self.record_success(project)
            return
        kind = classify(exc)
        if kind != NEUTRAL:
            self.record_failure(project, auth=kind == AUTH)

    def state(self, project: str) -> dict:
        with self._lock:
            until = self._open_until.get(project)
            left = max(0, int(until - self._clock() + 0.999)) if until is not None else 0
            return {"open": until is not None, "failures": self._failures.get(project, 0), "retry_in_s": left}

    def tracked(self) -> int:
        with self._lock:
            return len(self._failures)

    def reset(self) -> None:
        with self._lock:
            self._failures.clear()
            self._open_until.clear()


DEFAULT = WriteBreaker()
