# SPDX-License-Identifier: AGPL-3.0-or-later
# ruff: noqa: F811
"""Health probe, alarm and report of the Nextcloud file store (PR 7): per ACTIVE project only, never more than a few
calls a second, never a second login after a refusal, alarms without paths, URLs or accounts."""

from __future__ import annotations

import asyncio
import dataclasses
import json
import sqlite3

import pytest

import memaix_gateway.connectors.registry as registry_mod
from memaix_gateway import file_store_health as fh
from memaix_gateway import server, server_http, write_breaker
from memaix_gateway.acl import AccessDenied
from memaix_gateway.connectors.adapters import files_webdav as dav
from memaix_gateway.connectors.adapters.files_webdav import WebDavFilesAdapter
from memaix_gateway.connectors.registry import ConnectorRegistry, ConnectorSpec
from memaix_gateway.file_events import FileEvent, FileEventStore
from memaix_gateway.search import nc_sync
from memaix_gateway.search.nc_sync import SyncManager
from memaix_gateway.search.nc_tree import NcTreeStore
from memaix_gateway.search.store import EmbeddingStore
from tests.fake_nc_tree import URL, FakeNcTree
from tests.test_file_store_move_delete import _clean_hooks, live, world  # noqa: F401 - fixtures
from tests.test_file_store_read_paths import ACTIVE, GATE_ON, env  # noqa: F401 - fixtures

PROBE = ".trash/_probe/health.txt"


@pytest.fixture(autouse=True)
def _fast(monkeypatch):
    monkeypatch.setattr(dav, "_sleep", lambda _s: None)
    monkeypatch.setattr(server, "_nc_sync", None)
    monkeypatch.setattr(server, "_file_health", None)
    monkeypatch.setattr(server, "_file_event_store", None)


class Wall:
    def __init__(self) -> None:
        self.now = 1_800_000_000.0

    def __call__(self) -> float:
        return self.now


class Rig:
    """A sync manager, a health monitor and a fake Nextcloud on one index file."""

    def __init__(self, tmp_path) -> None:
        self.nc = FakeNcTree()
        self.adapter = WebDavFilesAdapter(URL, "memaix-proj", "pw", _http=self.nc)
        self.db = tmp_path / "index.db"
        self.mono = Wall()
        self.wall = Wall()
        self.sent: list[tuple[str, str]] = []
        self.send_result: object = True
        self.send_error: Exception | None = None
        self.tokens = iter(f"{i:032x}" for i in range(1, 1000))
        self.manager = SyncManager(
            lambda p: self.adapter, EmbeddingStore.for_path(self.db), lambda: None, NcTreeStore(self.db), lambda p: None,
            clock=self.mono, sleep=lambda _s: None,
        )
        self.throttled = 0
        real = self.manager.throttle

        def counted() -> None:
            self.throttled += 1
            real()

        self.manager.throttle = counted
        self.store = fh.HealthStore(self.db)
        self.monitor = self.new_monitor()

    def new_monitor(self) -> fh.HealthMonitor:
        return fh.HealthMonitor(
            sync=self.manager, files_for=lambda p: self.adapter, store=self.store, send=self._send, clock=self.wall,
            token=lambda: next(self.tokens),
        )

    def _send(self, subject: str, body: str):
        if self.send_error is not None:
            raise self.send_error
        if self.send_result:
            self.sent.append((subject, body))
        return self.send_result

    def advance(self, seconds: float) -> None:
        self.wall.now += seconds
        self.mono.now += seconds


@pytest.fixture()
def rig(tmp_path):
    return Rig(tmp_path)


def _row(rig, project="proj") -> dict:
    return dataclasses.asdict(rig.store.get(project))


# ------------------------------------------------------------------ the adapter's probe calls


def test_probe_put_writes_one_fixed_path_and_only_a_hex_token(tmp_path):
    nc = FakeNcTree()
    ad = WebDavFilesAdapter(URL, "memaix-proj", "pw", _http=nc)
    ad.probe_put("a" * 32)
    assert nc.nodes[PROBE]["data"] == b"a" * 32
    assert ad.probe_get() == "a" * 32
    puts = [rel for m, rel in nc.calls if m == "PUT"]
    assert puts[-1] == PROBE
    nc.calls.clear()
    for bad in ("../x", "x" * 31, "A" * 32, "a" * 33, "", None, 7, "a" * 31 + "/"):
        with pytest.raises(ValueError):
            ad.probe_put(bad)
    assert nc.calls == []


