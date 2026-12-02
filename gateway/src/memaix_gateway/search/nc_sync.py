# SPDX-License-Identifier: AGPL-3.0-or-later
"""Nextcloud sync: ETag tree polling that keeps the search index of a project on the Nextcloud file store
current (docs/DESIGN-SINGLE-MASTER-FILE-STORE.md 4.3, PR 6).

Per tick: one Depth:0 PROPFIND on the project root. An unchanged root ETag with nothing left to do ends the tick
(the ETag of a folder changes whenever anything below it does, verified on Nextcloud 32.0.15). A changed one makes
the poller list only the folders whose ETag differs from what it last diffed (Depth:1), compare the children with
nc_tree, and index only changed files. Nothing here runs unless the file store gate is exactly true AND the project
is active (server._nc_sync_projects): with the gate off or no active project no connection is made and no table
is created.

Safety rules, in short:
- A 401/403 pauses the project (persisted) and stops the whole tick at once; three of them stop all syncing in
  this process. Nextcloud's brute-force protection counts wrong logins, so there is never a retry on a refusal.
- All Nextcloud calls go one after the other through one process-wide rate gate (MIN_CALL_INTERVAL_S). They are
  sequential on purpose: the sequence IS the rate limit. Do not turn it into parallel calls.
- Errors other than a refusal back off exponentially (30 s -> 10 min); a missing project folder is an error,
  never an empty tree (that would wipe the index).
- Names and content from Nextcloud are untrusted data: every name goes through file_store.clean_rel, nothing from
  the server is written to a log line, and content is only indexed, never interpreted.
"""

from __future__ import annotations

import asyncio
import logging
import secrets
import threading
import time
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass, field

from .. import file_store, vault_fs
from ..connectors.adapters import files_webdav as dav
from ..tools.nc_trash import REF_TEXT_SUFFIXES
from . import nc_tree as nt
from .index import index_upsert
from .store import EmbeddingStore

logger = logging.getLogger(__name__)

SYNC_USER = "system:nc-sync"
SOURCE_FILE = "file"
SOURCE_NC_FILE = "nc_file"
POLL_INTERVAL_S = 25.0
POLL_JITTER_S = 5.0
MIN_CALL_INTERVAL_S = 0.25  # at most 4 calls a second against Nextcloud, over all projects
DIRS_PER_PASS = 200
FILES_PER_PASS = 20
REINDEX_FILES_PER_CALL = 40
PASS_SECONDS = 25.0
REINDEX_PASS_SECONDS = 12.0  # a search_reindex call is a tool call: it answers well inside the client's timeout
EMBED_PAUSE_S = 0.2  # at most 5 embedded files a second, so a first indexing never starves the gateway
MAX_FILE_BYTES = vault_fs.MAX_WRITE_BYTES
MAX_FILE_FAILURES = 3
MAX_TREE_ROWS = 200_000
MAX_DEPTH = 64
MAX_EVENTS_PER_PASS = 200
GATEWAY_WINDOW_S = 120
BACKOFF_BASE_S = 30.0
BACKOFF_MAX_S = 600.0
ALERT_AFTER_FAILURES = 6
REINDEX_COOLDOWN_S = 300.0  # a reindex from the start (cursor "") at most this often per project
AUTH_FAILURES_STOP_ALL = 3
FILES_FAILING_STOP_PASS = 3  # different files failing the same way in one pass: stop the pass
SMALL_ROOT_FILES = 5  # an empty answer for a root with more files than this is an error, not 'all deleted'
SMALL_FOLDER_CHILDREN = 20  # likewise for a folder with more children than this
PAUSED_AUTH = "auth"
CURSOR_CONTINUE = "continue"
PASS_COMPLETE, PASS_PARTIAL, PASS_IDLE = "complete", "partial", "idle"
STATE_PAUSED, STATE_FAILED = "paused", "failed"
K_FILEID, K_IS_DIR, K_MODIFIED, K_STATUS, K_INDEXED = "fileid", "is_dir", "modified", "status", "indexed_etag"

EventSink = Callable[[str, str, str | None, str | None, int | None], None]  # op, path, to_path, etag, size


