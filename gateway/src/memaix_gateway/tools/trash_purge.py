# SPDX-License-Identifier: AGPL-3.0-or-later
"""trash_purge: really delete a trashed object (trash phase 3; FEATURE-NEXTCLOUD-BACKEND.md
"Rensa soptunnan (purge)"). The only destructive part of the whole file feature, so it is built in
two halves that never meet in one call:

* `request_purge` (the MCP tool `trash_purge`): checks that the caller is an owner and that the entry
  may be purged, then QUEUES an action in the outbox and returns {pending, action_id, preview}. It has
  no way to delete (no `_confirmed` branch). Approval is human-only, in the web UI (server.py
  `_refuse_mcp_mail_approval`); the approved action reaches `execute_trash_purge` through
  outbox/execute.py.
* `purge_trash_entry`: the one deletion path, shared by the approved action and by the optional
  auto-purge (acl.yaml `trash_auto_purge: true`). It re-validates everything, claims the record
  atomically (active/pending_stale/purge_incomplete -> purging), deletes ONLY the entry folder
  `.trash/<stamp>-<16 hex>` (never `.trash` itself or a parent) through vault_purge (vault) or
  WebDavFilesAdapter.purge_trash (Nextcloud), and then marks the row `purged` (kept, for traceability).

Authorization is NOT in `purge_trash_entry`: the callers do it (owner when asked, owner again when
approving, the project flag for auto-purge).

The clock: `now` is the server's UTC clock. The earliest purge is max(purge_after,
deleted_at + PURGE_MIN_DAYS): both the stored purge_after and an independent constant, so a tampered row
cannot shorten the wait. No client value reaches it. Tests inject `now`; nothing else can.

Error strings are fixed text: never a path, a reason, an OS or HTTP error (they reach the client, the outbox
table and the audit log).
"""

from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

from ..acl import AccessDenied, Acl
from ..connectors.adapters.files_webdav import Redirected, TransportError
from ..trash_store import PURGE_MIN_DAYS, TrashStore
from . import nc_trash as nt
from . import vault_purge

logger = logging.getLogger(__name__)

TOOL = "trash_purge"
STORE_VAULT = "vault"
STORE_NEXTCLOUD = "nextcloud"
_STORE = "store"
_PENDING = "pending"  # the outbox status of a waiting action, the answer key, and the trash status of an unconfirmed delete
_TRASH_ID = "trash_id"
_PREVIEW_KEYS = ("original_path", "kind", "file_count", _STORE, "deleted_by", "deleted_at", "purge_after")
ACTION_TTL_HOURS = 24  # a purge request that nobody approved within a day is dead (fail closed in the executor)
AUTO_MARGIN = timedelta(hours=24)  # auto-purge waits this long after the 14 days
AUTO_BATCH = 50  # at most this many entries per auto-purge run
SYSTEM_PURGER = "system:auto-purge"
AUTO_FLAG = "trash_auto_purge"

_ISO = "%Y-%m-%dT%H:%M:%SZ"
_TRASH_PATH_RE = re.compile(r"\.trash/(\d{8}T\d{6}Z-[0-9a-f]{16})/(.+)", re.DOTALL | re.ASCII)  # ASCII: \d is [0-9]
_STAMP_LEN = 16  # YYYYMMDDTHHMMSSZ

WARNING = "Detta tar bort objektet permanent"
_MSG_NO_SUCH = nt._MSG_NO_SUCH_ENTRY
_MSG_BAD_RECORD = "the trash record is inconsistent; nothing was deleted"
_MSG_BUSY = "the entry is being processed by someone else; try again later"
_MSG_EXPIRED = "the purge request has expired or is not valid; ask for a new one"
_MSG_NOT_OWNER = "only a project owner may request or approve a purge"
_MSG_NOTHING = "the purge failed; nothing was deleted"
_MSG_INCOMPLETE = (
    "the purge failed half way: the content may be incomplete and cannot be restored; the entry stays listed, request the purge again"
)
_MSG_GONE_PENDING = "the object is not in the trash area (the delete may never have happened); the entry is kept"
_MSG_NO_BACKEND = "this storage cannot purge files"
_MSG_UNEXPECTED = "the purge failed"


