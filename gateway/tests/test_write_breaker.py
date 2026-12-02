# SPDX-License-Identifier: AGPL-3.0-or-later
# ruff: noqa: F811, F401
"""The write breaker (PR 7): repeated storage failures stop writes to a project on the Nextcloud file store with
one fixed error code, a refusal of the login stops them at once, and while it is open nothing is sent."""

from __future__ import annotations

import pytest
import requests

from memaix_gateway import file_store, server, write_breaker
from memaix_gateway.connectors.adapters import files_webdav as dav
from memaix_gateway.write_breaker import BreakerOpen, WriteBreaker
from tests.test_file_store_move_delete import live, world  # noqa: F401 - fixtures
from tests.test_file_store_read_paths import ACTIVE, GATE_ON, env, on  # fixtures
from tests.test_file_store_write_paths import _clean_hooks, _writes  # noqa: F401 - fixtures


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


# ------------------------------------------------------------------ the breaker itself


def test_it_opens_after_the_threshold_and_not_before():
    br = WriteBreaker(clock=Clock())
    for _ in range(write_breaker.THRESHOLD - 1):
        br.record_failure("p")
        br.check("p")  # still closed
    br.record_failure("p")
    with pytest.raises(BreakerOpen):
        br.check("p")


def test_a_success_in_between_resets_the_count():
    br = WriteBreaker(clock=Clock())
    for _ in range(write_breaker.THRESHOLD - 1):
        br.record_failure("p")
    br.record_success("p")
    for _ in range(write_breaker.THRESHOLD - 1):
        br.record_failure("p")
    br.check("p")


def test_a_refused_login_opens_it_at_once_and_for_longer():
    clock = Clock()
    br = WriteBreaker(clock=clock)
    br.record_failure("p", auth=True)
    with pytest.raises(BreakerOpen):
        br.check("p")
    clock.now += write_breaker.OPEN_S + 1
    with pytest.raises(BreakerOpen):
        br.check("p")  # an ordinary open time is not enough after a refusal
    clock.now += write_breaker.AUTH_OPEN_S
    br.check("p")


def test_after_the_open_time_exactly_one_trial_goes_through():
    clock = Clock()
    br = WriteBreaker(clock=clock)
    for _ in range(write_breaker.THRESHOLD):
        br.record_failure("p")
    clock.now += write_breaker.OPEN_S + 1
    br.check("p")  # the trial
    with pytest.raises(BreakerOpen):
        br.check("p")  # everyone else waits for its result
    br.record_success("p")
    br.check("p")
    br.check("p")


def test_a_failed_trial_opens_it_again():
    clock = Clock()
    br = WriteBreaker(clock=clock)
    for _ in range(write_breaker.THRESHOLD):
        br.record_failure("p")
    clock.now += write_breaker.OPEN_S + 1
    br.check("p")
    br.record_failure("p")
    with pytest.raises(BreakerOpen):
        br.check("p")


def test_projects_are_separate_and_the_state_is_readable():
    br = WriteBreaker(clock=Clock())
    br.record_failure("a", auth=True)
    br.check("b")
    assert br.state("a")["open"] is True
    assert br.state("b") == {"open": False, "failures": 0, "retry_in_s": 0}
    assert 0 < br.state("a")["retry_in_s"] <= write_breaker.AUTH_OPEN_S


def test_the_failure_table_is_bounded():
    br = WriteBreaker(clock=Clock())
    for i in range(write_breaker.MAX_PROJECTS + 50):
        br.record_failure(f"p{i}")
    assert br.tracked() <= write_breaker.MAX_PROJECTS


def test_what_counts_as_a_failure():
    assert write_breaker.classify(dav.AuthRefused("x", 401)) == write_breaker.AUTH
    assert write_breaker.classify(dav.AuthRefused("x", 403)) == write_breaker.FAILURE  # a folder or a lock can refuse: not a wrong login
    assert write_breaker.classify(dav.Unreachable("x")) == write_breaker.FAILURE
    assert write_breaker.classify(dav.TransportError("x")) == write_breaker.FAILURE
    assert write_breaker.classify(requests.ReadTimeout("t")) == write_breaker.FAILURE
    neutral = (dav.NotFound("x"), dav.TargetExists("x"), dav.FileExists("x"), dav.PreconditionFailed("x"), ValueError("x"), dav.AdapterError("locked"))
    for exc in neutral:
        assert write_breaker.classify(exc) == write_breaker.NEUTRAL


# ------------------------------------------------------------------ through the store


def test_five_timeouts_open_it_and_the_sixth_write_sends_nothing(on):
    on.backend.write_error = requests.ReadTimeout("t")
    for _ in range(write_breaker.THRESHOLD):
        with pytest.raises(ValueError, match="^uncertain"):
            server.files_write("proj", "docs/a.md", "x")
    sent = len(_writes(on))
    assert sent == write_breaker.THRESHOLD
    with pytest.raises(ValueError, match="^write_paused: 'docs/a.md':") as ei:
        server.files_write("proj", "docs/a.md", "x")
    assert len(_writes(on)) == sent  # nothing was sent
    assert "://" not in str(ei.value)
    assert ei.value.code == "write_paused"


def test_one_refused_login_stops_writes_and_the_next_one_sends_nothing(on):
    on.backend.write_error = dav.AuthRefused("storage refused the request", 401)
    with pytest.raises(ValueError, match="^unavailable"):
        server.files_write("proj", "docs/a.md", "x")
    with pytest.raises(ValueError, match="^write_paused"):
        server.files_write("proj", "docs/a.md", "x")
    assert len(_writes(on)) == 1


def test_a_client_error_does_not_count(on):
    for _ in range(write_breaker.THRESHOLD + 2):
        with pytest.raises(ValueError, match="already exists"):
            server.files_write("proj", "docs/a.md", "x", create_only=True)
    server.files_write("proj", "docs/new.md", "x")  # still open for business


