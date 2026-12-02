# SPDX-License-Identifier: AGPL-3.0-or-later
"""The migration record of a project (compare result, manifest, activation): a small JSON file under the data dir, never
in the vault and never a database table. Missing or damaged = no record = nothing is green."""

from __future__ import annotations

import json
import os
import stat
from datetime import datetime, timezone

import pytest

from memaix_gateway.file_store_state import StateStore

NOW = datetime(2026, 12, 2, 12, 0, 0, tzinfo=timezone.utc)
SHA = "a" * 64
REPORT = {
    "green": True, "vault_files": 2, "bytes": 11, "nc_files": 2, "matching": 2, "missing_in_nc": [], "differing": [], "extra_in_nc": [],
    "collisions": [], "too_large": [], "errors": [], "root_etag": '"e1"', "vault_digest": "d" * 64, "manifest": {"a.md": SHA},
    "legacy_trash": 0,
}


@pytest.fixture()
def store(tmp_path):
    return StateStore(tmp_path / "fs")


def test_missing_record_is_empty(store):
    assert store.get("proj") == {}
    assert store.manifest("proj") == {}


def test_compare_is_saved_with_time_and_summary_and_manifest_kept_apart(store):
    store.save_compare("proj", REPORT, NOW)
    rec = store.get("proj")
    assert rec["compare"]["at"] == "2026-12-02T12:00:00+00:00"
    assert rec["compare"]["green"] is True
    assert rec["compare"]["root_etag"] == '"e1"'
    assert rec["compare"]["vault_digest"] == "d" * 64
    assert "manifest" not in rec["compare"]
    assert store.manifest("proj") == {"a.md": SHA}


def test_a_red_compare_keeps_the_last_green_manifest(store):
    store.save_compare("proj", REPORT, NOW)
    store.save_compare("proj", {**REPORT, "green": False, "manifest": {"b.md": SHA}}, NOW)
    assert store.get("proj")["compare"]["green"] is False
    assert store.manifest("proj") == {"a.md": SHA}


def test_activation_is_saved(store):
    store.save_activation("proj", "alice", NOW)
    assert store.get("proj")["activation"] == {"at": "2026-12-02T12:00:00+00:00", "by": "alice"}


def test_the_file_is_private_and_atomic(store, tmp_path):
    store.save_compare("proj", REPORT, NOW)
    files = list((tmp_path / "fs").iterdir())
    assert [f.name for f in files] == ["proj.json"]
    assert stat.S_IMODE(os.stat(files[0]).st_mode) == 0o600


@pytest.mark.parametrize("name", ["../x", "a/b", "", ".", "A", "x" * 40, "a b", None, 5])
def test_a_bad_project_name_never_reaches_the_filesystem(store, tmp_path, name):
    with pytest.raises(ValueError):
        store.get(name)
    with pytest.raises(ValueError):
        store.save_compare(name, REPORT, NOW)
    assert not (tmp_path / "x").exists()


@pytest.mark.parametrize("junk", ["", "not json", "[]", "5", '{"compare": 5}', '{"manifest": []}', "\x00"])
def test_a_damaged_record_is_read_as_no_record(store, tmp_path, junk):
    (tmp_path / "fs").mkdir()
    (tmp_path / "fs" / "proj.json").write_text(junk)
    assert store.get("proj") == {}
    assert store.manifest("proj") == {}


def test_a_manifest_with_a_bad_entry_is_no_manifest(store, tmp_path):
    (tmp_path / "fs").mkdir()
    (tmp_path / "fs" / "proj.json").write_text(json.dumps({"manifest": {"a.md": "nothex"}}))
    assert store.manifest("proj") == {}


def test_a_project_name_with_a_trailing_newline_is_refused(store):
    with pytest.raises(ValueError):
        store.get("proj\n")


def test_a_green_compare_of_an_empty_vault_replaces_an_older_manifest(store):
    store.save_compare("proj", REPORT, NOW)
    store.save_compare("proj", {**REPORT, "manifest": {}, "vault_files": 0}, NOW)
    assert store.manifest("proj") == {}
