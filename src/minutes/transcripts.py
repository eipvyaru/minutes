"""Durable transcript segments with stable source references."""

from contextlib import closing
import hashlib
from pathlib import Path
import sqlite3


class Transcripts:
    def __init__(self, database: Path):
        self.database = database

    def initialize(self):
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS transcript_segments (
                    recording TEXT NOT NULL,
                    segment INTEGER NOT NULL CHECK(segment >= 0),
                    checksum TEXT NOT NULL,
                    text TEXT NOT NULL,
                    PRIMARY KEY(recording, segment)
                )
            """)

    @staticmethod
    def save(db, recording: str, segment: int, text: str):
        """Use the queue checkpoint's fenced transaction."""
        checksum = hashlib.sha256(text.encode("utf-8")).hexdigest()
        existing = db.execute(
            "SELECT checksum FROM transcript_segments WHERE recording=? AND segment=?",
            (recording, segment),
        ).fetchone()
        if existing and existing[0] != checksum:
            raise ValueError("conflicting transcript segment")
        db.execute(
            "INSERT INTO transcript_segments VALUES (?, ?, ?, ?) ON CONFLICT DO NOTHING",
            (recording, segment, checksum, text),
        )

    def read(self, recording: str, expected_segments: int) -> str:
        with closing(sqlite3.connect(self.database)) as db:
            rows = db.execute(
                "SELECT segment,text FROM transcript_segments WHERE recording=? ORDER BY segment",
                (recording,),
            ).fetchall()
        if expected_segments < 1 or [row[0] for row in rows] != list(range(expected_segments)):
            raise ValueError("transcript has missing segments")
        return "\n".join(row[1] for row in rows)
