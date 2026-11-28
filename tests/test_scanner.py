import os
from pathlib import Path
import tempfile
import unittest

from minutes.scanner import ScannerLedger


class ScannerTests(unittest.TestCase):
    def test_baseline_new_files_and_no_repeat_after_change(self):
        with tempfile.TemporaryDirectory(dir=os.environ["MINUTES_TEST_TMP"]) as folder:
            ledger = ScannerLedger(Path(folder) / "state.db")
            ledger.initialize()
            enqueued = []

            def enqueue(db, item):
                enqueued.append(item["resource_id"])

            old = {"resource_id": "old", "size": 10}
            new = {"resource_id": "new", "size": 20}
            ledger.observe("account", [old], enqueue)
            ledger.observe("account", [old, new], enqueue)
            self.assertEqual(enqueued, [])
            ledger.observe("account", [old, new], enqueue)
            self.assertEqual(enqueued, ["new"])
            new["size"] = 30
            ledger.observe("account", [new], enqueue)
            ledger.observe("account", [old, new], enqueue)
            self.assertEqual(enqueued, ["new"])
