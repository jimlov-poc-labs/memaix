# SPDX-License-Identifier: AGPL-3.0-or-later
"""Phase 2 review round 1: the same-object check (case / Unicode renames, hard links),
the no-replace rename (renameat2 on Linux, a documented fallback elsewhere), clean-up of
the empty trash folders a refused delete leaves, and the shared per-vault lock.

Tests that depend on the filesystem PROBE it (create a.md, stat A.md) instead of assuming
macOS or Linux behaviour, so they run on both."""

from __future__ import annotations

import errno
import os
import sys
import threading
import unicodedata

import pytest

from memaix_gateway import vault_fs
from memaix_gateway.tools import files as t_files
from memaix_gateway.tools import vault_trash as vt
from tests.test_vault_trash import (  # noqa: F401  (fixtures and helpers shared with the main file)
    acl,
    mv,
    nothing_is_really_deleted,
    put,
    restore,
    rm,
    rows,
    trash,
    trash_files,
    vault,
)

# The imported fixtures are used by name as test arguments, which ruff reads as a redefinition.
# ruff: noqa: F811

_MSG_SAME = "same"


@pytest.fixture(autouse=True)
def no_noreplace_unless_asked(monkeypatch):
    """Default: the plain os.rename fallback (what macOS does); tests that want the
    no-replace path install their own."""
    monkeypatch.setattr(vt, "_noreplace_fn", None)


def _same_inode(a, b) -> bool:
    try:
        return os.path.samestat(os.stat(a), os.stat(b))
    except OSError:
        return False


def make_noreplace(calls=None, before=None):
    """A Python stand-in for renameat2(RENAME_NOREPLACE) with the kernel's semantics:
    EEXIST when the target is there at that instant. `before` runs first (the race)."""

    def fn(sfd, sname, dfd, dname):
        if calls is not None:
            calls.append((sname, dname))
        if before is not None:
            before(dfd, dname)
        try:
            os.stat(dname, dir_fd=dfd, follow_symlinks=False)
        except FileNotFoundError:
            os.rename(sname, dname, src_dir_fd=sfd, dst_dir_fd=dfd)
            return 0
        return errno.EEXIST

    return fn


def plant(dname_to_hit, data=b"victim", nth=1):
    """`before` hook: create the victim file at the target on the nth rename of that name."""
    seen = []

    def hook(dfd, dname):
        if dname == dname_to_hit:
            seen.append(dname)
        if dname == dname_to_hit and len(seen) == nth:
            fd = os.open(dname, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644, dir_fd=dfd)
            os.write(fd, data)
            os.close(fd)

    return hook


# ------------------------------------------------------------------ item 3: same object

def test_hard_link_to_the_same_file_is_not_trashed_by_overwrite(acl, vault, trash):
    """Two names, one inode: overwrite must never send the source to the trash."""
    put(vault, "a.md", b"data")
    os.link(vault / "a.md", vault / "b.md")
    with pytest.raises(ValueError, match=_MSG_SAME):
        mv(acl, trash, "carl", "a.md", "b.md", overwrite=True)
    assert (vault / "a.md").read_bytes() == b"data"
    assert (vault / "b.md").read_bytes() == b"data"
    assert rows(trash) == [] and trash_files(vault) == []


def test_hard_link_without_overwrite_gives_the_same_clear_answer(acl, vault, trash):
    put(vault, "a.md", b"data")
    os.link(vault / "a.md", vault / "b.md")
    with pytest.raises(ValueError, match=_MSG_SAME):
        mv(acl, trash, "carl", "a.md", "b.md")


