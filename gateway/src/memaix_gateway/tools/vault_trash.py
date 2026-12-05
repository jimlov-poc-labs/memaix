# SPDX-License-Identifier: AGPL-3.0-or-later
"""files_move / files_delete / trash_restore for the LOCAL vault (FEATURE-NEXTCLOUD-
BACKEND.md "Flytt, radering och soptunna: valvet", trash phase 2).

files_delete never deletes: it moves the object to
``<vault>/.trash/<UTC stamp>-<trash_id>/<original path>`` with ``os.rename`` and records it
in the TrashStore (store="vault"). Nothing in this module calls unlink, rmtree or remove
(the one removal is `_forget_trash_dirs`: an os.rmdir of an EMPTY folder this call just made
under .trash, after a refused delete); the real purge lives in tools/vault_purge.py (phase 3), never here. Error strings are fixed
text: never a path, a reason, an OS error or file content (they reach the client
and the audit log).

How the vault is touched here:

* Every path is validated THREE ways before anything happens: lexically
  (`_clean_parts`: no "..", ".", empty or backslash segments), by the one vault
  check (`vault_fs.check(user_facing=True)`, as given and as resolved) and by the
  state rules below, in every spelling `vault_fs.write_spellings` knows.
* STATE paths (memory/, backlog/, pm/, shared/onboarding-interview.md) and
  profile files (shared/om-*.md) can never be moved or deleted with these
  tools, for any role: they have their own validating tools. The test is
  `vault_fs.is_owner_write_only`, which over-blocks (case, unicode, 8.3 names);
  here that is exactly what a refusal wants. A folder is walked, and one that
  holds such an entry, a reserved name, a symbolic link or a special file is
  refused as a whole; for a move every entry is also checked at its NEW place.
* Symbolic links are never followed and never moved: every directory on the way
  is opened with O_NOFOLLOW through a directory file descriptor and the rename
  itself is `os.rename(..., src_dir_fd=, dst_dir_fd=)`, so a link swapped in
  after the check is refused instead of followed (no path is re-resolved).
* ".trash" is a reserved name for every other tool (vault_fs.is_reserved); only
  this module reaches it, by directory descriptors, and it is never indexed.
* One lock per vault (vault_fs.vault_lock, shared with files_write) serialises these tools. The
  rename is renameat2(RENAME_NOREPLACE) where the platform has it, so a target created between the
  check and the rename is never replaced; elsewhere (macOS, an old kernel) the check is followed by
  a plain os.rename and a write by ANOTHER process in those microseconds is a residual race.
"""

from __future__ import annotations

import contextlib
import ctypes
import errno
import logging
import os
import re
import secrets
import stat
import sys
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from .. import vault_fs
from ..acl import Acl
from ..connectors.adapters.files_webdav import MAX_PATH_CHARS, MAX_TREE_DEPTH, MAX_TREE_ENTRIES
from ..trash_store import STATUS_PENDING, TrashStore
from ..web.api.upload_content import check_rename
from . import nc_trash as nt
from .files import _vault

logger = logging.getLogger(__name__)

STORE_NAME = "vault"
_ROLE = "collaborator"
_PROTECTED = "protected"
TRASH_DIR = vault_fs.TRASH_DIR
MAX_FOLDERS = nt.DELETE_MAX_FOLDERS
_DIR_MODE = 0o755
_STAMP_ID_RE = re.compile(r"\d{8}T\d{6}Z-[0-9a-f]{16}")
_REPLACED_REASON = "replaced by files_move overwrite=true"

_MSG_NOT_FOUND = "not found"
_MSG_INVALID = "invalid path"
_MSG_RESERVED = "reserved path: this path cannot be moved or deleted with the files tools"
_MSG_STATE = (
    "managed path: memory/, backlog/, pm/ and the onboarding prompt have their own tools (memory_*, backlog_*, pm_*)"
)
_MSG_LINK = "refused: the path, or something below it, is a symbolic link"
_MSG_ODD = "refused: only regular files and folders can be moved or deleted"
_MSG_INSIDE = "refused: the folder holds reserved, managed, linked or special entries; handle them separately"
_MSG_TOO_LARGE = "too_large: folder holds too many entries (limit 10000) or sub-folders (limit 500); handle it in smaller parts"
_MSG_EXISTS = "destination already exists; pass overwrite=true to move the old one to the trash first"
_MSG_SAME = (
    "source and destination are the same object (only the letter case or Unicode form differs, or a hard link); "
    "rename it in two steps via a temporary name"
)
_MSG_INSIDE_SOURCE = "the destination is inside the source folder"
_MSG_NOT_FOLDER = "a part of the destination path is a file, not a folder"
_MSG_FAILED = "the operation failed; nothing was changed"
_MSG_PLATFORM = "this platform cannot move files safely (no directory file descriptors)"
_MSG_NO_VAULT = "the vault is not available"
_MSG_PROTECTED_INSIDE = "protected files inside this folder: pass protected=true to confirm this change"
_MSG_RESTORE_UNKNOWN = (
    "the restore may or may not have happened (the state is uncertain); "
    "check the files before trying again, or ask an admin"
)
_MSG_UNVERIFIED = "the move could not be verified (the state is uncertain); check the files before trying again"


