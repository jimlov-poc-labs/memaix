# SPDX-License-Identifier: AGPL-3.0-or-later
"""Script upload of binary files to a project's Nextcloud area:
PUT /api/files/{project}/{path} with the raw file as the request body.

Unlike the /app/api/* routes (signed session cookie) this one is for headless
scripts, so it is authenticated with the same Hydra JWT as the MCP surface.
Custom routes get NO bearer enforcement from FastMCP (its auth middleware only
parses a token; RequireAuthMiddleware wraps just the MCP endpoint), so every
check is made here, in this order, and each one fails closed:

  1. valid JWT (signature, issuer, audience, exp present and in the future)
  2. subject is a registered service client (acl.yaml service_clients)
  3. the client's ``tools`` contain the pseudo-tool ``nc_files_upload`` and its
     ``projects`` contain the project (empty list = nothing)
  4. acts_as user has at least collaborator on the project
  5. rate limit per client
  6. Content-Length present, > 0 and <= MAX_UPLOAD_BYTES (before any body read)
  7. path and extension allowlist, then the streamed body: byte count, sha256,
     magic bytes against the extension
  8. the project's own Nextcloud account (registry, same as the download
     route), never overwriting (If-None-Match: *)

The file is spooled to a temporary file, never held whole in memory. Errors
carry a short code only: no paths, no upstream detail, no secrets."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import tempfile
import time
import weakref
from urllib.parse import unquote

import requests
from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import JSONResponse

from ...acl import AccessDenied, Acl, ServiceClient
from ...connectors.adapters.files_webdav import AdapterError, FileExists
from ...file_events import CAUSE_DENIED, CAUSE_FAILED, CAUSE_UNCERTAIN, EventFields
from ...paths import validate_relative_path
from ...tools.files_routed import WriteRefused, nc_write_guard
from .upload_content import (
    OFFICE_EXTENSIONS,
    TEXT_EXTENSIONS,
    ContentRejected,
    Utf8TextCheck,
    check_office_archive,
)

logger = logging.getLogger(__name__)

TOOL_NAME = "nc_files_upload"  # pseudo-tool: only a value in service_clients.<id>.tools
MAX_UPLOAD_BYTES = 10 * 1024 * 1024
RATE_LIMIT = 10  # uploads per window per client
RATE_WINDOW_S = 60
ALLOWED_EXTENSIONS = frozenset({"png", "jpg", "jpeg", "webp", "gif", "pdf", "docx", "xlsx", "pptx", "csv", "txt"})
MAX_PATH_CHARS = 1024
CHECK_TIMEOUT_S = 10  # archive check; the worker thread cannot be killed, see _check_office_timed
BODY_TIMEOUT_S = 120  # total time allowed for streaming the body in (slow-body guard)
MAX_CONCURRENT_UPLOADS = 4  # simultaneous uploads to Nextcloud (each holds a pool thread)
_BAD_PATH = "bad path"
_HEAD_BYTES = 16
_ZIP_LOCAL_HEADER = b"PK\x03\x04"
_SPOOL_MEMORY = 1024 * 1024


def _err(code: str, status: int, headers: dict | None = None) -> JSONResponse:
    return JSONResponse({"error": code}, status_code=status, headers={"Cache-Control": "no-store", **(headers or {})})


# One semaphore per running event loop, created on first use (an asyncio
# primitive must not be shared between loops, and import time has no loop).
_slots: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore]" = weakref.WeakKeyDictionary()


def _slot_semaphore() -> asyncio.Semaphore:
    loop = asyncio.get_running_loop()
    sem = _slots.get(loop)
    if sem is None:
        sem = _slots[loop] = asyncio.Semaphore(MAX_CONCURRENT_UPLOADS)
    return sem


# file event cause per refusal code (anything else: "failed"); an upstream error may have reached the server
_DENY_CAUSES = {
    "write_refused": CAUSE_DENIED, "bad_path": CAUSE_DENIED, "busy": CAUSE_DENIED, "upstream_error": CAUSE_UNCERTAIN,
}


class _Deny(Exception):
    def __init__(self, code: str, status: int, audit: str = "", *, log_audit: bool = True, headers: dict | None = None):
        super().__init__(code)
        self.code = code
        self.status = status
        self.audit = audit or code
        self.log_audit = log_audit
        self.headers = headers


# ---------------------------------------------------------------------------
# Small, separately testable pieces
# ---------------------------------------------------------------------------


def normalise_path(raw) -> str:
    """Relative path with empty and '.' segments dropped, so './a.png' and
    'a.png' are the same file. Raises ValueError for anything unacceptable:
    absolute (leading '/'), '..', backslash, control chars, hidden segments,
    too long."""
    if not isinstance(raw, str) or not raw or raw.startswith("/"):
        raise ValueError(_BAD_PATH)
    if len(raw) > MAX_PATH_CHARS or "\\" in raw or any(ord(c) < 32 or ord(c) == 127 for c in raw):
        raise ValueError(_BAD_PATH)
    segments = [s for s in raw.split("/") if s not in ("", ".")]
    if not segments or any(s.startswith(".") or s.rstrip() != s for s in segments):
        raise ValueError(_BAD_PATH)  # includes '..' and hidden names
    rel = "/".join(segments)
    validate_relative_path(rel)
    # A '%2e%2e' that survived decoding once would become '..' in the WebDAV
    # server; refuse a path that changes meaning when decoded again.
    if any(s in ("..", ".") for s in unquote(rel).split("/")):
        raise ValueError(_BAD_PATH)
    return rel


def extension_of(rel: str) -> str:
    """The one allowed extension of the file name, lower-case. Raises
    ValueError for no extension, a second extension (x.png.exe, x.exe.png) or
    one outside the allowlist."""
    name = rel.rsplit("/", 1)[-1]
    if name.count(".") != 1 or name.endswith("."):
        raise ValueError("bad extension")
    stem, ext = name.rsplit(".", 1)
    ext = ext.lower()
    if not stem or ext not in ALLOWED_EXTENSIONS:
        raise ValueError("bad extension")
    return ext


def magic_matches(ext: str, head: bytes) -> bool:
    if ext == "png":
        return head.startswith(b"\x89PNG\r\n\x1a\n")
    if ext in ("jpg", "jpeg"):
        return head.startswith(b"\xff\xd8\xff")
    if ext == "gif":
        return head.startswith((b"GIF87a", b"GIF89a"))
    if ext == "webp":
        return len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"WEBP"
    if ext == "pdf":
        return head.startswith(b"%PDF-")
    if ext in OFFICE_EXTENSIONS:
        return head.startswith(_ZIP_LOCAL_HEADER)  # the archive itself is checked in _check_office
    # csv/txt have no magic; their bytes are checked while streaming. Anything else: no.
    return ext in TEXT_EXTENSIONS


def _bearer(request: Request) -> str | None:
    header = request.headers.get("authorization", "")
    scheme, _, token = header.partition(" ")
    token = token.strip()
    if scheme.lower() != "bearer" or not token:
        return None
    return token


def _server():
    from ... import server

    return server


def _audit(user: str, project: str, ok: bool, msg: str) -> None:
    try:
        _server()._get_audit().log(user, project, TOOL_NAME, ok, msg)
    # Audit trouble must not turn a denial into an allow or a 500.
    except Exception:  # noqa: BLE001
        logger.warning("audit write failed for %s", TOOL_NAME)


def _registry():
    from ...connectors.registry import default_registry

    return default_registry()


def _files_backend(acl: Acl, user: str, project: str):
    """The project's own files backend (registry, same as the download route),
    or None when the project has none."""
    from ...server import _get_token_store

    try:
        return _registry().get(acl, _get_token_store(), project, "files", user)
    except ValueError:
        return None


# ---------------------------------------------------------------------------
# Authentication and authorisation (steps 1-4)
# ---------------------------------------------------------------------------


async def _authenticate(request: Request):
    """Verified AccessToken, or raise _Deny(401)."""
    token = _bearer(request)
    if token is None:
        raise _Deny("not_authenticated", 401)
    verifier = getattr(_server().mcp, "_token_verifier", None)
    # No verifier, or one that would skip the audience check, means we cannot
    # prove the token was minted for this server: refuse rather than guess.
    if verifier is None or not getattr(verifier, "_audiences", None):
        logger.error("files upload refused: token verifier or audience not configured")
        raise _Deny("not_authenticated", 401)
    try:
        access = await verifier.verify_token(token)
    except Exception:  # noqa: BLE001
        access = None
    if access is None or not access.subject or not isinstance(access.subject, str):
        raise _Deny("not_authenticated", 401)
    if not access.expires_at or access.expires_at <= int(time.time()):
        raise _Deny("not_authenticated", 401)
    return access


def _authorise(acl: Acl, access, project: str) -> ServiceClient:
    sc = acl.service_client(access.subject)
    if sc is None:
        # A plain user token (or unknown subject) is not allowed to upload here.
        raise _Deny("forbidden", 403, f"subject {access.subject} is not a service client")
    if not project or TOOL_NAME not in sc.tools:
        raise _Deny("forbidden", 403, f"service client {sc.client_id} lacks {TOOL_NAME}")
    if project not in sc.projects:
        raise _Deny("forbidden", 403, f"service client {sc.client_id} not allowed in this project")
    # Admin is an implicit owner on every project, so an admin acts_as would
    # make the project allowlist the only barrier. Refuse it outright.
    if acl.is_admin(sc.acts_as):
        raise _Deny("forbidden", 403, f"service client {sc.client_id} acts as an admin")
    try:
        acl.enforce(sc.acts_as, project, "collaborator")
    except AccessDenied as exc:
        raise _Deny("forbidden", 403, str(exc)) from exc
    return sc


# ---------------------------------------------------------------------------
# Body handling (step 6-7)
# ---------------------------------------------------------------------------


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
        raise _Deny("empty_file", 400)
    if length > MAX_UPLOAD_BYTES:
        raise _Deny("too_large", 413)
    return length


class _BodyState:
    """Running totals for one streamed body: size, sha256, first bytes, spool."""

    def __init__(self, declared: int, ext: str):
        self.declared = declared
        self.ext = ext
        # Closed by _spool_body on every failure path, by _store otherwise.
        self.spool = tempfile.SpooledTemporaryFile(max_size=_SPOOL_MEMORY)  # noqa: SIM115
        self.digest = hashlib.sha256()
        self.head = b""
        self.total = 0
        self.text = Utf8TextCheck() if ext in TEXT_EXTENSIONS else None

    def feed(self, chunk: bytes) -> None:
        self.total += len(chunk)
        if self.total > self.declared or self.total > MAX_UPLOAD_BYTES:
            raise _Deny("too_large", 413, "body longer than declared")
        if len(self.head) < _HEAD_BYTES:
            self.head += chunk[: _HEAD_BYTES - len(self.head)]
            if len(self.head) >= _HEAD_BYTES and not magic_matches(self.ext, self.head):
                raise _Deny("bad_content", 415, "content does not match extension")
        self._check_text(chunk)
        self.digest.update(chunk)
        self.spool.write(chunk)

    def _check_text(self, chunk: bytes) -> None:
        if self.text is None:
            return
        try:
            self.text.feed(chunk)
        except ContentRejected as exc:
            raise _Deny("bad_content", 415, "content does not match extension") from exc

    def finish(self) -> None:
        if self.total == 0:
            raise _Deny("empty_file", 400)
        if self.total != self.declared:
            raise _Deny("bad_length", 400, "body shorter than declared")
        if not magic_matches(self.ext, self.head):
            raise _Deny("bad_content", 415, "content does not match extension")
        self._finish_text()

    def _finish_text(self) -> None:
        if self.text is None:
            return
        try:
            self.text.finish()
        except ContentRejected as exc:
            raise _Deny("bad_content", 415, "content does not match extension") from exc


def _check_office(spool, ext: str) -> None:
    """ZIP-level content check for docx/xlsx/pptx (central directory only)."""
    if ext not in OFFICE_EXTENSIONS:
        return
    try:
        check_office_archive(spool, ext)
    except ContentRejected as exc:
        raise _Deny("bad_content", 415, "archive content does not match extension") from exc


async def _check_office_timed(spool, ext: str) -> None:
    """The archive check in a worker thread with a deadline. A thread cannot be
    cancelled: on timeout it runs on until it notices the closed spool (the
    caller closes it) and fails. The work is bounded (central directory at most
    2 MiB, 2000 entries), so this is a safety net, not the normal path."""
    async with asyncio.timeout(CHECK_TIMEOUT_S):
        await run_in_threadpool(_check_office, spool, ext)


async def _spool_body(request: Request, declared: int, ext: str):
    """Stream the body to a temp file. Returns (spool, size, sha256 hex).
    Aborts at once on more bytes than declared (Content-Length can lie), on
    a short body, or on the wrong magic bytes. Caller closes the spool."""
    state = _BodyState(declared, ext)
    try:
        async with asyncio.timeout(BODY_TIMEOUT_S):
            async for chunk in request.stream():
                if chunk:
                    state.feed(chunk)
        state.finish()
        await _check_office_timed(state.spool, ext)
    except TimeoutError as exc:
        state.spool.close()
        raise _Deny("timeout", 408, "denied: timeout") from exc
    except BaseException:
        state.spool.close()
        raise
    return state.spool, state.total, state.digest.hexdigest()


# ---------------------------------------------------------------------------
# The route
# ---------------------------------------------------------------------------


async def api_files_upload(request: Request) -> JSONResponse:
    """PUT /api/files/{project}/{path} — raw body, new files only."""
    project = request.path_params.get("project", "")
    raw_path = request.path_params.get("path", "")
    user = "-"
    try:
        access = await _authenticate(request)
        user = f"sub:{access.subject}"
        # Per verified subject and BEFORE authorise: a valid but unauthorised
        # token can then not flood the audit log. Throttled attempts are not
        # audited for the same reason (server log only).
        if not _server()._rate_limiter.check(f"upload:{access.subject}", RATE_LIMIT, RATE_WINDOW_S):
            raise _Deny("rate_limited", 429, log_audit=False)
        sc = _authorise(_server()._get_acl(), access, project)
        user = sc.acts_as
        declared = _declared_length(request)
        try:
            rel = normalise_path(raw_path)
            ext = extension_of(rel)
        except ValueError as exc:
            raise _Deny("bad_path", 400, "rejected path or extension") from exc
        return await _store(request, sc, project, rel, ext, declared)
    except _Deny as deny:
        if user != "-" and deny.log_audit:  # unauthenticated/throttled noise stays out of the audit log
            _audit(user, project, False, deny.audit)
        else:
            logger.info("files upload refused: %s", deny.code)
        return _err(deny.code, deny.status, deny.headers)
    # Fail closed with a bare code; detail goes only to the server log.
    except Exception:  # noqa: BLE001
        logger.exception("files upload failed unexpectedly")
        if user != "-":
            _audit(user, project, False, "internal error")
        return _err("internal_error", 500)


def _busy() -> _Deny:
    return _Deny("busy", 503, "denied: busy", headers={"Retry-After": "5"})


async def _put_checked(acl, sc: ServiceClient, project: str, backend, rel: str, spool, size: int) -> None:
    """The PUT, with the router, hook and cache guard in nextcloud mode (a no-op otherwise). A refusal or failure
    is a _Deny and, for a project in nextcloud mode, a file event with ok=0."""
    try:
        try:
            with nc_write_guard(acl, sc.acts_as, project, rel, size=size) as target:
                await run_in_threadpool(backend.put_stream, target, spool, size)
        except FileExists as exc:
            raise _Deny("exists", 409, f"refused to overwrite {rel}") from exc
        except WriteRefused as exc:
            raise _Deny("write_refused", 403, f"refused: {exc}") from exc
        except ValueError as exc:
            raise _Deny("bad_path", 400, "adapter rejected path") from exc
        except (requests.RequestException, AdapterError) as exc:
            logger.warning("files upload upstream error: %s", type(exc).__name__)
            raise _Deny("upstream_error", 502, "upstream error") from exc
    except _Deny as deny:
        _server()._record_file_event(
            sc.acts_as, project, TOOL_NAME, EventFields("create", rel, size), False, sc.client_id, _DENY_CAUSES.get(deny.code, CAUSE_FAILED),
        )
        raise


async def _store(request: Request, sc: ServiceClient, project: str, rel: str, ext: str, declared: int):
    acl = _server()._get_acl()
    backend = _files_backend(acl, sc.acts_as, project)
    if backend is None:
        raise _Deny("no_files", 404, "project has no files area")
    sem = _slot_semaphore()
    # First line of defence: refuse before reading a single body byte.
    if sem.locked():
        raise _busy()
    spool, size, sha256 = await _spool_body(request, declared, ext)
    # Second line: the slots may have filled while the body streamed in. No
    # await between locked() and acquire(), so a free slot is taken atomically.
    if sem.locked():
        spool.close()
        raise _busy()
    await sem.acquire()
    try:
        await _put_checked(acl, sc, project, backend, rel, spool, size)
    finally:
        sem.release()
        spool.close()
    _audit(sc.acts_as, project, True, f"uploaded {rel} ({size} bytes, sha256 {sha256[:12]})")
    _server()._record_file_event(sc.acts_as, project, TOOL_NAME, EventFields("create", rel, size), True, sc.client_id)
    return JSONResponse(
        {"project": project, "path": rel, "size": size, "sha256": sha256},
        status_code=201,
        headers={"Cache-Control": "no-store"},
    )
