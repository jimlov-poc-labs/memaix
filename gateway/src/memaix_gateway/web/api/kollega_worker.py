# SPDX-License-Identifier: AGPL-3.0-or-later
"""REST routes for the kollegarelä worker (NOT MCP tools, so ChatGPT can never forge an answer):

  GET  /api/kollega/next              long-poll, hands out one queued job
  POST /api/kollega/answer/{id}       the answer (status ok|error), or a heartbeat (status working)

Same bearer chain as the upload route (web/api/files_upload.py, which supplies _authenticate): valid Hydra JWT with
aud and exp, then the subject must be the ONE service client pinned in memaix.yaml (kollega.worker_client_id) whose
``tools`` are only the two pseudo-tools below and whose ``projects`` are only ``kollega``, acting as a non-admin
collaborator. Rate limit per subject BEFORE authorisation. The kill switch is read on every request and on every
turn of the long-poll; when it is off nothing is handed out or accepted and open jobs are invalidated. Errors carry a
short code only, never content."""

from __future__ import annotations

import asyncio
import json
import logging
import secrets
import time

from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from ...acl import AccessDenied, Acl, ServiceClient
from ...kollega import policy
from ...kollega.store import ERR_RE, ID_RE, MAX_ANSWER_BYTES, KollegaError, expire_if_exists, hash_token
from .files_upload import _authenticate, _Deny, _err, _server

logger = logging.getLogger(__name__)

POLL_TOOL = "kollega_worker_poll"  # pseudo-tools: only values in service_clients.<id>.tools
ANSWER_TOOL = "kollega_worker_answer"
WORKER_TOOLS = frozenset({POLL_TOOL, ANSWER_TOOL})
MAX_WAIT_S = 25
RATE_LIMIT = 60  # per subject and route, per window
RATE_WINDOW_S = 60
MAX_BODY_BYTES = 64 * 1024
_POLL_STEP_S = 1.0
_polling = False  # one long-poll at a time (set and cleared with no await in between check and set)


def _audit(user: str, ok: bool, msg: str) -> None:
    try:
        _server()._get_audit().log(user, policy.PROJECT, "kollega_worker", ok, msg)
    except Exception:  # noqa: BLE001
        logger.exception("kollega worker audit write failed")


def _authorise(acl: Acl, access, tool: str, cfg: policy.KollegaConfig) -> ServiceClient:
    sc = acl.service_client(access.subject)
    if sc is None:
        raise _Deny("forbidden", 403, f"subject {access.subject} is not a service client")
    if not policy.same(sc.client_id, cfg.worker_client_id):
        raise _Deny("forbidden", 403, "service client is not the configured kollega worker")
    if tool not in sc.tools or sc.tools - WORKER_TOOLS:
        raise _Deny("forbidden", 403, f"service client {sc.client_id} must hold only the kollega worker tools")
    if sc.projects != frozenset({policy.PROJECT}):
        raise _Deny("forbidden", 403, f"service client {sc.client_id} must be limited to project kollega")
    if acl.is_admin(sc.acts_as):
        raise _Deny("forbidden", 403, f"service client {sc.client_id} acts as an admin")
    try:
        acl.enforce(sc.acts_as, policy.PROJECT, "collaborator")
    except AccessDenied as exc:
        raise _Deny("forbidden", 403, str(exc)) from exc
    return sc


def _check_enabled() -> policy.KollegaConfig:
    """The kill switch. Off: open jobs are invalidated and the request is refused with 503."""
    cfg = policy.load_config()
    if not cfg.enabled or not cfg.worker_client_id:
        expire_if_exists(_server()._kollega_path())
        raise _Deny("disabled", 503, "denied: disabled", headers={"Retry-After": "60"})
    return cfg


async def _gate(request: Request, tool: str, rate_key: str) -> tuple[ServiceClient, policy.KollegaConfig]:
    access = await _authenticate(request)
    # Per verified subject and BEFORE authorise (a valid but unauthorised token can't flood anything).
    if not _server()._rate_limiter.check(f"{rate_key}:{access.subject}", RATE_LIMIT, RATE_WINDOW_S):
        raise _Deny("rate_limited", 429, log_audit=False)
    cfg = _check_enabled()
    try:
        sc = _authorise(_server()._get_acl(), access, tool, cfg)
    except _Deny as deny:
        if deny.status == 403:
            # Subject and reason only, never request content.
            logger.warning("kollega worker denied: subject=%r reason=%r", access.subject, deny.audit)
        raise
    return sc, cfg


def _deny_response(deny: _Deny, user: str) -> JSONResponse:
    if user != "-" and deny.log_audit:
        _audit(user, False, deny.audit)
    else:
        logger.info("kollega worker request refused: %s", deny.code)
    return _err(deny.code, deny.status, deny.headers, deny.message)


