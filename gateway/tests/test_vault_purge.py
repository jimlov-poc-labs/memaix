# SPDX-License-Identifier: AGPL-3.0-or-later
"""tools/vault_purge.py: the only code that really deletes vault files (trash phase 3).
Symbolic links are removed as links and never followed; only <vault>/.trash/<stamp>-<id> is touched."""

from __future__ import annotations

import ast
import os
import re
from pathlib import Path

import pytest

from memaix_gateway.tools import vault_purge as vp

UNIQUE = "20260101T120000Z-0123456789abcdef"
OTHER = "20260101T120000Z-fedcba9876543210"
SRC = Path(vp.__file__).resolve().parents[1]


@pytest.fixture()
def vault(tmp_path):
    root = tmp_path / "vault"
    (root / ".trash" / UNIQUE).mkdir(parents=True)
    (root / ".trash" / OTHER / "keep").mkdir(parents=True)
    (root / ".trash" / OTHER / "keep" / "k.md").write_text("keep")
    (root / "memory").mkdir()
    (root / "memory" / "m.md").write_text("state")
    (root / "notes.md").write_text("notes")
    return root


@pytest.fixture()
def outside(tmp_path):
    out = tmp_path / "outside"
    (out / "sub").mkdir(parents=True)
    (out / "sub" / "precious.md").write_text("precious")
    (out / "file.md").write_text("precious")
    return out


def entry(vault) -> Path:
    return vault / ".trash" / UNIQUE


def fill(vault, files=("a.md", "d/b.md", "d/e/c.md")):
    for rel in files:
        p = entry(vault) / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(rel)
    return len(files)


def untouched(vault):
    assert (vault / ".trash" / OTHER / "keep" / "k.md").read_text() == "keep"
    assert (vault / "memory" / "m.md").read_text() == "state"
    assert (vault / "notes.md").read_text() == "notes"
    assert (vault / ".trash").is_dir()


def test_purge_removes_only_the_entry(vault):
    fill(vault)
    out = vp.purge_entry(vault, UNIQUE)
    assert out.deleted == 5
    assert out.already_gone is False
    assert not entry(vault).exists()
    untouched(vault)


def test_an_empty_entry_is_removed(vault):
    assert vp.purge_entry(vault, UNIQUE).deleted == 0
    assert not entry(vault).exists()
    untouched(vault)


def test_missing_entry_or_missing_trash_is_already_gone(vault, tmp_path):
    vp.purge_entry(vault, UNIQUE)
    assert vp.purge_entry(vault, UNIQUE).already_gone is True
    empty = tmp_path / "v2"
    empty.mkdir()
    assert vp.purge_entry(empty, UNIQUE).already_gone is True


@pytest.mark.parametrize("target", ["outside_dir", "outside_file", "state", "trash", "vault_root", "other_entry"])
def test_symlinks_inside_the_entry_are_removed_and_never_followed(vault, outside, target):
    fill(vault)
    dest = {
        "outside_dir": outside, "outside_file": outside / "file.md", "state": vault / "memory", "trash": vault / ".trash",
        "vault_root": vault, "other_entry": vault / ".trash" / OTHER,
    }[target]
    os.symlink(dest, entry(vault) / "d" / "link")
    os.symlink(dest, entry(vault) / "toplink")
    os.symlink("/nonexistent/anywhere", entry(vault) / "dangling")
    vp.purge_entry(vault, UNIQUE)
    assert not entry(vault).exists()
    assert (outside / "sub" / "precious.md").read_text() == "precious"
    assert (outside / "file.md").read_text() == "precious"
    untouched(vault)


def test_a_link_to_the_entry_folder_itself_is_removed_as_a_link(vault):
    fill(vault)
    os.symlink(entry(vault), entry(vault) / "d" / "loop")
    vp.purge_entry(vault, UNIQUE)
    assert not entry(vault).exists()
    untouched(vault)


def test_entry_that_is_a_symlink_is_refused_and_nothing_is_deleted(vault, outside):
    entry(vault).rmdir()
    os.symlink(outside, entry(vault))
    with pytest.raises(vp.PurgeError) as exc:
        vp.purge_entry(vault, UNIQUE)
    assert exc.value.deleted == 0
    assert (outside / "sub" / "precious.md").exists()
    assert os.path.islink(entry(vault))
    untouched(vault)


def test_entry_that_is_a_file_is_refused(vault):
    entry(vault).rmdir()
    entry(vault).write_text("x")
    with pytest.raises(vp.PurgeError):
        vp.purge_entry(vault, UNIQUE)
    assert entry(vault).read_text() == "x"


def test_trash_folder_that_is_a_symlink_is_refused(vault, outside, tmp_path):
    (outside / UNIQUE).mkdir()
    (outside / UNIQUE / "x.md").write_text("precious")
    real = vault / ".trash"
    real.rename(tmp_path / "moved-trash")
    os.symlink(outside, real)
    with pytest.raises(vp.PurgeError):
        vp.purge_entry(vault, UNIQUE)
    assert (outside / UNIQUE / "x.md").read_text() == "precious"


