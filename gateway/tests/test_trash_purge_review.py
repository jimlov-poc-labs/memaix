# SPDX-License-Identifier: AGPL-3.0-or-later
"""Trash phase 3, review round 1: the truth rule for "already gone", fixed text for a damaged record, the independent
24 h life of an approved request, a storage outage that never reached the storage, the error limit and back-off of the
automatic purge, the stale claim, the retry of purge_incomplete and the bidi-safe preview.
Every test here failed against the code before the review fixes."""

from __future__ import annotations

import asyncio
import http.client
import json
import logging
import os
import shutil
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest
import requests
from urllib3.exceptions import MaxRetryError, NameResolutionError, NewConnectionError, ProtocolError, SSLError

from memaix_gateway.outbox.execute import execute_pending
from memaix_gateway.safety.audit import AuditLog
from memaix_gateway.tools import trash_purge as tp
from tests.test_trash_purge import UTC_NOW, Rig, audit_rows

HOUR = timedelta(hours=1)
JUNK = "0-junk-value-77"  # a damaged database value (sorts before any real date, so the due-queries find it): never echoed back
NOT_THERE = "the object is not where the record says it is; nothing was deleted"
UNREACHABLE = "storage unreachable, nothing was deleted"
BAD_RECORD = "the trash record is inconsistent; nothing was deleted"
ACTIVE = "active"
PENDING = "pending"
INCOMPLETE = "purge_incomplete"
PURGING = "purging"
PURGED = "purged"
OLD_CLAIM = "2020-01-01T00:00:00Z"
AUDIT_TOOL = "trash_purge"
NO_DELETE_YET = "nothing was deleted"


@pytest.fixture()
def rig(tmp_path, monkeypatch):
    yield Rig(tmp_path, monkeypatch)
    AuditLog._clear_instances()


def purge(rig_, tid, *, vault=True, now=None, margin=timedelta(0), by="alice"):
    return tp.purge_trash_entry(
        rig_.trash, "p", tid, purged_by=by, vault_root=(lambda: rig_.vault) if vault else (lambda: None), nc_files=lambda: rig_.ad,
        now=now, margin=margin,
    )


def backends(rig_):
    return lambda _project: ((lambda: rig_.vault), (lambda: rig_.ad))


def auto(rig_, now=None, memory=None):
    rig_.projects["p"][tp.AUTO_FLAG] = True
    return tp.auto_purge_run(rig_.acl, rig_.trash, backends(rig_), rig_.audit, now, memory)


def empty_nc_entry(rig_, tid):
    for key in [k for k in [*rig_.nc.files, *rig_.nc.dirs] if k.startswith(".trash/" + rig_.unique_dir(tid))]:
        rig_.nc.files.pop(key, None)
        rig_.nc.dirs.discard(key)


def remove_vault_entry(rig_, tid):
    shutil.rmtree(rig_.vault / ".trash" / rig_.unique_dir(tid))  # a test helper acting on its own tmp vault


# =================================================================== 1: "already gone" is not "purged"

def test_an_active_vault_entry_whose_folder_is_missing_is_not_recorded_as_purged(rig):
    tid = rig.vault_entry()
    remove_vault_entry(rig, tid)
    with pytest.raises(ValueError) as raised:
        purge(rig, tid)
    assert str(raised.value) == NOT_THERE
    assert rig.row(tid)["status"] == ACTIVE


def test_a_changed_store_is_not_recorded_as_purged(rig):
    tid = rig.vault_entry()
    rig.set_row(tid, store="nextcloud")  # the record now points at the other store; the folder is still in the vault
    with pytest.raises(ValueError) as raised:
        purge(rig, tid, vault=False)
    assert str(raised.value) == NOT_THERE
    assert rig.row(tid)["status"] == ACTIVE
    assert rig.in_trash(tid)


def test_a_changed_path_is_not_recorded_as_purged(rig):
    tid = rig.vault_entry()
    row = rig.row(tid)
    real = rig.vault / ".trash" / rig.unique_dir(tid)
    other = "20200101T000000Z-" + tid
    rig.set_row(tid, trash_path=row["trash_path"].replace(rig.unique_dir(tid), other))
    with pytest.raises(ValueError) as raised:
        purge(rig, tid)
    assert str(raised.value) == NOT_THERE
    assert rig.row(tid)["status"] == ACTIVE
    assert real.exists()


