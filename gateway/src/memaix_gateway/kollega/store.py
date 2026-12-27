# SPDX-License-Identifier: AGPL-3.0-or-later
"""SQLite job queue for the kollegarelä (own file, never shared with another store).

ONE queue serves every target (`claude`, `codex`): each job carries its `target`, the verified sender `client_id` and
the sender's pinned `sender_role` at queueing time. A worker only ever claims jobs for its own target, for roles the
send matrix allows to address that target, AND whose (client, role) pair is STILL pinned in the current config (claim
re-derives both on every poll turn, so a re-pinned or removed client's job is never handed out, only denied). Jobs and
threads belong to (owner, client_id): anything else is "not found", exactly like a missing id.

Every state change is ONE conditional UPDATE inside ``BEGIN IMMEDIATE`` whose rowcount is checked, so two racing
callers can never both win. The claim token is stored only as a sha256 hash and compared with
``hmac.compare_digest``. Question and answer text is cleared after CONTENT_TTL_S, the metadata row is deleted after
META_TTL_S. Errors carry a fixed short code only, never content or ids (the audit log stores ``str(exc)``)."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import sqlite3
import time
import uuid
from collections.abc import Collection, Iterator
from contextlib import closing, contextmanager
from pathlib import Path

ID_RE = re.compile(r"[0-9a-f]{32}")
TOPIC_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,39}")
CONVERSATION_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")
IDEM_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")
ERR_RE = re.compile(r"[a-z_]{1,32}")
THREAD_RE = ID_RE

MAX_QUESTION_CHARS = 4000
MAX_CONTEXT_CHARS = 20000
MAX_EXPECTED_CHARS = 500
MAX_ANSWER_BYTES = 16 * 1024
# L7: a job queued behind a running one must survive a whole hard deadline of its predecessor (the lanes are per
# target, so only same-target jobs wait for each other). 1080 s deadline + 120 s margin. Longer waits expire visibly
# (status `expired`, err `expired`), they are never silently lost.
QUEUED_TTL_S = 1200
THREAD_MAX_TURNS = 4  # question/answer pairs per thread
THREAD_TTL_S = 3600  # a thread dies 1 h after its last activity
LEASE_S = 120  # renewed by every heartbeat
HARD_DEADLINE_S = 1080  # from claim: 900 s Claude run + 180 s margin; heartbeats never go past it
CONTENT_TTL_S = 3600
META_TTL_S = 7 * 86400
PENDING_TTL_S = 7 * 86400  # pairing: a waiting client not seen for this long is forgotten (pairing.py)
WORKER_ALIVE_S = 90

OPEN = ("queued", "claimed")
TERMINAL = ("done", "failed", "expired")


class KollegaError(Exception):
    """A refusal with a fixed code. ``str(exc)`` is the code, so it is safe in audit and logs."""

    def __init__(self, code: str):
        super().__init__(f"kollega: {code}")
        self.code = code


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _same(a: str | None, b: str | None) -> bool:
    return bool(a) and bool(b) and hmac.compare_digest(str(a).encode(), str(b).encode())


def _day(now: float) -> str:
    return time.strftime("%Y-%m-%d", time.gmtime(now))


class KollegaStore:
    def __init__(self, path: Path):
        self._path = Path(path)
        self._init_db()

    @classmethod
    def for_path(cls, path: Path) -> "KollegaStore":
        return cls(path)

    @property
    def path(self) -> Path:
        return self._path

    def _connect(self) -> sqlite3.Connection:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self._path), timeout=10, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA secure_delete=ON")  # cleared question/answer text must not linger in freed pages
        return conn

    @contextmanager
    def _tx(self) -> Iterator[sqlite3.Connection]:
        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            conn.execute("COMMIT")

    # v2 columns added to a v1 table by the migration (name -> column definition).
    _V2_COLUMNS = {
        "client_id": "TEXT",  # verified token client of the sender; jobs are scoped to it
        "sender_role": "TEXT",  # pinned role of that client at queueing time (web | claude_code | codex_cli)
        "target": "TEXT NOT NULL DEFAULT 'claude'",
        "mode": "TEXT NOT NULL DEFAULT 'ask'",
        "thread_id": "TEXT",
        "context": "TEXT",
        "expected_output": "TEXT",
    }

    def _init_db(self) -> None:
        """Create the schema, or bring a v1 database up to v2 in place. Idempotent and safe to race (two gateway
        processes starting together): one IMMEDIATE transaction, every step IF NOT EXISTS or a checked ADD COLUMN.

        v1 rows keep their data but are inert: no client_id/sender_role, so nobody can read them and no worker can
        claim them (fail closed). They expire and are purged like any other job."""
        with closing(self._connect()) as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    "CREATE TABLE IF NOT EXISTS kollega_jobs ("
                    " id TEXT PRIMARY KEY, owner TEXT NOT NULL, conversation_id TEXT, topic TEXT NOT NULL,"
                    " question TEXT, answer TEXT, q_len INTEGER NOT NULL, a_len INTEGER, a_sha TEXT,"
                    " status TEXT NOT NULL, err TEXT, claim_hash TEXT, idem_key TEXT, req_sha TEXT NOT NULL, day TEXT NOT NULL,"
                    " created_at REAL NOT NULL, claimed_at REAL, lease_until REAL, heartbeat_at REAL,"
                    " done_at REAL, delivered_at REAL, content_purge_at REAL, meta_purge_at REAL NOT NULL)"
                )
                have = {r["name"] for r in conn.execute("PRAGMA table_info(kollega_jobs)")}
                for name, ddl in self._V2_COLUMNS.items():
                    if name not in have:
                        conn.execute(f"ALTER TABLE kollega_jobs ADD COLUMN {name} {ddl}")
                conn.execute("CREATE INDEX IF NOT EXISTS kollega_jobs_status ON kollega_jobs (status, created_at)")
                conn.execute("CREATE INDEX IF NOT EXISTS kollega_jobs_owner_day ON kollega_jobs (owner, day)")
                conn.execute("CREATE INDEX IF NOT EXISTS kollega_jobs_target ON kollega_jobs (target, status, created_at)")
                conn.execute("CREATE INDEX IF NOT EXISTS kollega_jobs_thread ON kollega_jobs (thread_id)")
                # The v1 idempotency index was per owner; v2 scopes the key to the sending client as well.
                conn.execute("DROP INDEX IF EXISTS kollega_jobs_idem")
                conn.execute(
                    "CREATE UNIQUE INDEX IF NOT EXISTS kollega_jobs_idem2 ON kollega_jobs (owner, client_id, idem_key)"
                    " WHERE idem_key IS NOT NULL"
                )
                # Liveness is per target. (The v1 single-row table kollega_worker is left alone and no longer read.)
                conn.execute("CREATE TABLE IF NOT EXISTS kollega_worker_seen (target TEXT PRIMARY KEY, last_seen REAL NOT NULL)")
                # Pairing (kollega/pairing.py): clients waiting for the owner's approval, and the pins the owner approved.
                # No question text and no secrets live in either table. The CHECK keeps a bad role out even by hand.
                conn.execute(
                    "CREATE TABLE IF NOT EXISTS kollega_pending ("
                    " owner TEXT NOT NULL, client_id TEXT NOT NULL, first_seen REAL NOT NULL, last_seen REAL NOT NULL,"
                    " calls INTEGER NOT NULL, PRIMARY KEY (owner, client_id))"
                )
                conn.execute(
                    "CREATE TABLE IF NOT EXISTS kollega_pins ("
                    " owner TEXT NOT NULL, client_id TEXT NOT NULL,"
                    " role TEXT NOT NULL CHECK (role IN ('web','claude_code','codex_cli')),"
                    " approved_at REAL NOT NULL, approved_by TEXT NOT NULL, PRIMARY KEY (owner, client_id))"
                )
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            conn.execute("COMMIT")
        try:
            os.chmod(self._path, 0o600)
        except OSError:
            pass

    # ---- queueing -------------------------------------------------------------------------------------------

    def enqueue(
        self, owner: str, topic: str, conversation_id: str | None, question: str, idem_key: str | None,
        *, client_id: str, sender_role: str, max_open: int, daily_cap: int,
        target: str = "claude", mode: str = "ask", thread_id: str | None = None, context: str | None = None,
        expected_output: str | None = None, max_open_per_target: int | None = None, daily_cap_per_target: int | None = None,
        now: float | None = None,
    ) -> dict:
        """Queue one job. Caps are counted and the row inserted in the same transaction. The idempotency key only
        ever returns the id, status and thread of the original queueing, never an answer.

        The caller (tools.kollega) has already authorised role -> target; this layer only stores and counts."""
        now = time.time() if now is None else now
        per_target_open = max_open if max_open_per_target is None else max_open_per_target
        per_target_day = daily_cap if daily_cap_per_target is None else daily_cap_per_target
        # The hash covers what was REQUESTED (thread_id as given, null for a new thread), not what was generated,
        # so a replay with the same key and the same request matches.
        req_sha = hashlib.sha256(
            json.dumps([topic, conversation_id, target, mode, thread_id, question, context, expected_output, sender_role]).encode("utf-8")
        ).hexdigest()
        with self._tx() as conn:
            if idem_key:
                row = conn.execute(
                    "SELECT id, status, req_sha, thread_id FROM kollega_jobs WHERE owner=? AND client_id=? AND idem_key=?",
                    (owner, client_id, idem_key),
                ).fetchone()
                if row is not None:
                    if not _same(row["req_sha"], req_sha):
                        raise KollegaError("idempotency_conflict")
                    return {"id": row["id"], "status": row["status"], "thread_id": row["thread_id"], "replayed": True}
            new_thread = self._check_thread(conn, owner, client_id, topic, target, thread_id, now)
            (open_n,) = conn.execute(
                "SELECT COUNT(*) FROM kollega_jobs WHERE owner=? AND status IN ('queued','claimed')", (owner,)
            ).fetchone()
            (open_t,) = conn.execute(
                "SELECT COUNT(*) FROM kollega_jobs WHERE owner=? AND target=? AND status IN ('queued','claimed')", (owner, target)
            ).fetchone()
            if open_n >= max_open or open_t >= per_target_open:
                raise KollegaError("queue_full")
            (day_n,) = conn.execute("SELECT COUNT(*) FROM kollega_jobs WHERE owner=? AND day=?", (owner, _day(now))).fetchone()
            (day_t,) = conn.execute(
                "SELECT COUNT(*) FROM kollega_jobs WHERE owner=? AND day=? AND target=?", (owner, _day(now), target)
            ).fetchone()
            if day_n >= daily_cap or day_t >= per_target_day:
                raise KollegaError("daily_cap")
            job_id = uuid.uuid4().hex
            thread = new_thread or thread_id
            conn.execute(
                "INSERT INTO kollega_jobs (id, owner, conversation_id, topic, question, q_len, status, idem_key, req_sha, day,"
                " created_at, meta_purge_at, client_id, sender_role, target, mode, thread_id, context, expected_output)"
                " VALUES (?,?,?,?,?,?, 'queued', ?,?,?,?,?, ?,?,?,?,?,?,?)",
                (
                    job_id, owner, conversation_id, topic, question, len(question), idem_key, req_sha, _day(now), now,
                    now + META_TTL_S, client_id, sender_role, target, mode, thread, context, expected_output,
                ),
            )
        return {"id": job_id, "status": "queued", "thread_id": thread, "replayed": False}

    @staticmethod
    def _check_thread(
        conn: sqlite3.Connection, owner: str, client_id: str, topic: str, target: str, thread_id: str | None, now: float
    ) -> str | None:
        """New thread (thread_id None): returns a fresh id. Continuation: the thread must belong to the same owner AND
        sending client, topic and target (else `not_found`, indistinguishable from an unknown id), hold fewer than
        THREAD_MAX_TURNS pairs, have no job still open, and have been active within THREAD_TTL_S. Runs inside the
        enqueue transaction, so two racing continuations cannot both pass."""
        if thread_id is None:
            return uuid.uuid4().hex
        rows = conn.execute(
            "SELECT topic, target, status, created_at, done_at FROM kollega_jobs WHERE thread_id=? AND owner=? AND client_id=?",
            (thread_id, owner, client_id),
        ).fetchall()
        if not rows or any(r["topic"] != topic or r["target"] != target for r in rows):
            raise KollegaError("not_found")
        if len(rows) >= THREAD_MAX_TURNS:
            raise KollegaError("thread_full")
        if any(r["status"] in OPEN for r in rows):
            raise KollegaError("thread_busy")
        last = max(max(r["created_at"], r["done_at"] or 0) for r in rows)
        if now - last > THREAD_TTL_S:
            raise KollegaError("thread_expired")
        return None

    def get(self, job_id: str, owner: str, client_id: str, now: float | None = None) -> dict | None:
        """The job of this owner AND sending client, else None (the same answer as for a missing id). Marks a
        delivered answer."""
        now = time.time() if now is None else now
        if not ID_RE.fullmatch(job_id or "") or not client_id:
            return None
        with self._tx() as conn:
            row = conn.execute(
                "SELECT * FROM kollega_jobs WHERE id=? AND owner=? AND client_id=?", (job_id, owner, client_id)
            ).fetchone()
            if row is None:
                return None
            out: dict = {"id": row["id"], "status": row["status"], "target": row["target"], "mode": row["mode"]}
            if row["thread_id"]:
                out["thread_id"] = row["thread_id"]
                pairs = conn.execute(
                    "SELECT COUNT(*) AS n, MAX(MAX(created_at), COALESCE(MAX(done_at), 0)) AS last FROM kollega_jobs"
                    " WHERE thread_id=? AND owner=? AND client_id=?",
                    (row["thread_id"], owner, client_id),
                ).fetchone()
                out["thread_turns_left"] = max(0, THREAD_MAX_TURNS - pairs["n"])
                out["thread_expires_at"] = pairs["last"] + THREAD_TTL_S
            if row["status"] == "done":
                if row["answer"] is None:
                    out["purged"] = True
                else:
                    out["answer"] = row["answer"]
                    conn.execute("UPDATE kollega_jobs SET delivered_at=? WHERE id=? AND delivered_at IS NULL", (now, job_id))
            if row["err"]:
                out["err"] = row["err"]
        return out

    # ---- worker side ----------------------------------------------------------------------------------------

    def touch_worker(self, now: float | None = None, *, target: str = "claude") -> None:
        now = time.time() if now is None else now
        with self._tx() as conn:
            self._seen(conn, target, now)

    @staticmethod
    def _seen(conn: sqlite3.Connection, target: str, now: float) -> None:
        conn.execute(
            "INSERT INTO kollega_worker_seen (target, last_seen) VALUES (?, ?)"
            " ON CONFLICT(target) DO UPDATE SET last_seen=excluded.last_seen",
            (target, now),
        )

    def worker_alive(self, now: float | None = None, *, target: str = "claude") -> bool:
        now = time.time() if now is None else now
        with closing(self._connect()) as conn:
            row = conn.execute("SELECT last_seen FROM kollega_worker_seen WHERE target=?", (target,)).fetchone()
        return row is not None and now - row["last_seen"] <= WORKER_ALIVE_S

    def claim(
        self, token_hash: str, now: float | None = None, *, target: str, owner: str, roles: frozenset[str] | set[str],
        pins: Collection[tuple[str, str]],
    ) -> dict | None:
        """Hand the oldest fresh queued job FOR THIS TARGET to its worker, one at a time per target.

        A job is eligible only when BOTH hold right now (they are re-derived by the caller from the config on every
        poll turn, never taken from what was true when the job was queued):
          * ``roles``: the stored sender role is one the send matrix lets address this target;
          * ``pins``: the pair (client_id, sender_role) of the job is still pinned in the CURRENT config. A client that
            was re-pinned to another role or removed after it queued a job therefore never has that job handed out.
        Queued jobs of this owner and target that fail the test are not left waiting for the TTL: they are marked
        `expired` with the fixed error `denied` and their content is dropped at once. No roles = nothing is handed out
        (and nothing is judged); no pins = every queued job of the owner/target is denied. Fail closed both ways."""
        now = time.time() if now is None else now
        wanted = sorted(roles)
        if not wanted or not target or not owner:
            return None
        roles_json = json.dumps(wanted)
        pinned = json.dumps(sorted([cid, role] for cid, role in pins if cid and role))
        # roles and pins travel as JSON arrays read with json_each: both statements below are STATIC text, no SQL is ever
        # built from config or request data. The eligibility test is written out in both (keep them identical).
        with self._tx() as conn:
            self._sweep_leases(conn, now)
            conn.execute(
                "UPDATE kollega_jobs SET status='expired', err='denied', question=NULL, context=NULL, expected_output=NULL,"
                " done_at=?, content_purge_at=? WHERE status='queued' AND target=? AND owner=? AND NOT ("
                " client_id IS NOT NULL"
                " AND sender_role IN (SELECT value FROM json_each(?))"
                " AND EXISTS (SELECT 1 FROM json_each(?) p WHERE json_extract(p.value, '$[0]') = client_id"
                " AND json_extract(p.value, '$[1]') = sender_role))",
                (now, now, target, owner, roles_json, pinned),
            )
            busy = conn.execute(
                "SELECT 1 FROM kollega_jobs WHERE status='claimed' AND target=? AND lease_until>?", (target, now)
            ).fetchone()
            if busy is not None:
                return None
            row = conn.execute(
                "SELECT id, topic, question, mode, thread_id, context, expected_output, sender_role, conversation_id FROM kollega_jobs"
                " WHERE status='queued' AND target=? AND owner=?"
                " AND client_id IS NOT NULL"
                " AND sender_role IN (SELECT value FROM json_each(?))"
                " AND EXISTS (SELECT 1 FROM json_each(?) p WHERE json_extract(p.value, '$[0]') = client_id"
                " AND json_extract(p.value, '$[1]') = sender_role)"
                " AND created_at>? ORDER BY created_at LIMIT 1",
                (target, owner, roles_json, pinned, now - QUEUED_TTL_S),
            ).fetchone()
            if row is None:
                return None
            cur = conn.execute(
                "UPDATE kollega_jobs SET status='claimed', claim_hash=?, claimed_at=?, lease_until=?, heartbeat_at=?"
                " WHERE id=? AND status='queued' AND target=?",
                (token_hash, now, now + LEASE_S, now, row["id"], target),
            )
            if cur.rowcount != 1:
                return None
            turn = 1
            if row["thread_id"]:
                (turn,) = conn.execute("SELECT COUNT(*) FROM kollega_jobs WHERE thread_id=?", (row["thread_id"],)).fetchone()
            return {
                "id": row["id"], "topic": row["topic"], "question": row["question"], "target": target, "mode": row["mode"],
                "thread_id": row["thread_id"], "turn": turn, "context": row["context"],
                "expected_output": row["expected_output"], "sender_role": row["sender_role"],
                "deadline": now + HARD_DEADLINE_S,
            }

    def heartbeat(self, job_id: str, token_hash: str, now: float | None = None, *, targets: frozenset[str] | set[str]) -> bool:
        """Extend the lease of the worker's own claimed job, never past the hard deadline counted from the claim.
        ``targets`` are the targets the calling worker serves: a job of any other target is not theirs."""
        now = time.time() if now is None else now
        with self._tx() as conn:
            row = conn.execute("SELECT status, claim_hash, target FROM kollega_jobs WHERE id=?", (job_id,)).fetchone()
            if (
                row is None or row["status"] != "claimed" or row["target"] not in targets
                or not _same(row["claim_hash"], token_hash)
            ):
                return False
            cur = conn.execute(
                "UPDATE kollega_jobs SET lease_until=MIN(?, claimed_at + ?), heartbeat_at=?"
                " WHERE id=? AND status='claimed' AND claim_hash=? AND lease_until>? AND claimed_at + ? > ?",
                (now + LEASE_S, HARD_DEADLINE_S, now, job_id, token_hash, now, HARD_DEADLINE_S, now),
            )
            if cur.rowcount != 1:
                return False
            # A busy worker is not in the poll loop, so its heartbeat is what keeps its target "alive" for kollega_ask.
            self._seen(conn, row["target"], now)
            return True

    def complete(
        self, job_id: str, token_hash: str, *, ok: bool, answer: str | None, err: str | None,
        targets: frozenset[str] | set[str], now: float | None = None,
    ) -> str:
        """claimed -> done|failed exactly once. Returns "ok", or "replay" when the very same answer is posted again
        with the right token; anything else (wrong token, wrong state, lease gone, other answer, a job of a target the
        calling worker does not serve) is KollegaError."""
        now = time.time() if now is None else now
        text = answer if ok else None
        a_sha = hashlib.sha256((text if text is not None else f"err:{err}").encode("utf-8")).hexdigest()
        with self._tx() as conn:
            row = conn.execute("SELECT status, claim_hash, a_sha, target FROM kollega_jobs WHERE id=?", (job_id,)).fetchone()
            if row is None or row["target"] not in targets or not _same(row["claim_hash"], token_hash):
                raise KollegaError("conflict")
            if row["status"] in ("done", "failed"):
                if _same(row["a_sha"], a_sha):
                    return "replay"
                raise KollegaError("conflict")
            cur = conn.execute(
                "UPDATE kollega_jobs SET status=?, answer=?, a_len=?, a_sha=?, err=?, done_at=?, content_purge_at=?,"
                " question=NULL, context=NULL, expected_output=NULL"
                " WHERE id=? AND status='claimed' AND claim_hash=? AND lease_until>?",
                (
                    "done" if ok else "failed", text, len(text.encode("utf-8")) if text is not None else None, a_sha,
                    None if ok else err, now, now + CONTENT_TTL_S, job_id, token_hash, now,
                ),
            )
            if cur.rowcount != 1:
                raise KollegaError("conflict")
        return "ok"

    # ---- housekeeping ---------------------------------------------------------------------------------------

    @staticmethod
    def _sweep_leases(conn: sqlite3.Connection, now: float) -> None:
        conn.execute(
            "UPDATE kollega_jobs SET status='failed', err='worker_timeout', question=NULL, context=NULL, expected_output=NULL,"
            " done_at=?, content_purge_at=?"
            " WHERE status='claimed' AND lease_until<=?",
            (now, now, now),
        )

    def expire_open(self, err: str = "disabled", now: float | None = None) -> int:
        """Kill switch: every queued job becomes expired and every claimed job failed, content dropped at once, so
        nothing queued before the switch can be fetched or answered afterwards."""
        now = time.time() if now is None else now
        with self._tx() as conn:
            a = conn.execute(
                "UPDATE kollega_jobs SET status='expired', err=?, question=NULL, context=NULL, expected_output=NULL,"
                " done_at=?, content_purge_at=? WHERE status='queued'",
                (err, now, now),
            ).rowcount
            b = conn.execute(
                "UPDATE kollega_jobs SET status='failed', err=?, question=NULL, context=NULL, expected_output=NULL,"
                " done_at=?, content_purge_at=? WHERE status='claimed'",
                (err, now, now),
            ).rowcount
        return a + b

    def sweep(self, now: float | None = None) -> None:
        """Leases past -> failed, unfetched jobs -> expired, old content cleared, old metadata deleted."""
        now = time.time() if now is None else now
        with self._tx() as conn:
            self._sweep_leases(conn, now)
            conn.execute(
                "UPDATE kollega_jobs SET status='expired', err='expired', question=NULL, context=NULL, expected_output=NULL,"
                " done_at=?, content_purge_at=?"
                " WHERE status='queued' AND created_at<=?",
                (now, now, now - QUEUED_TTL_S),
            )
            conn.execute(
                "UPDATE kollega_jobs SET question=NULL, context=NULL, expected_output=NULL, answer=NULL"
                " WHERE status IN ('done','failed','expired') AND content_purge_at<=?"
                " AND (question IS NOT NULL OR context IS NOT NULL OR expected_output IS NOT NULL OR answer IS NOT NULL)",
                (now,),
            )
            conn.execute("DELETE FROM kollega_jobs WHERE meta_purge_at<=?", (now,))
            conn.execute("DELETE FROM kollega_pending WHERE last_seen<?", (now - PENDING_TTL_S,))


def expire_if_exists(path: Path, err: str = "disabled") -> int:
    """Kill switch helper: invalidate open jobs, but only when the database already exists (never creates it)."""
    if not Path(path).exists():
        return 0
    return KollegaStore.for_path(path).expire_open(err)
