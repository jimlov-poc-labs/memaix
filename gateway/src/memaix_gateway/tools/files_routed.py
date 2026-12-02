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

import logging
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any

from .. import file_store
from .. import file_store_cache as cache_mod
from .. import write_breaker as wb
from ..acl import AccessDenied
from ..file_events import CAUSE_DENIED, CAUSE_FAILED, CAUSE_UNCERTAIN
from ..file_store import FileStoreError, NcStore, VaultStore
from ..vault_fs import VaultPathError
from . import files as t_files
from . import nc_files as t_nc
from . import nc_trash as nt

_log = logging.getLogger(__name__)
FilesFor = Callable[[], Any]
Limiter = Callable[[str, str], None]
_PATH_SHOWN = 200
_ROLE = "collaborator"
LAYER_NEXTCLOUD = file_store.LAYER_NEXTCLOUD
_WITH_PATH = frozenset({"unavailable", "uncertain", file_store.WRITE_PAUSED})


class WriteRefused(ValueError):
    """nc_write_guard refused the write (router, frozen project or policy). The text is fixed: no path or content."""


class ToolError(ValueError):
    """The client-facing text of a FileStoreError (a ValueError, as the tools always raised). `code` is the
    FileStoreError code, so the file event log can tell a refusal from an unclear outcome."""

    def __init__(self, text: str, code: str) -> None:
        super().__init__(text)
        self.code = code


def tool_error(exc: FileStoreError, path: object = None) -> ValueError:
    """The client-facing error for a refusal: a fixed text, plus the client's own path when the
    outcome is 'unavailable' or 'uncertain' (so it knows which file to look at)."""
    if exc.code in _WITH_PATH and isinstance(path, str):
        return ToolError(f"{exc.code}: {path[:_PATH_SHOWN]!r}: {exc.message}", exc.code)
    return ToolError(exc.message, exc.code)


def write_paused_error(path: object = None) -> ValueError:
    """The client-facing error of a write the breaker refused (fixed text, nothing was sent)."""
    return tool_error(FileStoreError(file_store.WRITE_PAUSED), path)


_DENIED_CODES = frozenset({
    "reserved", "protected", "frozen", "policy_denied", "wrong_layer", "cross_store", "invalid_path", "invalid_argument",
    "invalid_config", "legacy_trash", "not_found", file_store.WRITE_PAUSED,
})


def event_cause(exc: BaseException | None) -> str:
    """Why a file event has ok=0: 'uncertain' (the outcome is unknown, check before trying again), 'denied' (a rule
    refused the call before anything was sent) or 'failed' (anything else)."""
    if isinstance(exc, nt.UncertainOutcome) or getattr(exc, "code", None) == "uncertain":
        return CAUSE_UNCERTAIN
    if isinstance(exc, (WriteRefused, AccessDenied)) or getattr(exc, "code", None) in _DENIED_CODES:
        return CAUSE_DENIED
    return CAUSE_FAILED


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


def _write(
    acl, user: str, project: str, path: str, content: str, *, create_only: bool, protected: bool, if_match: str | None,
    files: FilesFor, cfg: dict,
) -> str:
    """The routed text write: arguments are validated, the router picks the layer (a frozen project is refused
    there), the store checks protection and size, runs the policy hook and writes once."""
    try:
        file_store.validate_write_args(create_only, protected, if_match)
        store, r = _pick(acl, user, project, path, file_store.OP_WRITE, files, cfg)
        store.write_text(r.rel, content, create_only=create_only, if_match=if_match, protected=protected)
    except (FileStoreError, VaultPathError) as exc:
        raise _as_tool_error(exc, path) from None
    return f"ok: {path}"


def write_file(
    acl, user: str, project: str, path: str, content: str, protected: bool = False, create_only: bool = False,
    if_match: str | None = None, *, files: FilesFor, cfg: dict, **_ignored,
) -> str:
    """files_write on a project in nextcloud mode."""
    return _write(acl, user, project, path, content, create_only=create_only, protected=protected, if_match=if_match, files=files, cfg=cfg)


def nc_write_file(
    acl, user: str, project: str, path: str, content: str, create_only: bool = False, protected: bool = False,
    if_match: str | None = None, *, files: FilesFor, cfg: dict, **_ignored,
) -> str:
    """nc_files_write on a project in nextcloud mode (same write, nc_*'s own argument order)."""
    return _write(acl, user, project, path, content, create_only=create_only, protected=protected, if_match=if_match, files=files, cfg=cfg)


