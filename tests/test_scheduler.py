from copy import deepcopy
from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
import unittest

from stratten_oak.scheduler import SchedulerDenied, TokenTimeScheduler, eligibility, freeze_supervisor_digest_metrics, leisure_destination, new_york_zone


def approved_metrics():
    base = {"operator_targets_approved": True, "policy_version": "fixture-approved-1", "demo": False}
    result = {
        "A1": {**base, "verified_counts": {"verified_jobs": 15}, "weekly_targets": {"verified_jobs": 15}, "quality": {"all_evidence_current": True, "all_hard_constraints_passed": True, "unsupported_claims_remaining": 0}},
        "A2": {**base, "verified_counts": {"verified_funding": 5}, "weekly_targets": {"verified_funding": 5}, "quality": {"all_evidence_current": True, "all_hard_constraints_passed": True, "unsupported_claims_remaining": 0}},
        "A3": {**base, "verified_counts": {"qualified_leads": 8, "researched_candidate_plans": 1}, "weekly_targets": {"qualified_leads": 8, "researched_candidate_plans": 1}, "quality": {"reviewed_sample": 5, "owner_confirmed_useful": 4, "research_quality_complete": True}},
        "A4": {**base, "verified_counts": {"daily_digests": 5}, "weekly_targets": {"daily_digests": 5}, "quality": {"on_time_frozen_digests": True, "checkpoint_summary_prepared": True, "material_errors_unreported": 0}},
    }
    result["A4"]["digest_receipts"] = [{"result_id": "digest-" + day, "verified": True, "demo": False, "frozen_metric_revision": "fixture-1",
                                         "due_at": day + "T22:15:00Z", "prepared_at": day + "T22:00:00Z"}
                                        for day in ("2026-10-23", "2026-10-26", "2026-10-27", "2026-10-28", "2026-10-29")]
    return result