def test_a_nextcloud_404_on_an_active_entry_is_not_recorded_as_purged(rig):
    tid = rig.nc_entry()
    empty_nc_entry(rig, tid)
    with pytest.raises(ValueError) as raised:
        purge(rig, tid, vault=False)
    assert str(raised.value) == NOT_THERE
    assert rig.row(tid)["status"] == ACTIVE


def test_a_pending_stale_entry_that_is_gone_goes_back_to_pending(rig):
    tid = rig.vault_entry()
    rig.set_row(tid, status=PENDING)
    remove_vault_entry(rig, tid)
    with pytest.raises(ValueError, match=NO_DELETE_YET):
        purge(rig, tid)
    assert rig.row(tid)["status"] == PENDING


@pytest.mark.parametrize("kind", ["file", "dir"])
def test_a_refused_delete_on_an_active_entry_that_is_not_there_is_not_recorded_as_purged(rig, kind):
    """The DELETE is refused (proxy, wrong account) and a look at the trash area finds nothing: not a completed purge."""
    tid = rig.nc_entry(kind=kind)
    empty_nc_entry(rig, tid)
    rig.nc.delete_status = 500
    with pytest.raises(ValueError):
        purge(rig, tid, vault=False)
    assert rig.row(tid)["status"] in (ACTIVE, INCOMPLETE)


@pytest.mark.parametrize("previous", [PURGING, INCOMPLETE])
def test_a_folder_that_is_gone_after_our_own_purge_began_is_recorded_as_purged(rig, previous):
    tid = rig.vault_entry()
    rig.set_row(tid, status=previous, claim_at=OLD_CLAIM)
    remove_vault_entry(rig, tid)
    purge(rig, tid)
    assert rig.row(tid)["status"] == PURGED


@pytest.mark.parametrize("previous", [PURGING, INCOMPLETE])
def test_a_nextcloud_entry_that_is_gone_after_our_own_purge_began_is_recorded_as_purged(rig, previous):
    tid = rig.nc_entry()
    rig.set_row(tid, status=previous, claim_at=OLD_CLAIM)
    empty_nc_entry(rig, tid)
    purge(rig, tid, vault=False)
    assert rig.row(tid)["status"] == PURGED


# =================================================================== 2: a damaged date never reaches a client

@pytest.mark.parametrize("column", ["deleted_at", "purge_after"])
def test_a_damaged_date_is_fixed_text_on_every_path(rig, column):
    tid = rig.vault_entry()
    rig.set_row(tid, **{column: JUNK})
    with pytest.raises(ValueError) as asked:
        rig.ask(tid)
    with pytest.raises(ValueError) as executed:
        tp.execute_trash_purge(
            rig.acl, "p", tid, approved_by="alice", expires_at=(datetime.now(timezone.utc) + HOUR).isoformat(),
            created_at=datetime.now(timezone.utc).isoformat(), trash=rig.trash, vault_root=lambda: rig.vault, nc_files=lambda: rig.ad,
        )
    with pytest.raises(ValueError) as direct:
        purge(rig, tid)
    for raised in (asked, executed, direct):
        assert JUNK not in str(raised.value)
        assert "time data" not in str(raised.value)
    assert str(direct.value) == BAD_RECORD
    assert rig.in_trash(tid)
    assert rig.row(tid)["status"] == ACTIVE


@pytest.mark.parametrize("column", ["deleted_at", "purge_after"])
def test_a_damaged_date_in_the_database_is_fixed_text_in_the_audit_of_an_auto_purge(rig, column):
    tid = rig.vault_entry(age_days=60)
    rig.set_row(tid, **{column: JUNK})
    assert auto(rig) == 0
    rows = audit_rows(rig, AUDIT_TOOL)
    assert [r["detail"] for r in rows] == [BAD_RECORD]
    assert JUNK not in json.dumps(rows)
    assert rig.in_trash(tid)


def test_a_damaged_date_through_the_approval_route_is_fixed_text(rig):
    tid = rig.vault_entry()
    action = rig.ask(tid)["action_id"]
    rig.set_row(tid, deleted_at=JUNK)
    resp = rig.approve(action)
    assert JUNK not in resp.text
    assert "time data" not in resp.text
    assert JUNK not in json.dumps(rig.queue.get(action))
    assert rig.in_trash(tid)


def test_the_age_check_itself_is_fixed_text(rig):
    with pytest.raises(ValueError) as raised:
        tp.earliest_purge({"purge_after": JUNK, "deleted_at": "2026-01-01T00:00:00Z"})
    assert str(raised.value) == BAD_RECORD
    with pytest.raises(ValueError) as missing:
        tp.earliest_purge({"deleted_at": "2026-01-01T00:00:00Z"})
    assert str(missing.value) == BAD_RECORD


