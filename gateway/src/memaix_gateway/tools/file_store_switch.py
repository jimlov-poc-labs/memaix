# SPDX-License-Identifier: AGPL-3.0-or-later
"""file_store_switch: freeze, compare, activate and roll back a project's single master file store (design section 9).

An auditable ADMIN action inside the gateway process (it needs `vault_lock` and `reload_acl`, which a separate script
cannot reach). Two kinds of action:

* direct, for an owner: `status`, `compare` (read-only), `freeze`, `unfreeze`, `resume_sync`;
* `activate` and `rollback`, which only QUEUE a request in the outbox. A person approves it in the web outbox (the same
  rule as trash_purge: server.py `_WEB_ONLY_TOOLS`), and only then does `execute` run. There is no way for an AI to run
  them by itself, over MCP, by elicitation or by approving its own request.

Activation is atomic per project: with `vault_lock` held it re-checks everything and flips the marker, removes the
freeze and reloads the ACL in ONE `AclWriter.update`. It needs the gate on, a frozen project, a green comparison that
is fresh (30 min) and still true (vault unchanged, Nextcloud root ETag unchanged), a passing health probe and a
backed-up vault. Rollback needs the project frozen and Nextcloud to hold nothing the vault lacks (else: run the
reverse migration first). A vault copy is never deleted by any of it.

Errors are fixed text (`MESSAGES`): never a path, a URL, an account or a server answer.
"""

from __future__ import annotations

import hashlib
import logging
import re
import threading
import unicodedata
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Protocol

from .. import file_store, gitvault, vault_fs
from .. import files_migrate as fm
from ..acl import AccessDenied, Acl
from ..connectors.adapters.files_webdav import AuthRefused
from ..file_store_state import StateStore
from . import files as t_files

logger = logging.getLogger(__name__)

TOOL = "file_store_switch"
STATUS, COMPARE, FREEZE, UNFREEZE, RESUME_SYNC = "status", "compare", "freeze", "unfreeze", "resume_sync"
ACTIVATE, ROLLBACK = "activate", "rollback"
APPROVAL_ACTIONS = frozenset({ACTIVATE, ROLLBACK})
DIRECT_ACTIONS = frozenset({STATUS, COMPARE, FREEZE, UNFREEZE, RESUME_SYNC})
ACTIONS = APPROVAL_ACTIONS | DIRECT_ACTIONS

ACTION_TTL_HOURS = 24
COMPARE_MAX_AGE = timedelta(minutes=30)  # a comparison older than this is not "fresh"
COMPARE_COOLDOWN_S = 30  # between two comparisons of one project (each one reads every file)
RESUME_COOLDOWN_S = 3600  # after a refused login: Nextcloud's brute-force guard counts every wrong one
RESUME_GLOBAL_COOLDOWN_S = 60  # ... and no resume of ANY project for a minute after a refused one (in memory)
GONE_SHOWN = 20  # deleted-in-Nextcloud files named in a rollback preview
MAX_INLINE_FILES = 300  # files read in one request; a bigger project is compared by the operator script
_CREATED_SKEW = timedelta(seconds=5)
_PENDING = "pending"
_SHA = re.compile(r"[0-9a-f]{64}", re.ASCII)
_K_DIGEST, _K_FILES = "vault_digest", "vault_files"
_ESCAPED = frozenset({"Cc", "Cf", "Zl", "Zp"})  # control, format (bidi, zero-width, BOM, tags), line and paragraph separators

# -- fixed refusals --------------------------------------------------------------------------------------------------
INVALID_CONFIG, GATE_OFF, NOT_READY, ALREADY_ACTIVE, NOT_ACTIVE, NOT_FROZEN = (
    "invalid_config", "gate_off", "not_ready", "already_active", "not_active", "not_frozen",
)
NO_COMPARE, COMPARE_RED, COMPARE_STALE, VAULT_CHANGED = "no_compare", "compare_red", "compare_stale", "vault_changed"
NEXTCLOUD_CHANGED, NEXTCLOUD_UNREADABLE, HEALTH_FAILED = "nextcloud_changed", "nextcloud_unreadable", "health_failed"
BACKUP_MISSING, SYNC_PAUSED, SYNC_STOPPED, REVERSE_NEEDED = "backup_missing", "sync_paused", "sync_stopped", "reverse_needed"
TOO_MANY_FILES, TOO_SOON, COOLDOWN, BUSY = "too_many_files", "too_soon", "cooldown", "busy"
EXPIRED, NOT_OWNER = "expired", "not_owner"

