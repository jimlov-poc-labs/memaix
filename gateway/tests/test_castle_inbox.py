# SPDX-License-Identifier: AGPL-3.0-or-later
"""Proof for the castle inbox (docs/CASTLE-INBOX.md): access in both directions, caps, purge, idempotency, fail closed
on broken input, ownership per job, and that the kollega queue is untouched."""

from __future__ import annotations

import os
import sqlite3
import stat
import time
from types import SimpleNamespace

import pytest
from mcp.server.auth.middleware.auth_context import auth_context_var
from mcp.server.auth.middleware.bearer_auth import AuthenticatedUser
from mcp.server.auth.provider import AccessToken

from memaix_gateway import config, server
from memaix_gateway.acl import AccessDenied, Acl
from memaix_gateway.castle import loop as castle_loop
from memaix_gateway.castle import policy
from memaix_gateway.castle import store as cstore
from memaix_gateway.castle.store import CastleError
from memaix_gateway.safety.audit import AuditLog
from memaix_gateway.tools import castle as tc

SENDER = "hydra-claude-0001"
SENDER2 = "hydra-claude-0002"
READER = "hydra-chatgpt-0001"
MSG = "HEMLIG-MEDDELANDETEXT-4711"
ANS = "HEMLIGT-SVAR-9001"
ON = {"enabled": True, "owner_user": "jimmy", "sender_client_ids": [SENDER, SENDER2], "reader_client_ids": [READER]}


def acl_cfg() -> dict:
    return {
        "users": {
            "jimmy": {"admin": True, "oauth_subjects": ["jimmy"], "grants": {"castle": "owner"}},
            "root2": {"admin": True, "oauth_subjects": ["root2"], "grants": {}},
            "carol": {"oauth_subjects": ["carol"], "grants": {"castle": "owner"}},
            "bob": {"oauth_subjects": ["bob"], "grants": {"castle": "reader"}},
            "nobody": {"oauth_subjects": ["nobody"], "grants": {}},
        },
        "projects": {"castle": {}, "kollega": {}, "other": {"vault": "/tmp/o"}},
        "service_clients": {"svc-as-owner": {"acts_as": "jimmy", "tools": ["castle_send"], "projects": ["castle"]}},
    }


@pytest.fixture()
def rig(monkeypatch, tmp_path):
    acl = Acl.from_config(acl_cfg())
    AuditLog._clear_instances()
    audit = AuditLog.for_path(tmp_path / "audit.db")
    cfg = {"castle": dict(ON)}
    monkeypatch.setattr(server, "_acl", acl)
    monkeypatch.setattr(server, "_audit", audit)
    monkeypatch.setattr(server, "_castle_store", None)
    monkeypatch.setattr(server, "_kollega_store", None)
    monkeypatch.setenv("MEMAIX_CASTLE_DB", str(tmp_path / "c.db"))
    monkeypatch.setenv("MEMAIX_KOLLEGA_DB", str(tmp_path / "k.db"))
    monkeypatch.setenv("MEMAIX_TRANSPORT", "http")
    monkeypatch.setattr(config, "load", lambda: {"memaix": cfg, "acl": {}, "brand": {}})
    server._rate_limiter._reset()
    return SimpleNamespace(cfg=cfg, store=server._get_castle(), audit=audit, tmp=tmp_path)


def call(fn, *, subject="jimmy", client=SENDER, **kwargs):
    tok = AccessToken(token="t", client_id=client, scopes=[], subject=subject)
    reset = auth_context_var.set(AuthenticatedUser(tok))
    try:
        return fn(**kwargs)
    finally:
        auth_context_var.reset(reset)


def send(**kw):
    return call(server.castle_send, **{"topic": "t1", "message": MSG, **kw})


def replies(job_id, **kw):
    return call(server.castle_replies, id=job_id, **kw)


def inbox(**kw):
    return call(server.castle_inbox, **{"client": READER, **kw})


def reply(job_id, answer=ANS, status="done", **kw):
    return call(server.castle_reply, **{"client": READER, "id": job_id, "answer": answer, "status": status, **kw})


def audit_text(rig) -> str:
    return str([tuple(r) for r in rig.audit._conn.execute("SELECT user, project, tool, ok, detail FROM audit").fetchall()])


