# SPDX-License-Identifier: AGPL-3.0-or-later
"""RBAC proof (AGENTS.md section 6) and the REST chain for the kollegarelä.

MCP side: only the configured owner user, through the pinned client, with an explicit owner grant on the project
``kollega``, with the kill switch on. Everything else is refused. REST side: only the pinned service client."""

from __future__ import annotations

import time
from types import SimpleNamespace

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from mcp import types
from mcp.server.auth.middleware.auth_context import auth_context_var
from mcp.server.auth.middleware.bearer_auth import AuthenticatedUser
from mcp.server.auth.provider import AccessToken
from starlette.applications import Starlette
from starlette.testclient import TestClient

from memaix_gateway import config, server
from memaix_gateway.acl import AccessDenied, Acl
from memaix_gateway.auth.token import HydraTokenVerifier
from memaix_gateway.kollega import policy
from memaix_gateway.kollega.store import KollegaError, KollegaStore, hash_token
from memaix_gateway.safety.audit import AuditLog
from memaix_gateway.tools import kollega as tk
from memaix_gateway.web import routes as web_routes_mod
from memaix_gateway.web.api import kollega_worker as kw

CHATGPT = "hydra-chatgpt-0001"
WORKER = "svc-kollega-worker-0001"
ISS = AUD = "https://mcp.example.test"
_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
QUESTION = "HEMLIG-FRAGETEXT-4711"

PINS = ((CHATGPT, "web"),)  # the pinning of the default rig, as claim() wants it

ON = {"enabled": True, "owner_user": "jimmy", "allowed_client_ids": [CHATGPT], "worker_client_id": WORKER}


def acl_cfg() -> dict:
    return {
        "users": {
            "jimmy": {"admin": True, "oauth_subjects": ["jimmy"], "grants": {"kollega": "owner"}},
            "root2": {"admin": True, "oauth_subjects": ["root2"], "grants": {}},
            "carol": {"oauth_subjects": ["carol"], "grants": {"kollega": "owner"}},
            "bob": {"oauth_subjects": ["bob"], "grants": {"kollega": "reader"}},
            "nobody": {"oauth_subjects": ["nobody"], "grants": {}},
            "kworker": {"grants": {"kollega": "collaborator"}},
            "kreader": {"grants": {"kollega": "reader"}},
        },
        "projects": {"kollega": {}, "other": {"vault": "/tmp/o"}},
        "service_clients": {
            WORKER: {"acts_as": "kworker", "tools": sorted(kw.WORKER_TOOLS), "projects": ["kollega"]},
            "svc-extra-tool": {"acts_as": "kworker", "tools": [*sorted(kw.WORKER_TOOLS), "whoami"], "projects": ["kollega"]},
            "svc-extra-proj": {"acts_as": "kworker", "tools": sorted(kw.WORKER_TOOLS), "projects": ["kollega", "other"]},
            "svc-admin": {"acts_as": "root2", "tools": sorted(kw.WORKER_TOOLS), "projects": ["kollega"]},
            "svc-reader": {"acts_as": "kreader", "tools": sorted(kw.WORKER_TOOLS), "projects": ["kollega"]},
            "svc-poll-only": {"acts_as": "kworker", "tools": [kw.POLL_TOOL], "projects": ["kollega"]},
            "svc-as-owner": {"acts_as": "jimmy", "tools": ["kollega_ask", "kollega_result"], "projects": ["kollega"]},
        },
    }


