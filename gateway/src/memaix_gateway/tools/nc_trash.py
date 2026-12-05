# SPDX-License-Identifier: AGPL-3.0-or-later
"""nc_files_move / nc_files_delete / trash_list / trash_restore -- moving and
"deleting" Nextcloud files without ever destroying data (FEATURE-NEXTCLOUD-
BACKEND.md "Flytt, radering och soptunna", phase 1).

nc_files_delete never deletes: it revokes every share on it, moves the
object to ``.trash/<UTC stamp>-<trash_id>/<original path>`` in the same
account and records it in the TrashStore. Nothing here (or in the adapter) can
issue a WebDAV DELETE. Error strings are fixed text: never a path, a reason, a
server URL or file content (the text reaches the client and the audit log).
"""

from __future__ import annotations

import logging
import re
import secrets
import unicodedata
from datetime import datetime, timezone

from .. import vault_fs
from ..acl import AccessDenied, Acl
from ..connectors.adapters.files_webdav import (
    MAX_PATH_CHARS,
    SEARCH_MAX_BYTES,
    AdapterError,
    NotFound,
    TargetExists,
    TransportError,
    TreeTooLarge,
    clean_path,
)
from ..trash_store import STATUS_PENDING, STATUS_RESTORING
from ..web.api.upload_content import check_rename

logger = logging.getLogger(__name__)

STORE_NAME = "nextcloud"

# --- Protected paths (a rule adopted from the spec's points 4 and 7; change it here) ----
# A path is protected when its FIRST component is one of these, or when any
# component's file name matches one of the patterns. Compared case/unicode-folded.
# Moving or deleting a protected path (source or destination) needs protected=True.
PROTECTED_FIRST_COMPONENTS: frozenset[str] = frozenset({"decisions", "agent"})
PROTECTED_NAME_PATTERNS: tuple[re.Pattern[str], ...] = (re.compile(r"-approved"), re.compile(r"-draft-\d"))

# Writing over an EXISTING protected file (files_write, nc_files_write, nc_files_write_binary) without protected=true.
PROTECTED_OVERWRITE_MSG = (
    "protected path: this file already exists; pass protected=true to overwrite it "
    "(new files in decisions/ and agent/ can be created without the flag)"
)

MAX_REASON_CHARS = 500
MAX_LIST_LIMIT = 500
SAMPLE_SIZE = 20
_TRASH_ID_RE = re.compile(r"[0-9a-f]{16}")

# Reference scan (best effort): at most this many files read / hits kept.
# Deliberately small: every file read and every folder listed is one HTTP call.
REF_MAX_FILES = 100
REF_MAX_FOLDERS = 100
REF_MAX_HITS = 20
REF_MAX_CONSIDERED = 2000
# Counting a folder tree (delete count / dry run, protected-file check on a folder move):
# at most this many folders listed (one PROPFIND each), besides the 10 000-entry cap.
DELETE_MAX_FOLDERS = 500
REF_TEXT_SUFFIXES = frozenset({".md", ".txt", ".json", ".yaml", ".yml", ".csv", ".html", ".htm", ".xml", ".org", ".rst", ".tex"})


# ------------------------------------------------------------------ helpers

def _flag(value, name: str) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f"{name} must be true or false")
    return value


def _nfc_parts(rel: str) -> list[str]:
    return [unicodedata.normalize("NFC", c) for c in rel.split("/")]


def _folded_parts(rel: str) -> list[str]:
    return [vault_fs._fold(c) for c in rel.split("/")]


def _matches_name_pattern(rel: str) -> bool:
    return any(p.search(c) for c in _folded_parts(rel) for p in PROTECTED_NAME_PATTERNS)


def is_protected(rel: str) -> bool:
    """True if *rel* (a validated "a/b/c" path) needs protected=True."""
    return _folded_parts(rel)[0] in PROTECTED_FIRST_COMPONENTS or _matches_name_pattern(rel)


def _require_protected_ok(paths: list[str], protected: bool) -> bool:
    """True when a protected path is involved (and was confirmed); raises when it was not."""
    involved = any(is_protected(p) for p in paths)
    if involved and not protected:
        raise ValueError("protected path: pass protected=true to confirm this change")
    return involved


def _supports(files, *methods: str) -> None:
    if not all(hasattr(files, m) for m in methods):
        raise ValueError("this files backend cannot move or trash files")


