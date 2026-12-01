# SPDX-License-Identifier: AGPL-3.0-or-later
"""ETag / modified / fileid in the Nextcloud adapter (PR 3): additive methods only. The existing
list_files / stat / read_file keep their exact output."""

from __future__ import annotations

import pytest

from memaix_gateway.connectors.adapters import files_webdav as mod
from memaix_gateway.connectors.adapters.files_webdav import AdapterError, WebDavFilesAdapter, clean_etag
from tests.test_nc_files_hardening import BASE, MULTI, URL, Resp, Routed, Script

NS = 'xmlns:d="DAV:" xmlns:oc="http://owncloud.org/ns"'
DIR = (
    "<d:response><d:href>{h}</d:href><d:propstat><d:prop><d:resourcetype><d:collection/></d:resourcetype>"
    "<d:getetag>{etag}</d:getetag><d:getlastmodified>{mod}</d:getlastmodified><oc:fileid>{fid}</oc:fileid>"
    "</d:prop></d:propstat></d:response>"
)
FILE = (
    "<d:response><d:href>{h}</d:href><d:propstat><d:prop><d:resourcetype/>"
    "<d:getcontentlength>{n}</d:getcontentlength><d:getetag>{etag}</d:getetag>"
    "<d:getlastmodified>{mod}</d:getlastmodified><oc:fileid>{fid}</oc:fileid></d:prop></d:propstat></d:response>"
)
MOD = "Tue, 01 Dec 2026 10:00:00 GMT"


def _body(rows: str) -> str:
    return MULTI.format(rows=rows).replace('xmlns:d="DAV:"', NS)


def _adapter(http):
    return WebDavFilesAdapter(URL, "memaix-proj", "pw", _http=http)


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch):
    monkeypatch.setattr(mod, "_sleep", lambda _s: None)


def _folder_listing(**over):
    f = dict(etag='"e-file"', mod=MOD, fid="42", n=7)
    f.update(over)
    rows = DIR.format(h=BASE + "docs/", etag='"e-dir"', mod=MOD, fid="41")
    rows += FILE.format(h=BASE + "docs/a.md", **f)
    return _body(rows)


def test_list_info_carries_etag_and_modified():
    http = Routed({("PROPFIND", "docs"): Resp(207, _folder_listing())})
    rows = _adapter(http).list_info("docs")
    assert rows == [{"name": "a.md", "type": "file", "size": 7, "etag": '"e-file"', "modified": "2026-12-01T10:00:00+00:00"}]


def test_the_props_request_asks_for_etag_modified_and_fileid():
    http = Routed({("PROPFIND", "docs"): Resp(207, _folder_listing())})
    _adapter(http).list_info("docs")
    body = http.calls[0][2]["data"]
    for prop in ("getetag", "getlastmodified", "oc:fileid"):
        assert prop in body


def test_existing_list_files_output_is_unchanged():
    http = Routed({("PROPFIND", "docs"): Resp(207, _folder_listing())})
    assert _adapter(http).list_files("docs") == [{"name": "a.md", "type": "file", "size": 7}]


def test_stat_info_of_a_file():
    http = Routed({("PROPFIND", "docs/a.md"): Resp(207, _body(FILE.format(h=BASE + "docs/a.md", n=7, etag='"e1"', mod=MOD, fid="42")))})
    st = _adapter(http).stat_info("docs/a.md")
    assert st == {"type": "file", "size": 7, "etag": '"e1"', "modified": "2026-12-01T10:00:00+00:00", "fileid": "42"}


def test_stat_info_of_the_project_root_is_allowed():
    http = Routed({("PROPFIND", ""): Resp(207, _body(DIR.format(h=BASE, etag='"root"', mod=MOD, fid="1")))})
    assert _adapter(http).stat_info("/")["etag"] == '"root"'


def test_stat_info_missing_is_none():
    http = Routed({("PROPFIND", "gone"): Resp(404)})
    assert _adapter(http).stat_info("gone") is None


