# SPDX-License-Identifier: AGPL-3.0-or-later
"""Pairing for the kollegarelä: an unpinned client of the owner waits for approval in the web UI, the owner pins it to
an explicit role, and the policy matrix then treats it like a client pinned in memaix.yaml.

The web side runs with REAL signed session cookies (board/routes.py::_make_cookie), so "logged out" is proven through
the real cookie check, not a patched helper."""

from __future__ import annotations

import time
from types import SimpleNamespace

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from mcp.server.auth.middleware.auth_context import auth_context_var
from mcp.server.auth.middleware.bearer_auth import AuthenticatedUser
from mcp.server.auth.provider import AccessToken
from starlette.applications import Starlette
from starlette.testclient import TestClient

from memaix_gateway import config, server
from memaix_gateway.acl import AccessDenied, Acl
from memaix_gateway.auth.token import HydraTokenVerifier
from memaix_gateway.board import routes as board_routes
from memaix_gateway.kollega import pairing, policy
from memaix_gateway.kollega.store import KollegaError, hash_token
from memaix_gateway.safety.audit import AuditLog
from memaix_gateway.web import routes as web_routes_mod
from memaix_gateway.web.api import kollega_pairing as kp
from memaix_gateway.web.api import kollega_worker as kw

NEW = "client-new-0001"  # a freshly registered ChatGPT connection: no pin anywhere
PINNED_YAML = "client-yaml-0002"
OTHER = "client-other-0003"
MARKER = "HEMLIG-FRAGETEXT-8472"
WORKER = "svc-worker-0001"
ISS = AUD = "https://mcp.example.test"
_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)


def acl_cfg() -> dict:
    return {
        "users": {
            "jimmy": {"oauth_subjects": ["jimmy"], "grants": {"kollega": "owner"}},
            "boss": {"admin": True, "oauth_subjects": ["boss"], "grants": {"kollega": "owner"}},
            "carol": {"oauth_subjects": ["carol"], "grants": {"kollega": "owner"}},
            "bob": {"oauth_subjects": ["bob"], "grants": {"kollega": "reader"}},
            "kworker": {"grants": {"kollega": "collaborator"}},
        },
        "projects": {"kollega": {}},
        "service_clients": {WORKER: {"acts_as": "kworker", "tools": ["kollega_worker_poll", "kollega_worker_answer"], "projects": ["kollega"]}},
    }


@pytest.fixture()
def rig(monkeypatch, tmp_path):
    acl = Acl.from_config(acl_cfg())
    AuditLog._clear_instances()
    audit = AuditLog.for_path(tmp_path / "audit.db")
    cfg = {"kollega": {"enabled": True, "owner_user": "jimmy", "clients": {PINNED_YAML: "web"}, "workers": {WORKER: ["claude", "codex"]}}}
    monkeypatch.setattr(server, "_acl", acl)
    monkeypatch.setattr(server, "_audit", audit)
    monkeypatch.setattr(server, "_kollega_store", None)
    monkeypatch.setattr(web_routes_mod, "_get_acl", lambda: acl)
    monkeypatch.setenv("MEMAIX_KOLLEGA_DB", str(tmp_path / "k.db"))
    monkeypatch.setenv("MEMAIX_TRANSPORT", "http")
    monkeypatch.setenv("HYDRA_SYSTEM_SECRET", "x" * 40)
    monkeypatch.setattr(board_routes, "_ALLOWED_USERS", {"jimmy", "boss", "carol", "bob"})
    monkeypatch.setattr(config, "load", lambda: {"memaix": cfg, "acl": {}, "brand": {}})
    server._rate_limiter._reset()
    verifier = HydraTokenVerifier("http://jwks.invalid/jwks.json", ISS, [AUD, AUD + "/"])
    verifier._jwks_client = SimpleNamespace(get_signing_key_from_jwt=lambda t: SimpleNamespace(key=_KEY.public_key()))
    monkeypatch.setattr(server.mcp, "_token_verifier", verifier, raising=False)
    kw._polling.clear()
    store = server._get_kollega()
    store.touch_worker(target="claude")
    store.touch_worker(target="codex")
    http = TestClient(Starlette(routes=web_routes_mod.web_routes), base_url="http://testserver")
    return SimpleNamespace(cfg=cfg, store=store, audit=audit, http=http, tmp=tmp_path, acl=acl)