REINDEX_COOLDOWN_MSG = "a reindex from the start was run a moment ago: wait a few minutes, or continue it with cursor='continue'"


class SyncError(Exception):
    """A failure of the sync that is not a refusal (fixed text only)."""


class RateGate:
    """Minimum interval between two calls to Nextcloud, shared by every project and by search_reindex."""

    def __init__(self, interval_s: float = MIN_CALL_INTERVAL_S, clock=time.monotonic, sleep=time.sleep) -> None:
        self._interval = interval_s
        self._clock = clock
        self._sleep = sleep
        self._lock = threading.Lock()
        self._next = 0.0

    def wait(self) -> None:
        with self._lock:
            now = self._clock()
            delay = self._next - now
            self._next = max(now, self._next) + self._interval
        if delay > 0:
            self._sleep(delay)


class _Throttled:
    """The three adapter calls the sync uses, each behind the rate gate."""

    def __init__(self, files, gate: RateGate) -> None:
        self._files = files
        self._gate = gate

    def stat_info(self, path: str):
        self._gate.wait()
        return self._files.stat_info(path)

    def list_dir_meta(self, path: str):
        self._gate.wait()
        return self._files.list_dir_meta(path)

    def read_text_conditional(self, path: str, max_bytes: int):
        self._gate.wait()
        return self._files.read_text_conditional(path, max_bytes, None)


@dataclass(frozen=True)
class SyncView:
    """The sync's state of one project, as the health report reads it."""

    paused_reason: str | None
    stopped: bool
    consecutive_failures: int
    last_ok: str | None  # ISO time of the last pass that went through
    backoff_s: int
    oldest_dirty: str | None  # ISO time since when the oldest file has been waiting to be indexed


@dataclass
class PassResult:
    state: str
    dirs: int = 0
    indexed: int = 0
    skipped_invalid: int = 0
    removed: int = 0
    pending_files: int = 0
    pending_dirs: int = 0

    @property
    def partial(self) -> bool:
        return self.state == PASS_PARTIAL

    def as_dict(self) -> dict:
        return {
            "state": self.state, "folders_listed": self.dirs, "files_indexed": self.indexed, "removed": self.removed,
            "skipped_invalid": self.skipped_invalid, "files_waiting": self.pending_files, "folders_waiting": self.pending_dirs,
        }


def _join(parent: str, name: str) -> str:
    return f"{parent}/{name}" if parent else name


def _ref_of(path: str) -> str:
    return unicodedata.normalize("NFC", path).strip("/")


def _is_text_name(path: str) -> bool:
    return any(path.lower().endswith(s) for s in REF_TEXT_SUFFIXES)


@dataclass
class _Budget:
    dirs: int
    files: int
    deadline: float
    clock: Callable[[], float] = time.monotonic

    def time_left(self) -> bool:
        return self.clock() < self.deadline


@dataclass
class _Deps:
    files: _Throttled
    store: EmbeddingStore
    embedder: object
    tree: nt.NcTreeStore
    sink: EventSink | None
    sleep: Callable[[float], None] = time.sleep
    file_failures: dict = field(default_factory=dict)  # (project, path) -> failures, kept by the manager between passes


