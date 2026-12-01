# SPDX-License-Identifier: AGPL-3.0-or-later
"""Hardening of the Nextcloud files adapter and nc_files_* tools (single-master PR 1):
fixed-text errors (no URL / account name), search that fails loudly and is capped,
a write cap, bounded retry for idempotent calls and explicit timeouts."""

from __future__ import annotations

import io

import pytest
import requests

from memaix_gateway.acl import Acl
from memaix_gateway.connectors.adapters import files_webdav as mod
from memaix_gateway.connectors.adapters.files_webdav import AdapterError, WebDavFilesAdapter
from memaix_gateway.tools import nc_files as t_nc

URL = "https://nc.example.com/remote.php/dav/files/memaix-proj/"
SECRET_URL = URL + "secret-name.txt"

MULTI = (
    '<?xml version="1.0"?><d:multistatus xmlns:d="DAV:">{rows}</d:multistatus>'
)
DIR = "<d:response><d:href>{h}</d:href><d:propstat><d:prop><d:resourcetype><d:collection/></d:resourcetype></d:prop></d:propstat></d:response>"
FILE = (
    "<d:response><d:href>{h}</d:href><d:propstat><d:prop><d:resourcetype/>"
    "<d:getcontentlength>{n}</d:getcontentlength></d:prop></d:propstat></d:response>"
)
BASE = "/remote.php/dav/files/memaix-proj/"


def listing(folder: str, *files: tuple[str, int], dirs: tuple[str, ...] = ()) -> str:
    rows = DIR.format(h=BASE + folder)
    rows += "".join(FILE.format(h=BASE + folder + n, n=s) for n, s in files)
    rows += "".join(DIR.format(h=BASE + folder + d + "/") for d in dirs)
    return MULTI.format(rows=rows)


class Resp:
    def __init__(self, status=200, text="", content=None, headers=None):
        self.status_code = status
        self.text = text
        self.content = text.encode() if content is None else content
        self.headers = headers or {}

    def iter_content(self, size):
        yield self.content

    def close(self):
        pass

    def raise_for_status(self):  # a real requests text: it carries the URL
        if self.status_code >= 400:
            raise requests.HTTPError(f"{self.status_code} Server Error for url: {SECRET_URL}")


class Script:
    """Answers each request from a script (a Resp or an exception to raise); the last entry repeats."""

    def __init__(self, *steps):
        self.steps, self.calls = list(steps), []

    def request(self, method, url, **kw):
        self.calls.append((method, url, kw))
        step = self.steps.pop(0) if len(self.steps) > 1 else self.steps[0]
        if isinstance(step, BaseException):
            raise step
        return step

    def methods(self):
        return [c[0] for c in self.calls]


class Routed:
    """Routes by (method, path suffix) to a Resp or exception."""

    def __init__(self, routes):
        self.routes, self.calls = routes, []

    def request(self, method, url, **kw):
        self.calls.append((method, url, kw))
        key = (method, url.removeprefix("https://nc.example.com" + BASE).rstrip("/"))
        step = self.routes[key]
        if isinstance(step, BaseException):
            raise step
        return step


def adapter(http):
    return WebDavFilesAdapter(URL, "memaix-proj", "pw", _http=http)


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch):
    slept: list[float] = []
    monkeypatch.setattr(mod, "_sleep", slept.append)
    return slept


def _conn_error():
    return requests.ConnectionError(f"HTTPSConnectionPool(host='nc.example.com'): Max retries exceeded with url: {SECRET_URL}")


def _read_timeout():
    return requests.ReadTimeout(f"HTTPSConnectionPool(host='nc.example.com', port=443): Read timed out. url: {SECRET_URL}")


OPS = {
    "list": lambda a: a.list_files("/"),
    "read": lambda a: a.read_file("secret-name.txt"),
    "read_binary": lambda a: a.read_binary("secret-name.txt"),
    "write": lambda a: a.write_file("secret-name.txt", "x"),
    "write_create_only": lambda a: a.write_file("secret-name.txt", "x", create_only=True),
    "write_binary": lambda a: a.write_binary("secret-name.txt", b"x"),
    "search": lambda a: a.search_files("x"),
}


