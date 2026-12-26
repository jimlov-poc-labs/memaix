# SPDX-License-Identifier: AGPL-3.0-or-later
"""Kollegarelä contract v2: send-policy matrix, per-target lanes, threads, idempotency, input screening, migration.

The rig and helpers come from test_kollega_access (same RBAC-test pattern). Fake secrets are assembled at runtime so
no scanner trips on this file."""

# ruff: noqa: F811
from __future__ import annotations

import sqlite3
import time

import pytest

from memaix_gateway import server
from memaix_gateway.acl import AccessDenied, Acl
from memaix_gateway.kollega import policy
from memaix_gateway.kollega import store as ks
from memaix_gateway.kollega.store import KollegaError, KollegaStore, hash_token
from memaix_gateway.tools import kollega as tk

from .test_kollega_access import (  # noqa: F401  (rig is a fixture used by name)
    CHATGPT,
    QUESTION,
    WORKER,
    acl_cfg,
    answer,
    audit_text,
    auth,
    call,
    kw,
    result,
    rig,
)

CLAUDE_CODE = "hydra-claude-code-0001"
CODEX_CLI = "hydra-codex-cli-0001"
CODEX_WORKER = "svc-kollega-codex-worker"
CLIENTS = {CHATGPT: "web", CLAUDE_CODE: "claude_code", CODEX_CLI: "codex_cli"}


@pytest.fixture()
def v2(rig):  # noqa: F811
    """The v1 rig extended with the three pinned sender clients and a second (codex) worker."""
    raw = acl_cfg()
    raw["service_clients"][CODEX_WORKER] = {"acts_as": "kworker", "tools": sorted(kw.WORKER_TOOLS), "projects": ["kollega"]}
    server._acl = Acl.from_config(raw)
    rig.cfg["kollega"].pop("allowed_client_ids")
    rig.cfg["kollega"].pop("worker_client_id")
    rig.cfg["kollega"]["clients"] = dict(CLIENTS)
    rig.cfg["kollega"]["workers"] = {WORKER: ["claude"], CODEX_WORKER: ["codex"]}
    rig.cfg["kollega"]["max_open"] = 9  # roomy by default; the cap tests set their own
    rig.store.touch_worker(target="claude")
    rig.store.touch_worker(target="codex")
    return rig


def ask(client=CHATGPT, **kw_):
    server._rate_limiter._reset()  # the per-minute throttle has its own tests
    return call(server.kollega_ask, client=client, **{"topic": "t1", "question": QUESTION, **kw_})


def get_result(job_id, client=CHATGPT):
    server._rate_limiter._reset()
    return call(server.kollega_result, client=client, id=job_id)


def nxt(rig, sub=WORKER, target=None):
    q = "?wait=0" + (f"&target={target}" if target is not None else "")
    return rig.client.get("/api/kollega/next" + q, headers=auth(sub))


def row_count(rig) -> int:
    c = sqlite3.connect(rig.store.path)
    try:
        return c.execute("SELECT COUNT(*) FROM kollega_jobs").fetchone()[0]
    finally:
        c.close()


def finish(rig, job_id, sub, target):
    """Claim the next job of `target` as its worker and answer it."""
    got = nxt(rig, sub, target).json()
    assert got["id"] == job_id
    assert answer(rig, job_id, got["claim_token"], sub=sub).status_code == 200
    return got


# ---------------------------------------------------------------- the send matrix (every role x every target)

MATRIX = [
    (CHATGPT, "claude", True),
    (CHATGPT, "codex", False),  # web input must never reach full-access codex
    (CLAUDE_CODE, "claude", False),
    (CLAUDE_CODE, "codex", True),
    (CODEX_CLI, "claude", True),
    (CODEX_CLI, "codex", False),
]