class NcSyncer:
    """One pass over one project. Not thread-safe: the manager lets one pass per project run at a time."""

    def __init__(self, project: str, deps: _Deps, budget: _Budget) -> None:
        self._project = project
        self._d = deps
        self._budget = budget
        self._result = PassResult(PASS_IDLE)
        self._baseline = False  # a first full pass is no baseline yet: it announces nothing
        self._events_left = MAX_EVENTS_PER_PASS
        self._quiet: set[str] = set()  # new or moved folders: what is inside is not announced one by one
        self._rows = 0
        self._refused_files: set[str] = set()
        self._transport_files: set[str] = set()
        self._dropped_events = 0
        self._ids_seen: set[str] = set()  # a file id listed twice in one pass is never taken for a move

    # -- the pass -----------------------------------------------------------------------------

    def run(self, *, reindex: bool = False, file_limit: int | None = None) -> PassResult:
        tree, project = self._d.tree, self._project
        state = tree.state(project)
        self._baseline = state["last_full"] is not None
        root_etag = self._root_etag()
        if not reindex and state["root_etag"] == root_etag and not self._work_left():
            tree.update_state(project, last_ok=nt.now_iso(), consecutive_failures=0)
            return self._finish(PASS_IDLE)
        self._touch_root(root_etag)
        self._rows = tree.count(project)
        self._walk()
        walked = not tree.pending_dirs(project, 1)
        if walked:
            self._settle()
        self._index_dirty(self._budget.files if file_limit is None else file_limit)
        tree.update_state(project, last_ok=nt.now_iso(), consecutive_failures=0)
        return self._finish(PASS_COMPLETE if walked and not tree.dirty_files(project, 1) else PASS_PARTIAL)

    def _finish(self, state: str) -> PassResult:
        if self._dropped_events and self._d.sink is not None:  # past the cap: one summary instead of silence
            self._d.sink("summary", "", None, None, self._dropped_events)
        self._result.state = state
        self._result.pending_files = len(self._d.tree.dirty_files(self._project, 1000))
        self._result.pending_dirs = len(self._d.tree.pending_dirs(self._project, 1000))
        return self._result

    def _work_left(self) -> bool:
        tree, project = self._d.tree, self._project
        return bool(tree.pending_dirs(project, 1) or tree.dirty_files(project, 1) or tree.gone(project))

    def _root_etag(self) -> str:
        info = self._d.files.stat_info("/")
        if info is None or not info.get("etag"):
            raise SyncError("the project folder gave no ETag")  # never read a missing root as an empty tree
        return info["etag"]

    def _touch_root(self, root_etag: str) -> None:
        tree, project = self._d.tree, self._project
        row = tree.get(project, "")
        if row is None:
            tree.put(project, {"path": "", K_IS_DIR: True, "etag": root_etag, K_INDEXED: None, K_STATUS: nt.STATUS_OK})
        elif row["etag"] != root_etag:
            tree.set_status(project, "", nt.STATUS_OK, etag=root_etag)

    def _settle(self) -> None:
        """The whole diff is done: removals become final, and the root ETag is written (only now)."""
        tree, project = self._d.tree, self._project
        self._finalize_gone()
        root = tree.get(project, "")
        if root is not None and root[K_INDEXED] == root["etag"]:
            tree.update_state(project, root_etag=root["etag"])
        if tree.state(project)["last_full"] is None:
            tree.update_state(project, last_full=nt.now_iso())

    # -- walking ------------------------------------------------------------------------------

    def _walk(self) -> None:
        tree, project = self._d.tree, self._project
        seen: set[str] = set()
        while self._result.dirs < self._budget.dirs and self._budget.time_left():
            batch = [r for r in tree.pending_dirs(project, 25) if r["path"] not in seen]
            if not batch:
                return
            for row in batch:
                if self._result.dirs >= self._budget.dirs or not self._budget.time_left():
                    return
                seen.add(row["path"])
                self._walk_dir(row["path"])
                self._result.dirs += 1

    def _walk_dir(self, path: str) -> None:
        tree, project = self._d.tree, self._project
        try:
            own, entries = self._d.files.list_dir_meta(path or "/")
        except dav.NotFound:
            if path:
                self._remove(tree.get(project, path))
            return
        own_etag = own.get("etag")
        if not own_etag:
            raise SyncError("a folder gave no ETag")
        stored = tree.children(project, path)
        if not entries:
            self._check_empty(path, stored)
        seen: set[str] = set()
        for entry in entries:
            name = self._valid_name(path, entry)
            if name is None:
                continue
            seen.add(name)
            self._diff_entry(path, name, entry, stored.get(name))
        for name, row in stored.items():
            if name not in seen and row[K_STATUS] != nt.STATUS_GONE:
                self._remove(row)
        tree.set_status(project, path, nt.STATUS_OK, etag=own_etag, indexed_etag=own_etag)

    def _check_empty(self, path: str, stored: dict) -> None:
        """A valid but empty listing of a folder the tree knows to be big is a storage that is not mounted, not a
        user who deleted everything: nothing is removed, the pass fails and backs off."""
        tree, project = self._d.tree, self._project
        big = len(tree.file_paths(project)) > SMALL_ROOT_FILES if not path else len(stored) > SMALL_FOLDER_CHILDREN
        if big:
            raise SyncError("an empty listing of a folder that was not empty")

    def _valid_name(self, parent: str, entry: dict) -> str | None:
        """The NFC name of a listed child, or None (skipped: state names the router keeps for the vault are silent,
        anything unusable is counted). Server names are untrusted."""
        raw = entry.get("name")
        kind = file_store.classify_server_name(parent, raw)
        if kind != file_store.CLASS_OK:
            if kind == file_store.CLASS_UNUSABLE:
                self._result.skipped_invalid += 1
            return None
        name = unicodedata.normalize("NFC", str(raw))
        path = _join(parent, name)
        bad = (
            dav.is_trash_name(name) or not entry.get("etag") or path.count("/") >= MAX_DEPTH
            or len(path) > file_store.MAX_PATH_CHARS or entry.get("type") not in ("file", "dir")
        )
        if bad:
            self._result.skipped_invalid += 1
            return None
        return name

    # -- diffing one child --------------------------------------------------------------------

    def _diff_entry(self, parent: str, name: str, entry: dict, stored: dict | None) -> None:
        path = _join(parent, name)
        is_dir = entry["type"] == "dir"
        if stored is not None and bool(stored[K_IS_DIR]) != is_dir:
            if not stored[K_IS_DIR]:
                self._unindex(path)
            self._remove(stored)
            stored = None
        quiet = parent in self._quiet
        fileid = entry.get(K_FILEID)
        unique = bool(fileid) and fileid not in self._ids_seen
        if fileid:
            self._ids_seen.add(fileid)
        if stored is None:
            self._add(path, entry, quiet, unique)
        elif stored[K_STATUS] == nt.STATUS_GONE:
            self._d.tree.revive_subtree(self._project, path)
            self._update(path, entry, self._d.tree.get(self._project, path) or stored, quiet)
        else:
            self._update(path, entry, stored, quiet)

    def _file_status(self, path: str, entry: dict) -> str:
        if not _is_text_name(path):
            return nt.STATUS_BINARY
        size = entry.get("size")
        if isinstance(size, int) and size > MAX_FILE_BYTES:
            return nt.STATUS_LARGE
        return nt.STATUS_DIRTY

    def _row(self, path: str, entry: dict, status: str, **extra: object) -> dict:
        skipped = status in (nt.STATUS_BINARY, nt.STATUS_LARGE)
        row = {
            "path": path, K_FILEID: entry.get(K_FILEID), "etag": entry["etag"], K_IS_DIR: entry["type"] == "dir",
            "size": entry.get("size"), K_MODIFIED: entry.get(K_MODIFIED), K_STATUS: status,
            K_INDEXED: entry["etag"] if skipped else None,
            "first_seen_dirty": nt.now_iso() if status == nt.STATUS_DIRTY else None,
        }
        row.update(extra)
        return row

    def _add(self, path: str, entry: dict, quiet: bool, unique: bool) -> None:
        is_dir = entry["type"] == "dir"
        fileid = entry.get(K_FILEID)
        old = self._d.tree.find_by_fileid(self._project, str(fileid), path) if unique else None
        if old is not None and bool(old[K_IS_DIR]) == is_dir:
            self._move(old, path, entry, quiet)
            return
        if self._rows >= MAX_TREE_ROWS:
            self._result.skipped_invalid += 1
            return
        self._rows += 1
        status = nt.STATUS_OK if is_dir else self._file_status(path, entry)
        self._d.tree.put(self._project, self._row(path, entry, status))
        if is_dir:
            self._quiet.add(path)
        if not quiet:
            self._emit("create", path, None, entry["etag"], entry.get("size"))

    def _update(self, path: str, entry: dict, stored: dict, quiet: bool) -> None:
        if stored["etag"] == entry["etag"]:
            return
        if stored[K_IS_DIR]:
            self._d.tree.set_status(self._project, path, nt.STATUS_OK, etag=entry["etag"])  # indexed_etag stays: listed again
            return
        status = self._file_status(path, entry)
        if status != nt.STATUS_DIRTY:
            self._unindex(path)  # now skipped (binary or too large): the old text must not stay searchable
        self._d.tree.put(self._project, self._row(path, entry, status))
        self._d.file_failures.pop((self._project, path), None)
        if not quiet:
            self._emit("write", path, None, entry["etag"], entry.get("size"))

    def _move(self, found: dict, new_path: str, entry: dict, quiet: bool) -> None:
        """The same fileid on a new path: the rows and the index entries follow without a new embedding."""
        project, old = self._project, found["path"]
        rows = self._d.tree.subtree(project, old)
        self._d.tree.rename_subtree(project, old, new_path)
        for row in rows:
            if not row[K_IS_DIR] and row[K_INDEXED]:
                new_ref = _ref_of(new_path + row["path"][len(old):])
                self._d.store.rename_ref(project, SOURCE_FILE, _ref_of(row["path"]), new_ref)
        if entry["type"] == "dir":
            self._quiet.add(new_path)
        if not quiet:
            self._emit("move", old, new_path, entry["etag"], None)
        moved = self._d.tree.get(project, new_path)
        if moved is not None:
            self._update(new_path, entry, moved, True)

    def _remove(self, row: dict | None) -> None:
        if row is not None:
            self._d.tree.mark_subtree_gone(self._project, row["path"])

    def _finalize_gone(self) -> None:
        """Removals that no move claimed: out of the index and the tree, one event per removed top folder or file."""
        tree, project = self._d.tree, self._project
        rows = tree.gone(project)
        paths = {r["path"] for r in rows}
        for row in rows:
            if not row[K_IS_DIR]:
                self._d.store.delete(project, SOURCE_FILE, _ref_of(row["path"]))
            if row["path"].rpartition("/")[0] not in paths:
                self._emit("delete", row["path"], None, None, None)
                self._result.removed += 1
        for row in rows:
            tree.delete_subtree(project, row["path"])

    # -- indexing -----------------------------------------------------------------------------

    def _index_dirty(self, limit: int) -> None:
        for row in self._d.tree.dirty_files(self._project, limit):
            if not self._budget.time_left():
                return
            self._index_one(row)

    def _index_one(self, row: dict) -> None:
        """Index one file. A problem with THIS file (not text, too large, gone, refused, a bad answer, an indexing bug)
        only fails this file; see _read_failed for what ends the pass instead."""
        project, path = self._project, row["path"]
        try:
            data, etag = self._d.files.read_text_conditional(path, MAX_FILE_BYTES)
            text = (data or b"").decode("utf-8")
        except Exception as exc:  # noqa: BLE001
            self._read_failed(row, exc)
            return
        try:
            ref = _ref_of(path)
            index_upsert(self._d.store, self._d.embedder, project, SOURCE_FILE, ref, ref, text, updated_at=row[K_MODIFIED])
        except Exception:  # noqa: BLE001
            self._file_failed(row)
            return
        self._d.file_failures.pop((project, path), None)
        self._settle_file(row, nt.STATUS_OK, etag or row["etag"])
        self._result.indexed += 1
        if self._d.embedder is not None:
            self._d.sleep(EMBED_PAUSE_S)

    def _read_failed(self, row: dict, exc: Exception) -> None:
        """What a failed read means. File-level: gone, too large, not UTF-8, a 403 on this file (a scanner, a lock),
        a transport error on this file, any other answer about it; each is counted and the queue goes on. The pass
        ends (refusal -> pause, otherwise backoff) for a 401, for 403 on three different files, for transport errors
        on three different files, for an unreachable storage, and for anything unexpected."""
        project, path = self._project, row["path"]
        if isinstance(exc, dav.NotFound):
            self._d.store.delete(project, SOURCE_FILE, _ref_of(path))
            self._d.tree.delete_subtree(project, path)
        elif isinstance(exc, dav.FileTooLarge):
            self._settle_file(row, nt.STATUS_LARGE, row["etag"])
        elif isinstance(exc, UnicodeDecodeError):
            self._settle_file(row, nt.STATUS_BINARY, row["etag"])
        elif isinstance(exc, dav.AuthRefused):
            if exc.status != 403:
                raise exc
            self._file_failed(row, track=self._refused_files)
        elif isinstance(exc, dav.Unreachable):
            raise exc
        elif isinstance(exc, dav.TransportError):
            self._file_failed(row, track=self._transport_files)
        elif isinstance(exc, (dav.AdapterError, ValueError)):
            self._file_failed(row)
        else:
            raise exc

    def _unindex(self, path: str) -> None:
        """No index entry for this file any more: what it held is replaced or no longer indexable."""
        self._d.store.delete(self._project, SOURCE_FILE, _ref_of(path))

    def _settle_file(self, row: dict, status: str, etag: str) -> None:
        if status != nt.STATUS_OK:
            self._unindex(row["path"])
        self._d.tree.set_status(self._project, row["path"], status, etag=etag, indexed_etag=etag)

    def _file_failed(self, row: dict, *, track: set[str] | None = None) -> None:
        """One failure of one file: counted (three drop it), and the file goes to the back of the queue so it cannot
        stall the others. *track* is the set of different files that failed this way in this pass: three of them
        mean the problem is not the files (a 403 on three files = the account; transport errors = the storage)."""
        key = (self._project, row["path"])
        count = self._d.file_failures.get(key, 0) + 1
        self._d.file_failures[key] = count
        logger.warning("nc sync: indexing of one file failed (%d of %d)", count, MAX_FILE_FAILURES)
        if count >= MAX_FILE_FAILURES:
            self._unindex(row["path"])
            self._d.tree.set_status(self._project, row["path"], nt.STATUS_ERROR)
        else:
            self._d.tree.set_status(self._project, row["path"], nt.STATUS_DIRTY, first_seen_dirty=nt.now_iso())
        if track is not None:
            track.add(row["path"])
            if len(track) >= FILES_FAILING_STOP_PASS:
                if track is self._refused_files:
                    raise dav.AuthRefused("storage refused the request", 403)
                raise SyncError("transport errors on several files")

    def _emit(self, op: str, path: str, to_path: str | None, etag: str | None, size: int | None) -> None:
        if not self._baseline or self._d.sink is None:
            return
        if self._events_left <= 0:
            self._dropped_events += 1
            return
        self._events_left -= 1
        try:
            self._d.sink(op, path, to_path, etag, size)
        except Exception:  # noqa: BLE001
            logger.warning("nc sync: an external-change event could not be recorded")


