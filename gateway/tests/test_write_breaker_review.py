# SPDX-License-Identifier: AGPL-3.0-or-later
# ruff: noqa: F811, F401
"""Review round of PR 7: what counts for the write breaker, one refusal counted once, purge and share behind the same
stop, the probe pausing only for a real refusal, and the probe never feeding the sync with endless events."""

from __future__ import annotations

import logging

import pytest

import memaix_gateway.connectors.registry as registry_mod
from memaix_gateway import file_store_health as fh
from memaix_gateway import server, write_breaker
from memaix_gateway.connectors.adapters import files_webdav as dav
from memaix_gateway.connectors.adapters.files_webdav import WebDavFilesAdapter
from memaix_gateway.connectors.registry import ConnectorRegistry, ConnectorSpec
from memaix_gateway.search import nc_sync
from memaix_gateway.write_breaker import BreakerOpen, WriteBreaker
from tests.fake_nc_tree import URL, FakeNcTree
from tests.test_file_store_health import PROBE, Rig, _tables, hub, rig  # noqa: F401 - fixtures
from tests.test_file_store_move_delete import _clean_hooks, live, world  # noqa: F401 - fixtures
from tests.test_file_store_read_paths import ACTIVE, GATE_ON, env, on  # noqa: F401 - fixtures
from tests.test_write_breaker import Clock


@pytest.fixture(autouse=True)
def _fast(monkeypatch):
    monkeypatch.setattr(dav, "_sleep", lambda _s: None)
    monkeypatch.setattr(nc_sync, "MIN_CALL_INTERVAL_S", 0.0)


# ------------------------------------------------------------------ 1. what counts, and a trial never leaves it open


def _open(br, project="p"):
    for _ in range(write_breaker.THRESHOLD):
        br.note_failure(project, dav.ServerError("storage returned HTTP 500"))


def test_five_server_errors_open_it():
    br = WriteBreaker(clock=Clock())
    _open(br)
    with pytest.raises(BreakerOpen):
        br.check("p")


def test_a_users_403_never_opens_it():
    br = WriteBreaker(clock=Clock())
    for _ in range(50):
        br.settle("p", dav.AuthRefused("storage refused the request", 403))
    br.check("p")
    assert br.state("p")["failures"] == 0


@pytest.mark.parametrize("answer", [dav.AuthRefused("x", 403), dav.AdapterError("cannot move: a folder is missing"), dav.TargetExists("x"), dav.NotFound("x")])
def test_an_answer_from_the_server_closes_it_in_trial_mode(answer):
    clock = Clock()
    br = WriteBreaker(clock=clock)
    _open(br)
    clock.now += write_breaker.OPEN_S + 1
    br.check("p")  # the trial
    br.settle("p", answer)
    br.check("p")
    br.check("p")  # closed for everybody


def test_a_local_refusal_in_the_trial_does_not_leave_it_open():
    clock = Clock()
    br = WriteBreaker(clock=clock)
    _open(br)
    clock.now += write_breaker.OPEN_S + 1
    br.check("p")
    br.settle("p", ValueError("invalid path"))  # nothing was sent: the trial is given back
    br.check("p")


def test_four_neutral_trials_in_a_row_never_leave_it_open():
    clock = Clock()
    br = WriteBreaker(clock=clock)
    _open(br)
    clock.now += write_breaker.OPEN_S + 1
    for answer in (dav.AuthRefused("x", 403), dav.AdapterError("409"), ValueError("v"), dav.AuthRefused("x", 403)):
        br.check("p")
        br.settle("p", answer)
    br.check("p")


def test_a_failed_trial_still_opens_it_again():
    clock = Clock()
    br = WriteBreaker(clock=clock)
    _open(br)
    clock.now += write_breaker.OPEN_S + 1
    br.check("p")
    br.settle("p", dav.ServerError("storage returned HTTP 500"))
    with pytest.raises(BreakerOpen):
        br.check("p")


# ------------------------------------------------------------------ 2. 5xx are storage errors


@pytest.mark.parametrize("code", [500, 501, 502, 503, 504, 599])
def test_a_5xx_is_a_storage_error(code):
    exc = WebDavFilesAdapter._fail_status(code)
    assert write_breaker.classify(exc) == write_breaker.FAILURE


@pytest.mark.parametrize("code", [409, 412, 413, 423, 507])
def test_these_answers_are_not_storage_errors(code):
    assert write_breaker.classify(WebDavFilesAdapter._fail_status(code)) == write_breaker.NEUTRAL


def test_a_507_keeps_its_text():
    assert str(WebDavFilesAdapter._fail_status(507)) == "storage is full"