_NEEDS_ROUTING = "create_only and if_match on files_write, and if_match on nc_files_write, need a project on the Nextcloud file store"


def legacy_write_file(acl, user: str, project: str, path: str, content: str, protected: bool = False,
                      create_only: bool = False, if_match: str | None = None):
    """files_write for a project that is NOT in nextcloud mode: exactly the old call. The two new arguments have no
    old behaviour to keep, so a non-default value is refused rather than silently ignored (fail closed)."""
    if create_only is not False or if_match is not None:
        raise ValueError(_NEEDS_ROUTING)
    return t_files.write_file(acl, user, project, path, content, protected)


def legacy_nc_write_file(acl, user: str, project: str, path: str, content: str, create_only: bool = False,
                         protected: bool = False, if_match: str | None = None, *, _files):
    """nc_files_write for a project that is NOT in nextcloud mode: exactly the old call; if_match is refused."""
    if if_match is not None:
        raise ValueError(_NEEDS_ROUTING)
    return t_nc.nc_files_write(acl, user, project, path, content, create_only, protected, _files=_files)


@contextmanager
def nc_write_guard(acl, user: str, project: str, path: object, *, size: int | None = None) -> Iterator[object]:
    """The router check, the policy hook and the cache invalidation for the Nextcloud writes that do not go
    through a store (nc_files_write_binary, nc_generate_report, the web upload). Not in nextcloud mode: does nothing
    and yields *path* untouched. Otherwise it yields the cleaned (NFC) path, which the caller must write to, so every
    write path uses the same spelling as the routed text write.
    Otherwise, BEFORE the write: the router must give the path to Nextcloud (state paths, look-alikes, reserved
    names and frozen projects are refused) and the hook must allow it. After the write, whatever happened (an
    error or an unclear outcome included), the cache entry of the path and its folders is dropped."""
    cfg = active_cfg(acl, project)
    if cfg is None:
        try:
            refuse_if_frozen_before_activation(acl, project)
        except ValueError as exc:
            raise WriteRefused(str(exc)) from None
        yield path
        return
    try:
        r = file_store.route(acl, project, path, op=file_store.OP_WRITE, memaix_cfg=cfg)
        if r.layer != file_store.LAYER_NEXTCLOUD:
            raise FileStoreError("wrong_layer")
        file_store.check_policy(file_store.PolicyContext(project, user, file_store.OP_WRITE, r.rel, None, size, None, r.layer))
        wb.DEFAULT.check(project)  # the write breaker: nothing is sent while the storage keeps failing
    except (FileStoreError, VaultPathError) as exc:
        raise WriteRefused(str(_as_tool_error(exc, path))) from None
    except wb.BreakerOpen:
        raise WriteRefused(str(tool_error(FileStoreError(file_store.WRITE_PAUSED), path))) from None
    try:
        yield r.rel
    except Exception as exc:
        wb.DEFAULT.settle(project, exc)
        raise
    else:
        wb.DEFAULT.settle(project, None)
    finally:
        cache_mod.DEFAULT_CACHE.invalidate(project, r.rel)


def guarded(legacy: Callable, size_of: Callable[[tuple], int | None] | None = None) -> Callable:
    """A Nextcloud write tool (path first) with the guard around it. With the gate off, or the project not in
    nextcloud mode, the call is the legacy call, argument for argument."""

    def call(acl, user: str, project: str, path, *tail, **kw):
        acl.enforce(user, project, _ROLE)
        size = size_of(tail) if size_of is not None else None
        with nc_write_guard(acl, user, project, path, size=size) as target:
            if active_cfg(acl, project) is not None and "_files" in kw:  # the legacy tool keeps only fixed texts: count what the adapter raises
                kw = {**kw, "_files": wb.Tap(kw["_files"], project)}
            return legacy(acl, user, project, target, *tail, **kw)

    return call


def base64_size(tail: tuple) -> int | None:
    """Upper bound of the decoded size of the base64 argument (first of *tail*), None when it is not a string."""
    data = tail[0] if tail else None
    return len(data) * 3 // 4 if isinstance(data, str) else None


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


# ------------------------------------------------------------------ move, delete, restore (PR 5)


def _nc_only(store, limiter: Limiter | None, user: str, project: str) -> None:
    if store.layer == file_store.LAYER_NEXTCLOUD and limiter is not None:
        limiter(user, project)  # a folder move or delete is one request per folder and per file


