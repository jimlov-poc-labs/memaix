# SPDX-License-Identifier: AGPL-3.0-or-later
"""Optional automatic trash purge (acl.yaml `trash_auto_purge: true`, off by default): the flag, the clock with its
24 h margin, the cap of 50 per run, isolation between entries and projects, and the background loop."""

from __future__ import annotations

import asyncio
import logging
import sqlite3
from datetime import timedelta

import pytest

from memaix_gateway import server, server_http, trash_store
from memaix_gateway.safety.audit import AuditLog
from memaix_gateway.tools import trash_purge as tp
from memaix_gateway.tools import vault_purge as vp
from tests.test_trash_purge import MARK, UTC_NOW, Rig, audit_rows

HOUR = timedelta(hours=1)


@pytest.fixture()
def rig(tmp_path, monkeypatch):
    yield Rig(tmp_path, monkeypatch)
    AuditLog._clear_instances()


def backends(rig_):
    return lambda project: ((lambda: rig_.vault if project == "p" else rig_.tmp / "w"), (lambda: rig_.ad))


def run(rig_, now=None):
    return tp.auto_purge_run(rig_.acl, rig_.trash, backends(rig_), rig_.audit, now)


def flag(rig_, value, project="p"):
    rig_.projects[project][tp.AUTO_FLAG] = value


def age_hours(rig_, tid, hours):
    """The entry was deleted *hours* ago (so purge_after was hours - 14 d ago)."""
    deleted = UTC_NOW() - timedelta(hours=hours)
    with sqlite3.connect(rig_.trash._path) as conn:
        conn.execute(
            "UPDATE trash SET deleted_at=?, purge_after=? WHERE id=?",
            (trash_store._iso(deleted), trash_store._iso(deleted + timedelta(days=14)), tid),
        )


def test_it_is_off_by_default(rig):
    tid = rig.vault_entry(age_days=400)
    assert run(rig) == 0
    assert rig.in_trash(tid)
    assert rig.row(tid)["status"] == "active"
    assert audit_rows(rig, "trash_purge") == []


@pytest.mark.parametrize("value", [False, None, "true", "True", "yes", "on", 1, 1.0, "1", [True], {"a": 1}, [], "", 0])
def test_anything_but_a_real_true_is_off(rig, value):
    flag(rig, value)
    tid = rig.vault_entry(age_days=400)
    assert tp.auto_purge_enabled(rig.acl, "p") is False
    assert run(rig) == 0
    assert rig.in_trash(tid)


def test_a_real_true_switches_it_on(rig):
    flag(rig, True)
    assert tp.auto_purge_enabled(rig.acl, "p") is True
    tid = rig.vault_entry(age_days=400)
    assert run(rig) == 1
    assert not rig.in_trash(tid)


def test_a_flag_of_the_wrong_type_is_logged_at_start_and_stays_off(rig, caplog):
    flag(rig, "true")
    flag(rig, False, "q")
    caplog.set_level(logging.WARNING)
    assert tp.warn_about_bad_flags(rig.acl) == ["p"]
    assert any("trash_auto_purge" in r.getMessage() and "OFF" in r.getMessage() and " p " in r.getMessage() for r in caplog.records)
    caplog.clear()
    flag(rig, True)
    assert tp.warn_about_bad_flags(rig.acl) == []
    assert not caplog.records


def test_it_waits_14_days_plus_24_hours(rig):
    flag(rig, True)
    early = rig.vault_entry("early.md")
    edge = rig.vault_entry("edge.md")
    late = rig.vault_entry("late.md")
    now = UTC_NOW()
    age_hours(rig, early, 14 * 24 + 23)  # due for 23 h: inside the margin
    age_hours(rig, edge, 14 * 24 + 24)  # due for exactly 24 h
    age_hours(rig, late, 14 * 24 + 25)
    assert run(rig, now) == 2
    assert rig.in_trash(early)
    assert not rig.in_trash(edge)
    assert not rig.in_trash(late)
    assert rig.row(early)["status"] == "active"


