"""Cloud identity ledger, independent of recording deletion."""

from contextlib import closing
import hashlib
from pathlib import Path
import sqlite3


class ScannerLedger:
    def __init__(self, database: Path):
        self.database = database

    def initialize(self):
        with closing(sqlite3.connect(self.database)) as db, db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS scan_accounts (
                    account TEXT PRIMARY KEY, initialized INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS source_ledger (
                    account TEXT NOT NULL, resource TEXT NOT NULL,
                    fingerprint TEXT NOT NULL, observations INTEGER NOT NULL,
                    handled INTEGER NOT NULL,
                    PRIMARY KEY(account, resource)
                );
            """)

    @staticmethod
    def fingerprint(item: dict) -> str:
        fields = (item["size"], item.get("sha256"), item.get("md5"), item.get("modified"))
        return hashlib.sha256(repr(fields).encode("utf-8")).hexdigest()

    @classmethod
    def mark_handled(cls, db, account: str, item: dict):
        db.execute("""
            INSERT INTO source_ledger VALUES (?,?,?,1,1)
            ON CONFLICT(account,resource) DO UPDATE SET handled=1
        """, (account, item["resource_id"], cls.fingerprint(item)))

    def observe(self, account: str, snapshot: list[dict], enqueue, *, guard=None):
        """A complete snapshot only; enqueue writes jobs using the same transaction."""
        if len({item["resource_id"] for item in snapshot}) != len(snapshot):
            raise ValueError("duplicate cloud identity")
        with closing(sqlite3.connect(self.database, timeout=10)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if guard is not None and not guard(db):
                return False
            db.execute("INSERT INTO scan_accounts VALUES (?,0) ON CONFLICT DO NOTHING", (account,))
            initialized = db.execute(
                "SELECT initialized FROM scan_accounts WHERE account=?", (account,),
            ).fetchone()[0]
            present = {item["resource_id"] for item in snapshot}
            pending = db.execute("""
                SELECT resource FROM source_ledger WHERE account=? AND handled=0 AND observations>0
            """, (account,))
            db.executemany("""
                UPDATE source_ledger SET observations=0 WHERE account=? AND resource=?
            """, [(account, resource) for (resource,) in pending if resource not in present])
            for item in snapshot:
                resource = item["resource_id"]
                fingerprint = self.fingerprint(item)
                db.execute("""
                    INSERT INTO source_ledger VALUES (?,?,?,1,?)
                    ON CONFLICT(account,resource) DO UPDATE SET
                        observations = CASE WHEN fingerprint=excluded.fingerprint
                            THEN observations+1 ELSE 1 END,
                        fingerprint=excluded.fingerprint
                """, (account, resource, fingerprint, int(not initialized)))
                row = db.execute("""
                    SELECT observations,handled FROM source_ledger WHERE account=? AND resource=?
                """, (account, resource)).fetchone()
                if row[0] >= 2 and not row[1]:
                    enqueue(db, item)
                    db.execute("UPDATE source_ledger SET handled=1 WHERE account=? AND resource=?",
                               (account, resource))
            db.execute("UPDATE scan_accounts SET initialized=1 WHERE account=?", (account,))
            return True