class _Missing(ValueError):
    """A directory on the way (or the object itself) does not exist."""


# ------------------------------------------------------------------ small helpers

def _lock_for(root: Path) -> threading.Lock:
    return vault_fs.vault_lock(root)  # shared with files_write (tools/files.py)


# Decided once, at import, from the real functions (not from whatever os.rename is later).
_O_DIRECTORY = getattr(os, "O_DIRECTORY", 0)
_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_DIR_FD_OK = bool(_O_DIRECTORY and _O_NOFOLLOW) and all(
    f in os.supports_dir_fd for f in (os.rename, os.mkdir, os.stat)
)


def _require_dir_fd() -> None:
    if not _DIR_FD_OK:
        raise ValueError(_MSG_PLATFORM)


def _root(vault: Path) -> Path:
    root = Path(vault).resolve()
    if not root.is_dir():
        raise ValueError(_MSG_NO_VAULT)
    return root


def _clean_parts(path) -> tuple[str, ...]:
    """The components of a vault-relative path; a leading or trailing "/" is
    ignored. Backslashes, control characters, ".", ".." and empty segments are refused."""
    if not isinstance(path, str) or len(path) > MAX_PATH_CHARS:
        raise ValueError(_MSG_INVALID)
    if "\\" in path or any(ord(c) < 32 or ord(c) == 127 for c in path):
        raise ValueError(_MSG_INVALID)
    parts = tuple(path.strip("/").split("/"))
    if parts == ("",) or any(p in ("", ".", "..") for p in parts):
        raise ValueError(_MSG_INVALID)
    return parts


def _policy_error(parts: tuple[str, ...]) -> str | None:
    """The refusal text for a vault-relative path that must never be moved or
    deleted (reserved name, per-user state, managed state, profile), else None."""
    if not parts:
        return _MSG_LINK  # a link that resolves to the vault root itself
    if vault_fs.is_reserved_rel("/".join(parts)) or vault_fs.is_profile(parts):
        return _MSG_RESERVED
    if vault_fs.is_owner_write_only(parts):
        return _MSG_STATE
    return None


def _guard(vault: Path, root: Path, parts: tuple[str, ...]) -> list[str]:
    """Refuse a path that is reserved, outside the vault or managed state, in every
    spelling (as given, lexical, resolved). Returns those spellings ("a/b") for the
    protected-path rule. Runs BEFORE any existence check."""
    target = root.joinpath(*parts)
    try:
        resolved = vault_fs.check(vault, target, user_facing=True)
    except vault_fs.VaultPathError:
        raise ValueError(_MSG_RESERVED) from None
    spellings = vault_fs.write_spellings(vault, target, resolved)
    for spelled in spellings:
        message = _policy_error(spelled)
        if message:
            raise ValueError(message)
    return ["/".join(s) for s in spellings]


# ------------------------------------------------------------ directory descriptors

_DIR_FLAGS = os.O_RDONLY | _O_DIRECTORY | _O_NOFOLLOW


def _is_link(fd: int, name: str) -> bool:
    try:
        return stat.S_ISLNK(os.stat(name, dir_fd=fd, follow_symlinks=False).st_mode)
    except OSError:
        return False


def _mkdir_at(fd: int, name: str) -> None:
    try:
        os.mkdir(name, _DIR_MODE, dir_fd=fd)
    except FileExistsError:
        pass
    except OSError:
        raise ValueError(_MSG_FAILED) from None


def _step(fd: int, name: str, create: bool) -> int:
    """Open sub-directory *name* of *fd*, never through a symbolic link; made first when *create*."""
    if create:
        _mkdir_at(fd, name)
    try:
        return os.open(name, _DIR_FLAGS, dir_fd=fd)
    except OSError as exc:
        if _is_link(fd, name):
            raise ValueError(_MSG_LINK) from None
        if create:
            raise ValueError(_MSG_NOT_FOLDER) from None
        if isinstance(exc, (FileNotFoundError, NotADirectoryError)):
            raise _Missing(_MSG_NOT_FOUND) from None
        raise ValueError(_MSG_FAILED) from None


