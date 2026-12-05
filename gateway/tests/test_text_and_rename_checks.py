# SPDX-License-Identifier: AGPL-3.0-or-later
"""The text write paths (files_write, nc_files_write, routed or not) accept only the allowlisted text types
(md txt csv tsv json yaml yml xml rst log) and refuse everything else, and a rename may not change a file's type nor
move a file to an unapproved one: the same rule on every path that reaches the storage."""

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
TEXT_OK = ["md", "txt", "csv", "tsv", "json", "yaml", "yml", "xml", "rst", "log", "MD", "Json"]
TEXT_REFUSED = ["html", "htm", "py", "sh", "js", "exe", "bat", "svg", "php", "env", "bin", "tar", "gz", "db", "toml", "ini", "cfg", "sql"]
TEXT_ALLOWED_LIST = "md, txt, csv, tsv, json, yaml, yml, xml, rst, log"
RENAME_ALLOWED_LIST = "png, jpg, jpeg, webp, gif, pdf, docx, xlsx, pptx, csv, txt, md, epub, tsv, json, yaml, yml, xml, rst, log"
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
                ("a.json", "b.yaml"), ("a.py", "b.py"), ("a.HTML", "b.html"), ("a.bin", "b.bin"), ("a", "b")]
)
def test_rename_within_a_type_or_to_the_same_unapproved_type_still_works(world, mode, src, dst):
    in_vault = mode == "legacy"
    _seed(world, src, in_vault)
    tool = "files_move" if in_vault else "nc_files_move"
    assert getattr(server, tool)("proj", f"docs/{src}", f"docs/{dst}")["moved"] is True


# ------------------------------------------------------------------ text writes: allowlist only

def _no_ext_message() -> str:
    return f"The file name has no extension. Allowed text types: {TEXT_ALLOWED_LIST}."


@pytest.mark.parametrize("ext", TEXT_REFUSED)
@pytest.mark.parametrize("tool", ["files_write", "nc_files_write"])
def test_text_write_of_unlisted_types_is_refused_everywhere(world, mode, tool, ext):
    before = _stored(world)
    with pytest.raises(ValueError) as caught:
        _text_tools()[tool]("proj", f"docs/page.{ext}", "<p>hello</p>")
    assert str(caught.value) == f"Files of type .{ext} cannot be written as text. Allowed text types: {TEXT_ALLOWED_LIST}."
    assert _stored(world) == before


@pytest.mark.parametrize("tool", ["files_write", "nc_files_write"])
def test_text_write_without_extension_is_refused_everywhere(world, mode, tool):
    before = _stored(world)
    with pytest.raises(ValueError) as caught:
        _text_tools()[tool]("proj", "docs/Makefile", "all:\n")
    assert str(caught.value) == _no_ext_message()
    assert _stored(world) == before


@pytest.mark.parametrize("name", ["docs/x.md.", "docs/x.md ", "docs/.md", "docs/x.html.md.", "docs/x.exe "])
@pytest.mark.parametrize("tool", ["files_write", "nc_files_write"])
def test_text_write_of_odd_names_is_refused_everywhere(world, mode, tool, name):
    before = _stored(world)
    with pytest.raises(ValueError):
        _text_tools()[tool]("proj", name, "text")
    assert _stored(world) == before


@pytest.mark.parametrize("ext", ["json", "yaml", "xml", "log"])
@pytest.mark.parametrize("tool", ["files_write", "nc_files_write"])
def test_nul_in_any_allowed_text_type_is_refused(world, mode, tool, ext):
    before = _stored(world)
    with pytest.raises(ValueError) as caught:
        _text_tools()[tool]("proj", f"docs/nul.{ext}", "a\x00b")
    assert str(caught.value) == f"The .{ext} file contains a NUL character. Remove it or save the file as plain UTF-8 text."
    assert _stored(world) == before


@pytest.mark.parametrize("name", ["memory/page.html", "memory/Makefile", "backlog/x.py", "pm/run.sh"])
def test_files_write_on_state_folders_is_a_user_write_and_follows_the_allowlist(world, mode, name):
    before = _stored(world)
    with pytest.raises(ValueError, match="written as text|no extension"):
        server.files_write("proj", name, "x")
    assert _stored(world) == before


@pytest.mark.parametrize("bad", [None, 7, b"x.md", ["a.md"]])
def test_check_text_write_fails_closed_on_a_path_that_is_not_text(bad):
    from memaix_gateway.web.api.upload_content import ContentRejected, check_text_write

    with pytest.raises(ContentRejected):
        check_text_write(bad, "x")


def test_the_allowlist_is_one_constant():
    from memaix_gateway.web.api import upload_content as uc

    assert tuple(uc.ALLOWED_TEXT_EXTENSIONS) == ("md", "txt", "csv", "tsv", "json", "yaml", "yml", "xml", "rst", "log")


