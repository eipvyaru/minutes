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

    def test_interactive_no_cap_tracks_actual_cost_without_money_ceiling(self):
        interactive = replace(self.auth, id="interactive", scope="INTERACTIVE")
        self.ledger.authorize(interactive)
        upgrade = replace(interactive, no_cap=True)
        pending = self.ledger.reserve(interactive, "unsettled", "base", 100)
        with self.assertRaises(BudgetDenied):
            self.ledger.authorize(upgrade)
        self.ledger.settle(pending, 25)
        self.ledger.authorize(upgrade)
        interactive = replace(upgrade, unlimited_attempts=True)
        self.ledger.authorize(interactive)
        self.assertEqual(self.ledger.get_authorization("INTERACTIVE"), interactive)
        for _ in range(45):
            attempt = self.ledger.reserve(interactive, "same-operation", "base", 100)
            self.ledger.settle(attempt, 25_000)
        self.assertEqual(self.ledger.get_authorization("INTERACTIVE"), interactive)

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

    def test_owner_can_remove_expiry_from_unlimited_interactive_scope_only(self):
        now = time.time()
        expired_interactive = replace(
            self.auth, id="interactive", scope="INTERACTIVE", starts_at=now - 100,
            ends_at=now - 50, no_cap=True, unlimited_attempts=True,
        )
        self.ledger.authorize(expired_interactive)
        with self.assertRaises(BudgetDenied):
            self.ledger.reserve(expired_interactive, "before-extension", "base", 1)

        self.assertTrue(self.ledger.remove_interactive_expiry())
        extended = self.ledger.get_authorization("INTERACTIVE")
        self.assertTrue(extended.no_expiry)
        self.assertTrue(self.ledger.reserve(extended, "after-extension", "base", 1))
        self.assertEqual(self.ledger.get_authorization("AUTOMATED_TESTS"), self.auth)
        self.assertFalse(self.ledger.get_authorization("AUTOMATED_TESTS").no_expiry)

    def test_automated_release_cap_is_atomic_and_interactive_is_separate(self):
        scratch = tempfile.TemporaryDirectory(dir=os.environ["MINUTES_TEST_TMP"])
        self.addCleanup(scratch.cleanup)
        ledger = BudgetLedger(Path(scratch.name) / "release-cap.db")
        ledger.initialize()
        previous = replace(self.auth, id="automated-wide", max_kopecks=10_000)
        ledger.authorize(previous)
        prior_attempt = ledger.reserve(previous, "prior", "base", 100)
        ledger.settle(prior_attempt, 18)
        automated = replace(previous, max_kopecks=20_000)
        ledger.authorize(automated)

        def attempt(index):
            try:
                return ledger.reserve(automated, f"parallel-{index}", "base", 15_000)
            except BudgetDenied:
                return None

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(attempt, range(2)))
        self.assertEqual(sum(result is not None for result in results), 1)
        interactive = replace(automated, id="interactive", scope="INTERACTIVE", no_cap=True)
        ledger.authorize(interactive)
        self.assertTrue(ledger.reserve(interactive, "outside-release-cap", "base", 19_999))

    def test_automated_bound_overrun_does_not_freeze_interactive_scope(self):
        interactive = replace(self.auth, id="interactive", scope="INTERACTIVE")
        self.ledger.authorize(interactive)
        attempt = self.ledger.reserve(self.auth, "analysis", "base", 50)
        with self.assertRaises(BudgetDenied):
            self.ledger.settle(attempt, 51)
        self.assertTrue(self.ledger.reserve(interactive, "other", "base", 1))