MESSAGES = {
    INVALID_CONFIG: "the gate or a project flag in the configuration is not a true/false value; fix it first",
    GATE_OFF: "the file store gate (memaix.file_store_routing) is not on",
    NOT_READY: "the project needs a file area and single_file_store: true",
    ALREADY_ACTIVE: "the project is already on the Nextcloud file store",
    NOT_ACTIVE: "the project is not on the Nextcloud file store",
    NOT_FROZEN: "the project must be frozen first (action freeze)",
    NO_COMPARE: "there is no comparison on record: run the compare action first",
    COMPARE_RED: "the last comparison was not green: fix what it lists and compare again",
    COMPARE_STALE: "the last comparison is too old: compare again",
    VAULT_CHANGED: "the vault has changed since the comparison: compare again",
    NEXTCLOUD_CHANGED: "Nextcloud has changed since the comparison, or could not be read: compare again",
    NEXTCLOUD_UNREADABLE: "Nextcloud could not be read: nothing was changed",
    HEALTH_FAILED: "the health probe of the file store failed: nothing was changed",
    BACKUP_MISSING: "the vault is not backed up: commit it (git) first",
    SYNC_PAUSED: "the file sync is paused: resume it first (action resume_sync)",
    SYNC_STOPPED: "all file syncing was stopped after refused logins: the gateway must be restarted",
    REVERSE_NEEDED: "Nextcloud holds content the vault does not: run the reverse migration first",
    TOO_MANY_FILES: "too many files to check in one request: use the operator script",
    TOO_SOON: "a comparison of this project ran a moment ago: wait a little",
    COOLDOWN: "a login attempt was refused a while ago: fix the credentials and wait before trying again",
    BUSY: "the same action is already running for this project",
    EXPIRED: "the request has expired or is not valid: ask again",
    NOT_OWNER: "only a project owner may approve this",
}


class SwitchRefused(ValueError):
    """A refusal with a fixed text. `code` is one of MESSAGES."""

    def __init__(self, code: str) -> None:
        self.code = code if code in MESSAGES else INVALID_CONFIG
        super().__init__(MESSAGES[self.code])


class Limits:
    """In-process cooldowns and a one-at-a-time guard per (action, project). Time comes from the injected monotonic clock."""

    def __init__(self, mono: Callable[[], float]) -> None:
        self._mono = mono
        self._until: dict[tuple, float] = {}
        self._busy: set[tuple] = set()
        self._guard = threading.Lock()

    def blocked(self, key: tuple) -> bool:
        with self._guard:
            return self._mono() < self._until.get(key, 0.0)

    def block(self, key: tuple, seconds: float) -> None:
        with self._guard:
            self._until[key] = self._mono() + seconds

    @contextmanager
    def exclusive(self, key: tuple):
        with self._guard:
            if key in self._busy:
                raise SwitchRefused(BUSY)
            self._busy.add(key)
        try:
            yield
        finally:
            with self._guard:
                self._busy.discard(key)


class _Writer(Protocol):
    def update(self, fn: Callable[[dict], object]) -> object: ...


class _Sync(Protocol):
    def paused_reason(self, project: str) -> str | None: ...
    def stopped(self) -> bool: ...
    def throttle(self) -> None: ...
    def resume(self, project: str) -> None: ...
    def reset_project_index(self, project: str) -> None: ...


class _Outbox(Protocol):
    def list(self, projects: list[str], status: str | None = None) -> list[dict]: ...
    def enqueue(self, user: str, project: str, tool: str, args: dict, preview: str, ttl_h: int = 72) -> str: ...


