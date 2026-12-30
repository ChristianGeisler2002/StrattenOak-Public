"""Regression cases from ordinary implementation review; all input is synthetic.

These tests do not establish actual OS/VM isolation or inspect private files.
"""

import copy
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import tempfile
import unittest

from stratten_oak.host import check_binding
from stratten_oak.approvals import ApprovalDenied, ApprovalStore, canonical_artifact_hash
from stratten_oak.network import NetworkDenied, NetworkPolicy, Rule
from stratten_oak.safety import HealthSample, health_decision
from stratten_oak.scene import SceneConsumer, SceneDenied, projection, validate, validate_bindings
from stratten_oak.state import StateStore, verify_backup


GIB = 1024 ** 3


class AdversarialHealthTests(unittest.TestCase):
    def good(self):
        return HealthSample(logical_cpus=16, aggregate_cpu_percent_60s=5.0,
            services_memory_bytes=GIB, available_memory_bytes=8*GIB,
            external_free_bytes=40*GIB, external_total_bytes=100*GIB,
            host_free_bytes=40*GIB, battery_percent=80,
            volume_matches=True, watchdog_alive=True)

    def test_invalid_metric_types_and_ranges_never_admit_work(self):
        cases = {
            "logical_cpus": (True, "16", -1),
            "services_memory_bytes": (-1, True, float("nan"), float("inf")),
            "available_memory_bytes": (-1, True, float("nan"), float("inf")),
            "blender_memory_bytes": (-1, True, float("nan")),
            "external_free_bytes": (-1, float("nan"), float("inf"), 101*GIB),
            "external_total_bytes": (-1, float("nan"), float("inf")),
            "host_free_bytes": (-1, True, float("nan"), float("inf")),
            "battery_percent": (-1, 101, True, float("nan")),
            "queue_depth": (-1, True, float("nan")),
            "hot_seconds": (-1, True),
            "aggregate_cpu_percent_60s": (True, float("nan"), float("inf"), -1),
            "temperature_c": (True, "85", float("nan"), float("inf"), -1),
        }
        for field, values in cases.items():
            for value in values:
                with self.subTest(field=field, kind=type(value).__name__):
                    decision = health_decision(replace(self.good(), **{field: value}))
                    self.assertFalse(decision["dispatch_allowed"])
                    self.assertFalse(decision["blender_allowed"])
                    self.assertFalse(decision["os_resource_enforcement_verified"])

    def test_truthy_strings_cannot_impersonate_boolean_safety_evidence(self):
        for field in ("volume_matches", "watchdog_alive", "clock_stable", "battery_saver", "sleep_resumed"):
            with self.subTest(field=field):
                self.assertFalse(health_decision(replace(self.good(), **{field: "false"}))["dispatch_allowed"])

    def test_oversized_integer_measurements_deny_without_conversion_overflow(self):
        for field in ("aggregate_cpu_percent_60s", "temperature_c"):
            with self.subTest(field=field):
                result = health_decision(replace(self.good(), **{field: 10 ** 1000}))
                self.assertFalse(result["dispatch_allowed"])


class AdversarialNetworkTests(unittest.TestCase):
    def test_empty_userinfo_cannot_survive_an_exact_host_rule(self):
        policy = NetworkPolicy([Rule("provider.invalid", "/research")])
        for url in ("https://@provider.invalid/research", "https://:@provider.invalid/research"):
            with self.subTest(url=url), self.assertRaises(NetworkDenied):
                policy.check(url, mode="fixture-policy-test", addresses=["8.8.8.8"], peer="8.8.8.8")


class AdversarialHostBindingTests(unittest.TestCase):
    def inputs(self):
        binding = {"volume_guid": "fixture-volume-id", "volume_serial": "1234ABCD",
                   "filesystem": "NTFS", "owner_acl_verified": True, "isolation_verified": True}
        observed = {"volume_guid": "fixture-volume-id", "volume_serial": "1234ABCD",
                    "filesystem": "NTFS", "external_usb_verified": True, "persistent_acls": True,
                    "volume_free_bytes": 100*GIB, "volume_total_bytes": 200*GIB,
                    "host_free_bytes": 100*GIB}
        return binding, observed

    def test_host_flags_require_actual_booleans(self):
        for target, field in (("binding", "owner_acl_verified"), ("binding", "isolation_verified"),
                              ("observed", "external_usb_verified"), ("observed", "persistent_acls")):
            binding, observed = self.inputs()
            (binding if target == "binding" else observed)[field] = "false"
            with self.subTest(field=field):
                self.assertTrue(check_binding(binding, observed))

    def test_nonfinite_or_malformed_volume_metadata_is_a_denial(self):
        for field, value in (("volume_free_bytes", float("nan")), ("host_free_bytes", float("nan")),
                             ("volume_total_bytes", -1), ("volume_free_bytes", "100000000000"),
                             ("volume_serial", None), ("volume_total_bytes", 0)):
            binding, observed = self.inputs()
            observed[field] = value
            with self.subTest(field=field):
                self.assertTrue(check_binding(binding, observed))


class AdversarialSceneTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 10, 26, 12, tzinfo=timezone.utc)

    def test_unknown_fields_and_future_snapshots_freeze_consumer(self):
        original = projection({}, seq=1, now=self.now)
        changes = (lambda snap: snap.update({"raw_prompt": "FIXTURE_PRIVATE_CANARY"}),
                   lambda snap: snap["roles"][0].update({"url": "https://private.invalid/"}),
                   lambda snap: snap.update({"at": (self.now + timedelta(seconds=3)).isoformat()}))
        for change in changes:
            snap = copy.deepcopy(original)
            change(snap)
            consumer = SceneConsumer(original["epoch"])
            with self.assertRaises(SceneDenied):
                consumer.accept(snap, now=self.now)
            self.assertEqual(consumer.state, "STALE")
            self.assertFalse(consumer.movement_allowed)

    def test_malformed_binding_values_raise_controlled_scene_denial(self):
        inputs = ({"reviewed": True, "scene_digest": True},
                  {"reviewed": True, "scene_digest": "a"*64, "roles": []})
        for value in inputs:
            with self.subTest(kind=type(value.get("roles")).__name__), self.assertRaises(SceneDenied):
                validate_bindings(value)


class AdversarialArtifactTests(unittest.TestCase):
    def test_changed_request_replay_cannot_replace_original_artifact_or_nonce(self):
        base = Path(os.environ.get("SO_TEST_TMP", Path.cwd() / ".test-tmp")).resolve()
        base.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="so-replay-regression-", dir=base) as scratch:
            self.assertTrue(Path(scratch).resolve().is_relative_to(base))
            store = ApprovalStore(Path(scratch) / "approval.sqlite")
            store.resume_fixture(preflight_passed=True)
            first_artifact = {"fields": {"claim": "synthetic supplied fact"}}
            first = store.create("A1", "same-request", "https://jobs.example.invalid/apply",
                                 "application.submit", first_artifact)
            with self.assertRaisesRegex(ApprovalDenied, "DUPLICATE_REQUEST"):
                store.create("A1", "same-request", "https://other.example.invalid/apply",
                             "application.submit", {"fields": {"claim": "changed"}})
            original = store.get(first["id"])
            self.assertEqual(original["artifact_hash"], canonical_artifact_hash(first_artifact))
            self.assertEqual(original["destination"], "https://jobs.example.invalid/apply")
            self.assertEqual(store.grant(first["id"], first["token"], user_id=1, chat_id=1)["state"], "APPROVED")

    def test_changed_artifact_body_cannot_keep_its_old_hash(self):
        base = Path(os.environ.get("SO_TEST_TMP", Path.cwd() / ".test-tmp")).resolve()
        base.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="so-artifact-regression-", dir=base) as scratch:
            self.assertTrue(Path(scratch).resolve().is_relative_to(base))
            store = StateStore(Path(scratch) / "state.sqlite")
            try:
                artifact = store.save_artifact("A1", "draft", {"claim": "synthetic supplied fact"})
                store.db.execute("UPDATE artifacts SET body=? WHERE id=?",
                                 ('{"claim":"tampered synthetic claim"}', artifact["id"]))
                store.db.commit()
                with self.assertRaises(ValueError):
                    store.read_artifact("A1", artifact["id"])
            finally:
                store.close()

    def test_backup_and_verification_release_windows_file_handles(self):
        base = Path(os.environ.get("SO_TEST_TMP", Path.cwd() / ".test-tmp")).resolve()
        base.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="so-backup-regression-", dir=base) as scratch:
            self.assertTrue(Path(scratch).resolve().is_relative_to(base))
            root = Path(scratch)
            store = StateStore(root / "state.sqlite")
            try:
                store.save_artifact("A1", "draft", {"claim": "synthetic supplied fact"})
                backup = root / "backup.sqlite"
                evidence = store.backup(backup)
                self.assertEqual(verify_backup(backup, evidence["sha256"]), 1)
                renamed = root / "renamed.sqlite"
                backup.rename(renamed)
                renamed.unlink()
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