def raw_rows(rig):
    with sqlite3.connect(rig.store.path) as c:
        return c.execute("SELECT status, message, answer FROM castle_jobs").fetchall()


# ---------------------------------------------------------------- access, both directions


def test_full_round_trip(rig):
    sent = send()
    assert sent["status"] == "queued"
    assert len(sent["id"]) == 32
    assert replies(sent["id"])["status"] == "queued"
    got = inbox()
    assert [j["id"] for j in got["jobs"]] == [sent["id"]]
    job = got["jobs"][0]
    assert job["message"] == MSG
    assert job["topic"] == "t1"
    assert "created_at" in job
    assert "OPÅLITLIG" in got["note"]
    assert replies(sent["id"])["status"] == "delivered"
    assert reply(sent["id"])["result"] == "ok"
    out = replies(sent["id"])
    assert out["status"] == "done"
    assert out["answer"] == ANS
    assert "inte en order" in out["note"]


def test_failed_status_and_empty_failed_answer(rig):
    j = send()["id"]
    inbox()
    reply(j, answer="", status="failed")
    out = replies(j)
    assert out["status"] == "failed"
    assert out["answer"] == ""
    assert out["err"] == "reader_failed"


@pytest.mark.parametrize("client", [READER, "some-dcr-client", ""])
def test_non_sender_clients_never_reach_sender_tools(rig, client):
    j = rig.store.enqueue("jimmy", "t1", "q", None, max_open=5, daily_cap=5)["id"]
    with pytest.raises(AccessDenied):
        send(client=client)
    with pytest.raises(AccessDenied):
        replies(j, client=client)
    assert rig.store.get(j, "jimmy")["status"] == "queued"


@pytest.mark.parametrize("client", [SENDER, SENDER2, "some-dcr-client", ""])
def test_non_reader_clients_never_reach_reader_tools(rig, client):
    j = send()["id"]
    with pytest.raises(AccessDenied):
        inbox(client=client)
    with pytest.raises(AccessDenied):
        reply(j, client=client)
    assert rig.store.get(j, "jimmy")["status"] == "queued"  # nothing was delivered or answered


@pytest.mark.parametrize(
    "who",
    [
        {"subject": "root2"},  # admin without explicit grant
        {"subject": "carol"},  # explicit owner grant, but not the configured owner
        {"subject": "bob"},
        {"subject": "nobody"},
    ],
)
def test_other_users_are_denied(rig, who):
    j = "a" * 32
    with pytest.raises(AccessDenied):
        send(**who)
    with pytest.raises(AccessDenied):
        replies(j, **who)
    with pytest.raises(AccessDenied):
        inbox(**who)
    with pytest.raises(AccessDenied):
        reply(j, **who)


@pytest.mark.parametrize("key", ["sender_client_ids", "reader_client_ids"])
@pytest.mark.parametrize("ids", [[], None, "chatgpt", [""], [1, None]])
def test_empty_or_broken_lists_mean_off_for_that_direction(rig, key, ids):
    rig.cfg["castle"][key] = ids
    if key == "sender_client_ids":
        with pytest.raises(AccessDenied):
            send()
        with pytest.raises(AccessDenied):
            replies("a" * 32)
        assert inbox()["jobs"] == []  # the other direction is unaffected
    else:
        with pytest.raises(AccessDenied):
            inbox()
        with pytest.raises(AccessDenied):
            reply("a" * 32)
        assert send()["status"] == "queued"


def test_a_client_listed_for_both_directions_gets_neither(rig):
    rig.cfg["castle"]["reader_client_ids"] = [READER, SENDER]
    assert policy.load_config().sender_client_ids == (SENDER2,)
    assert policy.load_config().reader_client_ids == (READER,)
    j = "a" * 32
    for fn in (lambda: send(), lambda: replies(j), lambda: inbox(client=SENDER), lambda: reply(j, client=SENDER)):
        with pytest.raises(AccessDenied):
            fn()
    assert send(client=SENDER2)["status"] == "queued"  # the unambiguous sender still works
    assert inbox()["jobs"]  # and so does the unambiguous reader


def test_admin_without_explicit_grant_denied_even_as_configured_owner(rig):
    server._acl.users["jimmy"]["grants"] = {}
    with pytest.raises(AccessDenied):
        send()
    with pytest.raises(AccessDenied):
        inbox()


