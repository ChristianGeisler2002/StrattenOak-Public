import tempfile
from pathlib import Path
import unittest
from stratten_oak.state import StateStore, verify_backup


class StateTests(unittest.TestCase):
    def test_role_scope_hashchain_backup_restore_and_tamper(self):
        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch)
            store = StateStore(root / "state.db")
            try:
                artifact = store.save_artifact("A1", "draft", {"private": "synthetic fact"})
                self.assertEqual(store.read_artifact("A1", artifact["id"])["private"], "synthetic fact")
                with self.assertRaises(ValueError): store.read_artifact("A2", artifact["id"])
                store.audit("A1", "FIXTURE_COMPLETE")
                self.assertTrue(store.verify_audit())
                with self.assertRaises(ValueError): store.audit("A1", "arbitrary raw personal text")
                backup = root / "backup.sqlite3"
                evidence = store.backup(backup)
                self.assertEqual(verify_backup(backup, evidence["sha256"]), 1)
                with self.assertRaises(ValueError): store.backup(backup)
                with self.assertRaises(ValueError): verify_backup(backup, "0"*64)
                store.db.execute("UPDATE audit SET reason='MODIFIED'")
                store.db.commit()
                self.assertFalse(store.verify_audit())
            finally:
                store.close()