def mcp_call(fn, *, subject="jimmy", client=NEW, **kwargs):
    reset = auth_context_var.set(AuthenticatedUser(AccessToken(token="t", client_id=client, scopes=[], subject=subject)))
    try:
        return fn(**kwargs)
    finally:
        auth_context_var.reset(reset)


def ask(client=NEW, subject="jimmy", **kw):
    return mcp_call(server.kollega_ask, subject=subject, client=client, **{"topic": "t1", "question": MARKER, **kw})


def worker_next(rig, target: str = "claude"):
    """The real REST route the worker polls (JWT of the worker's service client, no long wait)."""
    now = int(time.time())
    token = jwt.encode({"sub": WORKER, "iss": ISS, "aud": AUD, "iat": now, "exp": now + 3600}, _KEY, algorithm="RS256")
    return rig.http.get(f"/api/kollega/next?wait=0&target={target}", headers={"Authorization": f"Bearer {token}"})


def login(rig, user: str = "jimmy") -> None:
    rig.http.cookies.clear()
    rig.http.cookies.set("memaix_board", board_routes._make_cookie(user))


def csrf_headers(rig, user: str = "jimmy", **extra) -> dict:
    return {"content-type": "application/json", "x-memaix-csrf": kp._csrf_token(user), **extra}


def post(rig, path: str, body: dict, headers: dict | None = None):
    return rig.http.post(f"/app/api/kollega/pairing/{path}", json=body, headers=headers if headers is not None else csrf_headers(rig))


def waiting(rig, owner: str = "jimmy") -> list[str]:
    return [p["client_id"] for p in pairing.list_pending(rig.store, owner)]


def approve(rig, role: str, client: str = NEW):
    login(rig)
    return post(rig, "approve", {"client_id": client, "role": role})


# --------------------------------------------------------------- noting a waiting client


def test_unpinned_owner_client_is_refused_as_before_and_noted_as_waiting(rig):
    with pytest.raises(AccessDenied, match="kollega: denied"):
        ask()
    assert waiting(rig) == [NEW]
    with pytest.raises(AccessDenied):
        mcp_call(server.kollega_result, id="0" * 32)
    row = pairing.list_pending(rig.store, "jimmy")[0]
    assert row["calls"] == 2
    assert row["first_seen"] <= row["last_seen"]


def test_no_question_text_is_ever_stored_for_a_waiting_client(rig):
    with pytest.raises(AccessDenied):
        ask(context=MARKER, expected_output=MARKER)
    assert waiting(rig) == [NEW]
    rig.store.sweep()
    raw = rig.store.path.read_bytes()
    for suffix in ("-wal", "-shm"):
        side = rig.store.path.with_name(rig.store.path.name + suffix)
        raw += side.read_bytes() if side.exists() else b""
    assert MARKER.encode() not in raw
    assert MARKER not in str([tuple(r) for r in rig.audit._conn.execute("SELECT * FROM audit").fetchall()])


@pytest.mark.parametrize(
    "who",
    ["other_user", "reader", "service_client", "empty_client", "feature_off", "wrong_project", "yaml_pinned_other_role"],
)
def test_only_the_owners_own_unpinned_client_is_noted(rig, who):
    if who == "feature_off":
        rig.cfg["kollega"]["enabled"] = False
    kwargs = {}
    if who == "other_user":
        kwargs = {"subject": "carol"}  # owner grant but not the configured owner
    elif who == "reader":
        kwargs = {"subject": "bob"}
    elif who == "empty_client":
        kwargs = {"client": ""}
    elif who == "wrong_project":
        kwargs = {"project": "other"}
    elif who == "service_client":
        policy_cfg = policy.load_config()
        assert not policy.may_register_pending(rig.acl, "jimmy", "kollega", NEW, True, policy_cfg)
        return
    elif who == "yaml_pinned_other_role":
        rig.cfg["kollega"]["clients"][OTHER] = "claude_code"
        kwargs = {"client": OTHER}
    with pytest.raises((AccessDenied, KollegaError)):
        ask(**kwargs)
    assert waiting(rig, "jimmy") == []
    assert waiting(rig, "carol") == []


