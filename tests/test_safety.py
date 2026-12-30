from dataclasses import replace
import socket
import unittest

from stratten_oak.safety import OfflineGuard, SafetyDenied, WorkerFiles, relative_name, HealthSample, health_decision
from stratten_oak.host import check_binding


class SafetyTests(unittest.TestCase):
    def test_network_creation_and_dns_blocked_before_connection(self):
        with OfflineGuard() as guard:
            for action in (lambda: socket.socket(), lambda: socket.getaddrinfo("example.invalid", 443),
                           lambda: socket.create_connection(("127.0.0.1", 1))):
                with self.assertRaises(SafetyDenied): action()
            self.assertEqual(len(guard.attempts), 3)

    def test_path_attack_strings_rejected(self):
        for value in ("../secret", "C:\\file", "\\\\server\\share", "\\\\?\\C:\\x", "a:stream", "a/b", "CON.txt", "NUL", "COM1.txt", "report.", "a\x00b", "\u212a.txt", "..", "x "):
            with self.subTest(value=value), self.assertRaises(SafetyDenied): relative_name(value)

    def test_no_generic_filesystem_even_for_harmless_name(self):
        for method in (WorkerFiles().read, WorkerFiles().write, WorkerFiles().list):
            with self.assertRaises(SafetyDenied): method("canary.txt")

    def good(self):
        g = 1024**3
        return HealthSample(8, 10.0, 2*g, 0, 6*g, 100*g, 500*g, 30*g, 80,
                            volume_matches=True, watchdog_alive=True)

    def test_health_unknown_denies(self):
        self.assertFalse(health_decision(HealthSample())["dispatch_allowed"])

    def test_health_safe_fixture_and_stricter_cpu_limit(self):
        self.assertTrue(health_decision(self.good())["dispatch_allowed"])
        self.assertFalse(health_decision(replace(self.good(), logical_cpus=22, aggregate_cpu_percent_60s=10))["dispatch_allowed"])

    def test_health_stops_unsafe_conditions(self):
        cases = [{"available_memory_bytes": 1}, {"services_memory_bytes": 5*1024**3},
                 {"battery_percent": 24}, {"battery_saver": True}, {"temperature_c": 85, "hot_seconds": 30},
                 {"external_free_bytes": 1}, {"host_free_bytes": 1}, {"volume_matches": False},
                 {"watchdog_alive": False}, {"sleep_resumed": True}, {"clock_stable": False}, {"queue_depth": 101}]
        for change in cases:
            with self.subTest(change=change):
                self.assertFalse(health_decision(replace(self.good(), **change))["dispatch_allowed"])

    def test_blender_disabled_below_four_gib_available(self):
        decision = health_decision(replace(self.good(), available_memory_bytes=3*1024**3))
        self.assertTrue(decision["dispatch_allowed"])
        self.assertFalse(decision["blender_allowed"])
        self.assertFalse(decision["temperature_verified"])

    def test_exfat_or_volume_substitution_prevents_deployment(self):
        binding = {"volume_guid": "original", "volume_serial": "123", "filesystem": "NTFS"}
        observed = {"volume_guid": "replacement", "volume_serial": "123", "filesystem": "exFAT", "external_usb_verified": True}
        reasons = check_binding(binding, observed)
        self.assertIn("FILESYSTEM_ACLS_UNAVAILABLE", reasons)
        self.assertIn("VOLUME_VOLUME_GUID_MISMATCH", reasons)
        self.assertIn("ISOLATION_UNVERIFIED", reasons)
