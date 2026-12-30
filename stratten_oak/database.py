"""Versioned schema setup for the existing local SQLite stores.

This operator utility initializes schemas only. It does not invoke broker,
approval, ledger or scheduler recovery, change recorded outcomes, start work,
or activate a model or integration. Each store is migrated transactionally;
the complete store set is validated before the first migration begins.
"""
from contextlib import closing
from functools import lru_cache
from pathlib import Path
import re
import sqlite3
import stat


SCHEMA_VERSION = 1

# These are the existing stores and their existing SQL definitions. Keeping
# their table inventories unchanged also preserves the fixed-scope backup API.
DATABASES = {
    'artifacts.sqlite3': (
        """CREATE TABLE IF NOT EXISTS artifacts (
            id TEXT PRIMARY KEY, role TEXT NOT NULL CHECK(role IN ('A1','A2','A3','A4')),
            kind TEXT NOT NULL, body TEXT NOT NULL, content_hash TEXT NOT NULL, created_at TEXT NOT NULL)""",
        """CREATE TABLE IF NOT EXISTS audit (
            seq INTEGER PRIMARY KEY, at TEXT NOT NULL, correlation_id TEXT NOT NULL,
            role TEXT NOT NULL, reason TEXT NOT NULL, policy_version TEXT NOT NULL,
            previous_hash TEXT NOT NULL, record_hash TEXT NOT NULL)""",
    ),
    'actions.sqlite3': (
        'CREATE TABLE IF NOT EXISTS approval_meta(key TEXT PRIMARY KEY, value TEXT NOT NULL)',
        """CREATE TABLE IF NOT EXISTS approval_records(
            id TEXT PRIMARY KEY, role_id TEXT NOT NULL, request_id TEXT UNIQUE NOT NULL,
            destination TEXT NOT NULL, operation TEXT NOT NULL, artifact_hash TEXT NOT NULL,
            policy_version TEXT NOT NULL, profile_version TEXT NOT NULL,
            operator_user_id INTEGER NOT NULL, operator_chat_id INTEGER NOT NULL,
            nonce_hash TEXT NOT NULL, created_at TEXT NOT NULL, expires_at TEXT NOT NULL,
            state TEXT NOT NULL, execution_id TEXT UNIQUE, receipt_json TEXT,
            reason_code TEXT, claimed_at TEXT)""",
        """CREATE TABLE IF NOT EXISTS approval_outbox(
            event_id TEXT PRIMARY KEY, dedup_key TEXT UNIQUE NOT NULL, kind TEXT NOT NULL,
            payload_json TEXT NOT NULL, state TEXT NOT NULL, created_at TEXT NOT NULL)""",
        """CREATE TABLE IF NOT EXISTS approval_updates(
            update_id TEXT PRIMARY KEY, callback_id TEXT UNIQUE NOT NULL,
            approval_id TEXT NOT NULL REFERENCES approval_records(id))""",
    ),
    'usage.sqlite3': (
        """CREATE TABLE IF NOT EXISTS ledger_metadata (
            key TEXT PRIMARY KEY, value TEXT NOT NULL
        ) STRICT""",
        """CREATE TABLE IF NOT EXISTS usage_reservations (
            reservation_id TEXT PRIMARY KEY,
            role_id TEXT NOT NULL CHECK(role_id IN ('A1','A2','A3','A4')),
            utc_day TEXT NOT NULL,
            utc_month TEXT NOT NULL,
            route TEXT NOT NULL,
            reserved_input INTEGER NOT NULL CHECK(reserved_input >= 0),
            reserved_output INTEGER NOT NULL CHECK(reserved_output >= 0),
            max_cost_microusd INTEGER NOT NULL CHECK(max_cost_microusd >= 0),
            state TEXT NOT NULL CHECK(state IN ('reserved','unknown','settled','overage')),
            actual_input INTEGER CHECK(actual_input >= 0),
            actual_output INTEGER CHECK(actual_output >= 0),
            actual_cost_microusd INTEGER CHECK(actual_cost_microusd >= 0),
            created_utc TEXT NOT NULL,
            settled_utc TEXT,
            CHECK(state != 'settled' OR (
                actual_input IS NOT NULL AND actual_output IS NOT NULL
                AND actual_cost_microusd IS NOT NULL
                AND actual_input <= reserved_input
                AND actual_output <= reserved_output
                AND actual_cost_microusd <= max_cost_microusd
            ))
        ) STRICT""",
        """CREATE INDEX IF NOT EXISTS usage_day_role
            ON usage_reservations(utc_day, role_id)""",
        """CREATE UNIQUE INDEX IF NOT EXISTS one_global_paid_slot
            ON usage_reservations((1))
            WHERE max_cost_microusd > 0 AND state IN ('reserved','unknown','overage')""",
    ),
    'scheduler.sqlite3': (
        'CREATE TABLE IF NOT EXISTS tt_meta(key TEXT PRIMARY KEY, value TEXT NOT NULL)',
        """CREATE TABLE IF NOT EXISTS tt_sessions(
            role_id TEXT NOT NULL, friday TEXT NOT NULL, timezone TEXT NOT NULL,
            checkpoint_at TEXT NOT NULL, metrics_hash TEXT NOT NULL, policy_version TEXT,
            eligible INTEGER NOT NULL, reason TEXT NOT NULL, metrics_json TEXT NOT NULL,
            state TEXT NOT NULL DEFAULT 'SCHEDULED', started_at TEXT, ended_at TEXT,
            calls INTEGER NOT NULL DEFAULT 0, input_tokens INTEGER NOT NULL DEFAULT 0,
            output_tokens INTEGER NOT NULL DEFAULT 0, artifact_hash TEXT,
            PRIMARY KEY(role_id,friday,timezone))""",
        """CREATE TABLE IF NOT EXISTS tt_call_reservations(
            ledger_id TEXT PRIMARY KEY, role_id TEXT NOT NULL, friday TEXT NOT NULL,
            input_tokens INTEGER NOT NULL, output_tokens INTEGER NOT NULL)""",
    ),
    'local-control.sqlite3': (
        'CREATE TABLE IF NOT EXISTS slot(id INTEGER PRIMARY KEY CHECK(id=1), role TEXT, reservation TEXT, phase TEXT)',
    ),
    'ui-activity.sqlite3': (
        'CREATE TABLE IF NOT EXISTS activity(id INTEGER PRIMARY KEY, role TEXT NOT NULL, kind TEXT NOT NULL, at TEXT NOT NULL)',
    ),
    'backend-status.sqlite3': (
        """CREATE TABLE IF NOT EXISTS role_status(
            role TEXT PRIMARY KEY CHECK(role IN ('A1','A2','A3','A4')),
            phase TEXT NOT NULL CHECK(phase IN ('IDLE','WORKING','NEEDS_INPUT','PAUSED')),
            updated_at TEXT NOT NULL)""",
    ),
}