@pytest.fixture()
def rig(monkeypatch, tmp_path):
    acl = Acl.from_config(acl_cfg())
    AuditLog._clear_instances()
    audit = AuditLog.for_path(tmp_path / "audit.db")
    cfg = {"kollega": dict(ON)}
    monkeypatch.setattr(server, "_acl", acl)
    monkeypatch.setattr(server, "_audit", audit)
    monkeypatch.setattr(server, "_kollega_store", None)
    monkeypatch.setenv("MEMAIX_KOLLEGA_DB", str(tmp_path / "k.db"))
    monkeypatch.setenv("MEMAIX_TRANSPORT", "http")
    monkeypatch.setattr(config, "load", lambda: {"memaix": cfg, "acl": {}, "brand": {}})
    server._rate_limiter._reset()
    kw._polling.clear()
    verifier = HydraTokenVerifier("http://jwks.invalid/jwks.json", ISS, [AUD, AUD + "/"])
    verifier._jwks_client = SimpleNamespace(get_signing_key_from_jwt=lambda t: SimpleNamespace(key=_KEY.public_key()))
    monkeypatch.setattr(server.mcp, "_token_verifier", verifier, raising=False)
    store = server._get_kollega()
    store.touch_worker()
    return SimpleNamespace(
        cfg=cfg, store=store, audit=audit, client=TestClient(Starlette(routes=web_routes_mod.web_routes)), tmp=tmp_path,
    )


def as_caller(subject: str, client_id: str = CHATGPT):
    tok = AccessToken(token="t", client_id=client_id, scopes=[], subject=subject)
    return auth_context_var.set(AuthenticatedUser(tok))


def call(fn, *, subject="jimmy", client=CHATGPT, **kwargs):
    reset = as_caller(subject, client)
    try:
        return fn(**kwargs)
    finally:
        auth_context_var.reset(reset)


def ask(**kw_):
    return call(server.kollega_ask, **{"topic": "t1", "question": QUESTION, **kw_})


def result(job_id, **kw_):
    return call(server.kollega_result, id=job_id, **kw_)


def audit_text(rig) -> str:
    return str([tuple(r) for r in rig.audit._conn.execute("SELECT user, project, tool, ok, detail FROM audit").fetchall()])


# ---------------------------------------------------------------- MCP: RBAC proof


def test_owner_through_pinned_client_can_ask_and_fetch(rig):
    out = ask()
    assert out["status"] == "queued"
    assert len(out["id"]) == 32
    assert result(out["id"])["status"] == "queued"


def test_ask_returns_at_once_without_waiting(rig):
    start = time.monotonic()
    ask()
    assert time.monotonic() - start < 2


@pytest.mark.parametrize("fn", ["ask", "result"])
@pytest.mark.parametrize(
    "who",
    [
        {"client": "some-other-dcr-client"},  # right user, wrong client (DCR / Claude.ai)
        {"client": ""},  # token without client id
        {"subject": "root2"},  # another admin: implicit owner everywhere, still refused
        {"subject": "carol"},  # explicit owner grant, but not the configured owner
        {"subject": "bob"},  # reader
        {"subject": "nobody"},  # no grant
    ],
)
def test_everyone_else_is_denied(rig, fn, who):
    job = rig.store.enqueue("jimmy", "t1", None, "q", None, max_open=5, daily_cap=5, client_id=CHATGPT, sender_role="web")
    with pytest.raises(AccessDenied):
        if fn == "ask":
            ask(**who)
        else:
            result(job["id"], **who)
    assert rig.store.get(job["id"], "jimmy", CHATGPT)["status"] == "queued"


@pytest.mark.parametrize("ids", [[], None, "chatgpt", [""], [1, None]])
def test_pinning_is_mandatory_and_empty_list_means_off(rig, ids):
    rig.cfg["kollega"]["allowed_client_ids"] = ids
    for fn in (ask, lambda: result("a" * 32)):
        with pytest.raises(AccessDenied):
            fn()


def test_admin_without_explicit_grant_is_denied_even_when_configured_owner(rig):
    server._acl.users["jimmy"]["grants"] = {}
    with pytest.raises(AccessDenied):
        ask()


def test_service_client_acting_as_the_owner_is_denied(rig):
    with pytest.raises(AccessDenied):
        call(server.kollega_ask, subject="svc-as-owner", client="svc-as-owner", topic="t1", question="q")


