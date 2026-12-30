from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
import sqlite3
import tempfile
import unittest

from stratten_oak.database import DATABASES, DatabaseDenied, initialize_databases, inspect_databases
from stratten_oak.ledger import UsageLedger
from stratten_oak.office_reports import OfficeReports
from stratten_oak.approvals import ApprovalStore
from stratten_oak.scheduler import TokenTimeScheduler
from stratten_oak.state import StateStore


class DatabaseFoundationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / 'state'

    def test_missing_inspection_does_not_initialize_or_create_directories(self):
        result = inspect_databases(self.root)
        self.assertFalse(self.root.exists())
        self.assertFalse(result['ready'])
        self.assertEqual(set(result['databases']), set(DATABASES))
        self.assertTrue(all(row['status'] == 'missing' for row in result['databases'].values()))

    def test_all_seven_stores_are_versioned_and_integrity_checked(self):
        result = initialize_databases(self.root)
        self.assertTrue(result['ready'])
        self.assertEqual(set(result['databases']), set(DATABASES))
        for name, row in result['databases'].items():
            self.assertEqual(row['version'], 1)
            self.assertEqual(row['integrity'], 'ok')
            self.assertTrue(row['tables'])
        with closing(sqlite3.connect(self.root / 'actions.sqlite3')) as db:
            self.assertEqual(dict(db.execute('SELECT key,value FROM approval_meta')),
                             {'paused': '1', 'emergency': '0'})
        with closing(sqlite3.connect(self.root / 'scheduler.sqlite3')) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM tt_meta').fetchone()[0], 0)

    def test_adopts_existing_schemas_and_preserves_data_without_recovery(self):
        self.root.mkdir()
        now = datetime(2026, 12, 1, 12, tzinfo=timezone.utc)
        reports = OfficeReports(self.root)
        reports.record('A1', 'offline_check', now=now)
        ledger = UsageLedger(self.root / 'usage.sqlite3')
        reservation = ledger.reserve('A1', 17, 9, now=now)
        unknown = ledger.reserve('A2', 19, 7, now=now)
        ledger.mark_unknown(unknown)
        approvals = ApprovalStore(self.root / 'actions.sqlite3')
        approvals.resume_fixture(preflight_passed=True)
        approval = approvals.create('A1', 'migration-sentinel', 'https://jobs.example.invalid/apply',
                                    'application.submit',
                                    {'fields': {'statement': 'SYNTHETIC'}, 'attachments': [],
                                     'profile_version': 'fixture-profile-v1'}, now=now)
        TokenTimeScheduler(self.root / 'scheduler.sqlite3')
        store = StateStore(self.root / 'artifacts.sqlite3')
        try:
            artifact = store.save_artifact('A1', 'draft', {'text': 'synthetic sentinel'})
            store.audit('A1', 'FIXTURE_COMPLETE', artifact['id'])
        finally:
            store.close()
        # Existing state is preserved even when a constructor would apply
        # restart recovery. Initialization itself is not a broker restart.
        with closing(sqlite3.connect(self.root / 'actions.sqlite3')) as db:
            db.execute("UPDATE approval_meta SET value='0' WHERE key='paused'")
            db.execute("UPDATE approval_meta SET value='1' WHERE key='emergency'")
            db.execute("UPDATE approval_records SET state='EXECUTING' WHERE id=?", (approval['id'],))
            db.execute("UPDATE approval_outbox SET state='SENDING'")
            db.commit()
        with closing(sqlite3.connect(self.root / 'scheduler.sqlite3')) as db:
            db.execute("INSERT INTO tt_sessions(role_id,friday,timezone,checkpoint_at,metrics_hash,eligible,reason,metrics_json,state) "
                       "VALUES('A1','2026-12-04','America/New_York',?,'synthetic',1,'SYNTHETIC','{}','RUNNING')",
                       (now.isoformat(),))
            db.execute("INSERT INTO tt_meta(key,value) VALUES('high_water_utc',?)", (now.isoformat(),))
            db.commit()
        before_rows = {}
        for name in ('ui-activity.sqlite3', 'usage.sqlite3', 'actions.sqlite3', 'artifacts.sqlite3', 'scheduler.sqlite3'):
            with closing(sqlite3.connect(self.root / name)) as db:
                before_rows[name] = list(db.iterdump())
        result = initialize_databases(self.root)
        self.assertTrue(result['ready'])
        initialize_databases(self.root)
        for name, expected in before_rows.items():
            with closing(sqlite3.connect(self.root / name)) as db:
                self.assertEqual(list(db.iterdump()), expected)
        with closing(sqlite3.connect(self.root / 'usage.sqlite3')) as db:
            states = dict(db.execute('SELECT reservation_id,state FROM usage_reservations'))
            self.assertEqual(states[reservation], 'reserved')
            self.assertEqual(states[unknown], 'unknown')

    def test_unknown_version_preflight_denies_before_creating_any_other_store(self):
        self.root.mkdir()
        path = self.root / 'backend-status.sqlite3'
        with closing(sqlite3.connect(path)) as db:
            db.execute('PRAGMA user_version=99')
        before = path.read_bytes()
        self.assertEqual(inspect_databases(self.root)['databases'][path.name]['status'], 'unsupported_version')
        with self.assertRaisesRegex(DatabaseDenied, 'PREFLIGHT'):
            initialize_databases(self.root)
        self.assertEqual({p.name for p in self.root.iterdir()}, {path.name})
        self.assertEqual(path.read_bytes(), before)

    def test_unrecognized_schema_denies_and_unexpected_database_is_reported(self):
        self.root.mkdir()
        path = self.root / 'artifacts.sqlite3'
        with closing(sqlite3.connect(path)) as db:
            db.execute('CREATE TABLE private_extension(id INTEGER)')
        with self.assertRaisesRegex(DatabaseDenied, 'PREFLIGHT'):
            initialize_databases(self.root)
        self.assertFalse((self.root / 'actions.sqlite3').exists())
        path.unlink()
        extra = self.root / 'operator.sqlite3'
        extra.write_bytes(b'leave this unrelated store alone')
        result = initialize_databases(self.root)
        self.assertEqual(result['unexpected_databases'], [extra.name])
        self.assertEqual(extra.read_bytes(), b'leave this unrelated store alone')

    def test_linked_state_directory_is_rejected(self):
        target = Path(self.temp.name) / 'real'
        target.mkdir()
        try:
            self.root.symlink_to(target, target_is_directory=True)
        except OSError:
            self.skipTest('Directory symlinks unavailable for this Windows identity')
        with self.assertRaisesRegex(DatabaseDenied, 'UNLINKED'):
            initialize_databases(self.root)
        self.assertFalse(any(target.iterdir()))
