# SPDX-License-Identifier: AGPL-3.0-or-later
"""PUT /api/files/{project}/{path}: bearer-authenticated script upload.

Real JWTs (RSA key generated here) go through a real HydraTokenVerifier whose
JWKS client is replaced by a stub, so the expired / wrong-audience / wrong-key
cases test the production verifier, not a stand-in. The route is mounted on a
bare Starlette app with no auth middleware, exactly the situation custom routes
are in under FastMCP."""

from __future__ import annotations

import asyncio
import hashlib
import io
import os
import struct
import threading
import time
import warnings
import zipfile
from types import SimpleNamespace

import jwt
import pytest
import requests
from cryptography.hazmat.primitives.asymmetric import rsa
from starlette.applications import Starlette
from starlette.testclient import TestClient

from memaix_gateway import server
from memaix_gateway.acl import Acl
from memaix_gateway.auth.token import HydraTokenVerifier
from memaix_gateway.connectors.adapters.files_webdav import AdapterError, FileExists, WebDavFilesAdapter
from memaix_gateway.safety.audit import AuditLog
from memaix_gateway.web import routes as web_routes_mod
from memaix_gateway.web.api import files_upload as up
from memaix_gateway.web.api import upload_content as uc

ISS = "https://mcp.example.test"
AUD = "https://mcp.example.test"
CLIENT = "svc-uploader-0001"
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
JPG = b"\xff\xd8\xff\xe0" + b"\x00" * 64
GIF = b"GIF89a" + b"\x00" * 64
WEBP = b"RIFF\x24\x00\x00\x00WEBPVP8 " + b"\x00" * 32
PDF = b"%PDF-1.7\n" + b"\x00" * 64

_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
_OTHER_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)


def mint(sub=CLIENT, *, aud=AUD, iss=ISS, exp=3600, key=_KEY, drop_exp=False):
    claims = {"sub": sub, "iss": iss, "aud": aud, "iat": int(time.time())}
    if not drop_exp:
        claims["exp"] = int(time.time()) + exp
    return jwt.encode(claims, key, algorithm="RS256")


class _StubJwks:
    def get_signing_key_from_jwt(self, token):
        return SimpleNamespace(key=_KEY.public_key())


class FakeBackend:
    def __init__(self, label="proj"):
        self.label = label
        self.puts: list[tuple[str, bytes, int]] = []
        self.exists = False
        self.error: Exception | None = None

    def put_stream(self, path, fileobj, size):
        if self.error:
            raise self.error
        if self.exists:
            raise FileExists(path)
        fileobj.seek(0)
        self.puts.append((path, fileobj.read(), size))
        return "ok"


@pytest.fixture()
def rig(monkeypatch, tmp_path):
    acl = Acl.from_config(
        {
            "users": {
                "uploader": {"grants": {"proj": "collaborator", "other": "reader"}},
                "viewer": {"grants": {"proj": "reader"}},
                "root": {"admin": True, "grants": {}},
                "alice": {"oauth_subjects": ["alice"], "grants": {"proj": "owner"}},
            },
            "projects": {"proj": {"vault": "/v/p"}, "other": {"vault": "/v/o"}, "third": {"vault": "/v/t"}},
            "service_clients": {
                CLIENT: {"acts_as": "uploader", "tools": [up.TOOL_NAME], "projects": ["proj", "other"]},
                "svc-no-tool": {"acts_as": "uploader", "tools": ["email_search"], "projects": ["proj"]},
                "svc-empty": {"acts_as": "uploader", "tools": [], "projects": []},
                "svc-reader": {"acts_as": "viewer", "tools": [up.TOOL_NAME], "projects": ["proj"]},
                "svc-admin": {"acts_as": "root", "tools": [up.TOOL_NAME], "projects": ["proj"]},
                "svc-third": {"acts_as": "uploader", "tools": [up.TOOL_NAME], "projects": ["third"]},
            },
        }
    )
    AuditLog._clear_instances()
    audit = AuditLog.for_path(tmp_path / "audit.db")
    monkeypatch.setattr(server, "_acl", acl)
    monkeypatch.setattr(server, "_audit", audit)
    monkeypatch.setattr(server, "_get_token_store", lambda: None)
    server._rate_limiter._reset()
    verifier = HydraTokenVerifier("http://jwks.invalid/jwks.json", ISS, [AUD, AUD + "/"])
    verifier._jwks_client = _StubJwks()
    monkeypatch.setattr(server.mcp, "_token_verifier", verifier, raising=False)
    backend = FakeBackend()
    used: list[tuple[str, str]] = []

    class Reg:
        def get(self, acl_, store, project, capability, user):
            used.append((project, user))
            assert capability == "files"
            return backend

    monkeypatch.setattr(up, "_registry", lambda: Reg())
    client = TestClient(Starlette(routes=web_routes_mod.web_routes))
    return SimpleNamespace(client=client, backend=backend, used=used, audit=audit, acl=acl, monkeypatch=monkeypatch)


def put(rig, path="proj/a.png", body=PNG, token=None, headers=None):
    h = {} if token is None else {"Authorization": f"Bearer {token}"}
    h.update(headers or {})
    return rig.client.put(f"/api/files/{path}", content=body, headers=h)


def ok_put(rig, path="proj/a.png", body=PNG, **kw):
    return put(rig, path, body, token=mint(), **kw)


def audit_rows(rig):
    return rig.audit._conn.execute("SELECT user, project, tool, ok, detail FROM audit").fetchall()


# ------------------------------------------------------------------ happy path