# --- the manager: locks, backoff, pause, reindex ----------------------------------------------------------------


class SyncManager:
    """Process-wide owner of the sync: one pass per project at a time, one rate gate, one auth breaker."""

    def __init__(
        self, files_for: Callable[[str], object], store: EmbeddingStore, embedder_fn: Callable[[], object], tree: nt.NcTreeStore,
        sink_for: Callable[[str], EventSink | None], *, clock=time.monotonic, sleep=time.sleep,
    ) -> None:
        self._files_for = files_for
        self._store = store
        self._embedder_fn = embedder_fn
        self._tree = tree
        self._sink_for = sink_for
        self._clock = clock
        self._sleep = sleep
        self._gate = RateGate(clock=clock, sleep=sleep)
        self._locks: dict[str, threading.Lock] = {}
        self._guard = threading.Lock()
        self._next_try: dict[str, float] = {}
        self._auth_failures = 0
        self._paused_here: set[str] = set()  # pauses that could not be saved: they hold in this process anyway
        self._file_failures: dict = {}
        self._reindex_started: dict[str, float] = {}

    @property
    def tree(self) -> nt.NcTreeStore:
        return self._tree

    def _lock_for(self, project: str) -> threading.Lock:
        with self._guard:
            return self._locks.setdefault(project, threading.Lock())

    def stopped(self) -> bool:
        """Several refusals in this process: nothing is sent to Nextcloud until a restart."""
        return self._auth_failures >= AUTH_FAILURES_STOP_ALL

    def paused_reason(self, project: str) -> str | None:
        if self.stopped():
            return PAUSED_AUTH
        if project in self._paused_here:
            return PAUSED_AUTH
        return self._tree.state(project)["paused_reason"]

    def throttle(self) -> None:
        """Wait for the process-wide rate gate: every other caller of Nextcloud (the health probe) goes through it."""
        self._gate.wait()

    def report_refusal(self, project: str) -> None:
        """A caller outside the sync got 401/403: the same pause, and the same count towards stopping everything."""
        self._on_refused(project)

    def resume(self, project: str) -> None:
        """Lift an auth pause (the owner's file_store_switch resume_sync, after a login that worked). Makes no call to
        Nextcloud. Refused while all syncing is stopped (that needs a restart), and a pause that cannot be cleared in the
        database stays: the in-memory hold is only dropped after the saved one is gone."""
        if self.stopped():
            raise ValueError("all file syncing was stopped: restart the gateway")
        with self._guard:
            self._tree.update_state(project, paused_reason=None, consecutive_failures=0)
            self._paused_here.discard(project)
            self._next_try.pop(project, None)

    def reset_project_index(self, project: str) -> None:
        """Activation of a project: drop its Nextcloud index rows, mark every tracked file stale and forget the root
        ETag, so the next ticks index the whole tree again (design 4.5). Vault copies of the same files (source `file`)
        are replaced as the tree is indexed and dropped as orphans after a complete pass."""
        with self._lock_for(project):  # never in the middle of a pass
            self._reset(project)

    def health_view(self, project: str) -> SyncView:
        """What the sync knows, for the health report: reads only, never a call to Nextcloud."""
        state = self._tree.state(project)
        backoff = max(0.0, self._next_try.get(project, 0.0) - self._clock())
        return SyncView(
            self.paused_reason(project), self.stopped(), int(state["consecutive_failures"] or 0), state["last_ok"],
            int(backoff), self._tree.oldest_dirty(project),
        )

    def reindex_cooldown_left(self, project: str) -> int:
        """Seconds until search_reindex(cursor="") may start over for this project (0 = now)."""
        started = self._reindex_started.get(project)
        if started is None:
            return 0
        return max(0, int(started + REINDEX_COOLDOWN_S - self._clock() + 0.999))

    def tick(self, project: str) -> str:
        """One poll of one project: idle / partial / complete, or paused / backoff / busy / failed (no pass ran or it failed)."""
        if self.paused_reason(project):
            return STATE_PAUSED
        if self._clock() < self._next_try.get(project, 0.0):
            return "backoff"
        lock = self._lock_for(project)
        if not lock.acquire(blocking=False):
            return "busy"
        try:
            return self._guarded(project, reindex=False).state
        finally:
            lock.release()

    def _guarded(self, project: str, *, reindex: bool, file_limit: int | None = None, seconds: float = PASS_SECONDS) -> PassResult:
        """Run one pass; refusals pause, other failures back off. The result's state says which."""
        try:
            deps = _Deps(
                _Throttled(self._files_for(project), self._gate), self._store, self._embedder_fn(), self._tree,
                self._sink_for(project), self._sleep, self._file_failures,
            )
            budget = _Budget(DIRS_PER_PASS, FILES_PER_PASS, self._clock() + seconds, self._clock)
            result = NcSyncer(project, deps, budget).run(reindex=reindex, file_limit=file_limit)
        except dav.AuthRefused:
            self._on_refused(project)
            return PassResult(STATE_PAUSED)
        except Exception as exc:  # noqa: BLE001
            self._on_failure(project, exc)
            return PassResult(STATE_FAILED)
        self._next_try.pop(project, None)
        return result

    def _on_refused(self, project: str) -> None:
        """Pause the project. Counted once per pause: refusals of a project that is already paused (three requests
        racing, a write and the probe seeing the same bad login) never count towards stopping all syncing."""
        with self._guard:
            if project in self._paused_here:
                return
            counted = False
            try:
                if self._tree.state(project)["paused_reason"]:
                    return
                self._auth_failures += 1
                counted = True
                self._tree.update_state(project, paused_reason=PAUSED_AUTH)
            except Exception:  # noqa: BLE001
                if not counted:
                    self._auth_failures += 1
                self._paused_here.add(project)  # fail closed: the pause holds even if it cannot be read or written
        logger.error("nc sync: the file store refused the login; the project is paused until it is resumed by hand")

    def _on_failure(self, project: str, exc: Exception) -> None:
        """Back off. Only the class of the error is logged: its text and traceback can carry the server address."""
        failures = int(self._tree.state(project)["consecutive_failures"] or 0) + 1
        self._tree.update_state(project, consecutive_failures=failures)
        delay = min(BACKOFF_MAX_S, BACKOFF_BASE_S * 2 ** (failures - 1))
        self._next_try[project] = self._clock() + delay
        log = logger.error if failures == ALERT_AFTER_FAILURES else logger.warning
        log("nc sync: a pass failed (%d in a row, %s); next try in %d s", failures, type(exc).__name__, int(delay))

    # -- search_reindex -----------------------------------------------------------------------

    def reindex(self, project: str, cursor: str) -> dict:
        """The Nextcloud part of search_reindex for an active project. cursor "" starts (drops nc_file rows, marks every
        file stale); "continue" goes on. Returns {"nextcloud": {...}, "partial": bool, "next": str | None}."""
        if cursor not in ("", CURSOR_CONTINUE):
            raise ValueError("cursor must be empty or 'continue'")
        if self.paused_reason(project):
            raise ValueError("the file sync is paused (the file store refused the login): fix the credentials and resume it first")
        lock = self._lock_for(project)
        if not lock.acquire(blocking=False):
            return {"nextcloud": {"state": "busy"}, PASS_PARTIAL: True, "next": cursor}  # the caller's own cursor: a reset that did not run is asked for again
        try:
            if cursor == "":
                if self.reindex_cooldown_left(project):
                    raise ValueError(REINDEX_COOLDOWN_MSG)
                self._reset(project)
                self._reindex_started[project] = self._clock()  # only a reset that worked starts the cooldown
            result = self._guarded(project, reindex=True, file_limit=REINDEX_FILES_PER_CALL, seconds=REINDEX_PASS_SECONDS)
            if result.state in (STATE_PAUSED, STATE_FAILED):
                raise ValueError("the file store did not answer: nothing was lost, try again later")
            if not result.partial:
                self._drop_orphans(project)
            return {"nextcloud": result.as_dict(), PASS_PARTIAL: result.partial, "next": CURSOR_CONTINUE if result.partial else None}
        finally:
            lock.release()

    def _reset(self, project: str) -> None:
        for ref in self._store.refs(project, SOURCE_NC_FILE):
            self._store.delete(project, SOURCE_NC_FILE, ref)
        self._tree.mark_all_files_dirty(project)
        self._tree.update_state(project, root_etag=None)

    def _drop_orphans(self, project: str) -> None:
        """After a COMPLETE pass: 'file' index entries with no file in the tree (old vault copies) go."""
        live = {_ref_of(p) for p in self._tree.file_paths(project)}
        for ref in self._store.refs(project, SOURCE_FILE):
            if _ref_of(ref) not in live:
                self._store.delete(project, SOURCE_FILE, ref)


# --- the loop ----------------------------------------------------------------------------------------------------


async def sync_loop(
    projects_fn: Callable[[], list[str]], tick_fn: Callable[[str], str],
    *, interval_s: float = POLL_INTERVAL_S, jitter_s: float = POLL_JITTER_S, sleep=asyncio.sleep,
) -> None:
    """Background loop (server_http.py): every 20-30 s, tick each ACTIVE project (projects_fn re-reads the gate and the
    ACL each time and returns [] when anything is off or unreadable). Projects go one after the other, on purpose:
    the sequence is the rate limit. A tick that raises is logged; the loop only ends when it is cancelled."""
    rng = secrets.SystemRandom()
    while True:
        try:
            projects = await asyncio.to_thread(projects_fn)
            for project in projects:
                await asyncio.to_thread(tick_fn, project)  # sequential on purpose (rate limit), not asyncio.gather
        except Exception:  # noqa: BLE001
            logger.warning("nc sync: a tick failed")
        await sleep(interval_s + rng.uniform(0, jitter_s))
