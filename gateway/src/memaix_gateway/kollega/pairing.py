# SPDX-License-Identifier: AGPL-3.0-or-later
"""Pairing: pin a new client to a role with a click instead of hand-editing memaix.yaml.

The flow, in short:
  1. An UNPINNED client of the owner (e.g. a freshly registered ChatGPT connection) calls a kollega tool. It is still
     refused exactly as before, but its client id is noted here as WAITING (``note_pending``).
  2. The owner opens the page in the web UI (web/api/kollega_pairing.py, logged-in session only) and either approves the
     client with an explicit role (``approve``) or forgets it (``forget``).
  3. An approved pin lives in the table ``kollega_pins``. ``policy.load_config`` reads it TOGETHER with the pins from
     memaix.yaml. A client that both sources disagree about gets no role at all (fail closed).

What is stored: client id, owner, timestamps, a call counter, who approved. Never question text, never tokens.
Limits: at most MAX_PENDING waiting clients per owner (a full list drops NEW ids, it never evicts), and a waiting client
that has not been seen for PENDING_TTL_S is gone. The TTL is applied when reading (so a stale entry can never be
approved) and the once-a-minute upkeep (store.sweep) deletes the rows.

Role changes and removals take effect at once for the policy (it reads the table on every call) and for jobs that are
already queued: ``claim`` re-derives (client, role) from the current pins every poll turn, and ``expire_queued_for``
below also marks the client's queued jobs `expired`/`denied` immediately and drops their text."""

from __future__ import annotations

import re
import sqlite3
import time
from contextlib import closing
from pathlib import Path

from .store import PENDING_TTL_S, KollegaError, KollegaStore

MAX_PENDING = 20
# What a Hydra client id may look like here (uuid-ish). Anything else is neither recorded nor approvable.
CLIENT_ID_RE = re.compile(r"[A-Za-z0-9._~:@-]{1,128}")


def valid_client_id(client_id: object) -> bool:
    return isinstance(client_id, str) and CLIENT_ID_RE.fullmatch(client_id) is not None


def read_pins(path: Path, owner: str) -> tuple[tuple[str, str], ...]:
    """The approved (client id, role) pairs of ``owner``. Used by policy.load_config on every call.

    Never creates the database. A missing file, a missing table or any SQLite error gives NO table pins (fewer pins can
    only mean fewer permissions). Rows of another owner are ignored, so changing ``owner_user`` makes old pins inert."""
    if not owner or not Path(path).exists():
        return ()
    try:
        with closing(sqlite3.connect(str(path), timeout=5)) as conn:
            rows = conn.execute("SELECT client_id, role FROM kollega_pins WHERE owner=?", (owner,)).fetchall()
    except sqlite3.Error:
        return ()
    return tuple((str(cid), str(role)) for cid, role in rows)


def note_pending(store: KollegaStore, owner: str, client_id: str, now: float | None = None) -> bool:
    """Record that ``client_id`` tried to use the relay. Returns True when it is (now) on the waiting list.

    The caller has ALREADY established that this is the owner's own, verified, unpinned client; this layer only enforces
    the shape and the limits. A full list ignores new ids (a known id just gets its counters updated)."""
    if not owner or not valid_client_id(client_id):
        return False
    now = time.time() if now is None else now
    with store._tx() as conn:
        conn.execute("DELETE FROM kollega_pending WHERE owner=? AND last_seen<?", (owner, now - PENDING_TTL_S))
        updated = conn.execute(
            "UPDATE kollega_pending SET last_seen=?, calls=calls+1 WHERE owner=? AND client_id=?", (now, owner, client_id)
        ).rowcount
        if updated:
            return True
        (n,) = conn.execute("SELECT COUNT(*) FROM kollega_pending WHERE owner=?", (owner,)).fetchone()
        if n >= MAX_PENDING:
            return False
        conn.execute(
            "INSERT INTO kollega_pending (owner, client_id, first_seen, last_seen, calls) VALUES (?,?,?,?,1)",
            (owner, client_id, now, now),
        )
    return True