def _descend(fd: int, parts: tuple[str, ...], create: bool) -> int:
    """A new descriptor for the folder *parts* below *fd* (which stays open)."""
    cur = os.dup(fd)
    try:
        for name in parts:
            nxt = _step(cur, name, create)
            os.close(cur)
            cur = nxt
    except BaseException:
        os.close(cur)
        raise
    return cur


@contextlib.contextmanager
def _open_dir(root: Path, parts: tuple[str, ...], create: bool = False):
    try:
        rfd = os.open(root, os.O_RDONLY | _O_DIRECTORY)
    except OSError:
        raise ValueError(_MSG_NO_VAULT) from None
    try:
        fd = _descend(rfd, parts, create)
    finally:
        os.close(rfd)
    try:
        yield fd
    finally:
        os.close(fd)


def _lstat(fd: int, name: str) -> os.stat_result | None:
    try:
        return os.stat(name, dir_fd=fd, follow_symlinks=False)
    except (FileNotFoundError, NotADirectoryError):
        return None
    except OSError:
        raise ValueError(_MSG_FAILED) from None


def _kind(st: os.stat_result) -> str:
    if stat.S_ISLNK(st.st_mode):
        raise ValueError(_MSG_LINK)
    if stat.S_ISREG(st.st_mode):
        return "file"
    if stat.S_ISDIR(st.st_mode):
        return "dir"
    raise ValueError(_MSG_ODD)


def _peek(root: Path, parts: tuple[str, ...]) -> str | None:
    """"file" or "dir" for the object at *parts*, None when it is absent; a link
    (anywhere on the way) or a special file raises."""
    try:
        with _open_dir(root, parts[:-1]) as fd:
            st = _lstat(fd, parts[-1])
    except _Missing:
        return None
    return None if st is None else _kind(st)


def _stat_dict(root: Path, parts: tuple[str, ...]) -> dict | None:
    kind = _peek(root, parts)
    return None if kind is None else {"type": kind}


_RENAME_NOREPLACE = 1  # <linux/fs.h>
# "This kernel / filesystem has no such flag" (nothing moved): use the plain rename. EINVAL is
# also what the kernel answers for a folder moved into itself, but that case is refused by
# _plan_move before any rename; the plain rename then fails the same way and is reported.
_NOREPLACE_UNSUPPORTED = frozenset({errno.ENOSYS, errno.EINVAL, errno.ENOTSUP, errno.EOPNOTSUPP})


def _load_noreplace():
    """renameat2(RENAME_NOREPLACE) from libc as `fn(sfd, sname, dfd, dname) -> 0 | errno`, or
    None where it does not exist (not Linux, libc older than 2.28, no libc symbol). Untested on
    a real Linux kernel before the first run in CI / on alienqronk."""
    if not sys.platform.startswith("linux"):
        return None
    try:
        call = ctypes.CDLL(None, use_errno=True).renameat2
        call.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
        call.restype = ctypes.c_int
    except (OSError, AttributeError):
        return None

    def fn(sfd, sname, dfd, dname) -> int:
        if call(sfd, os.fsencode(sname), dfd, os.fsencode(dname), _RENAME_NOREPLACE) == 0:
            return 0
        return ctypes.get_errno() or errno.EIO

    return fn


_noreplace_fn = _load_noreplace()


def _rename_at(sfd: int, sname: str, dfd: int, dname: str) -> None:
    """Rename that never replaces: renameat2(RENAME_NOREPLACE) where the platform has it, so a
    target that appears between the check and the rename survives (EEXIST -> refusal). Where it
    has not (macOS, an old kernel, a filesystem without the flag) the plain os.rename runs after
    the caller's existence check: a file created in those microseconds by ANOTHER process would
    be replaced (the in-process lock covers this gateway's own tools)."""
    global _noreplace_fn
    fn = _noreplace_fn
    if fn is not None:
        code = fn(sfd, sname, dfd, dname)
        if code == 0:
            return
        if code == errno.EEXIST:
            raise ValueError(_MSG_EXISTS)
        if code not in _NOREPLACE_UNSUPPORTED:
            raise OSError(code, os.strerror(code))
        if code == errno.ENOSYS:
            _noreplace_fn = None  # the kernel has no renameat2: stop asking
    os.rename(sname, dname, src_dir_fd=sfd, dst_dir_fd=dfd)


def _rename(root: Path, src: tuple[str, ...], dst: tuple[str, ...], *, create_dst: bool) -> None:
    """The one rename. Both parents are opened without following links, the target
    must be absent (checked, and enforced by the kernel where renameat2 exists), and the move
    is between the two descriptors. A ValueError is a refusal BEFORE anything moved; an
    OSError means the rename itself failed (the caller reads the real state)."""
    with _open_dir(root, src[:-1]) as sfd, _open_dir(root, dst[:-1], create=create_dst) as dfd:
        if _lstat(dfd, dst[-1]) is not None:
            raise ValueError(_MSG_EXISTS)
        _rename_at(sfd, src[-1], dfd, dst[-1])


