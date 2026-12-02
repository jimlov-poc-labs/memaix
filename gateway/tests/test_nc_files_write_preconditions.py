# SPDX-License-Identifier: AGPL-3.0-or-later
"""PUT preconditions in the Nextcloud adapter (PR 4): If-Match, If-None-Match, 412, and a PUT that is never repeated."""

from __future__ import annotations

import pytest
import requests

from memaix_gateway.connectors.adapters import files_webdav as mod
from memaix_gateway.connectors.adapters.files_webdav import AdapterError, FileExists, PreconditionFailed
from tests.test_nc_files_hardening import Resp, Script, adapter

ETAG = '"abc123"'


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch):
    monkeypatch.setattr(mod, "_sleep", lambda _s: None)


def _put_headers(http):
    return [c[2].get("headers") for c in http.calls if c[0] == "PUT"]


def test_if_match_is_sent_verbatim_with_its_quotes():
    http = Script(Resp(204))
    adapter(http).write_file("a.md", "x", if_match=ETAG)
    assert _put_headers(http) == [{"If-Match": ETAG}]


def test_no_precondition_header_without_arguments():
    http = Script(Resp(201))
    adapter(http).write_file("a.md", "x")
    assert _put_headers(http) == [{}]


def test_create_only_still_sends_if_none_match():
    http = Script(Resp(201))
    adapter(http).write_file("a.md", "x", create_only=True)
    assert _put_headers(http) == [{"If-None-Match": "*"}]


def test_a_412_with_if_match_is_a_definite_precondition_failure():
    http = Script(Resp(412))
    with pytest.raises(PreconditionFailed):
        adapter(http).write_file("a.md", "x", if_match=ETAG)
    assert http.methods() == ["PUT"]


def test_a_412_with_create_only_is_file_exists_as_before():
    with pytest.raises(FileExists):
        adapter(Script(Resp(412))).write_file("a.md", "x", create_only=True)


def test_a_412_without_any_precondition_is_a_plain_adapter_error():
    with pytest.raises(AdapterError):
        adapter(Script(Resp(412))).write_file("a.md", "x")


@pytest.mark.parametrize("bad", ["", "   ", "*", "a,*", "a,b", '"a","b"', '"x"\ny', "a" * 300, "é", 5, b"x", ["x"]])
def test_an_if_match_that_is_not_a_clean_etag_is_refused_before_any_request(bad):
    http = Script(Resp(204))
    with pytest.raises(ValueError, match="if_match must be an ETag"):
        adapter(http).write_file("a.md", "x", if_match=bad)
    assert http.calls == []


def test_create_only_with_if_match_is_refused_before_any_request():
    http = Script(Resp(204))
    with pytest.raises(ValueError, match="if_match must be an ETag"):
        adapter(http).write_file("a.md", "x", create_only=True, if_match=ETAG)
    assert http.calls == []


def test_a_timeout_after_the_request_left_is_not_repeated():
    http = Script(requests.ReadTimeout("read timed out"))
    with pytest.raises(Exception) as ei:
        adapter(http).write_file("a.md", "x", if_match=ETAG)
    assert not mod.never_sent(ei.value)
    assert http.methods() == ["PUT"]


@pytest.mark.parametrize("status", [404, 409])
def test_a_guarded_write_into_a_missing_folder_makes_no_folders_and_is_stale(status):
    http = Script(Resp(status), Resp(201), Resp(201))
    with pytest.raises(PreconditionFailed):
        adapter(http).write_file("d/a.md", "x", if_match=ETAG)
    assert http.methods() == ["PUT"]  # no MKCOL: there is no file there that could match


def test_a_missing_folder_is_still_created_for_an_unguarded_write():
    http = Script(Resp(409), Resp(201), Resp(201))
    adapter(http).write_file("d/a.md", "x")
    assert http.methods() == ["PUT", "MKCOL", "PUT"]
