# SPDX-License-Identifier: AGPL-3.0-or-later
"""files_move / files_delete / trash_restore for the local vault (trash phase 2):
acceptance tests from the spec plus attacks (state paths in every spelling, symbolic
links, the reserved .trash, roles, protected paths, caps, rollback, crash states),
and a guard that nothing here ever really deletes a user file."""

from __future__ import annotations

import errno
import json
import os
import pathlib
import shutil
import sqlite3
import sys
from datetime import datetime, timedelta, timezone

import pytest

from memaix_gateway import gitvault, server, vault_fs
from memaix_gateway.acl import AccessDenied, Acl
from memaix_gateway.search.embedder import FakeEmbedder
from memaix_gateway.search.index import index_upsert, reindex_project
from memaix_gateway.search.store import EmbeddingStore
from memaix_gateway.timeline.inverse import TOOL_HANDLERS
from memaix_gateway.tools import files as t_files
from memaix_gateway.tools import vault_purge  # imported before the guard patches os.unlink (it probes os.supports_dir_fd at import)
from memaix_gateway.tools import vault_trash as vt
from memaix_gateway.trash_store import TrashStore

SECRET = "FAKE-MARKER-NOT-A-REAL-SECRET"  # must never show up in an error, a log line or an audit row
DAY14 = timedelta(days=14)


@pytest.fixture(autouse=True)
def nothing_is_really_deleted(tmp_path_factory, tmp_path, monkeypatch):
    """Phase 2 never destroys a user file: every way of deleting one fails the test."""
    def boom(*a, **k):
        raise AssertionError("a real delete was attempted")

    real_rmdir = os.rmdir
    real_unlink = os.unlink
    purge_module = "memaix_gateway.tools.vault_purge"  # phase 3: the ONE module that may really delete (tools/vault_purge.py)

    def from_purge_module() -> bool:
        return sys._getframe(2).f_globals.get("__name__") == purge_module

    def guarded_unlink(*a, **k):
        if not from_purge_module():
            raise AssertionError("a real delete was attempted")
        return real_unlink(*a, **k)

    def only_empty_trash_folder(name, *, dir_fd=None):
        """The one allowed removal: an EMPTY folder, by name, through a directory descriptor,
        (the clean-up of the folders a refused delete made under .trash)."""
        if from_purge_module():
            return real_rmdir(name, dir_fd=dir_fd)
        if dir_fd is None or not isinstance(name, str) or "/" in name:
            raise AssertionError("a real delete was attempted")
        fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=dir_fd)
        try:
            if os.listdir(fd):
                raise OSError(errno.ENOTEMPTY, "not empty")  # what the real call answers: the clean-up stops
        finally:
            os.close(fd)
        return real_rmdir(name, dir_fd=dir_fd)

    for owner, name in [
        (os, "remove"), (os, "removedirs"), (shutil, "rmtree"),
        (pathlib.Path, "unlink"), (pathlib.Path, "rmdir"),
    ]:
        monkeypatch.setattr(owner, name, boom)
    monkeypatch.setattr(os, "unlink", guarded_unlink)
    monkeypatch.setattr(os, "rmdir", only_empty_trash_folder)
    # The existing tests patch os.rename to simulate failures: they exercise the plain-rename
    # fallback. The no-replace (renameat2) path is covered in test_vault_trash_hardening.py.
    monkeypatch.setattr(vt, "_noreplace_fn", None)


@pytest.fixture()
def acl(tmp_path):
    for name in ("v", "w"):
        (tmp_path / name).mkdir()
    return Acl(
        users={
            "alice": {"grants": {"p": "owner", "q": "owner"}},
            "carl": {"grants": {"p": "collaborator"}},
            "cora": {"grants": {"p": "collaborator"}},
            "rae": {"grants": {"p": "reader"}},
            "qowner": {"grants": {"q": "owner"}},
        },
        projects={"p": {"vault": str(tmp_path / "v")}, "q": {"vault": str(tmp_path / "w")}},
    )


@pytest.fixture()
def vault(tmp_path, acl):
    return tmp_path / "v"


@pytest.fixture()
def trash(tmp_path):
    return TrashStore(tmp_path / "trash.db")


def put(vault, rel, data=b"x"):
    f = vault / rel
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_bytes(data if isinstance(data, bytes) else data.encode())
    return f


def snapshot(vault, *, skip_trash=False):
    """Every entry under the vault (path -> bytes, or None for a folder / link target text)."""
    out = {}
    for dirpath, dirnames, filenames in os.walk(vault):
        for d in dirnames:
            p = pathlib.Path(dirpath) / d
            out[str(p.relative_to(vault))] = "link:" + os.readlink(p) if p.is_symlink() else None
        for n in filenames:
            p = pathlib.Path(dirpath) / n
            out[str(p.relative_to(vault))] = "link:" + os.readlink(p) if p.is_symlink() else p.read_bytes()
    if skip_trash:
        out = {k: v for k, v in out.items() if not k.startswith(".trash")}
    return out


def mv(acl, trash, user, src, dst, project="p", **kw):
    return vt.files_move(acl, user, project, src, dst, _trash=trash, **kw)


def rm(acl, trash, user, path, reason="cleanup", project="p", **kw):
    return vt.files_delete(acl, user, project, path, reason, _trash=trash, **kw)


def restore(acl, trash, user, trash_id, to_path=None, project="p"):
    return vt.trash_restore(acl, user, project, trash_id, to_path, _trash=trash, _nc_files=lambda: pytest.fail("built the Nextcloud backend"))


def rows(trash):
    with sqlite3.connect(trash._path) as conn:
        conn.row_factory = sqlite3.Row
        return [dict(r) for r in conn.execute("SELECT * FROM trash ORDER BY deleted_at, id")]


def trash_files(vault):
    base = vault / ".trash"
    return sorted(str(p.relative_to(base)) for p in base.rglob("*") if p.is_file()) if base.exists() else []


def seed_state(vault):
    for rel in (
        "memory/n.md", "backlog/n.md", "pm/n.md", "shared/onboarding-interview.md", "shared/om-alice.md", "_system/x",
        "calendar_sources/a.json", "docs/a.md", "docs/sub/b.md",
    ):
        put(vault, rel, rel.encode())


# ---------------------------------------------------------------- acceptance