_MSG_NOT_FOUND = "not found"
_MSG_NO_SUCH_ENTRY = "no such trash entry"
TOO_LARGE_MSG = "too_large: folder holds too many entries (limit 10000) or sub-folders (limit 500); handle it in smaller parts"
MOVE_TOO_LARGE_MSG = (
    "too_large: folder holds too many entries (limit 10000) or sub-folders (limit 500), too large to check for protected "
    "files; move its contents in parts or ask an owner to raise the limit"
)


class UncertainOutcome(ValueError):
    """A move, delete or restore whose outcome is unknown (the storage did not answer). Same text as a
    plain ValueError; the class lets the file event log tell it from a refusal. Never repeated."""


def _storage_error(exc: Exception) -> ValueError | None:
    """The fixed ValueError for an adapter error, or None for anything else."""
    if isinstance(exc, NotFound):
        return ValueError(_MSG_NOT_FOUND)
    if isinstance(exc, TargetExists):
        return ValueError("destination already exists")
    if isinstance(exc, TreeTooLarge):
        return ValueError(TOO_LARGE_MSG)
    if isinstance(exc, AdapterError):
        return ValueError(str(exc))
    return None


def _storage(fn, *args, **kwargs):
    """Run an adapter call; map its errors to fixed ValueErrors."""
    try:
        return fn(*args, **kwargs)
    except Exception as exc:
        mapped = _storage_error(exc)
        if mapped is None:
            raise
        raise mapped from None


def _uncertain(exc: Exception) -> bool:
    """True when a failed MOVE may nevertheless have been carried out: the storage
    did not answer (timeout, connection loss). An HTTP answer (any AdapterError
    that is not a TransportError), a refusal before the request was sent
    (ValueError) or a bug in our own code is a definite "no"."""
    return isinstance(exc, (TransportError, OSError))


def _is_owner(acl: Acl, user: str, project: str) -> bool:
    try:
        acl.enforce(user, project, "owner")
    except AccessDenied:
        return False
    return True


def _slash(rel: str) -> str:
    return "/" + rel


SHARE_KINDS = ("public", "user", "group", "email", "other")


def _share_summary(shares: list[dict]) -> dict:
    """Counts only (total and per kind) and expiry dates; never a token or URL."""
    per_kind = {k: sum(1 for s in shares if s.get("kind", "other") == k) for k in SHARE_KINDS}
    return {"count": len(shares), **per_kind, "expires": sorted({s["expires"] for s in shares if s.get("expires")})}


def _clean_reason(reason) -> str:
    if not isinstance(reason, str) or not reason.strip():
        raise ValueError("reason is required (1-500 characters)")
    text = reason.strip()
    if len(text) > MAX_REASON_CHARS:
        raise ValueError("reason is too long (max 500 characters)")
    return text


def _page_int(value, name: str, low: int, high: int | None) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value < low or (high is not None and value > high):
        raise ValueError(f"{name} is out of range")
    return value


# --------------------------------------------------------------- the trash move

def _revoke_shares(files, rel: str, kind: str) -> list[dict]:
    """Revoke EVERY share (public link, e-mail link, user, group, other) on the
    object and below it, for a folder; a share would otherwise follow the file
    into .trash and keep it readable. Shares of the parent folder are not
    touched. Aborts BEFORE anything is moved if the listing fails; if a
    revocation fails half-way, says exactly how many were revoked."""
    shares = _storage(files.list_shares, rel, subfiles=kind == "dir")
    for done, share in enumerate(shares):
        try:
            files.delete_share(share["id"])
        except Exception:  # noqa: BLE001 - adapter/requests text must not reach the client
            raise ValueError(
                f"{done} of {len(shares)} share links were revoked, then revoking failed; "
                "nothing was moved or deleted; try again"
            ) from None
    return shares


def _move_back(files, trash_path: str, rel: str) -> bool:
    try:
        files.restore_from_trash(trash_path, rel)
    except Exception as exc:  # noqa: BLE001
        logger.exception("moving the object back out of the trash failed")
        # A timeout can follow a move that did happen: ask the storage before saying it failed.
        return _probe_move(lambda: files.stat_trash(trash_path), lambda: files.stat(rel), uncertain=_uncertain(exc)) == MOVED
    return True