@pytest.mark.parametrize(
    "name",
    [
        "", ".", "..", ".trash", "a/b", "../x", f"../{UNIQUE}", f".trash/{UNIQUE}", "20260101T120000Z-0123456789ABCDEF",
        "20260101T120000Z-0123456789abcde", "20260101T120000Z-0123456789abcdef0", "2026010T120000Z-0123456789abcdef",
        "２0260101T120000Z-0123456789abcdef", UNIQUE + "\n", UNIQUE + "/", "/" + UNIQUE, UNIQUE.replace("T", "t"), None, 5,
    ],
)
def test_names_that_are_not_exactly_stamp_dash_16_hex_are_refused(vault, name):
    fill(vault)
    with pytest.raises(vp.PurgeError):
        vp.purge_entry(vault, name)
    assert (entry(vault) / "d" / "e" / "c.md").exists()
    untouched(vault)


def test_over_the_entry_cap_nothing_is_deleted(vault, monkeypatch):
    fill(vault, [f"f{i}.md" for i in range(6)])
    monkeypatch.setattr(vp, "MAX_ENTRIES", 5)
    with pytest.raises(vp.PurgeError, match="too_large") as exc:
        vp.purge_entry(vault, UNIQUE)
    assert exc.value.deleted == 0
    assert sorted(p.name for p in entry(vault).iterdir()) == [f"f{i}.md" for i in range(6)]


def test_over_the_depth_cap_nothing_is_deleted(vault, monkeypatch):
    fill(vault, ["a/b/c/d/e/f.md"])
    monkeypatch.setattr(vp, "MAX_DEPTH", 3)
    with pytest.raises(vp.PurgeError, match="too_large") as exc:
        vp.purge_entry(vault, UNIQUE)
    assert exc.value.deleted == 0
    assert (entry(vault) / "a/b/c/d/e/f.md").exists()


def test_at_the_caps_it_still_works(vault, monkeypatch):
    fill(vault, [f"f{i}.md" for i in range(5)])
    monkeypatch.setattr(vp, "MAX_ENTRIES", 5)
    assert vp.purge_entry(vault, UNIQUE).deleted == 5


def test_the_cap_is_enforced_again_during_the_delete(vault, monkeypatch):
    fill(vault, [f"f{i}.md" for i in range(6)])
    monkeypatch.setattr(vp, "_scan", lambda *a, **k: None)  # as if the folder grew after the count
    monkeypatch.setattr(vp, "MAX_ENTRIES", 5)
    with pytest.raises(vp.PurgeError, match="too_large") as exc:
        vp.purge_entry(vault, UNIQUE)
    assert exc.value.deleted == 6 - len(list(entry(vault).iterdir()))
    assert exc.value.deleted >= 5


def test_a_special_file_is_refused_before_anything_is_deleted(vault):
    fill(vault)
    os.mkfifo(entry(vault) / "d" / "pipe")
    with pytest.raises(vp.PurgeError, match="not a file") as exc:
        vp.purge_entry(vault, UNIQUE)
    assert exc.value.deleted == 0
    assert (entry(vault) / "a.md").exists()
    assert (entry(vault) / "d" / "b.md").exists()


def test_a_special_file_appearing_after_the_count_stops_the_purge(vault, monkeypatch):
    fill(vault, ["a.md"])
    real_scan = vp._scan

    def scan_then_add(fd, depth, seen):
        real_scan(fd, depth, seen)
        if depth == 0:
            os.mkfifo(entry(vault) / "pipe")

    monkeypatch.setattr(vp, "_scan", scan_then_add)
    with pytest.raises(vp.PurgeError):
        vp.purge_entry(vault, UNIQUE)
    assert os.path.exists(entry(vault) / "pipe")  # the purge stopped at the first odd item
    untouched(vault)


def test_a_folder_swapped_for_a_link_after_the_count_is_unlinked_not_followed(vault, outside, monkeypatch):
    fill(vault, ["d/b.md"])
    real_scan = vp._scan

    def scan_then_swap(fd, depth, seen):
        real_scan(fd, depth, seen)
        if depth == 0:
            (entry(vault) / "d" / "b.md").unlink()
            (entry(vault) / "d").rmdir()
            os.symlink(outside, entry(vault) / "d")

    monkeypatch.setattr(vp, "_scan", scan_then_swap)
    vp.purge_entry(vault, UNIQUE)
    assert not entry(vault).exists()
    assert (outside / "sub" / "precious.md").read_text() == "precious"