def test_other_project_and_disabled_owner_are_denied(rig):
    with pytest.raises(AccessDenied):
        ask(project="other")
    server._acl.users["jimmy"]["disabled"] = True
    with pytest.raises(AccessDenied):
        ask()


def test_result_of_foreign_or_missing_job_is_the_same_error(rig):
    foreign = rig.store.enqueue("carol", "t1", None, "q", None, max_open=5, daily_cap=5, client_id=CHATGPT, sender_role="web")
    with pytest.raises(KollegaError, match="not_found"):
        result(foreign["id"])
    with pytest.raises(KollegaError, match="not_found"):
        result("f" * 32)


@pytest.mark.parametrize("bad", ["", "A" * 32, "a" * 31, "a" * 32 + "\n", "../etc/passwd", None, 12])
def test_result_id_must_be_32_lowercase_hex(rig, bad):
    with pytest.raises(KollegaError, match="not_found"):
        result(bad)


# ---------------------------------------------------------------- MCP: kill switch on every path


@pytest.mark.parametrize("flag", [False, "true", "yes", 1, None, "missing"])
def test_kill_switch_only_real_true_enables(rig, flag):
    if flag == "missing":
        rig.cfg["kollega"].pop("enabled")
    else:
        rig.cfg["kollega"]["enabled"] = flag
    with pytest.raises(KollegaError, match="disabled"):
        ask()
    with pytest.raises(KollegaError, match="disabled"):
        result("a" * 32)


def test_switch_off_invalidates_open_jobs_and_blocks_all_four_paths(rig):
    queued = ask()["id"]
    rig.cfg["kollega"]["enabled"] = False
    with pytest.raises(KollegaError, match="disabled"):
        result(queued)
    assert rig.store.get(queued, "jimmy", CHATGPT)["status"] == "expired"
    tok = {"Authorization": f"Bearer {mint(WORKER)}"}
    assert rig.client.get("/api/kollega/next?wait=0", headers=tok).status_code == 503
    body = {"claim_token": "x" * 10, "status": "ok", "answer": "a"}
    assert rig.client.post(f"/api/kollega/answer/{queued}", headers=tok, json=body).status_code == 503


def test_switch_off_after_claim_makes_the_answer_unacceptable(rig):
    job_id = ask()["id"]
    tok = {"Authorization": f"Bearer {mint(WORKER)}"}
    claimed = rig.client.get("/api/kollega/next?wait=0", headers=tok).json()
    rig.cfg["kollega"]["enabled"] = False
    body = {"claim_token": claimed["claim_token"], "status": "ok", "answer": "a"}
    assert rig.client.post(f"/api/kollega/answer/{job_id}", headers=tok, json=body).status_code == 503
    rig.cfg["kollega"]["enabled"] = True  # flipped back on: the job was invalidated, it does not come back
    assert rig.client.post(f"/api/kollega/answer/{job_id}", headers=tok, json=body).status_code == 409


# ---------------------------------------------------------------- MCP: input, caps, privacy


@pytest.mark.parametrize("topic", ["", "Upper", "a b", "../x", "-lead", "a" * 41, "ok\n", "åäö"])
def test_topic_must_fullmatch(rig, topic):
    with pytest.raises(KollegaError, match="bad_topic"):
        ask(topic=topic)


@pytest.mark.parametrize("conv", ["", "a b", "x" * 65, "ok\n"])
def test_conversation_id_must_fullmatch(rig, conv):
    with pytest.raises(KollegaError, match="bad_conversation"):
        ask(conversation_id=conv)


def test_question_limits(rig):
    with pytest.raises(KollegaError, match="too_long"):
        ask(question="x" * 4001)
    with pytest.raises(KollegaError, match="bad_question"):
        ask(question="   ")
    assert ask(question="x" * 4000)["status"] == "queued"


