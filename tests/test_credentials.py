import os
from pathlib import Path
import tempfile
import unittest

from stratten_oak.credential_store import CredentialError, CredentialStore, HEADER


@unittest.skipUnless(os.name == 'nt', 'Genuine Windows DPAPI is required')
class CredentialTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / 'StrattenOak' / 'runtime' / 'secrets'
        self.store = CredentialStore(self.root)

    def test_startup_and_missing_reads_create_no_files(self):
        self.assertFalse(self.root.exists())
        self.assertIsNone(self.store.get('openai'))
        self.assertFalse(self.store.configured('openai'))
        self.assertFalse(self.store.delete('openai'))
        self.assertFalse(self.root.exists())

    def test_genuine_dpapi_roundtrip_never_writes_plaintext(self):
        marker = 'synthetic-credential-roundtrip-123456789'
        self.store.set('openai', marker)
        wire = (self.root / 'openai.dpapi').read_bytes()
        self.assertTrue(wire.startswith(HEADER))
        self.assertNotIn(marker.encode(), wire)
        self.assertNotIn(b'"value"', wire)
        self.assertEqual(self.store.get('openai'), marker)
        self.assertEqual(CredentialStore(self.root).get('openai'), marker)
        self.assertTrue(self.store.configured('openai'))
        self.assertEqual([p.name for p in self.root.iterdir()], ['openai.dpapi'])

    def test_updating_and_deleting_one_provider_preserves_others(self):
        self.store.set('openai', 'synthetic-original')
        self.store.set('anthropic', 'synthetic-other')
        self.store.set('openai', 'synthetic-replacement')
        self.assertEqual(self.store.get('openai'), 'synthetic-replacement')
        self.assertEqual(self.store.get('anthropic'), 'synthetic-other')
        self.assertTrue(self.store.delete('openai'))
        self.assertFalse(self.store.delete('openai'))
        self.assertFalse(self.store.configured('openai'))
        self.assertTrue(self.store.configured('anthropic'))

    def test_unicode_and_maximum_length_values_roundtrip(self):
        for value in ('synthetic-unicode-\u00e9', '"' * 4096):
            self.store.set('openai', value)
            self.assertEqual(self.store.get('openai'), value)

    def test_corruption_and_provider_file_swapping_are_denied(self):
        self.store.set('openai', 'synthetic-corruption-marker')
        wire = (self.root / 'openai.dpapi').read_bytes()
        (self.root / 'anthropic.dpapi').write_bytes(wire)
        with self.assertRaises(CredentialError):
            self.store.get('anthropic')
        corrupt = bytearray(wire)
        corrupt[-1] ^= 0x80
        (self.root / 'openai.dpapi').write_bytes(corrupt)
        with self.assertRaises(CredentialError):
            self.store.get('openai')

    def test_invalid_values_and_provider_names_never_appear_in_errors(self):
        marker = 'synthetic-secret-must-not-leak'
        for provider in ('ollama', '../openai', marker, None, []):
            for operation in (lambda: self.store.set(provider, marker), lambda: self.store.get(provider),
                              lambda: self.store.configured(provider), lambda: self.store.delete(provider)):
                with self.assertRaises(CredentialError) as error:
                    operation()
                self.assertNotIn(marker, str(error.exception))
                self.assertNotIn(marker, repr(error.exception))
        for value in ('', marker + '\n', marker + '\x00', 'x' * 4097, None):
            with self.assertRaises(CredentialError) as error:
                self.store.set('openai', value)
            self.assertNotIn(marker, str(error.exception))
        self.assertNotIn(marker, repr(self.store))
        self.assertFalse(self.root.exists())

    def test_hardlinked_credential_file_is_rejected(self):
        self.store.set('telegram', 'synthetic-link-marker')
        path = self.root / 'telegram.dpapi'
        try:os.link(path, self.root / 'linked.dpapi')
        except OSError:self.skipTest('This filesystem does not support test hardlinks')
        for operation in (lambda: self.store.get('telegram'), lambda: self.store.delete('telegram'),
                          lambda: self.store.set('telegram', 'synthetic-replacement')):
            with self.assertRaises(CredentialError):
                operation()

    def test_linked_directory_is_rejected_when_windows_allows_test_symlinks(self):
        destination = Path(self.temp.name) / 'real-secrets'
        destination.mkdir()
        link = Path(self.temp.name) / 'linked-secrets'
        try:
            link.symlink_to(destination, target_is_directory=True)
        except OSError:
            self.skipTest('Windows account does not permit creating test symlinks')
        linked = CredentialStore(link)
        for operation in (lambda: linked.get('openai'), lambda: linked.set('openai', 'synthetic-marker')):
            with self.assertRaises(CredentialError):
                operation()
        self.assertEqual(list(destination.iterdir()), [])


if __name__ == '__main__':
    unittest.main()