def _discard_pending(trash, project: str, trash_id: str) -> None:
    """Best effort: a pending row that stays behind is shown as pending_stale and
    cleaned up by trash_restore, so a failure here is logged, not raised."""
    try:
        trash.discard_pending(project, trash_id)
    except Exception:  # noqa: BLE001
        logger.exception("could not drop the pending trash record")


def _recheck_shares(files, trash, project: str, trash_id: str, rel: str, trash_path: str, kind: str) -> list[dict]:
    """After the MOVE: list every share on the object at its new place and
    revoke any that are left (a link made in the meantime, or one the first
    listing missed). If that cannot be verified or done, the object goes back
    (fail closed) and the delete is refused."""
    try:
        late = files.list_trash_shares(trash_path, subfiles=kind == "dir")
        for share in late:
            files.delete_share(share["id"])
    except Exception:  # noqa: BLE001 - adapter/requests text must not reach the client
        logger.exception("share links could not be verified after the move")
        if _move_back(files, trash_path, rel):
            _discard_pending(trash, project, trash_id)
            raise ValueError(
                "share links could not be verified or revoked after the move; "
                "the object was moved back and nothing was deleted; try again"
            ) from None
        raise ValueError(
            "share links could not be verified or revoked after the move and the move back failed: "
            "the object is in the trash area; ask an admin"
        ) from None
    return late


MOVED, NOT_MOVED, GONE, UNKNOWN = "moved", "not_moved", "gone", "unknown"


def _probe_move(stat_src, stat_dst, *, uncertain: bool = False, dst_unique: bool = False) -> str:
    """What a MOVE that ended in an error actually did, read from the storage.
    Target there and source gone -> moved. Target there and source too -> unknown
    (moved, or the target was there before), except when the target is a unique
    path the server built (dst_unique: the trash): then it was moved. Target
    absent: source there -> not moved, source gone -> the object vanished.
    uncertain=True (the MOVE got no HTTP answer, so the server may still be
    working on it or finish later): "target absent" proves nothing, so the answer
    is unknown. The storage does not answer -> unknown."""
    try:
        src, dst = stat_src(), stat_dst()
    except Exception:  # noqa: BLE001
        return UNKNOWN
    if dst is not None:
        return MOVED if src is None or dst_unique else UNKNOWN
    if uncertain:
        return UNKNOWN
    return NOT_MOVED if src is not None else GONE


def _move_to_trash(files, trash, project: str, trash_id: str, rel: str, trash_path: str, revoked: int) -> None:
    """MOVE to the trash. The pending record already exists: it is dropped only
    when the MOVE certainly did not happen, and kept when that is unknown."""
    try:
        files.move_to_trash(rel, trash_path)
    except Exception as exc:  # noqa: BLE001 - fixed message only
        state = _probe_move(
            lambda: files.stat(rel), lambda: files.stat_trash(trash_path), uncertain=_uncertain(exc), dst_unique=True,
        )
        if state == MOVED:
            return  # the move happened despite the error: carry on and activate the record
        shares = f"{revoked} share links were revoked; " if revoked else ""
        if state == UNKNOWN:
            raise UncertainOutcome(
                f"{shares}the move to the trash may or may not have happened (the state is uncertain); "
                "a pending trash entry was kept (see trash_list); check the file before trying again, or ask an admin"
            ) from None
        _discard_pending(trash, project, trash_id)
        if state == GONE:
            raise ValueError(_MSG_NOT_FOUND) from None
        raise ValueError(f"{shares}the move to the trash failed; nothing was moved") from None


def _activate(files, trash, project: str, trash_id: str, rel: str, trash_path: str, revoked: list[dict]) -> dict:
    """Make the pending record active. If that fails the object goes back (the
    pending record, if it cannot be dropped, is cleaned up by trash_restore)."""
    try:
        rec = trash.activate(project, trash_id, _share_summary(revoked))
        if rec is not None:
            return rec
        logger.error("the pending trash record was gone before it could be activated")
    except Exception:  # noqa: BLE001 - DB text must not reach the client
        logger.exception("trash record could not be activated")
    if not _move_back(files, trash_path, rel):
        raise ValueError(
            "the deletion could not be recorded and the rollback failed: the object is in the trash area; ask an admin"
        ) from None
    _discard_pending(trash, project, trash_id)
    raise ValueError("the deletion could not be recorded; the move was rolled back (revoked share links stay revoked)")