class SchedulerTests(unittest.TestCase):
    def setUp(self):
        scratch = Path(__file__).resolve().parents[1] / ".test-tmp"
        scratch.mkdir(exist_ok=True)
        self.tmp = tempfile.TemporaryDirectory(dir=scratch)
        self.db_path = Path(self.tmp.name) / "scheduler.sqlite3"
        self.scheduler = TokenTimeScheduler(self.db_path)
        self.zone = new_york_zone()
        self.checkpoint = datetime(2026, 10, 30, 15, 55, tzinfo=self.zone)

    def tearDown(self):
        self.tmp.cleanup()

    def test_pinned_zone_handles_2026_spring_and_fall_dst(self):
        self.assertEqual(datetime(2026, 3, 8, 6, 59, tzinfo=timezone.utc).astimezone(self.zone).strftime("%H:%M %z"), "01:59 -0500")
        self.assertEqual(datetime(2026, 3, 8, 7, 0, tzinfo=timezone.utc).astimezone(self.zone).strftime("%H:%M %z"), "03:00 -0400")
        self.assertEqual(datetime(2026, 11, 1, 5, 59, tzinfo=timezone.utc).astimezone(self.zone).strftime("%H:%M %z"), "01:59 -0400")
        self.assertEqual(datetime(2026, 11, 1, 6, 0, tzinfo=timezone.utc).astimezone(self.zone).strftime("%H:%M %z"), "01:00 -0500")

    def test_missing_or_modified_timezone_data_fails_closed(self):
        with self.assertRaises(SchedulerDenied):
            TokenTimeScheduler(Path(self.tmp.name) / "other.db", zone_file=Path(self.tmp.name) / "missing")
        path = Path(self.tmp.name) / "bad-zone"
        path.write_bytes(b"not a timezone")
        with self.assertRaises(SchedulerDenied):
            new_york_zone(path)

    def test_leisure_rotation_offsets_no_consecutive_repeat(self):
        expected = {"A1": ["arcade", "nightclub", "living_room"], "A2": ["nightclub", "living_room", "arcade"], "A3": ["living_room", "arcade", "nightclub"], "A4": ["arcade", "nightclub", "living_room"]}
        for role, destinations in expected.items():
            self.assertEqual([leisure_destination(role, n) for n in range(3)], destinations)
            self.assertNotEqual(leisure_destination(role, 2), leisure_destination(role, 3))

    def test_proposed_targets_synthetic_metrics_and_bad_quality_never_award(self):
        metrics = approved_metrics()
        metrics["A1"]["operator_targets_approved"] = False
        metrics["A2"]["demo"] = True
        metrics["A3"]["quality"]["reviewed_sample"] = 4
        metrics["A4"]["quality"]["material_errors_unreported"] = 1
        result = self.scheduler.checkpoint(self.checkpoint, metrics)
        self.assertTrue(all(v["eligible"] == 0 for v in result.values()))
        self.assertEqual(result["A3"]["reason"], "PENDING_OWNER_USEFULNESS_REVIEW")

    def test_a3_requires_both_tracks_and_80_percent_owner_usefulness(self):
        metric = approved_metrics()["A3"]
        self.assertTrue(eligibility("A3", metric)[0])
        metric["quality"]["owner_confirmed_useful"] = 3
        self.assertEqual(eligibility("A3", metric), (False, "USEFULNESS_BELOW_80_PERCENT"))
        metric["quality"]["owner_confirmed_useful"] = 4
        metric["verified_counts"]["researched_candidate_plans"] = 0
        self.assertFalse(eligibility("A3", metric)[0])

    def test_supervisor_current_friday_digest_is_not_circular_eligibility(self):
        metric = approved_metrics()["A4"]
        metric["digest_receipts"].append({"result_id": "future-friday", "verified": True, "demo": False, "frozen_metric_revision": "fixture-2",
                                          "due_at": "2026-10-30T22:15:00Z", "prepared_at": "2026-10-30T19:00:00Z"})
        frozen = freeze_supervisor_digest_metrics(metric, self.checkpoint, self.zone)
        self.assertEqual(frozen["verified_counts"]["daily_digests"], 5)
        metric["digest_receipts"][0]["prepared_at"] = "2026-10-23T22:16:00Z"
        frozen = freeze_supervisor_digest_metrics(metric, self.checkpoint, self.zone)
        self.assertEqual(frozen["verified_counts"]["daily_digests"], 4)

    def test_checkpoint_is_immutable_even_if_later_metrics_change(self):
        metrics = approved_metrics()
        first = self.scheduler.checkpoint(self.checkpoint, metrics)
        metrics["A1"]["verified_counts"]["verified_jobs"] = 0
        second = self.scheduler.checkpoint(self.checkpoint + timedelta(seconds=10), metrics)
        self.assertEqual(first["A1"]["metrics_hash"], second["A1"]["metrics_hash"])
        self.assertEqual(second["A1"]["eligible"], 1)

    def test_checkpoint_cannot_run_late_or_non_friday(self):
        for when in (self.checkpoint + timedelta(minutes=1), self.checkpoint - timedelta(days=1)):
            with self.assertRaises(SchedulerDenied):
                self.scheduler.checkpoint(when, approved_metrics())

    def test_windows_do_not_overlap_and_boundary_is_exclusive(self):
        self.scheduler.checkpoint(self.checkpoint, approved_metrics())
        for role, hour, minute in (("A1", 16, 0), ("A2", 16, 30), ("A3", 17, 0), ("A4", 17, 30)):
            admitted = self.scheduler.admit(role, self.checkpoint.replace(hour=hour, minute=minute))
            self.assertEqual(admitted["state"], "RUNNING")
            self.assertEqual(admitted["calls"], 2)
            self.assertTrue(admitted["shares_daily_ledger"])
        self.assertEqual(len(self.scheduler.status()), 4)

    def test_no_checkpoint_no_reward_and_no_missed_window_catchup(self):
        with self.assertRaises(SchedulerDenied):
            self.scheduler.admit("A1", self.checkpoint.replace(hour=16, minute=0))
        self.scheduler.checkpoint(self.checkpoint, approved_metrics())
        result = self.scheduler.admit("A1", self.checkpoint.replace(hour=16, minute=20))
        self.assertEqual(result["state"], "MISSED")
        with self.assertRaises(SchedulerDenied):
            self.scheduler.admit("A1", self.checkpoint.replace(hour=16, minute=21))

    def test_restart_interrupts_started_session_and_never_regenerates(self):
        self.scheduler.checkpoint(self.checkpoint, approved_metrics())
        self.scheduler.admit("A1", self.checkpoint.replace(hour=16, minute=0))
        second = TokenTimeScheduler(self.db_path)
        self.assertEqual(second.status()[0]["state"], "INTERRUPTED")
        with self.assertRaises(SchedulerDenied):
            second.admit("A1", self.checkpoint.replace(hour=16, minute=0, second=10))

    def test_session_limits_are_additional_and_no_ledger_id_replay(self):
        self.scheduler.checkpoint(self.checkpoint, approved_metrics())
        starts = self.checkpoint.replace(hour=16, minute=0)
        self.scheduler.admit("A1", starts)
        self.scheduler.reserve_call("A1", "2026-10-30", 2000, 400, now=starts, ledger_reservation_id="fixture-ledger-1")
        with self.assertRaises(SchedulerDenied):
            self.scheduler.reserve_call("A1", "2026-10-30", 100, 20, now=starts, ledger_reservation_id="fixture-ledger-1")
        self.scheduler.reserve_call("A1", "2026-10-30", 1000, 200, now=starts, ledger_reservation_id="fixture-ledger-2")
        with self.assertRaises(SchedulerDenied):
            self.scheduler.reserve_call("A1", "2026-10-30", 1, 0, now=starts, ledger_reservation_id="fixture-ledger-3")

    def test_creative_artifact_exactly_two_paragraphs_once_and_local_only(self):
        self.scheduler.checkpoint(self.checkpoint, approved_metrics())
        starts = self.checkpoint.replace(hour=16, minute=0)
        self.scheduler.admit("A1", starts)
        with self.assertRaises(SchedulerDenied):
            self.scheduler.finish("A1", "2026-10-30", "One paragraph", now=starts)
        result = self.scheduler.finish("A1", "2026-10-30", "DEMO fictional first paragraph.\n\nDEMO fictional second paragraph.", now=starts)
        self.assertEqual(result["state"], "COMPLETED")
        self.assertIn("SEPARATE_OUTBOX_PERMISSION", result["delivery"])
        with self.assertRaises(SchedulerDenied):
            self.scheduler.finish("A1", "2026-10-30", "First.\n\nSecond.", now=starts)

    def test_clock_rollback_and_naive_time_are_denied(self):
        self.scheduler.checkpoint(self.checkpoint, approved_metrics())
        self.scheduler.admit("A1", self.checkpoint.replace(hour=16, minute=0))
        with self.assertRaises(SchedulerDenied):
            self.scheduler.admit("A2", self.checkpoint)
        with self.assertRaises(SchedulerDenied):
            self.scheduler.admit("A1", datetime(2026, 10, 30, 16, 0))


if __name__ == "__main__":
    unittest.main()