def test_waiting_list_is_capped_and_a_known_client_still_updates(rig):
    for i in range(pairing.MAX_PENDING + 5):
        pairing.note_pending(rig.store, "jimmy", f"client-{i:03d}")
    assert len(waiting(rig)) == pairing.MAX_PENDING
    assert pairing.note_pending(rig.store, "jimmy", "client-000") is True  # already listed: counters move
    assert pairing.note_pending(rig.store, "jimmy", "client-new") is False  # a new id is dropped, nobody is evicted
    assert len(waiting(rig)) == pairing.MAX_PENDING


@pytest.mark.parametrize("bad", ["", "a b", "x" * 129, "id;drop", "id\n", "ä"])
def test_malformed_client_ids_are_never_noted(rig, bad):
    assert pairing.note_pending(rig.store, "jimmy", bad) is False
    assert waiting(rig) == []


def test_waiting_entries_expire_after_seven_days_and_cannot_be_approved(rig):
    t0 = time.time()
    pairing.note_pending(rig.store, "jimmy", NEW, now=t0)
    assert [p["client_id"] for p in pairing.list_pending(rig.store, "jimmy", now=t0 + pairing.PENDING_TTL_S - 5)] == [NEW]
    assert pairing.list_pending(rig.store, "jimmy", now=t0 + pairing.PENDING_TTL_S + 5) == []
    with pytest.raises(KollegaError) as exc:
        pairing.approve(rig.store, "jimmy", NEW, "web", "jimmy", config_ids=frozenset(), roles=policy.ROLES, now=t0 + pairing.PENDING_TTL_S + 5)
    assert exc.value.code == "not_found"


# --------------------------------------------------------------- who may use the page


def test_logged_out_is_401_through_the_real_cookie_check(rig):
    assert rig.http.get("/app/api/kollega/pairing").status_code == 401
    rig.http.cookies.set("memaix_board", "jimmy:1:forged")
    assert rig.http.get("/app/api/kollega/pairing").status_code == 401
    assert rig.http.post("/app/api/kollega/pairing/approve", json={"client_id": NEW, "role": "web"}).status_code == 401


def test_a_bearer_token_alone_is_not_a_session(rig):
    rig.http.cookies.clear()
    res = rig.http.get("/app/api/kollega/pairing", headers={"Authorization": "Bearer abc"})
    assert res.status_code == 401


@pytest.mark.parametrize("user", ["carol", "bob"])
def test_other_users_get_403_on_every_route(rig, user):
    login(rig, user)
    assert rig.http.get("/app/api/kollega/pairing").status_code == 403
    for path in ("approve", "forget", "remove"):
        res = post(rig, path, {"client_id": NEW, "role": "web"}, csrf_headers(rig, user))
        assert res.status_code == 403
    assert pairing.list_pins(rig.store, "jimmy") == []


def test_strangers_get_the_same_403_whether_the_feature_is_on_or_off(rig):
    login(rig, "carol")
    on = rig.http.get("/app/api/kollega/pairing")
    rig.cfg["kollega"]["enabled"] = False
    off = rig.http.get("/app/api/kollega/pairing")
    assert (on.status_code, on.json()) == (off.status_code, off.json()) == (403, {"error": "forbidden"})


def test_owner_without_the_explicit_grant_is_refused(rig, monkeypatch):
    monkeypatch.setattr(kp, "mfa_verified", lambda request, user: True)  # isolate the grant check from MFA
    rig.cfg["kollega"]["owner_user"] = "root"
    rig.acl.users["root"] = {"admin": True}
    board_routes._ALLOWED_USERS.add("root")
    login(rig, "root")
    assert rig.http.get("/app/api/kollega/pairing").status_code == 403  # admin is no substitute


def test_feature_off_tells_only_the_owner(rig):
    rig.cfg["kollega"]["enabled"] = False
    login(rig)
    res = rig.http.get("/app/api/kollega/pairing")
    assert (res.status_code, res.json()) == (409, {"error": "disabled"})


def test_an_admin_owner_needs_the_mfa_cookie(rig, monkeypatch):
    rig.cfg["kollega"]["owner_user"] = "boss"
    login(rig, "boss")
    assert rig.http.get("/app/api/kollega/pairing").json() == {"error": "mfa_required"}
    monkeypatch.setattr(kp, "mfa_verified", lambda request, user: True)
    assert rig.http.get("/app/api/kollega/pairing").status_code == 200


