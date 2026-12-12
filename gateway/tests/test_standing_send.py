# SPDX-License-Identifier: AGPL-3.0-or-later
"""Standing send permission (docs/FEATURE-MAIL-DIALOG.md, "Ständigt utskickstillstånd").

memaix.mail_send_unlock.standing_users lists users who need no per-session
code for email_send / email_reply / email_forward. Every other gate stays
(owner role, allow_send, outbox/allowlist, service-client ban) and the safety
net is an audit row, an owner notification and a per-user cap.

The point of these tests is fail closed: a missing, empty or malformed list
gives NO standing right, and each gate is proven by sabotage.
"""

from __future__ import annotations

import asyncio
import logging
import re
from types import SimpleNamespace

import pytest
from cryptography.fernet import Fernet

import memaix_gateway.connectors.registry as registry_mod
from memaix_gateway import config, server
from memaix_gateway.acl import Acl
from memaix_gateway.backends.token_store import TokenStore
from memaix_gateway.connectors import mail_accounts
from memaix_gateway.connectors.registry import ConnectorRegistry, ConnectorSpec
from memaix_gateway.notify.store import NotifyStore
from memaix_gateway.outbox import queue as outbox_queue
from memaix_gateway.outbox.queue import ActionQueue
from memaix_gateway.rules.store import RulesStore
from memaix_gateway.safety.audit import AuditLog
from memaix_gateway.search.store import EmbeddingStore
from memaix_gateway.timeline.store import ActionsStore
from memaix_gateway.tools import email as t_email
from memaix_gateway.tools import mail_unlock as mu

from tests.test_mail_dialog import _ImapBox, _Msg

STANDING_TOOL = "email_standing_send"
BODY_SECRET = "HEMLIG-BRODTEXT-12345"


class _Ctx:
    def __init__(self, session_id):
        self.request_context = SimpleNamespace(request=SimpleNamespace(headers={"mcp-session-id": session_id}))


class _NoSessionCtx:
    """HTTP request without an Mcp-Session-Id header."""

    def __init__(self):
        self.request_context = SimpleNamespace(request=SimpleNamespace(headers={}))


@pytest.fixture()
def w(tmp_path, monkeypatch):
    vault = tmp_path / "vault"
    (vault / "backlog").mkdir(parents=True)
    acl = Acl(
        users={
            "jimmy": {"grants": {"memaix": "owner"}},
            "chatgpt": {"grants": {"memaix": "owner"}},
            "dora": {"grants": {"memaix": "owner"}},
            "carl": {"grants": {"memaix": "collaborator"}},
            "eve": {"grants": {"memaix": "reader"}},
            "root": {"admin": True, "grants": {}},
        },
        projects={
            "memaix": {"vault": str(vault), "allow_send": True,
                       "mailbox": {"host": "imap.purelymail.com", "user": "shared@memaix.se"}},
        },
    )
    AuditLog._clear_instances()
    monkeypatch.setattr(server, "_acl", acl)
    monkeypatch.setattr(server, "_audit", AuditLog.for_path(tmp_path / "audit.db"))
    monkeypatch.setattr(server, "_outbox_queue", ActionQueue.for_path(tmp_path / "outbox.db"))
    monkeypatch.setattr(outbox_queue, "_default_instance", ActionQueue.for_path(tmp_path / "outbox.db"))
    monkeypatch.setattr(server, "_timeline_store", ActionsStore.for_path(tmp_path / "actions.db"))
    monkeypatch.setattr(server, "_search_store", EmbeddingStore.for_path(tmp_path / "index.db"))
    monkeypatch.setattr(server, "_search_embedder", None)
    monkeypatch.setattr(server, "_search_embedder_loaded", True)
    monkeypatch.setattr(server, "_notify_store", NotifyStore.for_path(tmp_path / "notify.db"))
    monkeypatch.setattr(server, "_rules_store", RulesStore.for_path(tmp_path / "rules.db"))
    monkeypatch.setattr(server, "_mail_unlock_store", None)
    monkeypatch.setattr(server, "_mail_ref_book", None)
    monkeypatch.setattr(server, "_standing_limiter", None, raising=False)
    monkeypatch.setattr(server, "_service_client", lambda: None)
    monkeypatch.setenv("MEMAIX_USER", "chatgpt")
    monkeypatch.delenv("MEMAIX_TRANSPORT", raising=False)
    server._rate_limiter._windows.clear()

    store = TokenStore.for_path(tmp_path / "tokens.db", Fernet.generate_key())
    monkeypatch.setattr(server, "_token_store", store)
    boxes = {"imap:memaix": _ImapBox([_Msg("1", subject="Delad")])}
    reg = ConnectorRegistry()
    reg.register(ConnectorSpec(type="imap", capability="mail", auth="shared",
                               factory=lambda acl, p, u, cfg, tok: boxes[f"imap:{p}"]))
    monkeypatch.setattr(registry_mod, "_registry", reg)

    cfg = {"memaix": {"mail_send_unlock": {
        "enabled": True,
        "standing_users": ["chatgpt"],
        "channels": [{"type": "webhook", "url": "https://hook.example/t"}],
    }}}
    monkeypatch.setattr(config, "load", lambda *a, **k: cfg)

    sent: list = []
    monkeypatch.setattr(mail_accounts, "smtp_send", lambda acl, ts, u, p, label, msg: sent.append(msg))
    monkeypatch.setattr(t_email, "_smtp_deliver", lambda msg, project, mcfg, scfg: sent.append(msg))

    notes: list[str] = []
    state = SimpleNamespace(fail=False)

    class _Channel:
        def send(self, subject, markdown, text):
            if state.fail:
                raise RuntimeError("kanalen nere")
            notes.append(f"{subject}\n{text}")

    monkeypatch.setattr(mu, "build_code_channels",
                        lambda specs, readable, exposed=frozenset(), **k: [_Channel() for _ in specs])
    return SimpleNamespace(acl=acl, cfg=cfg, sent=sent, notes=notes, state=state, boxes=boxes)