def test_service_client_acting_as_owner_other_project_and_disabled_user_denied(rig):
    rig.cfg["castle"]["sender_client_ids"].append("svc-as-owner")  # even when its client id is (mis)listed
    with pytest.raises(AccessDenied):
        send(subject="svc-as-owner", client="svc-as-owner")
    with pytest.raises(AccessDenied):
        send(project="other")
    with pytest.raises(AccessDenied):
        send(project="kollega")
    with pytest.raises(AccessDenied):
        inbox(project="other")
    server._acl.users["jimmy"]["disabled"] = True
    with pytest.raises(AccessDenied):
        send()


@pytest.mark.parametrize("flag", [False, "true", "yes", 1, None, "missing"])
def test_kill_switch_only_real_true_enables(rig, flag):
    if flag == "missing":
        rig.cfg["castle"].pop("enabled")
    else:
        rig.cfg["castle"]["enabled"] = flag
    with pytest.raises(CastleError, match="disabled"):
        send()
    with pytest.raises(CastleError, match="disabled"):
        inbox()
    with pytest.raises(CastleError, match="disabled"):
        reply("a" * 32)
    with pytest.raises(CastleError, match="disabled"):
        replies("a" * 32)


def test_missing_section_is_off_and_owner_must_be_a_string(rig):
    rig.cfg.pop("castle")
    with pytest.raises(CastleError, match="disabled"):
        send()
    rig.cfg["castle"] = {**ON, "owner_user": ["jimmy"]}
    with pytest.raises(AccessDenied):
        send()
    rig.cfg["castle"] = {**ON, "owner_user": ""}
    with pytest.raises(AccessDenied):
        send()


def test_switch_off_invalidates_open_jobs_and_text(rig):
    queued = send()["id"]
    delivered = send(topic="t2", message="two")["id"]
    server._rate_limiter._reset()
    rig.store.inbox("jimmy")  # both delivered
    rig.cfg["castle"]["enabled"] = False
    with pytest.raises(CastleError, match="disabled"):
        replies(queued)
    assert rig.store.get(queued, "jimmy")["status"] == "expired"
    assert rig.store.get(delivered, "jimmy")["status"] == "expired"
    assert all(m is None for _, m, _a in raw_rows(rig))
    rig.cfg["castle"]["enabled"] = True
    with pytest.raises(CastleError, match="expired"):
        reply(delivered)


# ---------------------------------------------------------------- ownership per job and per queue


def test_job_of_another_owner_is_not_found_on_every_path(rig):
    foreign = rig.store.enqueue("carol", "t1", "carols secret", None, max_open=5, daily_cap=5)["id"]
    with pytest.raises(CastleError, match="not_found"):
        replies(foreign)
    assert inbox()["jobs"] == []  # jimmy's inbox never lists carol's job
    with pytest.raises(CastleError, match="not_found"):
        reply(foreign)
    with sqlite3.connect(rig.store.path) as c:
        assert c.execute("SELECT status FROM castle_jobs WHERE id=?", (foreign,)).fetchone()[0] == "queued"


def test_reply_needs_prior_delivery_and_other_ids_are_not_found(rig):
    j = send()["id"]
    with pytest.raises(CastleError, match="not_delivered"):
        reply(j)
    with pytest.raises(CastleError, match="not_found"):
        reply("f" * 32)
    inbox()
    assert reply(j)["result"] == "ok"


@pytest.mark.parametrize("bad", ["", "A" * 32, "a" * 31, "a" * 32 + "\n", "../etc/passwd", None, 12])
def test_ids_must_be_32_lowercase_hex(rig, bad):
    with pytest.raises(CastleError, match="not_found"):
        replies(bad)
    with pytest.raises(CastleError, match="not_found"):
        reply(bad)


def test_reply_is_accepted_once_a_second_reply_is_refused_even_if_identical(rig):
    j = send()["id"]
    inbox()
    reply(j)
    with pytest.raises(CastleError, match="already_final"):
        reply(j)
    with pytest.raises(CastleError, match="already_final"):
        reply(j, answer="ett annat svar")
    with pytest.raises(CastleError, match="already_final"):
        reply(j, status="failed")
    assert replies(j)["answer"] == ANS


