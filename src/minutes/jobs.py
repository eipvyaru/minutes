"""Durable, fenced SQLite jobs for the single heavy worker."""

from contextlib import closing
from dataclasses import dataclass
import math
from pathlib import Path
import sqlite3
import time
from uuid import uuid4


@dataclass(frozen=True)
class Job:
    id: int
    key: str
    stage: str
    lease: str
    failures: int


class JobQueue:
    def __init__(self, database: Path):
        self.database = database

    def _connect(self):
        connection = sqlite3.connect(self.database, timeout=10)
        connection.row_factory = sqlite3.Row
        return connection

    def initialize(self):
        with closing(self._connect()) as db, db:
            db.execute("PRAGMA journal_mode = WAL").fetchone()
            db.execute("""
                CREATE TABLE IF NOT EXISTS jobs (
                    id INTEGER PRIMARY KEY,
                    job_key TEXT NOT NULL UNIQUE,
                    stage TEXT NOT NULL,
                    state TEXT NOT NULL DEFAULT 'pending'
                        CHECK (state IN ('pending', 'running', 'done', 'failed', 'cancelled')),
                    failures INTEGER NOT NULL DEFAULT 0,
                    expired_claims INTEGER NOT NULL DEFAULT 0,
                    available_at REAL NOT NULL DEFAULT 0,
                    lease TEXT,
                    lease_until REAL
                )
            """)
            db.execute("""
                CREATE INDEX IF NOT EXISTS jobs_schedule
                ON jobs (state, available_at, lease_until, id)
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS worker_heartbeat (
                    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
                    updated_at REAL NOT NULL
                )
            """)

    def heartbeat(self, *, now: float | None = None) -> None:
        """Persist worker liveness for deployment readiness checks."""
        with closing(self._connect()) as db, db:
            db.execute("""
                INSERT INTO worker_heartbeat(singleton, updated_at) VALUES (1, ?)
                ON CONFLICT(singleton) DO UPDATE SET updated_at=excluded.updated_at
            """, (time.time() if now is None else now,))

    def enqueue(self, key: str, stage: str) -> int:
        with closing(self._connect()) as db, db:
            db.execute(
                "INSERT INTO jobs (job_key, stage) VALUES (?, ?) ON CONFLICT (job_key) DO NOTHING",
                (key, stage),
            )
            return db.execute("SELECT id FROM jobs WHERE job_key = ?", (key,)).fetchone()[0]

    def claim(self, *, lease_seconds: float, now: float | None = None) -> Job | None:
        if not math.isfinite(lease_seconds) or lease_seconds <= 0:
            raise ValueError("lease_seconds must be positive")
        lease = uuid4().hex
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            now = time.time() if now is None else now
            db.execute("""
                UPDATE jobs SET state = 'failed', lease = NULL, lease_until = NULL
                WHERE state = 'running' AND lease_until <= ? AND expired_claims >= 2
            """, (now,))
            row = db.execute("""
                UPDATE jobs SET state = 'running', lease = ?, lease_until = ?,
                    expired_claims = expired_claims + (state = 'running')
                WHERE id = (
                    SELECT id FROM jobs
                    WHERE (state = 'pending' AND available_at <= ?)
                       OR (state = 'running' AND lease_until <= ?)
                    ORDER BY id LIMIT 1
                )
                AND NOT EXISTS (
                    SELECT 1 FROM jobs WHERE state = 'running' AND lease_until > ?
                )
                RETURNING id, job_key, stage, failures
            """, (lease, now + lease_seconds, now, now, now)).fetchone()
            if row is None:
                return None
            return Job(row["id"], row["job_key"], row["stage"], lease, row["failures"])

    def renew(self, job: Job, *, lease_seconds: float, now: float | None = None) -> bool:
        if not math.isfinite(lease_seconds) or lease_seconds <= 0:
            raise ValueError("lease_seconds must be positive")
        return self._leased_update(job, "lease_until = ?", lambda at: (at + lease_seconds,), now)

    def checkpoint(self, job: Job, next_stage: str, *, now: float | None = None, write=None) -> bool:
        return self._leased_update(
            job,
            """
            stage = ?, state = 'pending', failures = 0, expired_claims = 0,
            available_at = ?, lease = NULL, lease_until = NULL
            """,
            lambda at: (next_stage, at),
            now,
            write=write,
        )

    def complete(self, job: Job, *, now: float | None = None, write=None) -> bool:
        return self._leased_update(
            job, "state = 'done', lease = NULL, lease_until = NULL", lambda at: (), now, write=write,
        )

    def fail(
        self, job: Job, *, max_failures: int, retry_delay: float, now: float | None = None,
    ) -> bool:
        if max_failures < 1 or not math.isfinite(retry_delay) or retry_delay < 0:
            raise ValueError("invalid retry limit or delay")
        return self._leased_update(
            job,
            """
            failures = failures + 1,
            state = CASE WHEN failures + 1 >= ? THEN 'failed' ELSE 'pending' END,
            available_at = ?, lease = NULL, lease_until = NULL
            """,
            lambda at: (max_failures, at + retry_delay),
            now,
        )

    def requeue_failed(self, key: str, *, now: float | None = None) -> bool:
        """Reopen an exhausted retryable job while preserving its attempt count."""
        with closing(self._connect()) as db, db:
            now = time.time() if now is None else now
            result = db.execute("""
                UPDATE jobs SET state='pending', available_at=?
                WHERE job_key=? AND state='failed'
            """, (now, key))
            return result.rowcount == 1

    def cap_pending_delay(self, stage: str, max_delay: float, *, now: float | None = None) -> int:
        """Shorten already scheduled jobs to the current stage retry policy."""
        if not stage or not math.isfinite(max_delay) or max_delay < 0:
            raise ValueError("invalid stage or maximum delay")
        with closing(self._connect()) as db, db:
            now = time.time() if now is None else now
            result = db.execute("""
                UPDATE jobs SET available_at=?
                WHERE stage=? AND state='pending' AND available_at>?
            """, (now + max_delay, stage, now + max_delay))
            return result.rowcount

    def cancel(self, key: str) -> bool:
        with closing(self._connect()) as db, db:
            result = db.execute("""
                UPDATE jobs SET state = 'cancelled', lease = NULL, lease_until = NULL
                WHERE job_key = ? AND state IN ('pending', 'running')
            """, (key,))
            return result.rowcount == 1

    def _leased_update(self, job, assignments, parameters, now, *, write=None):
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            now = time.time() if now is None else now
            result = db.execute(f"""
                UPDATE jobs SET {assignments}
                WHERE id = ? AND state = 'running' AND lease = ? AND lease_until > ?
            """, (*parameters(now), job.id, job.lease, now))
            if result.rowcount != 1:
                return False
            if write is not None:
                write(db)
            return True