def test_state_tools_do_not_pass_through_the_text_write_check(world, monkeypatch):
    """memory_write/append, backlog_add, pm_raid_add, the profile and the onboarding flag write through their own
    functions: none of them calls check_text_write (a tripwire on every module that imports it)."""
    from memaix_gateway import file_store
    from memaix_gateway.tools import files as t_files_mod
    from memaix_gateway.tools import nc_files as t_nc_mod

    def tripwire(*_a, **_k):
        raise AssertionError("a state write went through check_text_write")

    for mod in (file_store, t_files_mod, t_nc_mod):
        monkeypatch.setattr(mod, "check_text_write", tripwire)
    assert server.memory_write("proj", "state-note", "some memory text")["path"] == "state-note"
    server.memory_append("proj", "state-note", "more")
    assert server.backlog_add("proj", "A title", "A description")
    assert server.pm_raid_add("proj", "risk", "something could go wrong")
    assert "some memory text" in server.memory_read("proj", "state-note")["content"]


def test_onboarding_profile_and_flag_do_not_pass_through_the_text_write_check(tmp_path, monkeypatch):
    from memaix_gateway import file_store
    from memaix_gateway.tools import files as t_files_mod
    from memaix_gateway.tools import nc_files as t_nc_mod
    from memaix_gateway.tools import onboarding

    def tripwire(*_a, **_k):
        raise AssertionError("a state write went through check_text_write")

    for mod in (file_store, t_files_mod, t_nc_mod):
        monkeypatch.setattr(mod, "check_text_write", tripwire)
    monkeypatch.setattr(onboarding, "_git_commit", lambda *_a, **_k: None)
    assert onboarding.complete_onboarding("alice", tmp_path, "my profile")["ok"] is True
    assert (tmp_path / "shared" / "om-alice.md").is_file()
    assert (tmp_path / "_system" / "onboarding.json").is_file()


# ------------------------------------------------------------------ renames: approved targets only

LEGACY_PY = "A .py file can only be renamed to the same type (.py)."
LEGACY_NONE = "A file without an extension can only be renamed to a name without an extension."
NONE_TARGET = f"Renaming to a name without an extension is not allowed; allowed types: {RENAME_ALLOWED_LIST}."


def _rename_target(ext: str) -> str:
    return f"Renaming to .{ext} is not allowed; allowed types: {RENAME_ALLOWED_LIST}."


def _where(mode: str, tool: str) -> bool:
    """True when this tool/mode pair works on the local vault (else on the Nextcloud fake)."""
    return tool == "files_move" and mode == "legacy"


@pytest.mark.parametrize("tool", ["nc_files_move", "files_move"])
@pytest.mark.parametrize(
    "src,dst,message",
    [
        ("a.md", "b.html", _rename_target("html")),
        ("a.txt", "b.py", _rename_target("py")),
        ("a.json", "b.SH", _rename_target("sh")),
        ("a.csv", "b", NONE_TARGET),
        ("a.pdf", "b.exe", _rename_target("exe")),
        ("a.docx", "b.bin", _rename_target("bin")),
        ("a.md", "b.md.", "The file name ends with a space or a dot. Remove it and try again."),
        ("a.py", "b.html", LEGACY_PY),
        ("a.py", "b", LEGACY_PY),
        ("a", "b.py", LEGACY_NONE),
        ("a.html", "b.py", "A .html file can only be renamed to the same type (.html)."),
        ("a.pdf", "b.json", RENAME_MSG),
        ("a.py", "b.md", RENAME_MSG),
        ("a", "b.md", RENAME_MSG),
    ],
)
def test_rename_to_an_unapproved_type_is_refused(world, mode, tool, src, dst, message):
    _seed(world, src, _where(mode, tool))
    before = _stored(world)
    with pytest.raises(ValueError) as caught:
        getattr(server, tool)("proj", f"docs/{src}", f"docs/{dst}")
    assert str(caught.value) == message
    assert _stored(world) == before


@pytest.mark.parametrize("tool", ["nc_files_move", "files_move"])
@pytest.mark.parametrize("src,dst", [("a.py", "sub/a.py"), ("a.html", "b.HTML"), ("a", "sub/a"), ("a.bin", "sub/c.bin")])
def test_existing_unapproved_files_may_move_and_keep_their_extension(world, mode, tool, src, dst):
    _seed(world, src, _where(mode, tool))
    assert getattr(server, tool)("proj", f"docs/{src}", f"docs/{dst}")["moved"] is True


@pytest.mark.parametrize("tool", ["nc_files_move", "files_move"])
def test_unapproved_file_is_still_readable_and_deletable(world, mode, tool):
    _seed(world, "old.py", _where(mode, tool))
    reader, deleter = (server.files_read, server.files_delete) if tool == "files_move" else (server.nc_files_read, server.nc_files_delete)
    assert reader("proj", "docs/old.py").startswith("%PDF-1.7")
    assert deleter("proj", "docs/old.py", "cleanup")["trash_id"]