def test_open_job_cap_and_daily_cap_and_rate_limit(rig):
    rig.cfg["kollega"]["max_open"] = 2
    ask()
    ask()
    with pytest.raises(KollegaError, match="queue_full"):
        ask()
    rig.cfg["kollega"]["max_open"] = 50
    rig.cfg["kollega"]["daily_cap"] = 2
    with pytest.raises(KollegaError, match="daily_cap"):
        ask()
    server._rate_limiter._reset()
    rig.cfg["kollega"]["daily_cap"] = 50
    with pytest.raises(KollegaError, match="rate_limited"):
        for _ in range(8):
            ask()


def test_denied_mcp_calls_are_rate_limited_and_denied_calls_are_audited_one_row_each_up_to_the_throttle(rig):
    n_asks = 0
    with pytest.raises(KollegaError, match="rate_limited"):
        for _ in range(tk.ASK_LIMIT[0] + 3):
            with pytest.raises(AccessDenied):
                call(server.kollega_ask, client="not-the-pinned-client", topic="t1", question=QUESTION)
            n_asks += 1
    assert n_asks == tk.ASK_LIMIT[0]
    assert audit_text(rig).count("kollega: denied") == tk.ASK_LIMIT[0]
    with pytest.raises(KollegaError, match="rate_limited"):
        for _ in range(tk.RESULT_LIMIT[0] + 3):
            with pytest.raises(AccessDenied):
                call(server.kollega_result, client="not-the-pinned-client", id="0" * 32)


def test_worker_offline_queues_nothing(rig):
    rig.store.touch_worker(time.time() - 600)
    with pytest.raises(KollegaError, match="worker_offline"):
        ask()
    assert rig.store.claim(hash_token("x"), target="claude", owner="jimmy", roles={"web"}, pins=PINS) is None


def test_idempotency_key_binds_to_request_and_never_returns_an_answer(rig):
    a = ask(idempotency_key="k-1")
    b = ask(idempotency_key="k-1")
    assert a["id"] == b["id"]
    with pytest.raises(KollegaError, match="idempotency_conflict"):
        ask(idempotency_key="k-1", question="en annan fraga")
    cached = server._get_idempotency().get("jimmy", "kollega_ask", "k-1")
    assert cached is None  # the generic store (which keeps results forever) is never used


def test_question_text_never_reaches_audit(rig):
    ask()
    with pytest.raises(KollegaError):
        ask(topic="BAD")
    with pytest.raises(AccessDenied):
        ask(client="intruder")
    text = audit_text(rig)
    assert "kollega_ask" in text
    assert QUESTION not in text


def test_acl_project_without_vault_loads_and_none_would_not():
    acl = Acl.from_config({"users": {"u": {"grants": {"kollega": "owner"}}}, "projects": {"kollega": {}}})
    acl.enforce("u", "kollega", "owner")
    assert acl.resource("kollega", "vault") is None
    assert "kollega" in acl.visible_projects("u")


def test_tools_are_registered_as_internal_for_the_capability_check():
    from memaix_gateway.capabilities.catalog import INTERNAL_TOOLS

    assert {"kollega_ask", "kollega_result"} <= INTERNAL_TOOLS


def test_policy_parse_fails_closed():
    assert not policy.parse(None).enabled
    assert not policy.parse({"enabled": "true"}).enabled
    assert policy.parse({"enabled": True}).clients == ()
    assert policy.parse({"enabled": True, "max_open": True}).max_open == policy.DEFAULT_MAX_OPEN
    assert policy.parse({"enabled": True}).role_of("anything") == ""


def test_tool_functions_use_constant_time_compare():
    import inspect

    assert "compare_digest" in inspect.getsource(policy.same)
    assert "compare_digest" in inspect.getsource(KollegaStore.complete.__globals__["_same"])
    assert tk.NOTE  # the answer note exists


# ---------------------------------------------------------------- MCP dispatch: the worker cannot use MCP