_TOKENS = re.compile(r"'(?:[^']|'')*'|\"(?:[^\"]|\"\")*\"|`(?:[^`]|``)*`|\[[^\]]*\]|\w+|[^\s]", re.UNICODE)
_DB_NAME = re.compile(r'.*\.(?:sqlite3?|db)(?:-(?:wal|shm|journal))?\Z', re.IGNORECASE)
_SIDECARS = ('-wal', '-shm', '-journal')


class DatabaseDenied(ValueError):
    """A schema or storage check failed; the code contains no private data."""


def _normalized_sql(sql):
    # Normalize keyword case/spacing, preserving quoted literal values.
    return tuple(token if token[0] in "'\"`[" else token.lower()
                 for token in _TOKENS.findall(sql or ''))


def _schema(db):
    return {
        (kind, name, table): _normalized_sql(sql)
        for kind, name, table, sql in db.execute(
            "SELECT type,name,tbl_name,sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'")
    }


@lru_cache(maxsize=len(DATABASES))
def _expected_schema(name):
    with closing(sqlite3.connect(':memory:')) as db:
        for statement in DATABASES[name]:
            db.execute(statement)
        return _schema(db)


def _regular(path):
    info = path.lstat()
    if (stat.S_ISLNK(info.st_mode) or getattr(info, 'st_file_attributes', 0) & 0x400
            or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1):
        raise DatabaseDenied('REGULAR_SINGLE_LINK_DATABASE_REQUIRED')
    return info


def _root(value):
    if not isinstance(value, (str, Path)) or not str(value):
        raise DatabaseDenied('TRUSTED_ABSOLUTE_STATE_ROOT_REQUIRED')
    path = Path(value)
    if not path.is_absolute() or '..' in path.parts or str(path).startswith(('\\\\', '//')):
        raise DatabaseDenied('TRUSTED_ABSOLUTE_STATE_ROOT_REQUIRED')
    for component in reversed((path, *path.parents)):
        try:
            info = component.lstat()
        except FileNotFoundError:
            continue
        if (stat.S_ISLNK(info.st_mode) or getattr(info, 'st_file_attributes', 0) & 0x400
                or not stat.S_ISDIR(info.st_mode)):
            raise DatabaseDenied('UNLINKED_STATE_DIRECTORY_REQUIRED')
    return path