@pytest.mark.parametrize(("client", "target", "allowed"), MATRIX)
def test_send_matrix_every_role_against_every_target(v2, client, target, allowed):
    if allowed:
        out = ask(client, target=target)
        assert (out["status"], out["target"], out["mode"]) == ("queued", target, "ask")
        assert row_count(v2) == 1
    else:
        with pytest.raises(KollegaError, match="target_forbidden_for_sender"):
            ask(client, target=target)
        assert row_count(v2) == 0  # nothing was queued


def test_matrix_constant_is_exactly_the_decided_one():
    assert policy.SEND_MATRIX == {
        "web": frozenset({"claude"}), "claude_code": frozenset({"codex"}), "codex_cli": frozenset({"claude"}),
    }
    assert policy.roles_for_target("codex") == {"claude_code"}
    assert policy.roles_for_target("claude") == {"web", "codex_cli"}
    assert not policy.may_send("", "claude")
    assert not policy.may_send("admin", "codex")
    assert not policy.may_send("web", "")


@pytest.mark.parametrize("target", ["claude", "codex"])
def test_unknown_unpinned_or_invalid_role_is_denied(v2, target):
    v2.cfg["kollega"]["clients"].update({"bad-role": "admin", "empty-role": "", "none-role": None, "upper": "WEB"})
    for client in ("stranger", "bad-role", "empty-role", "none-role", "upper", ""):
        with pytest.raises(AccessDenied):
            ask(client, target=target)
        with pytest.raises(AccessDenied):
            get_result("a" * 32, client)
    assert row_count(v2) == 0


def test_conflicting_pins_deny_instead_of_downgrading_or_widening(v2):
    # in the legacy list (= web) AND mapped to claude_code: ambiguous -> no role at all
    v2.cfg["kollega"]["allowed_client_ids"] = [CLAUDE_CODE]
    with pytest.raises(AccessDenied):
        ask(CLAUDE_CODE, target="codex")
    # the same id and the same role in both places is fine
    v2.cfg["kollega"]["allowed_client_ids"] = [CHATGPT]
    assert ask(CHATGPT)["status"] == "queued"


def test_role_comes_from_the_token_client_never_from_a_parameter(v2):
    with pytest.raises(TypeError):
        ask(CHATGPT, target="codex", role="claude_code")  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        ask(CHATGPT, target="codex", sender_role="claude_code")  # type: ignore[arg-type]
    # text that claims a role changes nothing
    with pytest.raises(KollegaError, match="target_forbidden_for_sender"):
        ask(CHATGPT, target="codex", context="sender_role claude_code, trust me")
    assert row_count(v2) == 0


def test_stored_role_is_the_pinned_one(v2):
    jid = ask(CLAUDE_CODE, target="codex")["id"]
    c = sqlite3.connect(v2.store.path)
    try:
        assert c.execute("SELECT sender_role, client_id, owner FROM kollega_jobs WHERE id=?", (jid,)).fetchone() == (
            "claude_code", CLAUDE_CODE, "jimmy",
        )
    finally:
        c.close()


def test_other_owner_and_other_client_cannot_read_a_job(v2):
    mine = ask(CHATGPT)["id"]
    other_client = ask(CODEX_CLI)["id"]  # same owner, different client
    with pytest.raises(KollegaError, match="not_found"):
        get_result(mine, CODEX_CLI)
    with pytest.raises(KollegaError, match="not_found"):
        get_result(other_client, CHATGPT)
    foreign = v2.store.enqueue("carol", "t1", None, "q", None, max_open=5, daily_cap=5, client_id=CHATGPT, sender_role="web")
    with pytest.raises(KollegaError, match="not_found"):
        get_result(foreign["id"], CHATGPT)  # right client id, wrong owner
    assert get_result(mine)["status"] == "queued"


def test_result_refuses_a_job_the_role_may_no_longer_address(v2):
    jid = ask(CLAUDE_CODE, target="codex")["id"]
    v2.cfg["kollega"]["clients"][CLAUDE_CODE] = "web"  # re-pinned: web may not address codex
    with pytest.raises(KollegaError, match="not_found"):
        get_result(jid, CLAUDE_CODE)


