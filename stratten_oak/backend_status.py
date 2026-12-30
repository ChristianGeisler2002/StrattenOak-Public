"""Shared, bounded local backend phases for the desktop and scene feed."""
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
import sqlite3


ROLES = ('A1', 'A2', 'A3', 'A4')
PHASES = ('IDLE', 'WORKING', 'NEEDS_INPUT', 'PAUSED')


def _clock(now):
    now = datetime.now(timezone.utc) if now is None else now
    if not isinstance(now, datetime) or now.tzinfo is None or now.utcoffset() is None:
        raise ValueError('AWARE_BACKEND_CLOCK_REQUIRED')
    return now.astimezone(timezone.utc)


class RuntimeStatus:
    def __init__(self, state_root, storage_guard=None):
        self.root = Path(state_root)
        self.path = self.root / 'backend-status.sqlite3'
        self.storage_guard = storage_guard

    def _require_storage(self):
        if self.storage_guard is not None and not self.storage_guard():
            raise ValueError('BACKEND_STORAGE_UNAVAILABLE')

    def set_phase(self, role, phase, *, now=None):
        if type(role) is not str or role not in ROLES or type(phase) is not str or phase not in PHASES:
            raise ValueError('BACKEND_PHASE_INVALID')
        self._require_storage()
        now = _clock(now)
        self.root.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path, timeout=3)) as db:
            db.execute('PRAGMA trusted_schema=OFF')
            with db:
                db.execute("""CREATE TABLE IF NOT EXISTS role_status(
                    role TEXT PRIMARY KEY CHECK(role IN ('A1','A2','A3','A4')),
                    phase TEXT NOT NULL CHECK(phase IN ('IDLE','WORKING','NEEDS_INPUT','PAUSED')),
                    updated_at TEXT NOT NULL)""")
                db.execute('INSERT INTO role_status(role,phase,updated_at) VALUES(?,?,?) '
                           'ON CONFLICT(role) DO UPDATE SET phase=excluded.phase,updated_at=excluded.updated_at',
                           (role, phase, now.isoformat()))

    def snapshot(self, *, now=None):
        self._require_storage()
        now = _clock(now)
        result = {role: 'IDLE' for role in ROLES}
        if not self.path.exists():
            return result
        # A read must not create a fresh database if storage disappears.
        with closing(sqlite3.connect(self.path.absolute().as_uri() + '?mode=ro', uri=True, timeout=3)) as db:
            db.execute('PRAGMA query_only=ON')
            db.execute('PRAGMA trusted_schema=OFF')
            rows = db.execute('SELECT role,phase,updated_at FROM role_status').fetchmany(len(ROLES) + 1)
        seen = set()
        for role, phase, updated_at in rows:
            if role not in ROLES or phase not in PHASES or role in seen:
                raise ValueError('BACKEND_STATUS_INVALID')
            if type(updated_at) is not str or len(updated_at) > 64:
                raise ValueError('BACKEND_STATUS_INVALID')
            try:
                updated = _clock(datetime.fromisoformat(updated_at))
            except ValueError:
                raise ValueError('BACKEND_STATUS_INVALID') from None
            age = (now - updated).total_seconds()
            if age < -5:
                raise ValueError('BACKEND_STATUS_INVALID')
            seen.add(role)
            result[role] = 'NEEDS_INPUT' if phase == 'WORKING' and age > 5 else phase
        return result
