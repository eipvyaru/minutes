"""Recording metadata and deletion tombstones."""

from contextlib import closing
from pathlib import Path
import sqlite3
import time
from uuid import uuid4


class Recordings:
    def __init__(self, database: Path):
        self.database = database

    def connect(self):
        db = sqlite3.connect(self.database, timeout=10)
        db.row_factory = sqlite3.Row
        return db

    def initialize(self):
        with closing(self.connect()) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS recordings (
                id TEXT PRIMARY KEY, filename TEXT NOT NULL, created REAL NOT NULL,
                expires REAL NOT NULL, status TEXT NOT NULL, deleted INTEGER NOT NULL DEFAULT 0,
                error TEXT, media_job TEXT, segment_count INTEGER, instruction TEXT NOT NULL DEFAULT '',
                minutes_json TEXT, document TEXT, pending_instruction TEXT
            )""")
            db.execute("CREATE TABLE IF NOT EXISTS cleanup_jobs (recording TEXT PRIMARY KEY, media_job TEXT)")
            columns = {row[1] for row in db.execute("PRAGMA table_info(recordings)")}
            if "pending_instruction" not in columns:
                db.execute("ALTER TABLE recordings ADD COLUMN pending_instruction TEXT")
            if "duration_seconds" not in columns:
                db.execute("ALTER TABLE recordings ADD COLUMN duration_seconds INTEGER NOT NULL DEFAULT 0")
            if "has_video" not in columns:
                db.execute("ALTER TABLE recordings ADD COLUMN has_video INTEGER NOT NULL DEFAULT 0")
            if "media_segments_json" not in columns:
                db.execute("ALTER TABLE recordings ADD COLUMN media_segments_json TEXT")
            if "analysis_scope" not in columns:
                db.execute("ALTER TABLE recordings ADD COLUMN analysis_scope TEXT NOT NULL DEFAULT 'INTERACTIVE'")

    def create(self, filename: str, analysis_scope: str = "INTERACTIVE"):
        if analysis_scope not in {"INTERACTIVE", "UNAUTHORIZED_AUTOMATION"}:
            raise ValueError("invalid analysis scope")
        identifier = uuid4().hex
        now = time.time()
        with closing(self.connect()) as db, db:
            db.execute("""INSERT INTO recordings
                (id,filename,created,expires,status,analysis_scope) VALUES(?,?,?,?,?,?)""",
                (identifier, filename, now, now + 48 * 3600, "RECEIVING", analysis_scope))
        return identifier

    def mark_received(self, identifier: str) -> bool:
        """Publish a fully written source and its job in one idempotent transaction."""
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT status FROM recordings WHERE id=? AND deleted=0", (identifier,)).fetchone()
            if row is None or row["status"] not in {"RECEIVING", "RECEIVED"}:
                return False
            db.execute("UPDATE recordings SET status='RECEIVED' WHERE id=? AND status='RECEIVING' AND deleted=0",
                       (identifier,))
            db.execute("INSERT INTO jobs(job_key,stage) VALUES (?, 'media') ON CONFLICT(job_key) DO NOTHING",
                       (identifier + ":initial",))
            return True

    def list(self):
        with closing(self.connect()) as db:
            return [dict(row) for row in db.execute("""
                SELECT recordings.*, jobs.stage AS job_stage, jobs.state AS job_state,
                    jobs.failures AS job_failures, jobs.available_at AS job_available_at,
                    (SELECT count(*) FROM transcript_segments AS s WHERE s.recording=recordings.id)
                        AS completed_segments
                FROM recordings LEFT JOIN jobs ON jobs.job_key=recordings.id || ':initial'
                WHERE recordings.deleted=0 ORDER BY recordings.created DESC
            """)]

    def get(self, identifier):
        with closing(self.connect()) as db:
            row = db.execute("SELECT * FROM recordings WHERE id=? AND deleted=0", (identifier,)).fetchone()
            return dict(row) if row else None

    def update(self, identifier, **values):
        allowed = {"status", "error", "media_job", "segment_count", "instruction", "minutes_json", "document", "pending_instruction", "duration_seconds", "has_video", "media_segments_json"}
        if not values or not values.keys() <= allowed:
            raise ValueError("invalid recording update")
        with closing(self.connect()) as db, db:
            return db.execute(
                "UPDATE recordings SET " + ",".join(f"{key}=?" for key in values)
                + " WHERE id=? AND deleted=0", (*values.values(), identifier),
            ).rowcount == 1

    def delete(self, identifier):
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("INSERT INTO cleanup_jobs SELECT id,media_job FROM recordings WHERE id=? ON CONFLICT DO NOTHING", (identifier,))
            db.execute("""UPDATE recordings SET deleted=1,status='DELETED',filename='',instruction='',
                       minutes_json=NULL,document=NULL,pending_instruction=NULL WHERE id=?""", (identifier,))
            db.execute("UPDATE jobs SET state='cancelled',lease=NULL,lease_until=NULL WHERE job_key LIKE ?",
                       (identifier + ":%",))
            db.execute("DELETE FROM transcript_segments WHERE recording=?", (identifier,))
            db.execute("DELETE FROM cloud_imports WHERE recording=?", (identifier,))