@dataclass
class Deps:
    """Everything the action touches, injected: the tests use fakes, server.py wires the real ones."""

    writer: _Writer  # AclWriter: update(fn) is the one way acl.yaml is changed
    reload: Callable[[], object]  # server.reload_acl
    files_for: Callable[[str], object]  # project -> Nextcloud adapter
    sync: _Sync  # SyncManager
    state: StateStore
    outbox: _Outbox
    memaix_cfg: Callable[[], dict]
    acl_now: Callable[[], Acl]  # a fresh read of acl.yaml, never the cached snapshot
    legacy_trash: Callable[[str], int]
    clock: Callable[[], datetime]
    token: Callable[[], str]
    limits: Limits


# ------------------------------------------------------------------ reading the standing of a project


@dataclass(frozen=True)
class Standing:
    ready: bool  # a file area and single_file_store: true
    active: bool
    frozen: bool


def _flag(value: object) -> bool:
    if value is None or value is False:
        return False
    if value is True:
        return True
    raise SwitchRefused(INVALID_CONFIG)


def _standing(acl: Acl, project: str) -> Standing:
    try:
        single = t_files.single_file_store(acl, project)
    except ValueError:
        raise SwitchRefused(INVALID_CONFIG) from None
    return Standing(
        single and bool(acl.resource(project, "files")), _flag(acl.resource(project, file_store.ACTIVE_KEY)),
        _flag(acl.resource(project, file_store.FREEZE_KEY)),
    )


def _gate_on(deps: Deps) -> bool:
    """A gate that is missing, false or not a real boolean is off (fail closed)."""
    try:
        return file_store.gate_on(deps.memaix_cfg())
    except (file_store.FileStoreError, KeyError, TypeError):
        return False


def _require_gate(deps: Deps) -> None:
    if not _gate_on(deps):
        raise SwitchRefused(GATE_OFF)


def _require_ready(st: Standing) -> None:
    if not st.ready:
        raise SwitchRefused(NOT_READY)


def _vault_root(acl: Acl, project: str) -> Path:
    return Path(t_files._vault(acl, project)).resolve()


def _files(deps: Deps, project: str):
    try:
        return deps.files_for(project)
    except Exception:  # noqa: BLE001
        raise SwitchRefused(NEXTCLOUD_UNREADABLE) from None


def _parse_time(value: object) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return parsed if parsed.tzinfo is not None else None


def _compare_age(rec: dict, now: datetime) -> int | None:
    stamp = _parse_time((rec.get("compare") or {}).get("at"))
    return None if stamp is None else int((now - stamp).total_seconds())


def _compare_view(rec: dict, now: datetime) -> dict | None:
    cmp = rec.get("compare")
    if not isinstance(cmp, dict):
        return None
    return {
        "green": cmp.get("green") is True, "at": cmp.get("at"), "age_s": _compare_age(rec, now),
        _K_FILES: cmp.get(_K_FILES), "bytes": cmp.get("bytes"), "errors": len(cmp.get("errors") or []),
        "collisions": len(cmp.get("collisions") or []), "legacy_trash": cmp.get("legacy_trash"),
    }


# ------------------------------------------------------------------ the request (owner, MCP)


def request(acl: Acl, user: str, project: str, action: object, *, deps: Deps) -> dict:
    """Run a direct action, or queue activate/rollback for a person to approve. Owner only, for every action."""
    acl.enforce(user, project, "owner")
    if not isinstance(action, str) or action not in ACTIONS:
        raise ValueError("unknown action")
    if action in APPROVAL_ACTIONS:
        return _queue(acl, user, project, action, deps)
    return _DIRECT[action](acl, project, deps)


def _status(acl: Acl, project: str, deps: Deps) -> dict:
    st = _standing(acl, project)
    rec = deps.state.get(project)
    try:
        mode = file_store.file_store_mode(acl, project, deps.memaix_cfg())
    except (file_store.FileStoreError, KeyError, TypeError):
        raise SwitchRefused(INVALID_CONFIG) from None
    paused = deps.sync.paused_reason(project) if st.active else None
    activation = rec.get("activation") or {}
    return {
        "project": project, "action": STATUS, "gate_on": _gate_on(deps), "mode": mode, "has_file_area": st.ready,
        "active": st.active, "frozen": st.frozen, "sync_paused": paused, "activated_at": activation.get("at"),
        "compare": _compare_view(rec, deps.clock()),
    }


