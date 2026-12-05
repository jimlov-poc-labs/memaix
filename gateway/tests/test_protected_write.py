# SPDX-License-Identifier: AGPL-3.0-or-later
"""Overwriting an EXISTING protected file (decisions/, agent/, *-approved*, *-draft-N*)
through files_write, nc_files_write and nc_files_write_binary needs protected=true.
New files there are created freely (decisions and drafts are append-only);
create_only always passes. The same rule on every path: text and binary, both layers,
every spelling of the path."""

from __future__ import annotations

import base64
import os

import pytest

from memaix_gateway.acl import Acl
from memaix_gateway.connectors.adapters.files_webdav import FileExists
from memaix_gateway.tools import files as t_files
from memaix_gateway.tools import nc_files as t_nc

# Spellings the caller sends. Each names a file by its own literal name (a case,
# unicode or backslash variant is a different file on a POSIX filesystem and on a
# case-sensitive Nextcloud), and every one of them must be recognised as protected.
SPELLINGS = [
    "decisions/d1.md",
    "Decisions/d1.md",
    "DECISIONS/d1.md",
    "/decisions/d1.md",
    "decisions\\d1.md",
    "x/../decisions/d1.md",
    "decisions/./d1.md",
    "dec\u200bisions/d1.md",  # zero-width space
    "\uff44ecisions/d1.md",  # fullwidth d (NFKC)
    "agent/notes.md",
    "Agent/notes.md",
    "docs/plan-approved.md",
    "docs/Plan-APPROVED.md",
    "docs/spec-draft-2.md",
    "docs/spec-draft-\uff12.md",  # fullwidth digit
]
NEW_FILE_PATHS = ["decisions/new.md", "agent/new.md", "docs/new-approved.md", "docs/new-draft-1.md"]
ID = SPELLINGS


@pytest.fixture()
def acl(tmp_path):
    vault = tmp_path / "v"
    vault.mkdir()
    return Acl(
        users={"carl": {"grants": {"p": "collaborator"}}, "rae": {"grants": {"p": "reader"}}},
        projects={"p": {"vault": str(vault)}},
    )


def _vault(acl):
    from pathlib import Path

    return Path(acl.resource("p", "vault"))


def _seed(vault, *rels):
    for rel in rels:
        f = vault / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text("old", encoding="utf-8")


@pytest.mark.parametrize("spelling", SPELLINGS, ids=ID)
def test_vault_overwrite_of_existing_protected_file_needs_flag(acl, spelling):
    vault = _vault(acl)
    real = os.path.normpath(spelling.lstrip("/"))
    _seed(vault, real)
    with pytest.raises(ValueError, match="protected=true"):
        t_files.write_file(acl, "carl", "p", spelling, "new")
    assert (vault / real).read_text(encoding="utf-8") == "old"
    assert t_files.write_file(acl, "carl", "p", spelling, "new", True).startswith("ok")
    assert (vault / real).read_text(encoding="utf-8") == "new"


@pytest.mark.parametrize("path", NEW_FILE_PATHS)
def test_vault_new_protected_file_needs_no_flag(acl, path):
    assert t_files.write_file(acl, "carl", "p", path, "fresh").startswith("ok")
    assert (_vault(acl) / path).read_text(encoding="utf-8") == "fresh"


def test_vault_second_write_to_the_new_file_is_the_overwrite(acl):
    t_files.write_file(acl, "carl", "p", "decisions/n.md", "one")
    with pytest.raises(ValueError, match="protected=true"):
        t_files.write_file(acl, "carl", "p", "decisions/n.md", "two")
    assert (_vault(acl) / "decisions/n.md").read_text(encoding="utf-8") == "one"


def test_vault_ordinary_files_are_unaffected(acl):
    _seed(_vault(acl), "docs/a.md")
    assert t_files.write_file(acl, "carl", "p", "docs/a.md", "new").startswith("ok")
    assert (_vault(acl) / "docs/a.md").read_text(encoding="utf-8") == "new"


def test_vault_symlink_into_decisions_is_seen_by_the_resolved_spelling(acl):
    vault = _vault(acl)
    _seed(vault, "decisions/d1.md")
    (vault / "alias").symlink_to(vault / "decisions")
    with pytest.raises(ValueError, match="protected=true"):
        t_files.write_file(acl, "carl", "p", "alias/d1.md", "new")
    assert (vault / "decisions/d1.md").read_text(encoding="utf-8") == "old"


@pytest.mark.parametrize("flag", ["false", "true", 1, 0, None, "yes"])
def test_vault_protected_must_be_a_real_boolean(acl, flag):
    _seed(_vault(acl), "decisions/d1.md")
    with pytest.raises(ValueError, match="true or false"):
        t_files.write_file(acl, "carl", "p", "decisions/d1.md", "new", flag)
    assert (_vault(acl) / "decisions/d1.md").read_text(encoding="utf-8") == "old"


def test_vault_reader_is_still_refused(acl):
    from memaix_gateway.acl import AccessDenied

    with pytest.raises(AccessDenied):
        t_files.write_file(acl, "rae", "p", "decisions/n.md", "x", True)


def test_vault_error_text_names_the_flag_and_no_path(acl):
    _seed(_vault(acl), "decisions/secret-name.md")
    with pytest.raises(ValueError, match="protected=true") as exc:
        t_files.write_file(acl, "carl", "p", "decisions/secret-name.md", "x")
    assert "secret-name" not in str(exc.value)