def test_a_500_on_a_put_through_the_adapter_counts(on):
    nc = FakeNcTree()
    nc.status_for_put = 500
    ad = WebDavFilesAdapter(URL, "memaix-proj", "pw", _http=nc)
    with pytest.raises(dav.AdapterError) as ei:
        ad.write_file("a.md", "x")
    assert write_breaker.classify(ei.value) == write_breaker.FAILURE


def test_a_500_on_a_move_counts(live):
    live.nc.fail_move = 500
    for _ in range(write_breaker.THRESHOLD):
        with pytest.raises(ValueError):
            server.files_move("proj", "docs/a.md", "docs/c.md")
    sent = len(live.nc.dav_methods())
    with pytest.raises(ValueError, match="write_paused"):
        server.files_move("proj", "docs/a.md", "docs/c.md")
    assert len(live.nc.dav_methods()) == sent


# ------------------------------------------------------------------ 3. one refusal is counted once


def test_three_refusals_of_one_project_count_once(rig):
    for _ in range(3):
        rig.manager.report_refusal("proj")
    assert not rig.manager.stopped()
    assert rig.manager.paused_reason("proj") == nc_sync.PAUSED_AUTH
    rig.manager.report_refusal("other")
    assert not rig.manager.stopped()


def test_a_refusal_after_the_pause_was_lifted_counts_again(rig):
    rig.manager.report_refusal("proj")
    rig.manager.tree.update_state("proj", paused_reason=None)
    rig.manager.report_refusal("proj")
    rig.manager.report_refusal("a")
    assert rig.manager.stopped()  # proj twice (resumed in between) and a: three real refusals


def test_the_breaker_does_not_count_a_project_that_is_already_paused():
    br = WriteBreaker(clock=Clock())
    refused = []
    br.set_hooks(lambda _p: True, refused.append)
    br.note_failure("p", dav.AuthRefused("x", 401))
    assert refused == []
    assert br.state("p")["failures"] == 0


def test_three_401_writes_from_one_project_do_not_stop_the_others(live):
    live.nc.fail_move = 401
    for _ in range(3):
        with pytest.raises(ValueError):
            server.files_move("proj", "docs/a.md", "docs/c.md")
    assert not server._get_nc_sync().stopped()


# ------------------------------------------------------------------ 4. purge and share behind the same stop


def _pause(project="proj"):
    server._get_nc_sync().report_refusal(project)


def test_purge_under_auth_pause_makes_no_call(live):
    _pause()
    live.nc.calls.clear()
    _vault_root, nc_files = server._purge_backends(live.acl, "proj", "alice")
    with pytest.raises(Exception):  # the backend is refused before it is built
        nc_files()
    assert live.nc.calls == []


def test_share_under_auth_pause_makes_no_call(live):
    _pause()
    live.nc.calls.clear()
    with pytest.raises(ValueError, match="writes are paused"):
        server.nc_share_link("proj", "docs/a.md")
    assert live.nc.calls == []


def test_purge_and_share_of_a_project_off_the_file_store_are_untouched(env):
    write_breaker.DEFAULT.record_failure("proj", auth=True)
    _vault_root, nc_files = server._purge_backends(env.acl, "proj", "alice")
    assert nc_files() is env.backend
    assert "nc_tree" not in _tables(server._get_search_store().db_path)


def test_a_refused_purge_delete_is_counted_by_the_breaker(live):
    class Files:
        def purge_trash(self, _p):
            raise dav.AuthRefused("storage refused the request", 401)

    guarded = write_breaker.Guarded(Files(), "proj", ("purge_trash",))
    with pytest.raises(dav.AuthRefused):
        guarded.purge_trash(".trash/x")
    assert write_breaker.DEFAULT.state("proj")["open"] is True


def test_a_refused_purge_makes_no_second_request():
    from memaix_gateway.tools import trash_purge as tp

    calls = []

    class Files:
        def purge_trash(self, _p):
            calls.append("delete")
            raise dav.AuthRefused("storage refused the request", 401)

        def stat_trash(self, _p):
            calls.append("stat")
            return None

    rec = {"kind": "folder"}
    with pytest.raises(tp.PurgeFailed):
        tp._nc_purge(rec, "20260101T000000Z-" + "a" * 16, "claimed", lambda: Files())
    assert calls == ["delete"]


# ------------------------------------------------------------------ 6. the probe pauses only for a real refusal


def test_a_403_on_the_quota_request_is_an_auth_pause(rig):
    rig.nc.status_for_all = 403
    assert rig.monitor.tick("proj") == fh.AUTH
    assert rig.manager.paused_reason("proj") == nc_sync.PAUSED_AUTH


