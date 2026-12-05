# SPDX-License-Identifier: AGPL-3.0-or-later
"""The text write paths (files_write, nc_files_write, routed or not) refuse names that need binary content, and a
rename may not change a file's type: the same rule on every path that reaches the storage."""

# ruff: noqa: F811, F401
from __future__ import annotations

import pytest

from memaix_gateway import server
from tests.test_file_store_move_delete import world
from tests.test_file_store_read_paths import ACTIVE, GATE_ON, env, on

BINARY_ONLY = [
    "png", "jpg", "jpeg", "webp", "gif", "pdf", "docx", "xlsx", "pptx", "epub",
    "docm", "xlsm", "pptm", "dotm", "xlsb", "odt", "ods", "odp", "zip", "jar", "DOCX", "Pdf",
]
TEXT_OK = ["md", "txt", "csv", "html", "json", "yaml", "py", "xml", "tsv"]
MODES = ["legacy", "routed"]


@pytest.fixture(params=MODES)
def mode(request, world):
    if request.param == "routed":
        world.cfg.update(GATE_ON)
        world.mark(**ACTIVE)
    return request.param


def _text_tools():
    return {"files_write": server.files_write, "nc_files_write": server.nc_files_write}


def _stored(world) -> set[str]:
    names = {k for k in world.nc.files}
    names |= {str(p.relative_to(world.vault)) for p in world.vault.rglob("*") if p.is_file()}
    return names


@pytest.mark.parametrize("ext", BINARY_ONLY)
@pytest.mark.parametrize("tool", ["files_write", "nc_files_write"])
def test_text_write_of_binary_types_is_refused_everywhere(world, mode, tool, ext):
    before = _stored(world)
    with pytest.raises(ValueError) as caught:
        _text_tools()[tool]("proj", f"docs/evil.{ext}", "PK\x03\x04 text that looks like an archive")
    assert str(caught.value) == f"Files of type .{ext.lower()} cannot be written as text; use nc_files_write_binary (base64)."
    assert _stored(world) == before


@pytest.mark.parametrize("ext", TEXT_OK)
@pytest.mark.parametrize("tool", ["files_write", "nc_files_write"])
def test_text_types_are_still_written_as_text(world, mode, tool, ext):
    _text_tools()[tool]("proj", f"docs/fine.{ext}", "hello åäö\n")
    assert any(name.endswith(f"docs/fine.{ext}") for name in _stored(world))


@pytest.mark.parametrize("ext", ["md", "txt", "csv", "TXT"])
@pytest.mark.parametrize("tool", ["files_write", "nc_files_write"])
def test_nul_in_md_txt_csv_text_is_refused(world, mode, tool, ext):
    before = _stored(world)
    with pytest.raises(ValueError) as caught:
        _text_tools()[tool]("proj", f"docs/nul.{ext}", "a,b\n\x00,c")
    assert str(caught.value) == (
        f"The .{ext.lower()} file contains a NUL character. Remove it or save the file as plain UTF-8 text."
    )
    assert _stored(world) == before


def test_vault_state_writes_do_not_depend_on_the_new_rule(world):
    server.files_write("proj", "memory/note.md", "state text")
    assert "memory/note.md" in _stored(world)


# ------------------------------------------------------------------ rename must keep the type

RENAME_MSG = "Renaming a file to a different type is not allowed; upload it again with the correct type."


def _seed(world, name: str, in_vault: bool) -> None:
    if in_vault:
        target = world.vault / "docs" / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"%PDF-1.7 x")
    else:
        world.nc.put(f"docs/{name}", b"%PDF-1.7 x")


def _move(world, mode, src: str, dst: str):
    if mode == "legacy":
        return server.nc_files_move("proj", f"docs/{src}", f"docs/{dst}")
    return server.files_move("proj", f"docs/{src}", f"docs/{dst}")


@pytest.mark.parametrize(
    "src,dst", [("a.pdf", "b.docx"), ("a.docx", "b.pdf"), ("a.txt", "b.docx"), ("a", "b.xlsx"), ("a.csv", "b.png"), ("a.md", "b.epub"), ("a.PDF", "b.Docx")]
)
@pytest.mark.parametrize("tool", ["nc_files_move", "files_move"])
def test_rename_to_another_allowed_type_is_refused(world, mode, tool, src, dst):
    in_vault = tool == "files_move" and mode == "legacy"
    if tool == "files_move" and mode == "routed":
        in_vault = False
    _seed(world, src, in_vault)
    before = _stored(world)
    with pytest.raises(ValueError) as caught:
        getattr(server, tool)("proj", f"docs/{src}", f"docs/{dst}")
    assert str(caught.value) == RENAME_MSG
    assert _stored(world) == before


@pytest.mark.parametrize(
    "src,dst", [("a.pdf", "b.pdf"), ("a.PDF", "b.pdf"), ("a.txt", "b.md"), ("a.md", "b.csv"), ("a.jpg", "b.jpeg"), ("a.zip", "b.zip"),
                ("a.pdf", "b.bin"), ("a.bin", "b.dat"), ("a", "b")]
)
def test_rename_within_a_type_or_between_unlisted_types_still_works(world, mode, src, dst):
    in_vault = mode == "legacy"
    _seed(world, src, in_vault)
    tool = "files_move" if in_vault else "nc_files_move"
    assert getattr(server, tool)("proj", f"docs/{src}", f"docs/{dst}")["moved"] is True