def _send(ctx=None, to="kollega@box.se", subject="Hej", project="memaix"):
    return asyncio.run(server.email_send(project, to, subject, f"Text {BODY_SECRET}", ctx=ctx or _Ctx("s1")))


def _standing_rows():
    return [r for r in server._get_audit().tail(200) if r["tool"] == STANDING_TOOL]


def _as(monkeypatch, user):
    monkeypatch.setenv("MEMAIX_USER", user)


def _first_number(ctx):
    result = server.email_overview(projects=["memaix"], ctx=ctx)
    return str(result["boxes"][0]["messages"][0]["n"])


# ------------------------------------------------------------------
# The right itself
# ------------------------------------------------------------------


def test_standing_user_sends_email_send_without_code(w):
    out = _send()
    assert out["status"] == "sent"
    assert len(w.sent) == 1


def test_standing_user_sends_without_any_mcp_session(w, monkeypatch):
    monkeypatch.setenv("MEMAIX_TRANSPORT", "http")
    monkeypatch.setattr(server, "_user", lambda: "chatgpt")
    assert _send(ctx=_NoSessionCtx())["status"] == "sent"


def test_standing_user_replies_and_forwards_without_code(w):
    ctx = _Ctx("s1")
    n = _first_number(ctx)
    assert server.email_reply(n, "Tack", ctx=ctx)["status"] == "sent"
    assert server.email_forward(n, ["kollega@box.se"], ctx=ctx)["status"] == "sent"
    assert len(w.sent) == 2
    assert len(_standing_rows()) == 2


def test_unlisted_owner_is_denied_without_code(w, monkeypatch):
    _as(monkeypatch, "dora")
    with pytest.raises(mu.SendLocked):
        _send()
    ctx = _Ctx("s1")
    with pytest.raises(mu.SendLocked):
        server.email_reply(_first_number(ctx), "Hej", ctx=ctx)
    with pytest.raises(mu.SendLocked):
        server.email_forward(_first_number(ctx), ["a@box.se"], ctx=ctx)
    assert w.sent == []
    assert w.notes == []


def test_service_client_in_list_is_denied(w, monkeypatch):
    monkeypatch.setattr(server, "_service_client", lambda: SimpleNamespace(client_id="n8n"))
    with pytest.raises(mu.SendLocked, match="tjänsteklient"):
        _send()
    assert w.sent == []


def test_agent_loop_as_standing_user_is_denied(w):
    token = server._AGENT_USER.set("chatgpt")
    try:
        with pytest.raises(mu.SendLocked):
            _send()
    finally:
        server._AGENT_USER.reset(token)
    assert w.sent == []