def _set_freeze(acl: Acl, project: str, deps: Deps, frozen: bool) -> dict:
    st = _standing(acl, project)
    if frozen:
        _require_gate(deps)  # a freeze with the gate off would change nothing: refuse instead of saying "frozen"
        _require_ready(st)
    if st.frozen == frozen:
        return {"project": project, "action": FREEZE if frozen else UNFREEZE, "frozen": frozen}

    def apply(data: dict) -> None:
        proj = (data.get("projects") or {}).get(project)
        if not isinstance(proj, dict) or (frozen and (not proj.get("files") or proj.get("single_file_store") is not True)):
            raise SwitchRefused(NOT_READY)
        if frozen:
            proj[file_store.FREEZE_KEY] = True
        else:
            proj.pop(file_store.FREEZE_KEY, None)

    deps.writer.update(apply)
    deps.reload()
    return {"project": project, "action": FREEZE if frozen else UNFREEZE, "frozen": frozen}


def _freeze(acl: Acl, project: str, deps: Deps) -> dict:
    return _set_freeze(acl, project, deps, True)


def _unfreeze(acl: Acl, project: str, deps: Deps) -> dict:
    return _set_freeze(acl, project, deps, False)


def _compare(acl: Acl, project: str, deps: Deps) -> dict:
    st = _standing(acl, project)
    _require_ready(st)
    if st.active:
        raise SwitchRefused(ALREADY_ACTIVE)  # the manifest of an activated project never changes
    key = (COMPARE, project)
    if deps.limits.blocked(key):
        raise SwitchRefused(TOO_SOON)
    with deps.limits.exclusive(key):
        deps.limits.block(key, COMPARE_COOLDOWN_S)
        report = fm.compare(
            _vault_root(acl, project), _files(deps, project), pace=deps.sync.throttle, max_files=MAX_INLINE_FILES,
            legacy_trash=deps.legacy_trash(project),
        )
    deps.state.save_compare(project, report, deps.clock())
    return {**{k: v for k, v in report.items() if k != "manifest"}, "project": project, "action": COMPARE}


def _probe_login(deps: Deps, project: str) -> str:
    """ONE paced request with the project's login: "ok", "login_refused" (401/403) or "unreachable"."""
    try:
        files = deps.files_for(project)
        deps.sync.throttle()
        files.quota_info()  # type: ignore[attr-defined]
    except AuthRefused:
        return "login_refused"
    except Exception:  # noqa: BLE001
        return "unreachable"
    return "ok"


def _resume_sync(acl: Acl, project: str, deps: Deps) -> dict:
    """Lift an auth pause, but only after one successful login. A refused login keeps the pause and blocks every new
    attempt for an hour: Nextcloud's brute-force guard counts each wrong login, so there is never a retry loop."""
    st = _standing(acl, project)
    if not st.active:
        raise SwitchRefused(NOT_ACTIVE)
    if deps.sync.stopped():
        raise SwitchRefused(SYNC_STOPPED)
    key, everywhere = (RESUME_SYNC, project), (RESUME_SYNC, "*")
    if deps.limits.blocked(key) or deps.limits.blocked(everywhere):
        raise SwitchRefused(COOLDOWN)
    out = {"project": project, "action": RESUME_SYNC, "resumed": False}
    if not deps.sync.paused_reason(project):
        return {**out, "reason": "not_paused"}
    outcome = _probe_login(deps, project)
    if outcome != "ok":
        if outcome == "login_refused":
            deps.limits.block(key, RESUME_COOLDOWN_S)
            deps.limits.block(everywhere, RESUME_GLOBAL_COOLDOWN_S)
        return {**out, "reason": outcome}
    try:
        deps.sync.resume(project)
    except Exception:  # noqa: BLE001
        return {**out, "reason": "not_saved"}
    return {**out, "resumed": True}