@pytest.mark.parametrize("src, other", [
    ("a.md", "A.md"),
    (unicodedata.normalize("NFC", "\u00e9.md"), unicodedata.normalize("NFD", "\u00e9.md")),
    (unicodedata.normalize("NFD", "\u00e9.md"), unicodedata.normalize("NFC", "\u00e9.md")),
])
def test_case_or_unicode_rename_with_overwrite_never_trashes_the_source(acl, vault, trash, src, other):
    """On a case- or normalisation-insensitive filesystem (macOS APFS) the two spellings are one
    file: the move is refused. Where they are two files (Linux) it is the normal overwrite, except
    that two Unicode forms of one name are refused too (the vault treats them as one name).
    Either way the source is never sent to the trash."""
    put(vault, src, b"new")
    insensitive = _same_inode(vault / src, vault / other)
    if insensitive:
        with pytest.raises(ValueError, match=_MSG_SAME):
            mv(acl, trash, "carl", src, other, overwrite=True)
        assert (vault / src).read_bytes() == b"new"
        assert rows(trash) == [] and trash_files(vault) == []
    else:
        put(vault, other, b"old")
        try:
            res = mv(acl, trash, "carl", src, other, overwrite=True)
        except ValueError as exc:
            # The vault folds Unicode forms like every other path check (NFC and NFD are one name
            # to it, although two files here): refusing is the safe answer and nothing may move.
            assert _MSG_SAME in str(exc)
            assert (vault / src).read_bytes() == b"new" and (vault / other).read_bytes() == b"old"
            assert rows(trash) == [] and trash_files(vault) == []
        else:
            assert res["replaced_trash_id"] and (vault / other).read_bytes() == b"new"
            assert len(trash_files(vault)) == 1


def test_a_folder_moved_into_itself_by_other_spelling_says_so(acl, vault, trash):
    (vault / "Docs").mkdir()
    put(vault, "Docs/x.md")
    if not _same_inode(vault / "Docs", vault / "docs"):
        pytest.skip("this filesystem tells Docs and docs apart")
    with pytest.raises(ValueError, match="destination is inside the source folder"):
        mv(acl, trash, "carl", "Docs", "docs/sub")
    assert (vault / "Docs/x.md").exists()
    assert rows(trash) == []


def test_ordinary_moves_are_unchanged(acl, vault, trash):
    put(vault, "a.md", b"1")
    put(vault, "b.md", b"2")
    res = mv(acl, trash, "carl", "a.md", "c.md")
    assert res["moved"] and res["replaced_trash_id"] is None
    res = mv(acl, trash, "carl", "c.md", "b.md", overwrite=True)
    assert res["replaced_trash_id"] and (vault / "b.md").read_bytes() == b"1"


# ------------------------------------------------------------- item 4: no-replace rename

def test_a_target_created_between_check_and_rename_is_not_replaced(acl, vault, trash, monkeypatch):
    put(vault, "a.md", b"mine")
    monkeypatch.setattr(vt, "_noreplace_fn", make_noreplace(before=plant("c.md")))
    with pytest.raises(ValueError, match="destination already exists"):
        mv(acl, trash, "carl", "a.md", "c.md")
    assert (vault / "c.md").read_bytes() == b"victim"
    assert (vault / "a.md").read_bytes() == b"mine"
    assert rows(trash) == []


def test_race_after_the_old_target_went_to_the_trash_says_so(acl, vault, trash, monkeypatch):
    put(vault, "a.md", b"mine")
    put(vault, "b.md", b"old")
    monkeypatch.setattr(vt, "_noreplace_fn", make_noreplace(before=plant("b.md", b"newcomer", nth=2)))
    # the first call is the move of the old b.md into the trash (unique name, no hit); the second is the target
    with pytest.raises(ValueError, match="already exists.*previous destination is in the trash"):
        mv(acl, trash, "carl", "a.md", "b.md", overwrite=True)
    assert (vault / "b.md").read_bytes() == b"newcomer"
    assert (vault / "a.md").read_bytes() == b"mine"
    assert len(trash_files(vault)) == 1


def test_restore_into_a_target_that_appears_in_the_race_is_refused(acl, vault, trash, monkeypatch):
    put(vault, "a.md", b"orig")
    tid = rm(acl, trash, "carl", "a.md")["trash_id"]
    monkeypatch.setattr(vt, "_noreplace_fn", make_noreplace(before=plant("a.md")))
    with pytest.raises(ValueError, match="already exists"):
        restore(acl, trash, "carl", tid)
    assert (vault / "a.md").read_bytes() == b"victim"
    assert len(trash_files(vault)) == 1 and [r["status"] for r in rows(trash)] == ["active"]