def _trash_object(files, trash, *, project: str, user: str, client_id: str, rel: str, kind: str, count: int, reason: str) -> dict:
    """Steps 2-4 of a delete: revoke shares, MOVE to .trash, record. The caller
    has already counted and validated (step 1). The trash record is written as
    pending BEFORE the MOVE (a MOVE the server finishes after the client gave up
    must never leave an object in .trash without a record) and becomes active
    once the MOVE is confirmed."""
    trash_id = secrets.token_hex(8)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    trash_path = f".trash/{stamp}-{trash_id}/{rel}"
    if len(trash_path) > MAX_PATH_CHARS:  # before any side effect: no share is revoked, nothing is moved
        raise ValueError("path too long to move to the trash (limit 1024 characters in the trash area)")
    _storage(files.prepare_trash_move, rel, trash_path)  # Destination built, trash folders made: still no side effect on the data
    revoked = _revoke_shares(files, rel, kind)
    try:
        trash.add(
            trash_id=trash_id, project=project, store=STORE_NAME, original_path=_slash(rel), trash_path=trash_path, kind=kind,
            file_count=count, deleted_by=user, client_id=client_id, reason=reason, shares_revoked=_share_summary(revoked),
            status=STATUS_PENDING,
        )
    except Exception:  # noqa: BLE001 - DB text must not reach the client
        logger.exception("pending trash record could not be written")
        shares = f"{len(revoked)} share links were revoked; " if revoked else ""
        raise ValueError(f"{shares}the deletion could not be recorded; nothing was moved") from None
    _move_to_trash(files, trash, project, trash_id, rel, trash_path, len(revoked))
    revoked = revoked + _recheck_shares(files, trash, project, trash_id, rel, trash_path, kind)
    return _activate(files, trash, project, trash_id, rel, trash_path, revoked)


# ------------------------------------------------------------------ nc_files_delete

def _walk_files(files, rel: str, too_large: str = TOO_LARGE_MSG) -> list[str]:
    """Every file path below folder *rel*, with hard caps (10 000 entries,
    DELETE_MAX_FOLDERS folders). Over a cap: a fixed error, never a short list."""
    try:
        tree = files.walk_tree(rel, max_folders=DELETE_MAX_FOLDERS)
    except TreeTooLarge:
        raise ValueError(too_large) from None
    except Exception as exc:
        mapped = _storage_error(exc)
        if mapped is None:
            raise
        raise mapped from None
    return sorted(e["path"] for e in tree if e["type"] == "file")


def _count_target(files, rel: str) -> tuple[str, list[str]]:
    """(kind, file paths) of the target; a folder is walked with a hard cap."""
    st = _storage(files.stat, rel)
    if st is None:
        raise ValueError(_MSG_NOT_FOUND)
    if st["type"] == "file":
        return "file", [rel]
    return "dir", _walk_files(files, rel)


def nc_files_delete(
    acl: Acl, user_id: str, project: str, path: str, reason: str, recursive: bool = False,
    expected_count: int | None = None, protected: bool = False, *, _files, _trash, _client_id: str = "",
) -> dict:
    """Move a file or folder to the project's trash (never a real delete)."""
    acl.enforce(user_id, project, "collaborator")
    text = _clean_reason(reason)
    _flag(recursive, "recursive")
    _flag(protected, "protected")
    if expected_count is not None and (not isinstance(expected_count, int) or isinstance(expected_count, bool) or expected_count < 0):
        raise ValueError("expected_count must be a non-negative integer")
    _supports(_files, "stat", "walk_tree", "list_shares", "list_trash_shares", "delete_share", "move_to_trash", "restore_from_trash", "stat_trash")
    rel = clean_path(path)
    _require_protected_ok([rel], protected)
    kind, paths = _count_target(_files, rel)
    if kind == "dir":
        if any(_matches_name_pattern(p) for p in paths) and not protected:
            raise ValueError("protected files inside this folder: pass protected=true to confirm this change")
        if not (recursive and expected_count == len(paths)):
            return {
                "deleted": False, "count": len(paths), "sample": [_slash(p) for p in paths[:SAMPLE_SIZE]],
                "needs": f"recursive=true and expected_count={len(paths)}",
            }
    rec = _trash_object(
        _files, _trash, project=project, user=user_id, client_id=_client_id, rel=rel, kind=kind, count=len(paths), reason=text,
    )
    return {"deleted": True, **rec}


