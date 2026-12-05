# SPDX-License-Identifier: AGPL-3.0-or-later
"""FileStore, router and gate for the single master file store
(docs/DESIGN-SINGLE-MASTER-FILE-STORE.md, PR 2).

Nothing in here is wired into a tool yet: with the gate `file_store_routing` off
(the default) no existing tool changes by a single byte. This module only adds

* `route()` / `route_move()`: the ONE function that picks the layer (vault or
  Nextcloud) per project and per path. Everything unclear is refused.
* `file_store_mode()`: gate AND `single_file_store` AND `file_store_active` AND a
  `files` resource, else "vault". Broken gate or marker (not a YAML boolean)
  raises `FileStoreError("invalid_config")`: fail closed, nothing is written.
* `VaultStore` / `NcStore`: thin wrappers behind one interface. Each of them asks
  the router again on every operation and refuses to act on a path the router
  gives to the other layer, so a store can never write to the wrong layer even if
  a caller picked the wrong one (or the mode changed mid-call).

Not yet in the interface (later PRs, 5 and onwards): move, trash, restore. Etag
and If-Match are declared but fail closed with `unsupported` until the adapter
carries them (PR 1 / PR 4).
"""

from __future__ import annotations

import logging
import threading
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Protocol

from . import config, vault_fs
from . import file_store_cache as cache_mod
from . import write_breaker as wb
from .acl import AccessDenied, Acl
from .connectors.adapters import files_webdav as dav
from .tools import files as t_files
from .tools import nc_files as t_nc
from .tools import nc_trash as nt
from .tools import vault_trash as t_vault_trash
from .tools.nc_trash import PROTECTED_OVERWRITE_MSG
from .web.api.upload_content import check_text_write

LAYER_NEXTCLOUD = "nextcloud"
LAYER_VAULT = "vault"
_log = logging.getLogger(__name__)
GATE_KEY = "file_store_routing"
ACTIVE_KEY = "file_store_active"
FREEZE_KEY = "file_store_freeze"
KEY_CACHED = "cached"
KEY_AGE = "age_s"

MAX_PATH_CHARS = 1024
MAX_WRITE_BYTES = vault_fs.MAX_WRITE_BYTES
MAX_READ_BYTES = 5 * 1024 * 1024

READ_OPS = frozenset({"list", "stat", "read", "search"})
ROOT_OPS = frozenset({"list", "stat", "search"})  # ops that may address the project root
OP_WRITE = "write"
OP_MOVE, OP_DELETE, OP_RESTORE = "move", "delete", "restore"
_PROTECTED, _NOT_TEXT, _INVALID_ARG = "protected", "not_text", "invalid_argument"  # error codes used in several places
WRITE_PAUSED = "write_paused"  # the write breaker is open (write_breaker.py): fixed code, nothing was sent
WRITE_OPS = frozenset({OP_WRITE, OP_MOVE, OP_DELETE, OP_RESTORE})

# Fixed texts only: never a path, URL, account name or file content.
_MESSAGES = {
    "invalid_config": "file store configuration is invalid",
    "invalid_path": "invalid path",
    "reserved": "reserved path",
    "not_found": "not found",
    "exists": "already exists",
    _PROTECTED: PROTECTED_OVERWRITE_MSG,
    "conflict": "cannot write: a parent folder is missing or a file is in the way",
    "too_large": "too large",
    _NOT_TEXT: "not a UTF-8 text file: use nc_files_read_binary",
    "unavailable": "file storage unavailable",
    WRITE_PAUSED: "writes are paused after repeated storage failures: nothing was sent, try again in a minute",
    "uncertain": "outcome unknown: check the file before retrying",
    "frozen": "this project's files are frozen for maintenance",
    "unsupported": "not supported by this file store",
    "stale": "the file changed since you read it: read it again (files_stat) before writing",
    _INVALID_ARG: (
        "invalid argument: create_only and protected must be true or false, "
        "if_match an ETag from files_stat or files_list (not combined with create_only)"
    ),
    "policy_denied": "the file policy refuses this write",
    "wrong_layer": "path belongs to the other file layer",
    "cross_store": "moved across stores is not supported",
    "legacy_trash": (
        "this entry is in the old vault trash, from before the project moved to Nextcloud: "
        "it cannot be restored here; ask an admin"
    ),
    "search_too_large": "too_large: narrow the path",
    "invalid_query": f"query must be 1-{dav.MAX_QUERY_CHARS} characters",
}


class FileStoreError(Exception):
    """A refusal or failure with a fixed `message` (see _MESSAGES) and a `code`."""

    def __init__(self, code: str) -> None:
        self.code = code if code in _MESSAGES else "unavailable"
        self.message = _MESSAGES[self.code]
        super().__init__(self.message)


# --- Config: gate, marker, freeze ------------------------------------------------


