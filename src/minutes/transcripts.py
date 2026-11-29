"""Durable transcript segments with stable source references."""

from contextlib import closing
import hashlib
from pathlib import Path
import sqlite3
import re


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

    def read(self, recording: str, expected_segments: int, *, manifest=None) -> str:
        with closing(sqlite3.connect(self.database)) as db:
            rows = db.execute(
                "SELECT segment,text FROM transcript_segments WHERE recording=? ORDER BY segment",
                (recording,),
            ).fetchall()
        if expected_segments < 1 or [row[0] for row in rows] != list(range(expected_segments)):
            raise ValueError("transcript has missing segments")
        merged = merge_overlaps(dict(rows), manifest or [])
        return "\n".join(merged[index] for index in range(expected_segments))


def merge_overlaps(segments: dict[int, str], manifest: list[dict]) -> dict[int, str]:
    """Remove exact repeated words only where Media declared an audio overlap."""
    overlaps = {entry["index"]: entry.get("overlap_ms", 0) for entry in manifest
                if isinstance(entry, dict) and type(entry.get("index")) is int}
    merged = {}
    previous = ""
    for index, current in sorted(segments.items()):
        overlap = overlaps.get(index, 0)
        if type(overlap) is int and overlap > 0 and previous.strip() and current.strip():
            left = list(re.finditer(r"\S+", previous))
            right = list(re.finditer(r"\S+", current))
            limit = min(len(left), len(right), 12, max(2, (overlap * 6 + 999) // 1000))
            for count in range(limit, 1, -1):
                tail = [re.sub(r"\W+", "", word.group()).casefold() for word in left[-count:]]
                head = [re.sub(r"\W+", "", word.group()).casefold() for word in right[:count]]
                if tail == head and all(tail):
                    current = current[right[count - 1].end():].lstrip()
                    break
        merged[index] = current
        previous = current
    return merged
