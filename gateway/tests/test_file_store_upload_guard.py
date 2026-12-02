# SPDX-License-Identifier: AGPL-3.0-or-later
"""The web upload (nc_files_upload) and the guard around Nextcloud writes that bypass a store (PR 4)."""

# ruff: noqa: F811, F401
from __future__ import annotations

import pytest

import memaix_gateway.config as config_mod
from memaix_gateway import file_store
from memaix_gateway import file_store_cache as cache_mod
from memaix_gateway.tools import files_routed
from tests.test_web_files_upload import PNG, mint, ok_put, rig

__all__ = ["mint"]


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    file_store.clear_policy_hooks()
    cache_mod.DEFAULT_CACHE.clear()
    yield
    file_store.clear_policy_hooks()


def _config(monkeypatch, gate):
    real = config_mod.load

    def fake():
        data = real()
        data["memaix"] = {"file_store_routing": gate}
        return data

    monkeypatch.setattr(config_mod, "load", fake)


def _activate(rig, **extra):
    rig.acl.projects["proj"].update({"files": {"url": "https://nc.example.com/files/"}, "single_file_store": True, "file_store_active": True, **extra})


def test_upload_gate_off_is_unchanged(rig, monkeypatch):
    _config(monkeypatch, False)
    _activate(rig)
    assert ok_put(rig, "proj/a.png").status_code == 201
    assert rig.backend.puts == [("a.png", PNG, len(PNG))]


def test_upload_in_nextcloud_mode_goes_through_when_nothing_objects_and_drops_the_cache(rig, monkeypatch):
    _config(monkeypatch, True)
    _activate(rig)
    cache_mod.DEFAULT_CACHE.put_meta("proj", cache_mod.KIND_LIST, "", ("x",), 10, cache_mod.DEFAULT_CACHE.generation())
    assert ok_put(rig, "proj/a.png").status_code == 201
    assert cache_mod.DEFAULT_CACHE.get_meta("proj", cache_mod.KIND_LIST, "") is None


@pytest.mark.parametrize("path", ["proj/memory/a.png", "proj/Memory/a.png", "proj/_system/a.png"])
def test_upload_in_nextcloud_mode_refuses_state_and_reserved_paths(rig, monkeypatch, path):
    _config(monkeypatch, True)
    _activate(rig)
    r = ok_put(rig, path)
    assert r.status_code >= 400
    assert rig.backend.puts == []


def test_upload_in_nextcloud_mode_is_refused_when_frozen(rig, monkeypatch):
    _config(monkeypatch, True)
    _activate(rig, file_store_freeze=True)
    assert ok_put(rig, "proj/a.png").status_code >= 400
    assert rig.backend.puts == []


def test_a_refused_upload_says_why_and_is_recorded_as_not_ok_with_the_client(rig, monkeypatch, tmp_path):
    from memaix_gateway import server

    monkeypatch.setenv("MEMAIX_FILE_EVENTS_DB", str(tmp_path / "ev.db"))
    monkeypatch.setattr(server, "_file_event_store", None)
    _config(monkeypatch, True)
    _activate(rig, file_store_freeze=True)
    r = ok_put(rig, "proj/a.png")
    assert r.status_code == 403
    assert "frozen" in rig.audit._conn.execute("SELECT detail FROM audit ORDER BY rowid DESC LIMIT 1").fetchone()[0]
    row = server._get_file_events().list("proj")[0]
    assert (row["tool"], row["path"], row["ok"], row["client_id"]) == ("nc_files_upload", "a.png", 0, "svc-uploader-0001")


def test_upload_in_nextcloud_mode_runs_the_policy_hook(rig, monkeypatch):
    _config(monkeypatch, True)
    _activate(rig)
    seen = []
    file_store.register_policy_hook(lambda ctx: seen.append((ctx.rel, ctx.size, ctx.layer)) or file_store.PolicyVerdict("deny"))
    assert ok_put(rig, "proj/a.png").status_code >= 400
    assert seen == [("a.png", len(PNG), "nextcloud")]
    assert rig.backend.puts == []


def test_upload_records_an_event_only_in_nextcloud_mode(rig, monkeypatch, tmp_path):
    from memaix_gateway import server

    monkeypatch.setenv("MEMAIX_FILE_EVENTS_DB", str(tmp_path / "ev.db"))
    monkeypatch.setattr(server, "_file_event_store", None)
    _config(monkeypatch, False)
    _activate(rig)
    ok_put(rig, "proj/a.png")
    assert not (tmp_path / "ev.db").exists()
    _config(monkeypatch, True)
    ok_put(rig, "proj/b.png")
    row = server._get_file_events().list("proj")[0]
    assert (row["tool"], row["op"], row["path"], row["bytes"], row["ok"], row["client_id"]) == (
        "nc_files_upload", "create", "b.png", len(PNG), 1, "svc-uploader-0001",
    )


def test_guard_drops_the_cache_even_when_the_write_raises(rig, monkeypatch):
    _config(monkeypatch, True)
    _activate(rig)
    gen = cache_mod.DEFAULT_CACHE.generation()
    cache_mod.DEFAULT_CACHE.put_meta("proj", cache_mod.KIND_STAT, "d/a.md", ("x",), 10, gen)
    with pytest.raises(RuntimeError), files_routed.nc_write_guard(rig.acl, "uploader", "proj", "d/a.md"):
        raise RuntimeError("write failed")
    assert cache_mod.DEFAULT_CACHE.get_meta("proj", cache_mod.KIND_STAT, "d/a.md") is None