def test_inbox_hands_out_a_job_only_once_and_at_most_two(rig):
    rig.cfg["castle"]["max_open"] = 5
    ids = [send(topic=f"t{i}", message=f"m{i}")["id"] for i in range(3)]
    first = inbox()["jobs"]
    assert [j["id"] for j in first] == ids[:2]
    second = inbox()["jobs"]
    assert [j["id"] for j in second] == ids[2:]
    assert inbox()["jobs"] == []


# ---------------------------------------------------------------- caps and rate limits


def test_open_job_cap_and_daily_cap(rig):
    send()
    send(topic="t2")
    with pytest.raises(CastleError, match="queue_full"):
        send(topic="t3")
    rig.cfg["castle"]["max_open"] = 50
    rig.cfg["castle"]["daily_cap"] = 2
    with pytest.raises(CastleError, match="daily_cap"):
        send(topic="t3")
    rig.cfg["castle"]["daily_cap"] = "lots"  # broken value falls back to the default, never to unlimited
    assert policy.load_config().daily_cap == policy.DEFAULT_DAILY_CAP


def test_finished_jobs_free_the_open_slot(rig):
    a = send()["id"]
    send(topic="t2")
    inbox()
    reply(a)
    assert send(topic="t3")["status"] == "queued"


def test_rate_limit_comes_before_authorisation_and_is_per_client(rig):
    limit = tc.LIMITS["castle_send"][0][0]
    for _ in range(limit):
        with pytest.raises(AccessDenied):
            send(client="intruder")
    with pytest.raises(CastleError, match="rate_limited"):
        send(client="intruder")
    # the denied client did not burn the real client's quota
    assert send()["status"] == "queued"
    # throttled calls cost no audit row beyond the denied ones
    assert audit_text(rig).count("castle: denied") == limit


@pytest.mark.parametrize("tool", ["replies", "inbox", "reply"])
def test_every_tool_is_throttled_before_authorisation(rig, tool):
    def attempt():
        if tool == "replies":
            return replies("0" * 32, client="intruder")
        if tool == "inbox":
            return inbox(client="intruder")
        return reply("0" * 32, client="intruder")

    for _ in range(tc.LIMITS[f"castle_{tool}"][0][0]):
        with pytest.raises(AccessDenied):
            attempt()
    with pytest.raises(CastleError, match="rate_limited"):
        attempt()


# ---------------------------------------------------------------- fail closed on broken input


@pytest.mark.parametrize("topic", ["", "A", "-x", "a b", "a" * 41, "a\n", None, 5, ["a"], "t\uff11", "t\u0661\u0662"])
def test_topic_must_fullmatch(rig, topic):
    with pytest.raises(CastleError, match="bad_topic"):
        send(topic=topic)
    assert raw_rows(rig) == []


@pytest.mark.parametrize("key", ["", "a b", "x" * 65, "k\n", 5, ["k"], "k\uff11", "k\u0661\u0662"])
def test_idempotency_key_must_fullmatch(rig, key):
    with pytest.raises(CastleError, match="bad_idempotency_key"):
        send(idempotency_key=key)


@pytest.mark.parametrize("job_id", ["\uff11" * 32, "\u0661\u0662" * 16, "a" * 31 + "\uff11"])
def test_job_id_must_be_ascii_hex(rig, job_id):
    assert cstore.ID_RE.fullmatch(job_id) is None
    with pytest.raises(CastleError, match="not_found"):
        reply(job_id)
    with pytest.raises(CastleError, match="not_found"):
        replies(job_id)


@pytest.mark.parametrize("msg", ["", "   \n", None, 5, b"x", ["x"], "ok\ud800"])
def test_message_must_be_non_empty_text(rig, msg):
    with pytest.raises(CastleError, match="bad_message"):
        send(message=msg)
    assert raw_rows(rig) == []


def test_message_limits(rig):
    with pytest.raises(CastleError, match="too_long"):
        send(message="x" * 4001)
    assert send(message="x" * 4000)["status"] == "queued"


@pytest.mark.parametrize("status", ["", "working", "DONE", "queued", None, 5, ["done"]])
def test_reply_status_must_be_done_or_failed(rig, status):
    j = send()["id"]
    inbox()
    with pytest.raises(CastleError, match="bad_status"):
        reply(j, status=status)
    assert rig.store.get(j, "jimmy")["status"] == "delivered"