class PurgeFailed(ValueError):
    """A purge that did not complete; `incomplete` says whether something may have been deleted."""

    def __init__(self, message: str, incomplete: bool) -> None:
        super().__init__(message)
        self.incomplete = incomplete


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(microsecond=0)


def _parse(iso: str) -> datetime:
    return datetime.strptime(iso, _ISO).replace(tzinfo=timezone.utc)


def earliest_purge(rec: dict) -> datetime:
    """The first moment this record may be purged: its purge_after, but never earlier than deleted_at + 14 days."""
    return max(_parse(rec["purge_after"]), _parse(rec["deleted_at"]) + timedelta(days=PURGE_MIN_DAYS))


# ------------------------------------------------------------------ validation

def entry_folder(rec: dict) -> str:
    """The unique entry folder name (`<stamp>-<id>`) of a record, after checking that its trash_path has exactly the
    form `.trash/<UTC stamp>-<this id>/<original path>`. Anything else (a forged or damaged record) raises."""
    try:
        match = _TRASH_PATH_RE.fullmatch(rec["trash_path"])
        if match is None:
            raise ValueError(_MSG_BAD_RECORD)
        unique, tail = match.group(1), match.group(2)
        datetime.strptime(unique[:_STAMP_LEN], "%Y%m%dT%H%M%SZ")
        ok = (
            nt._TRASH_ID_RE.fullmatch(rec["id"]) is not None and unique.endswith("-" + rec["id"])
            and "/" + tail == rec["original_path"] and rec[_STORE] in (STORE_VAULT, STORE_NEXTCLOUD)
        )
    except (KeyError, TypeError, ValueError):  # ValueError: not a date (its text names the value: never passed on)
        raise ValueError(_MSG_BAD_RECORD) from None
    if not ok:
        raise ValueError(_MSG_BAD_RECORD)
    return unique


def _check_age(rec: dict, now: datetime, margin: timedelta) -> None:
    when = earliest_purge(rec) + margin
    if now < when:
        raise ValueError(f"too early: this entry can be purged from {when.strftime(_ISO)} at the earliest")


def validate_purge(trash: TrashStore, project: str, trash_id, now: datetime, margin: timedelta = timedelta(0)) -> tuple[dict, str]:
    """(record, entry folder) of a purgeable entry of THIS project, else a fixed error. Another project's id is
    answered exactly like an unknown one."""
    if not isinstance(trash_id, str) or not nt._TRASH_ID_RE.fullmatch(trash_id):
        raise ValueError(_MSG_NO_SUCH)
    rec = trash.get_for_purge(project, trash_id, now)
    if rec is None:
        raise ValueError(_MSG_NO_SUCH)
    unique = entry_folder(rec)
    _check_age(rec, now, margin)
    return rec, unique


# ------------------------------------------------------------------ the request (MCP tool)

def preview_fields(rec: dict) -> dict:
    """What the approver sees: the object's identity, never its content."""
    return {**{key: rec[key] for key in _PREVIEW_KEYS}, "warning": WARNING}


_PREVIEW_TEMPLATE = (
    "Rensa permanent ur soptunnan: {original_path}\n"
    "Typ: {kind} ({file_count} filer), lager: {store}\n"
    "Raderad av {deleted_by} {deleted_at}\n"
    "Kan rensas tidigast: {purge_after}\n"
    "{warning}"
)


def preview_text(fields: dict) -> str:
    """The outbox preview (shown as plain text in the web UI)."""
    return _PREVIEW_TEMPLATE.format(**fields)