# ------------------------------------------------------------------ nc_files_move

def _scan_ok(entry: dict, rel: str) -> bool:
    p = entry["path"]
    if entry["type"] != "file" or p == rel or p.startswith(rel + "/"):
        return False
    if not any(p.lower().endswith(s) for s in REF_TEXT_SUFFIXES):
        return False
    return entry["size"] is not None and entry["size"] < SEARCH_MAX_BYTES


def _scan_references(files, rel: str) -> dict:
    """Best effort: text files that mention the old path. Capped; partial=True
    when a cap was hit or a listing/read failed."""
    hits: list[str] = []
    read = considered = 0
    partial = False
    try:
        for entry in files.iter_tree("/", allow_root=True, max_folders=REF_MAX_FOLDERS):
            considered += 1
            if considered > REF_MAX_CONSIDERED or read >= REF_MAX_FILES or len(hits) >= REF_MAX_HITS:
                partial = True
                break
            if not _scan_ok(entry, rel):
                continue
            read += 1
            try:
                text = files.read_file(_slash(entry["path"]))
            except Exception:  # noqa: BLE001
                partial = True
                continue
            if rel in text:
                hits.append(_slash(entry["path"]))
    except Exception:  # noqa: BLE001
        partial = True
    return {"checked": True, "files": hits, "partial": partial}


def _plan_move(files, src: str, dst: str, overwrite: bool, protected: bool) -> tuple[str, bool, bool]:
    """Validate a move; returns (kind, protected_involved, target_exists)."""
    if _nfc_parts(src) == _nfc_parts(dst):
        raise ValueError("source and destination are the same")  # same object (a unicode-form difference only)
    # Nextcloud is case sensitive, so "Rapport.md" -> "rapport.md" and "d" -> "D/sub" are real moves.
    # "Inside" is a real prefix of WHOLE path components (NFC, case kept). On a case-insensitive
    # storage the server itself refuses a move into its own subtree and the state check sees nothing moved.
    fs, fd = _nfc_parts(src), _nfc_parts(dst)
    if len(fd) > len(fs) and fd[: len(fs)] == fs:
        raise ValueError("the destination is inside the source folder")
    involved = _require_protected_ok([src, dst], protected)
    src_stat = _storage(files.stat, src)
    if src_stat is None:
        raise ValueError(_MSG_NOT_FOUND)
    if src_stat["type"] == "dir" and any(_matches_name_pattern(p) for p in _walk_files(files, src, MOVE_TOO_LARGE_MSG)):
        # Same rule as delete: a protected file anywhere inside the folder needs the flag. The result
        # reports protected=True so the undo (which replays it) carries the flag too.
        if not protected:
            raise ValueError("protected files inside this folder: pass protected=true to confirm this change")
        involved = True
    dst_stat = _storage(files.stat, dst)
    if dst_stat is not None:
        if not overwrite:
            raise ValueError("destination already exists; pass overwrite=true to move the old one to the trash first")
        if src_stat["type"] != "file" or dst_stat["type"] != "file":
            raise ValueError("overwrite only replaces a file with a file")
    return src_stat["type"], involved, dst_stat is not None


def _fixed(exc: Exception, text: str) -> ValueError:
    """The error to show: adapter errors become their fixed text, our own ValueErrors
    pass through, anything else becomes the given fixed text."""
    mapped = _storage_error(exc)
    if mapped is not None:
        return mapped
    return exc if isinstance(exc, ValueError) else ValueError(text)


def _settle_failed_move(files, src: str, dst: str, exc: Exception, replaced: str | None) -> None:
    """The MOVE raised: decide from the storage what really happened. Returns
    (so the caller reports success) only when the object is at the target."""
    state = _probe_move(lambda: files.stat(src), lambda: files.stat(dst), uncertain=_uncertain(exc))
    if state == MOVED:
        return
    note = "; the previous destination is in the trash and can be restored" if replaced else ""
    if state == GONE:
        raise ValueError(f"not found{note}") from None
    if state == NOT_MOVED:
        raise ValueError(f"{_fixed(exc, 'the move failed')}{note}") from None
    raise UncertainOutcome(
        f"the move may or may not have happened (the state is uncertain); check the files before trying again{note}"
    ) from None