_DIRECT: dict[str, Callable[[Acl, str, Deps], dict]] = {
    STATUS: _status, COMPARE: _compare, FREEZE: _freeze, UNFREEZE: _unfreeze, RESUME_SYNC: _resume_sync,
}


# ------------------------------------------------------------------ queueing activate / rollback


def _early_checks(acl: Acl, project: str, action: str, deps: Deps) -> Standing:
    """Refuse at once what could not succeed anyway; the executor checks again, on the facts of the moment."""
    st = _standing(acl, project)
    _require_ready(st)
    if action == ACTIVATE:
        _require_gate(deps)
        if st.active:
            raise SwitchRefused(ALREADY_ACTIVE)
        if not st.frozen:
            raise SwitchRefused(NOT_FROZEN)
        if not isinstance(deps.state.get(project).get("compare"), dict):
            raise SwitchRefused(NO_COMPARE)
    else:
        if not st.active:
            raise SwitchRefused(NOT_ACTIVE)
        if not st.frozen:
            raise SwitchRefused(NOT_FROZEN)
    return st


def _shown(name: str) -> str:
    """A file name for a human to read: every character that is invisible or changes the direction of the text is shown
    as <U+XXXX> (the name itself is unchanged)."""
    return "".join(f"<U+{ord(c):04X}>" if unicodedata.category(c) in _ESCAPED else c for c in name)


def _gone_digest(gone: list[str]) -> str:
    return hashlib.sha256("\0".join(sorted(gone)).encode("utf-8")).hexdigest()


def _rollback_text(project: str, gone: list[str]) -> str:
    text = (
        f"Återställ {project} till valvet (rollback)\n"
        "Har något skrivits i Nextcloud efter aktiveringen måste omvänd migrering köras först, annars nekas åtgärden.\n"
        "Valvkopiorna raderas aldrig."
    )
    if not gone:
        return text
    names = "\n".join(f"  {_shown(n)}" for n in gone[:GONE_SHOWN])
    more = f"\n  ... och {len(gone) - GONE_SHOWN} till" if len(gone) > GONE_SHOWN else ""
    return (
        f"{text}\nRaderade i Nextcloud sedan aktiveringen men kvar i valvet ({len(gone)} filer): de återuppstår som de var vid "
        f"aktiveringen. Godkänn bara om det är avsett.\n{names}{more}"
    )


def _preview(action: str, project: str, rec: dict, now: datetime, gone: list[str]) -> str:
    if action == ACTIVATE:
        cmp = _compare_view(rec, now) or {}
        return (
            f"Aktivera Nextcloud som enda fillager för {project}\n"
            f"Filer: {cmp.get('vault_files')}, byte: {cmp.get('bytes')}, jämförelse grön: {cmp.get('green')} ({cmp.get('at')})\n"
            "Valvkopiorna ligger kvar. Återgång: rollback."
        )
    return _rollback_text(project, gone)


def _binding(action: str, rec: dict, gone: list[str]) -> dict:
    """What the approval is bound to: the comparison (activate) or the exact set of files that come back (rollback).
    The executor requires the same facts at approval time, else the request is stale."""
    if action == ACTIVATE:
        cmp = rec.get("compare") or {}
        return {_K_DIGEST: cmp.get(_K_DIGEST), "root_etag": cmp.get("root_etag")}
    return {"gone_digest": _gone_digest(gone)}


def _existing(outbox: _Outbox, project: str, action: str, now: datetime, bound: dict) -> dict | None:
    """A waiting request for the same action AND the same facts: one bound to an older comparison is never reused."""
    for row in outbox.list([project], _PENDING):
        args = row.get("args") or {}
        if row["tool"] != TOOL or args.get("action") != action or any(args.get(k) != v for k, v in bound.items()):
            continue
        expires = _parse_time(row.get("expires_at"))
        if expires is not None and expires > now:
            return row
    return None