def _existing_request(outbox, project: str, trash_id: str, now: datetime) -> dict | None:
    for action in outbox.list([project], _PENDING):
        if action["tool"] != TOOL or action["args"].get(_TRASH_ID) != trash_id:
            continue
        try:
            alive = datetime.fromisoformat(action["expires_at"]) > now
        except (TypeError, ValueError):
            alive = False
        if alive:
            return action
    return None


def request_purge(
    acl: Acl, user_id: str, project: str, trash_id: str, *, _trash: TrashStore, _outbox, _now_fn: Callable[[], datetime] = _now,
) -> dict:
    """Validate and queue a purge for human approval. Deletes nothing."""
    acl.enforce(user_id, project, "owner")
    now = _now_fn()
    rec, _unique = validate_purge(_trash, project, trash_id, now)
    fields = preview_fields(rec)
    existing = _existing_request(_outbox, project, trash_id, now)
    action_id = existing["id"] if existing else _outbox.enqueue(
        user_id, project, TOOL, {_TRASH_ID: trash_id}, preview_text(fields), ttl_h=ACTION_TTL_HOURS,
    )
    return {_PENDING: True, "action_id": action_id, "preview": fields, "note": "Väntar på godkännande i webbgränssnittets utkorg"}


# ------------------------------------------------------------------ the deletion

def _vault_purge(rec: dict, unique: str, vault_root: Callable[[], Path]) -> bool:
    """True when the entry was deleted, False when it was already gone."""
    try:
        root = vault_root()
        return not vault_purge.purge_entry(root, unique).already_gone
    except vault_purge.PurgeError as exc:
        if exc.deleted:
            raise PurgeFailed(_MSG_INCOMPLETE, True) from None
        raise PurgeFailed(str(exc), False) from None
    except ValueError:
        raise PurgeFailed(_MSG_NOTHING, False) from None


def _nc_probe_gone(files, rec: dict) -> bool:
    """After a failed DELETE: True when the entry's content is certainly gone from the trash area."""
    try:
        return files.stat_trash(rec["trash_path"]) is None
    except Exception:  # noqa: BLE001 - the probe is best effort; unknown means "not certain"
        return False


def _nc_backend(nc_files: Callable[[], object]):
    """The Nextcloud backend, or PurgeFailed (nothing was sent)."""
    try:
        files = nc_files()
    except Exception:  # noqa: BLE001 - no backend (not linked, credentials): the text may name accounts
        logger.warning("trash purge: the Nextcloud backend could not be built")
        raise PurgeFailed(_MSG_NOTHING, False) from None
    if not hasattr(files, "purge_trash") or not hasattr(files, "stat_trash"):
        raise PurgeFailed(_MSG_NO_BACKEND, False)
    return files


def _delete_may_have_happened(exc: Exception, rec: dict) -> bool:
    """After a failed DELETE: False when nothing can have been removed (refused before any request, a redirect that was
    not followed, or an HTTP refusal of a single FILE, which is atomic); True otherwise (no answer, or a refused FOLDER delete that may have been partial)."""
    if isinstance(exc, (ValueError, Redirected)):
        return False
    if isinstance(exc, (TransportError, OSError)):
        return True
    return rec["kind"] != "file"


def _nc_purge(rec: dict, unique: str, nc_files: Callable[[], object]) -> bool:
    """True when the entry was deleted, False when it was already gone."""
    files = _nc_backend(nc_files)
    try:
        return bool(files.purge_trash(f".trash/{unique}"))
    except Exception as exc:  # noqa: BLE001 - adapter text (URLs) must not reach the client
        if _nc_probe_gone(files, rec):
            return True  # the DELETE did happen (answered too late): nothing is left to purge
        logger.warning("trash purge: the Nextcloud DELETE failed (%s)", type(exc).__name__)
        incomplete = _delete_may_have_happened(exc, rec)
        raise PurgeFailed(_MSG_INCOMPLETE if incomplete else _MSG_NOTHING, incomplete) from None