@pytest.mark.parametrize("answer", [None, 5, b"x", ["x"], "", "  ", "ok\ud800"])
def test_done_reply_must_be_non_empty_text(rig, answer):
    j = send()["id"]
    inbox()
    with pytest.raises(CastleError, match="bad_answer"):
        reply(j, answer=answer)
    assert rig.store.get(j, "jimmy")["status"] == "delivered"


def test_answer_limit_is_16_kb_in_bytes(rig):
    j = send()["id"]
    inbox()
    with pytest.raises(CastleError, match="too_long"):
        reply(j, answer="x" * (16 * 1024 + 1))
    with pytest.raises(CastleError, match="too_long"):
        reply(j, answer="å" * (8 * 1024 + 1))  # 2 bytes each: characters are not bytes
    assert reply(j, answer="x" * (16 * 1024))["result"] == "ok"


# ---------------------------------------------------------------- idempotency


def test_idempotency_key_binds_to_request_and_never_returns_an_answer(rig):
    a = send(idempotency_key="k-1")
    b = send(idempotency_key="k-1")
    assert a["id"] == b["id"]
    assert len(raw_rows(rig)) == 1
    with pytest.raises(CastleError, match="idempotency_conflict"):
        send(idempotency_key="k-1", message="ett annat meddelande")
    inbox()
    reply(a["id"])
    again = rig.store.enqueue("jimmy", "t1", MSG, "k-1", max_open=2, daily_cap=50)
    assert again["replayed"]
    assert again["status"] == "done"
    assert "answer" not in again
    assert server._get_idempotency().get("jimmy", "castle_send", "k-1") is None  # the generic forever-store is unused


def _enq(rig, key, *, now, message=MSG):
    return rig.store.enqueue("jimmy", "t1", message, key, max_open=5, daily_cap=50, now=now)


def test_replay_against_a_live_job_returns_the_same_id_without_a_duplicate(rig):
    now = time.time()
    a = _enq(rig, "k-live", now=now)
    assert _enq(rig, "k-live", now=now + 10)["id"] == a["id"]  # queued
    rig.store.inbox("jimmy", now=now + 20)
    b = _enq(rig, "k-live", now=now + 30)  # delivered
    assert (b["id"], b["status"], b["replayed"]) == (a["id"], "delivered", True)
    assert len(raw_rows(rig)) == 1


def test_replay_after_done_returns_id_and_status_never_the_answer(rig):
    now = time.time()
    a = _enq(rig, "k-done", now=now)
    rig.store.inbox("jimmy", now=now + 1)
    rig.store.reply(a["id"], "jimmy", ANS, "done", now=now + 2)
    b = _enq(rig, "k-done", now=now + 3)
    assert (b["id"], b["status"], b["replayed"]) == (a["id"], "done", True)
    assert ANS not in str(b)
    assert len(raw_rows(rig)) == 1


def test_replay_against_an_expired_job_queues_a_new_one_and_never_returns_the_dead_id(rig):
    now = time.time()
    a = _enq(rig, "k-exp", now=now)
    later = now + 24 * 3600 + 60  # queued job is 24 h 1 min old: expired
    b = _enq(rig, "k-exp", now=later)
    assert b["id"] != a["id"]
    assert (b["status"], b["replayed"]) == ("queued", False)
    assert rig.store.get(a["id"], "jimmy", now=later)["status"] == "expired"
    assert rig.store.get(b["id"], "jimmy", now=later)["status"] == "queued"
    # the new job now owns the key: a further replay returns it, not the dead one
    c = _enq(rig, "k-exp", now=later + 5)
    assert (c["id"], c["replayed"]) == (b["id"], True)
    assert len(raw_rows(rig)) == 2


def test_replay_against_a_delivered_but_expired_job_and_after_kill_switch_queues_a_new_one(rig):
    now = time.time()
    a = _enq(rig, "k-del", now=now)
    rig.store.inbox("jimmy", now=now)
    b = _enq(rig, "k-del", now=now + 2 * 3600 + 60)  # delivered job older than 2 h
    assert b["id"] != a["id"]
    assert b["replayed"] is False
    rig.store.expire_open(now=now + 2 * 3600 + 120)
    c = _enq(rig, "k-del", now=now + 2 * 3600 + 130)
    assert c["id"] != b["id"]
    assert c["replayed"] is False


