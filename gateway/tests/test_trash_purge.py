# SPDX-License-Identifier: AGPL-3.0-or-later
"""trash_purge (trash phase 3): the request, the human-only approval in the web outbox, the re-validation and the
deletion in both stores (vault and Nextcloud), failure and race handling. The only destructive part of the file
feature: every guard has a test that fails without it."""

from __future__ import annotations

import asyncio
import inspect
import json
import os
import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone

import pytest
from starlette.applications import Starlette
from starlette.testclient import TestClient

from memaix_gateway import server, trash_store
from memaix_gateway.acl import AccessDenied, Acl
from memaix_gateway.connectors.adapters.files_webdav import WebDavFilesAdapter
from memaix_gateway.outbox.queue import ActionQueue
from memaix_gateway.safety.audit import AuditLog
from memaix_gateway.search.store import EmbeddingStore
from memaix_gateway.timeline.inverse import TOOL_HANDLERS
from memaix_gateway.timeline.store import ActionsStore
from memaix_gateway.tools import nc_trash as nt
from memaix_gateway.tools import trash_purge as tp
from memaix_gateway.tools import vault_purge as vp
from memaix_gateway.tools import vault_trash as vt
from memaix_gateway.trash_store import TrashStore
from memaix_gateway.web import routes as web_routes_mod
from memaix_gateway.web.api import outbox as api_outbox_mod
from tests.test_nc_purge import _PurgeNc
from tests.test_nc_trash import BASE

MARK = "zz-private-marker-91"  # must never show up in an answer, a preview, an audit row or a log line
DAY = timedelta(days=1)
UTC_NOW = trash_store._now


class Rig:
    """One project p (vault + fake Nextcloud), one other project q, a trash store, an outbox, an audit log."""

    def __init__(self, tmp_path, monkeypatch):
        self.tmp = tmp_path
        for name in ("v", "w"):
            (tmp_path / name).mkdir()
        self.users = {
            "alice": {"grants": {"p": "owner", "q": "owner"}},
            "olga": {"grants": {"p": "owner"}},
            "carl": {"grants": {"p": "collaborator"}},
            "rae": {"grants": {"p": "reader"}},
            "qowner": {"grants": {"q": "owner"}},
            "root": {"admin": True},
        }
        self.projects = {"p": {"vault": str(tmp_path / "v")}, "q": {"vault": str(tmp_path / "w")}}
        self.acl = Acl(users=self.users, projects=self.projects)
        self.vault = tmp_path / "v"
        self.nc = _PurgeNc()
        self.nc.put("keep/live.md", b"live")
        self.ad = WebDavFilesAdapter(BASE, "u", "pw", _http=self.nc)
        self.trash = TrashStore(tmp_path / "trash.db")
        self.queue = ActionQueue.for_path(tmp_path / "outbox.db")
        AuditLog._clear_instances()
        self.audit = AuditLog.for_path(tmp_path / "audit.db")
        monkeypatch.setattr(server, "_acl", self.acl)
        monkeypatch.setattr(server, "_audit", self.audit)
        monkeypatch.setattr(server, "_trash_store", self.trash)
        monkeypatch.setattr(server, "_timeline_store", ActionsStore.for_path(tmp_path / "timeline.db"))
        monkeypatch.setattr(server, "_search_store", EmbeddingStore.for_path(tmp_path / "index.db"))
        monkeypatch.setattr(server, "_search_embedder", None)
        monkeypatch.setattr(server, "_search_embedder_loaded", True)
        monkeypatch.setattr(server, "_outbox_queue", self.queue)
        monkeypatch.setattr(server, "_get_nc_files", lambda project, user: self.ad)
        monkeypatch.setenv("MEMAIX_USER", "alice")
        server._rate_limiter._windows.clear()
        self.web_user = {"name": "alice"}
        monkeypatch.setattr(web_routes_mod, "_get_acl", lambda: self.acl)
        monkeypatch.setattr(web_routes_mod, "_require_user", lambda request: self.web_user["name"])
        monkeypatch.setattr(api_outbox_mod, "_queue", lambda: self.queue)
        monkeypatch.setattr(api_outbox_mod, "_audit", lambda: self.audit)
        self.client = TestClient(Starlette(routes=web_routes_mod.web_routes))

    # -- the data
    def vault_entry(self, rel="docs/a.md", data=MARK, user="carl", project="p", age_days=15):
        """A real files_delete in the vault, aged *age_days* days. Returns the trash id."""
        path = (self.vault if project == "p" else self.tmp / "w") / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(data)
        out = vt.files_delete(self.acl, user, project, rel, "cleanup", _trash=self.trash)
        self.age(out["trash_id"], age_days)
        return out["trash_id"]

    def vault_dir_entry(self, files=("d/a.md", "d/e/b.md"), age_days=15):
        for rel in files:
            path = self.vault / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(MARK)
        out = vt.files_delete(self.acl, "carl", "p", files[0].split("/")[0], "cleanup", True, len(files), _trash=self.trash)
        self.age(out["trash_id"], age_days)
        return out["trash_id"]

    def nc_entry(self, rel="docs/a.md", age_days=15, kind="file"):
        self.nc.put(rel if kind == "file" else rel + "/x.md", MARK.encode())
        if kind == "file":
            out = nt.nc_files_delete(self.acl, "carl", "p", rel, "cleanup", _files=self.ad, _trash=self.trash)
        else:
            out = nt.nc_files_delete(self.acl, "carl", "p", rel, "cleanup", True, 1, _files=self.ad, _trash=self.trash)
        self.age(out["trash_id"], age_days)
        return out["trash_id"]

    def age(self, trash_id, age_days):
        """Make the entry *age_days* old (deleted_at and purge_after, as the server would have stamped them)."""
        deleted = UTC_NOW() - timedelta(days=age_days)
        with sqlite3.connect(self.trash._path) as conn:
            conn.execute(
                "UPDATE trash SET deleted_at=?, purge_after=? WHERE id=?",
                (trash_store._iso(deleted), trash_store._iso(deleted + timedelta(days=14)), trash_id),
            )

    def row(self, trash_id):
        with sqlite3.connect(self.trash._path) as conn:
            conn.row_factory = sqlite3.Row
            found = conn.execute("SELECT * FROM trash WHERE id=?", (trash_id,)).fetchone()
        return dict(found) if found else None

    def set_row(self, trash_id, **columns):
        sets = ", ".join(f"{c}=?" for c in columns)
        with sqlite3.connect(self.trash._path) as conn:
            conn.execute(f"UPDATE trash SET {sets} WHERE id=?", (*columns.values(), trash_id))  # noqa: S608  # nosec B608 - test helper, fixed column names

    def unique_dir(self, trash_id):
        return self.row(trash_id)["trash_path"].split("/")[1]

    def in_trash(self, trash_id):
        return (self.vault / ".trash" / self.unique_dir(trash_id)).exists()

    # -- the calls
    def ask(self, trash_id, project="p", user="alice"):
        os.environ["MEMAIX_USER"] = user
        return server.trash_purge(project, trash_id)

    def approve(self, action_id, user="alice"):
        self.web_user["name"] = user
        return self.client.post(f"/app/api/outbox/{action_id}/approve")

    def request_and_approve(self, trash_id, approver="alice"):
        action = self.ask(trash_id)["action_id"]
        return action, self.approve(action, approver)

    def vault_files(self):
        return sorted(p.relative_to(self.vault).as_posix() for p in self.vault.rglob("*") if p.is_file())


