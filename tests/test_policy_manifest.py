import json
from pathlib import Path
import unittest
from stratten_oak.ledger import ROLE_TOKEN_CAPS
from stratten_oak.__main__ import status


class PolicyManifestTests(unittest.TestCase):
    def test_config_matches_enforced_caps_and_stays_offline(self):
        root = Path(__file__).resolve().parent.parent
        policy = json.loads((root / "config/policy.json").read_text())
        for role, (input_cap, output_cap) in ROLE_TOKEN_CAPS.items():
            self.assertEqual(policy["daily_token_limits"][role], {"input": input_cap, "output": output_cap})
        self.assertEqual(sum(v[0] for v in ROLE_TOKEN_CAPS.values()), 100000)
        self.assertEqual(sum(v[1] for v in ROLE_TOKEN_CAPS.values()), 17000)
        for field in ("live_enabled", "external_actions_enabled", "telegram_enabled", "blender_enabled", "spending_enabled"):
            self.assertIs(policy[field], False)
        self.assertEqual(policy["effective_daily_cost_microusd"], 0)
        self.assertFalse(status()["deployment_enabled"])

    def test_env_template_has_only_blank_credentials_and_explicit_disabled_flags(self):
        root = Path(__file__).resolve().parent.parent
        values = dict(line.split("=", 1) for line in (root / ".env.example").read_text().splitlines() if line and not line.startswith("#"))
        for name in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "TELEGRAM_BOT_TOKEN", "TELEGRAM_USER_ID", "TELEGRAM_CHAT_ID", "HAIKU_MODEL", "GPT_MODEL", "APPROVED_SOURCE_CREDENTIAL"):
            self.assertEqual(values[name], "")
        self.assertEqual(values["SO_MODE"], "offline")
        self.assertEqual(values["SO_LIVE_ENABLED"], "false")