def _verify_moved(root: Path, src: tuple[str, ...], dst: tuple[str, ...]) -> None:
    """After a rename that reported success: the source is gone and the target is there."""
    if _stat_dict(root, src) is not None or _stat_dict(root, dst) is None:
        raise ValueError(_MSG_UNVERIFIED)


# --------------------------------------------------------------------- folder scan

def _check_child(rel: tuple[str, ...], entry: os.DirEntry, src: tuple[str, ...] | None, dst: tuple[str, ...] | None) -> None:
    if entry.is_symlink() or not (entry.is_file(follow_symlinks=False) or entry.is_dir(follow_symlinks=False)):
        raise ValueError(_MSG_INSIDE)
    for base in (src, dst):
        if base is not None and _policy_error((*base, *rel)) is not None:
            raise ValueError(_MSG_INSIDE)


def _list_dir(path: Path) -> list[os.DirEntry]:
    try:
        with os.scandir(path) as it:
            return sorted(it, key=lambda e: e.name)
    except OSError:
        raise ValueError(_MSG_FAILED) from None


def _scan_dir(
    root: Path, where: tuple[str, ...], *, src: tuple[str, ...] | None = None, dst: tuple[str, ...] | None = None,
) -> list[tuple[str, ...]]:
    """Every file below the folder at *where* (relative to it), with hard caps. A
    link, a special file, or an entry that is reserved/managed at its place under *src* or
    at its new place under *dst*, refuses the whole folder."""
    files: list[tuple[str, ...]] = []
    seen = folders = 0
    stack: list[tuple[tuple[str, ...], int]] = [((), 0)]
    while stack:
        rel, depth = stack.pop()
        folders += 1
        if folders > MAX_FOLDERS or depth > MAX_TREE_DEPTH:
            raise ValueError(_MSG_TOO_LARGE)
        for entry in _list_dir(root.joinpath(*where, *rel)):
            seen += 1
            if seen > MAX_TREE_ENTRIES:
                raise ValueError(_MSG_TOO_LARGE)
            child = (*rel, entry.name)
            _check_child(child, entry, src, dst)
            if entry.is_dir(follow_symlinks=False):
                stack.append((child, depth + 1))
            else:
                files.append(child)
    return sorted(files)


def _name_protected(base: tuple[str, ...], files: list[tuple[str, ...]]) -> bool:
    return any(nt._matches_name_pattern("/".join((*base, *f))) for f in files)


# -------------------------------------------------------------- the trash move

@dataclass(frozen=True)
class _Ctx:
    """What every step of one call needs (all server-side values)."""

    root: Path
    trash: TrashStore
    project: str
    user: str
    client_id: str


_MSG_TRASH_UNKNOWN = (
    "the move to the trash may or may not have happened (the state is uncertain); "
    "a pending trash entry was kept (see trash_list); check the file before trying again, or ask an admin"
)


def _forget_trash_dirs(root: Path, trash_parts: tuple[str, ...]) -> None:
    """Remove the EMPTY folders `.trash/<unique>/<parents of the object>` that _prepare_trash_dir
    just made, after a delete that certainly moved nothing. The only place that removes anything:
    one os.rmdir per folder, deepest first, through a directory descriptor, never recursive; a
    folder that is not empty (or already gone, or not ours any more) stops it. Links are not
    followed. The `.trash` folder itself stays."""
    for end in range(len(trash_parts) - 1, 1, -1):
        names = trash_parts[:end]
        try:
            with _open_dir(root, names[:-1]) as fd:
                os.rmdir(names[-1], dir_fd=fd)
        except (OSError, ValueError):
            logger.info("an empty trash folder was left in place")
            return


def _settle_trash_failure(ctx: _Ctx, trash_id: str, parts: tuple[str, ...], trash_parts: tuple[str, ...], exc: Exception) -> None:
    """The rename into .trash raised OSError: read the disk. Returns when the move did
    happen; otherwise drops the pending record (certain failure) or keeps it (unknown)."""
    try:
        state = nt._probe_move(
            lambda: _stat_dict(ctx.root, parts), lambda: _stat_dict(ctx.root, trash_parts), dst_unique=True,
        )
    except ValueError:
        state = nt.UNKNOWN
    if state == nt.MOVED:
        return  # it happened despite the error: carry on and activate the record
    if state == nt.UNKNOWN:
        raise ValueError(_MSG_TRASH_UNKNOWN) from None
    nt._discard_pending(ctx.trash, ctx.project, trash_id)
    _forget_trash_dirs(ctx.root, trash_parts)
    if state == nt.GONE:
        raise ValueError(_MSG_NOT_FOUND) from None
    raise nt._fixed(exc, "the move to the trash failed; nothing was moved") from None


