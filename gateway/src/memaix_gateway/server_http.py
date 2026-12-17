# SPDX-License-Identifier: AGPL-3.0-or-later
"""HTTP-transportens Starlette-app: handlers, rutter, lifespan och middleware.

Utbrutet ur server.build_http_app (Sonar S3776). Modulen läses in först när
build_http_app anropas, så den kan importera server utan cirkelberoende.
Allt som tester eller drift byter ut på server-modulen (_get_acl, _get_rules,
_rate_limiter, _get_token_store, logger m.fl.) slås upp i anropsögonblicket
via ``_server`` — aldrig bundet vid import."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import hmac
import json
from html import escape as _html_escape
from urllib.parse import urlencode, urlparse

from starlette.middleware.cors import CORSMiddleware
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.routing import Route

from . import config
from . import server as _server
from .server import (
    _DEFAULT_ISSUER,
    _DEFAULT_PUBLIC_URL,
    _GOOGLE_TOKEN_URI,
    _microsoft_authorize_url,
    _microsoft_token_url,
)

_HYDRA = "http://hydra:4444"
_REGISTER_PATH = "/oauth2/register"
_DCR_URL = _HYDRA + _REGISTER_PATH
_ISSUER = "issuer"
_ERROR = "error"
_AUTH = "auth"
_SERVER_ERROR = "server_error"
_CLIENT_ID = "client_id"
_STATE = "state"
_RESOURCE_URL = "resource_server_url"
_GOOGLE = "google"
_MICROSOFT = "microsoft"

# Kända providers och deras statiska URL:er. Microsoft är inte statisk —
# dess URL:er är tenant-beroende (se _microsoft_authorize_url/
# _microsoft_token_url i server.py) och byggs per anrop i
# _provider_authorize_url/_provider_token_url nedan, utifrån providerns
# oauth_providers.microsoft.tenant_id.
_KNOWN_PROVIDERS = (_GOOGLE, _MICROSOFT)
_PROVIDER_AUTH_URLS = {
    _GOOGLE: "https://accounts.google.com/o/oauth2/v2/auth",
}
_PROVIDER_TOKEN_URLS = {
    _GOOGLE: _GOOGLE_TOKEN_URI,
}


def _provider_authorize_url(provider: str, provider_cfg: dict) -> str:
    if provider == _MICROSOFT:
        return _microsoft_authorize_url(provider_cfg)
    return _PROVIDER_AUTH_URLS[provider]


def _provider_token_url(provider: str, provider_cfg: dict) -> str:
    if provider == _MICROSOFT:
        return _microsoft_token_url(provider_cfg)
    return _PROVIDER_TOKEN_URLS.get(provider, "")


# ----------------------------------------------------------------------
# Små hjälpare
# ----------------------------------------------------------------------


def _json_error(code: str, status: int) -> JSONResponse:
    return JSONResponse({_ERROR: code}, status_code=status)


def _memaix_cfg(cfg: dict) -> dict:
    return cfg.get("memaix", {})


def _auth_cfg() -> dict:
    return _memaix_cfg(config.load()).get(_AUTH, {})


def _issuer_or_default() -> str:
    return _auth_cfg().get(_ISSUER, _DEFAULT_ISSUER).rstrip("/")


async def _json_body(request: Request):
    try:
        return await request.json()
    except Exception:
        return {}


def _passthrough_authorization(request: Request) -> dict:
    if "authorization" in request.headers:
        return {"Authorization": request.headers["authorization"]}
    return {}


# ----------------------------------------------------------------------
# Custom HTTP handlers
# ----------------------------------------------------------------------


def health_handler(request: Request) -> JSONResponse:
    return JSONResponse({"status": "ok", "service": "memaix"})


def protected_resource_handler(request: Request) -> JSONResponse:
    """RFC 9728 protected resource metadata.

    FastMCP auto-generates this from AuthSettings.resource_server_url, but
    Pydantic's AnyHttpUrl always adds a trailing slash.  That creates a
    mismatch when claude.ai validates the JWT aud claim against the
    connector URL (typically typed without a trailing slash).  We override
    it here so the resource value is canonical without a trailing slash,
    which matches both forms.
    """
    auth_cfg = _auth_cfg()
    issuer = auth_cfg.get(_ISSUER, "https://mcp.example.com/").rstrip("/")
    resource = auth_cfg.get(_RESOURCE_URL, issuer + "/").rstrip("/")
    return JSONResponse(
        {
            "resource": resource,
            "authorization_servers": [issuer + "/"],
            "bearer_methods_supported": ["header"],
        },
        headers={"Cache-Control": "public, max-age=3600"},
    )


async def as_metadata_handler(request: Request) -> JSONResponse:
    """Serve OAuth AS metadata with registration_endpoint injected.

    Hydra v2 doesn't advertise registration_endpoint in its discovery
    document even when DCR is enabled — this handler proxies Hydra's
    openid-configuration and adds the missing field.
    """
    import httpx
    try:
        async with httpx.AsyncClient() as client:
            resp = await client.get(
                f"{_HYDRA}/.well-known/openid-configuration",
                timeout=5.0,
            )
            metadata = resp.json()
    except Exception:
        # Fallback: return minimal metadata so discovery doesn't hard-fail
        metadata = {_ISSUER: _auth_cfg().get(_ISSUER, _DEFAULT_ISSUER)}

    issuer = metadata.get(_ISSUER, _DEFAULT_ISSUER).rstrip("/")
    metadata["registration_endpoint"] = issuer + _REGISTER_PATH
    return JSONResponse(metadata)


async def dcr_handler(request: Request) -> JSONResponse:
    """Proxy DCR to Hydra, injecting resource audience so JWTs include aud claim.

    Hydra issues JWTs without aud unless the client's audience list explicitly
    contains the resource URL. This handler ensures every dynamically registered
    client is whitelisted for https://mcp.example.com (with and without trailing
    slash) before forwarding to Hydra's public DCR endpoint.
    """
    return await _dcr_vidare(request, "POST", _DCR_URL)


async def dcr_klient_handler(request: Request) -> Response:
    """RFC 7592-hanteringen av en registrerad klient (GET/PUT/DELETE).

    Hydra kräver klientens registration access token; den följer med i
    Authorization-huvudet. PUT får samma spärr och audience som POST —
    annars kunde en klient registrera sig som authorization_code och
    sedan byta till client_credentials.
    """
    import httpx
    client_id = request.path_params[_CLIENT_ID]
    url = f"{_DCR_URL}/{client_id}"
    if request.method == "PUT":
        return await _dcr_vidare(request, "PUT", url)
    headers = _passthrough_authorization(request)
    try:
        async with httpx.AsyncClient() as client:
            resp = await client.request(request.method, url, headers=headers, timeout=10.0)
    except Exception as exc:
        _server.logger.warning("DCR proxy error: %s", exc)
        return _json_error(_SERVER_ERROR, 500)
    if request.method == "GET" and resp.status_code == 200:
        return JSONResponse(_server._stada_dcr_svar(resp.json()), status_code=200)
    return Response(
        content=resp.content,
        status_code=resp.status_code,
        media_type=resp.headers.get("content-type"),
    )


async def _dcr_vidare(request: Request, method: str, url: str) -> JSONResponse:
    import httpx
    body = await _json_body(request)

    skal = _server._dcr_avvisning(body)
    if skal:
        _server.logger.warning("DCR nekad (%s): %s", method, skal)
        return JSONResponse(
            {_ERROR: "invalid_client_metadata", "error_description": skal},
            status_code=400,
        )

    issuer = _issuer_or_default()
    resource_urls = [f"{issuer}/", issuer]
    existing = body.get("audience") or []
    body["audience"] = [*{*existing, *resource_urls}]

    headers = {"Content-Type": "application/json"}
    if method == "PUT":
        headers.update(_passthrough_authorization(request))
    try:
        async with httpx.AsyncClient() as client:
            resp = await client.request(method, url, json=body, headers=headers, timeout=10.0)
            return JSONResponse(_server._stada_dcr_svar(resp.json()), status_code=resp.status_code)
    except Exception as exc:
        _server.logger.warning("DCR proxy error: %s", exc)
        return _json_error(_SERVER_ERROR, 500)


def _provider_settings(provider: str) -> tuple[dict, str, str]:
    """(providerns config, publik URL, redirect-URI) för en OAuth-koppling."""
    memaix_cfg = _memaix_cfg(config.load())
    provider_cfg = memaix_cfg.get("oauth_providers", {}).get(provider, {})
    public_url = memaix_cfg.get("server", {}).get("public_url", _DEFAULT_PUBLIC_URL)
    return provider_cfg, public_url, f"{public_url.rstrip('/')}/link/{provider}/callback"


_LINK_COOKIE = "memaix_link"
_LINK_COOKIE_TTL = 600


def _link_key() -> bytes | None:
    """Signing key shared with the web session cookie; None = disabled (fail closed)."""
    from .board.routes import BoardDisabled, _secret
    try:
        return _secret()
    except BoardDisabled:
        return None


def _link_mac(label: bytes, state: str) -> bytes | None:
    key = _link_key()
    if key is None:
        return None
    return hmac.new(key, label + state.encode(), "sha256").digest()


def _link_nonce(state: str) -> str | None:
    """Per-flow cookie value. Only link_start (after the session check) hands it out."""
    mac = _link_mac(b"memaix-link-nonce:", state)
    return mac.hex() if mac else None


def _pkce_verifier(state: str) -> str | None:
    """Server-side PKCE verifier derived from the state: no storage, no schema."""
    mac = _link_mac(b"memaix-link-pkce:", state)
    return base64.urlsafe_b64encode(mac).decode().rstrip("=") if mac else None


def _pkce_challenge(verifier: str) -> str:
    return base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")


def _link_cookie_name(provider: str) -> str:
    return f"{_LINK_COOKIE}_{provider}"


def _link_guard(request: Request, provider: str, state: str, *, need_cookie: bool) -> "tuple[dict | None, str | None, Response | None]":
    """The one gate every link route passes. Returns (pending, session_user, error).

    Fail closed: unknown/expired/other-provider state -> 400, no web session ->
    401, session user is not the user the state was minted for -> 403, missing
    or wrong per-flow cookie -> 403. Does not consume the state."""
    from .board.routes import _check_cookie, _may_log_in
    from .tools.account import peek_state

    pending = peek_state(state)
    if not pending or pending.get("provider") != provider:
        return None, None, _json_error("invalid_or_expired_state", 400)
    user = _check_cookie(request)
    if not user:
        return pending, None, _json_error("not_authenticated", 401)
    # compare_digest on str raises TypeError for non-ASCII; compare bytes.
    if not hmac.compare_digest(str(user).encode(), str(pending.get("user_id", "")).encode()):
        return pending, user, _json_error("forbidden", 403)
    # _check_cookie lets a disabled user's session through; a kill-switched user must not link.
    if not _may_log_in(user):
        return pending, user, _json_error("forbidden", 403)
    if need_cookie:
        expected = _link_nonce(state)
        got = request.cookies.get(_link_cookie_name(provider), "")
        if expected is None or not got or not hmac.compare_digest(got.encode(), expected.encode()):
            return pending, user, _json_error("forbidden", 403)
    return pending, user, None


def link_start(request: Request) -> Response:
    """Start OAuth flow for a provider.

    Requires a logged-in web session belonging to the user the state was minted
    for. Without a session the browser is sent to the login page and back."""
    provider = request.path_params["provider"]
    state = request.query_params.get(_STATE, "")

    if provider not in _KNOWN_PROVIDERS:
        return _json_error("unknown_provider", 400)

    provider_cfg, _public_url, redirect_uri = _provider_settings(provider)
    scopes = list(provider_cfg.get("scopes", []))
    requested = [c for c in request.query_params.get("capabilities", "").split(",") if c]
    extra = provider_cfg.get("capability_scopes") or {}
    for cap in dict.fromkeys(requested):
        if cap not in extra:
            return _json_error("unknown_capability", 400)
        scopes += [sc for sc in extra[cap] if sc not in scopes]

    pending, user, err = _link_guard(request, provider, state, need_cookie=False)
    if err is not None:
        if user is None and pending is not None:
            # Valid state but nobody logged in: log in first, then come back here.
            back = request.url.path + ("?" + request.url.query if request.url.query else "")
            return RedirectResponse("/app/login?" + urlencode({"next": back}), status_code=303)
        return err
    nonce = _link_nonce(state)
    verifier = _pkce_verifier(state)
    if nonce is None or verifier is None:
        return _json_error("forbidden", 403)

    params = {
        _CLIENT_ID: provider_cfg.get(_CLIENT_ID, ""),
        "response_type": "code",
        "redirect_uri": redirect_uri,
        _STATE: state,
        "scope": " ".join(scopes),
        "access_type": "offline",
        "prompt": "consent",
        "code_challenge": _pkce_challenge(verifier),
        "code_challenge_method": "S256",
    }
    if provider == _GOOGLE:
        # Incremental authorization: a re-link keeps scopes granted earlier.
        params["include_granted_scopes"] = "true"
    resp = RedirectResponse(_provider_authorize_url(provider, provider_cfg) + "?" + urlencode(params))
    resp.set_cookie(
        _link_cookie_name(provider), nonce, max_age=_LINK_COOKIE_TTL, path="/link",
        httponly=True, samesite="lax", secure=True,
    )
    resp.headers["Cache-Control"] = "no-store"
    return resp


async def _exchange_code(token_url: str, form: dict) -> dict:
    import httpx
    async with httpx.AsyncClient(timeout=10) as http_client:
        resp = await http_client.post(token_url, data=form)
    resp.raise_for_status()
    return resp.json()


def _link_success_html(provider: str, account_email: str, public_url: str) -> str:
    # HTML-escape values that ultimately derive from an IdP claim
    # (account_email) or the provider string before embedding them in the
    # success page — an attacker-controlled claim must not inject markup.
    provider_label = _html_escape({_GOOGLE: "Google", _MICROSOFT: "Microsoft"}.get(provider, provider.title()))
    account_email = _html_escape(account_email or "")
    board_url = public_url.rstrip("/") + "/board"
    return f"""<!doctype html>
