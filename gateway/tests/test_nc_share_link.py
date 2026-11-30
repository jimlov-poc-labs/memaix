# SPDX-License-Identifier: AGPL-3.0-or-later
"""nc_share_link — public read-only Nextcloud link shares (OCS API)."""

from __future__ import annotations

from datetime import date, timedelta

import pytest

from memaix_gateway.acl import AccessDenied, Acl
from memaix_gateway.connectors.adapters.files_webdav import WebDavFilesAdapter
from memaix_gateway.tools import nc_files as t

BASE = "https://nc.example.com/remote.php/dav/files/alice/"


class _Resp:
    def __init__(self, payload, status=200):
        self._payload, self.status_code = payload, status

    def json(self):
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


class _Http:
    def __init__(self, resp=None):
        self.calls = []
        self.resp = resp or _Resp({"ocs": {"meta": {"statuscode": 200}, "data": {"url": "https://nc.example.com/s/Tok", "token": "Tok"}}})

    def request(self, method, url, **kw):
        self.calls.append((method, url, kw))
        return self.resp


def _adapter(http, base=BASE):
    return WebDavFilesAdapter(base, "alice", "pw", _http=http)


def test_creates_readonly_expiring_share():
    http = _Http()
    res = _adapter(http).create_share_link("/book/manuscript", expire_days=7)
    method, url, kw = http.calls[0]
    assert method == "POST" and url == "https://nc.example.com/ocs/v2.php/apps/files_sharing/api/v1/shares"
    assert kw["data"]["shareType"] == 3 and kw["data"]["permissions"] == 1
    assert kw["data"]["path"] == "/book/manuscript"
    assert kw["data"]["expireDate"] == (date.today() + timedelta(days=7)).isoformat()
    assert kw["headers"]["OCS-APIRequest"] == "true"
    assert "password" not in kw["data"]
    assert res["url"] == "https://nc.example.com/s/Tok"


def test_configured_subfolder_and_instance_prefix_are_respected():
    http = _Http()
    _adapter(http, "https://h.example/nc/remote.php/dav/files/alice/Projects/mercy/").create_share_link("a.md", expire_days=1)
    _, url, kw = http.calls[0]
    assert url == "https://h.example/nc/ocs/v2.php/apps/files_sharing/api/v1/shares"
    assert kw["data"]["path"] == "/Projects/mercy/a.md"


def test_password_is_forwarded():
    http = _Http()
    _adapter(http).create_share_link("a.md", expire_days=3, password="s3cret")
    assert http.calls[0][2]["data"]["password"] == "s3cret"


@pytest.mark.parametrize("path", ["../x", "a/../b", "", "/"])
def test_bad_paths_refused_before_any_http(path):
    http = _Http()
    with pytest.raises(ValueError):
        _adapter(http).create_share_link(path, expire_days=7)
    assert http.calls == []


def test_non_nextcloud_url_refused():
    with pytest.raises(ValueError, match="Nextcloud"):
        _adapter(_Http(), "https://dav.example.com/files/").create_share_link("a.md", expire_days=7)


def test_ocs_failure_and_404():
    bad = _Http(_Resp({"ocs": {"meta": {"statuscode": 403, "message": "Public upload disabled"}}}))
    with pytest.raises(ValueError, match="refused"):
        _adapter(bad).create_share_link("a.md", expire_days=7)
    with pytest.raises(ValueError, match="not found"):
        _adapter(_Http(_Resp({}, 404))).create_share_link("a.md", expire_days=7)


class _Backend:
    def __init__(self):
        self.kw = None

    def create_share_link(self, path, *, expire_days, password=None):
        self.kw = (path, expire_days, password)
        return {"url": "https://nc/s/T", "token": "T", "expires": "2026-12-07"}


@pytest.fixture()
def acl():
    return Acl(
        users={"owner": {"grants": {"p": "owner"}}, "collab": {"grants": {"p": "collaborator"}}},
        projects={"p": {}},
    )


def test_tool_owner_only(acl):
    with pytest.raises(AccessDenied):
        t.nc_share_link(acl, "collab", "p", "a.md", _files=_Backend())


def test_tool_result_hides_password_and_flags(acl):
    b = _Backend()
    out = t.nc_share_link(acl, "owner", "p", "a.md", 7, "pw", _files=b)
    assert out == {"path": "a.md", "url": "https://nc/s/T", "expires": "2026-12-07", "read_only": True, "password_protected": True}
    assert b.kw == ("a.md", 7, "pw")


@pytest.mark.parametrize("days", [0, -1, 91, True, "7"])
def test_tool_expiry_bounds(acl, days):
    with pytest.raises(ValueError):
        t.nc_share_link(acl, "owner", "p", "a.md", days, _files=_Backend())


def test_backend_without_share_support(acl):
    with pytest.raises(ValueError, match="cannot create"):
        t.nc_share_link(acl, "owner", "p", "a.md", _files=object())