def _trash_move(ctx: _Ctx, trash_id: str, parts: tuple[str, ...], trash_parts: tuple[str, ...]) -> None:
    """Rename into .trash. The pending record exists already: it is dropped only
    when the rename certainly did not happen, and kept when that is unknown."""
    try:
        _rename(ctx.root, parts, trash_parts, create_dst=False)
    except ValueError:  # refused before anything moved
        nt._discard_pending(ctx.trash, ctx.project, trash_id)
        _forget_trash_dirs(ctx.root, trash_parts)
        raise
    except OSError as exc:
        _settle_trash_failure(ctx, trash_id, parts, trash_parts, exc)
    try:
        _verify_moved(ctx.root, parts, trash_parts)
    except ValueError:
        raise ValueError(_MSG_TRASH_UNKNOWN) from None


def _move_back(ctx: _Ctx, trash_parts: tuple[str, ...], parts: tuple[str, ...]) -> bool:
    try:
        _rename(ctx.root, trash_parts, parts, create_dst=True)
        _verify_moved(ctx.root, trash_parts, parts)
    except (OSError, ValueError):
        logger.exception("moving the object back out of the trash failed")
        return False
    return True


def _activate(ctx: _Ctx, trash_id: str, parts: tuple[str, ...], trash_parts: tuple[str, ...]) -> dict:
    """Make the pending record active. If that fails the object goes back."""
    try:
        rec = ctx.trash.activate(ctx.project, trash_id, {})
        if rec is not None:
            return rec
        logger.error("the pending trash record was gone before it could be activated")
    except Exception:  # noqa: BLE001 - DB text must not reach the client
        logger.exception("trash record could not be activated")
    if not _move_back(ctx, trash_parts, parts):
        raise ValueError(
            "the deletion could not be recorded and the rollback failed: the object is in the trash area; ask an admin"
        ) from None
    nt._discard_pending(ctx.trash, ctx.project, trash_id)
    raise ValueError("the deletion could not be recorded; the move was rolled back")


def _prepare_trash_dir(root: Path, unique: str, parent: tuple[str, ...]) -> None:
    """Make .trash (a real folder, never a link) and the NEW unique folder inside
    it (it must not exist), then the sub-folders. No data has moved yet."""
    with _open_dir(root, (TRASH_DIR,), create=True) as tfd:
        try:
            os.mkdir(unique, _DIR_MODE, dir_fd=tfd)
        except OSError:
            raise ValueError(_MSG_FAILED) from None
    with _open_dir(root, (TRASH_DIR, unique, *parent), create=True) as fd:
        os.fstat(fd)  # the folder chain is open (no link followed) and really exists


def _record_pending(ctx: _Ctx, *, trash_id: str, trash_path: str, original: tuple[str, ...], kind: str, count: int, reason: str) -> None:
    try:
        ctx.trash.add(
            trash_id=trash_id, project=ctx.project, store=STORE_NAME, original_path=nt._slash("/".join(original)),
            trash_path=trash_path, kind=kind, file_count=count, deleted_by=ctx.user, client_id=ctx.client_id,
            reason=reason, shares_revoked={}, status=STATUS_PENDING,
        )
    except Exception:  # noqa: BLE001 - DB text must not reach the client
        logger.exception("pending trash record could not be written")
        raise ValueError("the deletion could not be recorded; nothing was moved") from None


def _trash_object(ctx: _Ctx, parts: tuple[str, ...], kind: str, count: int, reason: str) -> dict:
    """validate -> pending record -> rename into .trash -> verify -> activate. The
    record is written BEFORE the rename: a crash in between leaves a `pending`
    entry (shown as pending_stale), never an object in .trash without a record."""
    trash_id = secrets.token_hex(8)
    unique = f"{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}-{trash_id}"
    trash_parts = (TRASH_DIR, unique, *parts)
    trash_path = "/".join(trash_parts)
    if len(trash_path) > MAX_PATH_CHARS:
        raise ValueError("path too long to move to the trash (limit 1024 characters in the trash area)")
    _prepare_trash_dir(ctx.root, unique, parts[:-1])
    try:
        _record_pending(ctx, trash_id=trash_id, trash_path=trash_path, original=parts, kind=kind, count=count, reason=reason)
    except ValueError:
        _forget_trash_dirs(ctx.root, trash_parts)
        raise
    _trash_move(ctx, trash_id, parts, trash_parts)
    return _activate(ctx, trash_id, parts, trash_parts)


