# SPDX-License-Identifier: AGPL-3.0-or-later
"""Server-level tests for nc_generate_report — connector wiring for the
pm_report -> .odt -> Nextcloud files pipeline (FEATURE-NEXTCLOUD-BACKEND.md
§8, Byggordning steg 7)."""

from __future__ import annotations

import zipfile
from io import BytesIO

import pytest

import memaix_gateway.connectors.registry as registry_mod
from memaix_gateway import server
from memaix_gateway.acl import AccessDenied, Acl
from memaix_gateway.connectors.adapters.files_webdav import FileExists
from memaix_gateway.connectors.registry import ConnectorRegistry, ConnectorSpec
from memaix_gateway.notify.store import NotifyStore
from memaix_gateway.outbox.queue import ActionQueue
from memaix_gateway.pm.store import PMStore
from memaix_gateway.rules.store import RulesStore
from memaix_gateway.safety.audit import AuditLog
from memaix_gateway.search.store import EmbeddingStore
from memaix_gateway.timeline.store import ActionsStore


class _FakeFilesBackend:
    def __init__(self):
        self.written: dict[str, bytes] = {}

    def write_binary(self, path, data, *, create_only=False):
        key = path.strip("/")
        if create_only and key in self.written:
            raise FileExists(key)
        self.written[key] = data
        return f"ok: {path}"


@pytest.fixture()
def wired(tmp_path, monkeypatch):
    vault = tmp_path / "vault"
    (vault / "backlog").mkdir(parents=True)
    acl = Acl(
        users={
            "alice": {"grants": {"proj": "owner"}},
            "bob": {"grants": {"proj": "reader"}},
        },
        projects={"proj": {"vault": str(vault), "files": {"url": "https://nc.example.com/files/"}}},
    )
    AuditLog._clear_instances()
    monkeypatch.setattr(server, "_acl", acl)
    monkeypatch.setattr(server, "_audit", AuditLog.for_path(tmp_path / "audit.db"))
    monkeypatch.setattr(server, "_outbox_queue", ActionQueue.for_path(tmp_path / "outbox.db"))
    monkeypatch.setattr(server, "_timeline_store", ActionsStore.for_path(tmp_path / "actions.db"))
    monkeypatch.setattr(server, "_search_store", EmbeddingStore.for_path(tmp_path / "index.db"))
    monkeypatch.setattr(server, "_search_embedder", None)
    monkeypatch.setattr(server, "_search_embedder_loaded", True)
    monkeypatch.setattr(server, "_notify_store", NotifyStore.for_path(tmp_path / "notify.db"))
    monkeypatch.setattr(server, "_rules_store", RulesStore.for_path(tmp_path / "rules.db"))
    monkeypatch.setattr(server, "_pm_store", PMStore.for_path(tmp_path / "pm.db"))
    monkeypatch.setenv("MEMAIX_USER", "alice")
    server._rate_limiter._windows.clear()

    backend = _FakeFilesBackend()
    fake_registry = ConnectorRegistry()
    fake_registry.register(
        ConnectorSpec(type="webdav", capability="files", auth="shared", factory=lambda *a: backend)
    )
    monkeypatch.setattr(registry_mod, "_registry", fake_registry)
    return vault, acl, backend


def test_nc_generate_report_writes_odt_to_nextcloud(wired):
    _, _, backend = wired
    server.milestone_add("proj", "Beta launch", "2025-01-01")

    result = server.nc_generate_report("proj", "reports/status.odt")

    assert result["path"] == "reports/status.odt"
    assert "reports/status.odt" in backend.written
    data = backend.written["reports/status.odt"]
    zf = zipfile.ZipFile(BytesIO(data))
    content = zf.read("content.xml").decode()
    assert "Beta launch" in content


def test_nc_generate_report_respects_kind_and_audience(wired):
    _, _, backend = wired
    server.milestone_add("proj", "On track", "2999-01-01")
    server.milestone_add("proj", "Late", "2025-01-01")

    server.nc_generate_report("proj", "reports/status.odt", kind="milestones", audience="leadership")

    content = zipfile.ZipFile(BytesIO(backend.written["reports/status.odt"])).read("content.xml").decode()
    assert "Late" in content
    assert "On track" not in content


def test_nc_generate_report_requires_collaborator(wired, monkeypatch):
    monkeypatch.setenv("MEMAIX_USER", "bob")  # reader
    with pytest.raises(AccessDenied):
        server.nc_generate_report("proj", "reports/status.odt")


def test_nc_generate_report_is_audited(wired):
    server.nc_generate_report("proj", "reports/status.odt")
    tools = [e["tool"] for e in server._get_audit().tail(5)]
    assert "nc_generate_report" in tools


# ---- protected paths: the report is a write like any other (docs: nc_files_write)

@pytest.mark.parametrize("path", [
    "decisions/x.odt", "agent/notes.odt", "reports/q1-approved.odt", "reports/q1-draft-2.odt", "Decisions/x.odt",
])
def test_report_over_an_existing_protected_file_needs_the_flag(wired, path):
    _, _, backend = wired
    backend.written[path.strip("/")] = b"approved original"
    with pytest.raises(ValueError, match="protected"):
        server.nc_generate_report("proj", path)
    assert backend.written[path.strip("/")] == b"approved original"
    server.nc_generate_report("proj", path, protected=True)
    assert backend.written[path.strip("/")] != b"approved original"


def test_report_to_a_new_protected_path_is_created_without_the_flag(wired):
    _, _, backend = wired
    server.nc_generate_report("proj", "decisions/new.odt")
    assert "decisions/new.odt" in backend.written


def test_report_over_an_ordinary_existing_file_still_overwrites(wired):
    _, _, backend = wired
    backend.written["reports/status.odt"] = b"old"
    server.nc_generate_report("proj", "reports/status.odt")
    assert backend.written["reports/status.odt"] != b"old"


def test_report_protected_flag_must_be_a_boolean(wired):
    _, _, backend = wired
    with pytest.raises(ValueError, match="protected must be true or false"):
        server.nc_generate_report("proj", "decisions/x.odt", protected="yes")
    assert backend.written == {}


def test_report_with_an_invalid_path_never_overwrites(wired):
    """Fail closed: a path that cannot be checked is written create-only."""
    _, _, backend = wired
    bad = "reports/x\x00.odt"  # clean_path refuses it; the fake backend would accept it
    backend.written[bad] = b"old"
    with pytest.raises(ValueError, match="protected"):
        server.nc_generate_report("proj", bad)
    assert backend.written[bad] == b"old"