def test_probe_put_overwrites_and_never_deletes(tmp_path):
    nc = FakeNcTree()
    ad = WebDavFilesAdapter(URL, "memaix-proj", "pw", _http=nc)
    ad.probe_put("a" * 32)
    ad.probe_put("b" * 32)
    assert nc.count("DELETE") == 0
    assert ad.probe_get() == "b" * 32


def test_quota_info_reads_two_numbers_and_treats_negative_as_unknown():
    nc = FakeNcTree()
    ad = WebDavFilesAdapter(URL, "memaix-proj", "pw", _http=nc)
    nc.quota = ("1234", "5678")
    assert ad.quota_info() == {"used": 1234, "available": 5678}
    nc.quota = ("77", "-3")
    assert ad.quota_info() == {"used": 77, "available": None}
    nc.quota = ("junk", "-1")
    assert ad.quota_info() == {"used": None, "available": None}


def test_a_refused_probe_is_an_auth_error_after_one_request():
    nc = FakeNcTree()
    nc.status_for_all = 401
    ad = WebDavFilesAdapter(URL, "memaix-proj", "pw", _http=nc)
    with pytest.raises(dav.AuthRefused):
        ad.probe_put("a" * 32)
    assert len(nc.calls) == 1


# ------------------------------------------------------------------ the monitor: probe, state, calls


def test_a_healthy_tick_probes_once_and_stores_the_result(rig):
    assert rig.monitor.tick("proj") == fh.OK
    row = _row(rig)
    assert row["probe_ok"] == 1
    assert row["down_since"] is None
    assert row["quota_used"] == 0
    assert rig.nc.nodes[PROBE]["data"] == b"0" * 31 + b"1"
    assert rig.throttled == 3  # quota, write, read back: each behind the shared rate gate
    assert rig.sent == []


def test_the_next_ticks_cost_no_calls_until_the_probe_is_due(rig):
    rig.monitor.tick("proj")
    rig.nc.calls.clear()
    for _ in range(10):
        rig.advance(fh.TICK_S)
        assert rig.monitor.tick("proj") == fh.OK
    assert rig.nc.calls == []
    rig.advance(fh.PROBE_INTERVAL_S)
    rig.monitor.tick("proj")
    assert rig.nc.count("PUT") == 1
    assert rig.nc.count("DELETE") == 0


def test_a_probe_that_reads_back_something_else_is_a_problem(rig):
    rig.nc.put(PROBE, b"old")
    rig.nc.get_body_for[PROBE] = b"not what was written"
    assert rig.monitor.tick("proj") == fh.PROBE_WRITE
    row = _row(rig)
    assert row["probe_ok"] == 0
    assert row["kind"] == fh.PROBE_WRITE
    assert row["down_since"] is not None


def test_a_failing_probe_is_retried_every_minute_not_every_second(rig):
    rig.nc.status_for_put = 500
    rig.monitor.tick("proj")
    first = len(rig.nc.calls)
    rig.advance(fh.TICK_S)
    rig.monitor.tick("proj")
    assert len(rig.nc.calls) > first  # one more probe, a minute later
    rig.nc.calls.clear()
    rig.monitor.tick("proj")  # the same instant: nothing
    assert rig.nc.calls == []


def test_a_probe_that_works_again_clears_the_problem(rig):
    rig.nc.status_for_put = 500
    rig.monitor.tick("proj")
    rig.nc.status_for_put = None
    rig.advance(fh.TICK_S)
    assert rig.monitor.tick("proj") == fh.OK
    assert _row(rig)["down_since"] is None


def test_an_unreachable_storage_is_classified_without_its_text(rig):
    rig.nc.get_raise_for[PROBE] = ConnectionError("https://nc.example.com/remote.php/dav/files/memaix-proj/")
    assert rig.monitor.tick("proj") == fh.UNREACHABLE
    assert "nc.example.com" not in json.dumps(_row(rig))


def test_sync_failing_in_a_row_is_a_problem_and_costs_no_probe(rig):
    rig.manager._tree.update_state("proj", consecutive_failures=fh.DOWN_FAILURES)
    assert rig.monitor.tick("proj") == fh.STORAGE
    assert rig.nc.calls == []