def _strict_bool(value: object, *, default: bool = False) -> bool:
    """None means unset (default); a real bool is itself; anything else
    ("true", 1, [], ...) fails closed instead of silently meaning on or off."""
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    raise FileStoreError("invalid_config")


def _memaix_cfg(memaix_cfg: dict | None) -> dict:
    cfg = config.load()["memaix"] if memaix_cfg is None else memaix_cfg
    if not isinstance(cfg, dict):
        raise FileStoreError("invalid_config")
    return cfg


def current_cfg() -> dict:
    """The `memaix` section of memaix.yaml as the router reads it (read once per tool call)."""
    return _memaix_cfg(None)


def gate_on(memaix_cfg: dict | None = None) -> bool:
    """The global gate `file_store_routing` in memaix.yaml (default off)."""
    return _strict_bool(_memaix_cfg(memaix_cfg).get(GATE_KEY))


def file_store_mode(acl: Acl, project: str, memaix_cfg: dict | None = None) -> str:
    """"nextcloud" only when the gate is on AND the project has a `files` resource
    AND `single_file_store: true` AND `file_store_active: true` (real booleans).
    Everything else is "vault" (today's behaviour). A non-boolean gate or marker
    raises FileStoreError("invalid_config")."""
    if not gate_on(memaix_cfg):
        return LAYER_VAULT
    if not acl.resource(project, "files"):
        return LAYER_VAULT
    active = _strict_bool(acl.resource(project, ACTIVE_KEY))
    try:
        single = t_files.single_file_store(acl, project)
    except ValueError:
        raise FileStoreError("invalid_config") from None
    return LAYER_NEXTCLOUD if (active and single) else LAYER_VAULT


def is_frozen(acl: Acl, project: str) -> bool:
    """`file_store_freeze: true` on the project (strict boolean; garbage raises)."""
    return _strict_bool(acl.resource(project, FREEZE_KEY))


def validate_config(acl: Acl, memaix_cfg: dict | None = None) -> list[str]:
    """Human-readable problems with the gate and the per-project markers (for
    doctor/startup checks). Empty list = fine. Never raises."""
    problems: list[str] = []
    try:
        cfg = _memaix_cfg(memaix_cfg)
        _strict_bool(cfg.get(GATE_KEY))
    except FileStoreError:
        problems.append(f"memaix.yaml: {GATE_KEY} must be true or false (a YAML boolean)")
    for name in sorted(acl.projects):
        for key in (ACTIVE_KEY, FREEZE_KEY, "single_file_store"):
            try:
                _strict_bool(acl.resource(name, key))
            except FileStoreError:
                problems.append(f"acl.yaml: project {name!r}: {key} must be true or false (a YAML boolean)")
        if acl.resource(name, ACTIVE_KEY) is True and acl.resource(name, "single_file_store") is not True:
            problems.append(f"acl.yaml: project {name!r}: {ACTIVE_KEY} needs single_file_store: true (it stays in vault mode)")
        if acl.resource(name, ACTIVE_KEY) is True and not acl.resource(name, "files"):
            problems.append(f"acl.yaml: project {name!r}: {ACTIVE_KEY} needs a files resource (it stays in vault mode)")
    return problems


# --- Path cleaning and the router ------------------------------------------------


def clean_rel(path: object, *, allow_root: bool = False) -> tuple[str, ...]:
    """Components of a project-relative path (leading/trailing "/" ignored). One
    implementation for both layers: refuses non-strings, over-long paths, NUL,
    backslash and control characters, and empty, "." or ".." segments."""
    if not isinstance(path, str) or len(path) > MAX_PATH_CHARS:
        raise FileStoreError("invalid_path")
    if "\\" in path or any(ord(c) < 32 or ord(c) == 127 for c in path):
        raise FileStoreError("invalid_path")
    stripped = path.strip("/")
    if not stripped:
        if allow_root:
            return ()
        raise FileStoreError("invalid_path")
    parts = tuple(unicodedata.normalize("NFC", p) for p in stripped.split("/"))
    if any(p in ("", ".", "..") for p in parts):
        raise FileStoreError("invalid_path")
    return parts


@dataclass(frozen=True)
class Route:
    layer: str  # "vault" | "nextcloud"
    rel: str  # vault mode: the path as given; nextcloud mode: cleaned "a/b" ("" = project root)
    reason: str


def _layer_for(parts: tuple[str, ...], op: str) -> tuple[str, str]:
    """(layer, reason) for a cleaned path in nextcloud mode. Raises FileStoreError for the
    paths that go nowhere: reserved names and look-alikes of owner-managed state."""
    if not parts:
        return LAYER_NEXTCLOUD, "root"
    if t_files._is_exact_state(parts) or vault_fs.is_profile(parts):
        return LAYER_VAULT, "state"
    if len(parts) == 1 and parts[0] in t_files._STATE_DIRS and op in READ_OPS:
        return LAYER_VAULT, "state_dir"
    # Look-alikes (Memory/x, MEMORY~1, folded forms): over-blocked, never sent to Nextcloud.
    if vault_fs.is_owner_write_only(parts):
        raise FileStoreError("reserved")
    if vault_fs.is_reserved_root(parts[0]) or any(vault_fs.is_trash_name(p) for p in parts):
        raise FileStoreError("reserved")
    return LAYER_NEXTCLOUD, "user"