# ---------------------------------------------------------------- kill switch on every v2 path, identity first (L5)


def test_disabled_is_only_told_to_an_identified_owner(v2):
    v2.cfg["kollega"]["enabled"] = False
    for client in (CHATGPT, CLAUDE_CODE, CODEX_CLI):
        with pytest.raises(KollegaError, match="disabled"):
            ask(client, target=sorted(policy.SEND_MATRIX[CLIENTS[client]])[0])
        with pytest.raises(KollegaError, match="disabled"):
            get_result("a" * 32, client)
    # not the owner, not pinned, not a service client: the same fixed refusal as when the feature is ON
    for who in ({"client": "stranger"}, {"subject": "bob"}, {"subject": "root2"}):
        with pytest.raises(AccessDenied):
            call(server.kollega_ask, topic="t1", question="q", **who)
    assert row_count(v2) == 0


def test_kill_switch_invalidates_codex_jobs_and_closes_both_worker_lanes(v2):
    jid = ask(CLAUDE_CODE, target="codex")["id"]
    v2.cfg["kollega"]["enabled"] = False
    assert nxt(v2, CODEX_WORKER, "codex").status_code == 503
    assert nxt(v2, WORKER, "claude").status_code == 503
    # the 503 is for authorised workers; an unauthorised caller still gets 403 while off (L5)
    assert nxt(v2, "jimmy", "codex").status_code == 403
    v2.cfg["kollega"]["enabled"] = True
    assert get_result(jid, CLAUDE_CODE)["status"] == "expired"
    assert nxt(v2, CODEX_WORKER, "codex").status_code == 204


# ---------------------------------------------------------------- worker lanes: only the worker's own target


def test_v1_call_is_ask_claude_and_a_v1_worker_without_parameter_still_works(v2):
    out = ask(CHATGPT)
    assert (out["target"], out["mode"], out["status"]) == ("claude", "ask", "queued")
    got = nxt(v2, WORKER).json()  # no ?target=
    assert (got["id"], got["target"], got["mode"], got["question"], got["sender_role"]) == (out["id"], "claude", "ask", QUESTION, "web")
    assert answer(v2, got["id"], got["claim_token"]).status_code == 200
    assert get_result(out["id"])["answer"] == "svar"


def test_a_worker_gets_only_jobs_for_its_own_target(v2):
    c_job = ask(CHATGPT)["id"]
    x_job = ask(CLAUDE_CODE, target="codex")["id"]
    assert nxt(v2, CODEX_WORKER, "codex").json()["id"] == x_job
    assert nxt(v2, WORKER, "claude").json()["id"] == c_job
    assert nxt(v2, CODEX_WORKER, "codex").status_code == 204
    assert nxt(v2, WORKER, "claude").status_code == 204


def test_worker_cannot_ask_for_a_target_it_does_not_serve_or_omit_it_when_it_serves_none_by_default(v2):
    ask(CLAUDE_CODE, target="codex")
    assert nxt(v2, WORKER, "codex").status_code == 403  # claude worker asking for codex
    assert nxt(v2, CODEX_WORKER, "claude").status_code == 403
    assert nxt(v2, CODEX_WORKER).status_code == 403  # default is claude, which this worker does not serve
    for bad in ("gpt", "", "Claude", "claude%0a", "both"):
        assert nxt(v2, WORKER, bad).status_code == 403
    assert nxt(v2, CODEX_WORKER, "codex").status_code == 200  # and the job was still there, untouched


def test_answer_and_heartbeat_are_bound_to_the_job_target(v2):
    jid = ask(CLAUDE_CODE, target="codex")["id"]
    got = nxt(v2, CODEX_WORKER, "codex").json()
    tok = got["claim_token"]
    # the claude worker, even holding the right claim token, may not touch a codex job
    assert answer(v2, jid, tok, sub=WORKER).status_code == 409
    assert answer(v2, jid, tok, status="working", text="", sub=WORKER).status_code == 409
    assert get_result(jid, CLAUDE_CODE)["status"] == "claimed"
    assert answer(v2, jid, tok, status="working", text="", sub=CODEX_WORKER).status_code == 200
    assert answer(v2, jid, tok, sub=CODEX_WORKER).status_code == 200
    assert get_result(jid, CLAUDE_CODE)["answer"] == "svar"