def test_a_shortened_purge_after_is_not_trusted_by_auto_purge_either(rig):
    flag(rig, True)
    tid = rig.vault_entry(age_days=5)
    rig.set_row(tid, purge_after=trash_store._iso(UTC_NOW() - 30 * 24 * HOUR))
    assert run(rig) == 0
    assert rig.in_trash(tid)


def test_it_purges_at_most_50_per_run(rig):
    flag(rig, True)
    ids = [rig.vault_entry(f"f{i}.md") for i in range(60)]
    assert tp.AUTO_BATCH == 50
    assert run(rig) == 50
    assert len([t for t in ids if rig.row(t)["status"] == "purged"]) == 50
    assert run(rig) == 10
    assert all(rig.row(t)["status"] == "purged" for t in ids)


def test_the_cap_is_shared_by_all_projects(rig):
    flag(rig, True)
    flag(rig, True, "q")
    ids = [rig.vault_entry(f"p{i}.md") for i in range(30)] + [rig.vault_entry(f"q{i}.md", user="alice", project="q") for i in range(30)]
    assert run(rig) == 50
    assert len([t for t in ids if rig.row(t)["status"] == "purged"]) == 50


def test_a_project_without_the_flag_is_not_touched(rig):
    flag(rig, True)
    other = rig.vault_entry("o.md", user="alice", project="q")
    mine = rig.vault_entry("m.md")
    assert run(rig) == 1
    assert rig.row(other)["status"] == "active"
    assert (rig.tmp / "w" / ".trash" / rig.unique_dir(other)).exists()
    assert rig.row(mine)["status"] == "purged"


def test_a_purge_that_raises_does_not_stop_the_run(rig, monkeypatch):
    flag(rig, True)
    first = rig.vault_entry("a.md", age_days=40)
    second = rig.vault_entry("b.md", age_days=30)
    third = rig.vault_entry("c.md", age_days=20)
    real = vp.purge_entry

    def sometimes(root, unique):
        if unique == rig.unique_dir(first):
            raise RuntimeError(f"/srv/{MARK}")
        return real(root, unique)

    monkeypatch.setattr(vp, "purge_entry", sometimes)
    assert run(rig) == 2
    assert [rig.row(t)["status"] for t in (first, second, third)] == ["purge_incomplete", "purged", "purged"]
    rows = audit_rows(rig, "trash_purge")
    assert sorted(r["ok"] for r in rows) == [False, True, True]
    assert all(r["user"] == "system:auto-purge" for r in rows)
    assert all(MARK not in r["detail"] and "/srv" not in r["detail"] for r in rows)


def test_a_failure_in_the_candidate_query_does_not_raise(rig, monkeypatch):
    flag(rig, True)
    monkeypatch.setattr(type(rig.trash), "auto_purge_candidates", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("db")))
    assert run(rig) == 0


def test_a_failing_audit_does_not_stop_the_run(rig):
    flag(rig, True)
    ids = [rig.vault_entry(f"f{i}.md") for i in range(2)]

    class BrokenAudit:
        def log(self, *a, **k):
            raise OSError("disk full")

    assert tp.auto_purge_run(rig.acl, rig.trash, backends(rig), BrokenAudit()) == 2
    assert all(rig.row(t)["status"] == "purged" for t in ids)


def test_purged_by_audit_and_the_row(rig):
    flag(rig, True)
    tid = rig.vault_entry()
    run(rig)
    row = rig.row(tid)
    assert (row["status"], row["purged_by"]) == ("purged", "system:auto-purge")
    assert row["purged_at"]
    audited = audit_rows(rig, "trash_purge")
    assert [(r["user"], r["project"], r["ok"], r["detail"]) for r in audited] == [("system:auto-purge", "p", True, "")]


def test_only_active_pending_stale_and_purge_incomplete_entries_are_auto_purged(rig):
    flag(rig, True)
    kinds = {name: rig.vault_entry(f"{name}.md", age_days=60) for name in ("active", "pending", "incomplete", "restoring", "purged", "purging")}
    for name in ("pending", "incomplete", "restoring", "purged", "purging"):
        rig.set_row(kinds[name], status={"incomplete": "purge_incomplete"}.get(name, name), claim_at=trash_store._iso(UTC_NOW()))
    assert run(rig) == 3  # purge_incomplete is retried too (review round 1); restoring, purged and a fresh purging claim are not
    assert [rig.row(kinds[n])["status"] for n in kinds] == ["purged", "purged", "purged", "restoring", "purged", "purging"]