def _expired_key_rows(rig):
    with sqlite3.connect(rig.store.path) as c:
        return c.execute("SELECT status, idem_key FROM castle_jobs WHERE idem_key=?", ("k-cap",)).fetchall()


def test_idempotency_key_is_per_owner(rig):
    now = time.time()
    a = rig.store.enqueue("jimmy", "t1", MSG, "k-own", max_open=5, daily_cap=50, now=now)
    b = rig.store.enqueue("eve", "t1", MSG, "k-own", max_open=5, daily_cap=50, now=now)
    assert a["replayed"] is False
    assert b["replayed"] is False
    assert a["id"] != b["id"]


def test_expired_replay_does_not_bypass_the_caps(rig):
    now = time.time()
    _enq(rig, "k-cap", now=now)
    later = now + 24 * 3600 + 60
    for i in range(5):
        _enq(rig, f"other-{i}", now=later)
    with pytest.raises(CastleError, match="queue_full"):
        _enq(rig, "k-cap", now=later + 1)
    # refused: the old row must still be expired and keep no live twin
    assert sorted(r[0] for r in raw_rows(rig)) == ["expired"] + ["queued"] * 5
    # the key release and the INSERT are one transaction: the refusal rolled the release back
    assert _expired_key_rows(rig) == [("expired", "k-cap")]


def test_expired_replay_does_not_bypass_the_daily_cap(rig):
    now = time.time()
    _enq(rig, "k-cap", now=now)
    later = now + 24 * 3600 + 60
    _enq(rig, "other", now=later)  # commits the expiry of the old job (a refused call rolls its own sweep back)
    with pytest.raises(CastleError, match="daily_cap"):
        rig.store.enqueue("jimmy", "t1", MSG, "k-cap", max_open=5, daily_cap=0, now=later)
    assert sorted(r[0] for r in raw_rows(rig)) == ["expired", "queued"]
    assert _expired_key_rows(rig) == [("expired", "k-cap")]


def test_concurrent_sends_with_the_same_key_give_one_id(rig):
    from concurrent.futures import ThreadPoolExecutor

    now = time.time()
    with ThreadPoolExecutor(max_workers=8) as pool:
        out = list(pool.map(lambda _: _enq(rig, "k-race", now=now), range(16)))
    assert len({o["id"] for o in out}) == 1
    assert sum(1 for o in out if not o["replayed"]) == 1
    assert len(raw_rows(rig)) == 1


def test_concurrent_resends_after_expiry_give_one_new_id(rig):
    from concurrent.futures import ThreadPoolExecutor

    now = time.time()
    old = _enq(rig, "k-race2", now=now)
    later = now + 24 * 3600 + 60
    with ThreadPoolExecutor(max_workers=8) as pool:
        out = list(pool.map(lambda _: _enq(rig, "k-race2", now=later), range(16)))
    assert len({o["id"] for o in out}) == 1
    assert out[0]["id"] != old["id"]
    assert len(raw_rows(rig)) == 2


# ---------------------------------------------------------------- expiry and purge


def test_delivered_but_unanswered_jobs_release_the_queue_after_two_hours(rig):
    # Absolute offsets (seconds), deliberately not derived from DELIVERED_TTL_S, so a changed constant fails here.
    t0 = 1_800_000_000.0
    ids = [rig.store.enqueue("jimmy", f"t{i}", "q", None, max_open=2, daily_cap=50, now=t0)["id"] for i in range(2)]
    assert len(rig.store.inbox("jimmy", now=t0 + 10)) == 2  # delivered at t0 + 10
    delivered = t0 + 10
    full_at = delivered + 1 * 3600 + 59 * 60  # 1 h 59 min after delivery
    free_at = delivered + 2 * 3600 + 1 * 60  # 2 h 1 min after delivery
    with pytest.raises(CastleError, match="queue_full"):
        rig.store.enqueue("jimmy", "t3", "q", None, max_open=2, daily_cap=50, now=full_at)
    assert all(rig.store.get(i, "jimmy", now=full_at)["status"] == "delivered" for i in ids)
    assert rig.store.enqueue("jimmy", "t3", "q", None, max_open=2, daily_cap=50, now=free_at)["status"] == "queued"
    assert all(rig.store.get(i, "jimmy", now=free_at)["status"] == "expired" for i in ids)