async def api_kollega_next(request: Request) -> Response:
    global _polling
    user = "-"
    try:
        try:
            wait = int(request.query_params.get("wait", str(MAX_WAIT_S)))
        except ValueError as exc:
            raise _Deny("bad_wait", 400) from exc
        wait = max(0, min(wait, MAX_WAIT_S))
        sc, _cfg = await _gate(request, POLL_TOOL, "kollega_next")
        user = sc.acts_as
        if _polling:
            raise _Deny("busy", 429, "denied: second concurrent poll", headers={"Retry-After": "5"})
        _polling = True
        try:
            return await _poll(user, wait)
        finally:
            _polling = False
    except _Deny as deny:
        return _deny_response(deny, user)
    except Exception:  # noqa: BLE001
        logger.exception("kollega next failed unexpectedly")
        return _err("internal_error", 500)


async def _poll(user: str, wait: int) -> Response:
    store = _server()._get_kollega()
    await asyncio.to_thread(store.touch_worker)
    deadline = time.monotonic() + wait
    while True:
        _check_enabled()  # every turn: a switch flipped mid-poll stops the hand-out
        token = secrets.token_urlsafe(24)
        job = await asyncio.to_thread(store.claim, hash_token(token))
        if job is not None:
            _audit(user, True, f"claimed job {job['id']}")
            return JSONResponse(
                {"id": job["id"], "topic": job["topic"], "question": job["question"], "claim_token": token, "deadline": job["deadline"]},
                headers={"Cache-Control": "no-store"},
            )
        if time.monotonic() >= deadline:
            return Response(status_code=204, headers={"Cache-Control": "no-store"})
        await asyncio.sleep(_POLL_STEP_S)


def _declared_length(request: Request) -> int:
    if request.headers.get("transfer-encoding"):
        raise _Deny("length_required", 411)
    raw = request.headers.get("content-length")
    if raw is None:
        raise _Deny("length_required", 411)
    raw = raw.strip()
    if not raw.isascii() or not raw.isdigit():
        raise _Deny("bad_length", 400)
    length = int(raw)
    if length == 0:
        raise _Deny("empty_body", 400)
    if length > MAX_BODY_BYTES:
        raise _Deny("too_large", 413)
    return length


async def _read_body(request: Request, declared: int) -> dict:
    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > declared:
            raise _Deny("too_large", 413)
        chunks.append(chunk)
    if total != declared:
        raise _Deny("bad_length", 400)
    try:
        body = json.loads(b"".join(chunks))
    except ValueError as exc:  # UnicodeDecodeError is a ValueError
        raise _Deny("bad_json", 400) from exc
    if not isinstance(body, dict):
        raise _Deny("bad_json", 400)
    return body


def _fields(body: dict) -> tuple[str, str, str]:
    token, status, answer = body.get("claim_token"), body.get("status"), body.get("answer", "")
    if not isinstance(token, str) or not 8 <= len(token) <= 200 or status not in ("ok", "error", "working") or not isinstance(answer, str):
        raise _Deny("bad_body", 400)
    if status == "ok" and not answer.strip():
        raise _Deny("bad_body", 400)  # an empty "ok" answer would be stored as a delivered, empty result
    if len(answer.encode("utf-8")) > MAX_ANSWER_BYTES:
        raise _Deny("too_large", 413)
    return token, status, answer


async def api_kollega_answer(request: Request) -> Response:
    user = "-"
    job_id = request.path_params.get("id", "")
    try:
        sc, _cfg = await _gate(request, ANSWER_TOOL, "kollega_answer")
        user = sc.acts_as
        if not isinstance(job_id, str) or not ID_RE.fullmatch(job_id):
            raise _Deny("not_found", 404)
        body = await _read_body(request, _declared_length(request))
        token, status, answer = _fields(body)
        store = _server()._get_kollega()
        digest = hash_token(token)
        try:
            if status == "working":
                if not await asyncio.to_thread(store.heartbeat, job_id, digest):
                    raise KollegaError("conflict")
                return JSONResponse({"status": "working"}, headers={"Cache-Control": "no-store"})
            if status == "ok":
                err = None
            else:
                err = answer if ERR_RE.fullmatch(answer) else "error"
            outcome = await asyncio.to_thread(
                lambda: store.complete(job_id, digest, ok=status == "ok", answer=answer if status == "ok" else None, err=err)
            )
        except KollegaError as exc:
            raise _Deny("conflict", 409, f"refused answer for job {job_id}: {exc.code}") from exc
        _audit(user, True, f"answer {status} for job {job_id} ({outcome})")
        return JSONResponse({"status": outcome}, headers={"Cache-Control": "no-store"})
    except _Deny as deny:
        return _deny_response(deny, user)
    except Exception:  # noqa: BLE001
        logger.exception("kollega answer failed unexpectedly")
        return _err("internal_error", 500)