def _assert_clean(exc: BaseException) -> None:
    text = str(exc) + repr(exc)
    assert "://" not in text
    assert "memaix-" not in text
    assert "secret-name" not in text
    assert "nc.example.com" not in text


@pytest.mark.parametrize("op", sorted(OPS))
@pytest.mark.parametrize("make_exc", [_conn_error, _read_timeout])
def test_transport_errors_carry_no_url_or_account(op, make_exc):
    http = Script(make_exc())
    with pytest.raises(AdapterError) as e:
        OPS[op](adapter(http))
    _assert_clean(e.value)


@pytest.mark.parametrize("op", sorted(OPS))
@pytest.mark.parametrize("status", [401, 403, 404, 423, 500, 503])
def test_http_errors_carry_no_url_or_account(op, status):
    http = Script(Resp(status, "<html>" + SECRET_URL + "</html>"))
    with pytest.raises((AdapterError, ValueError)) as e:
        OPS[op](adapter(http))
    _assert_clean(e.value)


def test_failed_parent_creation_carries_no_url():
    http = Script(Resp(409), _conn_error())  # PUT says parent missing, then MKCOL dies
    with pytest.raises(AdapterError) as e:
        adapter(http).write_file("a/b/secret-name.txt", "x")
    _assert_clean(e.value)


def test_missing_parent_message_is_fixed_text():
    http = Script(Resp(409), Resp(201), Resp(409))
    with pytest.raises(ValueError) as e:
        adapter(http).write_file("a/secret-name.txt", "x")
    _assert_clean(e.value)


# --- write cap -------------------------------------------------------------------------------

def test_write_file_over_cap_is_refused_before_any_request():
    http = Script(Resp(201))
    big = "a" * (mod.MAX_TEXT_WRITE_BYTES + 1)
    with pytest.raises(ValueError):
        adapter(http).write_file("big.txt", big)
    assert http.calls == []