# ------------------------------------------------------------------ never a second login after a refusal


def test_a_refused_probe_pauses_the_project_with_one_request_and_alarms_at_once(rig):
    rig.nc.status_for_all = 401
    assert rig.monitor.tick("proj") == fh.AUTH
    assert len(rig.nc.calls) == 1
    assert rig.manager.paused_reason("proj") == nc_sync.PAUSED_AUTH
    assert [s for s, _b in rig.sent]
    assert "auth" in rig.sent[0][1]
    for _ in range(5):
        rig.advance(fh.PROBE_INTERVAL_S)
        assert rig.monitor.tick("proj") == fh.AUTH
    assert len(rig.nc.calls) == 1  # not one more request, however long it takes
    assert len(rig.sent) == 1


def test_a_paused_project_is_not_probed_and_is_alarmed_once(rig):
    rig.manager.report_refusal("proj")
    assert rig.monitor.tick("proj") == fh.AUTH
    assert rig.nc.calls == []
    assert len(rig.sent) == 1
    rig.advance(fh.TICK_S)
    rig.monitor.tick("proj")
    assert len(rig.sent) == 1


def test_three_refusals_stop_everything_in_the_process_and_no_project_is_probed(rig):
    for name in ("a", "b", "c"):
        rig.manager.report_refusal(name)
    assert rig.manager.stopped()
    assert rig.monitor.tick("d") == fh.AUTH
    assert rig.nc.calls == []


# ------------------------------------------------------------------ the alarm


def test_an_ordinary_problem_alarms_after_five_minutes_not_before(rig):
    rig.nc.status_for_put = 500
    rig.monitor.tick("proj")
    for _ in range(4):
        rig.advance(fh.TICK_S)
        rig.monitor.tick("proj")
    assert rig.sent == []
    rig.advance(fh.ALERT_AFTER_S)
    rig.monitor.tick("proj")
    assert len(rig.sent) == 1


def test_the_alarm_names_the_project_and_the_class_and_nothing_else(rig):
    rig.nc.status_for_put = 500
    rig.nc.status_for_get = 500
    rig.monitor.tick("proj")
    rig.advance(fh.ALERT_AFTER_S + 1)
    rig.monitor.tick("proj")
    subject, body = rig.sent[0]
    text = subject + body
    assert "proj" in text
    assert fh.STORAGE in text
    for forbidden in ("nc.example.com", "memaix-proj", "remote.php", ".trash", "health.txt", "pw", "http"):
        assert forbidden not in text


def test_the_alarm_is_repeated_after_six_hours_and_a_recovery_is_announced(rig):
    rig.nc.status_for_put = 500
    rig.monitor.tick("proj")
    rig.advance(fh.ALERT_AFTER_S + 1)
    rig.monitor.tick("proj")
    assert len(rig.sent) == 1
    rig.advance(fh.REALERT_S - 120)
    rig.monitor.tick("proj")
    assert len(rig.sent) == 1
    rig.advance(300)
    rig.monitor.tick("proj")
    assert len(rig.sent) == 2
    rig.nc.status_for_put = None
    rig.advance(fh.TICK_S)
    assert rig.monitor.tick("proj") == fh.OK
    assert len(rig.sent) == 3
    assert "recovered" in (rig.sent[2][0] + rig.sent[2][1]).lower()
    rig.advance(fh.PROBE_INTERVAL_S)
    rig.monitor.tick("proj")
    assert len(rig.sent) == 3  # recovered is said once


def test_a_restart_does_not_repeat_an_alarm_already_sent(rig):
    rig.nc.status_for_put = 500
    rig.monitor.tick("proj")
    rig.advance(fh.ALERT_AFTER_S + 1)
    rig.monitor.tick("proj")
    assert len(rig.sent) == 1
    again = rig.new_monitor()
    rig.advance(fh.TICK_S)
    again.tick("proj")
    assert len(rig.sent) == 1


def test_without_a_channel_nothing_is_marked_sent_and_nothing_crashes(rig):
    rig.send_result = None  # not configured
    rig.manager.report_refusal("proj")
    assert rig.monitor.tick("proj") == fh.AUTH
    assert _row(rig)["alerted_at"] is None
    rig.send_result = True
    rig.advance(fh.ATTEMPT_SPACING_S + 1)
    rig.monitor.tick("proj")
    assert len(rig.sent) == 1
    assert _row(rig)["alerted_at"] is not None