# ----------------------------------------------------------------- files_delete

def _expected(value) -> None:
    if value is not None and (not isinstance(value, int) or isinstance(value, bool) or value < 0):
        raise ValueError("expected_count must be a non-negative integer")


def _delete_plan(root: Path, parts: tuple[str, ...], protected: bool) -> tuple[str, list[tuple[str, ...]]]:
    """(kind, files) of the target; a folder is scanned (links, managed entries,
    caps) and a protected name inside it needs the flag."""
    kind = _peek(root, parts)
    if kind is None:
        raise ValueError(_MSG_NOT_FOUND)
    if kind == "file":
        return kind, [()]
    files = _scan_dir(root, parts, src=parts)
    if _name_protected(parts, files) and not protected:
        raise ValueError(_MSG_PROTECTED_INSIDE)
    return kind, files


def files_delete(
    acl: Acl, user_id: str, project: str, path: str, reason: str, recursive: bool = False,
    expected_count: int | None = None, protected: bool = False, *, _trash, _client_id: str = "",
) -> dict:
    """Move a vault file or folder to the project's trash (never a real delete)."""
    acl.enforce(user_id, project, _ROLE)
    text = nt._clean_reason(reason)
    nt._flag(recursive, "recursive")
    nt._flag(protected, _PROTECTED)
    _expected(expected_count)
    _require_dir_fd()
    vault = _vault(acl, project)
    root = _root(vault)
    parts = _clean_parts(path)
    nt._require_protected_ok(_guard(vault, root, parts), protected)
    with _lock_for(root):
        kind, files = _delete_plan(root, parts, protected)
        if kind == "dir" and not (recursive and expected_count == len(files)):
            return {
                "deleted": False, "count": len(files), "sample": [nt._slash("/".join((*parts, *f))) for f in files[: nt.SAMPLE_SIZE]],
                "needs": f"recursive=true and expected_count={len(files)}",
            }
        ctx = _Ctx(root, _trash, project, user_id, _client_id)
        rec = _trash_object(ctx, parts, kind, len(files) if kind == "dir" else 1, text)
    return {"deleted": True, **rec}


# ------------------------------------------------------------------- files_move

def _check_not_nested(src: tuple[str, ...], dst: tuple[str, ...]) -> None:
    fs, fd = nt._nfc_parts("/".join(src)), nt._nfc_parts("/".join(dst))
    if fs == fd:
        raise ValueError("source and destination are the same")
    if len(fd) > len(fs) and fd[: len(fs)] == fs:
        raise ValueError(_MSG_INSIDE_SOURCE)


@dataclass(frozen=True)
class _MovePlan:
    kind: str
    involved: bool
    target_exists: bool


def _identity(root: Path, parts: tuple[str, ...]) -> tuple[int, int] | None:
    """(device, inode) of the object at *parts* (a link is not followed), None when absent."""
    try:
        with _open_dir(root, parts[:-1]) as fd:
            st = _lstat(fd, parts[-1])
    except _Missing:
        return None
    return None if st is None else (st.st_dev, st.st_ino)


def _check_same_object(root: Path, src: tuple[str, ...], dst: tuple[str, ...]) -> None:
    """The target is already there: it must not be the source itself under another name (letter
    case or Unicode form on a filesystem that folds them, or a hard link). Trashing it would
    trash the source. Compared by inode, so it holds on every filesystem."""
    ident = _identity(root, src)
    if ident is not None and ident == _identity(root, dst):
        raise ValueError(_MSG_SAME)


def _check_not_inside_source(root: Path, src: tuple[str, ...], dst: tuple[str, ...]) -> None:
    """A folder cannot move into itself. _check_not_nested compares spellings; on a filesystem that
    folds case or Unicode `Docs` -> `docs/x` slips past it, so compare each existing folder on
    the way to the destination with the source by inode."""
    ident = _identity(root, src)
    if ident is None:
        return
    for end in range(1, len(dst)):
        if _identity(root, dst[:end]) == ident:
            raise ValueError(_MSG_INSIDE_SOURCE)


def _check_target(root: Path, src: tuple[str, ...], dst: tuple[str, ...], kind: str, overwrite: bool) -> bool:
    """True when a target exists and may be replaced (overwrite, file over file); refuses
    every other case with a fixed text."""
    dst_kind = _peek(root, dst)
    if dst_kind is None:
        return False
    _check_same_object(root, src, dst)
    if not overwrite:
        raise ValueError(_MSG_EXISTS)
    if kind != "file" or dst_kind != "file":
        raise ValueError("overwrite only replaces a file with a file")
    return True