def test_owner_sees_waiting_clients(rig):
    with pytest.raises(AccessDenied):
        ask()
    login(rig)
    data = rig.http.get("/app/api/kollega/pairing").json()
    assert [p["client_id"] for p in data["pending"]] == [NEW]
    assert data["roles"] == ["web", "claude_code", "codex_cli"]
    assert "no-store" in rig.http.get("/app/api/kollega/pairing").headers["cache-control"]


# --------------------------------------------------------------- CSRF


def test_csrf_blocks_every_mutation(rig):
    pairing.note_pending(rig.store, "jimmy", NEW)
    login(rig)
    body = {"client_id": NEW, "role": "web"}
    good = csrf_headers(rig)
    bad = [
        {k: v for k, v in good.items() if k != "x-memaix-csrf"},  # no token
        {**good, "x-memaix-csrf": "0" * 40},  # wrong token
        {**good, "x-memaix-csrf": kp._csrf_token("carol")},  # another user's token
        {**good, "origin": "https://evil.example"},  # cross-site
        {**good, "content-type": "text/plain"},  # not JSON
    ]
    for headers in bad:
        assert rig.http.post("/app/api/kollega/pairing/approve", content=b'{"client_id":"%s","role":"web"}' % NEW.encode(), headers=headers).status_code == 403
    assert pairing.list_pins(rig.store, "jimmy") == []
    ok = rig.http.post("/app/api/kollega/pairing/approve", json=body, headers={**good, "origin": "http://testserver"})
    assert ok.status_code == 200


@pytest.mark.parametrize("path", ["forget", "remove"])
def test_forget_and_remove_also_need_the_csrf_token(rig, path):
    pairing.note_pending(rig.store, "jimmy", NEW)
    approve(rig, "web")
    pairing.note_pending(rig.store, "jimmy", OTHER)
    login(rig)
    no_token = {"content-type": "application/json"}
    assert post(rig, path, {"client_id": OTHER}, no_token).status_code == 403
    assert post(rig, path, {"client_id": NEW}, no_token).status_code == 403
    assert waiting(rig) == [OTHER]
    assert [p["client_id"] for p in pairing.list_pins(rig.store, "jimmy")] == [NEW]


def test_the_token_from_the_get_answer_works(rig):
    pairing.note_pending(rig.store, "jimmy", NEW)
    login(rig)
    token = rig.http.get("/app/api/kollega/pairing").json()["csrf"]
    res = rig.http.post("/app/api/kollega/pairing/approve", json={"client_id": NEW, "role": "web"}, headers={"x-memaix-csrf": token})
    assert res.status_code == 200


# --------------------------------------------------------------- approving, and what the policy then does


def test_approve_needs_an_explicit_valid_role_and_a_waiting_client(rig):
    pairing.note_pending(rig.store, "jimmy", NEW)
    login(rig)
    assert post(rig, "approve", {"client_id": NEW}).json() == {"error": "bad_role"}
    assert post(rig, "approve", {"client_id": NEW, "role": "admin"}).json() == {"error": "bad_role"}
    assert post(rig, "approve", {"client_id": NEW, "role": ["web"]}).json() == {"error": "bad_role"}
    assert post(rig, "approve", {"client_id": "never-seen", "role": "web"}).status_code == 404
    assert post(rig, "approve", {"client_id": "bad id!", "role": "web"}).status_code == 400
    assert pairing.list_pins(rig.store, "jimmy") == []


def test_a_client_pinned_in_the_config_cannot_be_approved_or_changed(rig):
    pairing.note_pending(rig.store, "jimmy", PINNED_YAML)  # e.g. noted before somebody pinned it in the file
    login(rig)
    res = post(rig, "approve", {"client_id": PINNED_YAML, "role": "codex_cli"})
    assert (res.status_code, res.json()) == (409, {"error": "pinned_in_config"})
    assert pairing.list_pins(rig.store, "jimmy") == []