def test_upload_ok_returns_size_and_sha256(rig):
    r = ok_put(rig)
    assert r.status_code == 201
    assert r.json() == {"project": "proj", "path": "a.png", "size": len(PNG), "sha256": hashlib.sha256(PNG).hexdigest()}
    assert rig.backend.puts == [("a.png", PNG, len(PNG))]
    rows = audit_rows(rig)
    assert rows[-1][:4] == ("uploader", "proj", "nc_files_upload", 1)


@pytest.mark.parametrize(
    "name,body",
    [("a.png", PNG), ("a.JPG", JPG), ("a.jpeg", JPG), ("a.webp", WEBP), ("a.gif", GIF), ("a.PDF", PDF)],
)
def test_all_allowed_types(rig, name, body):
    assert ok_put(rig, f"proj/dir/{name}", body).status_code == 201
    assert rig.backend.puts[-1][0] == f"dir/{name}"


def test_dot_segment_normalised_same_as_plain():
    assert up.normalise_path("./a.png") == up.normalise_path("a.png") == "a.png"
    assert up.normalise_path("d//./e/a.png") == "d/e/a.png"


# ------------------------------------------------------------------ authentication


def test_no_token_401(rig):
    assert put(rig).status_code == 401
    assert rig.backend.puts == []


def test_wrong_scheme_and_empty_bearer_401(rig):
    assert put(rig, headers={"Authorization": "Basic abc"}).status_code == 401
    assert put(rig, headers={"Authorization": "Bearer "}).status_code == 401


def test_garbage_token_401(rig):
    assert put(rig, token="not.a.jwt").status_code == 401


def test_expired_token_401(rig):
    assert put(rig, token=mint(exp=-60)).status_code == 401


def test_token_without_exp_401(rig):
    assert put(rig, token=mint(drop_exp=True)).status_code == 401


def test_wrong_audience_401(rig):
    assert put(rig, token=mint(aud="https://elsewhere.example")).status_code == 401


def test_wrong_issuer_401(rig):
    assert put(rig, token=mint(iss="https://evil.example")).status_code == 401


def test_token_signed_with_other_key_401(rig):
    assert put(rig, token=mint(key=_OTHER_KEY)).status_code == 401


def test_no_verifier_configured_denies(rig):
    rig.monkeypatch.setattr(server.mcp, "_token_verifier", None, raising=False)
    assert put(rig, token=mint()).status_code == 401


def test_verifier_without_audience_denies(rig):
    v = HydraTokenVerifier("http://jwks.invalid/jwks.json", ISS, None)
    v._jwks_client = _StubJwks()
    rig.monkeypatch.setattr(server.mcp, "_token_verifier", v, raising=False)
    assert put(rig, token=mint(aud="anything")).status_code == 401


# ------------------------------------------------------------------ authorisation


def test_plain_user_token_without_service_client_403(rig):
    r = put(rig, token=mint(sub="alice"))
    assert r.status_code == 403 and r.json()["error"] == "forbidden"
    assert rig.backend.puts == []
    assert audit_rows(rig)[-1][3] == 0


def test_unknown_subject_403(rig):
    assert put(rig, token=mint(sub="nobody")).status_code == 403


def test_service_client_without_pseudo_tool_403(rig):
    assert put(rig, token=mint(sub="svc-no-tool")).status_code == 403


def test_service_client_with_empty_lists_403(rig):
    assert put(rig, token=mint(sub="svc-empty")).status_code == 403


def test_project_not_in_client_projects_403(rig):
    # the acts_as user HAS collaborator there; only the client allowlist stops it
    rig.acl.users["uploader"]["grants"]["third"] = "collaborator"
    assert ok_put(rig, "third/a.png").status_code == 403
    assert rig.used == []


def test_unknown_project_403(rig):
    assert ok_put(rig, "nope/a.png").status_code == 403


def test_reader_role_403(rig):
    r = put(rig, token=mint(sub="svc-reader"))
    assert r.status_code == 403 and rig.backend.puts == []


def test_acts_as_reader_in_listed_project_403(rig):
    # svc-uploader is allowed in 'other' but its acts_as user only reads there
    assert ok_put(rig, "other/a.png").status_code == 403
    assert rig.backend.puts == []


def test_disabled_acts_as_403(rig):
    rig.acl.users["uploader"]["disabled"] = True
    assert ok_put(rig).status_code == 403


def test_authorisation_before_body_read_and_audit_has_no_content(rig):
    assert put(rig, token=mint(sub="alice")).status_code == 403
    assert all(PNG.hex() not in str(row) for row in audit_rows(rig))


# ------------------------------------------------------------------ size and framing


def test_content_length_too_large_413_without_reading(rig):
    r = ok_put(rig, body=PNG, headers={"Content-Length": str(up.MAX_UPLOAD_BYTES + 1)})
    assert r.status_code == 413 and rig.used == []


def test_streamed_body_over_cap_413(rig):
    big = PNG + b"\x00" * (up.MAX_UPLOAD_BYTES + 10)
    r = ok_put(rig, body=big, headers={"Content-Length": str(up.MAX_UPLOAD_BYTES)})
    assert r.status_code == 413 and rig.backend.puts == []


def test_body_longer_than_declared_413(rig):
    r = ok_put(rig, body=PNG, headers={"Content-Length": "20"})
    assert r.status_code == 413 and rig.backend.puts == []


def test_body_shorter_than_declared_400(rig):
    r = ok_put(rig, body=PNG, headers={"Content-Length": str(len(PNG) + 50)})
    assert r.status_code == 400 and r.json()["error"] == "bad_length"
    assert rig.backend.puts == []


def test_missing_content_length_411(rig):
    r = rig.client.put(
        "/api/files/proj/a.png", content=(c for c in [PNG]), headers={"Authorization": f"Bearer {mint()}"}
    )
    assert r.status_code == 411 and rig.backend.puts == []