# ---------------------------------------------------------------- Nextcloud layer

class _Store:
    """The slice of the WebDAV adapter the write tools touch: PUT with optional create-only."""

    def __init__(self):
        self.files: dict[str, bytes] = {}
        self.puts: list[tuple[str, bool]] = []

    def _put(self, path, data, create_only):
        from memaix_gateway.connectors.adapters.files_webdav import clean_path

        key = clean_path(path)
        self.puts.append((key, create_only))
        if create_only and key in self.files:
            raise FileExists(key)
        self.files[key] = data
        return f"ok: {path}"

    def write_file(self, path, content, *, create_only=False):
        return self._put(path, content.encode(), create_only)

    def write_binary(self, path, data, *, create_only=False):
        return self._put(path, data, create_only)


B64 = base64.b64encode(b"new bytes").decode()


def _nc_text(acl, store, path, **kw):
    return t_nc.nc_files_write(acl, "carl", "p", path, "new", _files=store, **kw)


def _nc_bin(acl, store, path, **kw):
    return t_nc.nc_files_write_binary(acl, "carl", "p", path, B64, _files=store, **kw)


WRITERS = [pytest.param(_nc_text, {"create_only": False}, id="text"), pytest.param(_nc_bin, {"create_only": False}, id="binary")]


@pytest.mark.parametrize("spelling", [s for s in SPELLINGS if "\\" not in s and "/./" not in s and "x/.." not in s])
@pytest.mark.parametrize(("writer", "kw"), WRITERS)
def test_nc_overwrite_of_existing_protected_file_needs_flag(acl, writer, kw, spelling):
    from memaix_gateway.connectors.adapters.files_webdav import clean_path

    store = _Store()
    real = clean_path(spelling)
    store.files[real] = b"old"
    with pytest.raises(ValueError, match="protected=true"):
        writer(acl, store, spelling, **kw)
    assert store.files[real] == b"old"
    writer(acl, store, spelling, protected=True, **kw)
    assert store.files[real] != b"old"


@pytest.mark.parametrize("spelling", ["decisions\\d1.md", "decisions/./d1.md", "x/../decisions/d1.md"])
@pytest.mark.parametrize(("writer", "kw"), WRITERS)
def test_nc_odd_spellings_are_refused_by_the_adapter_not_written(acl, writer, kw, spelling):
    store = _Store()
    store.files["decisions/d1.md"] = b"old"
    with pytest.raises(ValueError):
        writer(acl, store, spelling, **kw)
    assert store.files == {"decisions/d1.md": b"old"}


@pytest.mark.parametrize("path", NEW_FILE_PATHS)
@pytest.mark.parametrize(("writer", "kw"), WRITERS)
def test_nc_new_protected_file_needs_no_flag(acl, writer, kw, path):
    store = _Store()
    writer(acl, store, path, **kw)
    assert path in store.files


@pytest.mark.parametrize(("writer", "kw"), WRITERS)
def test_nc_protected_write_is_atomic_create_only_on_the_wire(acl, writer, kw):
    store = _Store()
    writer(acl, store, "decisions/d1.md", **kw)
    writer(acl, store, "docs/free.md", **kw)
    writer(acl, store, "decisions/d2.md", protected=True, **kw)
    assert store.puts == [("decisions/d1.md", True), ("docs/free.md", False), ("decisions/d2.md", False)]


def test_nc_create_only_always_passes_and_keeps_its_own_message(acl):
    store = _Store()
    _nc_text(acl, store, "decisions/d1.md", create_only=True)
    with pytest.raises(ValueError, match="create_only refuses"):
        _nc_text(acl, store, "decisions/d1.md", create_only=True)
    _nc_bin(acl, store, "agent/b.txt")  # binary default is create_only=True
    with pytest.raises(ValueError, match="create_only refuses"):
        _nc_bin(acl, store, "agent/b.txt")


def test_nc_binary_default_still_never_overwrites_ordinary_files(acl):
    store = _Store()
    _nc_bin(acl, store, "docs/a.txt")
    with pytest.raises(ValueError, match="create_only refuses"):
        _nc_bin(acl, store, "docs/a.txt")


@pytest.mark.parametrize("flag", ["false", 1, None])
@pytest.mark.parametrize("writer", [_nc_text, _nc_bin])
def test_nc_protected_must_be_a_real_boolean(acl, writer, flag):
    store = _Store()
    with pytest.raises(ValueError, match="true or false"):
        writer(acl, store, "decisions/d1.md", protected=flag)
    assert store.files == {}


def test_nc_error_text_names_the_flag_and_no_path(acl):
    store = _Store()
    store.files["decisions/secret-name.md"] = b"old"
    with pytest.raises(ValueError, match="protected=true") as exc:
        _nc_text(acl, store, "decisions/secret-name.md")
    assert "secret-name" not in str(exc.value)


def test_vault_a_file_in_the_way_of_a_parent_folder_keeps_its_own_error(acl):
    _seed(_vault(acl), "docs/a.md", "decisions/a.md")
    with pytest.raises(OSError) as exc:  # as before the change: an ordinary filesystem error, not the protected-path text
        t_files.write_file(acl, "carl", "p", "docs/a.md/b.md", "x")
    assert "protected" not in str(exc.value)
    with pytest.raises(OSError) as exc2:
        t_files.write_file(acl, "carl", "p", "decisions/a.md/b.md", "x")
    assert "protected" not in str(exc2.value)