@pytest.fixture()
def rig(tmp_path, monkeypatch):
    yield Rig(tmp_path, monkeypatch)
    AuditLog._clear_instances()


def audit_rows(rig, tool=None):
    rows = reversed(rig.audit.tail(200))  # newest first
    return [r for r in rows if tool is None or r["tool"] == tool]


# =================================================================== the request

def test_purge_request_queues_an_action_and_deletes_nothing(rig):
    tid = rig.vault_entry()
    out = rig.ask(tid)
    assert out["pending"] is True
    assert out["action_id"]
    assert out["preview"]["original_path"] == "/docs/a.md"
    assert out["preview"]["kind"] == "file"
    assert out["preview"]["store"] == "vault"
    assert out["preview"]["file_count"] == 1
    assert out["preview"]["deleted_by"] == "carl"
    assert out["preview"]["warning"] == "Detta tar bort objektet permanent"
    assert {"deleted_at", "purge_after"} <= set(out["preview"])
    assert rig.in_trash(tid)
    assert rig.row(tid)["status"] == "active"
    action = rig.queue.get(out["action_id"])
    assert (action["tool"], action["args"], action["project"], action["status"]) == ("trash_purge", {"trash_id": tid}, "p", "pending")
    assert action["memaix_user"] == "alice"
    created = datetime.fromisoformat(action["created_at"])
    assert timedelta(hours=23, minutes=59) < datetime.fromisoformat(action["expires_at"]) - created <= timedelta(hours=24, seconds=5)


def test_preview_has_the_identity_and_the_warning_but_never_content(rig):
    tid = rig.vault_entry(data=MARK)
    out = rig.ask(tid)
    text = rig.queue.get(out["action_id"])["preview"]
    assert "/docs/a.md" in text
    assert "Detta tar bort objektet permanent" in text
    assert "carl" in text
    assert MARK not in text
    assert MARK not in json.dumps(out)
    assert nt.is_protected("x") is False  # (smoke: module imported)


def test_nextcloud_entry_preview_and_request(rig):
    tid = rig.nc_entry("docs/b.md")
    out = rig.ask(tid)
    assert out["preview"]["store"] == "nextcloud"
    assert out["preview"]["original_path"] == "/docs/b.md"
    assert [c for c in rig.nc.calls if c[0] == "DELETE" and "/ocs/" not in c[1]] == []


def test_day_13_is_refused_and_day_14_is_accepted(rig):
    tid = rig.vault_entry(age_days=0)
    rig.set_row(tid, deleted_at=trash_store._iso(UTC_NOW() - DAY * 14 + timedelta(minutes=2)))
    rig.set_row(tid, purge_after=trash_store._iso(UTC_NOW() + timedelta(minutes=2)))
    with pytest.raises(ValueError, match=r"too early: this entry can be purged from 20\d\d-\d\d-\d\dT\d\d:\d\d:\d\dZ at the earliest"):
        rig.ask(tid)
    assert rig.queue.list(["p"]) == []
    rig.age(tid, 14.0001)
    assert rig.ask(tid)["pending"] is True