def _queue(acl: Acl, user: str, project: str, action: str, deps: Deps) -> dict:
    _early_checks(acl, project, action, deps)
    now = deps.clock()
    rec = deps.state.get(project)
    gone = _gone_files_limited(acl, project, deps) if action == ROLLBACK else []
    bound = _binding(action, rec, gone)
    text = _preview(action, project, rec, now, gone)
    found = _existing(deps.outbox, project, action, now, bound)
    action_id = found["id"] if found else deps.outbox.enqueue(
        user, project, TOOL, {"action": action, **bound}, text, ttl_h=ACTION_TTL_HOURS,
    )
    return {
        "pending": True, "action_id": action_id, "action": action, "preview": text,
        "note": "Väntar på godkännande i webbgränssnittets utkorg",
    }


# ------------------------------------------------------------------ the approved action


def _alive(expires_at: object, created_at: object, now: datetime) -> bool:
    """Within its life: not past its stored expiry AND created no more than 24 h ago (and not in the future). Two
    independent bounds, so a forged expiry alone cannot keep a request alive. Anything odd is not alive."""
    expires, created = _parse_time(expires_at), _parse_time(created_at)
    if expires is None or created is None:
        return False
    return created <= now + _CREATED_SKEW and now < min(expires, created + timedelta(hours=ACTION_TTL_HOURS))


def _check_approver(acl: Acl, fresh: Acl, project: str, approved_by: object) -> str:
    if not isinstance(approved_by, str) or not approved_by:
        raise SwitchRefused(EXPIRED)
    for snapshot in (acl, fresh):  # the process snapshot AND the file as it is now
        try:
            snapshot.enforce(approved_by, project, "owner")
        except AccessDenied:
            raise SwitchRefused(NOT_OWNER) from None
    return approved_by


def _require_bound(rec: dict, bound: dict) -> None:
    """The request was made for one comparison; it only runs while that is still the one on record (a newer comparison,
    or a request without the binding, is stale: ask again)."""
    cmp = rec.get("compare")
    if not isinstance(cmp, dict):
        raise SwitchRefused(NO_COMPARE)
    for key, value in bound.items():
        if not isinstance(value, str) or not value or cmp.get(key) != value:
            raise SwitchRefused(EXPIRED)


def execute(
    acl: Acl, user: str, project: str, action: object, *, deps: Deps, approved_by: object, expires_at: object,
    created_at: object = None, _confirmed: bool = False, vault_digest: object = None, root_etag: object = None,
    gone_digest: object = None,
) -> dict:
    """What an APPROVED outbox action runs (outbox/execute.py). Refuses unless the outbox says it is confirmed, the
    request is alive and the approver is an owner now. Only activate and rollback are ever run from here."""
    if _confirmed is not True:
        raise PermissionError("file_store_switch only runs from an approved outbox action")
    if not isinstance(action, str) or action not in APPROVAL_ACTIONS:
        raise ValueError("unknown action")
    now = deps.clock()
    if not _alive(expires_at, created_at, now):
        raise SwitchRefused(EXPIRED)
    fresh = deps.acl_now()
    approver = _check_approver(acl, fresh, project, approved_by)
    if action == ACTIVATE:
        done = _activate(fresh, project, deps, now, approver, {_K_DIGEST: vault_digest, "root_etag": root_etag})
    else:
        done = _rollback(fresh, project, deps, gone_digest)
    return {**done, "project": project, "action": action, "requested_by": user, "approved_by": approver}


# -- activation ------------------------------------------------------------------------------------------------------


def _fresh_green(rec: dict, now: datetime) -> str:
    """The vault digest of a comparison that is green and fresh, else a refusal."""
    cmp = rec.get("compare")
    if not isinstance(cmp, dict):
        raise SwitchRefused(NO_COMPARE)
    if cmp.get("green") is not True:
        raise SwitchRefused(COMPARE_RED)
    age = _compare_age(rec, now)
    if age is None or age < -_CREATED_SKEW.total_seconds() or age > COMPARE_MAX_AGE.total_seconds():
        raise SwitchRefused(COMPARE_STALE)
    digest = cmp.get(_K_DIGEST)
    if not isinstance(digest, str) or not _SHA.fullmatch(digest):
        raise SwitchRefused(NO_COMPARE)
    return digest


def _require_vault_unchanged(vault: Path, digest: str) -> None:
    manifest = fm.vault_manifest(vault)
    if manifest.errors or manifest.too_large or fm.vault_digest(manifest.shas) != digest:
        raise SwitchRefused(VAULT_CHANGED)


