# SPDX-License-Identifier: AGPL-3.0-or-later
"""The ONE place in the vault code where user files are really deleted: purging a single
trash entry, ``<vault>/.trash/<UTC stamp>-<16 hex>`` (FEATURE-NEXTCLOUD-BACKEND.md "Rensa
soptunnan (purge)", trash phase 3).

Nothing else in the vault code unlinks, rmdirs or rmtrees a user file; tests/test_vault_purge.py
fails if another module does. This module is only reached from tools/trash_purge.py after the
checks there (an owner approved the purge in the web outbox, the object has been in the trash
for 14 days, the record is the project's own).

How it stays inside the one folder:

* The entry name must match ``\\d{8}T\\d{6}Z-[0-9a-f]{16}`` exactly; anything else is refused.
* Every directory is opened with O_NOFOLLOW | O_DIRECTORY through a directory file descriptor
  (``.trash`` and the entry itself are opened that way and refused when they are links) and
  every removal is ``unlink``/``rmdir`` with ``dir_fd=``. No path string is ever re-resolved, so
  a link swapped in after a check is refused (ELOOP) instead of followed.
* A symbolic link INSIDE the entry is removed itself (``unlink`` never follows); its target,
  wherever it points (outside the vault, the state folders, ``.trash`` itself), is never touched
  and never opened.
* Only regular files, folders and links are removed. The first other kind (device, socket, fifo)
  stops the purge. A first pass counts without touching anything: over the caps
  (MAX_ENTRIES entries, MAX_DEPTH levels) nothing is deleted and the error says too_large.
  The caps are enforced again during the delete (something may have been added in between).
* The vault lock (vault_fs.vault_lock) is held for the whole purge, as for a restore.
* Error text is fixed: never a path, a name or an OS error (they reach the client and the audit log).
"""

from __future__ import annotations

import logging
import os
import re
import stat
from dataclasses import dataclass
from pathlib import Path

from .. import vault_fs
from ..connectors.adapters.files_webdav import MAX_TREE_DEPTH, MAX_TREE_ENTRIES

logger = logging.getLogger(__name__)

MAX_ENTRIES = MAX_TREE_ENTRIES
MAX_DEPTH = MAX_TREE_DEPTH
UNIQUE_RE = re.compile(r"\d{8}T\d{6}Z-[0-9a-f]{16}", re.ASCII)  # re.ASCII: \d is [0-9], never a unicode digit

_MSG_PLATFORM = "this platform cannot purge files safely (no directory file descriptors)"
_MSG_NO_VAULT = "the vault is not available"
_MSG_BAD_NAME = "invalid trash entry"
_MSG_LINK = "refused: the trash folder or the entry is a symbolic link or not a folder"
_MSG_ODD = "refused: the entry holds something that is not a file, a folder or a link"
_MSG_TOO_LARGE = "too_large: the entry holds too many items or levels to purge safely; nothing was deleted"
_MSG_FAILED = "the purge failed"

_O_DIRECTORY = getattr(os, "O_DIRECTORY", 0)
_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_DIR_FLAGS = os.O_RDONLY | _O_DIRECTORY | _O_NOFOLLOW
_FD_OK = bool(_O_DIRECTORY and _O_NOFOLLOW) and all(f in os.supports_dir_fd for f in (os.unlink, os.rmdir, os.stat)) and (
    os.listdir in os.supports_fd
)


class PurgeError(Exception):
    """A purge that did not finish. `deleted` is how many items had been removed by then
    (0 means the entry is untouched); the message is fixed text."""

    def __init__(self, message: str, deleted: int = 0) -> None:
        super().__init__(message)
        self.deleted = deleted


@dataclass(frozen=True)
class PurgeOutcome:
    deleted: int
    already_gone: bool = False


class _Count:
    """Items seen or removed so far, against MAX_ENTRIES."""

    def __init__(self) -> None:
        self.n = 0

    def take(self) -> None:
        self.n += 1
        if self.n > MAX_ENTRIES:
            raise PurgeError(_MSG_TOO_LARGE)


def _lstat(fd: int, name: str) -> os.stat_result | None:
    try:
        return os.stat(name, dir_fd=fd, follow_symlinks=False)
    except (FileNotFoundError, NotADirectoryError):
        return None


