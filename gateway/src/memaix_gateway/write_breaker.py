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
failures open it again within a few calls).

Two hooks tie it to the file sync (registered by server.py): while the sync is paused for a refused login
(`is_auth_paused`, also true when the process has stopped all syncing) every write is refused and NO trial goes
through (a trial would be one more wrong login every few minutes); a hook that fails counts as paused. A refused
login (401) on a write calls `on_refused`, which pauses the sync through the same path as a refusal seen by the
poller, so the pause is saved and the health alarm goes out. A 403 is not a wrong login (a folder or a lock can
refuse): it counts like any other failure of the storage."""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable

from .connectors.adapters import files_webdav as dav

logger = logging.getLogger(__name__)

THRESHOLD = 5
OPEN_S = 30.0
AUTH_OPEN_S = 300.0
MAX_PROJECTS = 500

NEUTRAL, FAILURE, AUTH = "neutral", "failure", "auth"


class BreakerOpen(Exception):
    """Writes to the project are paused (fixed text: nothing about the storage)."""


def classify(exc: BaseException) -> str:
    """How a failed write counts: AUTH (a wrong login, 401), FAILURE (a fault of the storage: no answer, a 5xx) or
    NEUTRAL. Everything about the request itself is neutral: a 403 (a file lock, a virus scanner, an ACL on that one
    path), exists, changed since read, not found, 409, 413, 423, protected."""
    if isinstance(exc, dav.AuthRefused):
        return AUTH if exc.status == 401 else NEUTRAL
    if isinstance(exc, (dav.TransportError, dav.ServerError)):  # Unreachable is a TransportError
        return FAILURE
    if isinstance(exc, (dav.AdapterError, ValueError, dav.FileExists, dav.PreconditionFailed)):
        return NEUTRAL
    return FAILURE if isinstance(exc, OSError) else NEUTRAL  # requests' errors are OSErrors


def proves_the_storage_answers(exc: BaseException) -> bool:
    """An answer from the server about the request itself (exists, 412, 403, 409, 423, ...) shows the storage is up.
    A refusal made here before anything was sent (a ValueError) shows nothing."""
    return classify(exc) == NEUTRAL and isinstance(exc, (dav.AdapterError, dav.FileExists, dav.PreconditionFailed))


class WriteBreaker:
    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._is_auth_paused: Callable[[str], bool] | None = None
        self._on_refused: Callable[[str], None] | None = None
        self._lock = threading.Lock()
        self._failures: dict[str, int] = {}
        self._open_until: dict[str, float] = {}
        self._trial: set[str] = set()  # projects whose one trial write is out

    def set_hooks(
        self, is_auth_paused: Callable[[str], bool] | None = None, on_refused: Callable[[str], None] | None = None
    ) -> None:
        self._is_auth_paused = is_auth_paused
        self._on_refused = on_refused

    def _refuse_while_auth_paused(self, project: str) -> None:
        if self._is_auth_paused is None:
            return
        try:
            paused = self._is_auth_paused(project)
        except Exception:  # noqa: BLE001
            raise BreakerOpen from None  # cannot tell: stay closed to writes
        if paused:
            raise BreakerOpen

    def peek(self, project: str) -> None:
        """Like check(), but never claims the trial: BreakerOpen while the sync is paused for a refused login or the
        breaker is still open. For code that decides whether to build a backend; the call itself must still check()."""
        self._refuse_while_auth_paused(project)
        with self._lock:
            until = self._open_until.get(project)
            if until is not None and self._clock() < until:
                raise BreakerOpen

    def check(self, project: str) -> None:
        """Raise BreakerOpen while the project is paused. When the open time is over exactly one caller gets
        through (the trial); the others wait for its result. While the sync is paused for a refused login there is
        no trial at all."""
        self._refuse_while_auth_paused(project)
        with self._lock:
            until = self._open_until.get(project)
            if until is None:
                return
            now = self._clock()
            if now < until:
                raise BreakerOpen
            self._open_until[project] = now + OPEN_S  # the trial is out: everyone else waits for it
            self._trial.add(project)

    def record_success(self, project: str) -> None:
        with self._lock:
            self._failures.pop(project, None)
            self._open_until.pop(project, None)
            self._trial.discard(project)

    def release_trial(self, project: str) -> None:
        """The trial write ended without telling anything about the storage (refused here before it was sent): the
        next caller may be the trial. A trial that failed has already opened the breaker again and is not given back."""
        with self._lock:
            if project in self._trial:
                self._trial.discard(project)
                self._open_until[project] = self._clock()

    def record_failure(self, project: str, *, auth: bool = False) -> None:
        with self._lock:
            if project not in self._failures and len(self._failures) >= MAX_PROJECTS:
                self._evict()
            self._trial.discard(project)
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
        self._trial.discard(victim)

    def settle(self, project: str, exc: BaseException | None) -> None:
        """Count the end of one write: None, or an answer about the request itself, is a success (it closes a breaker in
        trial mode); a fault of the storage counts as classify() says; a refusal made here gives the trial back."""
        if exc is None or proves_the_storage_answers(exc):
            self.record_success(project)
        elif classify(exc) == NEUTRAL:
            self.release_trial(project)
        else:
            self.note_failure(project, exc)

    def note_failure(self, project: str, exc: BaseException) -> None:
        """Count a fault of the storage (what classify() calls a failure or a wrong login); anything else is not counted.
        A wrong login of a project that is already paused is not counted again."""
        kind = classify(exc)
        if kind == NEUTRAL:
            return
        if kind == AUTH and self._already_paused(project):
            return
        self.record_failure(project, auth=kind == AUTH)
        if kind == AUTH and self._on_refused is not None:
            try:
                self._on_refused(project)
            except Exception:  # noqa: BLE001
                logger.warning("write breaker: the refused login could not be passed on to the sync")

    def _already_paused(self, project: str) -> bool:
        if self._is_auth_paused is None:
            return False
        try:
            return bool(self._is_auth_paused(project))
        except Exception:  # noqa: BLE001
            return False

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
            self._trial.clear()


DEFAULT = WriteBreaker()


def set_hooks(is_auth_paused: Callable[[str], bool] | None = None, on_refused: Callable[[str], None] | None = None) -> None:
    """Register the sync hooks on the process-wide breaker (server.py does this once)."""
    DEFAULT.set_hooks(is_auth_paused, on_refused)


class Tap:
    """A files backend that counts what the adapter raises before a tool turns it into a plain ValueError (nc_trash and
    the nc_* tools keep only fixed texts, so a refused login or a dead storage would otherwise go unseen).
    Everything else is passed through untouched; a missing method is still a missing method (hasattr works)."""

    def __init__(self, files: object, project: str) -> None:
        self._files = files
        self._project = project

    def __getattr__(self, name: str):
        attr = getattr(self._files, name)
        if not callable(attr):
            return attr
        project = self._project

        def call(*args, **kwargs):
            try:
                return attr(*args, **kwargs)
            except Exception as exc:
                DEFAULT.note_failure(project, exc)
                raise

        return call


class Guarded:
    """A files backend whose listed methods ask the breaker immediately before they run (check: BreakerOpen, nothing
    is sent) and report their outcome to it. Asking right before the call, not when the backend is built, means a
    caller that is stopped earlier (not an owner, a bad argument, a record that is not there) never claims the trial."""

    def __init__(self, files: object, project: str, methods: tuple[str, ...]) -> None:
        self._files = files
        self._project = project
        self._methods = methods

    def __getattr__(self, name: str):
        attr = getattr(self._files, name)
        if name not in self._methods or not callable(attr):
            return attr
        project = self._project

        def call(*args, **kwargs):
            DEFAULT.check(project)
            try:
                result = attr(*args, **kwargs)
            except Exception as exc:
                DEFAULT.settle(project, exc)
                raise
            DEFAULT.settle(project, None)
            return result

        return call
