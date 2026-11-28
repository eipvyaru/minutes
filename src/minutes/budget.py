"""Transactional reservation of physical provider attempts in kopecks."""

from contextlib import closing
from dataclasses import dataclass
from math import isfinite
from pathlib import Path
import sqlite3
import time
from uuid import uuid4

RELEASE_CAP_KOPECKS = 20_000
SCOPES = frozenset(("AUTOMATED_TESTS", "INTERACTIVE"))


@dataclass(frozen=True)
class Authorization:
    id: str
    scope: str
    starts_at: float
    ends_at: float
    max_kopecks: int
    base: int
    retries: int
    reserve: int


class BudgetDenied(RuntimeError):
    pass


class BudgetLedger:
    def __init__(self, database: Path):
        self.database = database

    def initialize(self):
        with closing(sqlite3.connect(self.database, timeout=10)) as db, db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS paid_authorizations (
                    id TEXT PRIMARY KEY NOT NULL,
                    scope TEXT NOT NULL UNIQUE
                        CHECK (scope IN ('AUTOMATED_TESTS', 'INTERACTIVE')),
                    starts_at REAL NOT NULL,
                    ends_at REAL NOT NULL CHECK (ends_at > starts_at),
                    max_kopecks INTEGER NOT NULL CHECK (max_kopecks > 0),
                    base INTEGER NOT NULL CHECK (base >= 0),
                    retries INTEGER NOT NULL CHECK (retries >= 0),
                    reserve INTEGER NOT NULL CHECK (reserve >= 0)
                )
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS paid_attempts (
                    id TEXT PRIMARY KEY,
                    authorization TEXT NOT NULL,
                    scope TEXT NOT NULL,
                    operation TEXT NOT NULL,
                    bucket TEXT NOT NULL CHECK (bucket IN ('base', 'retry', 'reserve')),
                    reserved INTEGER NOT NULL CHECK (reserved > 0),
                    actual INTEGER CHECK (actual >= 0),
                    request_id TEXT,
                    created_at REAL NOT NULL
                )
            """)
            db.execute("""
                CREATE INDEX IF NOT EXISTS paid_attempts_authorization
                ON paid_attempts (authorization, scope, operation)
            """)
            columns = {row[1] for row in db.execute("PRAGMA table_info(paid_attempts)")}
            if "request_id" not in columns:
                db.execute("ALTER TABLE paid_attempts ADD COLUMN request_id TEXT")

    def attach_request_id(self, attempt: str, request_id: str):
        if not request_id or len(request_id) > 200:
            raise ValueError("invalid provider request ID")
        with closing(sqlite3.connect(self.database, timeout=10)) as db, db:
            changed = db.execute("""
                UPDATE paid_attempts SET request_id=?
                WHERE id=? AND (request_id IS NULL OR request_id=?)
            """, (request_id, attempt, request_id)).rowcount
        if changed != 1:
            raise ValueError("unknown attempt or conflicting provider request ID")

    def get_authorization(self, scope: str) -> Authorization | None:
        if scope not in SCOPES:
            raise ValueError("unknown budget scope")
        with closing(sqlite3.connect(self.database, timeout=10)) as db:
            row = db.execute("""
                SELECT id,scope,starts_at,ends_at,max_kopecks,base,retries,reserve
                FROM paid_authorizations WHERE scope=?
            """, (scope,)).fetchone()
        return Authorization(*row) if row else None

    def authorize(self, auth: Authorization):
        """Persist one explicit OWNER decision for this release and scope."""
        if (
            not isinstance(auth.id, str)
            or not auth.id.strip()
            or auth.scope not in SCOPES
            or not all(type(value) in (int, float) and isfinite(value)
                       for value in (auth.starts_at, auth.ends_at))
            or auth.starts_at >= auth.ends_at
            or type(auth.max_kopecks) is not int
            or not 0 < auth.max_kopecks <= RELEASE_CAP_KOPECKS
            or not all(type(value) is int and value >= 0
                       for value in (auth.base, auth.retries, auth.reserve))
        ):
            raise BudgetDenied("invalid authorization")
        with closing(sqlite3.connect(self.database, timeout=10)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            conflicts_with_attempts = db.execute("""
                SELECT 1 FROM paid_attempts
                WHERE (authorization = ? AND scope <> ?)
                   OR (scope = ? AND authorization <> ?)
                LIMIT 1
            """, (auth.id, auth.scope, auth.scope, auth.id)).fetchone()
            if conflicts_with_attempts is not None:
                raise BudgetDenied("legacy attempts conflict with authorization")
            db.execute("""
                INSERT INTO paid_authorizations
                    (id, scope, starts_at, ends_at, max_kopecks, base, retries, reserve)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT DO NOTHING
            """, (
                auth.id, auth.scope, auth.starts_at, auth.ends_at, auth.max_kopecks,
                auth.base, auth.retries, auth.reserve,
            ))
            self._require_authorization(db, auth)

    @staticmethod
    def _require_authorization(db: sqlite3.Connection, auth: Authorization):
        row = db.execute("""
            SELECT id, scope, starts_at, ends_at, max_kopecks, base, retries, reserve
            FROM paid_authorizations WHERE id = ?
        """, (auth.id,)).fetchone()
        if row is None or Authorization(*row) != auth:
            raise BudgetDenied("authorization was not registered or differs from the registered decision")

    def reserve(
        self, auth: Authorization, operation: str, bucket: str, upper_kopecks: int,
    ) -> str:
        limits = {"base": auth.base, "retry": auth.retries, "reserve": auth.reserve}
        if not operation or bucket not in limits or type(upper_kopecks) is not int or upper_kopecks <= 0:
            raise BudgetDenied("invalid attempt or missing cost bound")
        attempt = uuid4().hex
        with closing(sqlite3.connect(self.database, timeout=10)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            self._require_authorization(db, auth)
            now = time.time()
            if not auth.starts_at <= now < auth.ends_at:
                raise BudgetDenied("authorization is inactive")
            if db.execute("SELECT 1 FROM paid_attempts WHERE authorization=? AND actual IS NULL LIMIT 1",
                          (auth.id,)).fetchone():
                raise BudgetDenied("scope has an unreconciled provider charge")
            operation_attempts, unknown = db.execute("""
                SELECT count(*), count(*) - count(actual)
                FROM paid_attempts WHERE authorization = ? AND scope = ? AND operation = ?
            """, (auth.id, auth.scope, operation)).fetchone()
            if unknown or (operation_attempts != 1 if bucket == "retry" else operation_attempts != 0):
                raise BudgetDenied("operation has unresolved spend or exhausted attempts")
            used, amount = db.execute("""
                SELECT coalesce(sum(bucket = ?), 0), coalesce(sum(coalesce(actual, reserved)), 0)
                FROM paid_attempts WHERE authorization = ? AND scope = ?
            """, (bucket, auth.id, auth.scope)).fetchone()
            if used >= limits[bucket] or amount + upper_kopecks > auth.max_kopecks:
                raise BudgetDenied("authorized attempt or expense limit reached")
            release_amount, overrun = db.execute("""
                SELECT coalesce(sum(coalesce(actual, reserved)), 0),
                    coalesce(max(actual > reserved), 0)
                FROM paid_attempts
            """).fetchone()
            if overrun or release_amount + upper_kopecks > RELEASE_CAP_KOPECKS:
                raise BudgetDenied("release expense limit reached or reserved cost exceeded")
            db.execute("""
                INSERT INTO paid_attempts
                    (id, authorization, scope, operation, bucket, reserved, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
            """, (attempt, auth.id, auth.scope, operation, bucket, upper_kopecks, now))
        return attempt

    def settle(self, attempt: str, actual_kopecks: int):
        if type(actual_kopecks) is not int or actual_kopecks < 0:
            raise ValueError("actual charge must be a nonnegative integer")
        with closing(sqlite3.connect(self.database, timeout=10)) as db, db:
            row = db.execute("""
                UPDATE paid_attempts SET actual = ?
                WHERE id = ? AND (actual IS NULL OR actual = ?)
                RETURNING reserved
            """, (actual_kopecks, attempt, actual_kopecks)).fetchone()
            if row is None:
                raise ValueError("unknown attempt or conflicting settlement")
        if actual_kopecks > row[0]:
            raise BudgetDenied("provider charge exceeded the reserved bound")