def test_cap_counts_bytes_not_characters():
    http = Script(Resp(201))
    two_bytes_each = "å" * (mod.MAX_TEXT_WRITE_BYTES // 2 + 1)  # fewer characters than the cap, more bytes
    assert len(two_bytes_each) <= mod.MAX_TEXT_WRITE_BYTES
    with pytest.raises(ValueError):
        adapter(http).write_file("big.txt", two_bytes_each)
    assert http.calls == []


def test_write_file_at_cap_is_accepted():
    http = Script(Resp(201))
    assert adapter(http).write_file("ok.txt", "a" * mod.MAX_TEXT_WRITE_BYTES) == "ok: ok.txt"


@pytest.mark.parametrize("bad", [None, 5, b"bytes", ["x"]])
def test_write_file_refuses_non_text(bad):
    http = Script(Resp(201))
    with pytest.raises(ValueError):
        adapter(http).write_file("a.txt", bad)
    assert http.calls == []


def test_write_binary_over_adapter_cap_is_refused(monkeypatch):
    monkeypatch.setattr(mod, "MAX_DOWNLOAD_BYTES", 10)
    http = Script(Resp(201))
    with pytest.raises(ValueError):
        adapter(http).write_binary("a.bin", b"x" * 11)
    assert http.calls == []


def test_unencodable_text_is_refused():
    http = Script(Resp(201))
    with pytest.raises(ValueError):
        adapter(http).write_file("a.txt", "bad \ud800 surrogate")
    assert http.calls == []


class _Backend:
    def __init__(self):
        self.writes = []

    def write_file(self, path, content, create_only=False):
        self.writes.append(path)
        return "ok"


@pytest.fixture()
def acl():
    return Acl(users={"alice": {"grants": {"p": "collaborator"}}}, projects={"p": {"vault": "/v"}})


def test_tool_refuses_oversized_write_and_never_reaches_the_backend(acl):
    backend = _Backend()
    with pytest.raises(ValueError):
        t_nc.nc_files_write(acl, "alice", "p", "/a.txt", "a" * (mod.MAX_TEXT_WRITE_BYTES + 1), _files=backend)
    assert backend.writes == []


def test_tool_refuses_non_string_content(acl):
    backend = _Backend()
    with pytest.raises(ValueError):
        t_nc.nc_files_write(acl, "alice", "p", "/a.txt", None, _files=backend)
    assert backend.writes == []


# --- read: strict UTF-8, cap -----------------------------------------------------------------

def test_read_file_refuses_invalid_utf8():
    http = Script(Resp(200, content=b"\xff\xfe not utf-8"))
    with pytest.raises(AdapterError) as e:
        adapter(http).read_file("a.txt")
    assert "nc_files_read_binary" in str(e.value)


def test_read_file_refuses_over_text_cap_by_declared_length():
    http = Script(Resp(200, "x", headers={"Content-Length": str(mod.MAX_TEXT_READ_BYTES + 1)}))
    with pytest.raises(mod.FileTooLarge):
        adapter(http).read_file("a.txt")


def test_read_file_refuses_over_text_cap_while_streaming(monkeypatch):
    monkeypatch.setattr(mod, "MAX_TEXT_READ_BYTES", 10)
    http = Script(Resp(200, content=b"y" * 11))
    with pytest.raises(mod.FileTooLarge):
        adapter(http).read_file("a.txt")


def test_tool_maps_too_large_read_to_a_hint(acl, monkeypatch):
    monkeypatch.setattr(mod, "MAX_TEXT_READ_BYTES", 10)
    http = Script(Resp(200, content=b"y" * 11))
    with pytest.raises(ValueError) as e:
        t_nc.nc_files_read(acl, "alice", "p", "/a.txt", _files=adapter(http))
    assert "nc_files_read_binary" in str(e.value)


# --- retry / backoff / timeouts --------------------------------------------------------------

def test_propfind_503_then_207_succeeds(_no_sleep):
    http = Script(Resp(503), Resp(207, listing("", ("a.txt", 3))))
    assert [e["name"] for e in adapter(http).list_files("/")] == ["a.txt"]
    assert http.methods() == ["PROPFIND", "PROPFIND"]
    assert len(_no_sleep) == 1


def test_get_read_timeout_is_retried():
    http = Script(_read_timeout(), Resp(200, "hello"))
    assert adapter(http).read_file("a.txt") == "hello"
    assert http.methods() == ["GET", "GET"]


def test_retry_is_bounded_and_backs_off(_no_sleep):
    http = Script(Resp(503))
    with pytest.raises(AdapterError):
        adapter(http).read_file("a.txt")
    assert len(http.calls) == mod.RETRY_ATTEMPTS
    assert _no_sleep == sorted(_no_sleep)
    assert len(_no_sleep) == mod.RETRY_ATTEMPTS - 1


def test_not_found_is_not_retried():
    http = Script(Resp(404))
    with pytest.raises(mod.NotFound):
        adapter(http).read_file("a.txt")
    assert len(http.calls) == 1


@pytest.mark.parametrize("create_only", [True, False])
def test_put_read_timeout_is_never_retried(create_only):
    # the server may already have stored the file: a second PUT would answer 412 (false "exists") or double-write
    http = Script(_read_timeout(), Resp(201))
    with pytest.raises(AdapterError):
        adapter(http).write_file("a.txt", "x", create_only=create_only)
    assert http.methods() == ["PUT"]


def test_put_503_is_never_retried():
    http = Script(Resp(503), Resp(201))
    with pytest.raises(AdapterError):
        adapter(http).write_file("a.txt", "x")
    assert http.methods() == ["PUT"]


def test_put_is_retried_only_when_the_request_never_left():
    never = requests.ConnectTimeout("connect timed out " + SECRET_URL)
    http = Script(never, Resp(201))
    assert adapter(http).write_file("a.txt", "x") == "ok: a.txt"
    assert http.methods() == ["PUT", "PUT"]


def test_move_is_not_retried_by_the_read_wrapper():
    http = Script(_read_timeout(), Resp(201))
    with pytest.raises(AdapterError):
        adapter(http)._dav("MOVE", "a.txt")
    assert http.methods() == ["MOVE"]


def test_every_request_carries_an_explicit_timeout():
    http = Script(Resp(207, listing("", ("a.txt", 3))))
    a = adapter(http)
    a.list_files("/")
    assert http.calls[-1][2]["timeout"] == mod.DEFAULT_TIMEOUT
    http.steps = [Resp(200, "x")]
    a.read_file("a.txt")
    assert http.calls[-1][2]["timeout"] == mod.DEFAULT_TIMEOUT
    http.steps = [Resp(201)]
    a.write_file("a.txt", "x")
    assert http.calls[-1][2]["timeout"] == mod.WRITE_TIMEOUT
    assert all(isinstance(c[2]["timeout"], tuple) for c in http.calls)


# --- search ----------------------------------------------------------------------------------

def _tree(extra=None):
    routes = {
        ("PROPFIND", ""): Resp(207, listing("", ("a.txt", 5), dirs=("sub",))),
        ("PROPFIND", "sub"): Resp(207, listing("sub/", ("b.txt", 5))),
        ("GET", "a.txt"): Resp(200, "alpha needle"),
        ("GET", "sub/b.txt"): Resp(200, "beta"),
    }
    routes.update(extra or {})
    return Routed(routes)


def test_search_happy_path_returns_hits():
    res = adapter(_tree()).search_files("needle")
    assert res == [{"path": "/a.txt", "matches": [{"line": 1, "text": "alpha needle"}]}]


def test_search_listing_failure_is_not_swallowed():
    http = _tree({("PROPFIND", "sub"): Resp(500)})
    with pytest.raises(AdapterError) as e:
        adapter(http).search_files("needle")
    _assert_clean(e.value)


def test_search_transport_failure_is_not_swallowed():
    http = _tree({("GET", "sub/b.txt"): _read_timeout()})
    with pytest.raises(AdapterError) as e:
        adapter(http).search_files("needle")
    _assert_clean(e.value)


def test_search_read_http_error_is_not_swallowed():
    http = _tree({("GET", "a.txt"): Resp(500)})
    with pytest.raises(AdapterError):
        adapter(http).search_files("needle")


def test_search_skips_binary_and_deleted_files_but_nothing_else():
    http = _tree({("GET", "a.txt"): Resp(200, content=b"\xff\xfe\x00 binary"), ("GET", "sub/b.txt"): Resp(404)})
    assert adapter(http).search_files("needle") == []


def test_search_stays_below_the_given_folder():
    http = _tree()
    adapter(http).search_files("needle", "/sub")
    assert all("a.txt" not in c[1] for c in http.calls)


def test_search_never_touches_trash():
    with pytest.raises(ValueError):
        adapter(_tree()).search_files("needle", "/.trash")


def test_search_refuses_when_the_folder_cap_is_hit(monkeypatch):
    monkeypatch.setattr(mod, "SEARCH_MAX_FOLDERS", 1)
    with pytest.raises(mod.SearchTooLarge) as e:
        adapter(_tree()).search_files("needle")
    assert str(e.value) == "too_large: narrow the path"


def test_search_refuses_when_the_file_cap_is_hit(monkeypatch):
    monkeypatch.setattr(mod, "SEARCH_MAX_FILES", 1)
    with pytest.raises(mod.SearchTooLarge):
        adapter(_tree()).search_files("needle")


def test_search_refuses_when_the_deadline_passes(monkeypatch):
    ticks = iter([0.0] + [1000.0] * 50)
    monkeypatch.setattr(mod.time, "monotonic", lambda: next(ticks))
    with pytest.raises(mod.SearchTooLarge):
        adapter(_tree()).search_files("needle")


@pytest.mark.parametrize("bad", ["", "   ", None, 5, "x" * (mod.MAX_QUERY_CHARS + 1)])
def test_search_refuses_a_bad_query_before_any_request(bad):
    http = _tree()
    with pytest.raises(ValueError):
        adapter(http).search_files(bad)
    assert http.calls == []


def test_search_skips_large_files_by_declared_size():
    http = _tree({("PROPFIND", ""): Resp(207, listing("", ("a.txt", mod.SEARCH_MAX_BYTES + 1)))})
    assert adapter(http).search_files("needle") == []
    assert ("GET", "a.txt") not in [(c[0], c[1].rsplit("/", 1)[-1]) for c in http.calls]


# --- review round: mid-stream errors, MKCOL, put_stream, share link, XML ---------------------

class _BrokenStream(Resp):
    def iter_content(self, size):
        yield b"abc"
        raise _read_timeout()


@pytest.mark.parametrize("op", ["read", "read_binary", "search"])
def test_error_in_the_middle_of_a_stream_is_fixed_text(op):
    http = Routed({
        ("PROPFIND", ""): Resp(207, listing("", ("secret-name.txt", 5))),
        ("GET", "secret-name.txt"): _BrokenStream(200),
    })
    with pytest.raises(mod.TransportError) as e:
        OPS[op](adapter(http))
    _assert_clean(e.value)


def test_mkcol_errors_are_fixed_text():
    for step in (_conn_error(), Resp(500)):
        http = Script(step)
        with pytest.raises(AdapterError) as e:
            adapter(http)._mkcol("secret-name")
        _assert_clean(e.value)


def test_mkcol_405_means_exists_and_423_is_retried():
    http = Script(Resp(423), Resp(405))
    adapter(http)._mkcol("a")
    assert http.methods() == ["MKCOL", "MKCOL"]





def _stream(data=b"hello"):
    return io.BytesIO(data), len(data)


def test_put_stream_transport_and_http_errors_are_fixed_text():
    for step in (_conn_error(), Resp(500), Resp(403)):
        f, n = _stream()
        with pytest.raises(AdapterError) as e:
            adapter(Script(step)).put_stream("secret-name.txt", f, n)
        _assert_clean(e.value)


def test_put_stream_parent_failure_is_fixed_text():
    f, n = _stream()
    with pytest.raises(AdapterError) as e:
        adapter(Script(_conn_error())).put_stream("a/secret-name.txt", f, n)
    _assert_clean(e.value)


def test_put_stream_has_its_own_size_cap(monkeypatch):
    monkeypatch.setattr(mod, "MAX_STREAM_BYTES", 4)
    http = Script(Resp(201))
    f, n = _stream(b"12345")
    with pytest.raises(ValueError):
        adapter(http).put_stream("a.bin", f, n)
    assert http.calls == []


def test_put_stream_refuses_a_size_that_does_not_match():
    http = Script(Resp(201))
    f, _ = _stream(b"12345")
    with pytest.raises(ValueError):
        adapter(http).put_stream("a.bin", f, 3)
    assert http.calls == []


def test_put_stream_still_works_and_reports_exists():
    f, n = _stream()
    assert adapter(Script(Resp(201))).put_stream("a.bin", f, n) == "ok: a.bin"
    f, n = _stream()
    with pytest.raises(mod.FileExists):
        adapter(Script(Resp(412))).put_stream("a.bin", f, n)


def test_share_link_errors_carry_no_path_or_url():
    for step in (Resp(404), Resp(500), Resp(200, "<html>" + SECRET_URL + "</html>"), _conn_error()):
        with pytest.raises((AdapterError, ValueError)) as e:
            adapter(Script(step)).create_share_link("secret-name.txt", expire_days=7)
        _assert_clean(e.value)


@pytest.mark.parametrize("body", [
    '<?xml version="1.0"?><!DOCTYPE x [<!ENTITY a "b">]><d:multistatus xmlns:d="DAV:">&a;</d:multistatus>',
    "<not xml",
])
def test_hostile_or_broken_xml_is_fixed_text(body):
    with pytest.raises(AdapterError) as e:
        adapter(Script(Resp(207, body))).list_files("/")
    _assert_clean(e.value)
    assert "evil" not in str(e.value)