def _inspect_connection(db, name):
    version = db.execute('PRAGMA user_version').fetchone()[0]
    schema = _schema(db)
    result = {'version': version, 'tables': sorted(key[1] for key in schema if key[0] == 'table')}
    if version not in (0, SCHEMA_VERSION):
        return result | {'status': 'unsupported_version'}
    if db.execute('PRAGMA integrity_check').fetchone()[0] != 'ok':
        return result | {'status': 'integrity_failed'}
    if not schema and version == 0:
        return result | {'status': 'uninitialized', 'integrity': 'ok'}
    if schema != _expected_schema(name):
        return result | {'status': 'invalid_schema'}
    if db.execute('PRAGMA foreign_key_check').fetchone() is not None:
        return result | {'status': 'foreign_key_failed'}
    return result | {'status': 'ready' if version == SCHEMA_VERSION else 'migration_required',
                     'integrity': 'ok'}


def inspect_databases(state_root):
    """Read schema/version/integrity metadata; never create a missing store."""
    root = _root(state_root)
    records = {}
    for name in DATABASES:
        path = root / name
        try:
            _regular(path)
        except FileNotFoundError:
            records[name] = {'status': 'missing', 'version': None, 'tables': []}
            continue
        for suffix in _SIDECARS:
            sidecar = path.with_name(name + suffix)
            try:
                _regular(sidecar)
            except FileNotFoundError:
                pass
        try:
            with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=3)) as db:
                db.execute('PRAGMA query_only=ON')
                db.execute('PRAGMA trusted_schema=OFF')
                records[name] = _inspect_connection(db, name)
        except sqlite3.DatabaseError:
            records[name] = {'status': 'unreadable', 'version': None, 'tables': []}
    allowed = set(DATABASES) | {name + suffix for name in DATABASES for suffix in _SIDECARS}
    unexpected = sorted(entry.name for entry in root.iterdir()
                        if _DB_NAME.fullmatch(entry.name) and entry.name not in allowed) if root.exists() else []
    return {'state_root': str(root), 'schema_version': SCHEMA_VERSION,
            'ready': all(row['status'] == 'ready' for row in records.values()),
            'databases': records, 'unexpected_databases': unexpected}


def initialize_databases(state_root):
    """Initialize/adopt the existing seven schemas without performing recovery.

    Version-zero stores must match a known existing schema (or be empty).
    Unknown versions, additional tables/triggers, and integrity failures stop
    the entire preflight before any missing store is created. Unexpected other
    database files are reported and left untouched.
    """
    before = inspect_databases(state_root)
    acceptable = {'ready', 'missing', 'migration_required', 'uninitialized'}
    if any(row['status'] not in acceptable for row in before['databases'].values()):
        raise DatabaseDenied('DATABASE_PREFLIGHT_FAILED')
    root = _root(state_root)
    if not root.parent.is_dir():
        raise DatabaseDenied('EXISTING_STATE_PARENT_REQUIRED')
    root.mkdir(exist_ok=True)
    for name, statements in DATABASES.items():
        path = root / name
        # Re-check paths and versions inside each transaction. This utility
        # assumes a trusted, quiescent operator; it is not an OS process barrier.
        _root(root)
        if path.exists() or path.is_symlink():
            _regular(path)
        with closing(sqlite3.connect(path, timeout=10, isolation_level=None)) as db:
            db.execute('PRAGMA foreign_keys=ON')
            db.execute('PRAGMA trusted_schema=OFF')
            db.execute('PRAGMA synchronous=FULL')
            db.execute('BEGIN IMMEDIATE')
            try:
                current = _inspect_connection(db, name)
                if current['status'] not in {'ready', 'migration_required', 'uninitialized'}:
                    raise DatabaseDenied('DATABASE_CHANGED_AFTER_PREFLIGHT')
                for statement in statements:
                    db.execute(statement)
                if name == 'actions.sqlite3':
                    db.executemany('INSERT OR IGNORE INTO approval_meta(key,value) VALUES(?,?)',
                                   [('paused', '1'), ('emergency', '0')])
                # No scheduler clock watermark is invented; its existing
                # constructor leaves tt_meta empty until a real clock event.
                db.execute('PRAGMA user_version=1')
                db.commit()
            except BaseException:
                db.rollback()
                raise
    return inspect_databases(root)
