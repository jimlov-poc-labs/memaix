# SPDX-License-Identifier: AGPL-3.0-or-later
"""Read-through cache for the Nextcloud file store (docs/DESIGN-SINGLE-MASTER-FILE-STORE.md 6.3).

Process-local LRU, no disk, one lock. Two kinds of entries, both per `(project, path)`:

* metadata (`stat`, `list`): valid for a short TTL (10 s); a hit is reported to the caller
  with its age so the tool can mark the entry `cached`.
* text (`read`): NO TTL. The cache keeps `(etag, text)` only so a conditional GET can answer
  304; every read is validated against the server first, so a stale text is never served.

The key is normalised (NFC, no surrounding slashes) and always includes the project, so a
variation of the path spelling cannot dodge an invalidation and one project never sees
another's entries. Case is NOT folded: Nextcloud is case-sensitive, `A/b` and `a/b` are two
files. The ACL check always happens in the caller BEFORE any lookup here.

Invalidation (a write, move or delete through the gateway) drops the path, its parent folder
and, for a folder, its listing. A generation counter makes an in-flight read that started
before an invalidation unable to put its stale result back (`gen` argument of the `put_*`).
"""

from __future__ import annotations

import threading
import time
import unicodedata
from collections import OrderedDict
from collections.abc import Callable
from typing import Any

MAX_ENTRIES = 200
MAX_BYTES = 20 * 1024 * 1024
META_TTL_S = 10.0
MAX_TEXT_ENTRY_BYTES = 2 * 1024 * 1024  # a bigger file is read through, never cached

KIND_STAT = "stat"
KIND_LIST = "list"
KIND_TEXT = "text"
_META_KINDS = (KIND_STAT, KIND_LIST)
_ENTRY_OVERHEAD = 200  # bytes counted per entry on top of its payload


def _norm(rel: str) -> str:
    return unicodedata.normalize("NFC", rel.strip("/"))


def _parent(rel: str) -> str:
    return rel.rpartition("/")[0]


class ReadCache:
    def __init__(
        self,
        *,
        max_entries: int = MAX_ENTRIES,
        max_bytes: int = MAX_BYTES,
        meta_ttl_s: float = META_TTL_S,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._max_entries = max_entries
        self._max_bytes = max_bytes
        self._ttl = meta_ttl_s
        self._clock = clock
        self._lock = threading.Lock()
        self._data: OrderedDict[tuple[str, str, str], tuple[Any, int, float]] = OrderedDict()
        self._bytes = 0
        self._gen = 0

    # -- helpers (call with the lock held) ----------------------------------------

    @staticmethod
    def _key(project: object, kind: str, rel: object) -> tuple[str, str, str] | None:
        """None (= do not cache) for anything that is not a project name and a path string."""
        if not isinstance(project, str) or not project or not isinstance(rel, str):
            return None
        return (project, kind, _norm(rel))

    def _drop(self, key: tuple[str, str, str]) -> None:
        entry = self._data.pop(key, None)
        if entry is not None:
            self._bytes -= entry[1]

    def _store(self, key: tuple[str, str, str], value: Any, size: int) -> None:
        cost = size + _ENTRY_OVERHEAD
        if cost > self._max_bytes:
            return
        self._drop(key)
        self._data[key] = (value, cost, self._clock())
        self._bytes += cost
        while self._data and (len(self._data) > self._max_entries or self._bytes > self._max_bytes):
            self._drop(next(iter(self._data)))

    # -- API -----------------------------------------------------------------------

    def generation(self) -> int:
        """Pass the value read BEFORE going to the server to put_*: an invalidation in between wins."""
        with self._lock:
            return self._gen

    def get_meta(self, project: str, kind: str, rel: str) -> tuple[Any, int] | None:
        """(value, age in whole seconds) of a still-fresh stat/list entry, else None."""
        key = self._key(project, kind, rel) if kind in _META_KINDS else None
        if key is None:
            return None
        with self._lock:
            entry = self._data.get(key)
            if entry is None:
                return None
            value, _cost, stored = entry
            age = self._clock() - stored
            if age < 0 or age >= self._ttl:
                self._drop(key)
                return None
            self._data.move_to_end(key)
            return value, int(age)

    def put_meta(self, project: str, kind: str, rel: str, value: Any, size: int, gen: int) -> None:
        key = self._key(project, kind, rel) if kind in _META_KINDS else None
        if key is None:
            return
        with self._lock:
            if gen == self._gen:
                self._store(key, value, size)

    def get_text(self, project: str, rel: str) -> tuple[str, str] | None:
        """(etag, text) the server last confirmed; the caller MUST revalidate it."""
        key = self._key(project, KIND_TEXT, rel)
        if key is None:
            return None
        with self._lock:
            entry = self._data.get(key)
            if entry is None:
                return None
            self._data.move_to_end(key)
            return entry[0]

    def put_text(self, project: str, rel: str, etag: str | None, text: str, gen: int) -> None:
        key = self._key(project, KIND_TEXT, rel)
        if key is None or not etag:  # no validator, nothing to revalidate with: do not keep it
            return
        size = len(text.encode("utf-8"))
        if size > MAX_TEXT_ENTRY_BYTES:
            return
        with self._lock:
            if gen == self._gen:
                self._store(key, (etag, text), size)

    def invalidate(self, project: str, rel: str) -> None:
        """A path changed: forget it, its listing (if a folder), and its parent's stat and listing."""
        if not isinstance(project, str) or not isinstance(rel, str):
            return
        norm = _norm(rel)
        parent = _parent(norm)
        with self._lock:
            self._gen += 1
            for kind in (KIND_STAT, KIND_LIST, KIND_TEXT):
                self._drop((project, kind, norm))
            for kind in _META_KINDS:
                self._drop((project, kind, parent))
            if parent:  # every folder above gets a new ETag when a child changes
                self._drop_ancestors(project, parent)

    def _drop_ancestors(self, project: str, rel: str) -> None:
        while rel:
            rel = _parent(rel)
            for kind in _META_KINDS:
                self._drop((project, kind, rel))

    def invalidate_tree(self, project: str, rel: str) -> None:
        """A folder (or file) moved, was deleted or restored: forget the path itself, everything below it,
        and what invalidate() forgets (the parent and the folders above)."""
        if not isinstance(project, str) or not isinstance(rel, str):
            return
        norm = _norm(rel)
        below = norm + "/"
        self.invalidate(project, rel)
        with self._lock:
            for key in [k for k in self._data if k[0] == project and (k[2] == norm or k[2].startswith(below))]:
                self._drop(key)

    def invalidate_project(self, project: str) -> None:
        with self._lock:
            self._gen += 1
            for key in [k for k in self._data if k[0] == project]:
                self._drop(key)

    def clear(self) -> None:
        with self._lock:
            self._gen += 1
            self._data.clear()
            self._bytes = 0

    def __len__(self) -> int:
        with self._lock:
            return len(self._data)


DEFAULT_CACHE = ReadCache()