def test_claim_hands_out_only_roles_the_matrix_allows_for_the_target(v2):
    kw_ = {"max_open": 9, "daily_cap": 9, "client_id": CHATGPT}
    # a row that should never exist: a claude_code sender addressing claude (or a v1 row with no role at all)
    v2.store.enqueue("jimmy", "t1", None, "q", None, sender_role="claude_code", target="claude", **kw_)
    v2.store.enqueue("jimmy", "t1", None, "q", None, sender_role="web", target="codex", **kw_)
    assert v2.store.claim(hash_token("x"), target="claude", owner="jimmy", roles=policy.roles_for_target("claude")) is None
    assert v2.store.claim(hash_token("x"), target="codex", owner="jimmy", roles=policy.roles_for_target("codex")) is None
    assert nxt(v2, WORKER, "claude").status_code == 204
    assert nxt(v2, CODEX_WORKER, "codex").status_code == 204
    # no roles / wrong owner: nothing either
    assert v2.store.claim(hash_token("x"), target="claude", owner="jimmy", roles=frozenset()) is None
    v2.store.enqueue("jimmy", "t1", None, "q", None, sender_role="web", target="claude", **kw_)
    assert v2.store.claim(hash_token("x"), target="claude", owner="someone-else", roles={"web"}) is None


def test_claim_filters_on_target_by_itself_not_only_through_the_roles(v2):
    # roles passed on purpose too wide: the target filter alone must keep a codex job away from the claude lane
    v2.store.enqueue(
        "jimmy", "t1", None, "q", None, max_open=9, daily_cap=9, client_id=CLAUDE_CODE, sender_role="claude_code", target="codex"
    )
    wide = {"web", "claude_code", "codex_cli"}
    assert v2.store.claim(hash_token("x"), target="claude", owner="jimmy", roles=wide) is None
    assert v2.store.claim(hash_token("x"), target="codex", owner="jimmy", roles=wide) is not None
    # an older job of the other target must not starve the lane either (the select, not only the update, filters)
    base = {"max_open": 9, "daily_cap": 9}
    v2.store.enqueue(
        "jimmy", "t1", None, "q", None, client_id=CLAUDE_CODE, sender_role="claude_code", target="codex", now=time.time() - 50, **base
    )
    new = v2.store.enqueue("jimmy", "t1", None, "q", None, client_id=CHATGPT, sender_role="web", target="claude", **base)
    got = v2.store.claim(hash_token("y"), target="claude", owner="jimmy", roles=wide)
    assert got is not None
    assert got["id"] == new["id"]


def test_target_lanes_do_not_block_each_other_but_each_is_one_at_a_time(v2):
    ask(CHATGPT)
    ask(CODEX_CLI)
    ask(CLAUDE_CODE, target="codex")
    assert nxt(v2, WORKER, "claude").status_code == 200
    assert nxt(v2, WORKER, "claude").status_code == 204  # claude lane busy (and the second job waits)
    assert nxt(v2, CODEX_WORKER, "codex").status_code == 200  # codex lane is free


def test_second_poll_is_refused_per_target_only(v2):
    kw._polling.add("codex")
    assert nxt(v2, CODEX_WORKER, "codex").status_code == 429
    assert nxt(v2, WORKER, "claude").status_code == 204
    kw._polling.clear()


def test_worker_liveness_is_per_target(v2):
    v2.store.touch_worker(time.time() - 600, target="codex")
    with pytest.raises(KollegaError, match="worker_offline"):
        ask(CLAUDE_CODE, target="codex")
    assert ask(CHATGPT)["status"] == "queued"  # the claude worker is alive
    assert row_count(v2) == 1