def nextcloud_owns(path: object) -> bool:
    """True when, in nextcloud mode, the router gives this project-relative path to Nextcloud as a user file; False
    for state, profiles, reserved names, look-alikes and anything that is not a clean path. For the migration tools:
    a path that is not clearly a user file is never copied in either direction."""
    try:
        return _layer_for(clean_rel(path), "read")[0] == LAYER_NEXTCLOUD
    except FileStoreError:
        return False


def route(acl: Acl, project: str, path: object, *, op: str, memaix_cfg: dict | None = None) -> Route:
    """The only layer picker. Gate off (or project not active): the vault, exactly as
    before. Otherwise: exact state -> vault, look-alikes and reserved names -> refused,
    everything else -> Nextcloud. Frozen projects refuse every write op (when the gate is on)."""
    if op not in READ_OPS and op not in WRITE_OPS:
        raise FileStoreError("invalid_path")
    if not isinstance(project, str) or project not in acl.projects:
        raise FileStoreError("not_found")  # ownership: only a project that exists in acl.yaml
    if not isinstance(path, str):
        raise FileStoreError("invalid_path")
    memaix_cfg = _memaix_cfg(memaix_cfg)  # read the config once per call
    if not gate_on(memaix_cfg):
        return Route(LAYER_VAULT, path, "gate_off")
    mode = file_store_mode(acl, project, memaix_cfg)
    if op in WRITE_OPS and is_frozen(acl, project):
        raise FileStoreError("frozen")
    if mode == LAYER_VAULT:
        return Route(LAYER_VAULT, path, "vault_mode")
    parts = clean_rel(path, allow_root=op in ROOT_OPS)
    layer, reason = _layer_for(parts, op)
    return Route(layer, "/".join(parts), reason)


def route_move(acl: Acl, project: str, src: object, dst: object, *, memaix_cfg: dict | None = None) -> tuple[Route, Route]:
    """Route both ends of a move; they must land in the same layer."""
    a = route(acl, project, src, op=OP_MOVE, memaix_cfg=memaix_cfg)
    b = route(acl, project, dst, op=OP_MOVE, memaix_cfg=memaix_cfg)
    if a.layer != b.layer:
        raise FileStoreError("cross_store")
    return a, b


# --- Interface and results -------------------------------------------------------


def _meta_fields(out: dict, etag: str | None, modified: str | None, age_s: int | None) -> dict:
    """The additive, optional fields of a listing entry or a stat answer."""
    if etag is not None:
        out["etag"] = etag
    if modified is not None:
        out["modified"] = modified
    if age_s is not None:
        out[KEY_CACHED] = True
        out[KEY_AGE] = age_s
    return out


@dataclass(frozen=True)
class Entry:
    name: str
    type: str  # "file" | "dir"
    size: int | None
    etag: str | None = None
    modified: str | None = None
    age_s: int | None = None  # set only when the entry came from the read cache

    def as_dict(self) -> dict:
        return _meta_fields(
            {"name": self.name, "type": self.type, "size": self.size}, self.etag, self.modified, self.age_s
        )


@dataclass(frozen=True)
class Stat:
    type: str
    size: int | None
    etag: str | None = None
    modified: str | None = None
    age_s: int | None = None  # set only when the answer came from the read cache

    def as_dict(self, path: str) -> dict:
        return _meta_fields(
            {"exists": True, "path": path, "type": self.type, "size": self.size}, self.etag, self.modified, self.age_s
        )


@dataclass(frozen=True)
class ReadResult:
    text: str
    etag: str | None = None


@dataclass(frozen=True)
class WriteResult:
    path: str
    etag: str | None = None


@dataclass(frozen=True)
class SearchResult:
    matches: list[dict]
    partial: bool = False


class FileStore(Protocol):
    layer: str

    def list(self, rel: str) -> list[Entry]: ...
    def stat(self, rel: str) -> Stat | None: ...
    def read_text(self, rel: str, *, max_bytes: int = MAX_READ_BYTES) -> ReadResult: ...
    def write_text(
        self, rel: str, text: str, *, create_only: bool = False, if_match: str | None = None, protected: bool = False
    ) -> WriteResult: ...
    def search(self, query: str, rel: str = "") -> SearchResult: ...


# --- Policy hook (design 10.4): runs on every write, after route and protection, before the write ----