def test_a_failing_channel_is_retried_later_not_every_minute(rig):
    rig.send_error = OSError("smtp down at smtp.example.com")
    rig.manager.report_refusal("proj")
    assert rig.monitor.tick("proj") == fh.AUTH
    calls = {"n": 0}
    real = rig._send

    def counting(subject, body):
        calls["n"] += 1
        return real(subject, body)

    rig.monitor._send = counting
    rig.advance(fh.TICK_S)
    rig.monitor.tick("proj")
    assert calls["n"] == 0  # too soon after the last attempt
    rig.send_error = None
    rig.advance(fh.ATTEMPT_SPACING_S)
    rig.monitor.tick("proj")
    assert calls["n"] == 1
    assert len(rig.sent) == 1


# ------------------------------------------------------------------ the report


def test_the_report_has_the_state_and_no_secret_and_makes_no_call(rig):
    rig.nc.quota = ("100", "900")
    rig.monitor.tick("proj")
    rig.nc.calls.clear()
    write_breaker.DEFAULT.record_failure("proj", auth=True)
    out = rig.monitor.report("proj")
    assert rig.nc.calls == []
    assert out["active"] is True
    assert out["storage"] == "up"
    assert out["quota"] == {"used": 100, "available": 900}
    assert out["probe"]["ok"] is True
    assert out["probe"]["age_s"] == 0
    assert out["write_breaker"]["open"] is True
    assert out["sync"]["paused_reason"] is None
    dumped = json.dumps(out)
    for forbidden in ("nc.example.com", "memaix-proj", "pw", "remote.php", ".trash", "health.txt", "://"):
        assert forbidden not in dumped


def test_the_report_of_a_paused_project_says_why(rig):
    rig.manager.report_refusal("proj")
    rig.monitor.tick("proj")
    out = rig.monitor.report("proj")
    assert out["storage"] == "down"
    assert out["kind"] == fh.AUTH
    assert out["sync"]["paused_reason"] == "auth"


def test_the_table_is_created_idempotently_and_touches_nothing_else(tmp_path):
    db = tmp_path / "index.db"
    fh.HealthStore(db)
    fh.HealthStore(db)
    with sqlite3.connect(db) as conn:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert "file_store_health" in tables
    assert "nc_tree" not in tables
    assert "nc_sync_state" not in tables


# ------------------------------------------------------------------ wired into the server: only active projects


@pytest.fixture()
def hub(env, tmp_path, monkeypatch):
    nc = FakeNcTree()
    nc.put("docs/a.md", "alpha text")
    reg = ConnectorRegistry()
    reg.register(ConnectorSpec(type="webdav", capability="files", auth="shared",
                               factory=lambda *a: WebDavFilesAdapter(URL, "memaix-proj", "pw", _http=nc)))
    monkeypatch.setattr(registry_mod, "_registry", reg)
    FileEventStore._clear_instances()
    monkeypatch.setenv("MEMAIX_FILE_EVENTS_DB", str(tmp_path / "events.db"))
    monkeypatch.setattr(nc_sync, "MIN_CALL_INTERVAL_S", 0.0)
    env.nc, env.db = nc, tmp_path / "index.db"
    return env


def _tables(db) -> set[str]:
    if not db.exists():
        return set()
    with sqlite3.connect(db) as conn:
        return {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}


@pytest.mark.parametrize("gate", [None, False, "true", 1, "yes"])
def test_the_gate_not_exactly_true_means_no_probe_and_no_table(hub, gate):
    hub.mark(**ACTIVE)
    hub.cfg.update({"file_store_routing": gate})
    assert server._file_health_tick("proj") == "off"
    assert hub.nc.calls == []
    assert "file_store_health" not in _tables(hub.db)


def test_a_flagged_but_not_active_project_is_not_probed(hub):
    hub.cfg.update(GATE_ON)
    hub.mark(single_file_store=True)
    assert server._file_health_tick("proj") == "off"
    assert hub.nc.calls == []
    assert "file_store_health" not in _tables(hub.db)