def test_get_reports_stale_jobs_as_expired_before_any_sweep(rig):
    t0 = 1_800_000_000.0
    q = rig.store.enqueue("jimmy", "t1", "q", None, max_open=5, daily_cap=50, now=t0)["id"]
    assert rig.store.get(q, "jimmy", now=t0 + 23 * 3600 + 59 * 60)["status"] == "queued"
    assert rig.store.get(q, "jimmy", now=t0 + 24 * 3600 + 60)["status"] == "expired"
    # get() is read-only: the row itself is still not swept
    with sqlite3.connect(rig.store.path) as c:
        assert c.execute("SELECT status FROM castle_jobs WHERE id=?", (q,)).fetchone() == ("queued",)


def test_get_reports_delivered_job_past_two_hours_as_expired_without_sweep(rig):
    t0 = 1_800_000_000.0
    j = rig.store.enqueue("jimmy", "t1", "q", None, max_open=5, daily_cap=50, now=t0)["id"]
    assert len(rig.store.inbox("jimmy", now=t0 + 10)) == 1
    assert rig.store.get(j, "jimmy", now=t0 + 10 + 3600 + 59 * 60)["status"] == "delivered"
    assert rig.store.get(j, "jimmy", now=t0 + 10 + 2 * 3600 + 60)["status"] == "expired"
    with sqlite3.connect(rig.store.path) as c:
        assert c.execute("SELECT status FROM castle_jobs WHERE id=?", (j,)).fetchone() == ("delivered",)


def test_message_text_is_nulled_when_the_answer_is_given(rig):
    now = time.time()
    j = rig.store.enqueue("jimmy", "t1", MSG, None, max_open=5, daily_cap=50, now=now)["id"]
    rig.store.inbox("jimmy", now=now)
    assert raw_rows(rig) == [("delivered", MSG, None)]
    rig.store.reply(j, "jimmy", ANS, "done", now=now)
    assert raw_rows(rig) == [("done", None, ANS)]


def test_unfetched_and_unanswered_jobs_expire(rig):
    now = time.time()
    q = rig.store.enqueue("jimmy", "t1", "q", None, max_open=5, daily_cap=50, now=now)["id"]
    assert rig.store.inbox("jimmy", now=now + cstore.QUEUED_TTL_S + 1) == []  # never delivered when stale
    assert rig.store.get(q, "jimmy")["status"] == "expired"
    d = rig.store.enqueue("jimmy", "t1", "q", None, max_open=5, daily_cap=50, now=now)["id"]
    assert len(rig.store.inbox("jimmy", now=now + 10)) == 1
    with pytest.raises(CastleError, match="expired"):
        rig.store.reply(d, "jimmy", "late", "done", now=now + 10 + cstore.DELIVERED_TTL_S + 1)


def test_answer_text_lives_24_hours_and_metadata_seven_days(rig):
    # Absolute offsets (seconds), deliberately not derived from CONTENT_TTL_S, so a changed constant fails here.
    now = time.time()
    j = rig.store.enqueue("jimmy", "t1", MSG, None, max_open=5, daily_cap=50, now=now)["id"]
    rig.store.inbox("jimmy", now=now)
    rig.store.reply(j, "jimmy", ANS, "done", now=now)
    keep_at = now + 23 * 3600 + 59 * 60  # 23 h 59 min after the answer
    gone_at = now + 24 * 3600 + 60  # 24 h 1 min after the answer
    rig.store.sweep(now=keep_at)
    assert rig.store.get(j, "jimmy", now=keep_at)["answer"] == ANS
    assert raw_rows(rig) == [("done", None, ANS)]
    rig.store.sweep(now=gone_at)
    out = rig.store.get(j, "jimmy", now=gone_at)
    assert out["status"] == "done"
    assert out["purged"] is True
    assert "answer" not in out
    assert raw_rows(rig) == [("done", None, None)]
    rig.store.sweep(now=now + 7 * 86400 + 5)
    assert raw_rows(rig) == []
    assert rig.store.get(j, "jimmy") is None


