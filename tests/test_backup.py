"""Coordinated offline recovery with synthetic artifacts, approvals and usage."""

from contextlib import closing
from datetime import datetime, timezone
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest

from stratten_oak.approvals import ApprovalDenied, ApprovalStore, FixtureEndpoint
from stratten_oak.backup import BackupDenied, FixtureAdmissionLock, restore_fixture, snapshot_fixture
from stratten_oak.ledger import UsageLedger
from stratten_oak.scheduler import TokenTimeScheduler
from stratten_oak.state import StateStore


class CoordinatedBackupTests(unittest.TestCase):
    def setUp(self):
        self.base = Path(os.environ.get("SO_TEST_TMP", Path.cwd() / ".test-tmp")).resolve()
        self.base.mkdir(parents=True, exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(prefix="so-coordinated-backup-", dir=self.base)
        self.root = Path(self.temp.name)
        self.source = self.root / "source"
        self.source.mkdir()
        self.snapshot = self.root / "snapshot"
        self.restored = self.root / "restored"
        self.now = datetime(2026, 10, 26, 12, tzinfo=timezone.utc)
        self.state = StateStore(self.source / "artifacts.sqlite3")
        self.artifact = self.state.save_artifact("A1", "draft", {"claim": "synthetic supplied fact"})
        self.state.audit("A1", "FIXTURE_COMPLETE")
        self.actions = ApprovalStore(self.source / "actions.sqlite3", operator_user_id=100, operator_chat_id=200)
        self.actions.resume_fixture(preflight_passed=True)
        self.body = {"fields": {"claim": "synthetic supplied fact"}, "attachments": []}
        self.review = self.actions.create("A1", "demo-request", "https://jobs.example.invalid/apply",
                                          "application.submit", self.body, now=self.now)
        self.actions.grant(self.review["id"], self.review["token"], user_id=100, chat_id=200, now=self.now)
        self.endpoint = FixtureEndpoint("timeout")
        self.actions.execute_fixture(self.review["id"], self.body, "https://jobs.example.invalid/apply",
                                     "application.submit", self.endpoint, role_id="A1", now=self.now)
        self.actions.deliver_fixture(self.actions.outbox()[0]["event_id"], outcome="timeout")
        self.usage = UsageLedger(self.source / "usage.sqlite3")
        self.reservation = self.usage.reserve("A1", 1200, 200, route="fixture.haiku", now=self.now)
        self.usage.mark_unknown(self.reservation)
        self.second_reservation = self.usage.reserve("A3", 500, 100, route="fixture.arbitrage", now=self.now)
        self.actions.stop()
        self.barrier = FixtureAdmissionLock(admission_closed=True, no_running_tasks=True)
        self.addCleanup(self.cleanup)

    def cleanup(self):
        self.state.close()
        if not self.root.resolve().is_relative_to(self.base):
            raise RuntimeError("Fixture cleanup escaped its test directory")
        self.temp.cleanup()

    def take_snapshot(self):
        with self.barrier:
            return snapshot_fixture(self.source, self.snapshot, barrier=self.barrier)

    def restore(self, receipt, **changes):
        args = dict(barrier=self.barrier, expected_manifest_sha256=receipt["manifest_sha256"])
        args.update(changes)
        with self.barrier:
            return restore_fixture(self.snapshot, self.restored, **args)

    def test_recovery_preserves_unknown_stop_usage_artifacts_and_offline(self):
        receipt = self.take_snapshot()
        self.assertEqual(len(receipt["databases"]), 3)
        result = self.restore(receipt)
        self.assertTrue(result["admission_paused"])
        self.assertTrue(result["emergency_latched"])
        self.assertEqual(result["unknown_actions"], 1)
        self.assertEqual(result["unknown_outbox_deliveries"], 1)
        self.assertEqual(result["unresolved_usage_reservations"], 2)
        self.assertEqual(result["artifact_count"], 1)
        self.assertFalse(result["runtime"]["live_enabled"])
        self.assertFalse(result["actual_os_process_barrier_verified"])
        reopened = ApprovalStore(self.restored / "actions.sqlite3", operator_user_id=100, operator_chat_id=200)
        self.assertTrue(reopened.status()["paused"])
        self.assertTrue(reopened.status()["emergency_latched"])
        self.assertEqual(reopened.get(self.review["id"])["state"], "UNKNOWN")
        with self.assertRaises(ApprovalDenied):
            reopened.resume_fixture(preflight_passed=True, clear_emergency=True)
        with self.assertRaises(ApprovalDenied):
            reopened.execute_fixture(self.review["id"], self.body,
                "https://jobs.example.invalid/apply", "application.submit", self.endpoint,
                role_id="A1", now=self.now)
        self.assertEqual(self.endpoint.invocations, 1)
        ledger = UsageLedger(self.restored / "usage.sqlite3")
        totals = ledger.summary(now=self.now)
        self.assertEqual(totals["roles"]["A1"]["input_reserved"], 1200)
        self.assertEqual(totals["roles"]["A1"]["output_reserved"], 200)
        self.assertEqual(totals["roles"]["A3"]["input_reserved"], 500)
        ledger.recover_inflight()
        self.assertEqual(ledger.summary(now=self.now)["unresolved_all_days"], 2)
        restored_state = StateStore(self.restored / "artifacts.sqlite3")
        try:
            self.assertEqual(restored_state.read_artifact("A1", self.artifact["id"]), {"claim": "synthetic supplied fact"})
            self.assertTrue(restored_state.verify_audit())
        finally:
            restored_state.close()

    def test_live_flags_env_cookies_and_unrelated_project_files_are_excluded(self):
        (self.source / ".env").write_text("SYNTHETIC_SECRET=DO_NOT_BACK_UP", encoding="utf-8")
        (self.source / "cookies.json").write_text("SYNTHETIC_COOKIE", encoding="utf-8")
        receipt = self.take_snapshot()
        self.restore(receipt)
        self.assertEqual({path.name for path in self.snapshot.iterdir()},
                         {"artifacts.sqlite3", "actions.sqlite3", "usage.sqlite3", "snapshot_manifest.json"})
        self.assertFalse((self.restored / ".env").exists())
        self.assertFalse((self.restored / "cookies.json").exists())

    def test_optional_scheduler_store_is_included_and_reopens_without_replay(self):
        scheduler = TokenTimeScheduler(self.source / "scheduler.sqlite3")
        self.assertEqual(scheduler.status(), [])
        receipt = self.take_snapshot()
        self.assertEqual(len(receipt["databases"]), 4)
        result = self.restore(receipt)
        self.assertIn("scheduler.sqlite3", result["databases_restored"])
        reopened = TokenTimeScheduler(self.restored / "scheduler.sqlite3")
        self.assertEqual(reopened.status(), [])

    def test_caller_lock_must_be_held_and_closed_admission_assertions_explicit(self):
        with self.assertRaisesRegex(BackupDenied, "CALLER_HELD"):
            snapshot_fixture(self.source, self.snapshot, barrier=self.barrier)
        for flags in (dict(admission_closed=False, no_running_tasks=True),
                      dict(admission_closed=True, no_running_tasks=False),
                      dict(admission_closed="true", no_running_tasks=True)):
            with self.subTest(flags=flags), self.assertRaises(BackupDenied):
                FixtureAdmissionLock(**flags)

    def test_open_approval_admission_is_detected_independently_of_caller_flag(self):
        with closing(sqlite3.connect(self.source / "actions.sqlite3")) as db:
            with db:
                db.execute("UPDATE approval_meta SET value='0' WHERE key='paused'")
        with self.barrier, self.assertRaisesRegex(BackupDenied, "ADMISSION_MUST_BE_CLOSED"):
            snapshot_fixture(self.source, self.snapshot, barrier=self.barrier)

    def test_executing_actions_are_not_snapshotted_as_quiescent(self):
        with closing(sqlite3.connect(self.source / "actions.sqlite3")) as db:
            with db:
                db.execute("UPDATE approval_records SET state='EXECUTING'")
        with self.barrier, self.assertRaisesRegex(BackupDenied, "DISPATCH_STILL_EXECUTING"):
            snapshot_fixture(self.source, self.snapshot, barrier=self.barrier)

    def test_database_checksum_corruption_rejects_before_creating_restore(self):
        receipt = self.take_snapshot()
        with (self.snapshot / "usage.sqlite3").open("ab") as stream:
            stream.write(b"CORRUPTED_FIXTURE")
        with self.assertRaisesRegex(BackupDenied, "CHECKSUM_MISMATCH"):
            self.restore(receipt)
        self.assertFalse(self.restored.exists())

    def test_manifest_corruption_and_wrong_receipt_are_rejected(self):
        receipt = self.take_snapshot()
        with self.assertRaisesRegex(BackupDenied, "MANIFEST_CHECKSUM_MISMATCH"):
            self.restore(receipt, expected_manifest_sha256="0"*64)
        with (self.snapshot / "snapshot_manifest.json").open("ab") as stream:
            stream.write(b" ")
        with self.assertRaisesRegex(BackupDenied, "MANIFEST_CHECKSUM_MISMATCH"):
            self.restore(receipt)

    def test_unexpected_source_database_and_snapshot_entries_are_denied(self):
        extra = self.source / "unreviewed.sqlite3"
        extra.write_bytes(b"SYNTHETIC_EXTRA_DATABASE")
        with self.barrier, self.assertRaisesRegex(BackupDenied, "UNEXPECTED_DATABASE"):
            snapshot_fixture(self.source, self.snapshot, barrier=self.barrier)
        extra.unlink()
        receipt = self.take_snapshot()
        (self.snapshot / "unreviewed.sqlite3").write_bytes(b"SYNTHETIC_EXTRA_DATABASE")
        with self.assertRaisesRegex(BackupDenied, "UNEXPECTED_SNAPSHOT_ENTRY"):
            self.restore(receipt)

    def test_existing_destination_and_overwrite_are_denied(self):
        receipt = self.take_snapshot()
        with self.barrier, self.assertRaisesRegex(BackupDenied, "EMPTY_SACRIFICIAL"):
            snapshot_fixture(self.source, self.snapshot, barrier=self.barrier)
        self.restored.mkdir()
        sentinel = self.restored / "keep.txt"
        sentinel.write_text("KEEP_SYNTHETIC_SENTINEL", encoding="utf-8")
        with self.assertRaisesRegex(BackupDenied, "EMPTY_SACRIFICIAL"):
            self.restore(receipt)
        self.assertEqual(sentinel.read_text(encoding="utf-8"), "KEEP_SYNTHETIC_SENTINEL")

    def test_hardlinked_source_database_is_rejected(self):
        alias = self.root / "usage-alias.sqlite3"
        try:
            os.link(self.source / "usage.sqlite3", alias)
        except OSError as exc:
            self.skipTest(f"Host does not permit sacrificial hardlink fixture: {exc.__class__.__name__}")
        with self.barrier, self.assertRaisesRegex(BackupDenied, "SINGLE_LINK"):
            snapshot_fixture(self.source, self.snapshot, barrier=self.barrier)

    def test_symlinked_source_database_is_rejected(self):
        original = self.root / "usage-original.sqlite3"
        (self.source / "usage.sqlite3").rename(original)
        try:
            (self.source / "usage.sqlite3").symlink_to(original)
        except OSError as exc:
            original.rename(self.source / "usage.sqlite3")
            self.skipTest(f"Host does not permit sacrificial symlink fixture: {exc.__class__.__name__}")
        with self.barrier, self.assertRaisesRegex(BackupDenied, "LINK_OR_REPARSE"):
            snapshot_fixture(self.source, self.snapshot, barrier=self.barrier)


if __name__ == "__main__":
    unittest.main()