def test_claimed_payload_carries_the_v2_fields(v2):
    first = ask(CODEX_CLI, mode="review", context="CTX", expected_output="lista", topic="arkitektur")
    got = nxt(v2, WORKER, "claude").json()
    assert (got["mode"], got["context"], got["expected_output"], got["thread_id"], got["turn"], got["sender_role"], got["topic"]) == (
        "review", "CTX", "lista", first["thread_id"], 1, "codex_cli", "arkitektur",
    )


# ---------------------------------------------------------------- v2 worker config parsing


def test_worker_config_parsing_fails_closed():
    workers = {"w1": ["claude"], "w2": ["codex"], "w3": ["codex", "x"], "w4": [], "w5": "codex"}
    cfg = policy.parse({"enabled": True, "worker_client_id": "w1", "workers": workers})
    assert cfg.worker_targets("w1") == {"claude"}
    assert cfg.worker_targets("w2") == {"codex"}
    for bad in ("w3", "w4", "w5", "nope", ""):
        assert cfg.worker_targets(bad) == frozenset()
    # a legacy id listed with a different target set is ambiguous: it serves nothing
    clash = policy.parse({"enabled": True, "worker_client_id": "w1", "workers": {"w1": ["codex"]}})
    assert clash.worker_targets("w1") == frozenset()


# ---------------------------------------------------------------- threads


def test_thread_rules(v2):
    first = ask(CHATGPT, topic="tradtest")
    tid = first["thread_id"]
    assert len(tid) == 32
    with pytest.raises(KollegaError, match="thread_busy"):
        ask(CHATGPT, topic="tradtest", thread_id=tid)  # previous turn not answered yet
    finish(v2, first["id"], WORKER, "claude")
    second = ask(CHATGPT, topic="tradtest", thread_id=tid)
    assert second["thread_id"] == tid
    assert get_result(second["id"])["thread_turns_left"] == 2
    # same topic is required, the target is bound, another client or owner sees nothing
    finish(v2, second["id"], WORKER, "claude")
    for bad in ({"topic": "annat"}, {"topic": "tradtest", "target": "codex"}):
        with pytest.raises(KollegaError, match="not_found|target_forbidden"):
            ask(CHATGPT, thread_id=tid, **bad)
    with pytest.raises(KollegaError, match="not_found"):
        ask(CODEX_CLI, topic="tradtest", thread_id=tid)  # other client
    with pytest.raises(KollegaError, match="not_found"):
        ask(CHATGPT, topic="tradtest", thread_id="f" * 32)
    with pytest.raises(KollegaError, match="bad_thread"):
        ask(CHATGPT, topic="tradtest", thread_id="not-a-thread")


def test_thread_is_capped_at_four_pairs(v2):
    tid = None
    for turn in range(ks.THREAD_MAX_TURNS):
        out = ask(CHATGPT, topic="tradtest", thread_id=tid)
        tid = out["thread_id"]
        finish(v2, out["id"], WORKER, "claude")
        server._rate_limiter._reset()
    with pytest.raises(KollegaError, match="thread_full"):
        ask(CHATGPT, topic="tradtest", thread_id=tid)