def _delete(rec: dict, unique: str, previous: str, vault_root: Callable[[], Path], nc_files: Callable[[], object]) -> None:
    """Delete the entry's folder in its store; PurgeFailed says whether something may be gone."""
    try:
        deleted = _vault_purge(rec, unique, vault_root) if rec[_STORE] == STORE_VAULT else _nc_purge(rec, unique, nc_files)
    except PurgeFailed:
        raise
    except Exception:  # noqa: BLE001 - a bug must not leave the claim hanging, and says nothing about paths
        logger.exception("trash purge: unexpected error")
        raise PurgeFailed(_MSG_INCOMPLETE, True) from None
    if not deleted and previous == _PENDING:
        # The object was never confirmed in the trash (a MOVE left uncertain): "gone" may only mean it never arrived,
        # and the original may still be at its old path. Never record that as purged.
        raise PurgeFailed(_MSG_GONE_PENDING, False)


def purge_trash_entry(
    trash: TrashStore, project: str, trash_id: str, *, purged_by: str, vault_root: Callable[[], Path],
    nc_files: Callable[[], object], now: datetime | None = None, margin: timedelta = timedelta(0),
) -> dict:
    """The one deletion path. Re-validates, claims atomically, deletes only the entry folder, records `purged`.
    Authorization is the caller's job. Raises ValueError with fixed text."""
    when = now or _now()
    rec, unique = validate_purge(trash, project, trash_id, when, margin)
    claim = trash.claim_purge(project, trash_id, when, margin)
    if claim is None:
        raise ValueError(_MSG_BUSY)
    previous, stamp = claim
    try:
        _delete(rec, unique, previous, vault_root, nc_files)
    except PurgeFailed as failed:
        trash.settle_purge(project, trash_id, stamp, incomplete=failed.incomplete, previous=previous)
        raise ValueError(str(failed)) from None
    except BaseException:
        trash.settle_purge(project, trash_id, stamp, incomplete=True, previous=previous)  # interrupted: unknown state
        raise
    if not trash.finish_purge(project, trash_id, stamp, purged_by):
        logger.error("trash purge: the claim was lost before the entry could be marked purged")
    return {"purged": True, _TRASH_ID: trash_id, _STORE: rec[_STORE], "kind": rec["kind"], "file_count": rec["file_count"]}


# ------------------------------------------------------------------ the approved action

def execute_trash_purge(
    acl: Acl, project: str, trash_id: str, *, approved_by, expires_at, trash: TrashStore, vault_root: Callable[[], Path],
    nc_files: Callable[[], object], now: datetime | None = None,
) -> dict:
    """What an approved outbox action runs (via outbox/execute.py): the request must still be alive (24 h), the
    approver must be an owner of the project, then purge_trash_entry. Fails closed on anything missing or odd."""
    when = now or _now()
    try:
        if not isinstance(approved_by, str) or not approved_by or datetime.fromisoformat(expires_at) <= when:
            raise ValueError(_MSG_EXPIRED)
    except (TypeError, ValueError):
        raise ValueError(_MSG_EXPIRED) from None
    try:
        acl.enforce(approved_by, project, "owner")
    except AccessDenied:
        raise ValueError(_MSG_NOT_OWNER) from None
    return purge_trash_entry(
        trash, project, trash_id, purged_by=approved_by, vault_root=vault_root, nc_files=nc_files, now=when,
    )


# ------------------------------------------------------------------ automatic purge (optional, off by default)

def auto_purge_enabled(acl: Acl, project: str) -> bool:
    """True only for a real YAML boolean `trash_auto_purge: true`. Anything else ("true", 1, a list) is OFF (fail closed)."""
    return acl.resource(project, AUTO_FLAG) is True