def nc_files_move(
    acl: Acl, user_id: str, project: str, from_path: str, to_path: str, overwrite: bool = False,
    check_references: bool = False, protected: bool = False, *, _files, _trash, _client_id: str = "",
) -> dict:
    """Move or rename a file or folder. Never overwrites silently: with
    overwrite=true the old target goes to the trash first."""
    acl.enforce(user_id, project, "collaborator")
    _flag(overwrite, "overwrite")
    _flag(check_references, "check_references")
    _flag(protected, "protected")
    _supports(
        _files, "stat", "walk_tree", "list_shares", "list_trash_shares", "delete_share", "move", "move_to_trash",
        "restore_from_trash", "stat_trash", "iter_tree",
    )
    src, dst = clean_path(from_path), clean_path(to_path)
    kind, involved, target_exists = _plan_move(_files, src, dst, overwrite, protected)
    if kind == "file":
        check_rename(src, dst)  # a file keeps its type: the new name must not claim content nobody checked
    shares = _share_summary(_storage(_files.list_shares, src, subfiles=kind == "dir"))
    refs = _scan_references(_files, src) if check_references else {"checked": False, "files": [], "partial": False}
    replaced = None
    if target_exists:
        replaced = _trash_object(
            _files, _trash, project=project, user=user_id, client_id=_client_id, rel=dst, kind="file", count=1,
            reason="replaced by nc_files_move overwrite=true",
        )["trash_id"]
    try:
        _files.move(src, dst)
    except Exception as exc:  # noqa: BLE001 - mapped to fixed text below
        _settle_failed_move(_files, src, dst, exc, replaced)
    return {
        "moved": True, "from": _slash(src), "to": _slash(dst), "kind": kind, "protected": involved,
        "shares": shares, "references": refs, "replaced_trash_id": replaced,
    }


# ------------------------------------------------------------- trash_list / restore

def trash_list(
    acl: Acl, user_id: str, project: str, limit: int = 100, offset: int = 0, include_purged: bool = False, *, _trash,
) -> list[dict]:
    """This project's trash entries only: active ones, plus stale ones (a restore or a delete left
    in an uncertain state for more than 5 minutes), marked in status. Each says purge_eligible. The
    owner also sees entries a purge left incomplete, and with include_purged=true the purged ones
    (kept as records); anyone else asking for include_purged is refused."""
    acl.enforce(user_id, project, "collaborator")
    lim = _page_int(limit, "limit", 1, MAX_LIST_LIMIT)
    off = _page_int(offset, "offset", 0, None)
    purged = _flag(include_purged, "include_purged")
    owner = _is_owner(acl, user_id, project)
    if purged and not owner:
        raise AccessDenied("only the project owner may list purged entries")
    return _trash.list_active(project, lim, off, include_incomplete=owner, include_purged=purged)


def _owned_record(acl: Acl, user: str, project: str, trash_id, trash, store: str = STORE_NAME) -> dict:
    """The active record of *store* for this project and id that this user may restore."""
    if not isinstance(trash_id, str) or not _TRASH_ID_RE.fullmatch(trash_id):
        raise ValueError(_MSG_NO_SUCH_ENTRY)
    rec = trash.get_active(project, trash_id)
    if rec is None or rec["store"] != store:
        raise ValueError(_MSG_NO_SUCH_ENTRY)
    if rec["deleted_by"] != user and not _is_owner(acl, user, project):
        raise AccessDenied("only the project owner or the person who deleted it may restore this")
    return rec


def _restore_target(rec: dict, to_path: str | None) -> str:
    if to_path is None:
        return clean_path(rec["original_path"])
    dest = clean_path(to_path)
    if is_protected(dest):
        raise ValueError("cannot restore into a protected path")
    if rec.get("kind") != "dir":  # a file keeps its type, as in nc_files_move (fail closed: anything but a folder)
        check_rename(rec["original_path"], dest)
    return dest


def _revoke_late_shares(files, rec: dict) -> None:
    """A pending entry never got its after-MOVE share check: do it before the
    object leaves the trash. Fail closed (nothing is claimed or moved)."""
    try:
        for share in files.list_trash_shares(rec["trash_path"], subfiles=rec["kind"] == "dir"):
            files.delete_share(share["id"])
    except Exception:  # noqa: BLE001 - adapter/requests text must not reach the client
        logger.exception("share links on a pending trash entry could not be verified")
        raise ValueError("share links on the trashed object could not be verified or revoked; nothing was restored; try again") from None