@pytest.mark.parametrize("tool", ["nc_files_move", "files_move"])
def test_undo_of_a_move_of_an_unapproved_file_is_not_blocked(world, mode, tool):
    _seed(world, "x.py", _where(mode, tool))
    getattr(server, tool)("proj", "docs/x.py", "docs/sub/x.py")
    getattr(server, tool)("proj", "docs/sub/x.py", "docs/x.py")


# ------------------------------------------------------------------ restore, state-folder messages, odd rename names

def _trashed(world, tool: str, name: str = "docs/orig.md") -> str:
    """Write a text file with *tool*, delete it with the matching delete tool, return the trash id."""
    deleter = server.files_delete if tool == "files_write" else server.nc_files_delete
    _text_tools()[tool]("proj", name, "restore me")
    return deleter("proj", name, "cleanup")["trash_id"]


@pytest.mark.parametrize("tool", ["files_write", "nc_files_write"])
@pytest.mark.parametrize(
    "dest,message",
    [
        ("docs/evil.html", _rename_target("html")),
        ("docs/evil.exe", _rename_target("exe")),
        ("docs/evil.sh", _rename_target("sh")),
        ("docs/evil", NONE_TARGET),
        ("docs/evil.pdf", RENAME_MSG),
        ("docs/evil.docx", RENAME_MSG),
        ("docs/.md", "The file name is missing before the extension (.md). Give the file a name."),
        ("docs/x.md.", "The file name ends with a space or a dot. Remove it and try again."),
    ],
)
def test_restore_to_another_path_follows_the_rename_rules(world, mode, tool, dest, message):
    trash_id = _trashed(world, tool)
    before = _stored(world)
    with pytest.raises(ValueError) as caught:
        server.trash_restore("proj", trash_id, dest)
    assert str(caught.value) == message
    assert _stored(world) == before


@pytest.mark.parametrize("tool", ["files_write", "nc_files_write"])
@pytest.mark.parametrize("dest", [None, "docs/other.md", "docs/sub/orig.md", "docs/o.json"])
def test_restore_to_the_original_or_an_approved_path_still_works(world, mode, tool, dest):
    trash_id = _trashed(world, tool)
    assert server.trash_restore("proj", trash_id, dest)["restored"] is True


@pytest.mark.parametrize("tool", ["files_write", "nc_files_write"])
def test_restore_of_an_old_unapproved_file_keeps_its_extension_only(world, mode, tool):
    in_vault = tool == "files_write" and mode == "legacy"
    _seed(world, "old.py", in_vault)
    deleter = server.files_delete if in_vault else server.nc_files_delete
    trash_id = deleter("proj", "docs/old.py", "cleanup")["trash_id"]
    with pytest.raises(ValueError) as caught:
        server.trash_restore("proj", trash_id, "docs/new.html")
    assert str(caught.value) == LEGACY_PY
    assert server.trash_restore("proj", trash_id)["restored"] is True


@pytest.mark.parametrize("name", ["memory/page.html", "memory/Makefile", "backlog/x.py", "pm/run.sh"])
def test_files_write_on_state_folders_gives_the_informative_message(world, mode, name):
    with pytest.raises(ValueError) as caught:
        server.files_write("proj", name, "x")
    ext = name.rsplit(".", 1)[-1]
    expected = _no_ext_message() if "." not in name else f"Files of type .{ext} cannot be written as text. Allowed text types: {TEXT_ALLOWED_LIST}."
    assert str(caught.value) == expected


@pytest.mark.parametrize("tool", ["nc_files_move", "files_move"])
@pytest.mark.parametrize(
    "src,dst,message",
    [
        ("a.md", ".md", "The file name is missing before the extension (.md). Give the file a name."),
        ("a.py", ".py", "The file name is missing before the extension (.py). Give the file a name."),
        ("a.md", "x.exe:.md", "The file name must not contain ':'."),
        ("a.py", "x.py:y.py", "The file name must not contain ':'."),
    ],
)
def test_rename_refuses_an_empty_name_and_a_colon(world, mode, tool, src, dst, message):
    _seed(world, src, _where(mode, tool))
    before = _stored(world)
    with pytest.raises(ValueError) as caught:
        getattr(server, tool)("proj", f"docs/{src}", f"docs/{dst}")
    assert str(caught.value) == message
    assert _stored(world) == before


def test_project_create_still_writes_gitkeep_and_gitignore_directly(tmp_path):
    from memaix_gateway.access_admin import AccessAdmin

    vault = tmp_path / "newvault"
    AccessAdmin._build_vault(vault)
    assert (vault / "memory" / ".gitkeep").is_file()
    assert (vault / "backlog" / ".gitkeep").is_file()
    assert (vault / ".gitignore").read_text() == ".memaix.db*\n"