def _plan_move(vault: Path, root: Path, src: tuple[str, ...], dst: tuple[str, ...], overwrite: bool, protected: bool) -> _MovePlan:
    src_rels, dst_rels = _guard(vault, root, src), _guard(vault, root, dst)
    _check_not_nested(src, dst)
    involved = nt._require_protected_ok([*src_rels, *dst_rels], protected)
    kind = _peek(root, src)
    if kind is None:
        raise ValueError(_MSG_NOT_FOUND)
    if kind == "dir":
        _check_not_inside_source(root, src, dst)
        files = _scan_dir(root, src, src=src, dst=dst)
        if _name_protected(src, files):
            if not protected:
                raise ValueError(_MSG_PROTECTED_INSIDE)
            involved = True
    return _MovePlan(kind, involved, _check_target(root, src, dst, kind, overwrite))


def _move_checked(root: Path, src: tuple[str, ...], dst: tuple[str, ...], replaced: str | None) -> None:
    """The rename, then proof that it happened; failures say what the disk shows."""
    note = "; the previous destination is in the trash and can be restored" if replaced else ""
    try:
        _rename(root, src, dst, create_dst=True)
    except ValueError as exc:  # refused before anything moved
        raise ValueError(f"{exc}{note}") from None
    except OSError as exc:
        _settle_failed_move(root, src, dst, exc, replaced)
    try:
        _verify_moved(root, src, dst)
    except ValueError:
        raise ValueError(f"{_MSG_UNVERIFIED}{note}") from None


def _settle_failed_move(root: Path, src: tuple[str, ...], dst: tuple[str, ...], exc: Exception, replaced: str | None) -> None:
    """The rename raised: decide from the disk what really happened. Returns (so
    the caller reports success) only when the object is at the target."""
    try:
        state = nt._probe_move(lambda: _stat_dict(root, src), lambda: _stat_dict(root, dst))
    except ValueError:
        state = nt.UNKNOWN
    if state == nt.MOVED:
        return
    note = "; the previous destination is in the trash and can be restored" if replaced else ""
    if state == nt.GONE:
        raise ValueError(f"{_MSG_NOT_FOUND}{note}") from None
    if state == nt.NOT_MOVED:
        raise ValueError(f"{nt._fixed(exc, 'the move failed')}{note}") from None
    raise ValueError(f"{_MSG_UNVERIFIED}{note}") from None


def files_move(
    acl: Acl, user_id: str, project: str, from_path: str, to_path: str, overwrite: bool = False,
    protected: bool = False, *, _trash, _client_id: str = "",
) -> dict:
    """Move or rename a vault file or folder. Never overwrites silently: with
    overwrite=true the old target goes to the trash first."""
    acl.enforce(user_id, project, _ROLE)
    nt._flag(overwrite, "overwrite")
    nt._flag(protected, _PROTECTED)
    _require_dir_fd()
    vault = _vault(acl, project)
    root = _root(vault)
    src, dst = _clean_parts(from_path), _clean_parts(to_path)
    with _lock_for(root):
        plan = _plan_move(vault, root, src, dst, overwrite, protected)
        if plan.kind == "file":
            check_rename("/".join(src), "/".join(dst))  # a file keeps its type
        replaced = None
        if plan.target_exists:
            ctx = _Ctx(root, _trash, project, user_id, _client_id)
            replaced = _trash_object(ctx, dst, "file", 1, _REPLACED_REASON)["trash_id"]
        _move_checked(root, src, dst, replaced)
    return {
        "moved": True, "from": nt._slash("/".join(src)), "to": nt._slash("/".join(dst)), "kind": plan.kind,
        _PROTECTED: plan.involved, "replaced_trash_id": replaced,
    }


# ------------------------------------------------------------------ trash_restore

def _trash_parts(rec: dict) -> tuple[str, ...]:
    """The record's trash path as parts, checked to be exactly
    .trash/<stamp>-<this id>/<original path>: a forged record reaches nothing else."""
    try:
        parts = _clean_parts(rec["trash_path"])
        original = _clean_parts(rec["original_path"])
    except ValueError:
        raise ValueError(nt._MSG_NO_SUCH_ENTRY) from None
    ok = (
        len(parts) >= 3 and parts[0] == TRASH_DIR and _STAMP_ID_RE.fullmatch(parts[1]) is not None
        and parts[1].endswith("-" + rec["id"]) and parts[2:] == original
    )
    if not ok:
        raise ValueError(nt._MSG_NO_SUCH_ENTRY)
    return parts


def _restore_dest(vault: Path, root: Path, rec: dict, to_path: str | None) -> tuple[str, ...]:
    if to_path is None:
        dest = _clean_parts(rec["original_path"])
    else:
        dest = _clean_parts(to_path)
        if nt.is_protected("/".join(dest)):
            raise ValueError("cannot restore into a protected path")
        if rec.get("kind") != "dir":  # a file keeps its type, as in files_move (fail closed: anything but a folder)
            check_rename(rec["original_path"], "/".join(dest))
    _guard(vault, root, dest)
    return dest


