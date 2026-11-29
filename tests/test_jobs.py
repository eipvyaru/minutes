from contextlib import closing
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest

from minutes.jobs import JobQueue


class JobQueueTests(unittest.TestCase):
    def setUp(self):
        scratch = Path(os.environ["MINUTES_TEST_TMP"])
        self.temp = tempfile.TemporaryDirectory(dir=scratch)
        self.addCleanup(self.temp.cleanup)
        self.database = Path(self.temp.name) / "jobs.db"
        self.queue = JobQueue(self.database)
        self.queue.initialize()

    def test_duplicate_delivery_and_single_worker(self):
        first_id = self.queue.enqueue("recording-1", "receiving")
        self.assertEqual(first_id, self.queue.enqueue("recording-1", "extracting"))
        self.queue.enqueue("recording-2", "receiving")
        job = self.queue.claim(now=10, lease_seconds=5)
        self.assertEqual((job.id, job.stage), (first_id, "receiving"))
        self.assertIsNone(self.queue.claim(now=11, lease_seconds=5))
        self.assertTrue(self.queue.complete(job, now=12))
        self.assertEqual(self.queue.claim(now=12, lease_seconds=5).key, "recording-2")

    def test_worker_heartbeat_is_singleton_and_refreshes_timestamp(self):
        self.queue.heartbeat(now=100)
        self.queue.heartbeat(now=105)
        with closing(sqlite3.connect(self.database)) as db:
            rows = db.execute("SELECT singleton, updated_at FROM worker_heartbeat").fetchall()
        self.assertEqual(rows, [(1, 105.0)])

    def test_retry_delay_and_ceiling(self):
        self.queue.enqueue("recording-1", "receiving")
        job = self.queue.claim(now=10, lease_seconds=10)
        self.assertTrue(self.queue.fail(job, max_failures=2, retry_delay=3, now=12))
        self.assertIsNone(self.queue.claim(now=14, lease_seconds=10))
        retry = self.queue.claim(now=15, lease_seconds=10)
        self.assertEqual(retry.failures, 1)
        self.assertTrue(self.queue.fail(retry, max_failures=2, retry_delay=3, now=16))
        self.assertIsNone(self.queue.claim(now=30, lease_seconds=10))

    def test_exhausted_transient_job_can_be_reopened_without_losing_attempt_history(self):
        self.queue.enqueue("cloud-recording:initial", "cloud")
        first = self.queue.claim(now=10, lease_seconds=10)
        self.assertTrue(self.queue.fail(first, max_failures=1, retry_delay=30, now=11))
        self.assertIsNone(self.queue.claim(now=41, lease_seconds=10))
        self.assertTrue(self.queue.requeue_failed(first.key, now=42))
        resumed = self.queue.claim(now=42, lease_seconds=10)
        self.assertEqual((resumed.stage, resumed.failures), ("cloud", 1))

    def test_current_cloud_retry_policy_shortens_existing_long_wait(self):
        self.queue.enqueue("cloud-recording:initial", "cloud")
        job = self.queue.claim(now=100, lease_seconds=10)
        self.assertTrue(self.queue.fail(job, max_failures=10000, retry_delay=300, now=101))
        self.assertEqual(self.queue.cap_pending_delay("cloud", 15, now=102), 1)
        self.assertIsNone(self.queue.claim(now=116, lease_seconds=10))
        retry = self.queue.claim(now=117, lease_seconds=10)
        self.assertEqual(retry.key, "cloud-recording:initial")

    def test_cancel_invalidates_lease_and_blocks_duplicate(self):
        job_id = self.queue.enqueue("recording-1", "receiving")
        job = self.queue.claim(now=10, lease_seconds=10)
        self.assertTrue(self.queue.cancel(job.key))
        self.assertFalse(self.queue.renew(job, now=11, lease_seconds=20))
        self.assertFalse(self.queue.checkpoint(job, "extracting", now=11))
        self.assertFalse(self.queue.complete(job, now=11))
        self.assertEqual(job_id, self.queue.enqueue(job.key, "receiving"))
        self.assertIsNone(self.queue.claim(now=30, lease_seconds=10))

    def test_expired_lease_fences_old_worker(self):
        self.queue.enqueue("recording-1", "receiving")
        first = self.queue.claim(now=10, lease_seconds=5)
        self.assertTrue(self.queue.renew(first, now=13, lease_seconds=5))
        self.assertIsNone(self.queue.claim(now=16, lease_seconds=5))
        second = self.queue.claim(now=18, lease_seconds=5)
        self.assertEqual(first.id, second.id)
        self.assertNotEqual(first.lease, second.lease)
        self.assertFalse(self.queue.complete(first, now=19))
        self.assertTrue(self.queue.complete(second, now=19))

    def test_recurring_worker_exit_exhausts_recovery(self):
        self.queue.enqueue("crashing", "receiving")
        self.queue.enqueue("healthy", "receiving")
        for now in (10, 15, 20):
            self.assertEqual(self.queue.claim(now=now, lease_seconds=5).key, "crashing")
        self.assertEqual(self.queue.claim(now=25, lease_seconds=5).key, "healthy")

    def test_checkpoint_and_stage_data_roll_back_together(self):
        self.queue.enqueue("recording-1", "receiving")
        job = self.queue.claim(now=10, lease_seconds=5)

        def write_output(db):
            db.execute("CREATE TABLE stage_output (content TEXT)")
            db.execute("INSERT INTO stage_output VALUES ('fixture')")

        def write_then_fail(db):
            write_output(db)
            raise RuntimeError("injected failure")

        with self.assertRaisesRegex(RuntimeError, "injected failure"):
            self.queue.checkpoint(job, "extracting", now=11, write=write_then_fail)
        self.assertTrue(self.queue.checkpoint(job, "extracting", now=12, write=write_output))
        self.assertEqual(self.queue.claim(now=13, lease_seconds=5).stage, "extracting")
        with closing(sqlite3.connect(self.database)) as db:
            self.assertEqual(db.execute("SELECT content FROM stage_output").fetchall(), [("fixture",)])

    def test_process_exit_before_and_after_checkpoint(self):
        child = """
import os, sys
from pathlib import Path
from minutes.jobs import JobQueue
queue = JobQueue(Path(sys.argv[1]))
job = queue.claim(now=float(sys.argv[2]), lease_seconds=5)
assert job is not None
if sys.argv[3] == 'checkpoint':
    assert queue.checkpoint(job, 'extracting', now=float(sys.argv[2]) + 1)
os._exit(17)
"""
        self.queue.enqueue("recording-1", "receiving")
        for now, action in ((10, "claim"), (15, "checkpoint")):
            result = subprocess.run(
                [sys.executable, "-c", child, str(self.database), str(now), action],
                check=False,
                timeout=10,
            )
            self.assertEqual(result.returncode, 17)
        resumed = JobQueue(self.database).claim(now=17, lease_seconds=5)
        self.assertEqual((resumed.key, resumed.stage), ("recording-1", "extracting"))


if __name__ == "__main__":
    unittest.main()