@dataclass(frozen=True)
class PolicyContext:
    project: str
    user: str
    op: str  # "write", "move" (rel = source, to_rel = target), "delete" or "restore" (rel = where it comes back)
    rel: str
    to_rel: str | None
    size: int | None  # UTF-8 bytes of what is written, None when not known beforehand
    is_new: bool | None  # True when the write is create-only, None when not known (no extra request is made)
    layer: str


@dataclass(frozen=True)
class PolicyVerdict:
    action: str  # "allow" | "warn" | "deny"
    message: str = ""


PolicyHook = Callable[[PolicyContext], PolicyVerdict]
_POLICY_HOOKS: list[PolicyHook] = []  # the standard list is empty: no-op
_VERDICTS = frozenset({"allow", "warn", "deny"})
_WARN_SHOWN = 200


def register_policy_hook(hook: PolicyHook) -> None:
    _POLICY_HOOKS.append(hook)


def clear_policy_hooks() -> None:
    _POLICY_HOOKS.clear()


def _verdict_of(hook: PolicyHook, ctx: PolicyContext) -> PolicyVerdict:
    """The hook's verdict; a hook that raises, or answers anything but a PolicyVerdict, denies (fail closed)."""
    try:
        verdict = hook(ctx)
    except Exception:  # a broken policy must never let a write through
        _log.warning("file store: a policy hook failed, the write is refused")
        return PolicyVerdict("deny")
    if not isinstance(verdict, PolicyVerdict) or verdict.action not in _VERDICTS:
        _log.warning("file store: a policy hook gave an invalid verdict, the write is refused")
        return PolicyVerdict("deny")
    return verdict


def check_policy(ctx: PolicyContext) -> None:
    """Raise FileStoreError("policy_denied") when any hook denies. A warning is only logged: the tool's
    return value is never changed by it. With no hook registered this does nothing."""
    for hook in tuple(_POLICY_HOOKS):
        verdict = _verdict_of(hook, ctx)
        if verdict.action == "deny":
            raise FileStoreError("policy_denied")
        if verdict.action == "warn":
            _log.warning("file store policy warning (%s): %r", ctx.op, str(verdict.message)[:_WARN_SHOWN])


def validate_write_args(create_only: object, protected: object, if_match: object) -> None:
    """Fail closed on a write argument that is not what it should be. An If-Match that is not a clean ETag is
    refused here, never dropped: that would turn a guarded write into an unconditional overwrite."""
    if not isinstance(create_only, bool) or not isinstance(protected, bool):
        raise FileStoreError(_INVALID_ARG)
    if if_match is None:
        return
    if create_only or not isinstance(if_match, str) or dav.clean_if_match(if_match) is None:
        raise FileStoreError(_INVALID_ARG)


class _Base:
    layer = ""

    def __init__(self, acl: Acl, user_id: str, project: str, memaix_cfg: Callable[[], dict] | None = None) -> None:
        self._acl = acl
        self._user = user_id
        self._project = project
        self._cfg = memaix_cfg

    def _route(self, rel: str, op: str) -> str:
        """Ask the router again; act only on a path it gives to THIS layer."""
        cfg = self._cfg() if self._cfg is not None else None
        r = route(self._acl, self._project, rel, op=op, memaix_cfg=cfg)
        if r.layer != self.layer:
            raise FileStoreError("wrong_layer")
        return r.rel

    def _enforce(self) -> None:
        self._acl.enforce(self._user, self._project, "collaborator")

    def _policy(self, rel: str, size: int | None, create_only: bool) -> None:
        check_policy(PolicyContext(self._project, self._user, OP_WRITE, rel, None, size, True if create_only else None, self.layer))

    def _policy_op(self, op: str, rel: str, to_rel: str | None = None) -> None:
        check_policy(PolicyContext(self._project, self._user, op, rel, to_rel, None, None, self.layer))


def _text_size(text: object) -> int:
    """UTF-8 size of a text to write, checked BEFORE any backend call; anything but text, or too much, is refused."""
    if not isinstance(text, str):
        raise FileStoreError(_INVALID_ARG)
    try:
        size = len(text.encode("utf-8"))
    except UnicodeEncodeError:
        raise FileStoreError(_NOT_TEXT) from None
    if size > MAX_WRITE_BYTES:
        raise FileStoreError("too_large")
    return size


def _no_etag(if_match: str | None) -> None:
    if if_match is not None:  # neither layer can honour it yet: refuse rather than ignore a precondition
        raise FileStoreError("unsupported")


_PROJECT_LOCKS: dict[str, threading.Lock] = {}
_PROJECT_LOCKS_GUARD = threading.Lock()


def project_lock(project: str) -> threading.Lock:
    """One in-process lock per project for the multi-step Nextcloud sequences we make ourselves (move with
    overwrite, delete, restore; design 5.4). Taken only on the routed path. The gateway is one process, as for
    vault_lock; a person editing in Nextcloud is covered by Overwrite: F and 412 instead."""
    with _PROJECT_LOCKS_GUARD:
        return _PROJECT_LOCKS.setdefault(project, threading.Lock())