def _move(
    acl, user: str, project: str, from_path: str, to_path: str, overwrite: bool, check_references: bool, protected: bool,
    *, files: FilesFor, cfg: dict, limiter: Limiter | None, trash, client_id: str,
) -> dict:
    """Both ends go through the router: they must land in the same layer, a frozen project refuses, and a path
    the router refuses never reaches a store."""
    try:
        file_store.route_move(acl, project, from_path, to_path, memaix_cfg=cfg)
        store, _ = _pick(acl, user, project, from_path, file_store.OP_MOVE, files, cfg)
        _nc_only(store, limiter, user, project)
        if isinstance(store, NcStore):
            return store.move(
                from_path, to_path, overwrite=overwrite, check_references=check_references, protected=protected,
                trash=trash, client_id=client_id,
            )
        return store.move(from_path, to_path, overwrite=overwrite, protected=protected, trash=trash, client_id=client_id)
    except (FileStoreError, VaultPathError) as exc:
        raise _as_tool_error(exc, from_path) from None


def move_file(
    acl, user: str, project: str, from_path: str, to_path: str, overwrite: bool = False, protected: bool = False,
    *, files: FilesFor, cfg: dict, limiter: Limiter | None = None, **ctx,
) -> dict:
    """files_move on a project in nextcloud mode. `ctx` carries the optional _trash/_client_id of the caller."""
    return _move(
        acl, user, project, from_path, to_path, overwrite, False, protected,
        files=files, cfg=cfg, limiter=limiter, trash=ctx.get("_trash"), client_id=ctx.get("_client_id", ""),
    )


def nc_move_file(
    acl, user: str, project: str, from_path: str, to_path: str, overwrite: bool = False, check_references: bool = False,
    protected: bool = False, *, files: FilesFor, cfg: dict, limiter: Limiter | None = None, **ctx,
) -> dict:
    """nc_files_move on a project in nextcloud mode."""
    return _move(
        acl, user, project, from_path, to_path, overwrite, check_references, protected,
        files=files, cfg=cfg, limiter=limiter, trash=ctx.get("_trash"), client_id=ctx.get("_client_id", ""),
    )


def delete_file(
    acl, user: str, project: str, path: str, reason: str, recursive: bool = False, expected_count: int | None = None,
    protected: bool = False, *, files: FilesFor, cfg: dict, limiter: Limiter | None = None, **ctx,
) -> dict:
    """files_delete and nc_files_delete on a project in nextcloud mode: the object goes to the project's .trash."""
    try:
        store, _ = _pick(acl, user, project, path, file_store.OP_DELETE, files, cfg)
        _nc_only(store, limiter, user, project)
        return store.trash(
            path, reason, recursive=recursive, expected_count=expected_count, protected=protected,
            trash=ctx.get("_trash"), client_id=ctx.get("_client_id", ""),
        )
    except (FileStoreError, VaultPathError) as exc:
        raise _as_tool_error(exc, path) from None


def restore_entry(
    acl, user: str, project: str, trash_id: str, to_path: str | None = None, *, files: FilesFor, cfg: dict,
    limiter: Limiter | None = None, _trash=None, **_ignored,
) -> dict:
    """trash_restore on a project in nextcloud mode. An entry of the old vault trash (made before the project
    moved to Nextcloud) is refused, after the same ownership check as any restore (decision 4)."""
    if not isinstance(trash_id, str) or not nt._TRASH_ID_RE.fullmatch(trash_id):
        raise ValueError(nt._MSG_NO_SUCH_ENTRY)
    rec = _trash.get_active(project, trash_id)
    if rec is None:
        raise ValueError(nt._MSG_NO_SUCH_ENTRY)
    try:
        if rec["store"] != nt.STORE_NAME:
            nt._owned_record(acl, user, project, trash_id, _trash, rec["store"])  # only the owner or the deleter learns what it is
            raise FileStoreError("legacy_trash")
        store = NcStore(acl, user, project, files(), memaix_cfg=lambda: cfg)
        _nc_only(store, limiter, user, project)
        return store.restore(trash_id, to_path, trash=_trash)
    except (FileStoreError, VaultPathError) as exc:
        raise _as_tool_error(exc, to_path) from None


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


def _cfg_if_gate_on() -> dict | None:
    """The config when the gate is EXACTLY true, else None (= legacy path). Unreadable or broken config
    and a non-boolean gate also give None, with a warning that never carries config content: only a
    gate that is exactly true may change what an existing tool does."""
    try:
        cfg = file_store.current_cfg()
    except Exception:  # noqa: BLE001  # broken YAML, wrong top-level type, unreadable file: all mean "not on"
        _log.warning("file store: configuration unreadable, the routing gate is treated as off")
        return None
    gate = cfg.get(file_store.GATE_KEY)
    if gate is True:
        return cfg
    if gate is not None and not isinstance(gate, bool):
        _log.warning("file store: the routing gate is not a boolean, treated as off")
    return None