def warn_about_bad_flags(acl: Acl) -> list[str]:
    """Log (and return the project names) where trash_auto_purge is neither true, false nor missing: those stay OFF."""
    bad = [p for p in sorted(acl.projects) if acl.resource(p, AUTO_FLAG) is not None and not isinstance(acl.resource(p, AUTO_FLAG), bool)]
    for project in bad:
        logger.warning("%s in acl.yaml for project %s is not true or false: auto-purge stays OFF for it", AUTO_FLAG, project)
    return bad


def _auto_purge_one(trash: TrashStore, project: str, rec: dict, now: datetime, backends: Callable[[str], tuple], audit) -> bool:
    vault_root, nc_files = backends(project)
    try:
        purge_trash_entry(
            trash, project, rec["id"], purged_by=SYSTEM_PURGER, vault_root=vault_root, nc_files=nc_files, now=now, margin=AUTO_MARGIN,
        )
        ok, detail = True, ""
    except ValueError as exc:
        ok, detail = False, str(exc)
    except Exception:  # noqa: BLE001 - one entry must never stop the run
        logger.exception("auto-purge: unexpected error")
        ok, detail = False, _MSG_UNEXPECTED
    _safe_audit(audit, project, ok, detail)
    return ok


def _safe_audit(audit, project: str, ok: bool, detail: str) -> None:
    try:
        audit.log(SYSTEM_PURGER, project, TOOL, ok, detail)
    except Exception:  # noqa: BLE001 - the audit must not stop the run either
        logger.exception("auto-purge: the audit entry could not be written")


def auto_purge_run(acl: Acl, trash: TrashStore, backends: Callable[[str], tuple], audit, now: datetime | None = None) -> int:
    """One auto-purge run: for every project with `trash_auto_purge: true`, purge entries due for more than 24 h beyond
    the 14 days (active or pending_stale), at most AUTO_BATCH in total. Never raises. Returns the number purged."""
    when = now or _now()
    budget, purged = AUTO_BATCH, 0
    for project in sorted(acl.projects):
        if budget <= 0:
            break
        if not auto_purge_enabled(acl, project):
            continue
        try:
            records = trash.auto_purge_candidates(project, when, AUTO_MARGIN, budget)
        except Exception:  # noqa: BLE001 - a broken database must not kill the loop
            logger.exception("auto-purge: candidates could not be read")
            continue
        budget -= len(records)
        purged += sum(_auto_purge_one(trash, project, rec, when, backends, audit) for rec in records)
    return purged


DEFAULT_TICK_SECONDS = 3600  # every 60 minutes


def _backends_for(acl: Acl, backends_fn: Callable[[Acl, str], tuple]) -> Callable[[str], tuple]:
    def for_project(project: str) -> tuple:
        return backends_fn(acl, project)

    return for_project


async def auto_purge_loop(
    acl_fn: Callable[[], Acl], trash_fn: Callable[[], TrashStore], backends_fn: Callable[[Acl, str], tuple], audit_fn: Callable[[], object],
    *, tick_seconds: int = DEFAULT_TICK_SECONDS, now_fn: Callable[[], datetime] | None = None,
) -> None:
    """Background loop (server_http.py, "Bakgrundsloopar i lifespan"): every *tick_seconds*, run auto_purge_run in a worker
    thread (it does blocking storage calls). A tick that raises is logged and the next one still runs; the loop only
    ends when it is cancelled. The ACL is read again every tick, so a flag changed in acl.yaml takes effect without a restart.
    At the first tick it warns about every project whose trash_auto_purge is neither true nor false."""
    import asyncio

    warned = False
    while True:
        try:
            acl = acl_fn()
            if not warned:
                warn_about_bad_flags(acl)
                warned = True
            await asyncio.to_thread(auto_purge_run, acl, trash_fn(), _backends_for(acl, backends_fn), audit_fn(), now_fn() if now_fn else None)
        except Exception:  # noqa: BLE001 - a failing tick must never end the loop
            logger.exception("trash auto-purge tick failed")
        await asyncio.sleep(tick_seconds)
