# SPDX-License-Identifier: AGPL-3.0-or-later
"""SQLite queue for the castle inbox (own file, never shared with another store, including the kollega queue).

Every state change is ONE conditional UPDATE inside ``BEGIN IMMEDIATE`` whose rowcount is checked, and every query
that takes an id also takes the owner, so a job of another owner is indistinguishable from a missing one. Message and
answer text is cleared after CONTENT_TTL_S past the final status, the metadata row is deleted after META_TTL_S.
Errors carry a fixed short code only, never content or ids (the audit log stores ``str(exc)``).

States: queued -> delivered (castle_inbox) -> done|failed (castle_reply); queued or delivered -> expired (unanswered
too long, or kill switch)."""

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

ID_RE = re.compile(r"[\da-f]{32}", re.ASCII)
TOPIC_RE = re.compile(r"[a-z\d][a-z\d-]{0,39}", re.ASCII)
IDEM_RE = re.compile(r"[A-Za-z\d_-]{1,64}", re.ASCII)

MAX_MESSAGE_CHARS = 4000
MAX_ANSWER_BYTES = 16 * 1024
INBOX_BATCH = 2
QUEUED_TTL_S = 24 * 3600  # not fetched by the ChatGPT side within a day -> expired
DELIVERED_TTL_S = 2 * 3600  # fetched but not answered within 2 h (from delivery) -> expired; blocks the queue until then
CONTENT_TTL_S = 24 * 3600  # answer text kept 24 h after the final status, so the Claude side can fetch it the next day
META_TTL_S = 7 * 86400

OPEN = ("queued", "delivered")
TERMINAL = ("done", "failed", "expired")
REPLY_STATUSES = ("done", "failed")


class CastleError(Exception):
    """A refusal with a fixed code. ``str(exc)`` is the code, so it is safe in audit and logs."""

    def __init__(self, code: str):
        super().__init__(f"castle: {code}")
        self.code = code


def _same(a: str | None, b: str | None) -> bool:
    return bool(a) and bool(b) and hmac.compare_digest(str(a).encode(), str(b).encode())


def _day(now: float) -> str:
    return time.strftime("%Y-%m-%d", time.gmtime(now))


def _sha(*parts: str) -> str:
    try:
        return hashlib.sha256("\x00".join(parts).encode("utf-8")).hexdigest()
    except UnicodeEncodeError as exc:  # lone surrogates: refuse, never store half-encoded text
        raise CastleError("bad_text") from exc