def _mcp(subject, request):
    import asyncio

    reset = as_caller(subject, subject)
    try:
        return asyncio.run(server.mcp._mcp_server.request_handlers[type(request)](request)).root
    finally:
        auth_context_var.reset(reset)


def test_worker_service_client_has_no_mcp_tools_and_cannot_call_kollega_ask(rig):
    listed = _mcp(WORKER, types.ListToolsRequest(method="tools/list")).tools
    assert [t.name for t in listed] == []
    req = types.CallToolRequest(
        method="tools/call", params=types.CallToolRequestParams(name="kollega_ask", arguments={"topic": "t1", "question": "q"})
    )
    out = _mcp(WORKER, req)
    assert out.isError is True
    assert rig.store.claim(hash_token("x"), target="claude", owner="jimmy", roles={"web"}, pins=PINS) is None


# ---------------------------------------------------------------- REST: the bearer chain


def mint(sub, *, aud=AUD, iss=ISS, exp=3600, key=_KEY, drop_exp=False):
    claims = {"sub": sub, "iss": iss, "aud": aud, "iat": int(time.time())}
    if not drop_exp:
        claims["exp"] = int(time.time()) + exp
    return jwt.encode(claims, key, algorithm="RS256")


def auth(sub=WORKER, **kw_):
    return {"Authorization": f"Bearer {mint(sub, **kw_)}"}


def nxt(rig, sub=WORKER, wait=0, **kw_):
    return rig.client.get(f"/api/kollega/next?wait={wait}", headers=auth(sub, **kw_))


def queue_and_claim(rig):
    job_id = ask()["id"]
    got = nxt(rig).json()
    assert got["id"] == job_id
    return got


def answer(rig, job_id, token, status="ok", text="svar", sub=WORKER):
    return rig.client.post(f"/api/kollega/answer/{job_id}", headers=auth(sub), json={"claim_token": token, "status": status, "answer": text})


def test_next_is_204_when_empty_and_hands_out_a_job_with_a_token(rig):
    assert nxt(rig).status_code == 204
    job_id = ask()["id"]
    r = nxt(rig)
    assert r.status_code == 200
    body = r.json()
    assert (body["id"], body["topic"], body["question"]) == (job_id, "t1", QUESTION)
    assert len(body["claim_token"]) >= 20
    assert nxt(rig).status_code == 204  # one job at a time


@pytest.mark.parametrize("path", ["/api/kollega/next?wait=0"])
def test_no_or_bad_bearer_is_401(rig, path):
    assert rig.client.get(path).status_code == 401
    assert rig.client.get(path, headers={"Authorization": "Basic abc"}).status_code == 401
    assert rig.client.get(path, headers={"Authorization": "Bearer junk"}).status_code == 401
    assert nxt(rig, exp=-10).status_code == 401
    assert nxt(rig, drop_exp=True).status_code == 401
    assert nxt(rig, aud="https://elsewhere.example").status_code == 401
    assert nxt(rig, key=rsa.generate_private_key(public_exponent=65537, key_size=2048)).status_code == 401


@pytest.mark.parametrize(
    "sub", ["jimmy", "root2", "svc-as-owner", "svc-extra-tool", "svc-extra-proj", "svc-admin", "svc-reader", "svc-poll-only", "unknown"]
)
def test_only_the_pinned_minimal_service_client_passes(rig, sub):
    # every one of these is a valid JWT; the pinning decides
    assert nxt(rig, sub).status_code == 403
    assert answer(rig, "a" * 32, "x" * 10, sub=sub).status_code == 403


@pytest.mark.parametrize("sub", ["svc-extra-tool", "svc-extra-proj", "svc-admin", "svc-reader"])
def test_pinned_but_not_minimal_client_is_refused(rig, sub):
    rig.cfg["kollega"]["worker_client_id"] = sub
    assert nxt(rig, sub).status_code == 403