def test_standing_does_not_open_brief_configure(w):
    with pytest.raises(mu.SendLocked):
        server._require_send_unlocked("chatgpt", "memaix", "brief_configure", _Ctx("s1"))


def test_standing_only_while_unlock_feature_is_enabled(w):
    w.cfg["memaix"]["mail_send_unlock"]["enabled"] = False
    ctx = _Ctx("s1")
    with pytest.raises(PermissionError):
        server.email_reply(_first_number(ctx), "Hej", ctx=ctx)
    assert w.sent == []


# ------------------------------------------------------------------
# Fail closed on config
# ------------------------------------------------------------------


@pytest.mark.parametrize("bad", [
    "chatgpt",                 # a string, not a list: must not iterate characters or match
    None,
    [],
    {},
    {"chatgpt": True},
    5,
    True,
    [""],
    ["chatgpt", 5],
    ["chatgpt", None],
    ["chatgpt", "ChatGPT"],    # duplicate differing only in case voids the list
    [["chatgpt"]],
])
def test_bad_standing_users_gives_no_right(w, bad):
    w.cfg["memaix"]["mail_send_unlock"]["standing_users"] = bad
    with pytest.raises(mu.SendLocked):
        _send()
    assert w.sent == []
    assert mu.settings(w.cfg)["standing_users"] == []


def test_missing_standing_users_key_gives_no_right(w):
    del w.cfg["memaix"]["mail_send_unlock"]["standing_users"]
    with pytest.raises(mu.SendLocked):
        _send()


def test_names_match_exactly_not_by_case(w):
    w.cfg["memaix"]["mail_send_unlock"]["standing_users"] = ["ChatGPT"]
    with pytest.raises(mu.SendLocked):
        _send()


@pytest.mark.parametrize("key", ["standing_max_per_hour", "standing_max_per_day"])
@pytest.mark.parametrize("bad", [True, 0, -1, "20", 1.5, None])
def test_bad_cap_gives_no_right(w, key, bad):
    w.cfg["memaix"]["mail_send_unlock"][key] = bad
    with pytest.raises(mu.SendLocked):
        _send()
    assert w.sent == []


def test_removing_user_from_list_revokes_at_once(w):
    assert _send()["status"] == "sent"
    w.cfg["memaix"]["mail_send_unlock"]["standing_users"] = []
    with pytest.raises(mu.SendLocked):
        _send()
    assert len(w.sent) == 1


def test_email_send_lock_does_not_revoke_standing(w):
    ctx = _Ctx("s1")
    server.email_send_lock(ctx=ctx)
    assert _send(ctx=ctx)["status"] == "sent"


# ------------------------------------------------------------------
# The other gates stay
# ------------------------------------------------------------------


def test_collaborator_in_list_is_denied_by_owner_check(w, monkeypatch):
    w.cfg["memaix"]["mail_send_unlock"]["standing_users"] = ["carl"]
    _as(monkeypatch, "carl")
    with pytest.raises(mu.SendLocked, match="ägare"):
        _send()
    assert w.sent == []


def test_user_without_grant_in_list_is_denied(w, monkeypatch):
    w.cfg["memaix"]["mail_send_unlock"]["standing_users"] = ["eve"]
    _as(monkeypatch, "eve")
    with pytest.raises(mu.SendLocked, match="ägare"):
        _send()


def test_disabled_user_in_list_is_denied(w, monkeypatch):
    w.acl.users["chatgpt"]["disabled"] = True
    with pytest.raises(mu.SendLocked):
        _send()
    assert w.sent == []


def test_allow_send_false_denies_standing_user(w):
    w.acl.projects["memaix"]["allow_send"] = False
    with pytest.raises(RuntimeError, match="allow_send"):
        _send()
    ctx = _Ctx("s1")
    with pytest.raises(RuntimeError, match="allow_send"):
        server.email_reply(_first_number(ctx), "Hej", ctx=ctx)
    assert w.sent == []
    assert w.notes == []


def test_allowlist_queues_unknown_recipient_for_standing_user(w):
    w.acl.projects["memaix"]["allowlist"] = ["@box.se"]
    out = _send(to="okand@annat.se")
    assert out.get("status") != "sent"
    assert w.sent == []
    assert w.notes == []
    assert _send(to="kollega@box.se")["status"] == "sent"