def _open_child(fd: int, name: str) -> int:
    """The folder *name* below *fd*, never through a link."""
    try:
        return os.open(name, _DIR_FLAGS, dir_fd=fd)
    except OSError:
        raise PurgeError(_MSG_LINK) from None


def _is_leaf(st: os.stat_result | None) -> bool:
    """True for a regular file or a link (removed as itself), False for a folder; anything else, or a vanished item, raises."""
    if st is None:
        raise PurgeError(_MSG_FAILED)
    if stat.S_ISDIR(st.st_mode):
        return False
    if stat.S_ISREG(st.st_mode) or stat.S_ISLNK(st.st_mode):
        return True
    raise PurgeError(_MSG_ODD)


def _scan(fd: int, depth: int, seen: _Count) -> None:
    """The counting pass: nothing is changed. Raises PurgeError over a cap or at an odd item."""
    if depth > MAX_DEPTH:
        raise PurgeError(_MSG_TOO_LARGE)
    for name in os.listdir(fd):
        seen.take()
        if _is_leaf(_lstat(fd, name)):
            continue
        child = _open_child(fd, name)
        try:
            _scan(child, depth + 1, seen)
        finally:
            os.close(child)


def _remove_children(fd: int, depth: int, removed: _Count) -> None:
    """Remove everything below *fd* (not *fd* itself), children first, by name through the descriptor."""
    if depth > MAX_DEPTH:
        raise PurgeError(_MSG_TOO_LARGE, removed.n)
    for name in os.listdir(fd):
        if _is_leaf(_lstat(fd, name)):
            os.unlink(name, dir_fd=fd)
        else:
            child = _open_child(fd, name)
            try:
                _remove_children(child, depth + 1, removed)
            finally:
                os.close(child)
            os.rmdir(name, dir_fd=fd)
        removed.take()


def _open_root(root: Path) -> int:
    try:
        return os.open(root, os.O_RDONLY | _O_DIRECTORY)
    except OSError:
        raise PurgeError(_MSG_NO_VAULT) from None


def _open_trash(rfd: int) -> int | None:
    """A descriptor for <vault>/.trash, None when it does not exist, an error when it is a link."""
    st = _lstat(rfd, vault_fs.TRASH_DIR)
    if st is None:
        return None
    if not stat.S_ISDIR(st.st_mode):
        raise PurgeError(_MSG_LINK)
    return _open_child(rfd, vault_fs.TRASH_DIR)


def _purge_in(tfd: int, unique: str) -> PurgeOutcome:
    st = _lstat(tfd, unique)
    if st is None:
        return PurgeOutcome(0, already_gone=True)
    if not stat.S_ISDIR(st.st_mode):
        raise PurgeError(_MSG_LINK)  # a link or a file where the entry's folder should be: nothing is touched
    efd = _open_child(tfd, unique)
    removed = _Count()
    try:
        try:
            _scan(efd, 0, _Count())
            _remove_children(efd, 0, removed)
        finally:
            os.close(efd)
        os.rmdir(unique, dir_fd=tfd)
    except PurgeError as exc:
        raise PurgeError(str(exc), max(exc.deleted, removed.n)) from None
    except OSError:
        logger.warning("vault purge failed after %d removals", removed.n)
        raise PurgeError(_MSG_FAILED, removed.n) from None
    return PurgeOutcome(removed.n)


def purge_entry(root: Path, unique: str) -> PurgeOutcome:
    """Delete the folder ``<root>/.trash/<unique>`` and everything in it, nothing else.
    Raises PurgeError (fixed text; `deleted` says whether anything was removed)."""
    if not _FD_OK:
        raise PurgeError(_MSG_PLATFORM)
    if not isinstance(unique, str) or not UNIQUE_RE.fullmatch(unique):
        raise PurgeError(_MSG_BAD_NAME)
    with vault_fs.vault_lock(Path(root).resolve()):
        rfd = _open_root(Path(root).resolve())
        try:
            tfd = _open_trash(rfd)
            if tfd is None:
                return PurgeOutcome(0, already_gone=True)
            try:
                return _purge_in(tfd, unique)
            finally:
                os.close(tfd)
        finally:
            os.close(rfd)