def test_a_403_on_the_probe_file_is_a_storage_error_not_a_pause(rig):
    rig.nc.status_for_put = 403
    assert rig.monitor.tick("proj") == fh.STORAGE
    assert rig.manager.paused_reason("proj") is None


def test_a_403_on_reading_the_probe_file_is_a_storage_error(rig):
    rig.nc.get_status_for[PROBE] = 403
    assert rig.monitor.tick("proj") == fh.STORAGE
    assert rig.manager.paused_reason("proj") is None


def test_a_401_on_the_probe_file_is_a_pause(rig):
    rig.nc.status_for_put = 401
    assert rig.monitor.tick("proj") == fh.AUTH
    assert rig.manager.paused_reason("proj") == nc_sync.PAUSED_AUTH


# ------------------------------------------------------------------ 7, 9. smtp timeout, probe warning


def test_the_email_channel_gives_smtp_a_timeout(monkeypatch):
    import smtplib

    from memaix_gateway import config as cfg_mod
    from memaix_gateway.acl import Acl
    from memaix_gateway.notify.channels import EmailChannel

    seen = {}

    class Boom:
        def __init__(self, host, port, **kw):
            seen.update(kw)
            raise OSError("stop here")

    monkeypatch.setattr(smtplib, "SMTP", Boom)
    monkeypatch.setattr(cfg_mod, "secret", lambda _ref: "pw")
    acl = Acl(users={}, projects={"p": {"vault": "/v", "mailbox": {"host": "h", "user": "bot@x.com", "password_ref": "env:X"}}})
    with pytest.raises(OSError):
        EmailChannel(acl, {"to": "a@b.com", "project": "p"}).send("s", "m", "t")
    assert 0 < seen["timeout"] <= 60


def test_a_failing_probe_logs_only_its_class(rig, caplog):
    rig.nc.status_for_put = 500
    with caplog.at_level(logging.WARNING, logger=fh.logger.name):
        rig.monitor.tick("proj")
    text = " ".join(r.getMessage() for r in caplog.records)
    assert fh.STORAGE in text
    assert "http" not in text.lower()
    assert "nc.example.com" not in text


# ------------------------------------------------------------------ 8. dead code


def test_the_unused_alert_sender_wrapper_is_gone():
    from memaix_gateway import server_http

    assert not hasattr(server_http, "_file_store_alert_sender")


# ------------------------------------------------------------------ 10. the cooldown starts when the reset has worked


def test_a_reset_that_fails_does_not_start_the_cooldown(rig, monkeypatch):
    def boom(_project):
        raise RuntimeError("db locked")

    monkeypatch.setattr(rig.manager, "_reset", boom)
    with pytest.raises(RuntimeError):
        rig.manager.reindex("proj", "")
    assert rig.manager.reindex_cooldown_left("proj") == 0


# ------------------------------------------------------------------ 11. probe and poller do not feed each other


def test_the_probe_costs_the_poller_a_few_calls_and_no_events(hub):
    hub.cfg.update(GATE_ON)
    hub.mark(**ACTIVE)
    while server._nc_sync_tick("proj") != "idle":
        pass
    events_before = server._get_file_events().list("proj") if server._file_events_path().exists() else []
    assert [e for e in events_before if e["source"] == "external"] == []
    hub.nc.calls.clear()
    assert server._file_health_tick("proj") == fh.OK
    probe_calls = len(hub.nc.calls)
    assert probe_calls == 6  # the first time: quota, PUT (no folder), two MKCOL, PUT, read back
    hub.nc.calls.clear()
    states = [server._nc_sync_tick("proj") for _ in range(4)]
    assert "idle" in states
    assert len(hub.nc.calls) <= 3 + (len(states) - 1)  # root look, root list, then one root look per idle tick
    server._nc_sync_tick("proj")
    hub.nc.calls.clear()
    server._nc_sync_tick("proj")
    assert len(hub.nc.calls) == 1  # settled: one root request per tick, no endless work
    events = server._get_file_events().list("proj") if server._file_events_path().exists() else []
    assert [e for e in events if e["source"] == "external"] == []


def test_the_probe_file_is_never_indexed_or_in_the_tree(hub):
    hub.cfg.update(GATE_ON)
    hub.mark(**ACTIVE)
    server._file_health_tick("proj")
    for _ in range(6):
        server._nc_sync_tick("proj")
    refs = server._get_search_store().refs("proj", "file") + server._get_search_store().refs("proj", "nc_file")
    assert not [r for r in refs if "trash" in r or "probe" in r or "health" in r]
    paths = server._get_nc_sync().tree.file_paths("proj")
    assert not [p for p in paths if "trash" in p or "probe" in p]
    assert hub.nc.nodes[PROBE]["data"]


