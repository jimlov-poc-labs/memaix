# SPDX-License-Identifier: AGPL-3.0-or-later
"""The kollegarelä queue: conditional atomic transitions, leases, caps, idempotency, TTL."""

from __future__ import annotations

import stat
import threading
import time

import pytest

from memaix_gateway.kollega import loop
from memaix_gateway.kollega import store as ks
from memaix_gateway.kollega.policy import KollegaConfig
from memaix_gateway.kollega.store import KollegaError, KollegaStore, hash_token

T0 = 1_800_000_000.0
KW = {"max_open": 2, "daily_cap": 50}


@pytest.fixture()
def store(tmp_path):
    return KollegaStore.for_path(tmp_path / "k.db")


def put(store, question="q", topic="t", owner="jimmy", idem=None, now=T0, **kw):
    return store.enqueue(owner, topic, None, question, idem, now=now, **{**KW, **kw})


def row(store, job_id):
    import sqlite3

    c = sqlite3.connect(store.path)
    c.row_factory = sqlite3.Row
    try:
        return c.execute("SELECT * FROM kollega_jobs WHERE id=?", (job_id,)).fetchone()
    finally:
        c.close()


def test_file_is_private(store):
    assert stat.S_IMODE(store.path.stat().st_mode) == 0o600


def test_roundtrip_and_owner_scoping(store):
    job = put(store)
    assert store.get(job["id"], "jimmy", T0)["status"] == "queued"
    assert store.get(job["id"], "someone-else", T0) is None


@pytest.mark.parametrize("bad", ["", "A" * 32, "g" * 32, "a" * 31, "a" * 33, "a" * 32 + "\n", "../" + "a" * 29])
def test_get_rejects_non_32_hex_ids(store, bad):
    assert store.get(bad, "jimmy") is None


