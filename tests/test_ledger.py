"""Offline accounting evidence; this does not test host isolation or billing."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3
import tempfile
import unittest

from stratten_oak.ledger import LedgerDenied, UsageLedger


UTC = timezone.utc
DAY = datetime(2026, 10, 26, 12, tzinfo=UTC)


class UsageLedgerTests(unittest.TestCase):
    def setUp(self):
        # Keep sacrificial data in the explicitly chosen staging working
        # directory rather than the signed-in user's default TEMP directory.
        self.directory = tempfile.TemporaryDirectory(prefix="ledger-test-", dir=Path.cwd())
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / "usage.sqlite3"
        self.ledger = UsageLedger(self.path)

    def denied(self, code, function, *args, **kwargs):
        with self.assertRaises(LedgerDenied) as raised:
            function(*args, **kwargs)
        self.assertEqual(code, raised.exception.code)

    def test_separate_caps_and_no_borrowing(self):
        self.ledger.reserve("A1", 30_000, 0, now=DAY)
        self.denied("INPUT_CAP_EXCEEDED", self.ledger.reserve, "A1", 1, 0, now=DAY)
        self.ledger.reserve("A1", 0, 5_000, now=DAY)
        self.denied("OUTPUT_CAP_EXCEEDED", self.ledger.reserve, "A1", 0, 1, now=DAY)
        self.ledger.reserve("A4", 10_000, 2_000, now=DAY)
        self.denied("INPUT_CAP_EXCEEDED", self.ledger.reserve, "A4", 1, 0, now=DAY)
        summary = self.ledger.summary(DAY)
        self.assertEqual(25_000, summary["roles"]["A2"]["input_remaining"])
        self.assertEqual(100_000, summary["global"]["input_cap"])
        self.assertEqual(17_000, summary["global"]["output_cap"])

    def test_providers_hobby_and_a3_tracks_share_one_allowance(self):
        self.ledger.reserve("A3", 20_000, 3_000, route="haiku:lead", now=DAY)
        self.ledger.reserve("A3", 12_000, 2_400, route="gpt:arbitrage", now=DAY)
        self.ledger.reserve("A3", 3_000, 600, route="hobby", now=DAY)
        self.denied("INPUT_CAP_EXCEEDED", self.ledger.reserve, "A3", 1, 0,
                    route="another-provider", now=DAY)
        self.denied("OUTPUT_CAP_EXCEEDED", self.ledger.reserve, "A3", 0, 1,
                    route="hobby", now=DAY)

    def test_exact_caps_for_all_roles_total_one_hundred_thousand(self):
        for role, counts in {
            "A1": (30_000, 5_000), "A2": (25_000, 4_000),
            "A3": (35_000, 6_000), "A4": (10_000, 2_000),
        }.items():
            self.ledger.reserve(role, *counts, now=DAY)
        total = self.ledger.summary(DAY)["global"]
        self.assertEqual(100_000, total["input_reserved"])
        self.assertEqual(17_000, total["output_reserved"])
        self.assertEqual(0, total["input_remaining"])

    def test_settlement_refunds_only_unused_reservation_and_is_idempotent(self):
        reservation = self.ledger.reserve("A1", 30_000, 5_000, now=DAY)
        self.ledger.settle(reservation, 28_000, 4_000, now=DAY)
        self.ledger.settle(reservation, 28_000, 4_000, now=DAY)
        summary = self.ledger.summary(DAY)["roles"]["A1"]
        self.assertEqual(28_000, summary["input_used"])
        self.assertEqual(0, summary["input_reserved"])
        self.assertEqual(2_000, summary["input_remaining"])
        self.denied("SETTLEMENT_MISMATCH", self.ledger.settle,
                    reservation, 27_999, 4_000, now=DAY)
        self.ledger.reserve("A1", 2_000, 1_000, now=DAY)

    def test_restart_and_unknown_keep_reservations_until_reconciled(self):
        reservation = self.ledger.reserve("A2", 25_000, 4_000, now=DAY)
        restarted = UsageLedger(self.path)
        self.assertEqual(1, restarted.recover_inflight())
        self.assertEqual(0, restarted.recover_inflight())
        restarted.mark_unknown(reservation)
        self.denied("INPUT_CAP_EXCEEDED", restarted.reserve, "A2", 1, 0, now=DAY)
        self.assertEqual(25_000, restarted.summary(DAY)["roles"]["A2"]["input_reserved"])
        restarted.settle(reservation, 24_000, 3_500, now=DAY)
        self.assertEqual(1_000, restarted.summary(DAY)["roles"]["A2"]["input_remaining"])

    def test_midnight_utc_and_old_day_settlement(self):
        before = datetime(2026, 10, 26, 23, 59, 59, tzinfo=UTC)
        after = before + timedelta(seconds=2)
        reservation = self.ledger.reserve("A1", 30_000, 5_000, now=before)
        self.ledger.reserve("A1", 30_000, 5_000, now=after)
        self.ledger.settle(reservation, 10, 10, now=after)
        today = self.ledger.summary(after)
        self.assertEqual("2026-10-27", today["utc_day"])
        self.assertEqual(30_000, today["roles"]["A1"]["input_reserved"])
        self.assertEqual(0, today["roles"]["A1"]["input_used"])

    def test_timezone_offset_does_not_create_a_second_token_day(self):
        local = datetime(2026, 10, 26, 20, 1, tzinfo=timezone(timedelta(hours=-4)))
        self.ledger.reserve("A4", 10_000, 2_000, now=local)
        self.denied("INPUT_CAP_EXCEEDED", self.ledger.reserve, "A4", 1, 0,
                    now=datetime(2026, 10, 27, 0, 1, tzinfo=UTC))

    def test_clock_rollback_cannot_regain_quota_after_restart(self):
        self.ledger.reserve("A1", 30_000, 5_000, now=DAY)
        tomorrow = DAY + timedelta(days=1)
        self.ledger.reserve("A1", 30_000, 5_000, now=tomorrow)
        restarted = UsageLedger(self.path)
        self.denied("CLOCK_ROLLBACK", restarted.reserve, "A2", 1, 1, now=DAY)
        snapshot = restarted.summary(DAY)
        self.assertTrue(snapshot["clock_rollback"])
        self.assertEqual("2026-10-27", snapshot["utc_day"])
        self.assertEqual(0, snapshot["roles"]["A1"]["input_remaining"])

    def test_atomic_admissions_across_independent_connections(self):
        def attempt(_):
            worker = UsageLedger(self.path)
            try:
                worker.reserve("A1", 1_500, 250, now=DAY)
                return True
            except LedgerDenied as error:
                self.assertEqual("INPUT_CAP_EXCEEDED", error.code)
                return False
        with ThreadPoolExecutor(max_workers=12) as pool:
            outcomes = list(pool.map(attempt, range(48)))
        self.assertEqual(20, sum(outcomes))
        snapshot = self.ledger.summary(DAY)["roles"]["A1"]
        self.assertEqual(30_000, snapshot["input_reserved"])
        self.assertEqual(5_000, snapshot["output_reserved"])

    def test_concurrent_real_time_sampling_happens_inside_transaction(self):
        with ThreadPoolExecutor(max_workers=8) as pool:
            reservations = list(pool.map(
                lambda _: self.ledger.reserve("A1", 1, 1), range(30)
            ))
        self.assertEqual(30, len(set(reservations)))

    def test_overage_is_recorded_and_blocks_new_admissions(self):
        reservation = self.ledger.reserve("A3", 100, 10, now=DAY)
        self.denied("USAGE_EXCEEDS_RESERVATION", self.ledger.settle,
                    reservation, 101, 11, now=DAY)
        restarted = UsageLedger(self.path)
        snapshot = restarted.summary(DAY)
        self.assertTrue(snapshot["admission_blocked_by_overage"])
        self.assertEqual(101, snapshot["roles"]["A3"]["input_reserved"])
        self.assertEqual(11, snapshot["roles"]["A3"]["output_reserved"])
        self.denied("UNRESOLVED_OVERAGE", restarted.reserve, "A1", 1, 1,
                    now=DAY + timedelta(days=1))
        self.denied("UNRESOLVED_OVERAGE", restarted.settle,
                    reservation, 100, 10, now=DAY)

    def test_zero_budget_rejects_paid_admission_and_records_unexpected_charge(self):
        self.denied("LIVE_SPEND_DISABLED", self.ledger.reserve,
                    "A1", 1, 1, max_cost_microusd=1, now=DAY)
        reservation = self.ledger.reserve("A1", 1, 1, now=DAY)
        self.denied("USAGE_EXCEEDS_RESERVATION", self.ledger.settle,
                    reservation, 1, 1, actual_cost_microusd=2, now=DAY)
        spend = self.ledger.summary(DAY)["spend"]
        self.assertFalse(spend["enabled"])
        self.assertEqual(0, spend["effective_daily_cap_microusd"])
        self.assertEqual(2, spend["daily_reserved_microusd"])
        self.assertEqual(2, spend["monthly_reserved_microusd"])

    def test_invalid_counts_types_routes_and_roles_fail_before_admission(self):
        for value in (True, False, -1, 1.5, "1", None, 1 << 63):
            with self.subTest(value=value):
                for field in ("input", "output", "cost"):
                    values = {"input": 1, "output": 1, "cost": 0}
                    values[field] = value
                    with self.assertRaises(LedgerDenied):
                        self.ledger.reserve("A1", values["input"], values["output"],
                                            max_cost_microusd=values["cost"], now=DAY)
        for role in ("a1", "A5", 1, None, [], {}):
            self.denied("UNKNOWN_ROLE", self.ledger.reserve, role, 1, 1, now=DAY)
        for route in ("", "arbitrary code()", None, True, "x" * 65):
            self.denied("INVALID_ROUTE", self.ledger.reserve, "A1", 1, 1,
                        route=route, now=DAY)
        for invalid_now in (True, "2026-10-26", datetime(2026, 10, 26)):
            self.denied("TIMEZONE_AWARE_DATETIME_REQUIRED", self.ledger.reserve,
                        "A1", 1, 1, now=invalid_now)
        self.assertEqual(0, self.ledger.summary(DAY)["unresolved_all_days"])

    def test_invalid_settlement_does_not_refund_or_mutate_reservation(self):
        reservation = self.ledger.reserve("A1", 100, 20, now=DAY)
        for values in ((True, 1), (1, -1), (1.5, 1), (1, "2")):
            with self.assertRaises(LedgerDenied):
                self.ledger.settle(reservation, *values, now=DAY)
        self.assertEqual(100, self.ledger.summary(DAY)["roles"]["A1"]["input_reserved"])
        self.denied("RESERVATION_NOT_FOUND", self.ledger.mark_unknown, "missing")

    def test_sqlite_secondary_constraint_keeps_only_one_unresolved_paid_slot(self):
        # Sacrificial fixture insertion exercises the structural future-live
        # guard; it does not enable any paid route or perform a provider call.
        with closing(sqlite3.connect(self.path)) as database:
            sql = """INSERT INTO usage_reservations(
                reservation_id,role_id,utc_day,utc_month,route,reserved_input,
                reserved_output,max_cost_microusd,state,created_utc
                ) VALUES(?,'A1','2026-10-26','2026-10','fixture',0,0,1,'unknown','fixture')"""
            database.execute(sql, ("one",))
            with self.assertRaises(sqlite3.IntegrityError):
                database.execute(sql, ("two",))


if __name__ == "__main__":
    unittest.main()