def _restore_failure(root: Path, src: tuple[str, ...], dest: tuple[str, ...], exc: Exception) -> tuple[Exception | None, bool]:
    """After the restore rename raised: (the error to raise or None when it in
    fact happened, True when the entry's fate is settled and the claim is kept)."""
    try:
        state = nt._probe_move(lambda: _stat_dict(root, src), lambda: _stat_dict(root, dest))
    except ValueError:
        state = nt.UNKNOWN
    if state == nt.UNKNOWN:
        return ValueError(_MSG_RESTORE_UNKNOWN), True
    if state == nt.GONE:
        return ValueError(_MSG_NOT_FOUND), False
    if state == nt.NOT_MOVED:
        return nt._fixed(exc, "the restore failed; nothing was moved"), False
    return None, False


class _Unknown(ValueError):
    """The restore may or may not have happened: the claim on the entry is kept."""


def _restore_rename(ctx: _Ctx, src: tuple[str, ...], dest: tuple[str, ...]) -> None:
    """The rename out of .trash. Returns when the object is at the destination; raises
    _Unknown when the state is uncertain, any other ValueError when it certainly did not move."""
    try:
        _rename(ctx.root, src, dest, create_dst=True)
    except OSError as exc:
        error, unknown = _restore_failure(ctx.root, src, dest, exc)
        if error is not None:
            raise (_Unknown(str(error)) if unknown else error) from None
    try:
        _verify_moved(ctx.root, src, dest)
    except ValueError:
        raise _Unknown(_MSG_RESTORE_UNKNOWN) from None


def _restore_claimed(ctx: _Ctx, rec: dict, src: tuple[str, ...], dest: tuple[str, ...]) -> None:
    """Rename out of .trash while the record is claimed. The claim is released when the
    object certainly did not move (a refusal, a failure), kept when the state is unknown
    (it turns stale after 5 minutes and can then be retried), and finished on success."""
    try:
        _restore_rename(ctx, src, dest)
    except _Unknown:
        raise
    except Exception:
        ctx.trash.release_restore(ctx.project, rec["id"])
        raise
    ctx.trash.finish_restore(ctx.project, rec["id"], ctx.user)


def trash_restore_vault(acl: Acl, user_id: str, project: str, trash_id: str, to_path: str | None = None, *, _trash) -> dict:
    """Move a trashed vault object back (same bytes). The project owner may restore
    anything; a collaborator only what they deleted themselves."""
    acl.enforce(user_id, project, _ROLE)
    _require_dir_fd()
    rec = nt._owned_record(acl, user_id, project, trash_id, _trash, STORE_NAME)
    vault = _vault(acl, project)
    root = _root(vault)
    src = _trash_parts(rec)
    dest = _restore_dest(vault, root, rec, to_path)
    with _lock_for(root):
        dest_stat = _stat_dict(root, dest)
        in_trash = _stat_dict(root, src) is not None
        done = nt._restore_preflight(_trash, project, user_id, rec, "/".join(dest), dest_stat, in_trash)
        if done is not None:
            return done
        if rec["kind"] == "dir":
            _scan_dir(root, src, dst=dest)
        if not _trash.claim_restore(project, rec["id"]):
            raise ValueError(nt._MSG_NO_SUCH_ENTRY)
        _restore_claimed(_Ctx(root, _trash, project, user_id, ""), rec, src, dest)
    return nt._restored(rec, "/".join(dest))


def trash_restore(acl: Acl, user_id: str, project: str, trash_id: str, to_path: str | None = None, *, _trash, _nc_files) -> dict:
    """trash_restore for both layers: the record says which one it is. *_nc_files* is
    a callable that builds the Nextcloud backend, called only for a Nextcloud entry
    (a vault-only project has none)."""
    acl.enforce(user_id, project, _ROLE)
    if not isinstance(trash_id, str) or not nt._TRASH_ID_RE.fullmatch(trash_id):
        raise ValueError(nt._MSG_NO_SUCH_ENTRY)
    rec = _trash.get_active(project, trash_id)
    if rec is not None and rec["store"] == STORE_NAME:
        return trash_restore_vault(acl, user_id, project, trash_id, to_path, _trash=_trash)
    if rec is not None and rec["store"] == nt.STORE_NAME:
        return nt.trash_restore(acl, user_id, project, trash_id, to_path, _files=_nc_files(), _trash=_trash)
    raise ValueError(nt._MSG_NO_SUCH_ENTRY)