# ------------------------------------------------------------------ review round 2


def _trial_ready(project="proj"):
    """Open the process-wide breaker and let its open time pass: the next check() would claim the trial."""
    for _ in range(write_breaker.THRESHOLD):
        write_breaker.DEFAULT.note_failure(project, dav.ServerError("storage returned HTTP 500"))
    real = write_breaker.DEFAULT._clock
    write_breaker.DEFAULT._clock = lambda: real() + write_breaker.OPEN_S + 1
    return real


def test_a_non_owner_cannot_burn_the_trial_through_nc_share_link(live, monkeypatch):
    import os

    real = _trial_ready()
    try:
        monkeypatch.setitem(os.environ, "MEMAIX_USER", "carl")  # a collaborator, not an owner
        for _ in range(5):
            server._rate_limiter._windows.clear()
            with pytest.raises(Exception):
                server.nc_share_link("proj", "docs/a.md")
        write_breaker.DEFAULT.check("proj")  # the trial was never claimed: someone else can still take it
    finally:
        write_breaker.DEFAULT._clock = real


def test_a_bad_expire_days_cannot_burn_the_trial(live):
    real = _trial_ready()
    try:
        for _ in range(5):
            server._rate_limiter._windows.clear()
            with pytest.raises(ValueError, match="expire_days"):
                server.nc_share_link("proj", "docs/a.md", expire_days=0)
        write_breaker.DEFAULT.check("proj")
    finally:
        write_breaker.DEFAULT._clock = real


def test_a_share_that_is_sent_settles_the_trial(live):
    real = _trial_ready()
    try:
        server.nc_share_link("proj", "docs/a.md")
        write_breaker.DEFAULT.check("proj")
        write_breaker.DEFAULT.check("proj")  # closed for everybody
    finally:
        write_breaker.DEFAULT._clock = real


def test_a_purge_that_never_reaches_the_delete_does_not_hold_the_trial(live):
    real = _trial_ready()
    try:
        _vault_root, nc_files = server._purge_backends(live.acl, "proj", "alice")
        nc_files()  # built, never used
        write_breaker.DEFAULT.check("proj")
    finally:
        write_breaker.DEFAULT._clock = real


def test_a_refused_check_in_a_guarded_call_raises_before_the_method():
    calls = []

    class Files:
        def purge_trash(self, _p):
            calls.append(1)

    write_breaker.DEFAULT.record_failure("proj", auth=True)
    with pytest.raises(BreakerOpen):
        write_breaker.Guarded(Files(), "proj", ("purge_trash",)).purge_trash("x")
    assert calls == []


# a 507 is about the request (the quota is in the health report): it never opens the breaker


def test_a_full_quota_never_opens_the_breaker(on):
    on.backend.write_error = dav.AdapterError("storage is full")
    for _ in range(write_breaker.THRESHOLD + 3):
        with pytest.raises(ValueError):
            server.files_write("proj", "docs/a.md", "x")
    write_breaker.DEFAULT.check("proj")


# the refusal pause is fail closed when its own state cannot be read


def test_a_refusal_with_an_unreadable_state_still_pauses_and_does_not_raise(rig, monkeypatch):
    def broken(_project):
        raise RuntimeError("db locked")

    monkeypatch.setattr(rig.manager.tree, "state", broken)
    rig.manager.report_refusal("proj")
    assert rig.manager.paused_reason("proj") == nc_sync.PAUSED_AUTH


def test_a_pause_that_cannot_be_saved_does_not_raise_either(rig, monkeypatch):
    def broken(*_a, **_k):
        raise RuntimeError("db locked")

    monkeypatch.setattr(rig.manager.tree, "update_state", broken)
    rig.manager.report_refusal("proj")
    assert rig.manager.paused_reason("proj") == nc_sync.PAUSED_AUTH


# auto-purge: a closed breaker is 'storage down', not a failure with a six hour back-off


def test_a_closed_breaker_is_unreachable_for_the_auto_purge():
    from memaix_gateway.tools import trash_purge as tp

    def closed():
        raise BreakerOpen

    with pytest.raises(tp.PurgeFailed) as ei:
        tp._nc_backend(closed)
    assert ei.value.unreachable is True

    class Files:
        def purge_trash(self, _p):
            raise BreakerOpen

        def stat_trash(self, _p):
            raise AssertionError("no second request")

    with pytest.raises(tp.PurgeFailed) as ei2:
        tp._nc_purge({"kind": "folder"}, "20260101T000000Z-" + "a" * 16, "claimed", lambda: Files())
    assert ei2.value.unreachable is True