def test_bad_content_length_400(rig):
    assert ok_put(rig, headers={"Content-Length": "abc"}).status_code == 400


def test_empty_file_400(rig):
    r = ok_put(rig, body=b"")
    assert r.status_code == 400 and r.json()["error"] == "empty_file"


# ------------------------------------------------------------------ path and content


def test_wrong_magic_415(rig):
    r = ok_put(rig, "proj/a.png", JPG)
    assert r.status_code == 415 and rig.backend.puts == []


def test_short_garbage_with_valid_extension_415(rig):
    assert ok_put(rig, "proj/a.pdf", b"hello").status_code == 415


def test_webp_needs_both_riff_and_webp(rig):
    assert ok_put(rig, "proj/a.webp", b"RIFF\x00\x00\x00\x00WAVEfmt ").status_code == 415


@pytest.mark.parametrize("name", ["a.exe", "a", "a.png.exe", "a.exe.png", "a.tar.pdf", ".png", "a.svg", "a.png.", "a.html"])
def test_bad_extension_400(rig, name):
    r = ok_put(rig, f"proj/{name}", PNG)
    assert r.status_code == 400 and r.json()["error"] == "bad_path"
    assert rig.backend.puts == []


def test_traversal_percent_encoded_400(rig):
    r = ok_put(rig, "proj/%2e%2e/x.png")
    assert r.status_code == 400 and r.json()["error"] == "bad_path"


def test_traversal_in_the_middle_400(rig):
    assert ok_put(rig, "proj/a/%2e%2e/%2e%2e/x.png").status_code == 400


def test_absolute_path_400(rig):
    r = ok_put(rig, "proj//etc/x.png")
    assert r.status_code == 400 and r.json()["error"] == "bad_path"


def test_backslash_nul_and_hidden_400(rig):
    assert ok_put(rig, "proj/a%5Cb.png").status_code == 400
    assert ok_put(rig, "proj/a%00.png").status_code == 400
    assert ok_put(rig, "proj/.hidden/a.png").status_code == 400


def test_only_path_directory_is_not_a_file(rig):
    assert ok_put(rig, "proj/").status_code in (400, 404, 405)
    assert rig.backend.puts == []


# ------------------------------------------------------------------ overwrite, upstream, limits


def test_existing_file_409(rig):
    rig.backend.exists = True
    r = ok_put(rig)
    assert r.status_code == 409 and r.json()["error"] == "exists"
    assert audit_rows(rig)[-1][3] == 0


def test_upstream_error_502_without_detail(rig):
    rig.backend.error = requests.ConnectionError("http://nc.internal/secret-path user:pw")
    r = ok_put(rig)
    assert r.status_code == 502 and "secret" not in r.text and "internal" not in r.text


def test_unexpected_error_500_without_detail(rig):
    rig.backend.error = RuntimeError("password=hunter2")
    r = ok_put(rig)
    assert r.status_code == 500 and "hunter2" not in r.text
    assert all("hunter2" not in str(row) for row in audit_rows(rig))


def test_project_without_files_area_404(rig):
    rig.monkeypatch.setattr(up, "_files_backend", lambda acl, user, project: None)
    assert ok_put(rig).status_code == 404


def test_rate_limit_after_ten(rig):
    codes = [ok_put(rig, f"proj/f{i}.png").status_code for i in range(12)]
    assert codes[:10] == [201] * 10
    assert codes[10:] == [429, 429]


def test_rate_limit_is_per_client(rig):
    for i in range(10):
        ok_put(rig, f"proj/f{i}.png")
    assert put(rig, "proj/z.png", token=mint(sub="svc-reader")).status_code == 403  # other client, not 429
    assert ok_put(rig, "proj/zz.png").status_code == 429


def test_failed_auth_does_not_use_rate_budget(rig):
    for _ in range(15):
        put(rig, token="junk")
    assert ok_put(rig).status_code == 201


# ------------------------------------------------------------------ isolation through the real registry


def test_isolation_uses_only_the_requested_projects_account(rig, monkeypatch):
    rig.acl.projects["proj"]["files"] = {"type": "webdav", "url": "http://nc.test/dav/proj/", "user": "acct-proj", "password_ref": "env:UPLOAD_TEST_PW_P"}
    rig.acl.projects["other"]["files"] = {"type": "webdav", "url": "http://nc.test/dav/other/", "user": "acct-other", "password_ref": "env:UPLOAD_TEST_PW_O"}
    rig.acl.users["uploader"]["grants"]["other"] = "collaborator"
    monkeypatch.setenv("UPLOAD_TEST_PW_P", "pw-p")
    monkeypatch.setenv("UPLOAD_TEST_PW_O", "pw-o")
    from memaix_gateway.connectors import registry as reg

    monkeypatch.setattr(up, "_registry", reg.default_registry)
    seen: list[tuple[str, str, tuple, dict]] = []

    def fake_request(method, url, **kw):
        seen.append((method, url, kw.get("auth"), {k: v for k, v in kw.items() if k in ("headers", "timeout")}))
        return SimpleNamespace(status_code=201, raise_for_status=lambda: None)

    monkeypatch.setattr(requests, "request", fake_request)
    assert ok_put(rig, "proj/d/a.png").status_code == 201
    assert ok_put(rig, "other/b.png").status_code == 201
    proj = [s for s in seen if "/dav/proj/" in s[1]]
    other = [s for s in seen if "/dav/other/" in s[1]]
    assert proj and other and len(proj) + len(other) == len(seen)
    assert {s[2] for s in proj} == {("acct-proj", "pw-p")}
    assert {s[2] for s in other} == {("acct-other", "pw-o")}
    puts = [s for s in seen if s[0] == "PUT"]
    assert all(s[3]["headers"]["If-None-Match"] == "*" for s in puts)
    assert all(s[3]["timeout"][1] > 15 for s in puts)