def test_a_failure_half_way_reports_how_much_was_deleted_in_fixed_text(vault, monkeypatch):
    fill(vault, [f"secret-name-{i}.md" for i in range(4)])
    real = os.unlink
    calls = []

    def flaky(name, *, dir_fd=None):
        calls.append(name)
        if len(calls) == 3:
            raise PermissionError(13, "denied", f"/very/secret/{name}")
        return real(name, dir_fd=dir_fd)

    monkeypatch.setattr(os, "unlink", flaky)
    with pytest.raises(vp.PurgeError) as exc:
        vp.purge_entry(vault, UNIQUE)
    assert exc.value.deleted == 2
    text = str(exc.value)
    assert text == "the purge failed"
    assert "secret" not in text
    assert str(vault) not in text
    assert exc.value.__cause__ is None
    assert exc.value.__suppress_context__ is True


def test_a_failure_before_anything_is_removed_says_zero(vault, monkeypatch):
    fill(vault, ["a.md"])
    monkeypatch.setattr(os, "unlink", lambda *a, **k: (_ for _ in ()).throw(PermissionError(13, "denied")))
    with pytest.raises(vp.PurgeError) as exc:
        vp.purge_entry(vault, UNIQUE)
    assert exc.value.deleted == 0
    assert (entry(vault) / "a.md").exists()


def test_failure_to_remove_the_entry_folder_itself_counts_what_went_before(vault, monkeypatch):
    fill(vault, ["a.md"])
    real = os.rmdir

    def deny_entry(name, *, dir_fd=None):
        if name == UNIQUE:
            raise OSError(1, "no")
        return real(name, dir_fd=dir_fd)

    monkeypatch.setattr(os, "rmdir", deny_entry)
    with pytest.raises(vp.PurgeError) as exc:
        vp.purge_entry(vault, UNIQUE)
    assert exc.value.deleted == 1
    assert entry(vault).is_dir()
    assert not any(entry(vault).iterdir())


def test_the_vault_root_missing_is_an_error(tmp_path):
    with pytest.raises(vp.PurgeError, match="not available"):
        vp.purge_entry(tmp_path / "nope", UNIQUE)


def test_platform_without_directory_descriptors_fails_closed(vault, monkeypatch):
    fill(vault)
    monkeypatch.setattr(vp, "_FD_OK", False)
    with pytest.raises(vp.PurgeError, match="cannot purge"):
        vp.purge_entry(vault, UNIQUE)
    assert (entry(vault) / "a.md").exists()


def test_the_purge_holds_the_vault_lock(vault, monkeypatch):
    from memaix_gateway import vault_fs

    fill(vault, ["a.md"])
    seen = []
    real = os.unlink

    def watch(name, *, dir_fd=None):
        seen.append(vault_fs.vault_lock(vault.resolve()).locked())
        return real(name, dir_fd=dir_fd)

    monkeypatch.setattr(os, "unlink", watch)
    vp.purge_entry(vault, UNIQUE)
    assert seen == [True]


# The structural guarantee: nothing else in the vault/file tool code deletes a user file.
_DELETE_NAMES = {"os.unlink", "os.remove", "os.rmdir", "os.removedirs", "shutil.rmtree"}


def _delete_calls(path: Path) -> list[str]:
    """Every call to a deleting function in the module (AST: docstrings and comments do not count)."""
    found = []
    for node in ast.walk(ast.parse(path.read_text())):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)):
            continue
        base = node.func.value.id if isinstance(node.func.value, ast.Name) else "?"
        dotted = f"{base}.{node.func.attr}"
        if dotted in _DELETE_NAMES or node.func.attr in ("unlink", "rmdir", "rmtree", "removedirs"):
            found.append(dotted)
    return found


def test_only_vault_purge_deletes_user_files():
    """Scope: the VAULT code only (tools/, vault_fs.py and web/api/files*.py), not the whole source tree. Other removals
    exist on purpose and are not user files: access_admin.py removes a vault it has just created when project creation
    fails (tests/test_access_admin.py::test_the_only_rmtree_in_access_admin_can_only_hit_a_vault_it_just_created pins
    that), and temp and secret files are removed elsewhere."""
    files = sorted(set(SRC.glob("tools/*.py")) | {SRC / "vault_fs.py"} | set(SRC.glob("web/api/files*.py")))
    deleting = {p.relative_to(SRC).as_posix(): sorted(_delete_calls(p)) for p in files if _delete_calls(p)}
    # vault_trash.py: its one os.rmdir of an EMPTY folder it just made under .trash (see its docstring and test_vault_trash.py)
    assert deleting == {
        "tools/vault_purge.py": ["os.rmdir", "os.rmdir", "os.unlink"],
        "tools/vault_trash.py": ["os.rmdir"],
    }


def test_vault_purge_never_deletes_by_path():
    src = (SRC / "tools/vault_purge.py").read_text()
    calls = re.findall(r"\bos\.(unlink|rmdir)\(([^)]*)\)", src)
    assert calls == [("unlink", "name, dir_fd=fd"), ("rmdir", "name, dir_fd=fd"), ("rmdir", "unique, dir_fd=tfd")]