class VaultStore(_Base):
    """Thin wrapper around tools/files.py (no logic change)."""

    layer = LAYER_VAULT

    def list(self, rel: str) -> list[Entry]:
        self._enforce()
        path = self._route(rel, "list")
        try:
            rows = t_files.list_files(self._acl, self._user, self._project, path or "/")
        except vault_fs.VaultPathError:
            raise FileStoreError("invalid_path") from None
        return [Entry(r["name"], r["type"], r["size"]) for r in rows]

    def stat(self, rel: str) -> Stat | None:
        self._enforce()
        path = self._route(rel, "stat")
        try:
            target = t_files._safe(t_files._vault(self._acl, self._project), path)
        except ValueError:
            raise FileStoreError("invalid_path") from None
        try:
            if target.is_file():
                return Stat("file", target.stat().st_size)
            return Stat("dir", None) if target.is_dir() else None
        except OSError:
            raise FileStoreError("unavailable") from None

    def read_text(self, rel: str, *, max_bytes: int = MAX_READ_BYTES) -> ReadResult:
        self._enforce()
        path = self._route(rel, "read")
        try:
            text = t_files.read_file(self._acl, self._user, self._project, path)
        except FileNotFoundError:
            raise FileStoreError("not_found") from None
        except UnicodeDecodeError:
            raise FileStoreError(_NOT_TEXT) from None
        except ValueError:
            raise FileStoreError("invalid_path") from None
        except OSError:  # IsADirectoryError, PermissionError: str(exc) would carry an absolute path
            raise FileStoreError("unavailable") from None
        if len(text.encode("utf-8")) > max_bytes:
            raise FileStoreError("too_large")
        return ReadResult(text)

    def write_text(
        self, rel: str, text: str, *, create_only: bool = False, if_match: str | None = None, protected: bool = False
    ) -> WriteResult:
        self._enforce()
        validate_write_args(create_only, protected, if_match)
        _no_etag(if_match)
        path = self._route(rel, OP_WRITE)
        check_text_write(path, text)  # before the policy hook, like NcStore; the message is the informative one
        size = _text_size(text)
        self._policy(path, size, create_only)

        def recheck() -> None:  # inside the vault lock: a switch while we waited is seen here
            self._route(rel, OP_WRITE)
            if create_only and self.stat(rel) is not None:
                raise FileStoreError("exists")

        try:
            t_files.write_file(self._acl, self._user, self._project, path, text, protected, recheck=recheck)
        except ValueError as exc:
            if str(exc) == PROTECTED_OVERWRITE_MSG:
                raise FileStoreError(_PROTECTED) from None
            raise FileStoreError("invalid_path") from None
        except OSError:
            raise FileStoreError("unavailable") from None
        return WriteResult(path)

    def search(self, query: str, rel: str = "") -> SearchResult:
        self._enforce()
        path = self._route(rel, "search")
        try:
            return SearchResult(t_files.search_files(self._acl, self._user, self._project, query, path or "/"))
        except ValueError:
            raise FileStoreError("invalid_path") from None
        except OSError:
            raise FileStoreError("unavailable") from None


    def move(self, src: str, dst: str, *, overwrite: bool = False, protected: bool = False, trash, client_id: str = "") -> dict:
        """The vault move of the legacy tool, unchanged. In a project on the Nextcloud file store only state paths
        reach it, and the legacy tool refuses those (their own tools manage them)."""
        self._enforce()
        a, b = self._route(src, OP_MOVE), self._route(dst, OP_MOVE)
        self._policy_op(OP_MOVE, a, b)
        return t_vault_trash.files_move(
            self._acl, self._user, self._project, a, b, overwrite, protected, _trash=trash, _client_id=client_id,
        )

    def trash(
        self, rel: str, reason: str, *, recursive: bool = False, expected_count: int | None = None, protected: bool = False,
        trash, client_id: str = "",
    ) -> dict:
        self._enforce()
        path = self._route(rel, OP_DELETE)
        self._policy_op(OP_DELETE, path)
        return t_vault_trash.files_delete(
            self._acl, self._user, self._project, path, reason, recursive, expected_count, protected,
            _trash=trash, _client_id=client_id,
        )


_OK, _SHADOWED, _UNUSABLE = "ok", "shadowed", "unusable"
_Rows = list[dict]  # alias: inside the store classes `list` is the method


