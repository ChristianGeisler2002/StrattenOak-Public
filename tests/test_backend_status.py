from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3
import tempfile
import unittest

from stratten_oak.backend_status import RuntimeStatus


class RuntimeStatusTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / 'Expansion' / 'StrattenOak' / 'runtime'

    def test_missing_snapshot_defaults_without_creating_storage(self):
        status = RuntimeStatus(self.root)
        self.assertFalse(self.root.exists())
        expected = {role: 'IDLE' for role in ('A1', 'A2', 'A3', 'A4')}
        self.assertEqual(status.snapshot(), expected)
        self.assertFalse(self.root.exists())
        changed = status.snapshot()
        changed['A1'] = 'WORKING'
        self.assertEqual(status.snapshot(), expected)

    def test_instances_share_persisted_backend_phases_and_timestamp(self):
        backend = RuntimeStatus(self.root)
        desktop = RuntimeStatus(self.root)
        backend.set_phase('A1', 'WORKING')
        self.assertEqual(desktop.snapshot()['A1'], 'WORKING')
        desktop.set_phase('A2', 'NEEDS_INPUT')
        self.assertEqual(backend.snapshot()['A2'], 'NEEDS_INPUT')
        backend.set_phase('A1', 'PAUSED')
        self.assertEqual(desktop.snapshot(), {'A1': 'PAUSED', 'A2': 'NEEDS_INPUT', 'A3': 'IDLE', 'A4': 'IDLE'})
        with closing(sqlite3.connect(backend.path)) as db:
            stamp = db.execute("SELECT updated_at FROM role_status WHERE role='A1'").fetchone()[0]
        self.assertIsNotNone(datetime.fromisoformat(stamp).tzinfo)
        self.assertEqual(RuntimeStatus(self.root).snapshot(), desktop.snapshot())

    def test_invalid_role_or_phase_is_denied_without_creating_storage(self):
        status = RuntimeStatus(self.root)
        for role, phase in (('A9', 'IDLE'), ('A1', 'RUN_COMMAND'), ('A1', None), ([], 'IDLE'), ('A1', [])):
            with self.subTest(role=role, phase=phase), self.assertRaisesRegex(ValueError, 'BACKEND_PHASE_INVALID'):
                status.set_phase(role, phase)
        self.assertFalse(self.root.exists())

    def test_guard_denies_reads_and_writes_before_storage_access(self):
        allowed = False
        status = RuntimeStatus(self.root, storage_guard=lambda: allowed)
        self.assertFalse(self.root.exists())
        for operation in (status.snapshot, lambda: status.set_phase('A1', 'WORKING')):
            with self.assertRaisesRegex(ValueError, 'BACKEND_STORAGE_UNAVAILABLE'):
                operation()
        self.assertFalse(self.root.exists())
        allowed = True
        status.set_phase('A1', 'WORKING')
        before = status.path.read_bytes()
        allowed = False
        with self.assertRaisesRegex(ValueError, 'BACKEND_STORAGE_UNAVAILABLE'):
            status.set_phase('A1', 'PAUSED')
        with self.assertRaisesRegex(ValueError, 'BACKEND_STORAGE_UNAVAILABLE'):
            status.snapshot()
        self.assertEqual(status.path.read_bytes(), before)

    def test_corrupt_storage_surfaces_error_instead_of_idle_success(self):
        self.root.mkdir(parents=True)
        status = RuntimeStatus(self.root)
        status.path.write_bytes(b'corrupted SQLite data')
        with self.assertRaises(sqlite3.DatabaseError):
            status.snapshot()
        with self.assertRaises(sqlite3.DatabaseError):
            status.set_phase('A1', 'WORKING')
        self.assertEqual(status.path.read_bytes(), b'corrupted SQLite data')

    def test_working_requires_a_fresh_heartbeat_without_rewriting_stored_state(self):
        status = RuntimeStatus(self.root)
        now = datetime(2026, 12, 1, 5, 0, tzinfo=timezone.utc)
        status.set_phase('A1', 'WORKING', now=now)
        status.set_phase('A2', 'PAUSED', now=now)
        self.assertEqual(status.snapshot(now=now + timedelta(seconds=5))['A1'], 'WORKING')
        expired = status.snapshot(now=now + timedelta(seconds=6))
        self.assertEqual(expired['A1'], 'NEEDS_INPUT')
        self.assertEqual(expired['A2'], 'PAUSED')
        with closing(sqlite3.connect(status.path)) as db:
            self.assertEqual(db.execute("SELECT phase FROM role_status WHERE role='A1'").fetchone()[0], 'WORKING')
        status.set_phase('A1', 'WORKING', now=now + timedelta(seconds=6))
        self.assertEqual(status.snapshot(now=now + timedelta(seconds=10))['A1'], 'WORKING')

    def test_invalid_naive_or_future_timestamps_are_denied(self):
        status = RuntimeStatus(self.root)
        now = datetime(2026, 12, 1, 5, 0, tzinfo=timezone.utc)
        status.set_phase('A1', 'WORKING', now=now)
        for stamp in ('not a timestamp', now.replace(tzinfo=None).isoformat(),
                      (now + timedelta(seconds=6)).isoformat()):
            with closing(sqlite3.connect(status.path)) as db:
                with db:
                    db.execute('UPDATE role_status SET updated_at=?', (stamp,))
            with self.subTest(stamp=stamp), self.assertRaisesRegex(ValueError, 'BACKEND_STATUS_INVALID'):
                status.snapshot(now=now)

    def test_injected_clock_must_be_aware_without_creating_storage(self):
        status = RuntimeStatus(self.root)
        for now in (datetime(2026, 12, 1), '2026-12-01'):
            with self.subTest(now=now), self.assertRaisesRegex(ValueError, 'AWARE_BACKEND_CLOCK_REQUIRED'):
                status.set_phase('A1', 'WORKING', now=now)
            with self.assertRaisesRegex(ValueError, 'AWARE_BACKEND_CLOCK_REQUIRED'):
                status.snapshot(now=now)
        self.assertFalse(self.root.exists())


if __name__ == '__main__':
    unittest.main()