def _reconcile_missing(trash, project: str, user: str, rec: dict, dest: str, dest_stat: dict | None) -> dict | None:
    """The trash object is gone. A restore that moved it but never recorded it
    (restoring, state unknown at the time) is finished when the object is at the
    target. Returns the result of a finished restore, else None. (A pending entry
    is never dropped on the strength of "the source is still there": a slow
    server-side MOVE may land in the trash later.)"""
    if rec["status"] == STATUS_RESTORING and dest_stat is not None and dest_stat["type"] == rec["kind"]:
        if trash.claim_restore(project, rec["id"]):
            trash.finish_restore(project, rec["id"], user)
            return _restored(rec, dest)
    return None


def _restored(rec: dict, dest: str) -> dict:
    out = {"restored": True, "trash_id": rec["id"], "path": _slash(dest), "kind": rec["kind"]}
    if rec["store"] != STORE_NAME:
        return out  # the vault has no shares
    return {**out, "shares_restored": False, "note": "no share links of any kind are restored; create new ones with nc_share_link"}


def _restore_preflight(_trash, project: str, user_id: str, rec: dict, dest: str, dest_stat: dict | None, in_trash: bool) -> dict | None:
    """The checks before a restore moves anything: the finished result when the
    move had in fact already happened, None when it may proceed, else raises."""
    if not in_trash:
        done = _reconcile_missing(_trash, project, user_id, rec, dest, dest_stat)
        if done is not None:
            return done
    if not in_trash and rec["status"] == STATUS_PENDING:
        raise ValueError("the object is not in the trash area (the move may never have happened); the entry is kept")
    if dest_stat is not None:
        raise ValueError("destination is occupied; pass another to_path")
    if not in_trash:
        raise ValueError("the trashed object is missing from storage")
    return None


def _restore_failure(_files, rec: dict, dest: str, exc: Exception) -> tuple[Exception | None, bool]:
    """After restore_from_trash raised: (the error to raise or None when the move
    in fact happened, True when the entry's fate is settled and the claim is kept)."""
    state = _probe_move(lambda: _files.stat_trash(rec["trash_path"]), lambda: _files.stat(dest), uncertain=_uncertain(exc))
    if state == UNKNOWN:
        # keep the claim: it turns "stale" after 5 minutes and can then be retried
        return UncertainOutcome(
            "the restore may or may not have happened (the state is uncertain); "
            "check the files before trying again, or ask an admin"
        ), True
    if state == GONE:
        return ValueError(_MSG_NOT_FOUND), False
    if state == NOT_MOVED:
        return _fixed(exc, "the restore failed; nothing was moved"), False
    return None, False


def trash_restore(acl: Acl, user_id: str, project: str, trash_id: str, to_path: str | None = None, *, _files, _trash) -> dict:
    """Move a trashed object back (same bytes). No shares are restored."""
    acl.enforce(user_id, project, "collaborator")
    _supports(_files, "stat", "stat_trash", "restore_from_trash", "list_trash_shares", "delete_share")
    rec = _owned_record(acl, user_id, project, trash_id, _trash)
    dest = _restore_target(rec, to_path)
    dest_stat = _storage(_files.stat, dest)
    in_trash = _storage(_files.stat_trash, rec["trash_path"]) is not None
    done = _restore_preflight(_trash, project, user_id, rec, dest, dest_stat, in_trash)
    if done is not None:
        return done
    if rec["status"] == STATUS_PENDING:
        _revoke_late_shares(_files, rec)
    if not _trash.claim_restore(project, rec["id"]):
        raise ValueError(_MSG_NO_SUCH_ENTRY)
    settled = False  # True once the entry's fate is decided; until then the claim is released on ANY exit
    try:
        try:
            _files.restore_from_trash(rec["trash_path"], dest)
        except Exception as exc:  # noqa: BLE001 - mapped to fixed text below
            error, settled = _restore_failure(_files, rec, dest, exc)
            if error is not None:
                raise error from None
        settled = True
        _trash.finish_restore(project, rec["id"], user_id)
    finally:
        if not settled:
            _trash.release_restore(project, rec["id"])
    return _restored(rec, dest)
