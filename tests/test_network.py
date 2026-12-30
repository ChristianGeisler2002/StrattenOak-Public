import unittest
from stratten_oak.network import NetworkPolicy, Rule, NetworkDenied


class NetworkTests(unittest.TestCase):
    def setUp(self):
        self.policy = NetworkPolicy([Rule("provider.invalid", "/research"),
                                     Rule("school-provider.invalid", "/", category="school")],
                                    blocked_domains=["school.invalid"])
        self.kw = {"mode": "fixture-policy-test", "addresses": ["93.184.216.34"], "peer": "93.184.216.34"}

    def test_offline_denies_even_allowed_url(self):
        with self.assertRaises(NetworkDenied): self.policy.check("https://provider.invalid/research")

    def test_exact_fixture_rule(self):
        self.assertTrue(self.policy.check("https://provider.invalid/research", **self.kw)["fixture_only"])

    def test_no_wildcard_paths_methods_schools_or_confused_urls(self):
        urls = ["https://provider.invalid/other", "https://sub.provider.invalid/research", "mailto:person@example.invalid",
                "https://provider.invalid@127.0.0.1/research", "http://provider.invalid/research",
                "https://provider.invalid:444/research", "https://provider.invalid/research?secret=x",
                "https://provider.invalid/a/../research", "https://provider.invalid/%2e%2e/research",
                "https://school-provider.invalid/", "https://school.invalid/", "https://localhost/research",
                "https://provider.invalid/research#x", "https://provider.invalid./research"]
        for url in urls:
            with self.subTest(url=url), self.assertRaises(NetworkDenied): self.policy.check(url, **self.kw)
        with self.assertRaises(NetworkDenied): self.policy.check("https://provider.invalid/research", method="POST", **self.kw)

    def test_private_mapped_metadata_numeric_and_rebinding_denied(self):
        for address in ("127.0.0.1", "10.0.0.1", "169.254.169.254", "::1", "::ffff:93.184.216.34", "ff02::1", "0x7f000001", "2130706433"):
            with self.subTest(address=address), self.assertRaises(NetworkDenied):
                self.policy.check("https://provider.invalid/research", mode="fixture-policy-test", addresses=[address], peer=address)
        with self.assertRaises(NetworkDenied):
            self.policy.check("https://provider.invalid/research", **(self.kw | {"peer": "8.8.8.8"}))

    def test_redirect_and_unbounded_response_denied(self):
        with self.assertRaises(NetworkDenied): self.policy.redirect("https://provider.invalid/research", "https://school.invalid/", **self.kw)
        with self.assertRaises(NetworkDenied): self.policy.check("https://provider.invalid/research", content_bytes=65537, **self.kw)