# =================================================================== 3: the request's life is bounded by created_at too

def _execute(rig_, tid, **times):
    return tp.execute_trash_purge(
        rig_.acl, "p", tid, approved_by="alice", trash=rig_.trash, vault_root=lambda: rig_.vault, nc_files=lambda: rig_.ad, **times,
    )


def _iso(delta):
    return (datetime.now(timezone.utc) + delta).isoformat()


@pytest.mark.parametrize(
    "created",
    [None, "", "not a date", "2026-01-01T00:00:00", -25 * HOUR, 2 * HOUR],
    ids=["missing", "empty", "odd", "naive", "older_than_24h", "in_the_future"],
)
def test_the_executor_needs_a_sane_created_at_even_when_expires_at_is_far_away(rig, created):
    tid = rig.vault_entry()
    stamp = _iso(created) if isinstance(created, timedelta) else created
    with pytest.raises(ValueError, match="expired or is not valid"):
        _execute(rig, tid, expires_at="9999-12-31T00:00:00+00:00", created_at=stamp)
    assert rig.in_trash(tid)
    assert rig.row(tid)["status"] == ACTIVE


def test_the_executor_without_created_at_is_refused(rig):
    tid = rig.vault_entry()
    with pytest.raises(ValueError, match="expired or is not valid"):
        _execute(rig, tid, expires_at=_iso(HOUR))
    assert rig.in_trash(tid)


def test_a_fresh_request_still_runs(rig):
    tid = rig.vault_entry()
    assert _execute(rig, tid, expires_at=_iso(HOUR), created_at=_iso(-HOUR))["purged"] is True
    assert not rig.in_trash(tid)


def test_execute_pending_passes_created_at_to_the_purge_executor_only():
    seen = {}

    def fake(acl, user, project, trash_id, **kw):
        seen.update(kw)
        return {}

    action = {
        "tool": AUDIT_TOOL, "memaix_user": "u", "project": "p", "args": {"trash_id": "a" * 16}, "decided_by": "d",
        "expires_at": "E", "created_at": "C",
    }
    execute_pending(None, action, tools={AUDIT_TOOL: fake})
    assert seen == {"_approved_by": "d", "_expires_at": "E", "_created_at": "C", "_confirmed": True}
    seen.clear()
    execute_pending(None, {**action, "tool": "email_send"}, tools={"email_send": fake})
    assert seen == {"_confirmed": True}


def test_the_whole_approval_flow_still_purges(rig):
    tid = rig.vault_entry()
    _action, resp = rig.request_and_approve(tid)
    assert resp.json()["ok"] is True
    assert rig.row(tid)["status"] == PURGED


def test_a_forged_expiry_does_not_revive_a_request_older_than_24_hours(rig):
    tid = rig.vault_entry()
    action = rig.ask(tid)["action_id"]
    old = (datetime.now(timezone.utc) - 25 * HOUR).isoformat()
    with sqlite3.connect(rig.queue._path) as conn:
        conn.execute("UPDATE pending_actions SET created_at=?, expires_at=?", (old, "9999-12-31T00:00:00+00:00"))
    resp = rig.approve(action)
    assert resp.json()["ok"] is False
    assert rig.in_trash(tid)
    assert rig.row(tid)["status"] == ACTIVE


# =================================================================== 4: a storage that cannot be reached

def _never_connected():
    return requests.ConnectionError(MaxRetryError(None, "u", NewConnectionError(None, "no route https://h/x")))


def _aborted_after_sending():
    return requests.ConnectionError(ProtocolError("Connection aborted.", http.client.RemoteDisconnected("closed")))


def _name_not_resolved():
    return requests.ConnectionError(MaxRetryError(None, "u", NameResolutionError("h", None, "no such host https://h/x")))


def _ssl_after_the_request_went_out():
    return requests.exceptions.SSLError(MaxRetryError(None, "u", SSLError("TLS alert after the request https://h/x")))


NEVER_SENT = [
    _never_connected,
    _name_not_resolved,
    lambda: requests.ConnectTimeout("connect timed out https://h/remote.php"),
    lambda: ConnectionRefusedError("refused https://h"),
]
MAYBE_SENT = [
    _ssl_after_the_request_went_out,
    lambda: requests.ConnectionError("down https://h/remote.php"),
    lambda: requests.exceptions.ProxyError("proxy https://h"),
    lambda: requests.ReadTimeout("read timed out https://h/remote.php"),
    _aborted_after_sending,
    lambda: ConnectionResetError("reset https://h"),
    lambda: TimeoutError("timed out"),
]