def refuse_if_frozen_before_activation(acl, project: str) -> None:
    """A write to a project that is NOT in nextcloud mode yet: with the gate exactly true and the project frozen
    (`file_store_freeze: true`, the migration's step 3) it is refused with the fixed `frozen` text, on every write path.
    This is what makes the freeze real while the files are still compared and copied (design 9.2 steps 3-6). Gate off:
    nothing here, ever (the flag alone changes nothing). A freeze flag that is not a boolean refuses too."""
    if _cfg_if_gate_on() is None:
        return
    try:
        frozen = file_store.is_frozen(acl, project)
    except FileStoreError as exc:
        raise tool_error(exc) from None
    if frozen:
        raise tool_error(FileStoreError("frozen"))


def gate_is_on() -> bool:
    """The routing gate is exactly true (anything else, a broken config included, is off). For the sync loop."""
    return _cfg_if_gate_on() is not None


def mode_is_nextcloud(acl, project: str, memaix_cfg: dict | None = None) -> bool:
    """The project is served by the Nextcloud file store. Raises FileStoreError on a broken gate or marker."""
    return file_store.file_store_mode(acl, project, memaix_cfg) == file_store.LAYER_NEXTCLOUD


def active_cfg(acl, project: str) -> dict | None:
    """The config when the project is served by the Nextcloud file store (gate exactly true, project active), else
    None (= the legacy path, untouched). Broken project markers fail closed with a fixed text."""
    cfg = _cfg_if_gate_on()
    if cfg is None:
        return None
    try:
        mode = file_store.file_store_mode(acl, project, cfg)
    except FileStoreError as exc:
        raise tool_error(exc) from None
    return cfg if mode == file_store.LAYER_NEXTCLOUD else None


NOT_ROUTED = ""  # routed_layer: active project, but the path goes nowhere (refused or doubtful)


def routed_layer(acl, project: str, path: object) -> tuple[str, str] | None:
    """(layer, cleaned path) the router gives *path* in a project in nextcloud mode; None when the project is not
    in that mode (the legacy rules apply); (NOT_ROUTED, "") when it is, but the path is refused or anything is in
    doubt (config unreadable): a caller must then do nothing with it."""
    try:
        cfg = active_cfg(acl, project)
    except Exception:
        return NOT_ROUTED, ""
    if cfg is None:
        return None
    try:
        r = file_store.route(acl, project, path, op=file_store.OP_WRITE, memaix_cfg=cfg)
    except Exception:
        return NOT_ROUTED, ""
    return r.layer, r.rel


def dispatch(legacy: Callable, routed: Callable, *, files_for: Callable[[str, str], Any] | None = None,
             limiter: Limiter | None = None, writes: bool = False) -> Callable:
    """A tool function with the signature of *legacy* that serves projects in nextcloud mode
    through *routed* and everything else through *legacy*, unchanged. A tool that *writes* (write, move, delete,
    restore) is refused for a frozen project that is not in nextcloud mode yet (gate on): see
    refuse_if_frozen_before_activation."""

    def call(acl, user: str, project: str, *tail, **kw):
        acl.enforce(user, project, _ROLE)
        cfg = active_cfg(acl, project)
        if cfg is None:
            if writes:
                refuse_if_frozen_before_activation(acl, project)
            return legacy(acl, user, project, *tail, **kw)
        files = _backend_getter(project, user, kw, files_for)
        extra = {"limiter": limiter} if limiter is not None else {}
        return routed(acl, user, project, *tail, files=files, cfg=cfg, **extra, **kw)

    return call


def stat_tool(files_for: Callable[[str, str], Any] | None = None) -> Callable:
    """files_stat. New tool, so there is no legacy behaviour to keep: with the gate off the router
    gives every path to the vault. Config that cannot be read fails closed with a fixed text."""

    def call(acl, user: str, project: str, path: str = "/") -> dict:
        acl.enforce(user, project, _ROLE)
        try:
            cfg = file_store.current_cfg()
        except Exception:  # noqa: BLE001  # never leak a raw YAML error
            raise tool_error(FileStoreError("invalid_config")) from None
        return stat_file(acl, user, project, path, files=_backend_getter(project, user, {}, files_for), cfg=cfg)

    return call