def _map_dav_error(exc: Exception, *, write: bool = False) -> FileStoreError:
    """Adapter/transport failures to a fixed-text FileStoreError. str(exc) never travels
    on: requests errors carry the server URL and the account name."""
    if isinstance(exc, FileStoreError):
        return exc
    if isinstance(exc, dav.FileTooLarge):
        return FileStoreError("too_large")
    if isinstance(exc, dav.ReservedPath):
        return FileStoreError("reserved")
    if isinstance(exc, (dav.SearchTooLarge, dav.TreeTooLarge)):
        return FileStoreError("search_too_large")
    if isinstance(exc, dav.NotFound):
        return FileStoreError("not_found")
    if isinstance(exc, (dav.TargetExists, dav.FileExists)):
        return FileStoreError("exists")
    if isinstance(exc, ValueError):
        return FileStoreError("conflict" if str(exc).startswith("cannot write") else "invalid_path")
    response = getattr(exc, "response", None)
    if getattr(response, "status_code", None) == 404:
        return FileStoreError("not_found")
    if isinstance(exc, dav.AuthRefused):
        return FileStoreError("unavailable")  # a refused login is a definite no: nothing was written
    if write and not dav.never_sent(exc):
        return FileStoreError("uncertain")  # the request may have reached the server
    return FileStoreError("unavailable")


