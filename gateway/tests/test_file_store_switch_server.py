# SPDX-License-Identifier: AGPL-3.0-or-later
"""file_store_switch through the gateway (PR 8): the MCP tool, the human-only approval in the web outbox and the closed
doors around it. A model can ask for activate/rollback, never approve them: not over MCP, not through elicitation, not
by approving its own request. Every test runs on a temp acl.yaml and a fake Nextcloud; no real project is touched."""

from __future__ import annotations

import asyncio
import inspect
import json

import pytest
from starlette.applications import Starlette
from starlette.testclient import TestClient

from memaix_gateway import file_store, server
from memaix_gateway.acl import AccessDenied
from memaix_gateway.outbox import execute as outbox_execute
from memaix_gateway.outbox.policy import APPROVAL_ROLE, approval_role
from memaix_gateway.safety.audit import AuditLog
from memaix_gateway.tools import file_store_switch as sw
from memaix_gateway.web import routes as web_routes_mod
from memaix_gateway.web.api import outbox as api_outbox_mod
from tests.test_file_store_switch import PROJECT, SECRETS, Rig


class Env(Rig):
    def __init__(self, tmp_path, monkeypatch) -> None:
        super().__init__(tmp_path)
        AuditLog._clear_instances()
        self.audit = AuditLog.for_path(tmp_path / "audit.db")
        self.deps.reload = self._reload_server
        self._server_reload()
        monkeypatch.setattr(server, "_audit", self.audit)
        monkeypatch.setattr(server, "_outbox_queue", self.queue)
        monkeypatch.setattr(server, "_switch_deps", lambda: self.deps)
        monkeypatch.setattr(server, "_get_acl", lambda: self._current)
        monkeypatch.setenv("MEMAIX_USER", "alice")
        server._rate_limiter._windows.clear()
        self.web_user = {"name": "alice"}
        monkeypatch.setattr(web_routes_mod, "_get_acl", lambda: self._current)
        monkeypatch.setattr(web_routes_mod, "_require_user", lambda request: self.web_user["name"])
        monkeypatch.setattr(api_outbox_mod, "_queue", lambda: self.queue)
        monkeypatch.setattr(api_outbox_mod, "_audit", lambda: self.audit)
        monkeypatch.setattr(api_outbox_mod, "_get_acl", lambda: self._current)
        self.client = TestClient(Starlette(routes=web_routes_mod.web_routes))

    def _server_reload(self) -> None:
        self._current = self.acl()

    def _reload_server(self) -> None:
        self.reloads += 1
        self._server_reload()

    def ask(self, action: str, user: str = "alice"):
        import os

        os.environ["MEMAIX_USER"] = user
        server._rate_limiter._windows.clear()
        return server.file_store_switch(PROJECT, action)

    def approve(self, action_id: str, user: str = "alice"):
        self.web_user["name"] = user
        return self.client.post(f"/app/api/outbox/{action_id}/approve")

    def audit_rows(self, tool: str):
        return [r for r in reversed(self.audit.tail(200)) if r["tool"] == tool]


@pytest.fixture()
def env(tmp_path, monkeypatch):
    e = Env(tmp_path, monkeypatch)
    yield e
    AuditLog._clear_instances()


# =================================================================== wiring that must exist


def test_the_tool_is_web_only_and_owner_approved_and_has_an_executor():
    assert sw.TOOL == "file_store_switch"
    assert sw.TOOL in server._WEB_ONLY_TOOLS
    assert server._WEB_ONLY_TOOLS >= {"email_send", "email_forward", "email_reply", "trash_purge", sw.TOOL}
    assert sw.TOOL in server._WEB_ONLY_REASON
    assert "approval_web_only" in server._WEB_ONLY_REASON[sw.TOOL]
    assert APPROVAL_ROLE[sw.TOOL] == "owner"
    assert approval_role(sw.TOOL) == "owner"
    assert outbox_execute._default_dispatch()[sw.TOOL] is server._execute_file_store_switch
    assert sw.TOOL in outbox_execute._APPROVER_AWARE


def test_the_tool_does_not_go_through_elicitation():
    assert "_maybe_elicit_approval" not in inspect.getsource(server.file_store_switch)


# =================================================================== the direct actions over MCP


def test_status_over_mcp_is_audited_and_rate_limited(env, monkeypatch):
    calls = []
    monkeypatch.setattr(server, "_rl", lambda user, project: calls.append((user, project)))
    out = env.ask("status")
    assert out["project"] == PROJECT
    assert calls == [("alice", PROJECT)]
    row = env.audit_rows("file_store_switch")[0]
    assert (row["user"], row["project"], row["ok"]) == ("alice", PROJECT, 1)
    for secret in SECRETS:
        assert secret not in json.dumps(out)


@pytest.mark.parametrize("user", ["bob", "carl", "olga"])
def test_only_an_owner_gets_anything_over_mcp(env, user):
    before = env.raw()
    with pytest.raises(AccessDenied):
        env.ask("status", user=user)
    with pytest.raises(AccessDenied):
        env.ask("freeze", user=user)
    assert env.raw() == before
    assert env.audit_rows("file_store_switch")[0]["ok"] == 0


def test_freeze_over_mcp_changes_acl_and_is_audited(env):
    assert env.ask("freeze")["frozen"] is True
    assert env.project()["file_store_freeze"] is True
    assert env.audit_rows("file_store_switch")[0]["ok"] == 1


def test_an_unknown_action_is_a_clean_error(env):
    with pytest.raises(ValueError):
        env.ask("delete_everything")


# =================================================================== activate is asked for, never done, over MCP


def _ready(env):
    env.freeze()
    env.copy_and_compare()