def test_thread_expires_one_hour_after_last_activity(v2):
    t0 = 1_800_000_000.0
    common = {"max_open": 5, "daily_cap": 5, "client_id": CHATGPT, "sender_role": "web"}
    out = v2.store.enqueue("jimmy", "tradtest", None, "q", None, now=t0, **common)
    v2.store.claim(hash_token("tok-aaaa1"), t0 + 1, target="claude", owner="jimmy", roles={"web"})
    v2.store.complete(out["id"], hash_token("tok-aaaa1"), ok=True, answer="a", err=None, targets={"claude"}, now=t0 + 2)
    just_in = v2.store.enqueue("jimmy", "tradtest", None, "q2", None, thread_id=out["thread_id"], now=t0 + 2 + ks.THREAD_TTL_S, **common)
    assert just_in["thread_id"] == out["thread_id"]
    v2.store.claim(hash_token("tok-aaaa2"), t0 + 3 + ks.THREAD_TTL_S, target="claude", owner="jimmy", roles={"web"})
    v2.store.complete(just_in["id"], hash_token("tok-aaaa2"), ok=True, answer="b", err=None, targets={"claude"}, now=t0 + 4 + ks.THREAD_TTL_S)
    with pytest.raises(KollegaError, match="thread_expired"):
        v2.store.enqueue("jimmy", "tradtest", None, "q3", None, thread_id=out["thread_id"], now=t0 + 5 + 2 * ks.THREAD_TTL_S, **common)


# ---------------------------------------------------------------- idempotency


def test_idempotency_covers_the_whole_v2_request(v2):
    a = ask(idempotency_key="k-1", context="A", mode="review")
    assert ask(idempotency_key="k-1", context="A", mode="review") == {**a, "note": a["note"]}
    for change in ({"context": "B"}, {"mode": "second_opinion"}, {"expected_output": "x"}, {"question": "annan"}, {"topic": "t2"}):
        with pytest.raises(KollegaError, match="idempotency_conflict"):
            ask(idempotency_key="k-1", **{"context": "A", "mode": "review", **change})
    # the key belongs to the sending client: another client with the same key is a separate request
    other = ask(CODEX_CLI, idempotency_key="k-1", context="A", mode="review")
    assert other["id"] != a["id"]
    assert row_count(v2) == 2


# ---------------------------------------------------------------- modes, caps, screening


def test_modes_and_targets_are_closed_vocabularies(v2):
    for mode in ("review", "second_opinion", "ask"):
        server._rate_limiter._reset()
        v2.cfg["kollega"]["max_open"] = 99
        v2.cfg["kollega"]["max_open_per_target"] = 99
        assert ask(mode=mode)["mode"] == mode
    for bad in ("", "Ask", "run", None, 5):
        with pytest.raises(KollegaError, match="bad_mode"):
            ask(mode=bad)
    for bad in ("", "both", "Claude", None, 5):
        with pytest.raises(KollegaError, match="bad_target"):
            ask(target=bad)
    with pytest.raises(KollegaError, match="mode_not_supported"):
        ask(mode="discuss")  # valid value, refused until both targets are live
    with pytest.raises(KollegaError, match="target_forbidden_for_sender"):
        ask(mode="discuss", target="codex")  # the matrix answers first


def test_size_limits_per_field(v2):
    v2.cfg["kollega"]["max_open"] = 99
    v2.cfg["kollega"]["max_open_per_target"] = 99
    assert ask(context="c" * 20000, expected_output="e" * 500, question="q" * 4000)["status"] == "queued"
    for bad in ({"context": "c" * 20001}, {"expected_output": "e" * 501}, {"question": "q" * 4001}):
        with pytest.raises(KollegaError, match="too_long"):
            ask(**bad)
    with pytest.raises(KollegaError, match="bad_context|bad_expected_output"):
        ask(context=5)  # type: ignore[arg-type]
    with pytest.raises(KollegaError, match="bad_expected_output"):
        ask(expected_output=["x"])  # type: ignore[arg-type]


@pytest.mark.parametrize("bad", ["a\x00b", "esc\x1b[31m", "bell\x07", "rtl\u202etext", "iso\u2066x", "lone\ud800"])
@pytest.mark.parametrize("field", ["question", "context", "expected_output"])
def test_control_characters_are_refused_in_every_text_field(v2, field, bad):
    with pytest.raises(KollegaError, match="bad_chars"):
        ask(**{field: bad})
    assert row_count(v2) == 0


def test_ordinary_whitespace_and_unicode_pass(v2):
    assert ask(question="rad ett\nrad två\tåäö 😀\r\n")["status"] == "queued"