def test_claim_hands_out_once_across_threads(store):
    put(store)
    wins = []

    def go(i):
        wins.append(store.claim(hash_token(f"tok{i}"), now=T0 + 1))

    threads = [threading.Thread(target=go, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len([w for w in wins if w is not None]) == 1


def test_claim_is_one_job_at_a_time_and_token_is_stored_hashed(store):
    a, b = put(store, now=T0), put(store, now=T0 + 1)
    first = store.claim(hash_token("secret-token-1"), now=T0 + 2)
    assert first["id"] == a["id"]
    assert store.claim(hash_token("secret-token-2"), now=T0 + 3) is None
    assert row(store, a["id"])["claim_hash"] == hash_token("secret-token-1")
    assert "secret-token-1" not in str(tuple(row(store, a["id"])))
    assert store.get(b["id"], "jimmy")["status"] == "queued"


def test_stale_queued_job_is_never_claimed(store):
    put(store)
    assert store.claim(hash_token("x"), now=T0 + ks.QUEUED_TTL_S + 1) is None


def test_complete_once_replay_and_conflicts(store):
    job = put(store)
    store.claim(hash_token("tok-aaaa1"), now=T0)
    with pytest.raises(KollegaError):
        store.complete(job["id"], hash_token("wrong-tok1"), ok=True, answer="a", err=None, now=T0 + 1)
    assert store.complete(job["id"], hash_token("tok-aaaa1"), ok=True, answer="svar", err=None, now=T0 + 1) == "ok"
    assert store.complete(job["id"], hash_token("tok-aaaa1"), ok=True, answer="svar", err=None, now=T0 + 2) == "replay"
    with pytest.raises(KollegaError):
        store.complete(job["id"], hash_token("tok-aaaa1"), ok=True, answer="ANNAT", err=None, now=T0 + 3)
    assert store.get(job["id"], "jimmy", T0 + 4)["answer"] == "svar"


def test_replay_needs_the_right_token_too(store):
    job = put(store)
    store.claim(hash_token("tok-aaaa1"), now=T0)
    store.complete(job["id"], hash_token("tok-aaaa1"), ok=True, answer="svar", err=None, now=T0 + 1)
    with pytest.raises(KollegaError):  # same answer, other token: never a replay
        store.complete(job["id"], hash_token("wrong-tok1"), ok=True, answer="svar", err=None, now=T0 + 2)


def test_complete_after_lease_expired_is_refused(store):
    job = put(store)
    store.claim(hash_token("tok-aaaa1"), now=T0)
    with pytest.raises(KollegaError):
        store.complete(job["id"], hash_token("tok-aaaa1"), ok=True, answer="late", err=None, now=T0 + ks.LEASE_S + 1)


def test_complete_unclaimed_job_is_refused(store):
    job = put(store)
    with pytest.raises(KollegaError):
        store.complete(job["id"], hash_token("anything1"), ok=True, answer="x", err=None, now=T0)


def test_heartbeat_extends_lease_but_not_past_hard_deadline(store):
    job = put(store)
    store.claim(hash_token("tok-aaaa1"), now=T0)
    assert store.heartbeat(job["id"], hash_token("tok-aaaa1"), now=T0 + 100)
    assert row(store, job["id"])["lease_until"] == T0 + 100 + ks.LEASE_S
    assert not store.heartbeat(job["id"], hash_token("wrong-tok1"), now=T0 + 110)
    t = T0 + 100
    while t < T0 + ks.HARD_DEADLINE_S - 10:
        t += 100
        store.heartbeat(job["id"], hash_token("tok-aaaa1"), now=t)
    assert row(store, job["id"])["lease_until"] <= T0 + ks.HARD_DEADLINE_S
    assert not store.heartbeat(job["id"], hash_token("tok-aaaa1"), now=T0 + ks.HARD_DEADLINE_S + 1)


def test_heartbeat_keeps_busy_worker_alive_job_survives_sweep(store):
    job = put(store)
    store.claim(hash_token("tok-aaaa1"), now=T0)
    store.heartbeat(job["id"], hash_token("tok-aaaa1"), now=T0 + 100)
    store.sweep(now=T0 + 150)
    assert store.get(job["id"], "jimmy")["status"] == "claimed"
    store.sweep(now=T0 + 100 + ks.LEASE_S + 1)
    out = store.get(job["id"], "jimmy")
    assert (out["status"], out["err"]) == ("failed", "worker_timeout")


def test_caps_open_jobs_and_daily(store):
    put(store)
    put(store)
    with pytest.raises(KollegaError, match="queue_full"):
        put(store)
    s2 = KollegaStore.for_path(store.path.parent / "k2.db")
    put(s2, max_open=99, daily_cap=2)
    put(s2, max_open=99, daily_cap=2)
    with pytest.raises(KollegaError, match="daily_cap"):
        put(s2, max_open=99, daily_cap=2)
    put(s2, max_open=99, daily_cap=2, now=T0 + 86400 * 2)  # next day: fresh


def test_caps_hold_under_concurrent_enqueue(store):
    results = []

    def go():
        try:
            put(store, max_open=2)
            results.append("ok")
        except KollegaError:
            results.append("full")

    threads = [threading.Thread(target=go) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert results.count("ok") == 2


def test_idempotency_is_for_queueing_only(store):
    a = put(store, idem="k1")
    b = put(store, idem="k1")
    assert (b["id"], b["replayed"]) == (a["id"], True)
    store.claim(hash_token("tok-aaaa1"), now=T0)
    store.complete(a["id"], hash_token("tok-aaaa1"), ok=True, answer="hemligt svar", err=None, now=T0 + 1)
    again = put(store, idem="k1")
    assert "answer" not in again
    assert "hemligt svar" not in str(again)
    with pytest.raises(KollegaError, match="idempotency_conflict"):
        put(store, question="annan fråga", idem="k1")


def test_ttl_content_one_hour_metadata_seven_days(store):
    job = put(store)
    store.claim(hash_token("tok-aaaa1"), now=T0)
    store.complete(job["id"], hash_token("tok-aaaa1"), ok=True, answer="svar", err=None, now=T0 + 1)
    store.sweep(now=T0 + 1 + ks.CONTENT_TTL_S - 5)
    assert row(store, job["id"])["answer"] == "svar"
    store.sweep(now=T0 + 1 + ks.CONTENT_TTL_S + 1)
    r = row(store, job["id"])
    assert (r["answer"], r["question"], r["status"]) == (None, None, "done")
    assert store.get(job["id"], "jimmy", T0 + 4000).get("purged") is True
    store.sweep(now=T0 + ks.META_TTL_S + 1)
    assert row(store, job["id"]) is None


def test_unfetched_job_expires_and_loses_its_question(store):
    job = put(store, question="privat")
    store.sweep(now=T0 + ks.QUEUED_TTL_S + 1)
    r = row(store, job["id"])
    assert (r["status"], r["question"]) == ("expired", None)


def test_expire_open_invalidates_queued_and_claimed(store):
    a, b = put(store), put(store)
    store.claim(hash_token("tok-aaaa1"), now=T0)
    assert store.expire_open(now=T0 + 1) == 2
    assert {store.get(a["id"], "jimmy")["status"], store.get(b["id"], "jimmy")["status"]} == {"expired", "failed"}
    with pytest.raises(KollegaError):
        store.complete(a["id"], hash_token("tok-aaaa1"), ok=True, answer="x", err=None, now=T0 + 2)
    assert row(store, a["id"])["question"] is None


def test_worker_alive_window(store):
    assert not store.worker_alive(T0)
    store.touch_worker(T0)
    assert store.worker_alive(T0 + ks.WORKER_ALIVE_S)
    assert not store.worker_alive(T0 + ks.WORKER_ALIVE_S + 1)


def test_loop_tick_disabled_invalidates_and_creates_nothing(tmp_path):
    loop.tick(tmp_path / "none.db", KollegaConfig())
    assert not (tmp_path / "none.db").exists()
    s = KollegaStore.for_path(tmp_path / "k.db")
    job = put(s, now=time.time())
    loop.tick(tmp_path / "k.db", KollegaConfig(enabled=False))
    assert s.get(job["id"], "jimmy")["status"] == "expired"


def test_error_text_is_a_fixed_code():
    assert str(KollegaError("queue_full")) == "kollega: queue_full"


def test_heartbeat_keeps_worker_alive_while_busy(store):
    job = put(store)
    store.touch_worker(T0)
    store.claim(hash_token("tok-aaaa1"), now=T0)
    assert store.heartbeat(job["id"], hash_token("tok-aaaa1"), now=T0 + 100)
    assert store.worker_alive(T0 + 100)
    assert not store.worker_alive(T0 + 100 + ks.WORKER_ALIVE_S + 1)


def test_failed_heartbeat_does_not_mark_worker_alive(store):
    job = put(store)
    store.claim(hash_token("tok-aaaa1"), now=T0)
    assert not store.heartbeat(job["id"], hash_token("wrong-tok1"), now=T0 + 100)
    assert not store.worker_alive(T0 + 100)


def test_purged_content_is_gone_from_the_file_bytes(store):
    marker = "UNIK-MARKOR-9f3c1e7a-svar"
    job = put(store, question="UNIK-FRAGA-5d2b8c40-fraga")
    store.claim(hash_token("tok-aaaa1"), now=T0)
    store.complete(job["id"], hash_token("tok-aaaa1"), ok=True, answer=marker * 20, err=None, now=T0 + 1)
    store.sweep(now=T0 + 1 + ks.CONTENT_TTL_S + 1)
    import sqlite3

    c = sqlite3.connect(store.path)
    c.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    c.close()
    raw = store.path.read_bytes()
    assert marker.encode() not in raw
    assert b"UNIK-FRAGA-5d2b8c40" not in raw
