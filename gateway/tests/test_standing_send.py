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
from memaix_gateway.safety.idempotency import IdempotencyStore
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
    monkeypatch.setattr(server, "_idempotency_store", IdempotencyStore.for_path(tmp_path / "idem.db"))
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


def _denial_rows(needle):
    return [r for r in server._get_audit().tail(200) if not r["ok"] and needle in r["detail"]]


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
    number = _first_number(ctx)
    with pytest.raises(RuntimeError, match="allow_send"):
        server.email_reply(number, "Hej", ctx=ctx)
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


def test_unsafe_channel_config_denies_standing_right(w, monkeypatch):
    # F2 (fail closed): no valid channel means nobody is told, so no right.
    def boom(specs, readable, exposed=frozenset(), **k):
        raise ValueError("osäker kanal")

    monkeypatch.setattr(mu, "build_code_channels", boom)
    with pytest.raises(mu.SendLocked, match="kanal"):
        _send()
    assert w.sent == []
    assert _standing_rows() == []
    assert _denial_rows("kanal")


def test_no_channels_configured_denies_standing_right(w):
    w.cfg["memaix"]["mail_send_unlock"]["channels"] = []
    with pytest.raises(mu.SendLocked, match="kanal"):
        _send()
    assert w.sent == []
    assert _denial_rows("kanal")


def test_missing_channels_key_denies_standing_right(w):
    del w.cfg["memaix"]["mail_send_unlock"]["channels"]
    with pytest.raises(mu.SendLocked, match="kanal"):
        _send()
    assert w.sent == []


def test_no_channels_also_denies_reply_and_forward(w):
    w.cfg["memaix"]["mail_send_unlock"]["channels"] = []
    ctx = _Ctx("s1")
    n = _first_number(ctx)
    with pytest.raises(mu.SendLocked):
        server.email_reply(n, "Tack", ctx=ctx)
    with pytest.raises(mu.SendLocked):
        server.email_forward(n, ["kollega@box.se"], ctx=ctx)
    assert w.sent == []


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


# ------------------------------------------------------------------
# Varv 1, F1: the cap counts recipients, and one mail has at most 20
# ------------------------------------------------------------------


def _addrs(n, prefix="p"):
    return ", ".join(f"{prefix}{i}@box.se" for i in range(n))


@pytest.mark.parametrize("n", [21, 500])
def test_too_many_recipients_in_to_is_denied(w, n):
    with pytest.raises(mu.SendLocked, match="mottagare"):
        _send(to=_addrs(n))
    assert w.sent == []
    assert w.notes == []
    assert _denial_rows("mottagare")


def test_exactly_twenty_recipients_is_allowed_and_fills_the_hourly_cap(w):
    assert _send(to=_addrs(20))["status"] == "sent"
    with pytest.raises(RuntimeError, match="rate_limited.*timme"):
        _send()
    assert len(w.sent) == 1


def test_cc_counts_towards_the_recipient_limit(w):
    with pytest.raises(mu.SendLocked, match="mottagare"):
        asyncio.run(server.email_send("memaix", _addrs(10), "Hej", "t", cc=_addrs(11, "c"), ctx=_Ctx("s1")))
    assert w.sent == []
    out = asyncio.run(server.email_send("memaix", _addrs(10), "Hej", "t", cc=_addrs(10, "c"), ctx=_Ctx("s1")))
    assert out["status"] == "sent"


def test_cc_alone_over_the_limit_is_denied(w):
    with pytest.raises(mu.SendLocked, match="mottagare"):
        asyncio.run(server.email_send("memaix", "a@box.se", "Hej", "t", cc=_addrs(21, "c"), ctx=_Ctx("s1")))
    assert w.sent == []


def test_duplicates_count_once_across_to_and_cc(w):
    to = "a@box.se, A@box.se, b@box.se"
    out = asyncio.run(server.email_send("memaix", to, "Hej", "t", cc="a@box.se", ctx=_Ctx("s1")))
    assert out["status"] == "sent"
    (row,) = _standing_rows()
    assert "2 mottagare" in row["detail"]


@pytest.mark.parametrize("to", ["", "   ", "inte-en-adress", "a@box.se, trasig", "@box.se"])
def test_empty_or_broken_recipients_are_denied(w, to):
    with pytest.raises(mu.SendLocked):
        _send(to=to)
    assert w.sent == []
    assert w.notes == []