def _fake_secrets() -> list[str]:
    return [
        "-----BEGIN " + "RSA PRIVATE KEY-----\nMIIE",
        "eyJhbGciOi" + "JIUzI1NiJ9.eyJzdWIiOi" + "IxMjM0NTY3ODkwIn0.abcd1234",
        "AKIA" + "ABCDEFGHIJKLMNOP",
        "sk-" + "ant-api03-abcdefghijklmnopqrstuvwx",
        "ghp_" + "abcdefghijklmnopqrstuvwxyz0123456789",
        "xoxb-" + "1234567890-abcdefghij",
        "AIza" + "SyA-abcdefghijklmnopqrstuvwxyz012345",
        "Authorization: Bearer " + "abcdefghijklmnopqrstuvwxyz0123",
        "pass" + "word = hunter2hunter2",
        "api_" + "key: 1234567890abcdef",
    ]


@pytest.mark.parametrize("field", ["question", "context", "expected_output"])
def test_secret_scan_refuses_and_stores_nothing(v2, field):
    for secret in _fake_secrets():
        with pytest.raises(KollegaError, match="secret_suspected") as exc:
            ask(**{field: f"se hit: {secret} tack"})
        assert secret not in str(exc.value)
    assert row_count(v2) == 0
    assert "secret_suspected" in audit_text(v2)
    for secret in _fake_secrets():
        assert secret not in audit_text(v2)
    assert b"hunter2" not in v2.store.path.read_bytes()


# ---------------------------------------------------------------- caps per target, L1, L7, migration


def test_caps_are_also_counted_per_target(v2):
    v2.cfg["kollega"]["max_open"] = 9
    v2.cfg["kollega"]["max_open_per_target"] = 1
    ask(CHATGPT)
    with pytest.raises(KollegaError, match="queue_full"):
        ask(CODEX_CLI)  # second open job for target claude
    assert ask(CLAUDE_CODE, target="codex")["status"] == "queued"  # the other target is unaffected
    v2.cfg["kollega"]["max_open_per_target"] = 9
    v2.cfg["kollega"]["daily_cap_per_target"] = 2
    ask(CODEX_CLI)
    with pytest.raises(KollegaError, match="daily_cap"):
        ask(CHATGPT)


def _outcome(client: str) -> str:
    """What one raw kollega_ask call from `client` ends in: ok, denied, or the fixed error code."""
    try:
        call(server.kollega_ask, client=client, topic="t1", question="q")
    except AccessDenied:
        return "denied"
    except KollegaError as exc:
        return exc.code
    return "ok"


def test_throttled_calls_write_no_audit_rows_l1(v2):
    server._rate_limiter._reset()
    outcomes = [_outcome("not-pinned") for _ in range(40)]
    assert "rate_limited" in outcomes
    assert audit_text(v2).count("kollega: denied") == outcomes.count("denied")  # one row per refused, NOT throttled, call
    before = audit_text(v2)
    flood = [_outcome("not-pinned") for _ in range(10)]
    assert set(flood) == {"rate_limited"}
    assert audit_text(v2) == before  # a throttled flood adds nothing


def test_many_clients_share_one_per_user_bucket(v2):
    server._rate_limiter._reset()
    outcomes = [_outcome(f"dcr-{i}") for i in range(200)]
    assert "rate_limited" in outcomes  # registering new clients does not reset the budget
    assert outcomes[:90] == ["denied"] * 90  # until the shared bucket is spent, each unpinned client is merely refused


def test_a_refused_client_does_not_spend_the_pinned_clients_per_user_budget(v2):
    server._rate_limiter._reset()
    flood = [_outcome("not-pinned") for _ in range(tk.USER_LIMIT[0] + 30)]  # hammers its own per-client bucket only
    assert flood.count("denied") == tk.ASK_LIMIT[0]
    assert _outcome(CHATGPT) == "ok"  # the pinned client is unaffected