@pytest.mark.parametrize(
    ("role", "allowed", "denied"),
    [("web", "claude", "codex"), ("claude_code", "codex", "claude"), ("codex_cli", "claude", "codex")],
)
def test_an_approved_client_gets_exactly_the_matrix_of_its_role(rig, role, allowed, denied):
    with pytest.raises(AccessDenied):
        ask()
    assert approve(rig, role).status_code == 200
    assert waiting(rig) == []  # it moved from waiting to pinned
    assert mcp_call(server.kollega_ask, topic="t1", question="hej", target=allowed)["status"] == "queued"
    with pytest.raises(KollegaError, match="target_forbidden_for_sender"):
        mcp_call(server.kollega_ask, topic="t2", question="hej", target=denied)


def test_the_approval_is_audited_with_client_and_role_only(rig):
    pairing.note_pending(rig.store, "jimmy", NEW)
    approve(rig, "web")
    text = str([tuple(r) for r in rig.audit._conn.execute("SELECT user, project, tool, ok, detail FROM audit").fetchall()])
    assert "kollega_pairing" in text
    assert f"approved {NEW} as web" in text


def test_a_removed_pin_closes_at_once_and_denies_queued_jobs(rig):
    pairing.note_pending(rig.store, "jimmy", NEW)
    assert approve(rig, "web").status_code == 200
    job = mcp_call(server.kollega_ask, topic="t1", question=MARKER)
    assert post(rig, "remove", {"client_id": NEW}).json() == {"ok": True, "removed": True}
    with pytest.raises(AccessDenied):
        ask()
    with pytest.raises(AccessDenied):
        mcp_call(server.kollega_result, id=job["id"])
    row = rig.store._connect().execute("SELECT status, err, question FROM kollega_jobs WHERE id=?", (job["id"],)).fetchone()
    assert (row["status"], row["err"], row["question"]) == ("expired", "denied", None)
    cfg = policy.load_config()
    assert rig.store.claim(hash_token("t"), target="claude", owner="jimmy", roles=policy.roles_for_target("claude"), pins=cfg.clients) is None


def test_a_role_change_denies_jobs_queued_under_the_old_role(rig):
    pairing.note_pending(rig.store, "jimmy", NEW)
    approve(rig, "codex_cli")
    job = mcp_call(server.kollega_ask, topic="t1", question="hej", target="claude")
    assert approve(rig, "web").status_code == 200  # same client, new role
    # Denied at once by the approval itself (before any worker polls) ...
    row = rig.store._connect().execute("SELECT status, err FROM kollega_jobs WHERE id=?", (job["id"],)).fetchone()
    assert (row["status"], row["err"]) == ("expired", "denied")
    cfg = policy.load_config()
    assert dict(cfg.clients)[NEW] == "web"
    # ... and the claim, which reads the NEW combined pinning, hands out nothing either.
    assert rig.store.claim(hash_token("t"), target="claude", owner="jimmy", roles=policy.roles_for_target("claude"), pins=cfg.clients) is None


def test_a_job_of_an_approved_client_is_handed_to_the_worker_with_the_combined_pins(rig):
    pairing.note_pending(rig.store, "jimmy", NEW)
    approve(rig, "web")
    mcp_call(server.kollega_ask, topic="t1", question="hej")
    cfg = policy.load_config()
    job = rig.store.claim(hash_token("t"), target="claude", owner="jimmy", roles=policy.roles_for_target("claude"), pins=cfg.clients)
    assert job is not None
    assert job["sender_role"] == "web"


def test_reject_forgets_a_waiting_client_which_returns_when_it_calls_again(rig):
    pairing.note_pending(rig.store, "jimmy", NEW)
    login(rig)
    assert post(rig, "forget", {"client_id": NEW}).json() == {"ok": True, "removed": True}
    assert waiting(rig) == []
    with pytest.raises(AccessDenied):
        ask()
    assert waiting(rig) == [NEW]


# --------------------------------------------------------------- the two pin sources together


def test_same_role_in_both_sources_is_fine(rig):
    pairing.note_pending(rig.store, "jimmy", NEW)
    approve(rig, "web")
    rig.cfg["kollega"]["clients"][NEW] = "web"
    assert policy.load_config().role_of(NEW) == "web"


