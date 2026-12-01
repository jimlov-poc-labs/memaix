# SPDX-License-Identifier: AGPL-3.0-or-later
"""WebDavFilesAdapter.purge_trash (trash phase 3): the one WebDAV DELETE, and only on
.trash/<stamp>-<16 hex>. Against the in-memory fake Nextcloud of test_nc_trash.py."""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

from memaix_gateway.connectors.adapters import files_webdav as fw
from memaix_gateway.connectors.adapters.files_webdav import AdapterError, TransportError, WebDavFilesAdapter
from tests.test_nc_trash import BASE, _Nc, _Resp

UNIQUE = ".trash/20260101T120000Z-0123456789abcdef"
OTHER = ".trash/20260101T120000Z-fedcba9876543210"


class _PurgeNc(_Nc):
    """The fake plus DELETE of a collection or file (DAV)."""

    def __init__(self):
        super().__init__()
        self.delete_status: int | None = None
        self.delete_raises: Exception | None = None
        self.delete_kwargs: list[dict] = []

    def request(self, method, url, **kw):
        if method != "DELETE" or "/ocs/" in url:
            return super().request(method, url, **kw)
        from urllib.parse import unquote

        self.calls.append((method, url, kw.get("headers", {})))
        self.delete_kwargs.append(kw)
        rel = unquote(url[len(self.base):]).rstrip("/")
        if self.delete_raises is not None:
            raise self.delete_raises
        if self.delete_status is not None:
            return _Resp(self.delete_status)
        if not self.exists(rel):
            return _Resp(404)
        for key in [k for k in [*self.files, *self.dirs] if k == rel or k.startswith(rel + "/")]:
            self.files.pop(key, None)
            self.dirs.discard(key)
        return _Resp(204)


@pytest.fixture()
def nc():
    server = _PurgeNc()
    server.put(f"{UNIQUE}/docs/a.md", b"1")
    server.put(f"{UNIQUE}/b.md", b"2")
    server.put(f"{OTHER}/keep.md", b"keep")
    server.put("docs/live.md", b"live")
    return server


@pytest.fixture()
def ad(nc):
    return WebDavFilesAdapter(BASE, "u", "pw", _http=nc)


def deletes(nc):
    return [(m, u) for m, u, _h in nc.calls if m == "DELETE" and "/ocs/" not in u]


def test_purge_deletes_exactly_the_entry_folder(ad, nc):
    assert ad.purge_trash(UNIQUE) is True
    assert deletes(nc) == [("DELETE", BASE + UNIQUE)]
    assert not any(k.startswith(UNIQUE) for k in [*nc.files, *nc.dirs])
    assert nc.files[f"{OTHER}/keep.md"] == b"keep"
    assert nc.files["docs/live.md"] == b"live"
    assert ".trash" in nc.dirs


def test_an_entry_that_is_already_gone_is_false(ad, nc):
    ad.purge_trash(UNIQUE)
    assert ad.purge_trash(UNIQUE) is False


BAD = [
    "", "/", ".trash", ".trash/", "/.trash", ".trash/" + UNIQUE.split("/")[1] + "/", "/" + UNIQUE, UNIQUE + "/docs", UNIQUE + "/docs/a.md",
    UNIQUE + "/..", UNIQUE + "/../" + OTHER.split("/")[1], ".trash/..", ".trash/../docs/live.md", ".trash/./20260101T120000Z-0123456789abcdef",
    ".TRASH/20260101T120000Z-0123456789abcdef", ".Trash/20260101T120000Z-0123456789abcdef",
    ".trash//20260101T120000Z-0123456789abcdef", ".trash/20260101T120000Z-0123456789abcdef//", ".trash/.trash/20260101T120000Z-0123456789abcdef",
    "a/.trash/20260101T120000Z-0123456789abcdef", "docs/live.md", "docs", ".trash/20260101T120000Z-0123456789ABCDEF",
    ".trash/20260101T120000Z-0123456789abcde", ".trash/20260101T120000Z-0123456789abcdef0", ".trash/20260101T120000z-0123456789abcdef",
    ".trash/20260101t120000Z-0123456789abcdef", ".trash/２0260101T120000Z-0123456789abcdef", ".trash/20260101T120000Z-０123456789abcdef",
    ".trash/20260101T120000Z-0123456789abcdef\n", ".trash/20260101T120000Z-0123456789abcdef\x00", " .trash/20260101T120000Z-0123456789abcdef",
    ".trash /20260101T120000Z-0123456789abcdef", ".trash/20260101T120000Z-0123456789abcdef ", ".trash\\20260101T120000Z-0123456789abcdef",
    "．trash/20260101T120000Z-0123456789abcdef", ".tra​sh/20260101T120000Z-0123456789abcdef", ".trash./20260101T120000Z-0123456789abcdef",
    ".trash:stream/20260101T120000Z-0123456789abcdef", "%2etrash/20260101T120000Z-0123456789abcdef", ".trash/20260101T120000Z%2D0123456789abcdef",
    None, 5, b".trash/20260101T120000Z-0123456789abcdef", [UNIQUE],
]