def test_activate_over_mcp_only_queues(env):
    _ready(env)
    before = env.raw()
    out = env.ask("activate")
    assert out["pending"] is True
    assert env.raw() == before
    assert "file_store_active" not in env.project()
    action = env.queue.get(out["action_id"])
    assert (action["tool"], action["args"]["action"], action["status"]) == ("file_store_switch", "activate", "pending")
    assert action["args"]["vault_digest"] and action["args"]["root_etag"]


def test_approval_over_mcp_is_refused_and_the_request_stays_pending(env):
    _ready(env)
    action_id = env.ask("activate")["action_id"]
    before = env.raw()
    with pytest.raises(PermissionError, match="approval_web_only"):
        server.outbox_approve(action_id, ctx=None)
    assert env.queue.get(action_id)["status"] == "pending"
    assert env.raw() == before
    refused = [r for r in env.audit_rows("outbox_approve") if not r["ok"]]
    assert refused
    assert "approval_web_only" in refused[0]["detail"]


def test_the_approval_path_used_by_elicitation_is_closed_too(env):
    _ready(env)
    action_id = env.ask("activate")["action_id"]
    with pytest.raises(PermissionError, match="approval_web_only"):
        server._approve_action("alice", action_id)
    assert env.queue.get(action_id)["status"] == "pending"
    assert "file_store_active" not in env.project()


def test_elicitation_never_shows_a_dialog_for_a_switch(env, monkeypatch):
    monkeypatch.setattr(server.config, "load", lambda: {"memaix": {"outbox": {"elicit_approval": True}}})
    _ready(env)
    result = env.ask("activate")
    asked = []

    class Session:
        def check_client_capability(self, cap):
            return True

    class Ctx:
        session = Session()

        def elicit(self, message, schema):
            asked.append(message)
            raise AssertionError("an approval dialog was shown for file_store_switch")

    out = asyncio.run(server._maybe_elicit_approval(Ctx(), "alice", result))
    assert out == result
    assert asked == []
    assert env.queue.get(result["action_id"])["status"] == "pending"


def test_the_model_that_asked_cannot_approve_its_own_request(env):
    _ready(env)
    out = env.ask("activate")
    with pytest.raises(PermissionError):
        server.outbox_approve(out["action_id"], ctx=None)
    assert "file_store_active" not in env.project()


def test_reject_over_mcp_works_and_changes_nothing(env):
    _ready(env)
    action_id = env.ask("activate")["action_id"]
    before = env.raw()
    assert server.outbox_reject(action_id, "nej")["status"] == "rejected"
    assert env.raw() == before
    assert env.approve(action_id).status_code == 409


# =================================================================== the human approval in the web outbox


def test_web_approval_by_an_owner_activates_and_audits(env):
    _ready(env)
    action_id = env.ask("activate")["action_id"]
    resp = env.approve(action_id, "alice")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["ok"] is True
    assert body["result"]["active"] is True
    assert body["result"]["approved_by"] == "alice"
    project = env.project()
    assert project["file_store_active"] is True
    assert "file_store_freeze" not in project
    assert file_store.file_store_mode(env.acl(), PROJECT, env.cfg) == file_store.LAYER_NEXTCLOUD
    assert env.queue.get(action_id)["status"] == "executed"
    for secret in SECRETS:
        assert secret not in resp.text
    assert env.audit_rows("outbox_execute:file_store_switch")[0]["ok"] == 1
    assert env.reloads >= 1


@pytest.mark.parametrize("user", ["bob", "carl", "olga"])
def test_web_approval_by_a_non_owner_is_forbidden_and_changes_nothing(env, user):
    _ready(env)
    action_id = env.ask("activate")["action_id"]
    before = env.raw()
    assert env.approve(action_id, user).status_code == 403
    assert env.raw() == before
    assert env.queue.get(action_id)["status"] == "pending"


def test_web_approval_that_is_refused_leaves_acl_alone_and_reports_a_fixed_text(env):
    _ready(env)
    action_id = env.ask("activate")["action_id"]
    env.nc.probe_ok = False  # the health probe fails at the moment of approval
    before = env.raw()
    resp = env.approve(action_id, "alice")
    body = resp.json()
    assert body["ok"] is False
    assert body["result"]["error"] == sw.MESSAGES[sw.HEALTH_FAILED]
    assert env.raw() == before
    assert env.queue.get(action_id)["status"] == "failed"
    assert env.audit_rows("outbox_execute:file_store_switch")[0]["ok"] == 0


def test_the_same_request_cannot_be_approved_twice(env):
    _ready(env)
    action_id = env.ask("activate")["action_id"]
    assert env.approve(action_id).status_code == 200
    assert env.approve(action_id).status_code == 409


def test_web_approval_of_a_rollback_returns_the_project_to_the_vault(env):
    _ready(env)
    env.approve(env.ask("activate")["action_id"])
    env.ask("freeze")
    action_id = env.ask("rollback")["action_id"]
    resp = env.approve(action_id, "alice")
    assert resp.json()["ok"] is True
    assert "file_store_active" not in env.project()
    assert env.project()["single_file_store"] is True


def test_the_executor_does_nothing_without_the_outbox(env):
    _ready(env)
    with pytest.raises(PermissionError):
        server._execute_file_store_switch(env.acl(), "alice", PROJECT, "activate")
    with pytest.raises(PermissionError):
        server._execute_file_store_switch(env.acl(), "alice", PROJECT, "activate", _approved_by="alice")
    assert "file_store_active" not in env.project()


def test_the_executor_is_not_an_mcp_tool():
    names = {t.name for t in asyncio.run(server.mcp.list_tools())}
    assert "file_store_switch" in names
    assert "_execute_file_store_switch" not in names
    assert "execute_file_store_switch" not in names