def test_a_broken_marker_is_not_probed(hub):
    hub.cfg.update(GATE_ON)
    hub.mark(single_file_store=True, file_store_active="yes")
    assert server._file_health_tick("proj") == "off"
    assert hub.nc.calls == []


def test_an_active_project_is_probed_through_the_server(hub):
    hub.cfg.update(GATE_ON)
    hub.mark(**ACTIVE)
    assert server._file_health_tick("proj") == fh.OK
    assert "file_store_health" in _tables(hub.db)
    assert hub.nc.nodes[PROBE]["data"]


def test_the_health_loop_is_registered_and_ticks_only_what_it_is_given():
    assert ("file_store", "health_enabled", server_http._file_store_health_loop) in server_http._BACKGROUND_LOOPS
    ticked: list[str] = []

    async def go():
        async def stop(_s):
            raise asyncio.CancelledError

        with pytest.raises(asyncio.CancelledError):
            await nc_sync.sync_loop(lambda: ["a"], ticked.append, sleep=stop, interval_s=fh.TICK_S)

    asyncio.run(go())
    assert ticked == ["a"]


# ------------------------------------------------------------------ the owner tool


def test_the_tool_needs_owner_and_asks_nothing_of_nextcloud(hub, monkeypatch):
    hub.cfg.update(GATE_ON)
    hub.mark(**ACTIVE)
    server._file_health_tick("proj")
    hub.nc.calls.clear()
    out = server.file_store_health("proj")
    assert out["active"] is True
    assert out["storage"] == "up"
    assert hub.nc.calls == []
    monkeypatch.setenv("MEMAIX_USER", "bob")
    with pytest.raises(AccessDenied):
        server.file_store_health("proj")


def test_the_tool_on_an_inactive_project_says_so_and_creates_nothing(hub):
    out = server.file_store_health("proj")
    assert out == {"active": False}
    assert hub.nc.calls == []
    assert "file_store_health" not in _tables(hub.db)
    assert "nc_tree" not in _tables(hub.db)


def test_the_tool_is_rate_limited(hub):
    hub.cfg.update(GATE_ON)
    hub.mark(**ACTIVE)
    for _ in range(60):  # the per-user quota of a minute
        server.file_store_health("proj")
    with pytest.raises(RuntimeError, match="rate_limited"):
        server.file_store_health("proj")


def test_the_report_counts_the_last_day_of_failed_events(hub):
    hub.cfg.update(GATE_ON)
    hub.mark(**ACTIVE)
    ev = server._get_file_events()
    ev.record(FileEvent(project="proj", user="alice", tool="files_write", op="write", path="/a.md", ok=False, cause="failed"))
    ev.record(FileEvent(project="proj", user="alice", tool="files_write", op="write", path="/b.md", ok=False, cause="uncertain"))
    ev.record(FileEvent(project="proj", user="alice", tool="files_write", op="write", path="/c.md", ok=True))
    out = server.file_store_health("proj")
    assert out["errors_24h"] == {"denied": 0, "uncertain": 1, "failed": 1}


# ------------------------------------------------------------------ the alarm channel


def test_no_alert_address_means_no_sender(monkeypatch):
    monkeypatch.setattr(server_http.config, "load", lambda: {"memaix": {}})
    assert fh.sender_from_config(server_http.config.load, lambda: None) is None
    monkeypatch.setattr(server_http.config, "load", lambda: {"memaix": {"file_store": {"alert_to": "x@example.com"}}})
    assert fh.sender_from_config(server_http.config.load, lambda: None) is None  # no project to send from


def test_the_sender_uses_the_email_channel_and_reports_whether_it_sent(monkeypatch):
    from memaix_gateway.notify import channels

    sent = []
    monkeypatch.setattr(channels.EmailChannel, "send", lambda self, subject, markdown, text: sent.append((self._to, self._project, subject, text)))
    monkeypatch.setattr(server_http.config, "load", lambda: {"memaix": {"file_store": {"alert_to": "ops@example.com", "alert_project": "proj"}}})
    monkeypatch.setattr(server, "_get_acl", lambda: object())
    send = fh.sender_from_config(server_http.config.load, lambda: None)
    assert send is not None
    assert send("subject", "body") is True
    assert sent == [("ops@example.com", "proj", "subject", "body")]
