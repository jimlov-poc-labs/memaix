# SPDX-License-Identifier: AGPL-3.0-or-later
"""Read paths of files_* and nc_files_* through the file store router
(docs/DESIGN-SINGLE-MASTER-FILE-STORE.md, PR 3).

`dispatch()` wraps an existing tool function. Order, on every call:

1. the ACL (collaborator): same check, same error, as the tool it wraps, BEFORE any layer is chosen;
2. the gate and the project's markers (`file_store.file_store_mode`): anything but "nextcloud" calls the
   wrapped legacy function with the original arguments, untouched (gate off = byte-for-byte as before);
3. otherwise the router picks the layer per path and a VaultStore or NcStore does the work.

`FileStoreError` reaches the client as a ValueError with its fixed text (never a URL, account name or
file content); the client's own path is added for `unavailable` and `uncertain`.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from .. import file_store
from ..file_store import FileStoreError, NcStore, VaultStore
from ..vault_fs import VaultPathError

FilesFor = Callable[[], Any]
Limiter = Callable[[str, str], None]
_PATH_SHOWN = 200
_WITH_PATH = frozenset({"unavailable", "uncertain"})


def tool_error(exc: FileStoreError, path: object = None) -> ValueError:
    """The client-facing error for a refusal: a fixed text, plus the client's own path when the
    outcome is 'unavailable' or 'uncertain' (so it knows which file to look at)."""
    if exc.code in _WITH_PATH and isinstance(path, str):
        return ValueError(f"{exc.code}: {path[:_PATH_SHOWN]!r}: {exc.message}")
    return ValueError(exc.message)


def _pick(acl, user: str, project: str, path: object, op: str, files: FilesFor, cfg: dict):
    """(store, rel) for one path: the router decides the layer, and the store asks it again."""
    r = file_store.route(acl, project, path, op=op, memaix_cfg=cfg)
    if r.layer == file_store.LAYER_NEXTCLOUD:
        return NcStore(acl, user, project, files(), memaix_cfg=lambda: cfg), r
    return VaultStore(acl, user, project, memaix_cfg=lambda: cfg), r


def list_files(acl, user: str, project: str, path: str = "/", *, files: FilesFor, cfg: dict, **_ignored) -> list[dict]:
    try:
        store, r = _pick(acl, user, project, path, "list", files, cfg)
        return [e.as_dict() for e in store.list(r.rel)]
    except (FileStoreError, VaultPathError) as exc:
        raise _as_tool_error(exc, path) from None


def read_file(acl, user: str, project: str, path: str, *, files: FilesFor, cfg: dict, **_ignored) -> str:
    try:
        store, r = _pick(acl, user, project, path, "read", files, cfg)
        return store.read_text(r.rel).text
    except (FileStoreError, VaultPathError) as exc:
        raise _as_tool_error(exc, path) from None


def stat_file(acl, user: str, project: str, path: str = "/", *, files: FilesFor, cfg: dict, **_ignored) -> dict:
    try:
        store, r = _pick(acl, user, project, path, "stat", files, cfg)
        st = store.stat(r.rel)
    except (FileStoreError, VaultPathError) as exc:
        raise _as_tool_error(exc, path) from None
    if st is None:
        return {"exists": False, "path": r.rel.strip("/")}
    return st.as_dict(r.rel.strip("/"))


def search_files(
    acl, user: str, project: str, query: str, path: str = "/", *,
    files: FilesFor, cfg: dict, limiter: Limiter | None = None, **_ignored,
) -> list[dict]:
    try:
        store, r = _pick(acl, user, project, path, "search", files, cfg)
        if store.layer == file_store.LAYER_NEXTCLOUD and limiter is not None:
            limiter(user, project)  # a Nextcloud search is one request per folder and per file
        return store.search(query, r.rel).matches
    except (FileStoreError, VaultPathError) as exc:
        raise _as_tool_error(exc, path) from None


def _as_tool_error(exc: Exception, path: object) -> ValueError:
    if isinstance(exc, FileStoreError):
        return tool_error(exc, path)
    return ValueError("invalid path")  # VaultPathError: its text may carry a resolved path


def _backend_getter(project: str, user: str, kw: dict, files_for) -> FilesFor:
    """Builds the Nextcloud backend lazily: only a path the router gives to Nextcloud needs it."""
    if "_files" in kw:  # nc_files_*: the server already built the backend
        backend = kw["_files"]
        return lambda: backend
    if files_for is None:
        raise ValueError(FileStoreError("unavailable").message)
    return lambda: files_for(project, user)


def dispatch(legacy: Callable, routed: Callable, *, files_for: Callable[[str, str], Any] | None = None,
             limiter: Limiter | None = None) -> Callable:
    """A tool function with the signature of *legacy* that serves projects in nextcloud mode
    through *routed* and everything else through *legacy*, unchanged."""

    def call(acl, user: str, project: str, *tail, **kw):
        acl.enforce(user, project, "collaborator")
        try:
            cfg = file_store.current_cfg()
            mode = file_store.file_store_mode(acl, project, cfg)
        except FileStoreError as exc:
            raise tool_error(exc) from None
        if mode != file_store.LAYER_NEXTCLOUD:
            return legacy(acl, user, project, *tail, **kw)
        files = _backend_getter(project, user, kw, files_for)
        extra = {"limiter": limiter} if limiter is not None else {}
        return routed(acl, user, project, *tail, files=files, cfg=cfg, **extra)

    return call


def stat_tool(files_for: Callable[[str, str], Any] | None = None) -> Callable:
    """files_stat. New tool, so there is no legacy behaviour to keep: with the gate off the router
    gives every path to the vault."""

    def call(acl, user: str, project: str, path: str = "/") -> dict:
        acl.enforce(user, project, "collaborator")
        try:
            cfg = file_store.current_cfg()
        except FileStoreError as exc:
            raise tool_error(exc) from None
        return stat_file(acl, user, project, path, files=_backend_getter(project, user, {}, files_for), cfg=cfg)

    return call