def _require_backup(vault: Path) -> None:
    """The vault is a git repository with a commit and nothing uncommitted (the backup of runbook step 2)."""
    try:
        ok = (
            gitvault.is_repo(vault) and gitvault.has_commits(vault)
            and gitvault.run(vault, ["status", "--porcelain"], check=False).stdout.strip() == ""
        )
    except Exception:  # noqa: BLE001
        ok = False
    if not ok:
        raise SwitchRefused(BACKUP_MISSING)


def _require_nextcloud_unchanged(files, rec: dict, deps: Deps) -> None:
    try:
        deps.sync.throttle()
        etag = (files.stat_info("") or {}).get("etag")
    except Exception:  # noqa: BLE001
        raise SwitchRefused(NEXTCLOUD_CHANGED) from None
    if not isinstance(etag, str) or not etag or etag != (rec.get("compare") or {}).get("root_etag"):
        raise SwitchRefused(NEXTCLOUD_CHANGED)


def _require_health(files, deps: Deps) -> None:
    """Quota, write a token, read it back: the same three requests as the health monitor, each paced."""
    try:
        token = deps.token()
        deps.sync.throttle()
        files.quota_info()
        deps.sync.throttle()
        files.probe_put(token)
        deps.sync.throttle()
        back = files.probe_get()
    except Exception:  # noqa: BLE001
        raise SwitchRefused(HEALTH_FAILED) from None
    if back != token:
        raise SwitchRefused(HEALTH_FAILED)


def _check_activation(acl: Acl, project: str, deps: Deps, now: datetime, vault: Path, bound: dict) -> None:
    _require_gate(deps)
    st = _standing(acl, project)
    _require_ready(st)
    if st.active:
        raise SwitchRefused(ALREADY_ACTIVE)
    if not st.frozen:
        raise SwitchRefused(NOT_FROZEN)
    if deps.sync.paused_reason(project):  # also true when all syncing is stopped: nothing is sent
        raise SwitchRefused(SYNC_PAUSED)
    rec = deps.state.get(project)
    digest = _fresh_green(rec, now)
    _require_bound(rec, bound)  # the comparison approved is the one on record
    _require_vault_unchanged(vault, digest)
    _require_backup(vault)
    files = _files(deps, project)
    _require_nextcloud_unchanged(files, rec, deps)
    _require_health(files, deps)


def _check_flip(proj: object, activating: bool, deps: Deps) -> dict:
    """The checks of the ACL write itself, on the file as it is at that moment: the gate, a file area, the project's own
    marker and freeze. Returns the project's entry."""
    if not isinstance(proj, dict):
        raise SwitchRefused(NOT_READY)
    if activating:
        _require_gate(deps)
        if not proj.get("files") or proj.get("single_file_store") is not True:
            raise SwitchRefused(NOT_READY)
    if _flag(proj.get(file_store.ACTIVE_KEY)) == activating:
        raise SwitchRefused(ALREADY_ACTIVE if activating else NOT_ACTIVE)
    if not _flag(proj.get(file_store.FREEZE_KEY)):
        raise SwitchRefused(NOT_FROZEN)
    return proj


def _flip(project: str, deps: Deps, *, activating: bool) -> None:
    """The ONE acl.yaml write: re-checks, then sets or clears the marker and always removes the freeze."""

    def apply(data: dict) -> None:
        proj = _check_flip((data.get("projects") or {}).get(project), activating, deps)
        if activating:
            proj[file_store.ACTIVE_KEY] = True
        else:
            proj.pop(file_store.ACTIVE_KEY, None)
        proj.pop(file_store.FREEZE_KEY, None)

    deps.writer.update(apply)


def _switch_index(project: str, deps: Deps) -> str:
    """Clear the Nextcloud index rows and queue a full sync (design 4.5). The activation stands even if this fails."""
    try:
        deps.sync.reset_project_index(project)
    except Exception as exc:  # noqa: BLE001
        logger.warning("file store: the index switch after an activation failed (%s)", type(exc).__name__)
        return "failed"
    return "queued"