def list_pending(store: KollegaStore, owner: str, now: float | None = None) -> list[dict]:
    now = time.time() if now is None else now
    with store._tx() as conn:
        rows = conn.execute(
            "SELECT client_id, first_seen, last_seen, calls FROM kollega_pending WHERE owner=? AND last_seen>=?"
            " ORDER BY last_seen DESC",
            (owner, now - PENDING_TTL_S),
        ).fetchall()
    return [dict(r) for r in rows]


def list_pins(store: KollegaStore, owner: str) -> list[dict]:
    with store._tx() as conn:
        rows = conn.execute(
            "SELECT client_id, role, approved_at, approved_by FROM kollega_pins WHERE owner=? ORDER BY approved_at DESC",
            (owner,),
        ).fetchall()
    return [dict(r) for r in rows]


def expire_queued_for(conn: sqlite3.Connection, owner: str, client_id: str, now: float) -> None:
    """A client lost or changed its pin: its jobs that are still QUEUED are denied now and their text is dropped.
    (Claim would refuse them anyway; this makes it visible and clears the text at once.)"""
    conn.execute(
        "UPDATE kollega_jobs SET status='expired', err='denied', question=NULL, context=NULL, expected_output=NULL,"
        " done_at=?, content_purge_at=? WHERE status='queued' AND owner=? AND client_id=?",
        (now, now, owner, client_id),
    )


def approve(
    store: KollegaStore, owner: str, client_id: str, role: str, approved_by: str, *, config_ids: frozenset[str] | set[str],
    roles: tuple[str, ...], now: float | None = None,
) -> None:
    """Pin ``client_id`` to ``role``. Also used to CHANGE the role of an already approved client.

    Refused with a fixed code when: the role is not one of ``roles`` (`bad_role`, there is no default role), the id is
    malformed (`bad_client`), the id is already pinned in memaix.yaml (`pinned_in_config`: the file wins, edit it
    there), or the id is neither waiting nor already approved (`not_found`: you cannot approve a client nobody has seen).
    Pending row -> pin happens in ONE transaction."""
    if role not in roles:
        raise KollegaError("bad_role")
    if not valid_client_id(client_id) or not owner or not approved_by:
        raise KollegaError("bad_client")
    if client_id in config_ids:
        raise KollegaError("pinned_in_config")
    now = time.time() if now is None else now
    with store._tx() as conn:
        pending = conn.execute(
            "SELECT 1 FROM kollega_pending WHERE owner=? AND client_id=? AND last_seen>=?", (owner, client_id, now - PENDING_TTL_S)
        ).fetchone()
        existing = conn.execute("SELECT role FROM kollega_pins WHERE owner=? AND client_id=?", (owner, client_id)).fetchone()
        if pending is None and existing is None:
            raise KollegaError("not_found")
        if existing is not None and existing["role"] != role:
            expire_queued_for(conn, owner, client_id, now)  # jobs queued under the OLD role must not run under the new
        conn.execute(
            "INSERT INTO kollega_pins (owner, client_id, role, approved_at, approved_by) VALUES (?,?,?,?,?)"
            " ON CONFLICT(owner, client_id) DO UPDATE SET role=excluded.role, approved_at=excluded.approved_at,"
            " approved_by=excluded.approved_by",
            (owner, client_id, role, now, approved_by),
        )
        conn.execute("DELETE FROM kollega_pending WHERE owner=? AND client_id=?", (owner, client_id))


def forget(store: KollegaStore, owner: str, client_id: str) -> bool:
    """Drop a waiting client (reject). It reappears if it calls again, which is the point: nothing is blocked for good."""
    with store._tx() as conn:
        return conn.execute("DELETE FROM kollega_pending WHERE owner=? AND client_id=?", (owner, client_id)).rowcount > 0


def remove_pin(store: KollegaStore, owner: str, client_id: str, now: float | None = None) -> bool:
    """Take an approved pin away. The client is refused from the next call, its queued jobs are denied at once."""
    now = time.time() if now is None else now
    with store._tx() as conn:
        removed = conn.execute("DELETE FROM kollega_pins WHERE owner=? AND client_id=?", (owner, client_id)).rowcount > 0
        if removed:
            expire_queued_for(conn, owner, client_id, now)
    return removed