def test_noreplace_path_gives_the_same_result_as_the_fallback(acl, vault, trash, monkeypatch):
    calls: list = []
    plain: list = []
    real = os.rename

    def spy(src, dst, **kw):
        plain.append(dst)
        return real(src, dst, **kw)

    monkeypatch.setattr(os, "rename", spy)
    put(vault, "a.md", b"1")
    put(vault, "b.md", b"2")
    first = mv(acl, trash, "carl", "a.md", "c.md")
    assert plain == ["c.md"] and calls == []
    monkeypatch.setattr(vt, "_noreplace_fn", make_noreplace(calls))
    second = mv(acl, trash, "carl", "c.md", "d.md")
    assert {k: v for k, v in first.items() if k not in ("from", "to")} == {k: v for k, v in second.items() if k not in ("from", "to")}
    assert calls == [("c.md", "d.md")]
    assert (vault / "d.md").read_bytes() == b"1"


@pytest.mark.parametrize("code", [errno.ENOSYS, errno.EINVAL, errno.ENOTSUP])
def test_unsupported_noreplace_falls_back_once_to_the_plain_rename(acl, vault, trash, monkeypatch, code):
    put(vault, "a.md", b"1")
    seen: list = []
    monkeypatch.setattr(vt, "_noreplace_fn", lambda *a: seen.append(a) or code)
    assert mv(acl, trash, "carl", "a.md", "b.md")["moved"] is True
    assert (vault / "b.md").read_bytes() == b"1" and not (vault / "a.md").exists()
    assert len(seen) == 1


def test_enosys_switches_the_noreplace_path_off_for_good(acl, vault, trash, monkeypatch):
    put(vault, "a.md", b"1")
    monkeypatch.setattr(vt, "_noreplace_fn", lambda *a: errno.ENOSYS)
    mv(acl, trash, "carl", "a.md", "b.md")
    assert vt._noreplace_fn is None


def test_other_errors_from_noreplace_are_failures_not_fallbacks(acl, vault, trash, monkeypatch):
    put(vault, "a.md", b"1")
    plain: list = []
    real = os.rename
    monkeypatch.setattr(os, "rename", lambda s, d, **k: plain.append(d) or real(s, d, **k))
    monkeypatch.setattr(vt, "_noreplace_fn", lambda *a: errno.EIO)
    with pytest.raises(ValueError, match="the move failed") as exc:
        mv(acl, trash, "carl", "a.md", "b.md")
    assert plain == [] and (vault / "a.md").exists()
    assert "I/O" not in str(exc.value) and "Input/output" not in str(exc.value)


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="renameat2 exists on Linux only")
def test_real_renameat2_refuses_to_replace(tmp_path):
    fn = vt._load_noreplace()
    if fn is None:
        pytest.skip("this kernel / libc has no renameat2")
    (tmp_path / "s").write_bytes(b"s")
    (tmp_path / "t").write_bytes(b"t")
    dfd = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        assert fn(dfd, b"s", dfd, b"t") == errno.EEXIST
        assert (tmp_path / "t").read_bytes() == b"t" and (tmp_path / "s").exists()
        assert fn(dfd, b"s", dfd, b"u") == 0
    finally:
        os.close(dfd)
    assert (tmp_path / "u").read_bytes() == b"s"


def test_the_loader_never_raises_and_is_none_off_linux(monkeypatch):
    monkeypatch.setattr(sys, "platform", "darwin")
    assert vt._load_noreplace() is None


def test_real_race_through_the_real_rename_path(acl, vault, trash, monkeypatch):
    """The real function of this platform (renameat2 on Linux): a file appearing right after
    the existence check survives. On platforms without it the documented fallback is used and
    only the happy path is checked."""
    monkeypatch.undo()  # undo the autouse "no noreplace": use what this platform really has
    if vt._noreplace_fn is None:
        pytest.skip("no no-replace rename on this platform (documented fallback)")
    put(vault, "a.md", b"mine")
    real_lstat = vt._lstat
    state = {"done": False}

    def lstat_then_race(fd, name):
        result = real_lstat(fd, name)
        if name == "c.md" and result is None and not state["done"]:
            state["done"] = True
            fd2 = os.open("c.md", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644, dir_fd=fd)
            os.write(fd2, b"victim")
            os.close(fd2)
        return result

    monkeypatch.setattr(vt, "_lstat", lstat_then_race)
    with pytest.raises(ValueError, match="already exists"):
        mv(acl, trash, "carl", "a.md", "c.md")
    assert (vault / "c.md").read_bytes() == b"victim" and (vault / "a.md").exists()


