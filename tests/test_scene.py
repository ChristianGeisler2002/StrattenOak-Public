from datetime import datetime, timedelta, timezone
import copy
import unittest
from stratten_oak.scene import projection, validate, SceneConsumer, SceneDenied, validate_bindings


class SceneTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 10, 26, 12, tzinfo=timezone.utc)

    def test_projection_drops_private_fields_and_enum_injection(self):
        snap = projection({"A1": {"draft": "PRIVATE SECRET", "display_phase": "run python", "label": "access_token"}}, seq=1, now=self.now)
        self.assertNotIn("PRIVATE", str(snap))
        self.assertNotIn("access_token", str(snap))
        self.assertEqual(snap["roles"][0]["phase"], "OFFLINE")

    def test_only_own_office_and_ordered_leisure(self):
        for role in ("A1", "A2", "A3", "A4"):
            snap = projection({role: {"display_phase": "WORKING"}}, seq=1, now=self.now)
            self.assertEqual(next(r for r in snap["roles"] if r["role_id"] == role)["room"], "office_"+role)
        rooms = [projection({}, seq=1, now=self.now, idle_step=i)["roles"][0]["room"] for i in range(3)]
        self.assertEqual(rooms, ["arcade", "nightclub", "living_room"])

    def test_stale_replay_oversize_wrong_role_freeze(self):
        snap = projection({}, seq=1, now=self.now)
        consumer = SceneConsumer(snap["epoch"])
        consumer.accept(snap, now=self.now)
        with self.assertRaises(SceneDenied): consumer.accept(snap, now=self.now)
        self.assertFalse(consumer.movement_allowed)
        with self.assertRaises(SceneDenied): validate(snap, now=self.now+timedelta(seconds=16))
        altered = copy.deepcopy(snap)
        altered["roles"][0]["label"] = "x"*20000
        with self.assertRaises(SceneDenied): validate(altered, now=self.now)
        altered = copy.deepcopy(snap)
        altered["roles"][0]["room"] = "office_A4"
        with self.assertRaises(SceneDenied): validate(altered, now=self.now)

    def test_integrity_tampering_and_unreviewed_bindings_deny(self):
        key = b"fixture-not-a-live-key"
        snap = projection({}, seq=1, now=self.now, integrity_key=key)
        validate(snap, now=self.now, integrity_key=key)
        snap["seq"] = 2
        with self.assertRaises(SceneDenied): validate(snap, now=self.now, integrity_key=key)
        with self.assertRaises(SceneDenied): validate_bindings({"reviewed": False})
