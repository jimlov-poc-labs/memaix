# SPDX-License-Identifier: AGPL-3.0-or-later
"""Web UI API for kollega pairing: the owner approves, changes or removes the role of a client (see kollega/pairing.py).

  GET  /app/api/kollega/pairing           waiting clients, approved pins, role explanations + a CSRF token
  POST /app/api/kollega/pairing/approve   {client_id, role}   approve a waiting client, or change an approved one's role
  POST /app/api/kollega/pairing/forget    {client_id}         reject a waiting client
  POST /app/api/kollega/pairing/remove    {client_id}         take an approved pin away

WHO may call (every check is required, in this order, each failure a fixed answer):
  1. a logged-in web session (the signed board cookie). There is NO bearer/token path here and NO MCP tool for it, so
     the web connection (ChatGPT) can never approve itself: it has no cookie and cannot make one;
  2. that user is the configured kollega owner, is not disabled, and holds an explicit ``owner`` grant on `kollega`
     (admin alone is not enough). Anyone else gets the same 403, whether the feature is on or off;
  3. an admin owner must also hold a valid MFA cookie, exactly like the other admin writes;
  4. the feature is switched on (``kollega.enabled: true``), else 409 `disabled` (only the owner learns that);
  5. the mutating routes need a CSRF token and a same-origin request with a JSON body (see ``_csrf_ok``).

The existing admin writes rely on SameSite=Lax cookies + JSON bodies alone. Pairing decides who may reach `codex` with
full access, so it adds an explicit token on top. Every change is written to the audit log (client id and role only)."""

from __future__ import annotations

import hashlib
import hmac
import logging
import time
from urllib.parse import urlsplit

from starlette.requests import Request
from starlette.responses import JSONResponse

from ...acl import AccessDenied
from ...kollega import pairing, policy
from ...kollega.store import KollegaError
from .. import routes as w
from .mfa import mfa_verified

logger = logging.getLogger(__name__)

CSRF_HEADER = "x-memaix-csrf"
_CSRF_DAYS = 2  # a token is valid today and yesterday


def _store():
    from ...server import _get_kollega

    return _get_kollega()


def _secret_key() -> bytes:
    from ...board.routes import _secret

    return _secret()


def _csrf_token(user: str, day: int | None = None) -> str:
    day = int(time.time()) // 86400 if day is None else day
    return hmac.new(_secret_key(), f"kollega-csrf:{user}:{day}".encode(), hashlib.sha256).hexdigest()[:40]


def _csrf_ok(request: Request, user: str) -> bool:
    """A mutating request must (a) carry the per-user token we handed to the page (a foreign site cannot read our GET
    answer, so it cannot learn it), (b) if the browser sent an Origin, come from our own host, (c) send JSON."""
    if not request.headers.get("content-type", "").lower().startswith("application/json"):
        return False
    origin = request.headers.get("origin")
    if origin is not None and urlsplit(origin).netloc != request.headers.get("host", ""):
        return False
    given = request.headers.get(CSRF_HEADER, "")
    today = int(time.time()) // 86400
    return any(hmac.compare_digest(given, _csrf_token(user, today - back)) for back in range(_CSRF_DAYS))


def _audit(user: str, ok: bool, message: str) -> None:
    try:
        from ...server import _get_audit

        _get_audit().log(user, policy.PROJECT, "kollega_pairing", ok, message)
    except Exception:  # noqa: BLE001
        logger.exception("kollega pairing audit write failed")


def _forbidden() -> JSONResponse:
    return JSONResponse({"error": "forbidden"}, status_code=403)


def _owner_gate(request: Request):
    """(user, cfg) of the verified owner, or an error response. See the module docstring for the order."""
    user = w._require_user(request)
    if not user:
        return None, w._json_401()
    acl = w._get_acl()
    cfg = policy.load_config()
    if not policy.same(user, cfg.owner) or acl.is_disabled(user):
        return None, _forbidden()
    try:
        acl.enforce(user, policy.PROJECT, "owner")
    except AccessDenied:
        return None, _forbidden()
    if acl.grants(user).get(policy.PROJECT) != "owner":
        return None, _forbidden()
    if acl.is_admin(user) and not mfa_verified(request, user):
        return None, JSONResponse({"error": "mfa_required"}, status_code=403)
    if not cfg.enabled:
        return None, JSONResponse({"error": "disabled"}, status_code=409)
    return (user, cfg), None


async def _post_body(request: Request, user: str):
    """The JSON object of a mutating request after the CSRF check, or an error response."""
    if not _csrf_ok(request, user):
        return None, JSONResponse({"error": "csrf"}, status_code=403)
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        return None, JSONResponse({"error": "bad_request"}, status_code=400)
    if not isinstance(body, dict) or not pairing.valid_client_id(body.get("client_id")):
        return None, JSONResponse({"error": "bad_request"}, status_code=400)
    return body, None


async def api_pairing_get(request: Request) -> JSONResponse:
    ok, err = _owner_gate(request)
    if err:
        return err
    user, cfg = ok
    store = _store()
    return JSONResponse(
        {
            "csrf": _csrf_token(user),
            "roles": list(policy.ROLES),
            "pending": pairing.list_pending(store, user),
            "pins": pairing.list_pins(store, user),
            "max_pending": pairing.MAX_PENDING,
            "ttl_days": pairing.PENDING_TTL_S // 86400,
            "config_pinned": len(cfg.config_client_ids),
        },
        headers={"Cache-Control": "no-store"},
    )


async def api_pairing_approve(request: Request) -> JSONResponse:
    ok, err = _owner_gate(request)
    if err:
        return err
    user, cfg = ok
    body, err = await _post_body(request, user)
    if err:
        return err
    role = body.get("role")
    # An explicit role is required: there is no default and nothing is inferred from the client.
    if not isinstance(role, str):
        return JSONResponse({"error": "bad_role"}, status_code=400)
    client_id = body["client_id"]
    try:
        # config_ids = the ids in memaix.yaml: the file wins, so those can neither be approved nor re-roled here.
        pairing.approve(_store(), user, client_id, role, user, config_ids=cfg.config_client_ids, roles=policy.ROLES)
    except KollegaError as exc:
        _audit(user, False, f"approve refused ({exc.code}): {client_id}")
        status = {"bad_role": 400, "bad_client": 400, "not_found": 404, "pinned_in_config": 409}.get(exc.code, 400)
        return JSONResponse({"error": exc.code}, status_code=status)
    _audit(user, True, f"approved {client_id} as {role}")
    return JSONResponse({"ok": True, "client_id": client_id, "role": role})


async def api_pairing_forget(request: Request) -> JSONResponse:
    ok, err = _owner_gate(request)
    if err:
        return err
    user, _cfg = ok
    body, err = await _post_body(request, user)
    if err:
        return err
    gone = pairing.forget(_store(), user, body["client_id"])
    _audit(user, True, f"forgot waiting client {body['client_id']}")
    return JSONResponse({"ok": True, "removed": gone})


async def api_pairing_remove(request: Request) -> JSONResponse:
    ok, err = _owner_gate(request)
    if err:
        return err
    user, _cfg = ok
    body, err = await _post_body(request, user)
    if err:
        return err
    gone = pairing.remove_pin(_store(), user, body["client_id"])
    _audit(user, True, f"removed pin {body['client_id']}")
    return JSONResponse({"ok": True, "removed": gone})