def test_existing_stat_output_is_unchanged():
    http = Routed({("PROPFIND", "docs/a.md"): Resp(207, _body(FILE.format(h=BASE + "docs/a.md", n=7, etag='"e1"', mod=MOD, fid="42")))})
    assert _adapter(http).stat("docs/a.md") == {"type": "file", "size": 7}


@pytest.mark.parametrize(
    "bad",
    ['"a\r\nSet-Cookie: x"', "x" * 300, '"café"', "", "a b", 'a"b"c'],
)
def test_server_etags_that_are_not_clean_become_none(bad):
    assert clean_etag(bad) is None


@pytest.mark.parametrize("good", ['"abc123"', 'W/"abc"', "abc", '"5f2d3c-gzip"'])
def test_clean_etags_pass_through(good):
    assert clean_etag(good) == good


def test_a_header_injection_etag_in_a_listing_is_dropped():
    http = Routed({("PROPFIND", "docs"): Resp(207, _folder_listing(etag="&quot;a&#13;&#10;X: y&quot;"))})
    assert _adapter(http).list_info("docs")[0]["etag"] is None


@pytest.mark.parametrize("bad", ["yesterday", "", "Tue, 99 Foo 2026 10:00:00 GMT"])
def test_unparseable_modified_is_none_not_an_error(bad):
    http = Routed({("PROPFIND", "docs"): Resp(207, _folder_listing(mod=bad))})
    assert _adapter(http).list_info("docs")[0]["modified"] is None


def test_non_numeric_size_and_fileid_are_none():
    http = Routed({("PROPFIND", "docs"): Resp(207, _folder_listing(n="seven", fid="x1"))})
    assert _adapter(http).list_info("docs")[0]["size"] is None


def test_unreadable_listing_still_raises():
    http = Routed({("PROPFIND", "docs"): Resp(207, "<not xml")})
    with pytest.raises(AdapterError):
        _adapter(http).list_info("docs")


def test_list_info_hides_the_trash_folder_at_the_root():
    rows = DIR.format(h=BASE, etag='"r"', mod=MOD, fid="1")
    rows += DIR.format(h=BASE + ".trash/", etag='"t"', mod=MOD, fid="2")
    rows += FILE.format(h=BASE + "a.md", n=1, etag='"e"', mod=MOD, fid="3")
    http = Routed({("PROPFIND", ""): Resp(207, _body(rows))})
    assert [r["name"] for r in _adapter(http).list_info("/")] == ["a.md"]


# --- conditional GET -----------------------------------------------------------


def test_read_text_conditional_returns_bytes_and_etag():
    http = Script(Resp(200, "hello", headers={"ETag": '"e1"'}))
    assert _adapter(http).read_text_conditional("a.md", 100) == (b"hello", '"e1"')


def test_read_text_conditional_sends_the_validator_and_accepts_304():
    http = Script(Resp(304))
    result = _adapter(http).read_text_conditional("a.md", 100, '"e1"')
    assert result == (None, '"e1"')
    assert http.calls[0][2]["headers"] == {"If-None-Match": '"e1"'}


def test_a_304_without_a_validator_is_refused():
    http = Script(Resp(304))
    with pytest.raises(AdapterError):
        _adapter(http).read_text_conditional("a.md", 100)


def test_an_unclean_validator_is_not_sent():
    http = Script(Resp(200, "x", headers={"ETag": '"e2"'}))
    _adapter(http).read_text_conditional("a.md", 100, '"e1"\r\nX: y')
    assert "headers" not in http.calls[0][2]


def test_a_changed_file_answers_200_with_a_new_etag():
    http = Script(Resp(200, "new", headers={"ETag": '"e2"'}))
    assert _adapter(http).read_text_conditional("a.md", 100, '"e1"') == (b"new", '"e2"')


def test_conditional_read_keeps_the_size_cap():
    http = Script(Resp(200, "x" * 50, headers={"Content-Length": "50"}))
    with pytest.raises(mod.FileTooLarge):
        _adapter(http).read_text_conditional("a.md", 10)


def test_plain_read_file_sends_no_extra_header():
    http = Script(Resp(200, "hello"))
    _adapter(http).read_file("a.md")
    assert "headers" not in http.calls[0][2]