def test_poll_only_client_cannot_answer_and_missing_pin_is_off(rig):
    rig.cfg["kollega"]["worker_client_id"] = "svc-poll-only"
    assert nxt(rig, "svc-poll-only").status_code == 204
    assert answer(rig, "a" * 32, "x" * 10, sub="svc-poll-only").status_code == 403
    rig.cfg["kollega"]["worker_client_id"] = ""
    assert nxt(rig).status_code == 403  # no configured worker: refused as unauthorised, even with the feature on


def test_rate_limit_comes_before_authorisation(rig):
    codes = {nxt(rig, "jimmy").status_code for _ in range(kw.RATE_LIMIT + 3)}
    assert codes == {403, 429}


def test_second_concurrent_poll_is_refused(rig):
    kw._polling.add("claude")
    try:
        assert nxt(rig).status_code == 429
    finally:
        kw._polling.clear()
    assert nxt(rig).status_code == 204


def test_answer_happy_path_delivers_to_ask_result_and_replay_is_idempotent(rig):
    got = queue_and_claim(rig)
    r = answer(rig, got["id"], got["claim_token"])
    assert (r.status_code, r.json()["status"]) == (200, "ok")
    assert result(got["id"])["answer"] == "svar"
    assert "underlag" in result(got["id"])["note"]
    again = answer(rig, got["id"], got["claim_token"])
    assert (again.status_code, again.json()["status"]) == (200, "replay")
    assert answer(rig, got["id"], got["claim_token"], text="ANNAT").status_code == 409


def test_answer_replay_race_only_one_ok(rig):
    got = queue_and_claim(rig)
    ok = answer(rig, got["id"], got["claim_token"], text="forsta")
    other = answer(rig, got["id"], got["claim_token"], text="andra")
    assert (ok.status_code, other.status_code) == (200, 409)
    assert result(got["id"])["answer"] == "forsta"


def test_wrong_token_unknown_id_and_expired_lease_are_409_or_404(rig):
    got = queue_and_claim(rig)
    assert answer(rig, got["id"], "wrong-token-123").status_code == 409
    assert answer(rig, "b" * 32, got["claim_token"]).status_code == 409
    assert answer(rig, "B" * 32, got["claim_token"]).status_code == 404
    assert answer(rig, "a" * 32 + "x", got["claim_token"]).status_code == 404
    rig.store.sweep(now=time.time() + 10_000)
    assert answer(rig, got["id"], got["claim_token"]).status_code == 409


def test_heartbeat_and_error_status(rig):
    got = queue_and_claim(rig)
    assert answer(rig, got["id"], got["claim_token"], status="working", text="").status_code == 200
    assert answer(rig, got["id"], "wrong-token-123", status="working", text="").status_code == 409
    assert answer(rig, got["id"], got["claim_token"], status="error", text="claude_failed").status_code == 200
    out = result(got["id"])
    assert (out["status"], out["err"]) == ("failed", "claude_failed")
    assert "answer" not in out


def test_error_text_from_worker_is_not_stored_unless_a_short_code(rig):
    got = queue_and_claim(rig)
    answer(rig, got["id"], got["claim_token"], status="error", text="/Users/jimmy/secret path leaked")
    assert result(got["id"])["err"] == "error"


