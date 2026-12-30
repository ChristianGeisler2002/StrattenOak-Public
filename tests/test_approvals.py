"""Synthetic approval/receipt tests: no external endpoint is contacted."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from stratten_oak.approvals import (
    ApprovalDenied, ApprovalStore, FixtureEndpoint, canonical_artifact_hash,
    normalize_fixture_destination,
)


class ApprovalTests(unittest.TestCase):
    def setUp(self):
        fixture_base = Path(os.environ.get("SO_TEST_TMP", Path.cwd() / ".test-tmp")).resolve()
        fixture_base.mkdir(parents=True, exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(prefix="so-approval-fixture-", dir=fixture_base)
        def cleanup():
            if not Path(self.temp.name).resolve().is_relative_to(fixture_base):
                raise RuntimeError("Fixture cleanup escaped its test directory")
            self.temp.cleanup()
        self.addCleanup(cleanup)
        self.db = Path(self.temp.name) / "approvals.sqlite"
        self.now = datetime(2026, 10, 26, 12, tzinfo=timezone.utc)
        self.store = ApprovalStore(self.db, operator_user_id=100, operator_chat_id=200)
        self.store.resume_fixture(preflight_passed=True)
        self.artifact = {"fields": {"answer": "Synthetic factual response"},
                         "attachments": [{"id": "demo-attachment", "sha256": "a" * 64}]}
        self.destination = "https://jobs.example.invalid/apply"
        self.counter = 0

    def create(self, **changes):
        self.counter += 1
        args = dict(role_id="A1", request_id=f"demo-{self.counter}", destination=self.destination,
                    operation="application.submit", artifact=self.artifact, now=self.now)
        args.update(changes)
        return self.store.create(**args)

    def grant(self, record, **changes):
        args = dict(user_id=100, chat_id=200, now=self.now)
        args.update(changes)
        return self.store.grant(record["id"], record["token"], **args)

    def execute(self, record, endpoint=None, **changes):
        args = dict(artifact=self.artifact, destination=self.destination,
                    operation="application.submit", endpoint=endpoint or FixtureEndpoint(),
                    role_id="A1", now=self.now)
        args.update(changes)
        return self.store.execute_fixture(record["id"], **args)

    def test_new_and_restarted_store_pause_admission(self):
        restarted = ApprovalStore(self.db, operator_user_id=100, operator_chat_id=200)
        self.assertTrue(restarted.status()["paused"])
        with self.assertRaisesRegex(ApprovalDenied, "ADMISSION_PAUSED"):
            self.create()
        with self.assertRaisesRegex(ApprovalDenied, "FRESH_PREFLIGHT"):
            restarted.resume_fixture()

    def test_exact_approved_fixture_executes_once(self):
        record = self.create()
        self.assertEqual(self.grant(record)["state"], "APPROVED")
        endpoint = FixtureEndpoint()
        result = self.execute(record, endpoint)
        self.assertEqual(result["state"], "SUCCEEDED")
        self.assertIsNotNone(result["execution_id"])
        with self.assertRaises(ApprovalDenied):
            self.execute(record, endpoint)
        self.assertEqual(endpoint.invocations, 1)

    def test_pending_and_rejected_never_dispatch(self):
        pending = self.create()
        endpoint = FixtureEndpoint()
        with self.assertRaises(ApprovalDenied):
            self.execute(pending, endpoint)
        self.store.reject(pending["id"], pending["token"], user_id=100, chat_id=200, now=self.now)
        with self.assertRaises(ApprovalDenied):
            self.execute(pending, endpoint)
        self.assertEqual(endpoint.invocations, 0)

    def test_wrong_operator_nonce_and_message_flags_leave_pending(self):
        record = self.create()
        for changes in ({"user_id": 101}, {"chat_id": 201}, {"edited": True},
                        {"forwarded": True}, {"private_chat": False}, {"edited": "false"},
                        {"user_id": True}, {"chat_id": "200"}):
            with self.subTest(changes=changes):
                with self.assertRaises(ApprovalDenied):
                    self.grant(record, **changes)
        with self.assertRaises(ApprovalDenied):
            self.store.grant(record["id"], "forged-nonce", user_id=100, chat_id=200, now=self.now)
        self.assertEqual(self.store.get(record["id"])["state"], "PENDING")

    def test_nonce_and_update_ids_are_single_use(self):
        first = self.create()
        self.grant(first, update_id="update-1", callback_id="callback-1")
        with self.assertRaises(ApprovalDenied):
            self.grant(first)
        second = self.create()
        with self.assertRaisesRegex(ApprovalDenied, "REPLAYED_UPDATE"):
            self.grant(second, update_id="update-1", callback_id="callback-2")
        with self.assertRaisesRegex(ApprovalDenied, "REPLAYED_UPDATE"):
            self.grant(second, update_id="update-2", callback_id="callback-1")
        self.assertEqual(self.store.get(second["id"])["state"], "PENDING")

    def test_changed_content_destination_role_policy_operation_profile_invalidate(self):
        variants = (
            {"artifact": {"fields": {"answer": "changed"}}},
            {"destination": "https://other.example.invalid/apply"},
            {"role_id": "A2"}, {"operation": "artifact.upload"},
            {"policy_version": "2.0"}, {"profile_version": "different-profile"},
        )
        for change in variants:
            with self.subTest(change=change):
                record = self.create()
                self.grant(record)
                endpoint = FixtureEndpoint()
                with self.assertRaisesRegex(ApprovalDenied, "SCOPE_CHANGED"):
                    self.execute(record, endpoint, **change)
                self.assertEqual(self.store.get(record["id"])["state"], "INVALIDATED")
                self.assertEqual(endpoint.invocations, 0)
                with self.assertRaises(ApprovalDenied):
                    self.execute(record, endpoint)

    def test_ttl_24_hours_and_task_deadline_bound_expiry(self):
        record = self.create(ttl_seconds=86400, deadline=self.now + timedelta(minutes=5))
        self.assertEqual(datetime.fromisoformat(record["expires_at"]), self.now + timedelta(minutes=5))
        for ttl in (-1, 0, 86401, True, "60"):
            with self.subTest(ttl=ttl), self.assertRaises(ApprovalDenied):
                self.create(ttl_seconds=ttl)
        with self.assertRaises(ApprovalDenied):
            self.create(deadline=self.now)

    def test_expired_decision_persists_expired_state(self):
        record = self.create(ttl_seconds=1)
        with self.assertRaisesRegex(ApprovalDenied, "EXPIRED"):
            self.grant(record, now=self.now + timedelta(seconds=1))
        self.assertEqual(self.store.get(record["id"])["state"], "EXPIRED")

    def test_expired_execution_has_no_side_effect(self):
        record = self.create(ttl_seconds=1)
        self.grant(record)
        endpoint = FixtureEndpoint()
        with self.assertRaisesRegex(ApprovalDenied, "EXPIRED"):
            self.execute(record, endpoint, now=self.now + timedelta(seconds=1))
        self.assertEqual(endpoint.invocations, 0)

    def test_concurrent_consumption_dispatches_one_fixture(self):
        record = self.create()
        self.grant(record)
        endpoint = FixtureEndpoint()
        def consume(_):
            try:
                return self.execute(record, endpoint)["state"]
            except ApprovalDenied:
                return "DENIED"
        with ThreadPoolExecutor(max_workers=8) as pool:
            outcomes = list(pool.map(consume, range(8)))
        self.assertEqual(outcomes.count("SUCCEEDED"), 1)
        self.assertEqual(outcomes.count("DENIED"), 7)
        self.assertEqual(endpoint.invocations, 1)

    def test_timeout_is_unknown_and_never_retried_after_restart(self):
        record = self.create()
        self.grant(record)
        endpoint = FixtureEndpoint("timeout")
        self.assertEqual(self.execute(record, endpoint)["state"], "UNKNOWN")
        restarted = ApprovalStore(self.db, operator_user_id=100, operator_chat_id=200)
        self.assertEqual(restarted.status()["unknown_actions"], 1)
        with self.assertRaisesRegex(ApprovalDenied, "UNRESOLVED_UNKNOWN"):
            restarted.resume_fixture(preflight_passed=True)
        with self.assertRaises(ApprovalDenied):
            self.execute(record, endpoint)
        self.assertEqual(endpoint.invocations, 1)

    def test_interruption_and_restart_exec_state_are_unknown(self):
        record = self.create()
        self.grant(record)
        with self.assertRaises(KeyboardInterrupt):
            self.execute(record, FixtureEndpoint("interrupt"))
        self.assertEqual(self.store.get(record["id"])["state"], "UNKNOWN")
        with closing(sqlite3.connect(self.db, isolation_level=None)) as conn:
            conn.execute("UPDATE approval_records SET state='EXECUTING' WHERE id=?", (record["id"],))
        restarted = ApprovalStore(self.db, operator_user_id=100, operator_chat_id=200)
        self.assertEqual(restarted.get(record["id"])["state"], "UNKNOWN")

    def test_unknown_requires_operator_reconciliation_not_resubmission(self):
        record = self.create()
        self.grant(record)
        self.execute(record, FixtureEndpoint("timeout"))
        with self.assertRaises(ApprovalDenied):
            self.store.reconcile_fixture(record["id"], user_id=101, chat_id=200,
                                         confirmed=True, receipt_id="receipt-1")
        result = self.store.reconcile_fixture(record["id"], user_id=100, chat_id=200,
                                              confirmed=True, receipt_id="receipt-1")
        self.assertEqual(result["state"], "SUCCEEDED")
        with self.assertRaises(ApprovalDenied):
            self.execute(record)

    def test_stop_revokes_approvals_and_survives_restart(self):
        pending = self.create()
        approved = self.create()
        self.grant(approved)
        self.store.stop()
        self.assertEqual(self.store.get(pending["id"])["state"], "REVOKED")
        self.assertEqual(self.store.get(approved["id"])["state"], "REVOKED")
        restarted = ApprovalStore(self.db, operator_user_id=100, operator_chat_id=200)
        self.assertTrue(restarted.status()["emergency_latched"])
        with self.assertRaises(ApprovalDenied):
            restarted.resume_fixture(preflight_passed=True)
        restarted.resume_fixture(preflight_passed=True, clear_emergency=True)
        with self.assertRaises(ApprovalDenied):
            self.execute(approved)

    def test_duplicate_request_and_identity_change_are_denied(self):
        self.create(request_id="unique-request")
        with self.assertRaisesRegex(ApprovalDenied, "DUPLICATE_REQUEST"):
            self.create(request_id="unique-request")
        with self.assertRaisesRegex(ApprovalDenied, "IDENTITY_CHANGE"):
            ApprovalStore(self.db, operator_user_id=101, operator_chat_id=200)

    def test_old_policy_cannot_be_selected_to_reenable_approval(self):
        record = self.create()
        self.grant(record)
        updated = ApprovalStore(self.db, operator_user_id=100, operator_chat_id=200,
                                policy_version="2.0")
        updated.resume_fixture(preflight_passed=True)
        endpoint = FixtureEndpoint()
        with self.assertRaisesRegex(ApprovalDenied, "SCOPE_CHANGED"):
            updated.execute_fixture(record["id"], self.artifact, self.destination,
                                    "application.submit", endpoint, role_id="A1",
                                    policy_version="1.1", now=self.now)
        self.assertEqual(endpoint.invocations, 0)

    def test_non_fixture_destination_and_executable_operation_are_denied(self):
        for destination in ("mailto:someone@example.invalid", "https://school.edu/form",
                            "https://127.0.0.1/", "https://[::1]/", "http://jobs.example.invalid/",
                            "https://user@jobs.example.invalid/", "https://jobs.example.invalid:8443/",
                            "https://jobs.example.invalid/%2e%2e/", "https://jobs.example.invalid/#fragment",
                            "https://jobs.example.invalid\\@127.0.0.1/"):
            with self.subTest(destination=destination), self.assertRaises(ApprovalDenied):
                self.create(destination=destination)
        for operation in ("shell", "python", "email.send", "school.login", "policy.change"):
            with self.subTest(operation=operation), self.assertRaises(ApprovalDenied):
                self.create(operation=operation)

    def test_arbitrary_callable_and_endpoint_subclass_are_rejected(self):
        record = self.create()
        self.grant(record)
        class UnreviewedEndpoint(FixtureEndpoint):
            pass
        for endpoint in (lambda: None, UnreviewedEndpoint()):
            with self.subTest(endpoint=type(endpoint).__name__), self.assertRaises(ApprovalDenied):
                self.execute(record, endpoint)
        self.assertEqual(self.store.get(record["id"])["state"], "APPROVED")

    def test_canonical_hash_includes_attachments_and_rejects_ambiguous_values(self):
        first = {"fields": {"b": 2, "a": 1}, "attachments": []}
        second = {"attachments": [], "fields": {"a": 1, "b": 2}}
        self.assertEqual(canonical_artifact_hash(first), canonical_artifact_hash(second))
        second["attachments"] = [{"id": "changed"}]
        self.assertNotEqual(canonical_artifact_hash(first), canonical_artifact_hash(second))
        for value in ({"cost": float("nan")}, {1: "non-string-key"}, {"code": object()},
                      {"tuple": ("ambiguous",)}, {"body": "x" * 1_048_577}):
            with self.subTest(value_type=type(value).__name__), self.assertRaises(ApprovalDenied):
                canonical_artifact_hash(value)

    def test_artifact_and_nonce_bodies_do_not_enter_persistent_store_or_outbox(self):
        secret_text = "PRIVATE_FIXTURE_CANARY_DO_NOT_EXPORT"
        record = self.create(artifact={"body": secret_text})
        database_bytes = self.db.read_bytes()
        outbox_wire = json.dumps(self.store.outbox())
        self.assertNotIn(secret_text.encode(), database_bytes)
        self.assertNotIn(record["token"].encode(), database_bytes)
        self.assertNotIn(secret_text, outbox_wire)
        self.assertNotIn(record["token"], outbox_wire)

    def test_outbox_timeout_persists_unknown_without_retry(self):
        self.create()
        event_id = self.store.outbox()[0]["event_id"]
        self.assertEqual(self.store.deliver_fixture(event_id, outcome="timeout"), "UNKNOWN")
        with self.assertRaisesRegex(ApprovalDenied, "NOT_DELIVERABLE"):
            self.store.deliver_fixture(event_id)
        restarted = ApprovalStore(self.db, operator_user_id=100, operator_chat_id=200)
        self.assertEqual(restarted.outbox()[0]["state"], "UNKNOWN")

    def test_outbox_reserves_terminal_receipt_space_before_dispatch(self):
        first = self.create()
        self.grant(first)
        second = self.create()
        self.grant(second)
        endpoint = FixtureEndpoint()
        with patch("stratten_oak.approvals.MAX_OUTBOX_ITEMS", 5):
            with self.assertRaisesRegex(ApprovalDenied, "OUTBOX_FULL"):
                self.execute(first, endpoint)
        self.assertEqual(endpoint.invocations, 0)
        self.assertEqual(self.store.get(first["id"])["state"], "APPROVED")

    def test_success_and_interrupted_outbox_have_distinct_outcomes(self):
        self.create()
        event_id = self.store.outbox()[0]["event_id"]
        self.assertEqual(self.store.deliver_fixture(event_id), "DELIVERED")
        self.create()
        second_event = self.store.outbox()[1]["event_id"]
        with closing(sqlite3.connect(self.db, isolation_level=None)) as conn:
            conn.execute("UPDATE approval_outbox SET state='SENDING' WHERE event_id=?", (second_event,))
        restarted = ApprovalStore(self.db, operator_user_id=100, operator_chat_id=200)
        self.assertEqual(restarted.outbox()[1]["state"], "UNKNOWN")

    def test_clock_regression_and_naive_time_are_denied(self):
        self.create()
        with self.assertRaisesRegex(ApprovalDenied, "CLOCK_REGRESSION"):
            self.create(now=self.now - timedelta(seconds=1))
        with self.assertRaisesRegex(ApprovalDenied, "TIMEZONE"):
            self.create(now=datetime(2026, 10, 26, 12))

    def test_fixture_destination_has_stable_https_normalization(self):
        self.assertEqual(normalize_fixture_destination("https://JOBS.EXAMPLE.INVALID:443"),
                         "https://jobs.example.invalid/")


if __name__ == "__main__":
    unittest.main()