# --------------------------------------------------------- item 5: empty trash folders

def test_a_refused_trash_move_leaves_no_empty_trash_folders(acl, vault, trash, monkeypatch):
    put(vault, "d/e/a.md", b"1")

    def refuse(root, src, dst, *, create_dst):
        raise ValueError("refused")

    monkeypatch.setattr(vt, "_rename", refuse)
    with pytest.raises(ValueError):
        rm(acl, trash, "carl", "d/e/a.md")
    assert list((vault / ".trash").iterdir()) == []
    assert rows(trash) == [] and (vault / "d/e/a.md").exists()


def test_a_certain_rename_failure_leaves_no_empty_trash_folders(acl, vault, trash, monkeypatch):
    put(vault, "a.md", b"1")

    def fail(*a, **k):
        raise OSError(errno.EIO, "boom")

    monkeypatch.setattr(os, "rename", fail)
    with pytest.raises(ValueError, match="nothing was moved"):
        rm(acl, trash, "carl", "a.md")
    assert list((vault / ".trash").iterdir()) == []


def test_a_failed_pending_record_leaves_no_empty_trash_folders(acl, vault, trash, monkeypatch):
    put(vault, "d/a.md", b"1")

    def broken(**kw):
        raise RuntimeError("db is down")

    monkeypatch.setattr(trash, "add", broken)
    with pytest.raises(ValueError, match="nothing was moved"):
        rm(acl, trash, "carl", "d/a.md")
    assert list((vault / ".trash").iterdir()) == []


def test_an_uncertain_failure_keeps_the_folders_with_the_pending_entry(acl, vault, trash, monkeypatch):
    put(vault, "a.md", b"1")
    real = os.rename

    def after(src, dst, **kw):
        real(src, dst, **kw)
        raise OSError(errno.EIO, "boom")

    monkeypatch.setattr(os, "rename", after)
    monkeypatch.setattr(vt, "_verify_moved", lambda *a: (_ for _ in ()).throw(ValueError("x")))
    with pytest.raises(ValueError):
        rm(acl, trash, "carl", "a.md")
    assert len(trash_files(vault)) == 1  # the object is in the trash, nothing was removed


def test_forget_only_removes_empty_folders_it_names(acl, vault, trash):
    base = vault / ".trash" / "20240101T000000Z-aaaaaaaaaaaaaaaa"
    (base / "x" / "y").mkdir(parents=True)
    (base / "keep.txt").write_text("keep")
    parts = (".trash", base.name, "x", "y", "obj.md")
    vt._forget_trash_dirs(vault.resolve(), parts)
    assert not (base / "x").exists()  # x/y and x were empty and are ours
    assert (base / "keep.txt").read_text() == "keep" and base.exists()  # not empty: stays
    vt._forget_trash_dirs(vault.resolve(), parts)  # already gone: no error


def test_forget_never_follows_a_link(acl, vault, trash, tmp_path):
    outside = tmp_path / "outside"
    (outside / "inner").mkdir(parents=True)
    base = vault / ".trash" / "20240101T000000Z-bbbbbbbbbbbbbbbb"
    base.mkdir(parents=True)
    os.symlink(outside, base / "x")
    vt._forget_trash_dirs(vault.resolve(), (".trash", base.name, "x", "inner", "o.md"))
    assert (outside / "inner").is_dir()


# ------------------------------------------------------------- shared per-vault lock

def test_files_write_takes_the_vault_lock(acl, vault, trash):
    root = vault.resolve()
    done = threading.Event()

    def writer():
        t_files.write_file(acl, "carl", "p", "w.md", "x")
        done.set()

    with vault_fs.vault_lock(root):
        th = threading.Thread(target=writer)
        th.start()
        assert not done.wait(0.3)  # blocked behind a move or delete in progress
    th.join(5)
    assert done.is_set() and (vault / "w.md").read_text() == "x"


def test_move_and_write_share_one_lock_object(vault):
    assert vt._lock_for(vault.resolve()) is vault_fs.vault_lock(vault.resolve())