def test_backend_resolved_for_acts_as_in_requested_project(rig):
    ok_put(rig, "proj/a.png")
    assert rig.used == [("proj", "uploader")]


# ------------------------------------------------------------------ adapter put_stream


class FakeHttp:
    def __init__(self, put_status=201, mkcol=None):
        self.calls: list[tuple[str, str, dict]] = []
        self.put_status = put_status
        self.mkcol = mkcol or {}

    def request(self, method, url, **kw):
        self.calls.append((method, url, kw))
        status = self.mkcol.get(url, 201) if method == "MKCOL" else self.put_status

        def raise_for_status():
            if status >= 400:
                raise requests.HTTPError(f"{status}")

        return SimpleNamespace(status_code=status, raise_for_status=raise_for_status)


def _spool(data=b"abc"):
    import io

    return io.BytesIO(data)


def test_put_stream_mkcols_parents_then_puts_without_overwrite():
    http = FakeHttp(mkcol={"http://nc/dav/a": 405})
    ad = WebDavFilesAdapter("http://nc/dav", "u", "p", _http=http)
    ad.put_stream("/a/b/c.png", _spool(), 3)
    assert [(m, u) for m, u, _ in http.calls] == [("MKCOL", "http://nc/dav/a"), ("MKCOL", "http://nc/dav/a/b"), ("PUT", "http://nc/dav/a/b/c.png")]
    put_kw = http.calls[-1][2]
    assert put_kw["headers"] == {"If-None-Match": "*", "Content-Length": "3"}
    assert put_kw["timeout"] != 15


def test_put_stream_412_is_file_exists():
    ad = WebDavFilesAdapter("http://nc/dav", "u", "p", _http=FakeHttp(put_status=412))
    with pytest.raises(FileExists):
        ad.put_stream("a.png", _spool(), 3)


def test_put_stream_other_error_raises_and_bad_path_rejected():
    ad = WebDavFilesAdapter("http://nc/dav", "u", "p", _http=FakeHttp(put_status=500))
    with pytest.raises(AdapterError):
        ad.put_stream("a.png", _spool(), 3)
    with pytest.raises(ValueError):
        ad.put_stream("../a.png", _spool(), 3)


# ------------------------------------------------------------------ review round 1


def test_admin_acts_as_denied_even_with_tools_and_projects(rig):
    r = put(rig, token=mint(sub="svc-admin"))
    assert r.status_code == 403 and r.json()["error"] == "forbidden"
    assert rig.backend.puts == [] and rig.used == []
    assert "admin" in audit_rows(rig)[-1][4] and audit_rows(rig)[-1][3] == 0


def test_alg_none_token_401(rig):
    token = jwt.encode({"sub": CLIENT, "iss": ISS, "aud": AUD, "exp": int(time.time()) + 600}, None, algorithm="none")
    assert put(rig, token=token).status_code == 401


def test_hs256_token_401(rig):
    token = jwt.encode(
        {"sub": CLIENT, "iss": ISS, "aud": AUD, "exp": int(time.time()) + 600}, "x" * 40, algorithm="HS256"
    )
    assert put(rig, token=token).status_code == 401


def test_get_and_post_405(rig):
    h = {"Authorization": f"Bearer {mint()}"}
    assert rig.client.get("/api/files/proj/a.png", headers=h).status_code == 405
    assert rig.client.post("/api/files/proj/a.png", content=PNG, headers=h).status_code == 405


def test_throttled_and_unauthorised_flood_does_not_fill_audit(rig):
    for _ in range(30):
        put(rig, token=mint(sub="alice"))  # valid token, not a service client
    denied = [r for r in audit_rows(rig) if r[3] == 0]
    assert len(denied) == up.RATE_LIMIT  # the rest were throttled and not audited
    assert put(rig, token=mint(sub="alice")).status_code == 429


def _async_client(rig):
    import httpx

    app = Starlette(routes=web_routes_mod.web_routes)
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t")


def test_slow_body_times_out_408_and_is_audited(rig, monkeypatch):
    monkeypatch.setattr(up, "BODY_TIMEOUT_S", 0.2)

    async def hang():
        yield PNG[:10]
        await asyncio.sleep(5)
        yield PNG[10:]

    async def run():
        async with _async_client(rig) as c:
            return await c.put(
                "/api/files/proj/a.png",
                content=hang(),
                headers={"Authorization": f"Bearer {mint()}", "Content-Length": str(len(PNG))},
            )

    r = asyncio.run(run())
    assert r.status_code == 408 and r.json()["error"] == "timeout"
    assert rig.backend.puts == []
    assert audit_rows(rig)[-1][3:] == (0, "denied: timeout")


def test_concurrency_cap_fifth_gets_503_and_slots_are_released(rig, monkeypatch):
    gate = threading.Event()
    entered = threading.Semaphore(0)
    original = rig.backend.put_stream

    def blocking(path, fileobj, size):
        entered.release()
        gate.wait(10)
        return original(path, fileobj, size)

    rig.backend.put_stream = blocking

    async def one(c, i):
        return await c.put(
            f"/api/files/proj/f{i}.png", content=PNG, headers={"Authorization": f"Bearer {mint()}"}
        )

    async def run():
        async with _async_client(rig) as c:
            tasks = [asyncio.create_task(one(c, i)) for i in range(up.MAX_CONCURRENT_UPLOADS)]
            for _ in range(up.MAX_CONCURRENT_UPLOADS):
                assert await asyncio.to_thread(entered.acquire, True, 5)
            fifth = await one(c, 99)
            gate.set()
            first = await asyncio.gather(*tasks)
            after = await one(c, 100)  # every slot was released
            return fifth, first, after

    fifth, first, after = asyncio.run(run())
    assert fifth.status_code == 503 and fifth.headers["Retry-After"] == "5"
    assert [r.status_code for r in first] == [201] * up.MAX_CONCURRENT_UPLOADS
    assert after.status_code == 201