@pytest.mark.parametrize("make", NEVER_SENT)
@pytest.mark.parametrize("kind", ["file", "dir"])
def test_a_connection_that_never_came_through_leaves_the_entry_as_it_was(rig, make, kind):
    tid = rig.nc_entry(kind=kind)
    rig.nc.delete_raises = make()
    with pytest.raises(tp.StorageUnreachable) as raised:
        purge(rig, tid, vault=False)
    assert str(raised.value) == UNREACHABLE
    assert "http" not in str(raised.value)
    assert "remote.php" not in str(raised.value)
    assert rig.row(tid)["status"] == ACTIVE
    assert rig.row(tid)["claim_at"] is None


@pytest.mark.parametrize("make", MAYBE_SENT)
def test_an_answer_that_did_not_come_back_after_sending_may_have_deleted(rig, make):
    tid = rig.nc_entry(kind="dir")
    rig.nc.delete_raises = make()
    with pytest.raises(ValueError, match="half way") as raised:
        purge(rig, tid, vault=False)
    assert not isinstance(raised.value, tp.StorageUnreachable)
    assert rig.row(tid)["status"] == INCOMPLETE


def test_an_outage_on_a_purge_incomplete_entry_keeps_it_purge_incomplete(rig):
    tid = rig.nc_entry()
    rig.set_row(tid, status=INCOMPLETE)
    rig.nc.delete_raises = _never_connected()
    with pytest.raises(tp.StorageUnreachable):
        purge(rig, tid, vault=False)
    assert rig.row(tid)["status"] == INCOMPLETE


def test_the_adapter_names_the_never_sent_failure_without_a_url(rig):
    rig.nc.delete_raises = _never_connected()
    with pytest.raises(tp.TransportError) as raised:
        rig.ad.purge_trash(".trash/20260101T120000Z-0123456789abcdef")
    assert type(raised.value).__name__ == "Unreachable"
    assert str(raised.value) == "storage unreachable"


def test_an_outage_aborts_the_projects_auto_purge_after_one_try_and_does_not_lock_anything(rig, caplog):
    ids = [rig.nc_entry(f"d/f{i}.md", age_days=20) for i in range(3)]
    rig.nc.delete_raises = _never_connected()
    caplog.set_level(logging.WARNING)
    assert auto(rig) == 0
    assert [rig.row(t)["status"] for t in ids] == [ACTIVE] * 3
    rows = audit_rows(rig, AUDIT_TOOL)
    assert len(rows) == 1  # it stopped at the first entry
    assert rows[0]["detail"] == UNREACHABLE
    assert "unreachable" in caplog.text
    rig.nc.delete_raises = None
    assert auto(rig) == 3  # no back-off after an outage: the storage was the problem, not the entries
    assert [rig.row(t)["status"] for t in ids] == [PURGED] * 3


# =================================================================== 5: error limit and back-off of the automatic purge

def _break(rig_, tid):
    rig_.set_row(tid, trash_path=JUNK)


def test_55_broken_entries_do_not_starve_a_healthy_younger_one_and_do_not_flood_the_audit(rig):
    broken = [rig.vault_entry(f"b{i}.md", age_days=40) for i in range(55)]
    for tid in broken:
        _break(rig, tid)
    healthy = rig.vault_entry("good.md", age_days=16)
    memory: dict = {}
    base = UTC_NOW()
    purged_at_run = None
    for step in range(30):  # hourly ticks, well past the 6 h back-off
        before = len(audit_rows(rig, AUDIT_TOOL))
        auto(rig, base + step * HOUR, memory)
        assert len(audit_rows(rig, AUDIT_TOOL)) - before <= tp.AUTO_MAX_ERRORS + 1
        if purged_at_run is None and rig.row(healthy)["status"] == PURGED:
            purged_at_run = step
    assert purged_at_run is not None
    assert purged_at_run <= 12  # 55 broken / 5 per run, then the healthy one
    assert all(rig.row(t)["status"] == ACTIVE for t in broken)


