import os
from pathlib import Path
import tempfile
import unittest

from minutes.jobs import JobQueue
from minutes.transcripts import Transcripts


class TranscriptTests(unittest.TestCase):
    def test_fenced_segment_checkpoint_and_verbatim_order(self):
        with tempfile.TemporaryDirectory(dir=os.environ["MINUTES_TEST_TMP"]) as folder:
            path = Path(folder) / "state.db"
            queue = JobQueue(path)
            queue.initialize()
            transcripts = Transcripts(path)
            transcripts.initialize()
            queue.enqueue("r", "asr-0")
            job = queue.claim(now=1, lease_seconds=10)
            self.assertTrue(queue.checkpoint(
                job, "asr-1", now=2,
                write=lambda db: transcripts.save(db, "r", 0, "Первое предложение."),
            ))
            self.assertFalse(queue.checkpoint(
                job, "asr-1", now=3,
                write=lambda db: transcripts.save(db, "r", 0, "Подмена"),
            ))
            self.assertEqual(transcripts.read("r", 1), "Первое предложение.")
            with self.assertRaises(ValueError):
                transcripts.read("r", 2)