def test_the_boundary_with_an_injected_clock(rig):
    """Exactly at purge_after the purge is allowed; one second before it is not. No sleep, the clock is injected."""
    tid = rig.vault_entry(age_days=0)
    deleted = datetime.strptime(rig.row(tid)["deleted_at"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    ask = lambda now: tp.request_purge(rig.acl, "alice", "p", tid, _trash=rig.trash, _outbox=rig.queue, _now_fn=lambda: now)  # noqa: E731
    with pytest.raises(ValueError, match="too early"):
        ask(deleted + 14 * DAY - timedelta(seconds=1))
    assert ask(deleted + 14 * DAY)["pending"] is True
    assert ask(deleted + 400 * DAY)["pending"] is True


def test_a_shortened_purge_after_in_the_database_does_not_shorten_the_wait(rig):
    tid = rig.vault_entry(age_days=3)
    rig.set_row(tid, purge_after=trash_store._iso(UTC_NOW() - DAY))
    with pytest.raises(ValueError, match="too early"):
        rig.ask(tid)
    approve_clock = UTC_NOW()
    with pytest.raises(ValueError, match="too early"):  # the core re-checks it too
        tp.purge_trash_entry(rig.trash, "p", tid, purged_by="alice", vault_root=lambda: rig.vault, nc_files=lambda: rig.ad, now=approve_clock)
    assert rig.in_trash(tid)


def test_the_client_has_no_way_to_set_the_clock_or_confirm():
    params = inspect.signature(server.trash_purge).parameters
    assert list(params) == ["project", "trash_id"]
    assert "_confirmed" not in inspect.signature(tp.request_purge).parameters
    assert "_confirmed" not in inspect.signature(server.trash_list).parameters


@pytest.mark.parametrize("user", ["carl", "rae", "nobody", "qowner"])
def test_only_an_owner_may_ask_for_a_purge(rig, user):
    tid = rig.vault_entry(user="carl")  # carl deleted it himself, and still may not purge it
    with pytest.raises(AccessDenied):
        rig.ask(tid, user=user)
    assert rig.queue.list(["p"]) == []
    assert rig.in_trash(tid)


def test_an_admin_counts_as_owner(rig):
    tid = rig.vault_entry()
    assert rig.ask(tid, user="root")["pending"] is True


def test_another_projects_id_is_answered_exactly_like_an_unknown_one(rig):
    tid = rig.vault_entry(project="q", user="alice")
    with pytest.raises(ValueError) as other:
        rig.ask(tid, project="p")
    with pytest.raises(ValueError) as unknown:
        rig.ask("0" * 16, project="p")
    assert str(other.value) == str(unknown.value) == "no such trash entry"
    assert rig.queue.list(["p", "q"]) == []


@pytest.mark.parametrize("bad", ["", "x", "../x", "0123456789ABCDEF", "0123456789abcde", "0123456789abcdef0", None, 7, ["a"], "0123456789abcdef\n"])
def test_a_malformed_id_is_refused_like_an_unknown_one(rig, bad):
    with pytest.raises(ValueError, match="no such trash entry"):
        tp.request_purge(rig.acl, "alice", "p", bad, _trash=rig.trash, _outbox=rig.queue)


@pytest.mark.parametrize("status", ["restored", "restoring", "purged", "purging", "pending", "weird"])
def test_a_request_is_refused_for_statuses_that_are_not_purgeable(rig, status):
    tid = rig.vault_entry()
    rig.set_row(tid, status=status, claim_at=trash_store._iso(UTC_NOW()), deleted_at=trash_store._iso(UTC_NOW() - 15 * DAY))
    if status == "pending":
        rig.set_row(tid, deleted_at=trash_store._iso(UTC_NOW() - timedelta(seconds=30)))  # a fresh pending (the delete is under way)
    with pytest.raises(ValueError, match="no such trash entry|too early"):
        rig.ask(tid)
    assert rig.queue.list(["p"]) == []


@pytest.mark.parametrize("status", ["active", "pending", "purge_incomplete"])
def test_a_request_is_accepted_for_active_pending_stale_and_incomplete_entries(rig, status):
    tid = rig.vault_entry()
    rig.set_row(tid, status=status)
    assert rig.ask(tid)["pending"] is True


def test_a_second_request_returns_the_waiting_action(rig):
    tid = rig.vault_entry()
    first = rig.ask(tid)
    second = rig.ask(tid)
    assert first["action_id"] == second["action_id"]
    assert len(rig.queue.list(["p"], "pending")) == 1


def test_an_expired_waiting_request_is_not_reused(rig):
    tid = rig.vault_entry()
    first = rig.ask(tid)
    with sqlite3.connect(rig.queue._path) as conn:
        conn.execute("UPDATE pending_actions SET expires_at=?", ((datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat(),))
    second = rig.ask(tid)
    assert second["action_id"] != first["action_id"]


def test_a_request_queues_even_when_the_project_outbox_is_auto(rig):
    rig.projects["p"]["outbox"] = "auto"
    tid = rig.vault_entry()
    out = rig.ask(tid)
    assert out["pending"] is True
    assert rig.in_trash(tid)


def test_the_request_is_rate_limited_and_audited(rig, monkeypatch):
    calls = []
    monkeypatch.setattr(server, "_rl", lambda user, project: calls.append((user, project)))
    tid = rig.vault_entry()
    rig.ask(tid)
    assert calls == [("alice", "p")]
    row = audit_rows(rig, "trash_purge")[0]
    assert (row["user"], row["project"], row["ok"], row["detail"]) == ("alice", "p", 1, "")
    with pytest.raises(AccessDenied):
        rig.ask(tid, user="rae")
    assert audit_rows(rig, "trash_purge")[0]["ok"] == 0


def test_a_refused_request_audits_fixed_text_without_content(rig):
    tid = rig.vault_entry(rel=f"{MARK}.md", age_days=1)
    with pytest.raises(ValueError):
        rig.ask(tid)
    detail = audit_rows(rig, "trash_purge")[0]["detail"]
    assert detail.startswith("too early")
    assert MARK not in detail
    assert str(rig.tmp) not in detail


# =================================================================== human-only approval

def test_approval_over_mcp_is_refused_and_the_action_stays_pending(rig):
    tid = rig.vault_entry()
    action = rig.ask(tid)["action_id"]
    with pytest.raises(PermissionError, match="approval_web_only"):
        server.outbox_approve(action, ctx=None)
    assert rig.queue.get(action)["status"] == "pending"
    assert rig.in_trash(tid)
    assert rig.row(tid)["status"] == "active"
    refused = [r for r in audit_rows(rig, "outbox_approve") if not r["ok"]]
    assert refused
    assert "approval_web_only" in refused[0]["detail"]


def test_the_approval_path_used_by_elicitation_is_closed_too(rig):
    tid = rig.vault_entry()
    action = rig.ask(tid)["action_id"]
    with pytest.raises(PermissionError, match="approval_web_only"):
        server._approve_action("alice", action)
    assert rig.in_trash(tid)
    assert rig.queue.get(action)["status"] == "pending"


def test_elicitation_never_shows_a_dialog_for_a_purge(rig, monkeypatch):
    monkeypatch.setattr(server.config, "load", lambda: {"memaix": {"outbox": {"elicit_approval": True}}})
    tid = rig.vault_entry()
    result = rig.ask(tid)
    asked = []

    class Session:
        def check_client_capability(self, cap):
            return True

    class Ctx:
        session = Session()

        def elicit(self, message, schema):  # not async: it must never be reached, and there is nothing to await
            asked.append(message)
            raise AssertionError("an approval dialog was shown for a purge")

    out = asyncio.run(server._maybe_elicit_approval(Ctx(), "alice", result))
    assert out == result
    assert asked == []
    assert rig.queue.get(result["action_id"])["status"] == "pending"
    assert rig.in_trash(tid)


def test_the_trash_purge_tool_does_not_go_through_elicitation():
    assert "_maybe_elicit_approval" not in inspect.getsource(server.trash_purge)
    assert server._WEB_ONLY_TOOLS >= {"email_send", "email_forward", "email_reply", "trash_purge"}
    assert tp.TOOL in server._WEB_ONLY_TOOLS


def test_the_model_that_asked_cannot_approve_its_own_request(rig):
    """Queue and approve in the same MCP session (same user, same token): refused, nothing deleted."""
    tid = rig.vault_entry()
    out = rig.ask(tid)
    with pytest.raises(PermissionError):
        server.outbox_approve(out["action_id"], ctx=None)
    assert rig.in_trash(tid)


def test_reject_over_mcp_still_works_and_deletes_nothing(rig):
    tid = rig.vault_entry()
    action = rig.ask(tid)["action_id"]
    assert server.outbox_reject(action, "nej")["status"] == "rejected"
    assert rig.queue.get(action)["status"] == "rejected"
    assert rig.in_trash(tid)
    assert rig.approve(action).status_code == 409


def test_web_approval_by_an_owner_purges_the_vault_entry(rig):
    keep = rig.vault_entry("keep/other.md", age_days=15)
    tid = rig.vault_dir_entry()
    action, resp = rig.request_and_approve(tid)
    assert resp.status_code == 200
    assert resp.json()["ok"] is True
    assert resp.json()["result"] == {"purged": True, "trash_id": tid, "store": "vault", "kind": "dir", "file_count": 2}
    assert not rig.in_trash(tid)
    assert rig.in_trash(keep)
    row = rig.row(tid)
    assert row["status"] == "purged"
    assert row["purged_by"] == "alice"
    assert row["purged_at"]
    assert row["original_path"] == "/d"
    assert rig.queue.get(action)["status"] == "executed"
    assert (rig.vault / ".trash").is_dir()
    executed = audit_rows(rig, "outbox_execute:trash_purge")
    assert executed
    assert executed[0]["ok"] == 1
    assert executed[0]["project"] == "p"


def test_purged_by_is_the_approver_not_the_requester(rig):
    tid = rig.vault_entry()
    action = rig.ask(tid, user="alice")["action_id"]
    assert rig.approve(action, user="olga").status_code == 200
    row = rig.row(tid)
    assert row["purged_by"] == "olga"
    assert rig.queue.get(action)["memaix_user"] == "alice"


def test_web_approval_by_an_admin_is_allowed(rig):
    tid = rig.vault_entry()
    _action, resp = rig.request_and_approve(tid, approver="root")
    assert resp.status_code == 200
    assert rig.row(tid)["purged_by"] == "root"


@pytest.mark.parametrize("approver", ["carl", "rae", "qowner", "nobody"])
def test_web_approval_by_anyone_but_an_owner_is_refused(rig, approver):
    tid = rig.vault_entry()
    action = rig.ask(tid)["action_id"]
    assert rig.approve(action, approver).status_code == 403
    assert rig.in_trash(tid)
    assert rig.queue.get(action)["status"] == "pending"
    assert rig.row(tid)["status"] == "active"


def test_a_double_approval_deletes_once(rig):
    tid = rig.nc_entry()
    action = rig.ask(tid)["action_id"]
    first, second = rig.approve(action), rig.approve(action)
    assert (first.status_code, second.status_code) == (200, 409)
    assert len([c for c in rig.nc.calls if c[0] == "DELETE" and "/ocs/" not in c[1]]) == 1


def test_the_board_api_is_the_other_human_path_and_needs_an_owner_cookie_too(rig, monkeypatch):
    """board/routes.py api_outbox_decide is cookie-authenticated like the web API (a signed board cookie, never an
    MCP token), so it is a human path: an owner may approve there, anyone else gets 403."""
    from memaix_gateway.board import routes as board

    monkeypatch.setattr(board, "_acl", lambda: rig.acl)
    monkeypatch.setattr(board, "_outbox", lambda: rig.queue)
    monkeypatch.setattr(board, "_audit", lambda: rig.audit)
    who = {"name": "carl"}
    monkeypatch.setattr(board, "_require_user", lambda request: who["name"])
    client = TestClient(Starlette(routes=[r for r in board.board_routes if "outbox" in r.path]))
    tid = rig.vault_entry()
    action = rig.ask(tid)["action_id"]
    assert client.post(f"/board/api/outbox/{action}", json={"decision": "approve"}).status_code == 403
    assert rig.in_trash(tid)
    who["name"] = "olga"
    resp = client.post(f"/board/api/outbox/{action}", json={"decision": "approve"})
    assert resp.status_code == 200
    assert resp.json()["ok"] is True
    assert rig.row(tid)["purged_by"] == "olga"
    assert not rig.in_trash(tid)


def test_the_web_session_is_a_signed_cookie_never_a_bearer_token():
    """The foundation of "human only": web/routes.py _require_user reads the signed board cookie, so an MCP
    bearer token cannot reach /app/api/outbox/{id}/approve."""
    import inspect as _inspect

    from memaix_gateway.board import routes as board

    source = _inspect.getsource(board._check_cookie)
    assert "cookie" in source.lower()
    assert "authorization" not in source.lower()
    assert "bearer" not in source.lower()
    assert "_check_cookie" in _inspect.getsource(web_routes_mod._require_user)


def test_web_reject_never_deletes(rig):
    tid = rig.vault_entry()
    action = rig.ask(tid)["action_id"]
    rig.web_user["name"] = "alice"
    assert rig.client.post(f"/app/api/outbox/{action}/reject", json={"reason": "nej"}).json()["status"] == "rejected"
    assert rig.in_trash(tid)
    assert rig.row(tid)["status"] == "active"


def test_the_web_list_shows_the_purge_preview_to_an_owner_only(rig):
    tid = rig.vault_entry()
    action = rig.ask(tid)["action_id"]
    rig.web_user["name"] = "olga"
    listed = rig.client.get("/app/api/outbox").json()
    assert [a["id"] for a in listed] == [action]
    assert listed[0]["tool"] == "trash_purge"
    assert "Detta tar bort objektet permanent" in listed[0]["preview"]
    assert "/docs/a.md" in listed[0]["preview"]
    assert MARK not in json.dumps(listed)
    for name in ("carl", "rae"):
        rig.web_user["name"] = name
        assert rig.client.get("/app/api/outbox").json() == []
        assert rig.client.get(f"/app/api/outbox/{action}").status_code == 403


def test_the_outbox_page_renders_the_preview_as_text_not_html():
    from pathlib import Path

    js = (Path(server.__file__).parent / "web/static/outbox.js").read_text()
    assert "pre.textContent = action.preview" in js
    assert "prev.textContent = action.preview" in js
    assert "innerHTML" not in js


# =================================================================== re-validation at approval

def test_an_unapproved_request_expires_after_24_hours(rig):
    tid = rig.vault_entry()
    action = rig.ask(tid)["action_id"]
    with sqlite3.connect(rig.queue._path) as conn:
        conn.execute("UPDATE pending_actions SET expires_at=?", ((datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat(),))
    resp = rig.approve(action)
    assert resp.json()["ok"] is False
    assert "expired" in resp.json()["result"]["error"]
    assert rig.in_trash(tid)
    assert rig.row(tid)["status"] == "active"
    assert rig.queue.get(action)["status"] == "failed"


@pytest.mark.parametrize("expires", [None, "", "not a date", "2026-01-01T00:00:00"])
def test_a_missing_or_odd_expiry_fails_closed(rig, expires):
    tid = rig.vault_entry()
    with pytest.raises(ValueError, match="expired or is not valid"):
        tp.execute_trash_purge(
            rig.acl, "p", tid, approved_by="alice", expires_at=expires, trash=rig.trash, vault_root=lambda: rig.vault, nc_files=lambda: rig.ad,
        )
    assert rig.in_trash(tid)


@pytest.mark.parametrize("approver", [None, "", 5, "carl", "nobody"])
def test_the_executor_needs_a_real_owner_approver(rig, approver):
    tid = rig.vault_entry()
    future = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
    with pytest.raises(ValueError, match="only a project owner|expired or is not valid"):
        tp.execute_trash_purge(
            rig.acl, "p", tid, approved_by=approver, expires_at=future, trash=rig.trash, vault_root=lambda: rig.vault, nc_files=lambda: rig.ad,
        )
    assert rig.in_trash(tid)
    assert rig.row(tid)["status"] == "active"


def test_the_server_executor_refuses_to_run_unconfirmed():
    with pytest.raises(PermissionError, match="approved outbox action"):
        server._execute_trash_purge(None, "alice", "p", "0" * 16)
    with pytest.raises(PermissionError):
        server._execute_trash_purge(None, "alice", "p", "0" * 16, _confirmed=1)


def test_execute_pending_passes_the_approver_and_the_expiry():
    from memaix_gateway.outbox.execute import execute_pending

    seen = {}
    action = {
        "tool": "trash_purge", "memaix_user": "asker", "project": "p", "args": {"trash_id": "a" * 16},
        "decided_by": "approver", "expires_at": "2099-01-01T00:00:00+00:00",
        "created_at": "2098-12-31T00:00:00+00:00",
    }

    def fake(acl, user, project, trash_id, **kw):
        seen.update(user=user, kw=kw)
        return {"ok": True}

    assert execute_pending(None, action, tools={"trash_purge": fake}) == {"ok": True}
    assert seen == {
        "user": "asker",
        "kw": {"_approved_by": "approver", "_expires_at": "2099-01-01T00:00:00+00:00", "_created_at": "2098-12-31T00:00:00+00:00", "_confirmed": True},
    }
    other = {**action, "tool": "email_send"}
    seen.clear()
    execute_pending(None, other, tools={"email_send": fake})
    assert seen["kw"] == {"_confirmed": True}  # other tools are called exactly as before


def test_state_changes_between_request_and_approval_are_caught(rig):
    tid = rig.vault_entry()
    action = rig.ask(tid)["action_id"]
    vt.trash_restore(rig.acl, "alice", "p", tid, None, _trash=rig.trash, _nc_files=lambda: pytest.fail("nc"))
    resp = rig.approve(action)
    assert resp.json()["ok"] is False
    assert resp.json()["result"]["error"] == "no such trash entry"
    assert (rig.vault / "docs/a.md").read_text() == MARK  # restored and untouched


def test_the_age_is_checked_again_at_approval(rig):
    tid = rig.vault_entry()
    action = rig.ask(tid)["action_id"]
    rig.set_row(tid, deleted_at=trash_store._iso(UTC_NOW()), purge_after=trash_store._iso(UTC_NOW()))
    resp = rig.approve(action)
    assert resp.json()["ok"] is False
    assert "too early" in resp.json()["result"]["error"]
    assert rig.in_trash(tid)
    assert rig.row(tid)["status"] == "active"


GOOD_STAMP = "20260101T120000Z"


@pytest.mark.parametrize(
    "mutate",
    [
        lambda r: {"trash_path": ".trash"},
        lambda r: {"trash_path": ".trash/"},
        lambda r: {"trash_path": ""},
        lambda r: {"trash_path": "docs/a.md"},
        lambda r: {"trash_path": "../" + r["trash_path"]},
        lambda r: {"trash_path": "/" + r["trash_path"]},
        lambda r: {"trash_path": r["trash_path"].replace(".trash", ".trash/..")},
        lambda r: {"trash_path": ".trash/../../etc/x"},
        lambda r: {"trash_path": r["trash_path"].replace(".trash", ".TRASH")},
        lambda r: {"trash_path": ".trash/" + r["trash_path"].split("/")[1]},  # no original path below the entry
        lambda r: {"trash_path": ".trash/" + GOOD_STAMP + "-" + "f" * 16 + "/docs/a.md"},  # another id
        lambda r: {"trash_path": ".trash/" + GOOD_STAMP + "-" + r["id"].upper() + "/docs/a.md"},
        lambda r: {"trash_path": ".trash/20269999T999999Z-" + r["id"] + "/docs/a.md"},  # not a date
        lambda r: {"trash_path": ".trash/" + GOOD_STAMP + "-" + r["id"] + "/docs/other.md"},  # tail differs from original_path
        lambda r: {"trash_path": r["trash_path"] + "\n"},
        lambda r: {"trash_path": ".trash/" + GOOD_STAMP + "-" + r["id"] + "/../../x"},
        lambda r: {"trash_path": ".trash/.trash/" + GOOD_STAMP + "-" + r["id"] + "/docs/a.md"},
        lambda r: {"original_path": "/docs/other.md"},
        lambda r: {"original_path": "docs/a.md"},
        lambda r: {"store": "elsewhere"},
        lambda r: {"store": "VAULT"},
        lambda r: {"store": ""},
    ],
)
@pytest.mark.parametrize("store", ["vault", "nextcloud"])
def test_a_manipulated_record_is_refused_before_anything_is_deleted(rig, mutate, store):
    tid = rig.vault_entry() if store == "vault" else rig.nc_entry()
    sibling = rig.vault_entry("other.md") if store == "vault" else None
    before_files, before_nc = rig.vault_files(), dict(rig.nc.files)
    action = rig.ask(tid)["action_id"]
    rig.set_row(tid, **mutate(rig.row(tid)))
    resp = rig.approve(action)
    assert resp.json()["ok"] is False
    assert resp.json()["result"]["error"] in ("the trash record is inconsistent; nothing was deleted", "no such trash entry")
    assert rig.vault_files() == before_files
    assert rig.nc.files == before_nc
    assert rig.row(tid)["status"] == "active"
    assert not [c for c in rig.nc.calls if c[0] == "DELETE" and "/ocs/" not in c[1]]
    assert sibling is None or rig.in_trash(sibling)


# =================================================================== the deletion: vault

def test_purge_removes_only_the_entry_folder_and_keeps_the_row(rig):
    a = rig.vault_entry("a.md")
    b = rig.vault_entry("b.md")
    (rig.vault / "live.md").write_text("live")
    out = tp.purge_trash_entry(rig.trash, "p", a, purged_by="alice", vault_root=lambda: rig.vault, nc_files=lambda: pytest.fail("nc"))
    assert out == {"purged": True, "trash_id": a, "store": "vault", "kind": "file", "file_count": 1}
    assert not rig.in_trash(a)
    assert rig.in_trash(b)
    assert (rig.vault / "live.md").read_text() == "live"
    assert (rig.vault / ".trash").is_dir()
    assert rig.row(a)["status"] == "purged"
    assert rig.row(b)["status"] == "active"


def test_symlinks_inside_a_trashed_folder_are_removed_and_their_targets_survive(rig):
    outside = rig.tmp / "outside"
    outside.mkdir()
    (outside / "precious.md").write_text("precious")
    state = rig.vault / "memory"
    state.mkdir()
    (state / "m.md").write_text("state")
    tid = rig.vault_dir_entry()
    unique = rig.vault / ".trash" / rig.unique_dir(tid) / "d"
    os.symlink(outside, unique / "to-outside")
    os.symlink(state, unique / "to-state")
    os.symlink(rig.vault / ".trash", unique / "to-trash")
    _action, resp = rig.request_and_approve(tid)
    assert resp.json()["ok"] is True
    assert not rig.in_trash(tid)
    assert (outside / "precious.md").read_text() == "precious"
    assert (state / "m.md").read_text() == "state"
    assert (rig.vault / ".trash").is_dir()


def test_an_entry_folder_that_became_a_symlink_is_refused(rig):
    outside = rig.tmp / "outside"
    outside.mkdir()
    (outside / "precious.md").write_text("precious")
    tid = rig.vault_entry()
    entry = rig.vault / ".trash" / rig.unique_dir(tid)
    moved = rig.tmp / "moved"
    entry.rename(moved)
    os.symlink(outside, entry)
    action = rig.ask(tid)["action_id"]
    resp = rig.approve(action)
    assert resp.json()["ok"] is False
    assert "symbolic link" in resp.json()["result"]["error"]
    assert (outside / "precious.md").read_text() == "precious"
    assert os.path.islink(entry)
    assert rig.row(tid)["status"] == "active"  # nothing was deleted: back to active, not "incomplete"


def test_a_folder_over_the_cap_is_too_large_and_nothing_is_deleted(rig, monkeypatch):
    tid = rig.vault_dir_entry(files=[f"d/f{i}.md" for i in range(6)])
    monkeypatch.setattr(vp, "MAX_ENTRIES", 5)
    action = rig.ask(tid)["action_id"]
    resp = rig.approve(action)
    assert resp.json()["ok"] is False
    assert resp.json()["result"]["error"].startswith("too_large")
    assert len([p for p in rig.vault_files() if p.startswith(".trash/")]) == 6
    assert rig.row(tid)["status"] == "active"


def test_a_failure_half_way_makes_the_entry_incomplete_and_unrestorable_and_a_new_purge_finishes_it(rig, monkeypatch):
    tid = rig.vault_dir_entry(files=[f"d/f{i}.md" for i in range(4)])
    real = os.unlink
    count = {"n": 0}

    def flaky(name, *, dir_fd=None):
        count["n"] += 1
        if count["n"] == 3:
            raise PermissionError(13, "denied", f"/srv/{MARK}/{name}")
        return real(name, dir_fd=dir_fd)

    monkeypatch.setattr(os, "unlink", flaky)
    action = rig.ask(tid)["action_id"]
    resp = rig.approve(action)
    error = resp.json()["result"]["error"]
    assert resp.json()["ok"] is False
    assert "half way" in error
    assert MARK not in error
    assert str(rig.tmp) not in error
    assert rig.row(tid)["status"] == "purge_incomplete"
    left = [p for p in rig.vault_files() if p.startswith(".trash/")]
    assert 0 < len(left) < 4
    # visible to the owner (with the flag), hidden from a collaborator; restore is refused
    shown = nt.trash_list(rig.acl, "alice", "p", _trash=rig.trash)
    assert [(r["trash_id"], r["status"], r["purge_eligible"]) for r in shown] == [(tid, "purge_incomplete", True)]
    assert nt.trash_list(rig.acl, "carl", "p", _trash=rig.trash) == []
    with pytest.raises(ValueError, match="no such trash entry"):
        vt.trash_restore(rig.acl, "alice", "p", tid, None, _trash=rig.trash, _nc_files=lambda: pytest.fail("nc"))
    assert not (rig.vault / "d").exists()
    # a new purge request is allowed and completes it
    monkeypatch.setattr(os, "unlink", real)
    _again, resp = rig.request_and_approve(tid)
    assert resp.json()["ok"] is True
    assert rig.row(tid)["status"] == "purged"
    assert not rig.in_trash(tid)


def test_a_crashed_purge_is_purgeable_again_after_five_minutes_but_never_restorable(rig):
    tid = rig.vault_entry()
    claimed = rig.trash.claim_purge("p", tid, UTC_NOW())  # the process died right after the claim
    assert claimed is not None
    assert rig.row(tid)["status"] == "purging"
    with pytest.raises(ValueError, match="no such trash entry"):  # a fresh claim: someone may be deleting right now
        rig.ask(tid)
    for age in (0, 400):
        rig.set_row(tid, claim_at=trash_store._iso(UTC_NOW() - timedelta(seconds=age)))
        with pytest.raises(ValueError, match="no such trash entry"):
            vt.trash_restore(rig.acl, "alice", "p", tid, None, _trash=rig.trash, _nc_files=lambda: pytest.fail("nc"))
    assert [r["status"] for r in nt.trash_list(rig.acl, "alice", "p", _trash=rig.trash)] == ["purge_incomplete"]
    _action, resp = rig.request_and_approve(tid)
    assert resp.json()["ok"] is True
    assert rig.row(tid)["status"] == "purged"


def test_an_interrupt_during_the_deletion_leaves_the_entry_incomplete(rig, monkeypatch):
    tid = rig.vault_entry()

    def interrupted(root, unique):
        raise KeyboardInterrupt

    monkeypatch.setattr(vp, "purge_entry", interrupted)
    with pytest.raises(KeyboardInterrupt):
        tp.purge_trash_entry(rig.trash, "p", tid, purged_by="alice", vault_root=lambda: rig.vault, nc_files=lambda: None)
    assert rig.row(tid)["status"] == "purge_incomplete"


def test_an_unexpected_error_is_logged_and_the_client_gets_fixed_text(rig, monkeypatch, caplog):
    tid = rig.vault_entry()

    def bug(root, unique):
        raise RuntimeError(f"/srv/{MARK}/secret")

    monkeypatch.setattr(vp, "purge_entry", bug)
    with pytest.raises(ValueError) as raised:
        tp.purge_trash_entry(rig.trash, "p", tid, purged_by="alice", vault_root=lambda: rig.vault, nc_files=lambda: None)
    assert MARK not in str(raised.value)
    assert "half way" in str(raised.value)
    assert rig.row(tid)["status"] == "purge_incomplete"


def test_a_missing_vault_is_nothing_deleted_and_active_again(rig):
    tid = rig.vault_entry()
    with pytest.raises(ValueError, match="the vault is not available"):
        tp.purge_trash_entry(rig.trash, "p", tid, purged_by="alice", vault_root=lambda: rig.tmp / "gone", nc_files=lambda: None)
    assert rig.row(tid)["status"] == "active"
    assert rig.in_trash(tid)


def test_an_entry_that_is_already_gone_is_recorded_as_purged_when_our_own_purge_had_begun(rig):
    tid = rig.vault_entry()
    rig.set_row(tid, status="purge_incomplete")  # "gone" completes a purge only after a purge of ours was begun
    os.unlink(rig.vault / ".trash" / rig.unique_dir(tid) / "docs" / "a.md")
    os.rmdir(rig.vault / ".trash" / rig.unique_dir(tid) / "docs")
    os.rmdir(rig.vault / ".trash" / rig.unique_dir(tid))
    tp.purge_trash_entry(rig.trash, "p", tid, purged_by="alice", vault_root=lambda: rig.vault, nc_files=lambda: None)
    assert rig.row(tid)["status"] == "purged"


def test_a_pending_entry_whose_object_never_arrived_is_not_recorded_as_purged(rig):
    tid = rig.vault_entry()
    rig.set_row(tid, status="pending")
    entry = rig.vault / ".trash" / rig.unique_dir(tid)
    (entry / "docs" / "a.md").unlink()
    (entry / "docs").rmdir()
    entry.rmdir()
    with pytest.raises(ValueError, match="nothing was deleted"):
        tp.purge_trash_entry(rig.trash, "p", tid, purged_by="alice", vault_root=lambda: rig.vault, nc_files=lambda: None)
    assert rig.row(tid)["status"] == "pending"
    assert rig.row(tid)["status"] == "pending"


# =================================================================== races

def test_restore_during_a_purge_is_refused_and_a_purge_during_a_restore_too(rig, monkeypatch):
    tid = rig.vault_entry()
    real = vp.purge_entry
    seen = {}

    def purge_while_restoring(root, unique):
        try:
            vt.trash_restore(rig.acl, "alice", "p", tid, None, _trash=rig.trash, _nc_files=lambda: None)
        except ValueError as exc:
            seen["restore"] = str(exc)
        return real(root, unique)

    monkeypatch.setattr(vp, "purge_entry", purge_while_restoring)
    tp.purge_trash_entry(rig.trash, "p", tid, purged_by="alice", vault_root=lambda: rig.vault, nc_files=lambda: None)
    assert seen["restore"] == "no such trash entry"
    assert not (rig.vault / "docs/a.md").exists()
    other = rig.vault_entry("b.md")
    assert rig.trash.claim_restore("p", other)  # a restore holds the entry
    with pytest.raises(ValueError, match="no such trash entry"):
        tp.purge_trash_entry(rig.trash, "p", other, purged_by="alice", vault_root=lambda: rig.vault, nc_files=lambda: None)
    assert rig.in_trash(other)


def test_two_purges_at_once_delete_once(rig, monkeypatch):
    tid = rig.vault_entry()
    real = vp.purge_entry
    calls = []
    gate = threading.Event()

    def slow(root, unique):
        calls.append(unique)
        gate.wait(timeout=5)
        return real(root, unique)

    monkeypatch.setattr(vp, "purge_entry", slow)
    results = []

    def run():
        try:
            results.append(tp.purge_trash_entry(rig.trash, "p", tid, purged_by="alice", vault_root=lambda: rig.vault, nc_files=lambda: None))
        except ValueError as exc:
            results.append(str(exc))

    threads = [threading.Thread(target=run) for _ in range(2)]
    threads[0].start()
    deadline = time.monotonic() + 5
    while not calls and time.monotonic() < deadline:
        time.sleep(0.005)
    assert calls, "the first purge never started"
    threads[1].start()
    threads[1].join(timeout=5)
    gate.set()
    threads[0].join(timeout=5)
    assert len(calls) == 1
    assert sorted(map(str, results), key=len)[0].startswith("the entry is being processed") or "no such trash entry" in str(results)
    assert sum(isinstance(r, dict) for r in results) == 1
    assert rig.row(tid)["status"] == "purged"


# =================================================================== the deletion: Nextcloud

def delete_calls(rig):
    return [c for c in rig.nc.calls if c[0] == "DELETE" and "/ocs/" not in c[1]]


def test_nextcloud_purge_sends_one_delete_on_the_entry_folder_only(rig):
    tid = rig.nc_entry("docs/a.md")
    other = rig.nc_entry("docs/b.md")
    tp.purge_trash_entry(rig.trash, "p", tid, purged_by="alice", vault_root=lambda: pytest.fail("vault"), nc_files=lambda: rig.ad)
    assert [c[1] for c in delete_calls(rig)] == [BASE + ".trash/" + rig.unique_dir(tid)]
    assert rig.row(tid)["status"] == "purged"
    assert rig.row(other)["status"] == "active"
    assert any(k.startswith(".trash/" + rig.unique_dir(other)) for k in rig.nc.files)
    assert rig.nc.files["keep/live.md"] == b"live"


def test_nextcloud_purge_through_the_web_approval(rig):
    tid = rig.nc_entry("docs/z.md", kind="dir")
    _action, resp = rig.request_and_approve(tid)
    assert resp.json()["ok"] is True
    assert resp.json()["result"]["store"] == "nextcloud"
    assert not any(k.startswith(".trash/" + rig.unique_dir(tid)) for k in rig.nc.files)
    assert rig.row(tid)["purged_by"] == "alice"


@pytest.mark.parametrize(
    ("kind", "status", "expect"),
    [("file", 500, "active"), ("file", 403, "active"), ("dir", 500, "purge_incomplete"), ("dir", 423, "purge_incomplete")],
)
def test_a_refused_nextcloud_delete(rig, kind, status, expect):
    tid = rig.nc_entry(kind=kind)
    rig.nc.delete_status = status
    with pytest.raises(ValueError) as raised:
        tp.purge_trash_entry(rig.trash, "p", tid, purged_by="alice", vault_root=lambda: None, nc_files=lambda: rig.ad)
    assert rig.row(tid)["status"] == expect
    assert "http" not in str(raised.value).lower()
    assert "remote.php" not in str(raised.value)
    assert "500" not in str(raised.value)


def test_a_nextcloud_timeout_is_incomplete_unless_the_content_turns_out_to_be_gone(rig):
    tid = rig.nc_entry()
    rig.nc.delete_raises = TimeoutError("timed out https://h/remote.php/dav/files/u/.trash/x")
    with pytest.raises(ValueError, match="half way"):
        tp.purge_trash_entry(rig.trash, "p", tid, purged_by="alice", vault_root=lambda: None, nc_files=lambda: rig.ad)
    assert rig.row(tid)["status"] == "purge_incomplete"
    rig.nc.delete_raises = None
    original = rig.nc.request

    def delete_lands_then_times_out(method, url, **kw):
        if method == "DELETE" and "/ocs/" not in url:
            original(method, url, **kw)
            raise TimeoutError("timed out")
        return original(method, url, **kw)

    rig.nc.request = delete_lands_then_times_out
    tp.purge_trash_entry(rig.trash, "p", tid, purged_by="alice", vault_root=lambda: None, nc_files=lambda: rig.ad)
    assert rig.row(tid)["status"] == "purged"


def test_a_nextcloud_backend_that_cannot_be_built_leaves_the_entry_active(rig):
    tid = rig.nc_entry()

    def broken():
        raise RuntimeError("no account https://h/remote.php/dav secret")

    with pytest.raises(ValueError) as raised:
        tp.purge_trash_entry(rig.trash, "p", tid, purged_by="alice", vault_root=lambda: None, nc_files=broken)
    assert str(raised.value) == "the purge failed; nothing was deleted"
    assert rig.row(tid)["status"] == "active"
    with pytest.raises(ValueError, match="cannot purge"):
        tp.purge_trash_entry(rig.trash, "p", tid, purged_by="alice", vault_root=lambda: None, nc_files=lambda: object())
    assert rig.row(tid)["status"] == "active"


def test_a_nextcloud_entry_that_is_already_gone_is_purged_after_our_own_purge_but_a_pending_one_is_kept(rig):
    tid = rig.nc_entry()
    rig.set_row(tid, status="purge_incomplete")
    pending = rig.nc_entry("docs/p.md")
    for t in (tid, pending):
        for key in [k for k in [*rig.nc.files, *rig.nc.dirs] if k.startswith(".trash/" + rig.unique_dir(t))]:
            rig.nc.files.pop(key, None)
            rig.nc.dirs.discard(key)
    rig.set_row(pending, status="pending")
    tp.purge_trash_entry(rig.trash, "p", tid, purged_by="alice", vault_root=lambda: None, nc_files=lambda: rig.ad)
    assert rig.row(tid)["status"] == "purged"
    with pytest.raises(ValueError, match="nothing was deleted"):
        tp.purge_trash_entry(rig.trash, "p", pending, purged_by="alice", vault_root=lambda: None, nc_files=lambda: rig.ad)
    assert rig.row(pending)["status"] == "pending"


# =================================================================== listing, restore, undo, audit

def test_trash_list_shows_purge_eligible_and_purge_after(rig):
    young = rig.vault_entry("y.md", age_days=3)
    old = rig.vault_entry("o.md", age_days=15)
    shown = {r["trash_id"]: r for r in nt.trash_list(rig.acl, "carl", "p", _trash=rig.trash)}
    assert shown[young]["purge_eligible"] is False
    assert shown[old]["purge_eligible"] is True
    assert shown[old]["purge_after"]
    assert "trash_path" not in shown[old]


def test_purged_entries_are_hidden_unless_the_owner_asks(rig):
    tid = rig.vault_entry()
    tp.purge_trash_entry(rig.trash, "p", tid, purged_by="alice", vault_root=lambda: rig.vault, nc_files=lambda: None)
    assert nt.trash_list(rig.acl, "alice", "p", _trash=rig.trash) == []
    shown = nt.trash_list(rig.acl, "alice", "p", include_purged=True, _trash=rig.trash)
    assert [(r["trash_id"], r["status"], r["purged_by"], r["purge_eligible"]) for r in shown] == [(tid, "purged", "alice", False)]
    with pytest.raises(AccessDenied):
        nt.trash_list(rig.acl, "carl", "p", include_purged=True, _trash=rig.trash)
    with pytest.raises(ValueError, match="include_purged must be true or false"):
        nt.trash_list(rig.acl, "alice", "p", include_purged="yes", _trash=rig.trash)


def test_a_purged_entry_cannot_be_restored_or_purged_again(rig):
    tid = rig.vault_entry()
    tp.purge_trash_entry(rig.trash, "p", tid, purged_by="alice", vault_root=lambda: rig.vault, nc_files=lambda: None)
    with pytest.raises(ValueError, match="no such trash entry"):
        vt.trash_restore(rig.acl, "alice", "p", tid, None, _trash=rig.trash, _nc_files=lambda: None)
    with pytest.raises(ValueError, match="no such trash entry"):
        rig.ask(tid)
    assert rig.row(tid) is not None  # the row is kept


def test_purge_is_not_recorded_in_the_timeline_and_cannot_be_undone(rig):
    assert "trash_purge" not in TOOL_HANDLERS
    from memaix_gateway.timeline import undo

    assert "trash_purge" not in vars(undo).get("_ROLES", {})
    assert "trash_purge" not in inspect.getsource(undo)
    recorded = []
    original = server._maybe_record_timeline

    def spy(user, project, tool, tail, kwargs, result):
        recorded.append(tool)
        return original(user, project, tool, tail, kwargs, result)

    server._maybe_record_timeline = spy
    try:
        tid = rig.vault_entry()
        _action, resp = rig.request_and_approve(tid)
    finally:
        server._maybe_record_timeline = original
    assert resp.json()["ok"] is True
    assert "trash_purge" in recorded
    rows = server._get_timeline().list(["p"], 50)
    assert [r for r in rows if "purge" in str(r.get("tool", ""))] == []
    assert not any(r.get("reversible") for r in rows if r.get("tool") == "trash_purge")


def test_nothing_leaks_into_audit_outbox_or_answers(rig, monkeypatch, caplog):
    caplog.set_level("DEBUG")
    tid = rig.vault_dir_entry(files=[f"dd/{MARK}/{MARK}-{i}.md" for i in range(3)])
    real = os.unlink
    n = {"c": 0}

    def flaky(name, *, dir_fd=None):
        n["c"] += 1
        if n["c"] == 2:
            raise OSError(5, "io", f"/srv/{MARK}")
        return real(name, dir_fd=dir_fd)

    monkeypatch.setattr(os, "unlink", flaky)
    action = rig.ask(tid)["action_id"]
    resp = rig.approve(action)
    blob = json.dumps([audit_rows(rig), rig.queue.get(action), resp.json()], default=str)
    assert MARK not in blob
    for needle in (str(rig.tmp), "/srv/", "Errno", "https://"):
        assert needle not in blob
    assert MARK not in resp.json()["result"]["error"]
    assert MARK not in json.dumps(rig.queue.get(action)["result"])
    assert MARK not in " ".join(r.getMessage() for r in caplog.records)


def test_a_redirect_on_a_folder_purge_is_nothing_deleted_not_incomplete(rig):
    tid = rig.nc_entry(kind="dir")
    rig.nc.delete_status = 307
    with pytest.raises(ValueError, match="nothing was deleted"):
        tp.purge_trash_entry(rig.trash, "p", tid, purged_by="alice", vault_root=lambda: None, nc_files=lambda: rig.ad)
    assert rig.row(tid)["status"] == "active"
    assert len([c for c in rig.nc.calls if c[0] == "DELETE" and "/ocs/" not in c[1]]) == 1


def test_undoing_the_original_delete_after_a_purge_fails(rig):
    """timeline_undo of the files_delete would call trash_restore: after a purge the entry is gone for good."""
    from memaix_gateway.timeline.inverse import TOOL_HANDLERS as handlers

    tid = rig.vault_entry()
    _summary, inverse = handlers["files_delete"]
    undo = inverse((), {}, {"deleted": True, "trash_id": tid, "original_path": "/docs/a.md"})
    assert undo == {"tool": "trash_restore", "args": {"trash_id": tid}}
    _action, resp = rig.request_and_approve(tid)
    assert resp.json()["ok"] is True
    with pytest.raises(ValueError, match="no such trash entry"):
        server._undo_trash_restore(rig.acl, "alice", "p", **undo["args"])
    assert not (rig.vault / "docs/a.md").exists()