def test_different_roles_in_yaml_and_table_deny_the_client_altogether(rig):
    pairing.note_pending(rig.store, "jimmy", NEW)
    approve(rig, "claude_code")
    rig.cfg["kollega"]["clients"][NEW] = "web"  # the file is edited later and now disagrees
    cfg = policy.load_config()
    assert cfg.role_of(NEW) == ""
    assert NEW in cfg.known_client_ids
    with pytest.raises(AccessDenied):
        ask()
    assert waiting(rig) == []  # a conflicting id is not offered for pairing again


def test_a_legacy_allowed_client_ids_entry_conflicts_with_the_table_too(rig):
    pairing.note_pending(rig.store, "jimmy", NEW)
    approve(rig, "codex_cli")
    rig.cfg["kollega"]["allowed_client_ids"] = [NEW]  # legacy list = role web
    assert policy.load_config().role_of(NEW) == ""


def test_pins_of_another_owner_are_inert(rig):
    with rig.store._tx() as conn:
        conn.execute(
            "INSERT INTO kollega_pins (owner, client_id, role, approved_at, approved_by) VALUES ('carol', ?, 'web', 0, 'carol')", (NEW,)
        )
    assert policy.load_config().role_of(NEW) == ""
    with pytest.raises(AccessDenied):
        ask()


def test_the_table_only_accepts_the_three_roles(rig):
    with pytest.raises(Exception, match="CHECK"), rig.store._tx() as conn:
        conn.execute("INSERT INTO kollega_pins (owner, client_id, role, approved_at, approved_by) VALUES ('jimmy', 'x', 'root', 0, 'j')")


def test_a_hand_edited_bad_role_in_the_table_never_grants_anything(rig):
    assert policy.parse({"owner_user": "jimmy"}, (("x1", "root"), ("x2", "web"))).clients == (("x2", "web"),)


def test_feature_off_means_a_pin_in_the_table_grants_nothing(rig):
    pairing.note_pending(rig.store, "jimmy", NEW)
    approve(rig, "web")
    rig.cfg["kollega"]["enabled"] = False
    with pytest.raises(KollegaError, match="disabled"):
        ask()


def test_reading_the_pins_never_creates_the_database(tmp_path):
    missing = tmp_path / "none.db"
    assert pairing.read_pins(missing, "jimmy") == ()
    assert not missing.exists()
    broken = tmp_path / "broken.db"
    broken.write_bytes(b"not a database")
    assert pairing.read_pins(broken, "jimmy") == ()


# --------------------------------------------------------------- the real worker route, and upkeep


def test_the_worker_route_hands_out_an_approved_clients_job_and_not_after_a_role_change(rig):
    pairing.note_pending(rig.store, "jimmy", NEW)
    approve(rig, "web")
    first = mcp_call(server.kollega_ask, topic="t1", question="hej")
    handed = worker_next(rig)
    assert handed.status_code == 200
    assert (handed.json()["id"], handed.json()["sender_role"]) == (first["id"], "web")
    # Finish that job so the lane is free, then queue another under the same role and CHANGE the role before the poll.
    rig.store._connect().execute("UPDATE kollega_jobs SET status='done' WHERE id=?", (first["id"],))
    second = mcp_call(server.kollega_ask, topic="t2", question="hej")
    assert approve(rig, "codex_cli").status_code == 200
    assert worker_next(rig).status_code == 204  # the route reads the NEW combined pinning
    row = rig.store._connect().execute("SELECT status, err FROM kollega_jobs WHERE id=?", (second["id"],)).fetchone()
    assert (row["status"], row["err"]) == ("expired", "denied")


def test_a_removed_pin_is_not_served_by_the_worker_route(rig):
    pairing.note_pending(rig.store, "jimmy", NEW)
    approve(rig, "web")
    mcp_call(server.kollega_ask, topic="t1", question="hej")
    assert post(rig, "remove", {"client_id": NEW}).status_code == 200
    assert worker_next(rig).status_code == 204


def test_upkeep_deletes_stale_waiting_rows(rig):
    t0 = time.time()
    pairing.note_pending(rig.store, "jimmy", NEW, now=t0 - pairing.PENDING_TTL_S - 10)
    pairing.note_pending(rig.store, "jimmy", OTHER, now=t0)
    rig.store.sweep(now=t0)
    rows = [r["client_id"] for r in rig.store._connect().execute("SELECT client_id FROM kollega_pending").fetchall()]
    assert rows == [OTHER]