def test_broken_cc_is_denied(w):
    with pytest.raises(mu.SendLocked):
        asyncio.run(server.email_send("memaix", "a@box.se", "Hej", "t", cc="trasig", ctx=_Ctx("s1")))
    assert w.sent == []


def test_cap_counts_recipients_not_mails(w):
    for _ in range(4):
        assert _send(to=_addrs(5))["status"] == "sent"
    with pytest.raises(RuntimeError, match="rate_limited.*timme"):
        _send(to="en@box.se")
    assert len(w.sent) == 4


def test_daily_cap_counts_recipients(w):
    w.cfg["memaix"]["mail_send_unlock"]["standing_max_per_day"] = 6
    assert _send(to=_addrs(4))["status"] == "sent"
    with pytest.raises(RuntimeError, match="rate_limited.*dygn"):
        _send(to=_addrs(3))
    assert len(w.sent) == 1


def test_recipient_count_larger_than_cap_is_denied_and_does_not_poison_the_window(w):
    w.cfg["memaix"]["mail_send_unlock"]["standing_max_per_hour"] = 3
    with pytest.raises(RuntimeError, match="rate_limited"):
        _send(to=_addrs(4))
    assert _send(to=_addrs(3))["status"] == "sent"


def test_limiter_reserve_units():
    limiter = mu.StandingLimiter(clock=lambda: 1000.0)
    limiter.reserve("u", per_hour=5, per_day=10, units=5)
    with pytest.raises(RuntimeError, match="rate_limited"):
        limiter.reserve("u", per_hour=5, per_day=10, units=1)


def test_audit_and_notice_carry_recipient_count_and_first_five(w):
    _send(to=_addrs(12))
    (row,) = _standing_rows()
    assert "12 mottagare" in row["detail"]
    note = w.notes[0]
    assert "12 mottagare" in note
    assert "p0@box.se" in note
    assert "p4@box.se" in note
    assert "p5@box.se" not in note
    assert "7 till" in note


def test_notice_is_not_silently_cut_for_many_recipients(w):
    _send(to=_addrs(20))
    assert "20 mottagare" in w.notes[0]


def test_forward_counts_recipients_against_the_cap(w):
    ctx = _Ctx("s1")
    n = _first_number(ctx)
    for i in range(4):
        out = server.email_forward(n, [f"g{i}{j}@box.se" for j in range(5)], ctx=ctx)
        assert out["status"] == "sent"
    assert "5 mottagare" in _standing_rows()[0]["detail"]
    with pytest.raises(RuntimeError, match="rate_limited"):
        server.email_forward(n, ["z@box.se"], ctx=ctx)
    assert len(w.sent) == 4


# ------------------------------------------------------------------
# Varv 1, F3: a standing right never applies to an admin
# ------------------------------------------------------------------


def test_admin_in_list_is_denied_and_audited_with_reason(w, monkeypatch):
    w.cfg["memaix"]["mail_send_unlock"]["standing_users"] = ["root"]
    _as(monkeypatch, "root")
    with pytest.raises(mu.SendLocked, match="admin"):
        _send()
    assert w.sent == []
    assert w.notes == []
    assert _denial_rows("admin")


def test_admin_in_list_is_denied_in_another_project_too(w, monkeypatch):
    w.acl.projects["annat"] = {"vault": w.acl.projects["memaix"]["vault"], "allow_send": True,
                               "mailbox": {"host": "imap.purelymail.com", "user": "x@memaix.se"}}
    w.cfg["memaix"]["mail_send_unlock"]["standing_users"] = ["root"]
    _as(monkeypatch, "root")
    with pytest.raises(mu.SendLocked, match="admin"):
        _send(project="annat")
    assert w.sent == []


def test_admin_in_list_is_denied_for_reply_and_forward(w, monkeypatch):
    w.cfg["memaix"]["mail_send_unlock"]["standing_users"] = ["root"]
    _as(monkeypatch, "root")
    ctx = _Ctx("s1")
    number = _first_number(ctx)
    with pytest.raises(mu.SendLocked, match="admin"):
        server.email_reply(number, "Hej", ctx=ctx)
    with pytest.raises(mu.SendLocked, match="admin"):
        server.email_forward(number, ["a@box.se"], ctx=ctx)
    assert w.sent == []


