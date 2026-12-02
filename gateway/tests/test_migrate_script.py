# SPDX-License-Identifier: AGPL-3.0-or-later
"""The operator script (scripts/migrate_vault_files_to_nextcloud.py): dry run by default, a project that is already on the
Nextcloud file store is never migrated, compare writes the record that activation needs, reverse only writes back with
--apply and only into a frozen project."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

from memaix_gateway import config, gitvault
from memaix_gateway.file_store_state import StateStore
from tests.fake_migrate_backend import FakeBackend

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "migrate_vault_files_to_nextcloud.py"
PROJECT = "proj"


def _load():
    spec = importlib.util.spec_from_file_location("migrate_script", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture()
def rig(tmp_path, monkeypatch):
    vault = tmp_path / "vault"
    (vault / "docs").mkdir(parents=True)
    (vault / "README.md").write_text("# book")
    (vault / "docs" / "a.md").write_text("alpha")
    gitvault.init(vault)

    class Rig:
        pass

    r = Rig()
    r.vault = vault
    r.nc = FakeBackend()
    r.state = StateStore(tmp_path / "fs")
    r.project = {"vault": str(vault), "single_file_store": True, "files": {"url": "https://nc.example/x/", "user": "u", "password_ref": "env:X"}}
    monkeypatch.setattr(config, "load", lambda: {"acl": {"users": {}, "projects": {PROJECT: r.project}}, "memaix": {}, "brand": {}})
    r.script = _load()
    r.out: list[str] = []

    def run(*argv):
        return r.script.main([PROJECT, *argv], backend_factory=lambda files: r.nc, state=r.state, out=r.out.append, pace=lambda: None)

    r.run = run
    r.report = lambda: json.loads(r.out[-1])
    return r


def test_default_is_a_dry_run_that_writes_nothing(rig):
    assert rig.run() == 0
    assert rig.report()["apply"] is False
    assert "write" not in rig.nc.methods()
    assert rig.nc.files == {}


def test_apply_copies_and_verifies(rig):
    assert rig.run("--apply") == 0
    assert rig.nc.files == {"README.md": b"# book", "docs/a.md": b"alpha"}


def test_a_conflict_makes_the_exit_code_one(rig):
    rig.nc.put("README.md", b"someone else")
    assert rig.run("--apply") == 1
    assert rig.nc.files["README.md"] == b"someone else"


@pytest.mark.parametrize("argv", [[], ["--apply"], ["--compare"]])
def test_a_project_already_on_the_file_store_is_never_migrated_or_compared(rig, argv):
    rig.project["file_store_active"] = True
    assert rig.run(*argv) == 2
    assert rig.nc.calls == []


def test_a_project_without_a_file_area_is_refused(rig):
    del rig.project["files"]
    assert rig.run() == 2


def test_compare_prints_a_summary_without_the_manifest_and_saves_the_record(rig):
    rig.run("--apply")
    assert rig.run("--compare") == 0
    out = rig.report()
    assert out["green"] is True
    assert "manifest" not in out
    rec = rig.state.get(PROJECT)
    assert rec["compare"]["green"] is True
    assert set(rig.state.manifest(PROJECT)) == {"README.md", "docs/a.md"}


def test_a_red_compare_exits_one_and_is_saved_as_red(rig):
    assert rig.run("--compare") == 1
    assert rig.state.get(PROJECT)["compare"]["green"] is False


def test_compare_and_reverse_cannot_be_combined(rig):
    with pytest.raises(SystemExit):
        rig.run("--compare", "--reverse")


def _activated(rig):
    rig.run("--apply")
    rig.run("--compare")
    rig.project["file_store_active"] = True


def test_reverse_is_a_dry_run_by_default(rig):
    _activated(rig)
    rig.nc.put("docs/a.md", b"newer")
    assert rig.run("--reverse") == 1  # something would change: not clean yet
    assert rig.report()["apply"] is False
    assert (rig.vault / "docs" / "a.md").read_text() == "alpha"


def test_reverse_apply_needs_a_frozen_project(rig):
    _activated(rig)
    rig.nc.put("docs/a.md", b"newer")
    assert rig.run("--reverse", "--apply") == 2
    assert (rig.vault / "docs" / "a.md").read_text() == "alpha"
    rig.project["file_store_freeze"] = True
    assert rig.run("--reverse", "--apply") == 0
    assert (rig.vault / "docs" / "a.md").read_bytes() == b"newer"


def test_reverse_needs_a_manifest(rig):
    rig.project["file_store_active"] = True
    rig.project["file_store_freeze"] = True
    assert rig.run("--reverse", "--apply") == 2
    assert rig.nc.calls == []


def test_reverse_only_runs_for_a_project_on_the_file_store(rig):
    rig.run("--apply")
    rig.run("--compare")
    rig.project["file_store_freeze"] = True
    assert rig.run("--reverse", "--apply") == 2


def test_reverse_conflict_is_untouched_and_exit_one(rig):
    _activated(rig)
    rig.project["file_store_freeze"] = True
    (rig.vault / "README.md").write_text("edited in the vault")
    rig.nc.put("README.md", b"edited in nextcloud")
    assert rig.run("--reverse", "--apply") == 1
    assert (rig.vault / "README.md").read_text() == "edited in the vault"


def test_every_nextcloud_call_goes_through_the_rate_gate(rig, monkeypatch):
    from memaix_gateway.search import nc_sync

    waited = []
    monkeypatch.setattr(nc_sync.RateGate, "wait", lambda self: waited.append(1))
    rig.script.main([PROJECT, "--apply"], backend_factory=lambda files: rig.nc, state=rig.state, out=rig.out.append)
    assert len(waited) == len(rig.nc.calls)


def test_no_secret_is_ever_printed(rig):
    rig.project["files"]["password_ref"] = "file:/cfg/secrets/nc-proj"
    rig.run()
    assert "nc-proj" not in "".join(rig.out)
    assert "nc.example" not in "".join(rig.out)
