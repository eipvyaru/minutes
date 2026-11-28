from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import os
from pathlib import Path
import tempfile
import time
import unittest

from minutes.budget import Authorization, BudgetDenied, BudgetLedger


class BudgetTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory(dir=os.environ["MINUTES_TEST_TMP"])
        self.addCleanup(scratch.cleanup)
        self.ledger = BudgetLedger(Path(scratch.name) / "budget.db")
        self.ledger.initialize()
        now = time.time()
        self.auth = Authorization("test", "AUTOMATED_TESTS", now - 10, now + 60, 100, 10, 2, 2)
        self.ledger.authorize(self.auth)

    def test_concurrent_reservations_share_the_cap(self):
        def submit(index):
            try:
                return self.ledger.reserve(self.auth, str(index), "base", 30)
            except BudgetDenied:
                return None

        with ThreadPoolExecutor(max_workers=8) as workers:
            attempts = list(workers.map(submit, range(8)))
        self.assertEqual(sum(attempt is not None for attempt in attempts), 1)

    def test_unknown_charge_blocks_retry(self):
        attempt = self.ledger.reserve(self.auth, "analysis", "base", 70)
        self.ledger.attach_request_id(attempt, "provider-1")
        self.ledger.attach_request_id(attempt, "provider-1")
        with self.assertRaises(ValueError):
            self.ledger.attach_request_id(attempt, "provider-2")
        with self.assertRaises(BudgetDenied):
            self.ledger.reserve(self.auth, "analysis", "retry", 20)
        with self.assertRaises(BudgetDenied):
            self.ledger.reserve(self.auth, "other", "base", 40)
        self.ledger.settle(attempt, 50)
        retry = self.ledger.reserve(self.auth, "analysis", "retry", 40)
        self.ledger.settle(retry, 40)
        with self.assertRaises(BudgetDenied):
            self.ledger.reserve(self.auth, "analysis", "retry", 10)

    def test_scopes_are_separate_and_overrun_blocks_next_call(self):
        interactive = replace(self.auth, id="interactive", scope="INTERACTIVE")
        self.ledger.authorize(interactive)
        self.assertTrue(self.ledger.reserve(interactive, "analysis", "base", 100))
        attempt = self.ledger.reserve(self.auth, "analysis", "base", 20)
        with self.assertRaises(BudgetDenied):
            self.ledger.reserve(interactive, "scope-cap", "base", 1)
        with self.assertRaises(BudgetDenied):
            self.ledger.settle(attempt, 21)
        with self.assertRaises(BudgetDenied):
            self.ledger.reserve(self.auth, "later", "base", 10)

    def test_authorization_survives_reopening_and_cannot_be_replaced(self):
        first = self.ledger.reserve(self.auth, "first", "base", 70)
        self.ledger.settle(first, 70)
        reopened = BudgetLedger(self.ledger.database)
        reopened.initialize()
        self.assertEqual(reopened.get_authorization("AUTOMATED_TESTS"), self.auth)
        self.assertIsNone(reopened.get_authorization("INTERACTIVE"))
        reopened.authorize(self.auth)
        for altered in (
            replace(self.auth, ends_at=self.auth.ends_at + 30),
            replace(self.auth, max_kopecks=200),
            replace(self.auth, base=self.auth.base + 1),
            replace(self.auth, id="new-id"),
            replace(self.auth, scope="INTERACTIVE"),
        ):
            with self.subTest(altered=altered):
                with self.assertRaises(BudgetDenied):
                    reopened.authorize(altered)
                with self.assertRaises(BudgetDenied):
                    reopened.reserve(altered, "second", "base", 1)
        with self.assertRaises(BudgetDenied):
            reopened.reserve(self.auth, "second", "base", 31)
        self.assertTrue(reopened.reserve(self.auth, "second", "base", 30))

    def test_unregistered_and_expired_decisions_cannot_reserve(self):
        expired = replace(
            self.auth, id="expired", scope="INTERACTIVE", ends_at=self.auth.starts_at + 1,
        )
        with self.assertRaises(BudgetDenied):
            self.ledger.reserve(expired, "analysis", "base", 1)
        self.ledger.authorize(expired)
        with self.assertRaises(BudgetDenied):
            self.ledger.reserve(expired, "analysis", "base", 1)

    def test_release_cap_is_atomic_across_scopes(self):
        interactive = replace(
            self.auth, id="interactive", scope="INTERACTIVE", max_kopecks=20_000,
        )
        self.ledger.authorize(interactive)
        reserved = self.ledger.reserve(interactive, "large", "base", 19_900)

        def attempt(auth):
            try:
                return self.ledger.reserve(auth, "parallel", "base", 100)
            except BudgetDenied:
                return None

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(attempt, (self.auth, interactive)))
        self.assertEqual(sum(result is not None for result in results), 1)
        self.ledger.settle(reserved, 19_899)
        self.assertTrue(self.ledger.reserve(interactive, "last-kopeck", "base", 1))
        with self.assertRaises(BudgetDenied):
            self.ledger.reserve(interactive, "over-cap", "base", 1)

    def test_bound_overrun_globally_freezes_new_reservations(self):
        interactive = replace(self.auth, id="interactive", scope="INTERACTIVE")
        self.ledger.authorize(interactive)
        attempt = self.ledger.reserve(self.auth, "analysis", "base", 50)
        with self.assertRaises(BudgetDenied):
            self.ledger.settle(attempt, 51)
        with self.assertRaises(BudgetDenied):
            self.ledger.reserve(interactive, "other", "base", 1)