def test_slot_released_when_backend_raises(rig, monkeypatch):
    rig.backend.error = requests.ConnectionError("down")

    async def run():
        async with _async_client(rig) as c:
            codes = []
            for i in range(up.MAX_CONCURRENT_UPLOADS + 2):
                r = await c.put(
                    f"/api/files/proj/f{i}.png", content=PNG, headers={"Authorization": f"Bearer {mint()}"}
                )
                codes.append(r.status_code)
            return codes

    assert asyncio.run(run()) == [502] * (up.MAX_CONCURRENT_UPLOADS + 2)


class _SpoolSpy:
    """Records every spool the route creates so tests can assert it was closed."""

    def __init__(self, monkeypatch):
        self.spools = []
        real = up.tempfile.SpooledTemporaryFile

        def make(*a, **kw):
            sp = real(*a, **kw)
            self.spools.append(sp)
            return sp

        monkeypatch.setattr(up.tempfile, "SpooledTemporaryFile", make)

    def all_closed(self):
        return bool(self.spools) and all(sp.closed for sp in self.spools)


def test_spool_closed_on_timeout_path(rig, monkeypatch):
    spy = _SpoolSpy(monkeypatch)
    monkeypatch.setattr(up, "BODY_TIMEOUT_S", 0.2)

    async def hang():
        yield PNG[:10]
        await asyncio.sleep(5)

    async def run():
        async with _async_client(rig) as c:
            return await c.put(
                "/api/files/proj/a.png",
                content=hang(),
                headers={"Authorization": f"Bearer {mint()}", "Content-Length": str(len(PNG))},
            )

    assert asyncio.run(run()).status_code == 408
    assert spy.all_closed()


class _Locked:
    def locked(self):
        return True


def test_full_slots_503_before_body_is_read(rig, monkeypatch):
    spy = _SpoolSpy(monkeypatch)
    called = []

    async def forbidden(*a, **kw):
        called.append(1)
        raise AssertionError("body must not be read")

    monkeypatch.setattr(up, "_spool_body", forbidden)
    monkeypatch.setattr(up, "_slot_semaphore", lambda: _Locked())
    r = ok_put(rig)
    assert r.status_code == 503 and r.headers["Retry-After"] == "5" and r.json()["error"] == "busy"
    assert called == [] and spy.spools == [] and rig.backend.puts == []
    assert audit_rows(rig)[-1][3:] == (0, "denied: busy")


def test_slots_filled_during_streaming_503_and_spool_closed(rig, monkeypatch):
    spy = _SpoolSpy(monkeypatch)
    answers = iter([False, True])  # free at the early check, full at the late one

    class Flip:
        def locked(self):
            return next(answers)

    monkeypatch.setattr(up, "_slot_semaphore", lambda: Flip())
    r = ok_put(rig)
    assert r.status_code == 503 and rig.backend.puts == []
    assert spy.all_closed()


# ------------------------------------------------------------------ office / csv / txt

_MAIN_PART = {"docx": "word/document.xml", "xlsx": "xl/workbook.xml", "pptx": "ppt/presentation.xml"}
_BOMB_RATIO_BYTES = 4 * 1024 * 1024


def make_zip(entries: dict[str, bytes], compression: int = zipfile.ZIP_DEFLATED) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression) as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
    return buf.getvalue()


def office(kind: str, extra: dict[str, bytes] | None = None, drop: tuple[str, ...] = ()) -> bytes:
    entries = {"[Content_Types].xml": b"<Types/>", _MAIN_PART[kind]: b"<doc>hello</doc>"}
    entries.update(extra or {})
    for name in drop:
        entries.pop(name, None)
    return make_zip(entries)


def set_encrypted_flag(blob: bytes) -> bytes:
    out = bytearray(blob)
    pos = out.find(b"PK\x01\x02")
    while pos != -1:
        out[pos + 8] |= 0x01
        pos = out.find(b"PK\x01\x02", pos + 1)
    return bytes(out)


@pytest.mark.parametrize("kind", ["docx", "xlsx", "pptx"])
def test_office_files_accepted(rig, kind):
    body = office(kind)
    r = ok_put(rig, f"proj/doc/a.{kind.upper()}", body)
    assert r.status_code == 201
    assert rig.backend.puts == [(f"doc/a.{kind.upper()}", body, len(body))]
    assert r.json()["sha256"] == hashlib.sha256(body).hexdigest()


@pytest.mark.parametrize(
    "name,body",
    [
        ("a.csv", b"a,b\n1,2\n"),
        ("a.txt", b"hello \xc3\xa5\xc3\xa4\xc3\xb6\n"),
        ("a.txt", b"\xef\xbb\xbfwith bom"),
        ("a.csv", b"x"),
        ("a.TXT", b"A" * (2 * 1024 * 1024)),
    ],
)
def test_text_files_accepted(rig, name, body):
    assert ok_put(rig, f"proj/{name}", body).status_code == 201
    assert rig.backend.puts[-1][1] == body


@pytest.mark.parametrize(
    "name,body",
    [
        ("a.csv", b"a,b\n\x00,2\n"),
        ("a.txt", b"\x00"),
        ("a.txt", b"fine\n" * 5000 + b"bad\x00tail"),
        ("a.txt", b"\xff\xfeU\x00T\x00F\x001\x006\x00"),
        ("a.csv", b"caf\xe9\n"),
        ("a.txt", b"x" * 100 + b"\xc3"),  # truncated multibyte sequence at the very end
        ("a.txt", b"\xed\xa0\x80"),  # lone surrogate
    ],
)
def test_text_files_rejected(rig, name, body):
    r = ok_put(rig, f"proj/{name}", body)
    assert r.status_code == 415 and r.json()["error"] == "bad_content"
    assert rig.backend.puts == []