def test_delete_goes_to_trash_with_purge_after_14_days(acl, vault, trash):
    put(vault, "docs/a.md", b"alpha")
    res = rm(acl, trash, "carl", "docs/a.md", "obsolete")
    assert res["deleted"] is True
    assert not (vault / "docs/a.md").exists()
    assert res["store"] == "vault"
    item = vt.nt.trash_list(acl, "carl", "p", _trash=trash)[0]
    deleted = datetime.strptime(item["deleted_at"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    purge = datetime.strptime(item["purge_after"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    assert purge - deleted == DAY14
    assert item["original_path"] == "/docs/a.md"
    assert item["store"] == "vault"
    assert item["reason"] == "obsolete"
    assert item["deleted_by"] == "carl"
    assert abs(datetime.now(timezone.utc) - deleted) < timedelta(minutes=1)


def test_trash_path_layout_is_stamp_id_and_original_path(acl, vault, trash):
    put(vault, "docs/a.md")
    res = rm(acl, trash, "carl", "docs/a.md")
    row = rows(trash)[0]
    assert row["trash_path"].startswith(".trash/")
    stamp_id, rest = row["trash_path"].split("/")[1], row["trash_path"].split("/", 2)[2]
    assert stamp_id.endswith("-" + res["trash_id"])
    assert rest == "docs/a.md"
    assert (vault / row["trash_path"]).read_bytes() == b"x"


def test_restore_gives_identical_bytes(acl, vault, trash):
    data = bytes(range(256)) + b"\x00\xff\xfe end"
    put(vault, "docs/blob.bin", data)
    res = rm(acl, trash, "carl", "docs/blob.bin")
    out = restore(acl, trash, "carl", res["trash_id"])
    assert out["restored"] is True
    assert out["path"] == "/docs/blob.bin"
    assert (vault / "docs/blob.bin").read_bytes() == data
    assert vt.nt.trash_list(acl, "carl", "p", _trash=trash) == []
    assert rows(trash)[0]["status"] == "restored"


def test_move_moves_and_reports(acl, vault, trash):
    put(vault, "a.md", b"1")
    res = mv(acl, trash, "carl", "a.md", "new/dir/b.md")
    assert res == {
        "moved": True, "from": "/a.md", "to": "/new/dir/b.md", "kind": "file", "protected": False, "replaced_trash_id": None,
    }
    assert not (vault / "a.md").exists()
    assert (vault / "new/dir/b.md").read_bytes() == b"1"


def test_move_folder_with_content(acl, vault, trash):
    put(vault, "d/a.md", b"1")
    put(vault, "d/s/b.md", b"2")
    res = mv(acl, trash, "carl", "d", "e")
    assert res["kind"] == "dir"
    assert snapshot(vault) == {"e": None, "e/a.md": b"1", "e/s": None, "e/s/b.md": b"2"}


def test_other_projects_trash_never_visible_or_restorable(acl, vault, trash, tmp_path):
    put(vault, "a.md")
    res = rm(acl, trash, "carl", "a.md")
    assert vt.nt.trash_list(acl, "qowner", "q", _trash=trash) == []
    with pytest.raises(ValueError, match="no such trash entry"):
        restore(acl, trash, "qowner", res["trash_id"], project="q")
    with pytest.raises(ValueError, match="no such trash entry"):
        restore(acl, trash, "alice", res["trash_id"], project="q")  # owner of BOTH projects, still the wrong project
    assert not (tmp_path / "w/a.md").exists()
    assert restore(acl, trash, "alice", res["trash_id"])["restored"] is True


def test_trash_list_shows_both_layers_with_a_store_field(acl, vault, trash):
    put(vault, "a.md")
    rm(acl, trash, "carl", "a.md")
    trash.add(
        trash_id="ab" * 8, project="p", store="nextcloud", original_path="/n.md", trash_path=".trash/20260101T000000Z-" + "ab" * 8 + "/n.md",
        kind="file", file_count=1, deleted_by="carl", client_id="", reason="r", shares_revoked={},
    )
    listing = vt.nt.trash_list(acl, "carl", "p", _trash=trash)
    assert sorted(i["store"] for i in listing) == ["nextcloud", "vault"]


# ------------------------------------------------- state paths: never, for any role

SPELLINGS = [
    "{d}/n.md", "{D}/n.md", "{U}/N.md", "/{d}/n.md", "//{d}/n.md", "{d}//n.md", "{d}\\n.md", "./{d}/n.md", "{d}/./n.md",
    "{d}/", "{d}", "mem​ory/n.md", "ｍemory/n.md", "MEMORY~1/n.md", "{d}./n.md", "{d} /n.md", "x/../{d}/n.md",
    "{d}::$DATA/n.md",
]
STATE_DIRS = ["memory", "backlog", "pm"]
EXACT_STATE = [
    "shared/onboarding-interview.md", "Shared/Onboarding-Interview.md", "SHARED/ONBOARDING-INTERVIEW.MD",
    "shared/onboarding-interview.md.", "shared/onboarding-interview.md ", "shared//onboarding-interview.md", "shared\\onboarding-interview.md",
    "/shared/onboarding-interview.md", "shared/onboarding​-interview.md", "shared/ONBOARD~1.MD", "shared/om-alice.md",
    "Shared/OM-ALICE.MD", "shared/om-bob.md", "shared/om-alice.md.", "shared/om-​alice.md",
    "_system/x", "_System/x", "calendar_sources/a.json", "Calendar_Sources/a.json", "_system", "calendar_sources",
    ".git/config", ".GIT/config", ".git", "docs/.git/config", ".memaix.db", ".memaix", ".gitignore", "docs/.gitignore",
    ".gitmodules", ".gitattributes", "GIT~1/config",
    ".trash", ".trash/x", ".TRASH/x", ".tr​ash/x", ".trash./x", "TRASH~1/x", "docs/.trash/x", ".trash::$DATA/x",
]


def _state_spellings():
    out = []
    for d in STATE_DIRS:
        for tpl in SPELLINGS:
            out.append(tpl.format(d=d, D=d.capitalize(), U=d.upper()))
    return out + EXACT_STATE


STATE_PATHS = _state_spellings()


@pytest.mark.parametrize("path", STATE_PATHS)
@pytest.mark.parametrize("role", ["alice", "carl"])
def test_state_path_is_never_deleted_for_any_role(acl, vault, trash, path, role):
    seed_state(vault)
    before = snapshot(vault)
    with pytest.raises(ValueError):
        rm(acl, trash, role, path, recursive=True, expected_count=1, protected=True)
    assert snapshot(vault) == before
    assert rows(trash) == []


@pytest.mark.parametrize("path", STATE_PATHS)
@pytest.mark.parametrize("role", ["alice", "carl"])
def test_state_path_is_never_a_move_source(acl, vault, trash, path, role):
    seed_state(vault)
    before = snapshot(vault)
    with pytest.raises(ValueError):
        mv(acl, trash, role, path, "elsewhere/out.md", overwrite=True, protected=True)
    assert snapshot(vault) == before


@pytest.mark.parametrize("path", STATE_PATHS)
@pytest.mark.parametrize("role", ["alice", "carl"])
def test_state_path_is_never_a_move_destination(acl, vault, trash, path, role):
    seed_state(vault)
    before = snapshot(vault)
    with pytest.raises(ValueError):
        mv(acl, trash, role, "docs/a.md", path, overwrite=True, protected=True)
    assert snapshot(vault) == before
    assert rows(trash) == []


def test_state_denial_comes_before_any_side_effect(acl, vault, trash):
    seed_state(vault)
    for path in ("memory/n.md", "shared/om-alice.md"):
        with pytest.raises(ValueError):
            rm(acl, trash, "alice", path)
    assert not (vault / ".trash").exists()


@pytest.mark.parametrize("folder", ["shared", "/shared/"])
def test_folder_holding_state_is_refused_as_a_whole(acl, vault, trash, folder):
    seed_state(vault)
    before = snapshot(vault)
    with pytest.raises(ValueError, match="reserved, managed"):
        rm(acl, trash, "alice", folder, recursive=True, expected_count=2)
    with pytest.raises(ValueError, match="reserved, managed"):
        mv(acl, trash, "alice", folder, "moved")
    assert snapshot(vault) == before


@pytest.mark.parametrize("name", ["onboarding-interview.md", "om-alice.md", "om-x.md"])
def test_moving_a_folder_onto_shared_cannot_create_state_or_profiles(acl, vault, trash, name):
    put(vault, f"drop/{name}", b"planted")
    before = snapshot(vault)
    with pytest.raises(ValueError, match="reserved, managed"):
        mv(acl, trash, "alice", "drop", "shared")
    assert snapshot(vault) == before


def test_moving_a_folder_onto_a_state_dir_is_refused(acl, vault, trash):
    put(vault, "drop/x.md")
    for dst in ("memory", "backlog", "pm", "Memory"):
        with pytest.raises(ValueError):
            mv(acl, trash, "alice", "drop", dst)
    assert snapshot(vault) == {"drop": None, "drop/x.md": b"x"}


@pytest.mark.parametrize("inner", [".git/config", ".memaix.db", "sub/.gitignore", ".trash/x"])
def test_folder_holding_a_reserved_name_is_refused(acl, vault, trash, inner):
    put(vault, f"docs/{inner}")
    before = snapshot(vault)
    with pytest.raises(ValueError, match="reserved, managed"):
        rm(acl, trash, "alice", "docs", recursive=True, expected_count=1)
    with pytest.raises(ValueError, match="reserved, managed"):
        mv(acl, trash, "alice", "docs", "docs2")
    assert snapshot(vault) == before


def test_the_vault_root_itself_is_not_a_path(acl, vault, trash):
    for bad in ("", "/", "//", ".", "./", "..", "../v"):
        with pytest.raises(ValueError):
            rm(acl, trash, "alice", bad, recursive=True, expected_count=0)
        with pytest.raises(ValueError):
            mv(acl, trash, "alice", bad, "x")


# -------------------------------------------------------- traversal and odd input

@pytest.mark.parametrize("bad", [
    "../outside.md", "a/../../outside.md", "docs/../../outside.md", "..", "a/..", "a/./b", "a//b", "a\\b", "..\\outside.md",
    "a\x00b", "a\nb", "a\x7fb", "a/\tb", 5, None, b"a.md", ["a.md"], "x" * 1100,
])
def test_odd_paths_are_invalid_and_change_nothing(acl, vault, trash, tmp_path, bad):
    (tmp_path / "outside.md").write_text("outside")
    put(vault, "docs/a.md")
    before = snapshot(vault)
    with pytest.raises(ValueError, match="invalid path"):
        rm(acl, trash, "carl", bad)
    with pytest.raises(ValueError, match="invalid path"):
        mv(acl, trash, "carl", bad, "x.md")
    with pytest.raises(ValueError, match="invalid path"):
        mv(acl, trash, "carl", "docs/a.md", bad)
    assert snapshot(vault) == before
    assert (tmp_path / "outside.md").read_text() == "outside"


def test_an_absolute_path_is_vault_relative_never_the_real_one(acl, vault, trash, tmp_path):
    outside = tmp_path / "outside.md"
    outside.write_text("outside")
    with pytest.raises(ValueError, match="not found"):
        rm(acl, trash, "carl", str(outside))
    with pytest.raises(ValueError, match="not found"):
        mv(acl, trash, "carl", str(outside), "x.md")
    assert outside.read_text() == "outside"
    assert snapshot(vault) == {}


# ------------------------------------------------------------------- symbolic links

def test_a_symlink_as_source_is_refused_and_untouched(acl, vault, trash, tmp_path):
    outside = tmp_path / "outside.md"
    outside.write_text("outside")
    put(vault, "docs/real.md", b"real")
    (vault / "to_outside.md").symlink_to(outside)
    (vault / "to_inside.md").symlink_to(vault / "docs/real.md")
    (vault / "dangling.md").symlink_to(tmp_path / "nowhere")
    before = snapshot(vault)
    for link in ("to_outside.md", "to_inside.md", "dangling.md"):
        with pytest.raises(ValueError):
            rm(acl, trash, "alice", link)
        with pytest.raises(ValueError):
            mv(acl, trash, "alice", link, "moved.md")
    assert snapshot(vault) == before
    assert outside.read_text() == "outside"
    assert not (vault / ".trash").exists()


def test_a_symlinked_folder_component_is_refused(acl, vault, trash, tmp_path):
    put(vault, "docs/a.md")
    out = tmp_path / "out"
    out.mkdir()
    (out / "secret.md").write_text("outside")
    (vault / "alias").symlink_to(vault / "docs", target_is_directory=True)
    (vault / "exit").symlink_to(out, target_is_directory=True)
    before = snapshot(vault)
    for src in ("alias/a.md", "exit/secret.md", "alias", "exit"):
        with pytest.raises(ValueError):
            rm(acl, trash, "alice", src, recursive=True, expected_count=1)
        with pytest.raises(ValueError):
            mv(acl, trash, "alice", src, "moved")
    assert snapshot(vault) == before
    assert (out / "secret.md").read_text() == "outside"
    assert [p.name for p in out.iterdir()] == ["secret.md"]


def test_a_symlink_into_a_state_dir_is_seen_as_state(acl, vault, trash):
    seed_state(vault)
    (vault / "docs/sneaky").symlink_to(vault / "memory", target_is_directory=True)
    before = snapshot(vault)
    with pytest.raises(ValueError, match="managed path"):
        rm(acl, trash, "alice", "docs/sneaky/n.md")
    with pytest.raises(ValueError, match="managed path"):
        mv(acl, trash, "alice", "docs/sneaky/n.md", "x.md")
    with pytest.raises(ValueError, match="managed path"):
        mv(acl, trash, "alice", "docs/a.md", "docs/sneaky/new.md")
    assert snapshot(vault) == before


def test_a_destination_through_a_link_out_of_the_vault_is_refused(acl, vault, trash, tmp_path):
    put(vault, "a.md")
    out = tmp_path / "out"
    out.mkdir()
    (vault / "exit").symlink_to(out, target_is_directory=True)
    with pytest.raises(ValueError):
        mv(acl, trash, "alice", "a.md", "exit/stolen.md")
    with pytest.raises(ValueError):
        mv(acl, trash, "alice", "a.md", "exit/deeper/stolen.md")
    assert list(out.iterdir()) == []
    assert (vault / "a.md").exists()


def test_an_existing_link_as_destination_is_never_replaced(acl, vault, trash, tmp_path):
    put(vault, "a.md", b"mine")
    target = put(vault, "docs/real.md", b"real")
    (vault / "l.md").symlink_to(target)
    with pytest.raises(ValueError):
        mv(acl, trash, "alice", "a.md", "l.md", overwrite=True)
    assert target.read_bytes() == b"real"
    assert (vault / "a.md").read_bytes() == b"mine"
    assert rows(trash) == []


def test_a_folder_holding_a_link_is_refused_as_a_whole(acl, vault, trash, tmp_path):
    out = tmp_path / "outside.md"
    out.write_text("outside")
    put(vault, "d/a.md")
    (vault / "d/link.md").symlink_to(out)
    (vault / "d/dirlink").symlink_to(tmp_path, target_is_directory=True)
    before = snapshot(vault)
    with pytest.raises(ValueError, match="reserved, managed, linked"):
        rm(acl, trash, "alice", "d", recursive=True, expected_count=1)
    with pytest.raises(ValueError, match="reserved, managed, linked"):
        mv(acl, trash, "alice", "d", "e")
    assert snapshot(vault) == before


def test_a_link_swapped_in_after_the_check_is_refused_not_followed(acl, vault, trash, tmp_path, monkeypatch):
    put(vault, "docs/a.md", b"mine")
    out = tmp_path / "out"
    out.mkdir()
    real_plan = vt._plan_move

    def plan_then_swap(*a, **k):
        plan = real_plan(*a, **k)
        os.rename(vault / "docs", tmp_path / "docs-away")
        (vault / "docs").symlink_to(out, target_is_directory=True)
        return plan

    monkeypatch.setattr(vt, "_plan_move", plan_then_swap)
    with pytest.raises(ValueError, match="symbolic link"):
        mv(acl, trash, "alice", "docs/a.md", "b.md")
    assert list(out.iterdir()) == []
    assert (tmp_path / "docs-away/a.md").read_bytes() == b"mine"


def test_a_link_swapped_in_during_a_delete_never_moves_anything_out(acl, vault, trash, tmp_path, monkeypatch):
    put(vault, "docs/a.md", b"mine")
    out = tmp_path / "out"
    out.mkdir()
    real_prepare = vt._prepare_trash_dir

    def prepare_then_swap(*a, **k):
        real_prepare(*a, **k)
        os.rename(vault / "docs", tmp_path / "docs-away")
        (vault / "docs").symlink_to(out, target_is_directory=True)

    monkeypatch.setattr(vt, "_prepare_trash_dir", prepare_then_swap)
    with pytest.raises(ValueError):
        rm(acl, trash, "alice", "docs/a.md")
    assert list(out.iterdir()) == []
    assert (tmp_path / "docs-away/a.md").read_bytes() == b"mine"
    assert rows(trash) == []  # the certain failure drops the pending record


def test_a_symlinked_trash_dir_is_never_used(acl, vault, trash, tmp_path):
    out = tmp_path / "out"
    out.mkdir()
    (vault / ".trash").symlink_to(out, target_is_directory=True)
    put(vault, "a.md")
    with pytest.raises(ValueError):
        rm(acl, trash, "alice", "a.md")
    assert list(out.iterdir()) == []
    assert (vault / "a.md").exists()
    assert rows(trash) == []


def test_restoring_never_follows_a_link_at_the_destination(acl, vault, trash, tmp_path):
    put(vault, "docs/a.md", b"data")
    res = rm(acl, trash, "carl", "docs/a.md")
    out = tmp_path / "out"
    out.mkdir()
    os.rename(vault / "docs", tmp_path / "docs-away")
    (vault / "docs").symlink_to(out, target_is_directory=True)
    with pytest.raises(ValueError):
        restore(acl, trash, "carl", res["trash_id"])
    assert list(out.iterdir()) == []
    assert rows(trash)[0]["status"] == "active"


# ------------------------------------------------------------ .trash is reserved

TRASH_SPELLINGS = [".trash", ".trash/x", ".TRASH/x", ".tr​ash/x", ".trash./x", ".trash /x", "TRASH~1/x", "docs/.trash/x", ".trash::$DATA/x", "．trash/x"]


@pytest.mark.parametrize("name", TRASH_SPELLINGS)
def test_trash_name_is_reserved_in_vault_fs(name):
    assert vault_fs.is_reserved(name.split("/")[0] if "docs" not in name else ".trash")
    assert vault_fs.is_reserved_rel(name)


@pytest.mark.parametrize("name", ["trash", ".trashbin", "my.trash", ".trash2", "not.trash", "trash~"])
def test_similar_names_stay_ordinary(name):
    assert not vault_fs.is_reserved(name)


@pytest.mark.parametrize("path", TRASH_SPELLINGS)
def test_every_files_tool_refuses_trash(acl, vault, trash, path):
    put(vault, "docs/a.md", b"alpha")
    res = rm(acl, trash, "carl", "docs/a.md")
    before = snapshot(vault)
    with pytest.raises(Exception):  # noqa: B017 - any refusal will do, the point is: nothing happens
        t_files.read_file(acl, "alice", "p", path)
    with pytest.raises(Exception):  # noqa: B017
        t_files.write_file(acl, "alice", "p", path + "/w.md" if "/" not in path else path, "x", True)
    with pytest.raises(Exception):  # noqa: B017
        t_files.list_files(acl, "alice", "p", path)
    with pytest.raises(Exception):  # noqa: B017
        t_files.search_files(acl, "alice", "p", "alpha", path)
    with pytest.raises(ValueError):
        rm(acl, trash, "alice", path, recursive=True, expected_count=1)
    with pytest.raises(ValueError):
        mv(acl, trash, "alice", path, "out")
    with pytest.raises(ValueError):
        mv(acl, trash, "alice", "docs", path) if (vault / "docs").exists() else rm(acl, trash, "alice", path)
    assert snapshot(vault) == before
    assert res["deleted"] is True


def test_trash_is_hidden_from_listing_search_and_walks(acl, vault, trash):
    put(vault, "docs/a.md", b"alpha-unique-needle")
    put(vault, "keep.md", b"keep")
    rm(acl, trash, "carl", "docs/a.md")
    names = [e["name"] for e in t_files.list_files(acl, "carl", "p", "/")]
    assert ".trash" not in names
    assert t_files.search_files(acl, "carl", "p", "alpha-unique-needle") == []
    walked = [p.name for p in vault_fs.iter_files(vault, vault, recursive=True, user_facing=True)]
    assert walked == ["keep.md"]
    assert sorted(p.name for p in vault_fs.iter_dir(vault, vault, user_facing=True)) == ["docs", "keep.md"]
    assert vault_fs.is_blocked(vault, vault / ".trash")
    assert vault_fs.is_blocked(vault, vault / ".trash/x/y.md", user_facing=True)


def test_trash_is_never_indexed(acl, vault, trash, tmp_path):
    put(vault, "docs/a.md", b"alpha-unique-needle")
    rm(acl, trash, "carl", "docs/a.md")
    store = EmbeddingStore.for_path(tmp_path / "idx.db")
    reindex_project(store, FakeEmbedder(dim=16), acl, "p")
    assert store.refs("p", "file") == []
    assert server._index_files_write(acl, "carl", "p", (".trash/x/a.md", "alpha"), {}, "ok") is None


def test_files_move_and_delete_refuse_to_touch_trash_content_of_other_ids(acl, vault, trash):
    put(vault, "a.md")
    res = rm(acl, trash, "carl", "a.md")
    row = rows(trash)[0]
    for path in (row["trash_path"], ".trash", ".trash/" + row["trash_path"].split("/")[1]):
        with pytest.raises(ValueError):
            rm(acl, trash, "alice", path, recursive=True, expected_count=1)
        with pytest.raises(ValueError):
            mv(acl, trash, "alice", path, "out.md")
    assert (vault / row["trash_path"]).read_bytes() == b"x"
    assert res["deleted"] is True


def test_git_never_stages_trash(acl, vault, trash):
    import subprocess

    gitvault.init(vault)
    put(vault, "docs/a.md", b"tracked")
    gitvault.commit(vault, ["docs/a.md"], "add")
    rm(acl, trash, "carl", "docs/a.md")
    put(vault, "docs/b.md", b"other")
    gitvault.commit(vault, [], "sweep", all_tracked=True)
    tracked = subprocess.run(["git", "-C", str(vault), "ls-files"], capture_output=True, text=True, check=True).stdout.split()
    assert not [t for t in tracked if ".trash" in t]
    exclude = (vault / ".git/info/exclude").read_text()
    assert ".trash/" in exclude
    gitvault.commit(vault, [".trash"], "explicit")
    tracked = subprocess.run(["git", "-C", str(vault), "ls-files"], capture_output=True, text=True, check=True).stdout.split()
    assert not [t for t in tracked if ".trash" in t]


# -------------------------------------------------------------- overwrite / nesting

def test_move_into_itself_and_same_and_missing_refused(acl, vault, trash):
    put(vault, "d/a.md")
    with pytest.raises(ValueError, match="same"):
        mv(acl, trash, "carl", "d", "d")
    with pytest.raises(ValueError, match="same"):
        mv(acl, trash, "carl", "d", "/d/")
    with pytest.raises(ValueError, match="inside the source folder"):
        mv(acl, trash, "carl", "d", "d/sub/d2")
    with pytest.raises(ValueError, match="not found"):
        mv(acl, trash, "carl", "nope", "x")
    assert snapshot(vault) == {"d": None, "d/a.md": b"x"}


def test_move_refuses_existing_target_without_overwrite(acl, vault, trash):
    put(vault, "a.md", b"1")
    put(vault, "b.md", b"2")
    with pytest.raises(ValueError, match="already exists"):
        mv(acl, trash, "carl", "a.md", "b.md")
    assert (vault / "a.md").read_bytes() == b"1"
    assert (vault / "b.md").read_bytes() == b"2"
    assert rows(trash) == []


def test_overwrite_puts_old_target_in_trash_first(acl, vault, trash):
    put(vault, "a.md", b"new")
    put(vault, "b.md", b"old")
    res = mv(acl, trash, "carl", "a.md", "b.md", overwrite=True)
    assert (vault / "b.md").read_bytes() == b"new"
    assert not (vault / "a.md").exists()
    assert res["replaced_trash_id"]
    assert restore(acl, trash, "carl", res["replaced_trash_id"], "b-old.md")["restored"] is True
    assert (vault / "b-old.md").read_bytes() == b"old"
    assert [r["reason"] for r in rows(trash)] == ["replaced by files_move overwrite=true"]


def test_overwrite_only_file_over_file(acl, vault, trash):
    put(vault, "d/a.md")
    put(vault, "e/b.md")
    put(vault, "f.md")
    for src, dst in (("d", "e"), ("d", "f.md"), ("f.md", "e")):
        with pytest.raises(ValueError):
            mv(acl, trash, "carl", src, dst, overwrite=True)
    assert rows(trash) == []
    assert (vault / "e/b.md").exists()


def test_the_rename_is_the_only_mover_and_target_is_checked_just_before(acl, vault, trash, monkeypatch):
    put(vault, "a.md", b"1")
    put(vault, "b.md", b"2")
    real = os.rename
    seen = []

    def spy(src, dst, **kw):
        seen.append((src, dst, sorted(kw)))
        return real(src, dst, **kw)

    monkeypatch.setattr(os, "rename", spy)
    mv(acl, trash, "carl", "a.md", "c.md")
    assert seen == [("a.md", "c.md", ["dst_dir_fd", "src_dir_fd"])]


def test_a_target_that_appears_after_the_plan_is_not_replaced(acl, vault, trash, monkeypatch):
    put(vault, "a.md", b"1")
    real_plan = vt._plan_move

    def plan_then_create(*a, **k):
        plan = real_plan(*a, **k)
        put(vault, "b.md", b"somebody else")
        return plan

    monkeypatch.setattr(vt, "_plan_move", plan_then_create)
    with pytest.raises(ValueError, match="already exists"):
        mv(acl, trash, "carl", "a.md", "b.md")
    assert (vault / "b.md").read_bytes() == b"somebody else"
    assert (vault / "a.md").read_bytes() == b"1"


# --------------------------------------------------------------------------- roles

def test_reader_and_unknown_user_denied_everything(acl, vault, trash):
    put(vault, "a.md")
    res = rm(acl, trash, "carl", "a.md")
    put(vault, "b.md")
    for who in ("rae", "mallory"):
        with pytest.raises(AccessDenied):
            mv(acl, trash, who, "b.md", "c.md")
        with pytest.raises(AccessDenied):
            rm(acl, trash, who, "b.md")
        with pytest.raises(AccessDenied):
            restore(acl, trash, who, res["trash_id"])
        with pytest.raises(AccessDenied):
            vt.nt.trash_list(acl, who, "p", _trash=trash)
    assert (vault / "b.md").exists()


def test_a_member_of_another_project_is_denied(acl, vault, trash):
    put(vault, "a.md")
    with pytest.raises(AccessDenied):
        rm(acl, trash, "qowner", "a.md")
    assert (vault / "a.md").exists()


def test_collaborator_restores_own_but_not_others_owner_restores_all(acl, vault, trash):
    put(vault, "a.md", b"1")
    put(vault, "b.md", b"2")
    mine = rm(acl, trash, "carl", "a.md")["trash_id"]
    theirs = rm(acl, trash, "carl", "b.md")["trash_id"]
    with pytest.raises(AccessDenied):
        restore(acl, trash, "cora", mine)
    assert restore(acl, trash, "carl", mine)["restored"] is True
    assert restore(acl, trash, "alice", theirs)["restored"] is True
    assert (vault / "b.md").read_bytes() == b"2"


# ---------------------------------------------------------------- protected paths

PROTECTED = ["decisions/x.md", "Decisions/x.md", "agent/notes.md", "docs/plan-approved.md", "docs/Plan-APPROVED.md", "docs/a-draft-2.md"]


@pytest.mark.parametrize("path", PROTECTED)
def test_protected_source_needs_flag_move_and_delete(acl, vault, trash, path):
    put(vault, path, b"keep")
    with pytest.raises(ValueError, match="protected=true"):
        rm(acl, trash, "carl", path)
    with pytest.raises(ValueError, match="protected=true"):
        mv(acl, trash, "carl", path, "elsewhere/free.md")
    assert (vault / path).read_bytes() == b"keep"
    res = mv(acl, trash, "carl", path, "elsewhere/free.md", protected=True)
    assert res["protected"] is True
    res = rm(acl, trash, "carl", "elsewhere/free.md")
    assert res["deleted"] is True


@pytest.mark.parametrize("dst", PROTECTED)
def test_protected_destination_needs_flag(acl, vault, trash, dst):
    put(vault, "a.md")
    with pytest.raises(ValueError, match="protected=true"):
        mv(acl, trash, "carl", "a.md", dst)
    assert (vault / "a.md").exists()
    assert not (vault / dst).exists()
    assert mv(acl, trash, "carl", "a.md", dst, protected=True)["moved"] is True


def test_protected_overwrite_target_and_protected_file_inside_folder(acl, vault, trash):
    put(vault, "a.md", b"new")
    put(vault, "decisions/d.md", b"decided")
    with pytest.raises(ValueError, match="protected=true"):
        mv(acl, trash, "carl", "a.md", "decisions/d.md", overwrite=True)
    assert (vault / "decisions/d.md").read_bytes() == b"decided"
    put(vault, "docs/x-approved.md", b"ok")
    with pytest.raises(ValueError, match="protected files inside"):
        rm(acl, trash, "carl", "docs", recursive=True, expected_count=1)
    with pytest.raises(ValueError, match="protected files inside"):
        mv(acl, trash, "carl", "docs", "docs2")
    res = mv(acl, trash, "carl", "docs", "docs2", protected=True)
    assert res["protected"] is True


def test_protected_spelling_through_a_link_and_traversal_is_seen(acl, vault, trash):
    put(vault, "decisions/d.md", b"decided")
    with pytest.raises(ValueError, match="protected=true"):
        rm(acl, trash, "carl", "Decisions/d.md")
    with pytest.raises(ValueError, match="protected=true"):
        rm(acl, trash, "carl", "ｄecisions/d.md")
    with pytest.raises(ValueError, match="protected=true"):
        rm(acl, trash, "carl", "dec​isions/d.md")


def test_restore_to_other_path_cannot_enter_protected_but_original_may(acl, vault, trash):
    put(vault, "decisions/d.md", b"decided")
    res = rm(acl, trash, "carl", "decisions/d.md", protected=True)
    for dest in ("decisions/other.md", "agent/x.md", "docs/p-approved.md"):
        with pytest.raises(ValueError, match="protected path"):
            restore(acl, trash, "carl", res["trash_id"], dest)
    assert restore(acl, trash, "carl", res["trash_id"])["path"] == "/decisions/d.md"


@pytest.mark.parametrize("flag", ["false", "true", 1, 0, None, "yes"])
def test_flags_must_be_real_booleans(acl, vault, trash, flag):
    put(vault, "a.md")
    for kw in ({"protected": flag}, {"recursive": flag}):
        with pytest.raises(ValueError, match="true or false"):
            rm(acl, trash, "carl", "a.md", **kw)
    for kw in ({"protected": flag}, {"overwrite": flag}):
        with pytest.raises(ValueError, match="true or false"):
            mv(acl, trash, "carl", "a.md", "b.md", **kw)
    assert (vault / "a.md").exists()


# --------------------------------------------------------- folder delete and caps

def test_folder_delete_without_flags_does_nothing(acl, vault, trash):
    for n in range(25):
        put(vault, f"d/f{n:02}.md")
    res = rm(acl, trash, "carl", "d")
    assert res["deleted"] is False
    assert res["count"] == 25
    assert len(res["sample"]) == 20
    assert res["needs"] == "recursive=true and expected_count=25"
    assert len(snapshot(vault)) == 26
    assert rows(trash) == []
    assert not (vault / ".trash").exists()


@pytest.mark.parametrize("kw", [{"recursive": True}, {"expected_count": 2}, {"recursive": True, "expected_count": 3}, {"recursive": True, "expected_count": 0}])
def test_folder_delete_needs_both_exact(acl, vault, trash, kw):
    put(vault, "d/a.md")
    put(vault, "d/s/b.md")
    assert rm(acl, trash, "carl", "d", **kw)["deleted"] is False
    assert (vault / "d/a.md").exists()
    assert rows(trash) == []


def test_folder_delete_with_exact_count_and_restore(acl, vault, trash):
    put(vault, "d/a.md", b"1")
    put(vault, "d/s/b.md", b"2")
    res = rm(acl, trash, "carl", "d", recursive=True, expected_count=2)
    assert (res["deleted"], res["file_count"], res["kind"]) == (True, 2, "dir")
    assert not (vault / "d").exists()
    assert sorted(trash_files(vault))[0].endswith("d/a.md")
    restore(acl, trash, "carl", res["trash_id"])
    assert snapshot(vault, skip_trash=True) == {"d": None, "d/a.md": b"1", "d/s": None, "d/s/b.md": b"2"}


def test_empty_folder_can_be_deleted_with_count_zero(acl, vault, trash):
    (vault / "empty").mkdir()
    res = rm(acl, trash, "carl", "empty", recursive=True, expected_count=0)
    assert res["deleted"] is True
    assert not (vault / "empty").exists()


@pytest.mark.parametrize("cap", ["MAX_FOLDERS", "MAX_TREE_ENTRIES", "MAX_TREE_DEPTH"])
def test_trees_over_the_cap_fail_closed(acl, vault, trash, monkeypatch, cap):
    put(vault, "d/a/b/c.md")
    put(vault, "d/a/b/d.md")
    monkeypatch.setattr(vt, cap, 1)
    with pytest.raises(ValueError, match="too_large"):
        rm(acl, trash, "carl", "d", recursive=True, expected_count=2)
    with pytest.raises(ValueError, match="too_large"):
        mv(acl, trash, "carl", "d", "e")
    assert (vault / "d/a/b/c.md").exists()
    assert rows(trash) == []


def test_very_long_trash_path_is_refused_before_anything_moves(acl, vault, trash, monkeypatch):
    put(vault, "docs/a.md")
    monkeypatch.setattr(vt, "MAX_PATH_CHARS", 30)  # "docs/a.md" fits, ".trash/<stamp>-<id>/docs/a.md" does not
    with pytest.raises(ValueError, match="too long"):
        rm(acl, trash, "carl", "docs/a.md")
    assert (vault / "docs/a.md").exists()
    assert not (vault / ".trash").exists()
    assert rows(trash) == []


@pytest.mark.parametrize("reason", ["", "   ", None, 5, "x" * 501])
def test_reason_required_and_capped(acl, vault, trash, reason):
    put(vault, "a.md")
    with pytest.raises(ValueError, match="reason"):
        rm(acl, trash, "carl", "a.md", reason)
    assert (vault / "a.md").exists()


def test_reason_500_ok(acl, vault, trash):
    put(vault, "a.md")
    assert rm(acl, trash, "carl", "a.md", "x" * 500)["deleted"] is True


@pytest.mark.parametrize("bad", [-1, "3", 1.5, True])
def test_expected_count_validated(acl, vault, trash, bad):
    put(vault, "d/a.md")
    with pytest.raises(ValueError, match="expected_count"):
        rm(acl, trash, "carl", "d", recursive=True, expected_count=bad)


def test_special_files_are_refused(acl, vault, trash):
    if not hasattr(os, "mkfifo"):
        pytest.skip("no fifo")
    os.mkfifo(vault / "pipe")
    with pytest.raises(ValueError, match="only regular files"):
        rm(acl, trash, "carl", "pipe")
    put(vault, "d/a.md")
    os.mkfifo(vault / "d/pipe")
    with pytest.raises(ValueError, match="reserved, managed, linked or special"):
        rm(acl, trash, "carl", "d", recursive=True, expected_count=1)


# ------------------------------------------------------- rollback and crash states

class _NoActivate(TrashStore):
    def activate(self, *a, **kw):
        raise RuntimeError(f"disk full {SECRET}")


class _NoInsert(TrashStore):
    def add(self, **kw):
        raise RuntimeError(f"disk full {SECRET}")


def test_db_activate_failure_rolls_the_move_back(acl, vault, tmp_path):
    put(vault, "a/b.md", b"1")
    broken = _NoActivate(tmp_path / "broken.db")
    with pytest.raises(ValueError, match="rolled back") as exc:
        rm(acl, broken, "carl", "a/b.md")
    assert (vault / "a/b.md").read_bytes() == b"1"
    assert trash_files(vault) == []
    assert rows(broken) == []
    assert SECRET not in str(exc.value)


def test_db_insert_failure_moves_nothing(acl, vault, tmp_path):
    put(vault, "a/b.md", b"1")
    broken = _NoInsert(tmp_path / "broken2.db")
    with pytest.raises(ValueError, match="nothing was moved") as exc:
        rm(acl, broken, "carl", "a/b.md")
    assert (vault / "a/b.md").read_bytes() == b"1"
    assert trash_files(vault) == []
    assert SECRET not in str(exc.value)


def test_failed_rollback_says_where_the_object_is(acl, vault, tmp_path, monkeypatch):
    put(vault, "a.md", b"1")
    broken = _NoActivate(tmp_path / "broken3.db")
    monkeypatch.setattr(vt, "_move_back", lambda *a, **k: False)
    with pytest.raises(ValueError, match="rollback failed: the object is in the trash area; ask an admin"):
        rm(acl, broken, "carl", "a.md")
    assert len(trash_files(vault)) == 1
    assert [r["status"] for r in rows(broken)] == ["pending"]


class _Crash(Exception):
    pass


def _age_all(trash, minutes=10):
    old = (datetime.now(timezone.utc) - timedelta(minutes=minutes)).strftime("%Y-%m-%dT%H:%M:%SZ")
    with sqlite3.connect(trash._path) as conn:
        conn.execute("UPDATE trash SET deleted_at=?, claim_at=?", (old, old))


def test_crash_between_move_and_record_leaves_a_pending_entry_that_restores(acl, vault, trash, monkeypatch):
    put(vault, "a.md", b"data")
    monkeypatch.setattr(vt, "_activate", lambda *a, **k: (_ for _ in ()).throw(_Crash()))
    with pytest.raises(_Crash):
        rm(acl, trash, "carl", "a.md")
    assert not (vault / "a.md").exists()
    assert [r["status"] for r in rows(trash)] == ["pending"]
    assert vt.nt.trash_list(acl, "carl", "p", _trash=trash) == []  # not shown until it is stale
    _age_all(trash)
    listing = vt.nt.trash_list(acl, "carl", "p", _trash=trash)
    assert [(i["status"], i["original_path"]) for i in listing] == [("pending_stale", "/a.md")]
    assert restore(acl, trash, "carl", listing[0]["trash_id"])["restored"] is True
    assert (vault / "a.md").read_bytes() == b"data"


def test_pending_entry_with_no_object_in_the_trash_is_kept_never_dropped(acl, vault, trash):
    trash.add(
        trash_id="cd" * 8, project="p", store="vault", original_path="/gone.md", trash_path=".trash/20260101T000000Z-" + "cd" * 8 + "/gone.md",
        kind="file", file_count=1, deleted_by="carl", client_id="", reason="r", shares_revoked={}, status="pending",
    )
    _age_all(trash)
    with pytest.raises(ValueError, match="move may never have happened"):
        restore(acl, trash, "carl", "cd" * 8)
    assert [r["status"] for r in rows(trash)] == ["pending"]


def _failing_rename(monkeypatch, *, after: bool, only_into_trash: bool = False):
    real = os.rename

    def wrapper(src, dst, **kw):
        if only_into_trash and dst == "a.md":
            return real(src, dst, **kw)
        if after:
            real(src, dst, **kw)
        raise OSError(errno.EIO, f"io error {SECRET}")

    monkeypatch.setattr(os, "rename", wrapper)


def test_certain_rename_failure_drops_the_pending_record_and_says_nothing_moved(acl, vault, trash, monkeypatch):
    put(vault, "a.md", b"1")
    _failing_rename(monkeypatch, after=False)
    with pytest.raises(ValueError, match="nothing was moved") as exc:
        rm(acl, trash, "carl", "a.md")
    assert SECRET not in str(exc.value)
    assert (vault / "a.md").read_bytes() == b"1"
    assert rows(trash) == []


def test_rename_that_happened_despite_an_error_is_treated_as_done(acl, vault, trash, monkeypatch):
    put(vault, "a.md", b"1")
    _failing_rename(monkeypatch, after=True)
    res = rm(acl, trash, "carl", "a.md")
    assert res["deleted"] is True
    assert [r["status"] for r in rows(trash)] == ["active"]
    assert not (vault / "a.md").exists()


def test_move_failure_reports_state_and_leaks_nothing(acl, vault, trash, monkeypatch):
    put(vault, "a.md", b"1")
    _failing_rename(monkeypatch, after=False)
    with pytest.raises(ValueError) as exc:
        mv(acl, trash, "carl", "a.md", "b.md")
    assert SECRET not in str(exc.value)
    assert "io error" not in str(exc.value)
    assert (vault / "a.md").read_bytes() == b"1"
    monkeypatch.undo()
    _failing_rename(monkeypatch, after=True)
    assert mv(acl, trash, "carl", "a.md", "b.md")["moved"] is True
    assert (vault / "b.md").read_bytes() == b"1"


def test_failed_overwrite_move_says_the_old_target_is_in_the_trash(acl, vault, trash, monkeypatch):
    put(vault, "a.md", b"new")
    put(vault, "b.md", b"old")
    real = os.rename
    calls = []

    def wrapper(src, dst, **kw):
        calls.append(dst)
        if len(calls) >= 2:
            raise OSError(errno.EIO, "boom")
        return real(src, dst, **kw)

    monkeypatch.setattr(os, "rename", wrapper)
    with pytest.raises(ValueError, match="previous destination is in the trash and can be restored"):
        mv(acl, trash, "carl", "a.md", "b.md", overwrite=True)
    assert (vault / "a.md").read_bytes() == b"new"
    assert not (vault / "b.md").exists()
    assert len(trash_files(vault)) == 1


def test_restore_to_occupied_target_refused_and_entry_stays_active(acl, vault, trash):
    put(vault, "a.md", b"old")
    res = rm(acl, trash, "carl", "a.md")
    put(vault, "a.md", b"new")
    with pytest.raises(ValueError, match="occupied"):
        restore(acl, trash, "carl", res["trash_id"])
    assert (vault / "a.md").read_bytes() == b"new"
    assert [r["status"] for r in rows(trash)] == ["active"]
    assert restore(acl, trash, "carl", res["trash_id"], "a-restored.md")["path"] == "/a-restored.md"
    assert (vault / "a-restored.md").read_bytes() == b"old"


def test_restore_twice_second_fails(acl, vault, trash):
    put(vault, "a.md")
    res = rm(acl, trash, "carl", "a.md")
    restore(acl, trash, "carl", res["trash_id"])
    with pytest.raises(ValueError, match="no such trash entry"):
        restore(acl, trash, "carl", res["trash_id"])


def test_a_failed_restore_releases_the_claim(acl, vault, trash, monkeypatch):
    put(vault, "a.md", b"1")
    res = rm(acl, trash, "carl", "a.md")
    _failing_rename(monkeypatch, after=False)
    with pytest.raises(ValueError, match="nothing was moved"):
        restore(acl, trash, "carl", res["trash_id"])
    monkeypatch.undo()
    assert [r["status"] for r in rows(trash)] == ["active"]
    assert trash_files(vault) != []
    assert not (vault / "a.md").exists()


def test_restore_that_happened_despite_an_error_is_recorded(acl, vault, trash, monkeypatch):
    put(vault, "a.md", b"1")
    res = rm(acl, trash, "carl", "a.md")
    _failing_rename(monkeypatch, after=True)
    assert restore(acl, trash, "carl", res["trash_id"])["restored"] is True
    assert [r["status"] for r in rows(trash)] == ["restored"]
    assert (vault / "a.md").read_bytes() == b"1"


@pytest.mark.parametrize("bad", ["", "xyz", "0" * 15, "0" * 17, "G" * 16, "../../etc", 5, None, f"{'0' * 15}\x00"])
def test_bad_trash_ids_fail_closed(acl, vault, trash, bad):
    with pytest.raises(ValueError, match="no such trash entry"):
        restore(acl, trash, "carl", bad)


@pytest.mark.parametrize("forged", [
    "../../etc/passwd", ".trash/../../x", "docs/a.md", ".trash/x/a.md", "/etc/passwd", ".trash/20260101T000000Z-" + "ee" * 8 + "/other.md",
    ".trash/20260101T000000Z-" + "ff" * 8 + "/a.md",
])
def test_forged_record_with_a_path_outside_the_trash_is_refused(acl, vault, trash, tmp_path, forged):
    put(vault, "docs/a.md", b"keep")
    (tmp_path / "etc").mkdir()
    trash.add(
        trash_id="ee" * 8, project="p", store="vault", original_path="/a.md", trash_path=forged, kind="file", file_count=1,
        deleted_by="carl", client_id="", reason="r", shares_revoked={},
    )
    before = snapshot(vault)
    with pytest.raises(ValueError, match="no such trash entry"):
        restore(acl, trash, "carl", "ee" * 8)
    assert snapshot(vault) == before


def test_forged_record_with_a_state_original_path_cannot_restore_into_state(acl, vault, trash):
    seed_state(vault)
    unique = "20260101T000000Z-" + "ee" * 8
    put(vault, f".trash/{unique}/memory/n.md", b"planted")
    trash.add(
        trash_id="ee" * 8, project="p", store="vault", original_path="/memory/n.md", trash_path=f".trash/{unique}/memory/n.md",
        kind="file", file_count=1, deleted_by="carl", client_id="", reason="r", shares_revoked={},
    )
    with pytest.raises(ValueError, match="managed path"):
        restore(acl, trash, "alice", "ee" * 8)
    assert (vault / "memory/n.md").read_bytes() == b"memory/n.md"


@pytest.mark.parametrize("dest", ["memory/x.md", "Memory/x.md", "shared/om-alice.md", ".trash/x", "../x.md", "a/../x.md", "_system/y"])
def test_restore_to_a_forbidden_path_is_refused(acl, vault, trash, dest):
    put(vault, "a.md")
    res = rm(acl, trash, "carl", "a.md")
    with pytest.raises(ValueError):
        restore(acl, trash, "carl", res["trash_id"], dest)
    assert [r["status"] for r in rows(trash)] == ["active"]
    assert not (vault / dest.lstrip("/")).exists() or dest.startswith("..")


def test_restoring_a_folder_with_a_planted_state_entry_is_refused(acl, vault, trash):
    put(vault, "d/a.md")
    res = rm(acl, trash, "carl", "d", recursive=True, expected_count=1)
    row = rows(trash)[0]
    put(vault, row["trash_path"] + "/onboarding-interview.md", b"planted")
    with pytest.raises(ValueError):
        restore(acl, trash, "alice", res["trash_id"], "shared")
    assert not (vault / "shared").exists()


def test_restore_dispatch_builds_the_nextcloud_backend_only_for_nextcloud_entries(acl, vault, trash):
    unique = "20260101T000000Z-" + "ab" * 8
    trash.add(
        trash_id="ab" * 8, project="p", store="nextcloud", original_path="/n.md", trash_path=f".trash/{unique}/n.md",
        kind="file", file_count=1, deleted_by="carl", client_id="", reason="r", shares_revoked={},
    )
    built = []

    class _Blank:
        pass

    def factory():
        built.append(1)
        return _Blank()

    with pytest.raises(ValueError, match="cannot move or trash"):
        vt.trash_restore(acl, "carl", "p", "ab" * 8, None, _trash=trash, _nc_files=factory)
    assert built == [1]
    put(vault, "a.md")
    res = rm(acl, trash, "carl", "a.md")
    assert restore(acl, trash, "carl", res["trash_id"])["restored"] is True  # factory would fail the test
    trash.add(
        trash_id="12" * 8, project="p", store="other", original_path="/n.md", trash_path=f".trash/{unique}/n.md",
        kind="file", file_count=1, deleted_by="carl", client_id="", reason="r", shares_revoked={},
    )
    with pytest.raises(ValueError, match="no such trash entry"):
        restore(acl, trash, "alice", "12" * 8)


class _NcStub:
    """Has every method nt.trash_restore asks for; none may be reached for a vault entry."""

    def __getattr__(self, name):
        raise AssertionError(f"Nextcloud method {name} reached")

    stat = stat_trash = restore_from_trash = list_trash_shares = delete_share = lambda *a, **k: pytest.fail("reached")


def test_a_vault_entry_is_invisible_to_the_nextcloud_restore(acl, vault, trash):
    put(vault, "a.md")
    res = rm(acl, trash, "carl", "a.md")
    with pytest.raises(ValueError, match="no such trash entry"):
        vt.nt.trash_restore(acl, "carl", "p", res["trash_id"], _files=_NcStub(), _trash=trash)


def test_a_project_without_a_vault_gives_a_plain_error(acl, trash):
    acl2 = Acl(users={"carl": {"grants": {"z": "collaborator"}}}, projects={"z": {}})
    with pytest.raises(ValueError, match="no vault"):
        vt.files_delete(acl2, "carl", "z", "a.md", "r", _trash=trash)
    with pytest.raises(ValueError, match="no vault"):
        vt.files_move(acl2, "carl", "z", "a.md", "b.md", _trash=trash)


# -------------------------------------------------- messages, audit, nothing deleted

def test_errors_never_contain_argument_values(acl, vault, trash):
    put(vault, "a.md")
    put(vault, "decisions/keep.md")
    attempts = [
        lambda: mv(acl, trash, "carl", f"{SECRET}.md", "b.md"),
        lambda: mv(acl, trash, "carl", "a.md", f"x/../{SECRET}"),
        lambda: mv(acl, trash, "carl", "a.md", f".trash/{SECRET}"),
        lambda: mv(acl, trash, "carl", "a.md", f"memory/{SECRET}"),
        lambda: mv(acl, trash, "carl", f"{SECRET}\x00", "b.md"),
        lambda: mv(acl, trash, "carl", "a.md", f"decisions/{SECRET}"),
        lambda: mv(acl, trash, "carl", "a.md", f"..\\{SECRET}"),
        lambda: rm(acl, trash, "carl", f"{SECRET}.md"),
        lambda: rm(acl, trash, "carl", f"memory/{SECRET}"),
        lambda: rm(acl, trash, "carl", f"..\\{SECRET}"),
        lambda: rm(acl, trash, "carl", "a.md", SECRET * 40),
        lambda: rm(acl, trash, "carl", f"decisions/{SECRET}"),
        lambda: rm(acl, trash, "carl", "decisions/keep.md"),
        lambda: restore(acl, trash, "carl", SECRET),
        lambda: restore(acl, trash, "carl", "0" * 16, f".trash/{SECRET}"),
        lambda: t_files.write_file(acl, "carl", "p", "decisions/keep.md", SECRET),
    ]
    for call in attempts:
        with pytest.raises(ValueError) as exc:
            call()
        assert SECRET not in str(exc.value)
        assert "/tmp" not in str(exc.value)
        assert str(vault) not in str(exc.value)


def test_audit_logs_no_content_reason_or_path(acl, vault, trash, tmp_path, monkeypatch):
    from memaix_gateway.safety.audit import AuditLog

    audit = AuditLog.for_path(tmp_path / "audit.db")
    monkeypatch.setattr(server, "_get_audit", lambda: audit)
    monkeypatch.setattr(server, "_maybe_record_timeline", lambda *a, **k: None)
    monkeypatch.setattr(server, "_maybe_index_for_search", lambda *a, **k: None)
    put(vault, "a.md", SECRET)
    server._audited("carl", "p", "files_delete", vt.files_delete, acl, "carl", "p", "a.md", f"why {SECRET}", _trash=trash)
    with pytest.raises(ValueError):
        server._audited("carl", "p", "files_move", vt.files_move, acl, "carl", "p", f"{SECRET}.md", "b.md", _trash=trash)
    with pytest.raises(ValueError):
        server._audited("carl", "p", "files_delete", vt.files_delete, acl, "carl", "p", f"memory/{SECRET}", "r", _trash=trash)
    logged = audit.tail(10)
    assert len(logged) == 3
    assert SECRET not in json.dumps(logged, default=str)


def test_no_code_path_deletes_a_user_file(acl, vault, trash):
    """The autouse guard raises on os.unlink/remove/rmdir/removedirs, shutil.rmtree and
    Path.unlink/rmdir: run every success path of the module through it."""
    put(vault, "a.md", b"1")
    put(vault, "b.md", b"2")
    put(vault, "d/x.md", b"3")
    mv(acl, trash, "carl", "a.md", "a2.md")
    mv(acl, trash, "carl", "a2.md", "b.md", overwrite=True)
    res = rm(acl, trash, "carl", "d", recursive=True, expected_count=1)
    restore(acl, trash, "carl", res["trash_id"])
    res = rm(acl, trash, "carl", "b.md")
    restore(acl, trash, "carl", res["trash_id"], "b3.md")
    assert (vault / "b3.md").read_bytes() == b"1"
    assert (vault / "d/x.md").read_bytes() == b"3"


def test_the_guard_lets_through_exactly_the_purge_module(vault):
    """Phase 3: tools/vault_purge.py may delete (and only inside .trash/<unique>); the same calls from
    anywhere else, here or in another tool module, still fail the test."""
    unique = "20260101T120000Z-0123456789abcdef"
    (vault / ".trash" / unique / "d").mkdir(parents=True)
    (vault / ".trash" / unique / "d" / "x.md").write_bytes(b"1")
    with pytest.raises(AssertionError, match="real delete"):
        os.unlink(vault / ".trash" / unique / "d" / "x.md")
    with pytest.raises(AssertionError, match="real delete"):
        os.rmdir(vault / ".trash" / unique / "d")
    assert vault_purge.purge_entry(vault, unique).deleted == 2
    assert not (vault / ".trash" / unique).exists()


def test_module_source_has_no_delete_calls():
    import re

    src = pathlib.Path(vt.__file__).read_text()
    code = "\n".join(line for line in src.splitlines() if not line.lstrip().startswith("#"))
    assert not re.search(r"\.(unlink|rmtree|remove|removedirs|truncate)\s*\(", code)
    # the single removal: one os.rmdir, in the clean-up of empty folders made for a refused delete
    assert re.findall(r"\brmdir\s*\(", code) == ["rmdir("]
    assert "os.rmdir(names[-1], dir_fd=fd)" in code
    assert not re.search(r"\bshutil\b|O_TRUNC|\.replace\(", code)


# ------------------------------------------------- timeline / undo / index / server

def test_timeline_inverses():
    summ, inv = TOOL_HANDLERS["files_move"]
    res = {"moved": True, "from": "/a.md", "to": "/b.md", "protected": True}
    assert inv((), {}, res) == {"tool": "files_move", "args": {"from_path": "/b.md", "to_path": "/a.md", "protected": True}}
    assert "/a.md" in summ((), {}, res)
    assert inv((), {}, {"moved": False}) is None
    _, dinv = TOOL_HANDLERS["files_delete"]
    assert dinv((), {}, {"deleted": True, "trash_id": "ab" * 8}) == {"tool": "trash_restore", "args": {"trash_id": "ab" * 8}}
    assert dinv((), {}, {"deleted": False, "count": 3}) is None


def test_dry_run_delete_not_recorded_in_timeline(monkeypatch):
    rec = []
    monkeypatch.setattr(server, "_get_timeline", lambda: type("T", (), {"record": lambda self, *a: rec.append(a)})())
    server._maybe_record_timeline("u", "p", "files_delete", (), {}, {"deleted": False, "count": 3})
    assert rec == []
    server._maybe_record_timeline("u", "p", "files_delete", (), {}, {"deleted": True, "trash_id": "ab" * 8, "original_path": "/a"})
    assert len(rec) == 1


@pytest.fixture()
def wired(acl, trash, tmp_path, monkeypatch):
    from memaix_gateway.safety.audit import AuditLog
    from memaix_gateway.timeline.store import ActionsStore

    AuditLog._clear_instances()
    store = EmbeddingStore.for_path(tmp_path / "idx2.db")
    monkeypatch.setattr(server, "_acl", acl)
    monkeypatch.setattr(server, "_audit", AuditLog.for_path(tmp_path / "audit2.db"))
    monkeypatch.setattr(server, "_timeline_store", ActionsStore.for_path(tmp_path / "tl3.db"))
    monkeypatch.setattr(server, "_search_store", store)
    monkeypatch.setattr(server, "_search_embedder", None)
    monkeypatch.setattr(server, "_search_embedder_loaded", True)
    monkeypatch.setattr(server, "_trash_store", trash)
    monkeypatch.setattr(server, "_get_nc_files", lambda project, user: pytest.fail("built the Nextcloud backend"))
    monkeypatch.setenv("MEMAIX_USER", "carl")
    server._rate_limiter._windows.clear()
    return store


def test_through_the_real_server_wrappers(acl, vault, trash, wired, monkeypatch):
    store = wired
    put(vault, "d/a.md", b"alpha")
    put(vault, "d/s/b.md", b"beta")
    index_upsert(store, None, "p", "file", "d/a.md", "d/a.md", "alpha")
    index_upsert(store, None, "p", "file", "/d/s/b.md", "/d/s/b.md", "beta")

    moved = server.files_move("p", "d", "e")
    assert moved["moved"] is True
    assert sorted(store.refs("p", "file")) == ["/e/s/b.md", "e/a.md"]
    gone = server.files_delete("p", "e/a.md", "not needed")
    assert gone["deleted"] is True
    assert sorted(store.refs("p", "file")) == ["/e/s/b.md"]
    assert [i["trash_id"] for i in server.trash_list("p")] == [gone["trash_id"]]
    dry = server.files_delete("p", "e", "folder")
    assert dry["deleted"] is False
    tools = [e["tool"] for e in server._get_audit().tail(20)]
    assert {"files_move", "files_delete", "trash_list"} <= set(tools)
    actions = server.timeline_list("p")
    assert {a["tool"] for a in actions} == {"files_move", "files_delete"}
    assert all(a["reversible"] for a in actions)
    delete_action = next(a for a in actions if a["tool"] == "files_delete")
    assert server.timeline_undo(delete_action["id"])["ok"] is True
    assert (vault / "e/a.md").read_bytes() == b"alpha"
    assert server.trash_list("p") == []
    move_action = next(a for a in server.timeline_list("p") if a["tool"] == "files_move")
    assert server.timeline_undo(move_action["id"])["ok"] is True
    assert (vault / "d/a.md").read_bytes() == b"alpha"
    assert (vault / "d/s/b.md").read_bytes() == b"beta"
    assert not (vault / "e").exists() or not any((vault / "e").iterdir())
    assert "/d/s/b.md" in store.refs("p", "file")
    # a reader going through the wrapper is refused
    monkeypatch.setenv("MEMAIX_USER", "rae")
    with pytest.raises(AccessDenied):
        server.files_delete("p", "d/a.md", "nope")
    assert (vault / "d/a.md").exists()


def test_undo_by_another_collaborator_is_refused_and_not_consumed(acl, vault, trash, wired, monkeypatch):
    put(vault, "a.md", b"1")
    server.files_delete("p", "a.md", "r")
    action = next(a for a in server.timeline_list("p") if a["tool"] == "files_delete")
    monkeypatch.setenv("MEMAIX_USER", "cora")
    with pytest.raises(AccessDenied):
        server.timeline_undo(action["id"])
    assert not (vault / "a.md").exists()
    monkeypatch.setenv("MEMAIX_USER", "carl")
    assert server.timeline_undo(action["id"])["ok"] is True
    assert (vault / "a.md").read_bytes() == b"1"


def test_undo_of_a_move_goes_through_the_same_state_checks(acl, vault, trash, wired, monkeypatch):
    put(vault, "a.md", b"1")
    server.files_move("p", "a.md", "b.md")
    seed_state(vault)
    action = next(a for a in server.timeline_list("p") if a["tool"] == "files_move")
    monkeypatch.setattr(server, "_get_timeline", lambda: server._timeline_store)
    with sqlite3.connect(server._timeline_store._path) as conn:  # a doctored inverse must not reach state
        conn.execute("UPDATE actions SET inverse_json=?", (json.dumps({"tool": "files_move", "args": {"from_path": "b.md", "to_path": "memory/n.md"}}),))
    res = server.timeline_undo(action["id"])
    assert res["ok"] is False
    assert (vault / "memory/n.md").read_bytes() == b"memory/n.md"
    assert (vault / "b.md").read_bytes() == b"1"


def test_server_registers_tools_and_catalog():
    names = server.all_tool_names()
    assert {"files_move", "files_delete", "trash_list", "trash_restore"} <= names
    from memaix_gateway.capabilities import catalog

    manage = next(c for c in catalog.build_catalog() if c.key == "files.manage") if hasattr(catalog, "build_catalog") else None
    if manage is not None:
        assert {"files_move", "files_delete", "trash_list", "trash_restore"} <= set(manage.tools)


def test_files_write_cannot_reach_trash_content(acl, vault, trash):
    put(vault, "a.md", b"1")
    res = rm(acl, trash, "carl", "a.md")
    row = rows(trash)[0]
    with pytest.raises(Exception):  # noqa: B017
        t_files.write_file(acl, "alice", "p", row["trash_path"], "overwritten", True)
    with pytest.raises(Exception):  # noqa: B017
        t_files.read_file(acl, "alice", "p", row["trash_path"])
    assert (vault / row["trash_path"]).read_bytes() == b"1"
    assert res["deleted"] is True