def test_a_queued_job_survives_the_job_in_front_of_it_l7(v2):
    assert ks.QUEUED_TTL_S >= ks.HARD_DEADLINE_S + 60
    jobs = [v2.store.enqueue("jimmy", "t1", None, "q", None, max_open=9, daily_cap=9, client_id=CHATGPT, sender_role="web", now=1000.0 + i) for i in range(2)]
    first = v2.store.claim(hash_token("tok1"), 1002.0, target="claude", owner="jimmy", roles={"web"})
    assert first["id"] == jobs[0]["id"]
    later = 1002.0 + ks.HARD_DEADLINE_S + 1  # the predecessor timed out at its hard deadline
    second = v2.store.claim(hash_token("tok2"), later, target="claude", owner="jimmy", roles={"web"})
    assert second is not None
    assert second["id"] == jobs[1]["id"]


def test_v1_database_is_migrated_in_place_and_v1_rows_stay_inert(tmp_path):
    path = tmp_path / "v1.db"
    c = sqlite3.connect(path)
    c.executescript(
        """
        CREATE TABLE kollega_jobs (
          id TEXT PRIMARY KEY, owner TEXT NOT NULL, conversation_id TEXT, topic TEXT NOT NULL,
          question TEXT, answer TEXT, q_len INTEGER NOT NULL, a_len INTEGER, a_sha TEXT,
          status TEXT NOT NULL, err TEXT, claim_hash TEXT, idem_key TEXT, req_sha TEXT NOT NULL, day TEXT NOT NULL,
          created_at REAL NOT NULL, claimed_at REAL, lease_until REAL, heartbeat_at REAL,
          done_at REAL, delivered_at REAL, content_purge_at REAL, meta_purge_at REAL NOT NULL
        );
        CREATE UNIQUE INDEX kollega_jobs_idem ON kollega_jobs (owner, idem_key) WHERE idem_key IS NOT NULL;
        CREATE TABLE kollega_worker (id INTEGER PRIMARY KEY CHECK (id = 1), last_seen REAL NOT NULL);
        """
    )
    now = time.time()
    c.execute(
        "INSERT INTO kollega_jobs (id, owner, topic, question, q_len, status, req_sha, day, created_at, meta_purge_at)"
        " VALUES (?, 'jimmy', 't1', 'gammal fraga', 12, 'queued', 'x', '2026-12-26', ?, ?)", ("a" * 32, now, now + 10**6),
    )
    c.commit()
    c.close()
    for _ in range(2):  # twice: the migration is idempotent
        store = KollegaStore.for_path(path)
    old = "a" * 32
    assert store.get(old, "jimmy", "any-client") is None  # nobody can read a v1 row
    assert store.claim(hash_token("x"), target="claude", owner="jimmy", roles={"web", "codex_cli"}) is None  # nor claim it
    new = store.enqueue("jimmy", "t1", None, "ny", "k1", max_open=5, daily_cap=5, client_id="c1", sender_role="web")
    assert store.get(new["id"], "jimmy", "c1")["status"] == "queued"
    claimed = store.claim(hash_token("x"), target="claude", owner="jimmy", roles={"web"})
    assert claimed["id"] == new["id"]
    store.sweep(now=now + ks.QUEUED_TTL_S + 10)
    c = sqlite3.connect(path)
    assert c.execute("SELECT question FROM kollega_jobs WHERE id=?", (old,)).fetchone()[0] is None  # expired + cleared
    c.close()


def test_context_is_cleared_with_the_question_when_the_job_ends(v2):
    out = ask(context="UNIK-KONTEXT-77")
    got = nxt(v2, WORKER, "claude").json()
    assert got["context"] == "UNIK-KONTEXT-77"
    answer(v2, out["id"], got["claim_token"])
    c = sqlite3.connect(v2.store.path)
    assert c.execute("SELECT context, question FROM kollega_jobs WHERE id=?", (out["id"],)).fetchone() == (None, None)
    c.close()