def test_multibyte_char_split_across_chunks_is_accepted(rig):
    body = ("å" * 40000).encode()

    def gen():
        yield body[:1]  # splits the first two-byte character
        yield body[1:]

    r = rig.client.put(
        "/api/files/proj/a.txt", content=gen(), headers={"Authorization": f"Bearer {mint()}", "Content-Length": str(len(body))}
    )
    assert r.status_code == 201


def test_text_over_cap_413(rig):
    r = ok_put(rig, "proj/a.txt", b"a" * (up.MAX_UPLOAD_BYTES + 1))
    assert r.status_code == 413 and rig.backend.puts == []


@pytest.mark.parametrize("name", ["x.docx.exe", "x.exe.docx", "x.docm", "x.xlsm", "x.doc", "x.csv.exe", "x.exe.txt", "x.zip"])
def test_office_bad_extensions_400(rig, name):
    r = ok_put(rig, f"proj/{name}", office("docx"))
    assert r.status_code == 400 and r.json()["error"] == "bad_path"
    assert rig.backend.puts == []


def _expect_bad_content(rig, name, body):
    r = ok_put(rig, f"proj/{name}", body)
    assert r.status_code == 415
    assert r.json()["error"] == "bad_content"
    assert rig.backend.puts == []


@pytest.mark.parametrize("kind", ["docx", "xlsx", "pptx"])
def test_office_with_png_content_rejected(rig, kind):
    _expect_bad_content(rig, f"a.{kind}", PNG)


@pytest.mark.parametrize("kind", ["docx", "xlsx", "pptx"])
def test_office_empty_file_400(rig, kind):
    r = ok_put(rig, f"proj/a.{kind}", b"")
    assert r.status_code == 400 and r.json()["error"] == "empty_file"


def test_office_wrong_family_rejected(rig):
    _expect_bad_content(rig, "a.docx", office("xlsx"))
    _expect_bad_content(rig, "a.xlsx", office("pptx"))
    _expect_bad_content(rig, "a.pptx", office("docx"))


def test_office_missing_content_types_rejected(rig):
    _expect_bad_content(rig, "a.docx", office("docx", drop=("[Content_Types].xml",)))


def test_plain_zip_without_office_parts_rejected(rig):
    _expect_bad_content(rig, "a.docx", make_zip({"hello.txt": b"hi"}))