def test_forward_to_unlisted_recipient_is_refused_for_standing_user(w):
    w.acl.projects["memaix"]["allowlist"] = ["@box.se"]
    ctx = _Ctx("s1")
    with pytest.raises(PermissionError, match="review_required"):
        server.email_forward(_first_number(ctx), ["x@annat.se"], ctx=ctx)
    assert w.sent == []


def test_session_unlock_still_works_for_unlisted_user(w, monkeypatch):
    _as(monkeypatch, "dora")
    ctx = _Ctx("s9")
    server.email_send_unlock_request(ctx=ctx)
    code = re.search(r"\b(\d{8})\b", w.notes[-1]).group(1)
    server.email_send_unlock(code, ctx=ctx)
    assert _send(ctx=ctx)["status"] == "sent"
    assert _standing_rows() == []


# ------------------------------------------------------------------
# Safety net: audit, notification, cap
# ------------------------------------------------------------------


def test_audit_row_has_recipient_subject_project_and_no_code_marker(w):
    _send(to="kollega@box.se", subject="Viktigt " + "x" * 300)
    (row,) = _standing_rows()
    assert row["user"] == "chatgpt"
    assert row["project"] == "memaix"
    assert row["ok"]
    assert "kollega@box.se" in row["detail"]
    assert "utan kod" in row["detail"]
    assert "Viktigt" in row["detail"]
    assert "x" * 200 not in row["detail"]
    assert BODY_SECRET not in row["detail"]
    assert row["ts"]


def test_notification_names_recipient_and_subject_never_body(w):
    _send(to="kollega@box.se", subject="Offert")
    assert len(w.notes) == 1
    note = w.notes[0]
    assert "kollega@box.se" in note
    assert "Offert" in note
    assert BODY_SECRET not in note
    assert "ok" in _standing_rows()[0]["detail"]


def test_notification_failure_still_sends_and_is_marked_and_logged(w, caplog):
    w.state.fail = True
    with caplog.at_level(logging.ERROR):
        out = _send()
    assert out["status"] == "sent"
    assert len(w.sent) == 1
    assert "notify_failed" in _standing_rows()[0]["detail"]
    assert any(r.levelno >= logging.ERROR for r in caplog.records)


def test_unsafe_channel_config_is_notify_failed_not_blocking(w, monkeypatch):
    def boom(specs, readable, exposed=frozenset(), **k):
        raise ValueError("osäker kanal")

    monkeypatch.setattr(mu, "build_code_channels", boom)
    assert _send()["status"] == "sent"
    assert "notify_failed" in _standing_rows()[0]["detail"]


def test_no_channels_configured_is_notify_failed(w):
    w.cfg["memaix"]["mail_send_unlock"]["channels"] = []
    assert _send()["status"] == "sent"
    assert "notify_failed" in _standing_rows()[0]["detail"]


def test_hourly_cap_denies_with_clear_message(w):
    w.cfg["memaix"]["mail_send_unlock"]["standing_max_per_hour"] = 2
    _send()
    _send()
    with pytest.raises(RuntimeError, match="rate_limited.*timme"):
        _send()
    assert len(w.sent) == 2


def test_daily_cap_denies_with_clear_message(w):
    w.cfg["memaix"]["mail_send_unlock"]["standing_max_per_day"] = 3
    for _ in range(3):
        _send()
    with pytest.raises(RuntimeError, match="rate_limited.*dygn"):
        _send()
    assert len(w.sent) == 3


def test_default_cap_is_twenty_per_hour(w):
    for _ in range(20):
        _send()
    with pytest.raises(RuntimeError, match="rate_limited"):
        _send()


def test_cap_is_per_user(w, monkeypatch):
    w.cfg["memaix"]["mail_send_unlock"]["standing_users"] = ["chatgpt", "dora"]
    w.cfg["memaix"]["mail_send_unlock"]["standing_max_per_hour"] = 1
    _send()
    _as(monkeypatch, "dora")
    assert _send()["status"] == "sent"


def test_limiter_window_slides():
    now = [1000.0]
    limiter = mu.StandingLimiter(clock=lambda: now[0])
    limiter.reserve("u", per_hour=1, per_day=5)
    with pytest.raises(RuntimeError, match="rate_limited"):
        limiter.reserve("u", per_hour=1, per_day=5)
    now[0] += 3601
    limiter.reserve("u", per_hour=1, per_day=5)