class CastleStore:
    def __init__(self, path: Path):
        self._path = Path(path)
        self._init_db()

    @classmethod
    def for_path(cls, path: Path) -> "CastleStore":
        return cls(path)

    @property
    def path(self) -> Path:
        return self._path

    def _connect(self) -> sqlite3.Connection:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self._path), timeout=10, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA secure_delete=ON")  # cleared message/answer text must not linger in freed pages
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
        # Create the file with 0600 BEFORE sqlite opens it, so it never exists world-readable.
        self._path.parent.mkdir(parents=True, exist_ok=True)
        if not self._path.exists():
            fd = os.open(self._path, os.O_CREAT | os.O_WRONLY, 0o600)
            os.close(fd)
        with closing(self._connect()) as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS castle_jobs (
                  id TEXT PRIMARY KEY, owner TEXT NOT NULL, topic TEXT NOT NULL,
                  message TEXT, answer TEXT, m_len INTEGER NOT NULL, a_len INTEGER,
                  status TEXT NOT NULL, err TEXT, idem_key TEXT, req_sha TEXT NOT NULL, day TEXT NOT NULL,
                  created_at REAL NOT NULL, delivered_at REAL, done_at REAL, content_purge_at REAL,
                  meta_purge_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS castle_jobs_status ON castle_jobs (owner, status, created_at);
                CREATE INDEX IF NOT EXISTS castle_jobs_owner_day ON castle_jobs (owner, day);
                CREATE UNIQUE INDEX IF NOT EXISTS castle_jobs_idem ON castle_jobs (owner, idem_key) WHERE idem_key IS NOT NULL;
                """
            )
        for suffix in ("", "-wal", "-shm"):
            try:
                os.chmod(f"{self._path}{suffix}", 0o600)
            except OSError:
                pass

    # ---- sender side ----------------------------------------------------------------------------------------

    def enqueue(
        self, owner: str, topic: str, message: str, idem_key: str | None,
        *, max_open: int, daily_cap: int, now: float | None = None,
    ) -> dict:
        """Queue one job. Caps are counted and the row inserted in the same transaction. The idempotency key only
        ever returns the id and status of the original queueing, never an answer. A key whose job has EXPIRED is
        released (set to NULL on the old row) and a fresh job is queued: a retry after expiry must not hand back a dead
        id. Live jobs (queued, delivered, done, failed) keep returning their own id."""
        now = time.time() if now is None else now
        req_sha = _sha(topic, message)
        with self._tx() as conn:
            self._expire_stale(conn, now)
            if idem_key:
                row = conn.execute(
                    "SELECT id, status, req_sha FROM castle_jobs WHERE owner=? AND idem_key=?", (owner, idem_key)
                ).fetchone()
                if row is not None and row["status"] == "expired":
                    # Same transaction as the insert below, so the unique index never sees two owners of the key.
                    conn.execute(
                        "UPDATE castle_jobs SET idem_key=NULL WHERE id=? AND owner=? AND status='expired'",
                        (row["id"], owner),
                    )
                elif row is not None:
                    if not _same(row["req_sha"], req_sha):
                        raise CastleError("idempotency_conflict")
                    return {"id": row["id"], "status": row["status"], "replayed": True}
            (open_n,) = conn.execute(
                "SELECT COUNT(*) FROM castle_jobs WHERE owner=? AND status IN ('queued','delivered')", (owner,)
            ).fetchone()
            if open_n >= max_open:
                raise CastleError("queue_full")
            (day_n,) = conn.execute("SELECT COUNT(*) FROM castle_jobs WHERE owner=? AND day=?", (owner, _day(now))).fetchone()
            if day_n >= daily_cap:
                raise CastleError("daily_cap")
            job_id = uuid.uuid4().hex
            conn.execute(
                "INSERT INTO castle_jobs (id, owner, topic, message, m_len, status, idem_key, req_sha, day,"
                " created_at, meta_purge_at) VALUES (?,?,?,?,?, 'queued', ?,?,?,?,?)",
                (job_id, owner, topic, message, len(message), idem_key, req_sha, _day(now), now, now + META_TTL_S),
            )
        return {"id": job_id, "status": "queued", "replayed": False}

    def get(self, job_id: str, owner: str, now: float | None = None) -> dict | None:
        """The owner's own job, else None (the same answer as for a missing id). Read-only: changes nothing."""
        now = time.time() if now is None else now
        if not isinstance(job_id, str) or not ID_RE.fullmatch(job_id):
            return None
        with closing(self._connect()) as conn:
            row = conn.execute("SELECT * FROM castle_jobs WHERE id=? AND owner=?", (job_id, owner)).fetchone()
        if row is None:
            return None
        status = row["status"]
        if (status == "queued" and now - row["created_at"] >= QUEUED_TTL_S) or (
            status == "delivered" and now - row["delivered_at"] >= DELIVERED_TTL_S
        ):
            status = "expired"  # not yet swept: report what the sweep will make of it
        out: dict = {"id": row["id"], "status": status}
        if status in ("done", "failed"):
            if row["answer"] is None:
                out["purged"] = True
            else:
                out["answer"] = row["answer"]
        if row["err"]:
            out["err"] = row["err"]
        return out

    # ---- reader side ----------------------------------------------------------------------------------------

    def inbox(self, owner: str, now: float | None = None) -> list[dict]:
        """Hand the owner's oldest queued jobs (at most INBOX_BATCH) to the reader and mark them delivered, each by one
        conditional UPDATE. Never hands out a job twice."""
        now = time.time() if now is None else now
        out: list[dict] = []
        with self._tx() as conn:
            self._expire_stale(conn, now)
            rows = conn.execute(
                "SELECT id, topic, message, created_at FROM castle_jobs WHERE owner=? AND status='queued' AND message IS NOT NULL"
                " ORDER BY created_at LIMIT ?",
                (owner, INBOX_BATCH),
            ).fetchall()
            for row in rows:
                cur = conn.execute(
                    "UPDATE castle_jobs SET status='delivered', delivered_at=? WHERE id=? AND owner=? AND status='queued'",
                    (now, row["id"], owner),
                )
                if cur.rowcount == 1:
                    out.append(
                        {"id": row["id"], "topic": row["topic"], "message": row["message"], "created_at": row["created_at"]}
                    )
        return out

    def reply(self, job_id: str, owner: str, answer: str, status: str, now: float | None = None) -> str:
        """delivered -> done|failed exactly once. Returns "ok". Missing id or other owner: not_found. Not yet delivered,
        already final, or too late: a fixed CastleError (never silently accepted)."""
        now = time.time() if now is None else now
        with self._tx() as conn:
            self._expire_stale(conn, now)
            row = conn.execute("SELECT status FROM castle_jobs WHERE id=? AND owner=?", (job_id, owner)).fetchone()
            if row is None:
                raise CastleError("not_found")
            if row["status"] in ("done", "failed"):
                raise CastleError("already_final")  # an answer is accepted once, an identical second one too
            if row["status"] == "expired":
                raise CastleError("expired")
            if row["status"] != "delivered":
                raise CastleError("not_delivered")
            cur = conn.execute(
                "UPDATE castle_jobs SET status=?, answer=?, a_len=?, err=?, done_at=?, content_purge_at=?, message=NULL"
                " WHERE id=? AND owner=? AND status='delivered'",
                (
                    status, answer, len(answer.encode("utf-8")), None if status == "done" else "reader_failed",
                    now, now + CONTENT_TTL_S, job_id, owner,
                ),
            )
            if cur.rowcount != 1:
                raise CastleError("conflict")
        return "ok"

    # ---- housekeeping ---------------------------------------------------------------------------------------

    @staticmethod
    def _expire_stale(conn: sqlite3.Connection, now: float) -> None:
        conn.execute(
            "UPDATE castle_jobs SET status='expired', err='expired', message=NULL, done_at=?, content_purge_at=?"
            " WHERE (status='queued' AND created_at<=?) OR (status='delivered' AND delivered_at<=?)",
            (now, now + CONTENT_TTL_S, now - QUEUED_TTL_S, now - DELIVERED_TTL_S),
        )

    def expire_open(self, err: str = "disabled", now: float | None = None) -> int:
        """Kill switch: every queued or delivered job becomes expired and its text is dropped at once, so nothing
        queued before the switch can be fetched or answered afterwards."""
        now = time.time() if now is None else now
        with self._tx() as conn:
            return conn.execute(
                "UPDATE castle_jobs SET status='expired', err=?, message=NULL, done_at=?, content_purge_at=?"
                " WHERE status IN ('queued','delivered')",
                (err, now, now),
            ).rowcount

    def sweep(self, now: float | None = None) -> None:
        """Stale jobs -> expired, old content cleared, old metadata deleted."""
        now = time.time() if now is None else now
        with self._tx() as conn:
            self._expire_stale(conn, now)
            conn.execute(
                "UPDATE castle_jobs SET message=NULL, answer=NULL WHERE status IN ('done','failed','expired')"
                " AND content_purge_at<=? AND (message IS NOT NULL OR answer IS NOT NULL)",
                (now,),
            )
            conn.execute("DELETE FROM castle_jobs WHERE meta_purge_at<=?", (now,))


def expire_if_exists(path: Path, err: str = "disabled") -> int:
    """Kill switch helper: invalidate open jobs, but only when the database already exists (never creates it)."""
    if not Path(path).exists():
        return 0
    return CastleStore.for_path(path).expire_open(err)