def test_truncated_and_garbage_zip_rejected(rig):
    good = office("docx")
    _expect_bad_content(rig, "a.docx", good[: len(good) // 2])
    _expect_bad_content(rig, "b.docx", good[:-10])
    _expect_bad_content(rig, "c.docx", b"PK\x03\x04" + b"\x00" * 200)
    _expect_bad_content(rig, "d.docx", b"PK\x05\x06" + b"\x00" * 18)  # empty archive


def test_macro_and_active_content_rejected(rig):
    for bad in (
        "word/vbaProject.bin",
        "word/VBAPROJECT.BIN",
        "word/activeX/activeX1.xml",
        "word/embeddings/x.exe",
        "word/embeddings/x.DLL",
        "word/a.bat",
        "word/a.js",
        "word/a.vbs",
        "word/evil.exe/inner.xml",
    ):
        _expect_bad_content(rig, "a.docx", office("docx", extra={bad: b"x"}))


def test_traversal_and_absolute_entries_rejected(rig):
    for bad in ("../evil.xml", "word/../../evil.xml", "/etc/passwd", "word\\..\\evil.xml", "C:/evil.xml"):
        _expect_bad_content(rig, "a.docx", office("docx", extra={bad: b"x"}))


def test_duplicate_entry_names_rejected(rig):
    buf = io.BytesIO()
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")  # zipfile warns about the duplicate on purpose
        with zipfile.ZipFile(buf, "w") as zf:
            for data in (b"<a/>", b"<b/>"):
                zf.writestr("[Content_Types].xml", data)
            zf.writestr("word/document.xml", b"<d/>")
    _expect_bad_content(rig, "a.docx", buf.getvalue())


def test_encrypted_entries_rejected(rig):
    _expect_bad_content(rig, "a.docx", set_encrypted_flag(office("docx")))


def test_too_many_entries_rejected(rig):
    many = {f"word/media/{i}.xml": b"x" for i in range(2001)}
    _expect_bad_content(rig, "a.docx", office("docx", extra=many))


def test_entry_count_at_limit_accepted(rig):
    many = {f"word/media/{i}.xml": b"x" for i in range(1990)}
    assert ok_put(rig, "proj/a.docx", office("docx", extra=many)).status_code == 201


def test_zip_bomb_by_ratio_rejected(rig):
    body = office("docx", extra={"word/media/zeros.xml": b"\x00" * _BOMB_RATIO_BYTES})
    assert len(body) < 100 * 1024  # small on the wire, huge when unpacked
    _expect_bad_content(rig, "a.docx", body)


def test_zip_bomb_by_total_size_rejected(rig, monkeypatch):
    monkeypatch.setattr("memaix_gateway.web.api.upload_content.MAX_UNCOMPRESSED_BYTES", 1024 * 1024)
    noise = os.urandom(300 * 1024)
    extra = {f"word/media/{i}.xml": noise for i in range(5)}  # incompressible: ratio ~1, total 1.5 MiB
    _expect_bad_content(rig, "a.docx", office("docx", extra=extra))


def test_stored_incompressible_office_accepted(rig):
    body = office("xlsx", extra={"xl/media/big.xml": os.urandom(512 * 1024)})
    assert ok_put(rig, "proj/a.xlsx", body).status_code == 201


def test_unsupported_compression_method_rejected(rig):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_BZIP2) as zf:
        zf.writestr("[Content_Types].xml", b"<Types/>")
        zf.writestr("word/document.xml", b"<d/>")
    _expect_bad_content(rig, "a.docx", buf.getvalue())


def test_validation_error_never_reaches_backend_and_is_audited(rig):
    ok_put(rig, "proj/a.docx", make_zip({"x": b"y"}))
    assert rig.backend.puts == []
    assert audit_rows(rig)[-1][3] == 0


def test_unexpected_error_in_zip_check_fails_closed(rig, monkeypatch):
    def boom(*_a, **_k):
        raise RuntimeError("kaboom")

    body = office("docx")
    monkeypatch.setattr("memaix_gateway.web.api.upload_content.zipfile.ZipFile", boom)
    r = ok_put(rig, "proj/a.docx", body)
    assert r.status_code in (415, 500)
    assert rig.backend.puts == []


@pytest.mark.parametrize("name", ["a.png", "a.jpg", "a.jpeg", "a.webp", "a.gif", "a.pdf"])
def test_old_types_still_need_their_own_magic(rig, name):
    other = {"a.png": JPG, "a.jpg": PNG, "a.jpeg": PNG, "a.webp": PNG, "a.gif": PNG, "a.pdf": PNG}[name]
    assert ok_put(rig, f"proj/{name}", other).status_code == 415
    assert rig.backend.puts == []


def test_magic_matches_unknown_extension_is_false():
    assert uc.magic_matches("exe", b"MZ" + b"\x00" * 20) is False
    assert uc.magic_matches("docx", b"%PDF-1.7") is False
    assert uc.magic_matches("docx", b"PK\x03\x04rest") is True


# ------------------------------------------------------------------ review round: hardening

_UC = "memaix_gateway.web.api.upload_content"


def _zip64_attack_blob(entries: int = 60000) -> bytes:
    """A real archive with many entries whose plain EOCD claims one entry and a
    tiny directory, while a zip64 locator + zip64 EOCD carry the real numbers."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for i in range(entries):
            zf.writestr(f"w/{i}", b"")
    blob = buf.getvalue()
    eocd = bytearray(blob[-22:])
    _sig, _d, _cd, _n, total, cd_size, cd_off, _c = struct.unpack("<4s4H2LH", bytes(eocd))
    zip64_eocd = struct.pack("<4sQ2H2L4Q", b"PK\x06\x06", 44, 45, 45, 0, 0, total, total, cd_size, cd_off)
    locator = struct.pack("<4sLQL", b"PK\x06\x07", 0, len(blob) - 22, 1)
    struct.pack_into("<2H", eocd, 8, 1, 1)
    struct.pack_into("<L", eocd, 12, 100)
    return blob[:-22] + zip64_eocd + locator + bytes(eocd)


def _spy_zipfile(monkeypatch) -> list[int]:
    calls: list[int] = []
    real = zipfile.ZipFile

    def spy(*a, **k):
        calls.append(1)
        return real(*a, **k)

    monkeypatch.setattr(f"{_UC}.zipfile.ZipFile", spy)
    return calls


def test_zip64_locator_bypass_rejected_before_zipfile_parses(rig, monkeypatch):
    body = _zip64_attack_blob()
    assert len(body) < up.MAX_UPLOAD_BYTES
    calls = _spy_zipfile(monkeypatch)
    started = time.monotonic()
    _expect_bad_content(rig, "a.docx", body)
    assert time.monotonic() - started < 5
    assert calls == []


def test_many_entries_in_plain_eocd_rejected_before_zipfile_parses(rig, monkeypatch):
    body = make_zip({f"w/{i}": b"" for i in range(3000)})
    calls = _spy_zipfile(monkeypatch)
    _expect_bad_content(rig, "a.docx", body)
    assert calls == []


@pytest.mark.parametrize(
    "bad",
    [
        "xl/macrosheets/sheet1.xml",
        "word/embeddings/oleObject1.bin",
        "xl/embeddings/foo.BIN",
        "ppt/embeddings/oleObject2.bin",
        "word/oleObject3.bin",
        "word/activeX/activeX1.bin",
        "word/a.ocx",
        "word/a.OCX",
        "word/a.lnk",
    ],
)
def test_active_content_parts_rejected(rig, bad):
    _expect_bad_content(rig, "a.xlsx", office("xlsx", extra={bad: b"x"}))


def test_legitimate_embedded_and_external_parts_still_accepted(rig):
    extra = {
        "word/embeddings/Microsoft_Word_Document1.docx": b"PK nested",
        "xl/embeddings/Microsoft_Excel_Sheet1.xlsx": b"PK nested",
        "ppt/embeddings/Microsoft_PowerPoint_Presentation1.pptx": b"PK nested",
        "word/_rels/document.xml.rels": b"<Relationships><Relationship TargetMode='External' Target='https://x.test'/></Relationships>",
        "xl/externalLinks/externalLink1.xml": b"<externalLink/>",
        "word/printerSettings/printerSettings1.bin": b"\x00\x01",
        "docProps/thumbnail.jpeg": b"\xff\xd8\xff",
    }
    assert ok_put(rig, "proj/a.docx", office("docx", extra=extra)).status_code == 201


@pytest.mark.parametrize("bad", ["word/evil.exe ", "word/evil.exe.", "word/evil.exe. .", "word/vbaProject.bin ", "word/vbaProject.bin.", "word/activeX /a.xml"])
def test_windows_trailing_dot_and_space_tricks_rejected(rig, bad):
    _expect_bad_content(rig, "a.docx", office("docx", extra={bad: b"x"}))


def test_case_variant_duplicates_rejected(rig):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("[Content_Types].xml", b"<Types/>")
        zf.writestr("word/document.xml", b"<d/>")
        zf.writestr("Word/Document.xml", b"<evil/>")
    _expect_bad_content(rig, "a.docx", buf.getvalue())


def test_unicode_normalisation_duplicates_rejected(rig):
    extra = {"word/café.xml": b"a", "word/café.xml": b"b"}
    _expect_bad_content(rig, "a.docx", office("docx", extra=extra))


def test_main_part_must_match_exactly_not_just_by_case(rig):
    blob = make_zip({"[Content_Types].xml": b"<Types/>", "WORD/document.xml": b"<d/>"})
    _expect_bad_content(rig, "a.docx", blob)


def test_slow_archive_check_times_out_408(rig, monkeypatch):
    def slow(_spool, _ext):
        time.sleep(1.0)

    monkeypatch.setattr(up, "_check_office", slow)
    monkeypatch.setattr(up, "CHECK_TIMEOUT_S", 0.05)
    r = ok_put(rig, "proj/a.docx", office("docx"))
    assert r.status_code == 408
    assert rig.backend.puts == []


# ------------------------------------------------------------------ md, epub and human messages

_ALLOWED_LIST = "png, jpg, jpeg, webp, gif, pdf, docx, xlsx, pptx, csv, txt, md, epub"
_EPUB_MIME = b"application/epub+zip"


def make_epub(extra: dict[str, bytes] | None = None, *, compress_mimetype=False, container=True) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        kind = zipfile.ZIP_DEFLATED if compress_mimetype else zipfile.ZIP_STORED
        zf.writestr(zipfile.ZipInfo("mimetype"), _EPUB_MIME, compress_type=kind)
        if container:
            zf.writestr("META-INF/container.xml", b"<container/>")
        zf.writestr("OEBPS/content.opf", b"<package/>")
        for name, data in (extra or {}).items():
            zf.writestr(name, data)
    return buf.getvalue()


def test_md_and_epub_accepted(rig):
    assert ok_put(rig, "proj/notes/a.md", b"\xef\xbb\xbf# Title \xc3\xa5\n").status_code == 201
    book = make_epub({"OEBPS/style.css": b"p{}", "OEBPS/cover.png": PNG})
    assert ok_put(rig, "proj/books/a.EPUB", book).status_code == 201
    assert rig.backend.puts[-1][1] == book


def test_md_rejected_like_txt(rig):
    r = ok_put(rig, "proj/a.md", b"# t\n\x00")
    assert r.status_code == 415
    assert r.json() == {
        "error": "bad_content",
        "message": "The .md file contains a NUL character. Remove it or save the file as plain UTF-8 text.",
    }


@pytest.mark.parametrize(
    "body,fragment",
    [
        (make_epub(compress_mimetype=True), "the first entry must be an uncompressed 'mimetype' file"),
        (make_epub(container=False), "META-INF/container.xml is missing"),
        (make_epub({"OEBPS/app.js": b"x"}), "executable or script file (.js)"),
        (make_epub({"OEBPS/x.bin": b"x"}), "executable or script file (.bin)"),
        (make_epub({"OEBPS/../../x.xhtml": b"x"}), "unsafe name"),
        (PNG, "does not look like a .epub"),
    ],
)
def test_bad_epub_rejected_with_reason(rig, body, fragment):
    r = ok_put(rig, "proj/a.epub", body)
    assert r.status_code == 415
    assert r.json()["error"] == "bad_content"
    assert fragment in r.json()["message"]
    assert rig.backend.puts == []


def test_epub_mimetype_must_be_exact(rig):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(zipfile.ZipInfo("mimetype"), b"application/epub+zip\n", compress_type=zipfile.ZIP_STORED)
        zf.writestr("META-INF/container.xml", b"<c/>")
    assert ok_put(rig, "proj/a.epub", buf.getvalue()).status_code == 415


def test_web_refusals_carry_the_error_code_and_a_message(rig):
    bad_ext = ok_put(rig, "proj/a.exe", PNG)
    assert bad_ext.status_code == 400
    assert bad_ext.json() == {"error": "bad_path", "message": f"File type .exe is not allowed. Allowed types: {_ALLOWED_LIST}."}
    two = ok_put(rig, "proj/x.docx.exe", PNG)
    assert two.json()["message"].startswith("The file name has more than one extension (x.docx.exe)")
    magic = ok_put(rig, "proj/a.png", PDF)
    assert magic.status_code == 415
    assert magic.json() == {
        "error": "bad_content",
        "message": "The content does not look like a .png (the file header does not match).",
    }
    empty = ok_put(rig, "proj/a.png", b"")
    assert empty.json() == {"error": "empty_file", "message": "The file is empty."}
    big = ok_put(rig, "proj/a.txt", b"a" * (up.MAX_UPLOAD_BYTES + 1))
    assert big.status_code == 413
    assert big.json() == {"error": "too_large", "message": "The file is too large (max 10 MiB for the web upload)."}


def test_text_invalid_utf8_message_has_position(rig):
    r = ok_put(rig, "proj/a.csv", b"a,b\n" + b"x" * 10 + b"\xff")
    assert r.json()["message"] == "The .csv file is not valid UTF-8 (invalid byte at position 15). Re-save it as UTF-8."


def test_errors_without_a_human_message_keep_their_old_shape(rig):
    r = put(rig, "proj/a.png", PNG)  # no token
    assert r.status_code == 401
    assert r.json() == {"error": "not_authenticated"}
