# SPDX-License-Identifier: AGPL-3.0-or-later
"""SQLite job queue for the kollegarelä (own file, never shared with another store).

Every state change is ONE conditional UPDATE inside ``BEGIN IMMEDIATE`` whose rowcount is checked, so two racing
callers can never both win. The claim token is stored only as a sha256 hash and compared with
``hmac.compare_digest``. Question and answer text is cleared after CONTENT_TTL_S, the metadata row is deleted after
META_TTL_S. Errors carry a fixed short code only, never content or ids (the audit log stores ``str(exc)``)."""

from __future__ import annotations

import hashlib
import hmac
import os
import re
import sqlite3
import time
import uuid
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path

ID_RE = re.compile(r"[0-9a-f]{32}")
TOPIC_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,39}")
CONVERSATION_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")
IDEM_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")
ERR_RE = re.compile(r"[a-z_]{1,32}")

MAX_QUESTION_CHARS = 4000
MAX_ANSWER_BYTES = 16 * 1024
QUEUED_TTL_S = 300  # not fetched within 5 minutes -> expired
LEASE_S = 120  # renewed by every heartbeat
HARD_DEADLINE_S = 1080  # from claim: 900 s Claude run + 180 s margin; heartbeats never go past it
CONTENT_TTL_S = 3600
META_TTL_S = 7 * 86400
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

    def _init_db(self) -> None:
        with closing(self._connect()) as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS kollega_jobs (
                  id TEXT PRIMARY KEY, owner TEXT NOT NULL, conversation_id TEXT, topic TEXT NOT NULL,
                  question TEXT, answer TEXT, q_len INTEGER NOT NULL, a_len INTEGER, a_sha TEXT,
                  status TEXT NOT NULL, err TEXT, claim_hash TEXT, idem_key TEXT, req_sha TEXT NOT NULL, day TEXT NOT NULL,
                  created_at REAL NOT NULL, claimed_at REAL, lease_until REAL, heartbeat_at REAL,
                  done_at REAL, delivered_at REAL, content_purge_at REAL, meta_purge_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS kollega_jobs_status ON kollega_jobs (status, created_at);
                CREATE INDEX IF NOT EXISTS kollega_jobs_owner_day ON kollega_jobs (owner, day);
                CREATE UNIQUE INDEX IF NOT EXISTS kollega_jobs_idem ON kollega_jobs (owner, idem_key) WHERE idem_key IS NOT NULL;
                CREATE TABLE IF NOT EXISTS kollega_worker (id INTEGER PRIMARY KEY CHECK (id = 1), last_seen REAL NOT NULL);
                """
            )
        try:
            os.chmod(self._path, 0o600)
        except OSError:
            pass

    # ---- queueing -------------------------------------------------------------------------------------------

    def enqueue(
        self, owner: str, topic: str, conversation_id: str | None, question: str, idem_key: str | None,
        *, max_open: int, daily_cap: int, now: float | None = None,
    ) -> dict:
        """Queue one job. Caps are counted and the row inserted in the same transaction. The idempotency key only
        ever returns the id and status of the original queueing, never an answer."""
        now = time.time() if now is None else now
        req_sha = hashlib.sha256("\x00".join([topic, conversation_id or "", question]).encode("utf-8")).hexdigest()
        with self._tx() as conn:
            if idem_key:
                row = conn.execute(
                    "SELECT id, status, req_sha FROM kollega_jobs WHERE owner=? AND idem_key=?", (owner, idem_key)
                ).fetchone()
                if row is not None:
                    if not _same(row["req_sha"], req_sha):
                        raise KollegaError("idempotency_conflict")
                    return {"id": row["id"], "status": row["status"], "replayed": True}
            (open_n,) = conn.execute(
                "SELECT COUNT(*) FROM kollega_jobs WHERE owner=? AND status IN ('queued','claimed')", (owner,)
            ).fetchone()
            if open_n >= max_open:
                raise KollegaError("queue_full")
            (day_n,) = conn.execute("SELECT COUNT(*) FROM kollega_jobs WHERE owner=? AND day=?", (owner, _day(now))).fetchone()
            if day_n >= daily_cap:
                raise KollegaError("daily_cap")
            job_id = uuid.uuid4().hex
            conn.execute(
                "INSERT INTO kollega_jobs (id, owner, conversation_id, topic, question, q_len, status, idem_key, req_sha, day,"
                " created_at, meta_purge_at) VALUES (?,?,?,?,?,?, 'queued', ?,?,?,?,?)",
                (job_id, owner, conversation_id, topic, question, len(question), idem_key, req_sha, _day(now), now, now + META_TTL_S),
            )
        return {"id": job_id, "status": "queued", "replayed": False}

    def get(self, job_id: str, owner: str, now: float | None = None) -> dict | None:
        """The owner's own job, else None (the same answer as for a missing id). Marks a delivered answer."""
        now = time.time() if now is None else now
        if not ID_RE.fullmatch(job_id or ""):
            return None
        with self._tx() as conn:
            row = conn.execute("SELECT * FROM kollega_jobs WHERE id=? AND owner=?", (job_id, owner)).fetchone()
            if row is None:
                return None
            out: dict = {"id": row["id"], "status": row["status"]}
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

    def touch_worker(self, now: float | None = None) -> None:
        now = time.time() if now is None else now
        with self._tx() as conn:
            conn.execute(
                "INSERT INTO kollega_worker (id, last_seen) VALUES (1, ?) ON CONFLICT(id) DO UPDATE SET last_seen=excluded.last_seen",
                (now,),
            )

    def worker_alive(self, now: float | None = None) -> bool:
        now = time.time() if now is None else now
        with closing(self._connect()) as conn:
            row = conn.execute("SELECT last_seen FROM kollega_worker WHERE id=1").fetchone()
        return row is not None and now - row["last_seen"] <= WORKER_ALIVE_S

    def claim(self, token_hash: str, now: float | None = None) -> dict | None:
        """Hand the oldest fresh queued job to the worker, one at a time. None when nothing is claimable."""
        now = time.time() if now is None else now
        with self._tx() as conn:
            self._sweep_leases(conn, now)
            busy = conn.execute("SELECT 1 FROM kollega_jobs WHERE status='claimed' AND lease_until>?", (now,)).fetchone()
            if busy is not None:
                return None
            row = conn.execute(
                "SELECT id, topic, question FROM kollega_jobs WHERE status='queued' AND created_at>? ORDER BY created_at LIMIT 1",
                (now - QUEUED_TTL_S,),
            ).fetchone()
            if row is None:
                return None
            cur = conn.execute(
                "UPDATE kollega_jobs SET status='claimed', claim_hash=?, claimed_at=?, lease_until=?, heartbeat_at=?"
                " WHERE id=? AND status='queued'",
                (token_hash, now, now + LEASE_S, now, row["id"]),
            )
            if cur.rowcount != 1:
                return None
            return {"id": row["id"], "topic": row["topic"], "question": row["question"], "deadline": now + HARD_DEADLINE_S}

    def heartbeat(self, job_id: str, token_hash: str, now: float | None = None) -> bool:
        """Extend the lease of the worker's own claimed job, never past the hard deadline counted from the claim."""
        now = time.time() if now is None else now
        with self._tx() as conn:
            row = conn.execute("SELECT status, claim_hash FROM kollega_jobs WHERE id=?", (job_id,)).fetchone()
            if row is None or row["status"] != "claimed" or not _same(row["claim_hash"], token_hash):
                return False
            cur = conn.execute(
                "UPDATE kollega_jobs SET lease_until=MIN(?, claimed_at + ?), heartbeat_at=?"
                " WHERE id=? AND status='claimed' AND claim_hash=? AND lease_until>? AND claimed_at + ? > ?",
                (now + LEASE_S, HARD_DEADLINE_S, now, job_id, token_hash, now, HARD_DEADLINE_S, now),
            )
            if cur.rowcount != 1:
                return False
            # A busy worker is not in the poll loop, so its heartbeat is what keeps it "alive" for kollega_ask.
            conn.execute(
                "INSERT INTO kollega_worker (id, last_seen) VALUES (1, ?) ON CONFLICT(id) DO UPDATE SET last_seen=excluded.last_seen",
                (now,),
            )
            return True

    def complete(self, job_id: str, token_hash: str, *, ok: bool, answer: str | None, err: str | None, now: float | None = None) -> str:
        """claimed -> done|failed exactly once. Returns "ok", or "replay" when the very same answer is posted again
        with the right token; anything else (wrong token, wrong state, lease gone, other answer) is KollegaError."""
        now = time.time() if now is None else now
        text = answer if ok else None
        a_sha = hashlib.sha256((text if text is not None else f"err:{err}").encode("utf-8")).hexdigest()
        with self._tx() as conn:
            row = conn.execute("SELECT status, claim_hash, a_sha FROM kollega_jobs WHERE id=?", (job_id,)).fetchone()
            if row is None or not _same(row["claim_hash"], token_hash):
                raise KollegaError("conflict")
            if row["status"] in ("done", "failed"):
                if _same(row["a_sha"], a_sha):
                    return "replay"
                raise KollegaError("conflict")
            cur = conn.execute(
                "UPDATE kollega_jobs SET status=?, answer=?, a_len=?, a_sha=?, err=?, done_at=?, content_purge_at=?, question=NULL"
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
            "UPDATE kollega_jobs SET status='failed', err='worker_timeout', question=NULL, done_at=?, content_purge_at=?"
            " WHERE status='claimed' AND lease_until<=?",
            (now, now, now),
        )

    def expire_open(self, err: str = "disabled", now: float | None = None) -> int:
        """Kill switch: every queued job becomes expired and every claimed job failed, content dropped at once, so
        nothing queued before the switch can be fetched or answered afterwards."""
        now = time.time() if now is None else now
        with self._tx() as conn:
            a = conn.execute(
                "UPDATE kollega_jobs SET status='expired', err=?, question=NULL, done_at=?, content_purge_at=? WHERE status='queued'",
                (err, now, now),
            ).rowcount
            b = conn.execute(
                "UPDATE kollega_jobs SET status='failed', err=?, question=NULL, done_at=?, content_purge_at=? WHERE status='claimed'",
                (err, now, now),
            ).rowcount
        return a + b

    def sweep(self, now: float | None = None) -> None:
        """Leases past -> failed, unfetched jobs -> expired, old content cleared, old metadata deleted."""
        now = time.time() if now is None else now
        with self._tx() as conn:
            self._sweep_leases(conn, now)
            conn.execute(
                "UPDATE kollega_jobs SET status='expired', err='expired', question=NULL, done_at=?, content_purge_at=?"
                " WHERE status='queued' AND created_at<=?",
                (now, now, now - QUEUED_TTL_S),
            )
            conn.execute(
                "UPDATE kollega_jobs SET question=NULL, answer=NULL WHERE status IN ('done','failed','expired')"
                " AND content_purge_at<=? AND (question IS NOT NULL OR answer IS NOT NULL)",
                (now,),
            )
            conn.execute("DELETE FROM kollega_jobs WHERE meta_purge_at<=?", (now,))


def expire_if_exists(path: Path, err: str = "disabled") -> int:
    """Kill switch helper: invalidate open jobs, but only when the database already exists (never creates it)."""
    if not Path(path).exists():
        return 0
    return KollegaStore.for_path(path).expire_open(err)