class NcStore(_Base):
    """Nextcloud behind the same interface. `files` is the connector (FilesBackend,
    normally WebDavFilesAdapter). Only usable for paths the router gives to Nextcloud."""

    layer = LAYER_NEXTCLOUD

    def __init__(
        self, acl: Acl, user_id: str, project: str, files, memaix_cfg: Callable[[], dict] | None = None,
        cache: cache_mod.ReadCache | None = None,
    ) -> None:
        super().__init__(acl, user_id, project, memaix_cfg)
        self._files = files
        self._cache = cache_mod.DEFAULT_CACHE if cache is None else cache

    # -- raw backend access (metadata-aware when the adapter offers it) ----------------

    def _raw_stat(self, path: str) -> dict | None:
        if not path:
            return {"type": "dir", "size": None}
        info = getattr(self._files, "stat_info", None)
        return info(path) if info is not None else self._files.stat(path)

    def _raw_list(self, path: str) -> _Rows:
        info = getattr(self._files, "list_info", None)
        return info(path or "/") if info is not None else self._files.list_files(path or "/")

    @staticmethod
    def _classify(rel: str, name: object) -> str:
        """"ok", "shadowed" (the router gives the name to the vault or refuses it: silent) or "unusable"
        (a server name that is not one clean component: counted and logged)."""
        try:
            parts = clean_rel(name)
        except FileStoreError:
            return _UNUSABLE
        if len(parts) != 1:
            return _UNUSABLE
        if rel != "":
            return _OK
        try:
            return _OK if _layer_for(parts, "list")[0] == LAYER_NEXTCLOUD else _SHADOWED
        except FileStoreError:  # reserved or a look-alike of state
            return _SHADOWED

    def _rows(self, path: str) -> _Rows | None:
        """The listing rows of a folder, or the one row of a file; None when the path is absent."""
        st = self._raw_stat(path)
        if st is None:
            return None
        if st["type"] == "file":
            return [{**st, "name": path.rsplit("/", 1)[-1]}]
        return self._raw_list(path)

    def _entries(self, path: str, rows: _Rows) -> tuple[Entry, ...]:
        kept: list[Entry] = []
        unusable = 0
        for r in rows:
            verdict = self._classify(path, r.get("name"))
            if verdict == _OK:
                kept.append(Entry(r["name"], r["type"], r["size"], r.get("etag"), r.get("modified")))
            elif verdict == _UNUSABLE:
                unusable += 1
        if unusable:
            _log.warning("file store: %d unusable names omitted from a listing of project %s", unusable, self._project)
        return tuple(kept)

    def list(self, rel: str) -> list[Entry]:
        self._enforce()
        path = self._route(rel, "list")
        hit = self._cache.get_meta(self._project, cache_mod.KIND_LIST, path)
        if hit is not None:
            return [replace(e, age_s=hit[1]) for e in hit[0]]
        gen = self._cache.generation()
        try:
            rows = self._rows(path)
        except Exception as exc:
            raise _map_dav_error(exc) from None
        if rows is None:
            return []  # absent: never cached, a folder made in Nextcloud must show at once
        entries = self._entries(path, rows)
        self._cache.put_meta(self._project, cache_mod.KIND_LIST, path, entries, 120 * len(entries), gen)
        return list(entries)

    def stat(self, rel: str) -> Stat | None:
        self._enforce()
        path = self._route(rel, "stat")
        hit = self._cache.get_meta(self._project, cache_mod.KIND_STAT, path)
        if hit is not None:
            return replace(hit[0], age_s=hit[1])
        gen = self._cache.generation()
        try:
            st = self._raw_stat(path)
        except Exception as exc:
            raise _map_dav_error(exc) from None
        if st is None:
            return None  # an absence is never cached: a file made in Nextcloud must show at once
        result = Stat(st["type"], st["size"], st.get("etag"), st.get("modified"))
        self._cache.put_meta(self._project, cache_mod.KIND_STAT, path, result, 120, gen)
        return result

    def _fetch_text(self, path: str, max_bytes: int) -> tuple[bytes, str | None]:
        """(bytes, etag). With a cached copy the server validates it (If-None-Match): the cache
        can only save the transfer, never serve a stale text."""
        conditional = getattr(self._files, "read_text_conditional", None)
        if conditional is None:
            return self._files.read_binary(path, max_bytes), None
        cached = self._cache.get_text(self._project, path)
        data, etag = conditional(path, max_bytes, cached[0] if cached else None)
        if data is None:
            if cached is None:  # a 304 nobody asked for: fail closed
                raise FileStoreError("unavailable")
            return cached[1].encode("utf-8"), etag
        return data, etag

    def read_text(self, rel: str, *, max_bytes: int = MAX_READ_BYTES) -> ReadResult:
        self._enforce()
        path = self._route(rel, "read")
        gen = self._cache.generation()
        try:
            data, etag = self._fetch_text(path, max_bytes)
        except Exception as exc:
            raise _map_dav_error(exc) from None
        if len(data) > max_bytes:
            raise FileStoreError("too_large")
        try:
            text = data.decode("utf-8")  # strict: no guessing at encodings
        except UnicodeDecodeError:
            raise FileStoreError(_NOT_TEXT) from None
        self._cache.put_text(self._project, path, etag, text, gen)
        return ReadResult(text, etag)

    def write_text(
        self, rel: str, text: str, *, create_only: bool = False, if_match: str | None = None, protected: bool = False
    ) -> WriteResult:
        self._enforce()
        validate_write_args(create_only, protected, if_match)
        path = self._route(rel, OP_WRITE)
        check_text_write(path, text)  # no binary-only names as text, no NUL in md/txt/csv
        size = _text_size(text)
        try:
            must_create = t_nc._must_create(path, create_only, protected)
        except ValueError:
            raise FileStoreError("invalid_path") from None
        if must_create and if_match is not None:
            raise FileStoreError(_PROTECTED)  # overwriting a protected path needs protected=true
        self._policy(path, size, must_create)
        return self._put(path, text, must_create, create_only, if_match)

    def _put(self, path: str, text: str, must_create: bool, create_only: bool, if_match: str | None) -> WriteResult:
        """The one PUT. Never repeated here: an unclear outcome is 'uncertain'. The cache entry of the path and
        its parents is dropped in every outcome, an uncertain one included."""
        kwargs: dict = {}
        if must_create:
            kwargs["create_only"] = True
        if if_match is not None:
            kwargs["if_match"] = if_match
        self._breaker_check()
        try:
            self._files.write_file(path, text, **kwargs)
        except dav.FileExists as exc:
            wb.DEFAULT.settle(self._project, exc)
            raise FileStoreError("exists" if create_only else _PROTECTED) from None
        except dav.PreconditionFailed as exc:
            wb.DEFAULT.settle(self._project, exc)
            raise FileStoreError("stale") from None
        except Exception as exc:
            wb.DEFAULT.settle(self._project, exc)
            raise _map_dav_error(exc, write=True) from None
        else:
            wb.DEFAULT.settle(self._project, None)
        finally:
            self._cache.invalidate(self._project, path)
        return WriteResult(path)

    def _breaker_check(self) -> None:
        """No write is sent while the write breaker of the project is open (fail closed, fixed error code)."""
        try:
            wb.DEFAULT.check(self._project)
        except wb.BreakerOpen:
            raise FileStoreError(WRITE_PAUSED) from None

    def search(self, query: str, rel: str = "") -> SearchResult:
        self._enforce()
        path = self._route(rel, "search")
        if not isinstance(query, str) or not query.strip() or len(query) > dav.MAX_QUERY_CHARS:
            raise FileStoreError("invalid_query")
        try:
            rows = self._files.search_files(query, path or "/")
        except Exception as exc:
            raise _map_dav_error(exc) from None
        return SearchResult(self._clean_hits(rows))

    @staticmethod
    def _clean_hits(rows: _Rows) -> _Rows:
        """Hits are data from Nextcloud: a path that is not clean, or that the router would give to the
        vault or refuse (a shadowed `memory/` folder in Nextcloud), is dropped; every hit is marked
        `untrusted` because its lines were written by whoever can write to the folder (decision 8)."""
        out = []
        for r in rows:
            try:
                parts = clean_rel(str(r["path"]))
                layer = _layer_for(parts, "search")[0]
            except (FileStoreError, KeyError):
                continue
            if layer == LAYER_NEXTCLOUD:
                out.append({**r, "path": "/".join(parts), "untrusted": True})
        return out


    # -- move, delete (to .trash), restore ---------------------------------------------
    # The sequences themselves (shares, pending record, MOVE with Overwrite: F, probe of an unclear outcome) are
    # tools/nc_trash.py, unchanged. Here: the router, the policy hook, the project lock, the real spelling of names,
    # fixed-text errors, and the cache. A MOVE or DELETE is never repeated: an unclear outcome stays 'uncertain'.

    def _drop(self, *paths: str) -> None:
        for p in dict.fromkeys(paths):
            self._cache.invalidate_tree(self._project, p)

    def _spell(self, rel: str) -> str:
        """*rel* in the spelling the server has: a name with composed characters (å, é) may be stored decomposed
        (NFD, macOS clients). Only such names cost a listing of their folder; an exact name wins, else the one
        server name that is NFC-equal; otherwise the client's own spelling (the move then says 'not found')."""
        real: list[str] = []
        for part in rel.split("/"):
            real.append(part if unicodedata.normalize("NFD", part) == part else self._server_name("/".join(real), part))
        return "/".join(real)

    def _server_name(self, parent: str, name: str) -> str:
        try:
            rows = self._raw_list(parent)
        except dav.NotFound:
            return name
        except Exception as exc:
            raise _map_dav_error(exc) from None
        same: list[str] = []
        for row in rows:
            server_name = row.get("name")
            try:
                parts = clean_rel(server_name)
            except FileStoreError:
                continue
            if len(parts) == 1 and parts[0] == name and isinstance(server_name, str):
                same.append(server_name)
        if name in same:
            return name
        return same[0] if len(same) == 1 else name

    def _call(self, fn, *args, **kwargs) -> dict:
        """One tools/nc_trash.py call. Its own errors are fixed texts and pass; anything else (a transport error that
        carries the server URL) becomes a fixed-text FileStoreError, 'uncertain' when the request may have reached it."""
        self._breaker_check()
        try:
            result = fn(*args, **kwargs)
        except nt.UncertainOutcome:
            wb.DEFAULT.record_failure(self._project)  # the storage did not answer: counts like a failed write
            raise
        except (ValueError, AccessDenied):
            wb.DEFAULT.release_trial(self._project)  # a refusal made here: nothing is known about the storage
            raise
        except Exception as exc:
            wb.DEFAULT.settle(self._project, exc)
            raise _map_dav_error(exc, write=True) from None
        wb.DEFAULT.record_success(self._project)
        return result

    def move(
        self, src: str, dst: str, *, overwrite: bool = False, check_references: bool = False, protected: bool = False,
        trash, client_id: str = "",
    ) -> dict:
        self._enforce()
        a, b = self._route(src, OP_MOVE), self._route(dst, OP_MOVE)
        self._policy_op(OP_MOVE, a, b)
        with project_lock(self._project):
            real_a, real_b = a, b
            try:
                real_a, real_b = self._spell(a), self._spell(b)
                result = self._call(
                    nt.nc_files_move, self._acl, self._user, self._project, real_a, real_b, overwrite, check_references,
                    protected, _files=wb.Tap(self._files, self._project), _trash=trash, _client_id=client_id,
                )
            finally:  # in every outcome, an uncertain one included: both ends, and everything below a folder
                self._drop(a, b, real_a, real_b)
        if result.get("moved") is True:
            result = {**result, "from": "/" + a, "to": "/" + b}  # NFC: what the search index and the undo use
        return result

    def trash(
        self, rel: str, reason: str, *, recursive: bool = False, expected_count: int | None = None, protected: bool = False,
        trash, client_id: str = "",
    ) -> dict:
        self._enforce()
        path = self._route(rel, OP_DELETE)
        self._policy_op(OP_DELETE, path)
        with project_lock(self._project):
            real = path
            try:
                real = self._spell(path)
                result = self._call(
                    nt.nc_files_delete, self._acl, self._user, self._project, real, reason, recursive, expected_count,
                    protected, _files=wb.Tap(self._files, self._project), _trash=trash, _client_id=client_id,
                )
            finally:
                self._drop(path, real)
        if result.get("deleted") is True:
            result = {**result, "original_path": "/" + path}
        return result

    def restore(self, trash_id: str, to_path: str | None = None, *, trash) -> dict:
        """Restore an entry of this project's Nextcloud trash. The ownership check (owner or the person who
        deleted it) comes first; the destination is routed like any write."""
        self._enforce()
        rec = nt._owned_record(self._acl, self._user, self._project, trash_id, trash)
        dest = self._route(rec["original_path"] if to_path is None else to_path, OP_RESTORE)
        self._policy_op(OP_RESTORE, dest)
        with project_lock(self._project):
            real = dest
            try:
                given = None if to_path is None else self._spell(dest)
                real = dest if given is None else given
                result = self._call(
                    nt.trash_restore, self._acl, self._user, self._project, trash_id, given, _files=wb.Tap(self._files, self._project), _trash=trash,
                )
            finally:
                self._drop(dest, real)
        return result


# For the Nextcloud sync (search/nc_sync.py): the same classification of a server name that NcStore listings use.
classify_server_name = NcStore._classify
CLASS_OK = _OK
CLASS_UNUSABLE = _UNUSABLE