def test_non_admin_next_to_admin_in_list_still_works(w, monkeypatch):
    w.cfg["memaix"]["mail_send_unlock"]["standing_users"] = ["root", "chatgpt"]
    assert _send()["status"] == "sent"


# ------------------------------------------------------------------
# Varv 1, F4: an idempotent retry is not announced as a new send
# ------------------------------------------------------------------


def _send_keyed(key, to="kollega@box.se"):
    return asyncio.run(server.email_send("memaix", to, "Hej", "t", idempotency_key=key, ctx=_Ctx("s1")))


def test_idempotent_retry_gives_no_new_notice_or_sent_row_and_costs_no_slot(w):
    w.cfg["memaix"]["mail_send_unlock"]["standing_max_per_hour"] = 2
    assert _send_keyed("k1")["status"] == "sent"
    _send_keyed("k1")
    assert len(w.sent) == 1
    assert len(w.notes) == 1
    sent_rows = [r for r in _standing_rows() if "skickat" in r["detail"]]
    assert len(sent_rows) == 1
    assert any("dublett" in r["detail"] for r in server._get_audit().tail(200))
    assert _send_keyed("k2", to="annan@box.se")["status"] == "sent"


# ------------------------------------------------------------------
# Varv 1, F5: subject and recipients are data in a Discord message
# ------------------------------------------------------------------


@pytest.mark.parametrize("subject", [
    "[klicka](http://ond.example/x)", "||spoiler||", "@everyone", "a`b``c", "**fet** _kursiv_ ~~x~~",
])
def test_notice_puts_subject_and_recipients_in_code_spans(subject):
    _, text = mu.standing_notice("chatgpt", "memaix", "email_send", ["a@box.se"], subject)
    spans = re.findall(r"`([^`]*)`", text)
    assert "a@box.se" in spans
    cleaned = subject.replace("`", "'")
    assert cleaned in spans
    assert text.count("`") % 2 == 0
    assert subject.replace("`", "") not in re.sub(r"`[^`]*`", "", text)


def test_discord_notice_has_mentions_off():
    posted = []

    class _Http:
        @staticmethod
        def post(url, **kw):
            posted.append(kw["json"])
            return SimpleNamespace(status_code=204)

    ch = mu.DiscordCodeChannel("https://discord.com/api/webhooks/1/x", _http=_Http)
    subj, text = mu.standing_notice("chatgpt", "memaix", "email_send", ["a@box.se"], "@everyone")
    ch.send(subj, text, text)
    assert posted[0]["allowed_mentions"] == {"parse": []}
    assert "`@everyone`" in posted[0]["content"]


# ------------------------------------------------------------------
# Varv 1, F6: an intent row is written before the send, or nothing is sent
# ------------------------------------------------------------------


def test_intent_row_exists_before_the_mail_leaves(w, monkeypatch):
    seen = []

    def deliver(msg, project, mcfg, scfg):
        seen.append([r["tool"] for r in server._get_audit().tail(200)])
        w.sent.append(msg)

    monkeypatch.setattr(t_email, "_smtp_deliver", deliver)
    _send()
    assert "email_standing_intent" in seen[0]
    assert STANDING_TOOL not in seen[0]


def test_unwritable_intent_row_denies_the_send(w, monkeypatch):
    audit = server._get_audit()
    real = audit.log

    def log(user, project, tool, ok, detail=""):
        if tool == "email_standing_intent":
            raise OSError("disk full")
        return real(user, project, tool, ok, detail)

    monkeypatch.setattr(audit, "log", log)
    with pytest.raises(mu.SendLocked, match="audit"):
        _send()
    assert w.sent == []
    assert w.notes == []


def test_unwritable_intent_row_denies_reply_and_forward(w, monkeypatch):
    ctx = _Ctx("s1")
    number = _first_number(ctx)
    audit = server._get_audit()
    real = audit.log

    def log(user, project, tool, ok, detail=""):
        if tool == "email_standing_intent":
            raise OSError("disk full")
        return real(user, project, tool, ok, detail)

    monkeypatch.setattr(audit, "log", log)
    with pytest.raises(mu.SendLocked):
        server.email_reply(number, "Hej", ctx=ctx)
    with pytest.raises(mu.SendLocked):
        server.email_forward(number, ["a@box.se"], ctx=ctx)
    assert w.sent == []