@pytest.mark.parametrize("bad", BAD)
def test_every_other_path_is_refused_before_any_request(ad, nc, bad):
    before = len(nc.calls)
    with pytest.raises(ValueError, match="invalid trash path"):
        ad.purge_trash(bad)
    assert len(nc.calls) == before  # nothing was sent at all
    assert nc.files[f"{UNIQUE}/b.md"] == b"2"


@pytest.mark.parametrize(
    ("code", "exc"),
    [
        (500, AdapterError), (403, AdapterError), (423, AdapterError), (405, AdapterError), (401, AdapterError),
        (502, TransportError), (504, TransportError), (503, TransportError), (408, TransportError), (524, TransportError),
    ],
)
def test_http_failures_are_fixed_text_and_typed(ad, nc, code, exc):
    nc.delete_status = code
    with pytest.raises(exc) as raised:
        ad.purge_trash(UNIQUE)
    assert "remote.php" not in str(raised.value)
    assert "0123456789abcdef" not in str(raised.value)


@pytest.mark.parametrize("boom", [OSError("connection reset https://h/remote.php/dav/files/u/.trash/x"), TimeoutError("timed out https://h/remote.php/dav/")])
def test_a_transport_failure_is_fixed_text_without_the_url(ad, nc, boom):
    nc.delete_raises = boom
    with pytest.raises(TransportError) as raised:
        ad.purge_trash(UNIQUE)
    assert str(raised.value) == "storage request failed"


@pytest.mark.parametrize("code", [301, 302, 307, 308])
def test_a_redirect_is_never_followed_and_is_a_definite_refusal(ad, nc, code):
    nc.delete_status = code
    with pytest.raises(fw.Redirected, match="redirected the request") as raised:
        ad.purge_trash(UNIQUE)
    assert "remote.php" not in str(raised.value)
    assert len(deletes(nc)) == 1  # one request, no second DELETE at another URL
    assert nc.delete_kwargs[-1]["allow_redirects"] is False


def test_the_two_204_like_answers_count_as_deleted(ad, nc):
    nc.delete_status = 200
    assert ad.purge_trash(UNIQUE) is True
    nc.delete_status = 202
    assert ad.purge_trash(UNIQUE) is True


def test_no_other_http_delete_exists_in_the_adapter():
    """Exactly two DELETE call sites: the OCS share revocation and purge_trash; no public delete method."""
    src = Path(fw.__file__).read_text()
    tree = ast.parse(src)
    sites = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and node.value == "DELETE":
            sites.append(node.lineno)
    assert len(sites) == 2, sites
    enclosing = {}
    for fn in ast.walk(tree):
        if isinstance(fn, ast.FunctionDef):
            for node in ast.walk(fn):
                if isinstance(node, ast.Constant) and node.value == "DELETE":
                    enclosing[node.lineno] = fn.name
    assert sorted(enclosing.values()) == ["delete_share", "purge_trash"]
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "WebDavFilesAdapter")
    methods = {n.name for n in cls.body if isinstance(n, ast.FunctionDef)}
    assert not [m for m in methods if re.search(r"delete|remove|rmdir|unlink|purge", m) and m not in ("delete_share", "purge_trash")]
    assert not hasattr(WebDavFilesAdapter, "delete")
    assert not hasattr(WebDavFilesAdapter, "delete_file")


def test_purge_trash_is_the_only_method_that_sends_a_dav_delete():
    src = Path(fw.__file__).read_text()
    assert len(re.findall(r'"DELETE"', src)) == 2
    assert len(re.findall(r"\._dav\(\s*\"DELETE\"", src)) == 1