def _activate(acl: Acl, project: str, deps: Deps, now: datetime, approver: str, bound: dict) -> dict:
    vault = _vault_root(acl, project)
    with vault_fs.vault_lock(vault):  # the same lock (and key) as every VaultStore write
        _check_activation(acl, project, deps, now, vault, bound)
        _flip(project, deps, activating=True)
        deps.reload()  # inside the lock: a waiting vault write must see the new mode
    deps.state.save_activation(project, approver, now)
    index = _switch_index(project, deps)
    return {
        "active": True, "index": index,
        "next": "Verify with files_list, a read and a write, and file_store_health; rollback is available until you are sure.",
    }


# -- rollback --------------------------------------------------------------------------------------------------------


def _require_nothing_newer_in_nextcloud(vault: Path, project: str, deps: Deps, *, hold_lock: bool) -> list[str]:
    """A dry-run reverse migration: every Nextcloud file must already be what the vault has (or be vault state that is
    never copied). A file deleted in Nextcloud is fine while its vault copy is still the manifest's (it comes back as it
    was; the list is returned so the owner can accept it knowingly). Anything else: run the reverse migration first."""
    if deps.sync.paused_reason(project):
        raise SwitchRefused(SYNC_PAUSED)
    if not deps.state.manifest(project) and fm.vault_user_files(vault):
        # Without the manifest a file deleted in Nextcloud cannot be seen. Only a project whose vault holds no user
        # files (one project_create activated empty) can be rolled back without one.
        raise SwitchRefused(NO_COMPARE)
    files = _files(deps, project)
    try:
        out = fm.reverse(
            vault, files, deps.state.manifest(project), apply=False, pace=deps.sync.throttle, max_files=MAX_INLINE_FILES,
            hold_lock=hold_lock,
        )
    except fm.TooManyFiles:
        raise SwitchRefused(TOO_MANY_FILES) from None
    except Exception:  # noqa: BLE001
        raise SwitchRefused(NEXTCLOUD_UNREADABLE) from None
    rows = out["files"]
    if any(r["status"] == fm.S_ERROR for r in rows):
        raise SwitchRefused(NEXTCLOUD_UNREADABLE)
    if out["gone_changed"] or any(r["status"] not in fm.CLEAN_STATUSES for r in rows):
        raise SwitchRefused(REVERSE_NEEDED)
    return list(out["gone_in_nc"])


def _gone_files_limited(acl: Acl, project: str, deps: Deps) -> list[str]:
    """_gone_files for a rollback REQUEST: up to 300 paced reads in the caller's own request, so one at a time per project
    and no more often than a comparison (the same slot and cooldown pattern as _compare)."""
    key = (ROLLBACK, project)
    if deps.limits.blocked(key):
        raise SwitchRefused(TOO_SOON)
    with deps.limits.exclusive(key):
        deps.limits.block(key, COMPARE_COOLDOWN_S)
        return _gone_files(acl, project, deps)


def _gone_files(acl: Acl, project: str, deps: Deps) -> list[str]:
    """The files a rollback would bring back (deleted in Nextcloud, vault copy intact), for the preview and the binding."""
    return _require_nothing_newer_in_nextcloud(_vault_root(acl, project), project, deps, hold_lock=True)


def _rollback(acl: Acl, project: str, deps: Deps, gone_digest: object) -> dict:
    vault = _vault_root(acl, project)
    with vault_fs.vault_lock(vault):
        st = _standing(acl, project)
        _require_ready(st)
        if not st.active:
            raise SwitchRefused(NOT_ACTIVE)
        if not st.frozen:
            raise SwitchRefused(NOT_FROZEN)
        gone = _require_nothing_newer_in_nextcloud(vault, project, deps, hold_lock=False)
        if gone_digest != _gone_digest(gone):  # not the set of files the owner was shown
            raise SwitchRefused(EXPIRED)
        _flip(project, deps, activating=False)
        deps.reload()
    return {
        "active": False, "restored_from_vault": len(gone),
        "next": "Run search_reindex(project) as the owner so the search index follows the vault again; the vault copies were never touched.",
    }