def test_a_failed_entry_is_not_tried_again_within_six_hours(rig):
    tid = rig.vault_entry(age_days=40)
    _break(rig, tid)
    memory: dict = {}
    base = UTC_NOW()
    auto(rig, base, memory)
    first = len(audit_rows(rig, AUDIT_TOOL))
    auto(rig, base + 5 * HOUR, memory)
    assert len(audit_rows(rig, AUDIT_TOOL)) == first
    auto(rig, base + 7 * HOUR, memory)
    assert len(audit_rows(rig, AUDIT_TOOL)) == first + 1


def test_the_error_limit_stops_a_project_after_five_failures_in_one_run(rig):
    for i in range(8):
        _break(rig, rig.vault_entry(f"e{i}.md", age_days=40))
    auto(rig, None, {})
    assert len(audit_rows(rig, AUDIT_TOOL)) == tp.AUTO_MAX_ERRORS


def test_the_loop_keeps_one_memory_between_ticks(rig, monkeypatch):
    seen = []
    monkeypatch.setattr(tp, "auto_purge_run", lambda *a, **k: seen.append(a[5] if len(a) > 5 else k.get("memory")) or 0)

    async def go():
        task = asyncio.create_task(
            tp.auto_purge_loop(
                lambda: rig.acl, lambda: rig.trash, lambda acl, p: ((lambda: rig.vault), (lambda: rig.ad)), lambda: rig.audit, tick_seconds=0,
            )
        )
        for _ in range(50):
            await asyncio.sleep(0.01)
            if len(seen) >= 2:
                break
        task.cancel()

    asyncio.run(go())
    assert len(seen) >= 2
    assert seen[0] is seen[1]
    assert seen[0] is not None


# =================================================================== 6: a stale claim that fails cleanly

def test_a_clean_failure_from_an_old_purging_claim_is_purge_incomplete_not_purging(rig):
    tid = rig.vault_entry()
    rig.set_row(tid, status=PURGING, claim_at=OLD_CLAIM)
    with pytest.raises(ValueError, match="the vault is not available"):
        tp.purge_trash_entry(rig.trash, "p", tid, purged_by="alice", vault_root=lambda: rig.tmp / "gone", nc_files=lambda: None)
    row = rig.row(tid)
    assert row["status"] == INCOMPLETE
    assert row["claim_at"] is None


def test_the_store_settles_an_old_claim_as_purge_incomplete(rig):
    tid = rig.vault_entry()
    rig.set_row(tid, status=PURGING, claim_at=OLD_CLAIM)
    previous, stamp = rig.trash.claim_purge("p", tid, UTC_NOW())
    assert previous == PURGING
    assert rig.trash.settle_purge("p", tid, stamp, incomplete=False, previous=previous)
    assert rig.row(tid)["status"] == INCOMPLETE


# =================================================================== 7: purge_incomplete is retried by the automatic purge

def test_auto_purge_retries_a_purge_incomplete_entry(rig):
    tid = rig.vault_entry(age_days=60)
    rig.set_row(tid, status=INCOMPLETE)
    assert auto(rig) == 1
    assert rig.row(tid)["status"] == PURGED
    assert not rig.in_trash(tid)


def test_auto_purge_keeps_the_margin_for_purge_incomplete_entries(rig):
    tid = rig.vault_entry(age_days=14)  # due, but not yet 24 h past the 14 days
    rig.set_row(tid, status=INCOMPLETE)
    assert auto(rig) == 0
    assert rig.row(tid)["status"] == INCOMPLETE


def test_auto_purge_retries_a_purge_incomplete_entry_only_where_the_flag_is_on(rig):
    tid = rig.vault_entry(age_days=60)
    rig.set_row(tid, status=INCOMPLETE)
    assert tp.auto_purge_run(rig.acl, rig.trash, backends(rig), rig.audit) == 0
    assert rig.row(tid)["status"] == INCOMPLETE


# =================================================================== 9: a bidi-safe preview

BIDI = "‮‪⁦⁩"


def test_bidi_controls_in_the_path_are_replaced_in_the_preview_but_not_in_the_record(rig):
    tid = rig.vault_entry(rel=f"docs/a{BIDI}.md")
    out = rig.ask(tid)
    text = rig.queue.get(out["action_id"])["preview"]
    for char in BIDI:
        assert char not in text
        assert char not in out["preview"]["original_path"]
    assert "<U+202E>" in out["preview"]["original_path"]
    assert "<U+2069>" in text
    assert BIDI in rig.row(tid)["original_path"]  # the stored record, and so the delete path, is unchanged
    assert os.path.isdir(rig.vault / ".trash" / rig.unique_dir(tid))