<html lang="sv">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width,initial-scale=1">
  <title>Konto kopplat — Memaix</title>
  <style>
    *, *::before, *::after {{ box-sizing: border-box; margin: 0; padding: 0; }}
    body {{
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
      background: #0f1117; color: #e2e8f0;
      min-height: 100vh; display: flex; align-items: center; justify-content: center;
    }}
    .card {{
      background: #1a1f2e; border: 1px solid #2d3748; border-radius: 12px;
      padding: 2.5rem 3rem; max-width: 420px; width: 90%; text-align: center;
    }}
    .icon {{
      width: 56px; height: 56px; border-radius: 50%;
      background: #1a3a2a; border: 2px solid #38a169;
      display: flex; align-items: center; justify-content: center;
      margin: 0 auto 1.5rem;
      font-size: 1.6rem;
    }}
    h1 {{ font-size: 1.25rem; font-weight: 600; margin-bottom: .5rem; color: #f7fafc; }}
    .provider {{ color: #68d391; font-weight: 600; }}
    .account {{
      margin: 1.25rem auto 0;
      background: #0f1117; border: 1px solid #2d3748; border-radius: 8px;
      padding: .6rem 1rem; font-size: .85rem; color: #a0aec0;
      word-break: break-all;
    }}
    .account span {{ color: #e2e8f0; }}
    .actions {{ margin-top: 2rem; display: flex; gap: .75rem; justify-content: center; flex-wrap: wrap; }}
    a.btn {{
      display: inline-block; padding: .55rem 1.25rem; border-radius: 8px;
      font-size: .875rem; font-weight: 500; text-decoration: none; cursor: pointer;
    }}
    a.btn-primary {{ background: #2b6cb0; color: #fff; }}
    a.btn-primary:hover {{ background: #2c5282; }}
    a.btn-ghost {{ border: 1px solid #2d3748; color: #a0aec0; }}
    a.btn-ghost:hover {{ background: #2d3748; color: #e2e8f0; }}
  </style>
</head>
<body>
  <div class="card">
    <div class="icon">✓</div>
    <h1><span class="provider">{provider_label}</span> kopplat</h1>
    <p style="color:#a0aec0;font-size:.9rem;margin-top:.4rem">Ditt konto är länkat och redo att användas.</p>
    <div class="account">Inloggad som <span>{account_email or "okänt konto"}</span></div>
    <div class="actions">
      <a class="btn btn-primary" href="{board_url}">Tillbaka till board</a>
      <a class="btn btn-ghost" href="javascript:window.close()">Stäng fliken</a>
    </div>
  </div>
</body>
</html>"""


def _merge_with_existing(token_store, user_id: str, provider: str, account: str, new: dict) -> dict:
    """On re-link, keep what the provider's own answer lacks.

    The new response's scope is the truth: with include_granted_scopes Google
    already returns the union, and a scope the user revoked at Google must not
    be resurrected. The old scope string is only a fallback when the response
    carries none. The old refresh_token is kept if the new one has none."""
    try:
        old = token_store.load_one(user_id, provider, account)
    except Exception as exc:
        # Never log the exception text: it can carry token or key material.
        _server.logger.warning(
            "OAuth re-link: could not read existing token for %s (%s); storing without merge",
            provider, type(exc).__name__,
        )
        old = None
    if not old:
        return new
    merged = dict(new)
    if not merged.get("scope") and old.get("scope"):
        merged["scope"] = old["scope"]
    if not merged.get("refresh_token") and old.get("refresh_token"):
        merged["refresh_token"] = old["refresh_token"]
    return merged


def _link_confirm_html(provider: str, user_id: str, code: str, state: str) -> str:
    label = _html_escape({_GOOGLE: "Google", _MICROSOFT: "Microsoft"}.get(provider, provider.title()))
    return f"""<!doctype html>
<html lang="sv"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="referrer" content="no-referrer">
<title>Bekräfta koppling — Memaix</title></head>
<body style="font-family:system-ui,sans-serif;max-width:480px;margin:4rem auto;padding:0 1rem">
<h1>Koppla {label}?</h1>
<p>Kontot du just godkände hos {label} kopplas till Memaix-kontot
<strong>{_html_escape(user_id)}</strong>.</p>
<p>Är det inte ditt konto, eller var det inte du som startade kopplingen? Stäng sidan.</p>
<form method="post" action="/link/{_html_escape(provider)}/confirm">
<input type="hidden" name="code" value="{_html_escape(code)}">
<input type="hidden" name="state" value="{_html_escape(state)}">
<button type="submit">Ja, koppla till {_html_escape(user_id)}</button>
</form></body></html>"""


_LINK_HEADERS = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}
_CONFIRM_HEADERS = {
    **_LINK_HEADERS,
    "Content-Security-Policy": "frame-ancestors 'none'",
    "X-Frame-Options": "DENY",
}


async def link_callback(request: Request) -> Response:
    """OAuth callback step 1: verify the binding, then ask for confirmation.

    Nothing is exchanged or stored here; the single-use state is not spent."""
    provider = request.path_params["provider"]
    code = request.query_params.get("code", "")
    state = request.query_params.get(_STATE, "")
    error = request.query_params.get(_ERROR, "")

    if error:
        return _json_error(error, 400)
    pending, _user, err = _link_guard(request, provider, state, need_cookie=True)
    if err is not None:
        return err
    if not code or pending is None:
        return _json_error("invalid_or_expired_state", 400)
    return HTMLResponse(_link_confirm_html(provider, str(pending["user_id"]), code, state), headers=_CONFIRM_HEADERS)


async def link_confirm(request: Request) -> Response:
    """OAuth callback step 2 (POST): same gate again, then exchange and store.

    SameSite=Lax cookies are not sent on cross-site POSTs, so a forged form
    post from another site fails the session check."""
    from urllib.parse import parse_qs

    from .tools.account import validate_state
    provider = request.path_params["provider"]
    form = parse_qs((await request.body()).decode("utf-8", "replace"))
    code = (form.get("code") or [""])[0]
    state = (form.get(_STATE) or [""])[0]

    _pending, _user, err = _link_guard(request, provider, state, need_cookie=True)
    if err is not None:
        return err
    # Binding verified; now spend the single-use state.
    pending = validate_state(state)
    if not pending or pending.get("provider") != provider or not code:
        return _json_error("invalid_or_expired_state", 400)

    user_id = pending["user_id"]
    provider_cfg, public_url, redirect_uri = _provider_settings(provider)
    token_url = _provider_token_url(provider, provider_cfg)
    client_secret = config.secret(provider_cfg.get("client_secret_ref", "")) or ""
    verifier = _pkce_verifier(state)
    if verifier is None:
        return _json_error("forbidden", 403)
    form_data = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": redirect_uri,
        _CLIENT_ID: provider_cfg.get(_CLIENT_ID, ""),
        "client_secret": client_secret,
        "code_verifier": verifier,
    }
    try:
        token_data = await _exchange_code(token_url, form_data)
    except Exception as exc:
        # Don't echo the raw exception (can carry internal URLs / response
        # fragments) back to the caller — log it, return a generic error.
        _server.logger.warning("OAuth token exchange failed for provider %s: %s", provider, exc)
        return _json_error("token_exchange_failed", 500)

    account_email = token_data.get("email", "") or _server._get_account_email(provider, token_data)
    token_store = _server._get_token_store()
    token_data = _merge_with_existing(token_store, user_id, provider, account_email, token_data)
    token_store.store(user_id, provider, account_email, _server._stamp_expiry(token_data))
    resp = HTMLResponse(_link_success_html(provider, account_email, public_url), headers=_LINK_HEADERS)
    resp.delete_cookie(_link_cookie_name(provider), path="/link")
    return resp


def _webhook_event(token: str, body: dict) -> dict:
    digest = hashlib.sha256(json.dumps(body, sort_keys=True, default=str).encode()).hexdigest()[:16]
    return {
        "type": "webhook", "project": None, "id": f"webhook:{token}:{digest}",
        "payload": {**body, "token": token},
    }


async def rule_webhook(request: Request) -> JSONResponse:
    """Inbound trigger for webhook-type automation rules (FEATURE-AUTOMATION-RULES.md §6).

    The token is itself the shared secret (a random 'token' generated when
    the rule was created), compared in constant time (rules/match.py).
    Rate-limited per client IP so the token can't be brute-forced.

    Token resolution order:
      1. X-Webhook-Token header (preferred — keeps secret out of server logs)
      2. URL path param /hooks/{token} (backward-compatible, deprecated)
    """
    # Unauthenticated endpoint — rate-limit per client IP so a valid token
    # can't be guessed by volume (30 attempts / 60 s).
    from .safety.client_ip import client_ip as _resolve_client_ip

    client_ip = _resolve_client_ip(request)
    if not _server._rate_limiter.check(f"webhook:{client_ip}", limit=30, window_s=60):
        return _json_error("rate_limited", 429)

    # Prefer header over URL path so the token never appears in access logs.
    token = request.headers.get("X-Webhook-Token") or request.path_params.get("token", "")
    if not token:
        return _json_error("missing webhook token", 401)
    event = _webhook_event(token, await _json_body(request))
    from .rules.engine import evaluate
    results = evaluate(_server._get_rules(), _server._get_acl(), event)
    if not results:
        return _json_error("no matching enabled rule for this token", 404)
    return JSONResponse({"ok": True, "matched": len(results)})


# ----------------------------------------------------------------------
# Rutter
# ----------------------------------------------------------------------


def custom_routes() -> list:
    """Egna rutter i den ordning FastMCP lägger dem efter sina inbyggda."""
    from .board.routes import board_routes
    from .booking.routes import booking_routes
    from .web.routes import web_routes

    return [
        Route("/health", health_handler),
        Route("/.well-known/oauth-authorization-server", as_metadata_handler),
        Route(_REGISTER_PATH, dcr_handler, methods=["POST"]),
        Route(f"{_REGISTER_PATH}/{{client_id}}", dcr_klient_handler, methods=["GET", "PUT", "DELETE"]),
        Route("/link/{provider}", link_start),
        Route("/link/{provider}/callback", link_callback),
        Route("/link/{provider}/confirm", link_confirm, methods=["POST"]),
        Route("/hooks", rule_webhook, methods=["POST"]),
        Route("/hooks/{token}", rule_webhook, methods=["POST"]),
        *board_routes,
        *web_routes,
        *booking_routes,
    ]


# ----------------------------------------------------------------------
# MCP-inställningar
# ----------------------------------------------------------------------


def configure_mcp_settings(cfg: dict) -> None:
    """Auth, DNS-rebinding-skydd och monteringsväg för FastMCP."""
    mcp = _server.mcp
    auth_cfg = _memaix_cfg(cfg).get(_AUTH, {})

    if auth_cfg.get(_ISSUER):
        from mcp.server.auth.settings import AuthSettings

        from .auth.token import HydraTokenVerifier
        verifier = HydraTokenVerifier.from_config(cfg)
        mcp.settings.auth = AuthSettings(
            issuer_url=auth_cfg[_ISSUER],
            resource_server_url=auth_cfg.get(_RESOURCE_URL, auth_cfg[_ISSUER]),
        )
        mcp._token_verifier = verifier

    # FastMCP's DNS rebinding protection defaults to allowed_hosts=[] when binding
    # to 0.0.0.0 (as opposed to localhost), which causes 421 for every real hostname.
    # Explicitly allow the public host extracted from resource_server_url.
    from mcp.server.transport_security import TransportSecuritySettings
    pub_host = urlparse(
        auth_cfg.get(_RESOURCE_URL, auth_cfg.get(_ISSUER, ""))
    ).netloc or "mcp.example.com"
    mcp.settings.transport_security = TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=[pub_host],
    )

    # Mount at root so claude.ai finds the endpoint at the connector URL directly.
    mcp.settings.streamable_http_path = "/"


# ----------------------------------------------------------------------
# Bakgrundsloopar i lifespan
# ----------------------------------------------------------------------


def _brief_loop():
    """Proactive-brief scheduler (FEATURE-PROACTIVE-BRIEF.md §7)."""
    from .notify.deliver import deliver as deliver_brief
    from .notify.scheduler import scheduler_loop

    def deliver_for_user(user, prefs, now):
        deliver_brief(
            _server._get_notify(), _server._get_acl(), config.load(), user, prefs,
            now=now, tools=_server._brief_tools_for_user(),
        )

    return scheduler_loop(_server._get_notify(), deliver_for_user)


def _calendar_sync_loop():
    """Calendar cache/sync loop (memaix-src card 4daa20e2)."""
    from .connectors.calendar_cache import calendar_sync_loop

    return calendar_sync_loop(_server._get_acl, _server._get_token_store)


def _consent_purge_loop():
    """Booking-consent purge loop (memaix-src card 01cf3b74)."""
    from .booking.purge import consent_purge_loop

    return consent_purge_loop(_server._get_acl, _server._resolve_calendar_dav)


def _reminders_loop():
    """Meeting-reminders loop (memaix-src card ecffcb5b)."""
    from .booking.links import get_link
    from .booking.reminders import reminder_loop

    return reminder_loop(_server._get_acl, get_link)


def _booking_watch_loop():
    """Mails the host when a public booking link has no bookable time."""
    from .booking.links import list_links
    from .booking.routes import _resolve_dav_filtered
    from .booking.watch import booking_watch_loop
    from .notify.channels import EmailChannel

    def send_fn_factory():
        cfg = _memaix_cfg(config.load()).get("booking", {})
        to, project = cfg.get("watch_to"), cfg.get("watch_project")
        if not to or not project:
            return None
        channel = EmailChannel(_server._get_acl(), {"to": to, "project": project})
        return lambda subject, body: channel.send(subject, body, body)

    return booking_watch_loop(_server._get_acl, _resolve_dav_filtered, list_links, send_fn_factory)


def _trash_auto_purge_loop():
    """Optional automatic trash purge (FEATURE-NEXTCLOUD-BACKEND.md "Rensa soptunnan"). The loop is always installed but
    does nothing for a project unless its acl.yaml says `trash_auto_purge: true` (a real boolean; off by default)."""
    from .tools.trash_purge import SYSTEM_PURGER, auto_purge_loop

    return auto_purge_loop(
        _server._get_acl, _server._get_trash, lambda acl, project: _server._purge_backends(acl, project, SYSTEM_PURGER),
        _server._get_audit,
    )


def _file_events_purge_loop():
    """Retention of the file event log (400 days), once a day. Touches the database only if it exists."""
    from .file_events import purge_loop

    return purge_loop(_server._file_events_path)


def _file_store_sync_loop():
    """Nextcloud ETag polling for projects on the Nextcloud file store (PR 6). Always installed, but each round re-reads
    the gate and the project markers: with the gate off (or not exactly true) or no active project it sends nothing
    and creates no table."""
    from .search.nc_sync import sync_loop

    return sync_loop(_server._nc_sync_projects, _server._nc_sync_tick)


def _file_store_health_loop():
    """Health probe and alarm for projects on the Nextcloud file store (PR 7). Always installed, but each round re-reads
    the gate and the project markers: with the gate off (or not exactly true) or no active project it sends nothing
    and creates no table. Projects go one after the other, once a minute."""
    from .file_store_health import TICK_S
    from .search.nc_sync import sync_loop

    return sync_loop(_server._nc_sync_projects, _server._file_health_tick, interval_s=TICK_S)


def _kollega_loop():
    """Upkeep of the kollegarelä queue once a minute. Touches the database only if it exists; with kollega.enabled
    off it also invalidates every open job (the kill switch for jobs queued before the switch)."""
    from .kollega.loop import purge_loop
    from .kollega.policy import load_config

    return purge_loop(_server._kollega_path, load_config)


def _castle_loop():
    """Upkeep of the castle inbox queue once a minute. Touches the database only if it exists; with castle.enabled
    off it also invalidates every open job."""
    from .castle.loop import purge_loop
    from .castle.policy import load_config

    return purge_loop(_server._castle_path, load_config)


# (config-sektion, flagga, loop-fabrik) — ordningen avgör lindningsordningen.
_BACKGROUND_LOOPS = (
    ("brief", "enabled", _brief_loop),
    ("calendar_sync", "enabled", _calendar_sync_loop),
    ("booking", "purge_enabled", _consent_purge_loop),
    ("booking", "reminders_enabled", _reminders_loop),
    ("booking", "watch_enabled", _booking_watch_loop),
    ("trash", "auto_purge_enabled", _trash_auto_purge_loop),  # per project: acl.yaml trash_auto_purge (off unless true)
    ("file_events", "purge_enabled", _file_events_purge_loop),  # only if the database exists
    ("file_store", "sync_enabled", _file_store_sync_loop),  # only projects with the gate exactly true and the project active
    ("file_store", "health_enabled", _file_store_health_loop),  # likewise: probe and alarm
    ("kollega", "purge_enabled", _kollega_loop),  # only if the database exists
    ("castle", "purge_enabled", _castle_loop),  # only if the database exists
)


def _wrap_lifespan_with_task(starlette_app, make_coro) -> None:
    """Starlette dropped add_event_handler(); wrap the router's lifespan
    context manager so the task starts/stops alongside FastMCP's own."""
    prior = starlette_app.router.lifespan_context

    @contextlib.asynccontextmanager
    async def lifespan(app):
        task = asyncio.create_task(make_coro())
        try:
            async with prior(app) as state:
                yield state
        finally:
            task.cancel()

    starlette_app.router.lifespan_context = lifespan


def install_background_loops(starlette_app, cfg: dict) -> None:
    for section, flag, make_coro in _BACKGROUND_LOOPS:
        if _memaix_cfg(cfg).get(section, {}).get(flag, True):
            _wrap_lifespan_with_task(starlette_app, make_coro)


# ----------------------------------------------------------------------
# Middleware
# ----------------------------------------------------------------------


class _BookingCorsBypass:
    """/book/* handles CORS itself, scoped to jimlov.se (booking/routes.py
    _cors_headers), including its own OPTIONS preflight responses. The
    app-wide CORSMiddleware only knows claude.ai — left in place it would
    intercept the booking preflight and 400 it before ever reaching
    booking/routes.py, since Starlette's CORSMiddleware answers every
    Access-Control-Request-Method OPTIONS itself instead of delegating.
    Route /book/* around it entirely rather than widening the claude.ai
    allowlist, which would apply CORS to every other route too."""

    def __init__(self, plain_app, cors_app):
        self._plain_app = plain_app
        self._cors_app = cors_app

    async def __call__(self, scope, receive, send):
        path = scope.get("path", "")
        is_booking = path.startswith(("/book/", "/booking/"))
        if scope["type"] == "http" and is_booking:
            await self._plain_app(scope, receive, send)
        else:
            await self._cors_app(scope, receive, send)


def wrap_middleware(starlette_app):
    # Browsers hitting the bare domain get the web UI, not the MCP 401 JSON.
    from .web.routes import BrowserRootRedirect

    starlette_app = BrowserRootRedirect(starlette_app)

    # Wrap with CORS so claude.ai browser requests aren't blocked.
    cors_wrapped = CORSMiddleware(
        app=starlette_app,
        allow_origins=["https://claude.ai", "https://api.claude.ai"],
        allow_methods=["GET", "POST", "DELETE", "OPTIONS"],
        allow_headers=["Authorization", "Content-Type", "mcp-session-id"],
        expose_headers=["mcp-session-id"],
    )
    return _BookingCorsBypass(starlette_app, cors_wrapped)


def assemble_http_app():
    """Build the Starlette app with Bearer-auth for HTTP transport."""
    cfg = config.load()
    configure_mcp_settings(cfg)

    mcp = _server.mcp
    mcp._custom_starlette_routes = custom_routes()
    starlette_app = mcp.streamable_http_app()

    # FastMCP appends custom_starlette_routes AFTER its built-in routes, so the
    # auto-generated /.well-known/oauth-protected-resource route wins.  Prepend
    # our handler into the Starlette router routes list so it matches first.
    starlette_app.router.routes.insert(
        0, Route("/.well-known/oauth-protected-resource", protected_resource_handler)
    )

    install_background_loops(starlette_app, cfg)
    return wrap_middleware(starlette_app)