def test_body_rules(rig):
    got = queue_and_claim(rig)
    url = f"/api/kollega/answer/{got['id']}"
    h = auth()
    assert rig.client.post(url, headers=h, content=iter([b'{"a":1}'])).status_code == 411  # chunked
    assert rig.client.post(url, headers=h, content=b"not json").status_code == 400
    assert rig.client.post(url, headers=h, content=b"[1]").status_code == 400
    assert rig.client.post(url, headers=h, content=b"x" * (kw.MAX_BODY_BYTES + 1)).status_code == 413
    big = "ä" * (kw.MAX_ANSWER_BYTES // 2 + 1)
    assert answer(rig, got["id"], got["claim_token"], text=big).status_code == 413
    assert answer(rig, got["id"], got["claim_token"], status="bogus").status_code == 400
    assert answer(rig, got["id"], "short", status="ok").status_code == 400
    assert answer(rig, got["id"], got["claim_token"], text="x" * kw.MAX_ANSWER_BYTES).status_code == 200


def test_ok_answer_must_not_be_empty_and_job_stays_claimed(rig):
    got = queue_and_claim(rig)
    for text in ("", "   \n\t"):
        assert answer(rig, got["id"], got["claim_token"], text=text).status_code == 400
    assert rig.client.post(
        f"/api/kollega/answer/{got['id']}", headers=auth(), json={"claim_token": got["claim_token"], "status": "ok"}
    ).status_code == 400
    assert result(got["id"])["status"] == "claimed"
    assert answer(rig, got["id"], got["claim_token"], text="svar").status_code == 200


def test_worker_routes_are_not_mcp_tools_and_audit_has_no_content(rig):
    names = {t.name for t in server.mcp._tool_manager.list_tools()}
    assert not any("worker" in n or n in kw.WORKER_TOOLS for n in names)
    got = queue_and_claim(rig)
    answer(rig, got["id"], got["claim_token"], text="HEMLIGT-SVAR-9")
    text = audit_text(rig)
    assert "kollega_worker" in text
    assert "HEMLIGT-SVAR-9" not in text
    assert QUESTION not in text
    assert got["claim_token"] not in text


def test_job_store_error_codes_are_fixed():
    with pytest.raises(KollegaError) as e:
        raise KollegaError("conflict")
    assert str(e.value) == "kollega: conflict"


# ---------------------------------------------------------------- follow-up: quota per client, deny logging


def test_denied_client_acting_as_owner_does_not_burn_the_pinned_clients_quota(rig):
    for _ in range(tk.ASK_LIMIT[0] + 3):
        with pytest.raises((AccessDenied, KollegaError)):
            call(server.kollega_ask, client="claude-ai", topic="t1", question=QUESTION)
    for _ in range(tk.RESULT_LIMIT[0] + 3):
        with pytest.raises((AccessDenied, KollegaError)):
            call(server.kollega_result, client="claude-ai", id="0" * 32)
    job = ask()
    assert job["status"] == "queued"
    assert result(job["id"])["status"] in ("queued", "claimed")
    # the caps that are not rate limits still apply to the pinned client
    rig.cfg["kollega"]["max_open"] = 1
    with pytest.raises(KollegaError, match="queue_full"):
        ask()


def test_denied_rest_attempt_logs_subject_and_reason_but_no_content(rig, caplog):
    with caplog.at_level("WARNING", logger=kw.logger.name):
        assert nxt(rig, "svc-reader").status_code == 403
    msgs = [r.getMessage() for r in caplog.records if "denied" in r.getMessage()]
    assert any("subject='svc-reader'" in m for m in msgs)


def test_denied_rest_log_cannot_be_forged_with_newlines_in_subject(rig, caplog):
    with caplog.at_level("WARNING", logger=kw.logger.name):
        assert nxt(rig, "evil\nWARNING forged line").status_code == 403
    msgs = [r.getMessage() for r in caplog.records if "denied" in r.getMessage()]
    assert msgs
    assert all("\n" not in m and "\r" not in m for m in msgs)


def test_upkeep_tick_failure_logs_the_cause(monkeypatch, caplog):
    import asyncio

    from memaix_gateway.kollega import loop

    def boom(path, cfg):
        raise RuntimeError("disk gone")

    monkeypatch.setattr(loop, "tick", boom)

    async def run():
        task = asyncio.create_task(loop.purge_loop(lambda: "x", lambda: None, interval_s=3600))
        await asyncio.sleep(0.05)
        task.cancel()

    with caplog.at_level("WARNING"):
        asyncio.run(run())
    rec = [r for r in caplog.records if "upkeep tick failed" in r.getMessage()]
    assert rec
    assert rec[0].exc_info is not None
    assert "disk gone" in repr(rec[0].exc_info[1])