def test_a_stale_etag_proves_the_storage_answers(on):
    on.backend.write_error = requests.ReadTimeout("t")
    for _ in range(write_breaker.THRESHOLD - 1):
        with pytest.raises(ValueError):
            server.files_write("proj", "docs/a.md", "x")
    on.backend.write_error = dav.PreconditionFailed("p")
    with pytest.raises(ValueError, match="changed since you read"):
        server.files_write("proj", "docs/a.md", "x", if_match='"nope"')
    on.backend.write_error = requests.ReadTimeout("t")
    with pytest.raises(ValueError, match="^uncertain"):  # the count started over, so this one is not the fifth
        server.files_write("proj", "docs/a.md", "x")


def test_the_breaker_is_per_project(on):
    on.mark("other", **ACTIVE)
    on.backend.write_error = dav.AuthRefused("storage refused the request", 401)
    with pytest.raises(ValueError, match="^unavailable"):
        server.files_write("proj", "docs/a.md", "x")
    on.backend.write_error = None
    server.files_write("other", "docs/a.md", "x")


def test_the_binary_write_path_has_the_same_stop(on):
    write_breaker.DEFAULT.record_failure("proj", auth=True)
    before = len(on.backend.calls)
    with pytest.raises(ValueError, match="write_paused"):
        server.nc_files_write_binary("proj", "docs/b.bin", "aGk=")
    assert len(on.backend.calls) == before


def test_move_and_delete_have_the_same_stop(on):
    write_breaker.DEFAULT.record_failure("proj", auth=True)
    before = len(on.backend.calls)
    with pytest.raises(ValueError, match="write_paused"):
        server.files_move("proj", "docs/a.md", "docs/c.md")
    with pytest.raises(ValueError, match="write_paused"):
        server.files_delete("proj", "docs/a.md", "reason")
    assert len(on.backend.calls) == before


def test_reads_are_not_stopped_by_the_write_breaker(on):
    write_breaker.DEFAULT.record_failure("proj", auth=True)
    assert server.files_read("proj", "docs/a.md") == "alpha line"


def test_a_project_off_the_file_store_has_no_breaker(env):
    write_breaker.DEFAULT.record_failure("proj", auth=True)
    assert server.files_write("proj", "docs/new.md", "x").startswith("ok")  # the vault layer: the old code, untouched


def test_the_new_error_code_has_a_fixed_text():
    exc = file_store.FileStoreError("write_paused")
    assert exc.code == "write_paused"
    assert "paused" in exc.message


# ------------------------------------------------------------------ a REAL refusal opens it, on every write path


def _dav_methods(live):
    return [m for m in live.nc.dav_methods() if m in ("MOVE", "PUT", "DELETE")]


def test_a_refused_login_on_a_move_stops_the_next_move_and_delete(live):
    live.nc.fail_move = 401
    with pytest.raises(ValueError):
        server.files_move("proj", "docs/a.md", "docs/c.md")
    sent = _dav_methods(live)
    assert sent == ["MOVE"]
    with pytest.raises(ValueError, match="write_paused"):
        server.files_move("proj", "docs/a.md", "docs/c.md")
    with pytest.raises(ValueError, match="write_paused"):
        server.files_delete("proj", "docs/a.md", "why")
    assert _dav_methods(live) == sent


def test_a_refused_login_on_a_delete_stops_the_next_one(live):
    live.nc.fail_move = 401  # a delete is a move into the project's trash
    with pytest.raises(ValueError):
        server.files_delete("proj", "docs/a.md", "why")
    sent = _dav_methods(live)
    with pytest.raises(ValueError, match="write_paused"):
        server.files_delete("proj", "docs/a.md", "why")
    assert _dav_methods(live) == sent


def test_a_refused_login_on_a_binary_write_stops_the_next_write(live, monkeypatch):
    calls = []

    def refused(*_a, **_k):
        calls.append(1)
        raise dav.AuthRefused("storage refused the request", 401)

    monkeypatch.setattr(live.adapter, "write_binary", refused)
    with pytest.raises(dav.AuthRefused):  # the legacy tool lets the adapter's error through
        server.nc_files_write_binary("proj", "docs/b.bin", "aGk=")
    with pytest.raises(ValueError, match="write_paused"):
        server.nc_files_write_binary("proj", "docs/b.bin", "aGk=")
    assert calls == [1]


def test_a_refused_login_on_a_write_pauses_the_sync_and_nothing_is_tried_again(live):
    from memaix_gateway.search import nc_sync

    live.nc.fail_move = 401
    with pytest.raises(ValueError):
        server.files_move("proj", "docs/a.md", "docs/c.md")
    sync = server._get_nc_sync()
    assert sync.paused_reason("proj") == nc_sync.PAUSED_AUTH
    sent = _dav_methods(live)
    real = write_breaker.DEFAULT._clock
    write_breaker.DEFAULT._clock = lambda: real() + write_breaker.AUTH_OPEN_S + 10  # long past the open time
    try:
        with pytest.raises(ValueError, match="write_paused"):
            server.files_move("proj", "docs/a.md", "docs/c.md")
    finally:
        write_breaker.DEFAULT._clock = real
    assert _dav_methods(live) == sent  # no trial while the project is paused for a refused login


def test_a_broken_pause_check_fails_closed(on, monkeypatch):
    def broken(_project):
        raise RuntimeError("cannot tell")

    monkeypatch.setattr(write_breaker.DEFAULT, "_is_auth_paused", broken)
    with pytest.raises(ValueError, match="write_paused"):
        server.files_write("proj", "docs/a.md", "x")
    assert len(_writes(on)) == 0