def test_expired_job_text_is_cleared_and_metadata_deleted(rig):
    now = time.time()
    rig.store.enqueue("jimmy", "t1", MSG, None, max_open=5, daily_cap=50, now=now)
    rig.store.sweep(now=now + cstore.QUEUED_TTL_S + 1)
    assert raw_rows(rig) == [("expired", None, None)]
    rig.store.sweep(now=now + cstore.META_TTL_S + 1)
    assert raw_rows(rig) == []


def test_upkeep_tick_creates_no_file_and_invalidates_when_off(rig, tmp_path):
    ghost = tmp_path / "never.db"
    castle_loop.tick(ghost, policy.CastleConfig())
    assert not ghost.exists()
    j = send()["id"]
    castle_loop.tick(rig.store.path, policy.CastleConfig(enabled=False))
    assert rig.store.get(j, "jimmy")["status"] == "expired"


# ---------------------------------------------------------------- storage, logs, tools


def test_database_file_is_private_and_separate(rig):
    send()
    assert stat.S_IMODE(os.stat(rig.store.path).st_mode) == 0o600
    assert rig.store.path != server._kollega_path()
    assert not server._kollega_path().exists()  # nothing here ever created the kollega file


def test_texts_never_reach_audit_or_error_codes(rig, caplog):
    j = send()["id"]
    inbox()
    reply(j)
    with pytest.raises(CastleError):
        send(topic="BAD", message=MSG)
    with pytest.raises(AccessDenied):
        send(client="intruder")
    with pytest.raises(CastleError) as exc:
        reply(j, answer=ANS, status="nope")
    assert ANS not in str(exc.value)
    text = audit_text(rig) + caplog.text
    assert "castle_send" in text
    assert MSG not in text
    assert ANS not in text


def test_tool_registration_annotations_and_descriptions():
    from memaix_gateway.capabilities.catalog import INTERNAL_TOOLS

    names = {"castle_send", "castle_replies", "castle_inbox", "castle_reply"}
    assert names <= INTERNAL_TOOLS
    for n in names:
        tool = server.mcp._tool_manager.get_tool(n)
        assert tool.annotations.destructiveHint is False
        assert "UNTRUSTED DATA" in tool.description
        assert "secrets" in tool.description
        assert tool.annotations.readOnlyHint is (n == "castle_replies")
    assert "24 hours" in server.mcp._tool_manager.get_tool("castle_send").description
    assert "executes nothing" in server.mcp._tool_manager.get_tool("castle_inbox").description


def test_policy_parse_fails_closed():
    assert not policy.parse(None).enabled
    assert not policy.parse({"enabled": "true"}).enabled
    p = policy.parse({"enabled": True})
    assert p.sender_client_ids == ()
    assert p.reader_client_ids == ()
    assert policy.parse({"enabled": True, "max_open": True}).max_open == policy.DEFAULT_MAX_OPEN
    assert not policy.client_listed((), "anything")
    assert not policy.client_listed(("a",), "")


# ---------------------------------------------------------------- the kollega queue is untouched


def test_kollega_queue_is_untouched_by_castle_traffic(rig):
    from memaix_gateway.kollega.store import KollegaStore

    kstore = KollegaStore.for_path(server._kollega_path())
    kjob = kstore.enqueue("jimmy", "t1", None, "kollega-fraga", None, max_open=5, daily_cap=50)["id"]
    before = kstore.get(kjob, "jimmy")
    j = send()["id"]
    inbox()
    reply(j)
    rig.cfg["castle"]["enabled"] = False
    with pytest.raises(CastleError):
        send()  # the castle kill switch expires castle jobs only
    assert kstore.get(kjob, "jimmy") == before
    assert before["status"] == "queued"
    with sqlite3.connect(kstore.path) as c:
        tables = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert not any(t.startswith("castle") for t in tables)
    with sqlite3.connect(rig.store.path) as c:
        tables = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert not any(t.startswith("kollega") for t in tables)


def test_castle_client_lists_do_not_open_the_kollega_tools(rig):
    # The kollega tools still require their own section: with it absent they stay off whatever castle says.
    from memaix_gateway.kollega.store import KollegaError

    with pytest.raises(KollegaError, match="disabled"):
        call(server.kollega_ask, client=READER, topic="t1", question="q")
