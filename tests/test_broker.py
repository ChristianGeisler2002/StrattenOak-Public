from datetime import datetime, timedelta, timezone
import tempfile
from pathlib import Path
import unittest

from stratten_oak.broker import FixtureBroker, BrokerDenied, environment_status
from stratten_oak.approvals import ApprovalStore
from stratten_oak.roles import demo_contexts
from stratten_oak.safety import OfflineGuard


class BrokerTests(unittest.TestCase):
    def test_flags_and_dummy_keys_do_not_activate_anything(self):
        for env in ({}, {"ANTHROPIC_API_KEY": "sk-ant-dummy", "OPENAI_API_KEY": "sk-dummy"},
                    {"SO_MODE": "live", "SO_LIVE_ENABLED": "true", "SO_TELEGRAM_ENABLED": "malformed"}):
            self.assertFalse(environment_status(env)["live_enabled"])
            self.assertFalse(environment_status(env)["telegram_enabled"])

    def test_role_scope_tools_stop_and_restart(self):
        with tempfile.TemporaryDirectory() as scratch, OfflineGuard() as guard:
            broker = FixtureBroker(Path(scratch))
            try:
                with self.assertRaises(BrokerDenied): broker.issue_fixture_capability("A1")
                broker.resume_fixture()
                one = broker.issue_fixture_capability("A1")
                two = broker.issue_fixture_capability("A2")
                result = broker.request(one, "role.run", {"context": demo_contexts()["A1"]})
                with self.assertRaises(ValueError): broker.request(two, "artifact.read", {"artifact_id": result["artifact"]["id"]})
                for tool in ("shell", "email.send", "network.fetch", "approval.grant", "policy.raise_budget", "school.open", "blender.python"):
                    with self.subTest(tool=tool), self.assertRaises(BrokerDenied): broker.request(one, tool, {})
                with self.assertRaises(BrokerDenied): broker.request("A1", "role.run", {"context": {}})
                with self.assertRaises(BrokerDenied): broker._role(one, now=datetime.now(timezone.utc)+timedelta(minutes=6))
                broker.stop()
                with self.assertRaises(BrokerDenied): broker.request(one, "role.run", {"context": {}})
            finally:
                broker.close()
            restarted = FixtureBroker(Path(scratch))
            try:
                self.assertTrue(restarted.paused)
                self.assertTrue(restarted.approvals.status()["emergency_latched"])
                with self.assertRaises(BrokerDenied): restarted.request(one, "role.run", {"context": {}})
            finally:
                restarted.close()
            self.assertEqual(guard.attempts, [])

    def test_supervisor_cannot_receive_private_drafts(self):
        with tempfile.TemporaryDirectory() as scratch:
            broker = FixtureBroker(scratch)
            try:
                broker.resume_fixture()
                token = broker.issue_fixture_capability("A4")
                with self.assertRaises(BrokerDenied): broker.request(token, "role.run", {"context": {"drafts": ["private"]}})
            finally:
                broker.close()

    def test_external_stop_latch_and_unicode_token_deny_running_fixture(self):
        with tempfile.TemporaryDirectory() as scratch:
            broker = FixtureBroker(scratch)
            try:
                broker.resume_fixture()
                token = broker.issue_fixture_capability("A1")
                with self.assertRaises(BrokerDenied): broker._role("\u2603")
                external = ApprovalStore(Path(scratch) / "actions.sqlite3", operator_user_id=100, operator_chat_id=200)
                external.stop()
                with self.assertRaises(BrokerDenied):
                    broker.request(token, "model.fixture", {"input_tokens": 1, "output_tokens": 1, "route": "fixture.haiku"})
                with self.assertRaises(BrokerDenied): broker.issue_fixture_capability("A1")
            finally:
                broker.close()