def test_auto_purge_never_touches_nextcloud_without_a_flag_and_deletes_one_folder_with_it(rig):
    tid = rig.nc_entry(age_days=40)
    assert run(rig) == 0
    flag(rig, True)
    assert run(rig) == 1
    deletes = [c[1] for c in rig.nc.calls if c[0] == "DELETE" and "/ocs/" not in c[1]]
    assert deletes == ["https://h/remote.php/dav/files/u/.trash/" + rig.unique_dir(tid)]


def test_it_re_validates_like_a_manual_purge(rig):
    flag(rig, True)
    tid = rig.vault_entry(age_days=40)
    rig.set_row(tid, trash_path=".trash/../../x")
    assert run(rig) == 0
    assert rig.row(tid)["status"] == "active"
    assert [r["detail"] for r in audit_rows(rig, "trash_purge")] == ["the trash record is inconsistent; nothing was deleted"]


def test_auto_purge_has_no_outbox_and_no_request(rig):
    flag(rig, True)
    rig.vault_entry(age_days=40)
    run(rig)
    assert rig.queue.list(["p"]) == []


# ------------------------------------------------------------------ the loop

def test_the_loop_survives_a_failing_tick_and_keeps_going(rig, monkeypatch):
    flag(rig, True)
    calls = []

    def flaky(acl, trash, backends_, audit, now, memory):
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("boom")
        return 0

    monkeypatch.setattr(tp, "auto_purge_run", flaky)

    async def go():
        task = asyncio.create_task(
            tp.auto_purge_loop(lambda: rig.acl, lambda: rig.trash, lambda acl, project: (None, None), lambda: rig.audit, tick_seconds=0)
        )
        for _ in range(200):
            await asyncio.sleep(0.01)
            if len(calls) >= 3:
                break
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(go())
    assert len(calls) >= 3


def test_the_loop_purges_and_warns_once(rig, caplog):
    flag(rig, True)
    flag(rig, "yes", "q")
    caplog.set_level(logging.WARNING)
    tid = rig.vault_entry(age_days=40)
    other = rig.vault_entry("o.md", user="alice", project="q", age_days=40)
    seen = []

    def backends_for(acl, project):
        seen.append(project)
        return (lambda: rig.vault), (lambda: rig.ad)

    async def go():
        task = asyncio.create_task(tp.auto_purge_loop(lambda: rig.acl, lambda: rig.trash, backends_for, lambda: rig.audit, tick_seconds=0))
        for _ in range(300):
            await asyncio.sleep(0.01)
            if rig.row(tid)["status"] == "purged":
                break
        await asyncio.sleep(0.05)
        task.cancel()

    asyncio.run(go())
    assert rig.row(tid)["status"] == "purged"
    assert rig.row(other)["status"] == "active"
    assert len([r for r in caplog.records if "trash_auto_purge" in r.getMessage()]) == 1


def test_the_loop_is_installed_and_every_hour(rig):
    assert ("trash", "auto_purge_enabled", server_http._trash_auto_purge_loop) in server_http._BACKGROUND_LOOPS
    assert tp.DEFAULT_TICK_SECONDS == 3600
    assert tp.AUTO_MARGIN == timedelta(hours=24)
    assert tp.SYSTEM_PURGER == "system:auto-purge"


def test_the_loop_factory_builds_a_coroutine(rig, monkeypatch):
    monkeypatch.setattr(server, "_acl", rig.acl)
    coro = server_http._trash_auto_purge_loop()
    assert asyncio.iscoroutine(coro)
    coro.close()


def test_the_example_config_documents_the_flag():
    from pathlib import Path

    text = (Path(__file__).resolve().parents[2] / "config" / "acl.example.yaml").read_text()
    assert "#   trash_auto_purge: true" in text
    assert "AV om raden saknas" in text
