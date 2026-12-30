"""Broker-owned SQLite artifacts/audit with consistent backup and integrity checks."""
from datetime import datetime, timezone
from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3
import uuid

from .safety import object_id


def canonical(value):
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":"), allow_nan=False)


class StateStore:
    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(self.path)
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript("""
          CREATE TABLE IF NOT EXISTS artifacts (
            id TEXT PRIMARY KEY, role TEXT NOT NULL CHECK(role IN ('A1','A2','A3','A4')),
            kind TEXT NOT NULL, body TEXT NOT NULL, content_hash TEXT NOT NULL, created_at TEXT NOT NULL);
          CREATE TABLE IF NOT EXISTS audit (
            seq INTEGER PRIMARY KEY, at TEXT NOT NULL, correlation_id TEXT NOT NULL,
            role TEXT NOT NULL, reason TEXT NOT NULL, policy_version TEXT NOT NULL,
            previous_hash TEXT NOT NULL, record_hash TEXT NOT NULL);
        """)
        self.db.commit()

    def close(self):
        self.db.close()

    def save_artifact(self, role, kind, body):
        if role not in ("A1", "A2", "A3", "A4") or kind not in ("role_result", "draft", "plan", "receipt"):
            raise ValueError("ARTIFACT_SCOPE_INVALID")
        serialized = canonical(body)
        if len(serialized.encode()) > 65536:
            raise ValueError("ARTIFACT_TOO_LARGE")
        ident = uuid.uuid4().hex
        digest = hashlib.sha256(serialized.encode()).hexdigest()
        with self.db:
            self.db.execute("INSERT INTO artifacts VALUES (?,?,?,?,?,?)",
                (ident, role, kind, serialized, digest, datetime.now(timezone.utc).isoformat()))
        return {"id": ident, "content_hash": digest}

    def read_artifact(self, role, ident):
        object_id(ident)
        row = self.db.execute("SELECT body,content_hash FROM artifacts WHERE id=? AND role=?", (ident, role)).fetchone()
        if row is None:
            raise ValueError("ARTIFACT_NOT_FOUND_IN_ROLE")
        if hashlib.sha256(row[0].encode()).hexdigest() != row[1]:
            raise ValueError("ARTIFACT_HASH_MISMATCH")
        return json.loads(row[0])

    def audit(self, role, reason, correlation_id=None):
        if role not in ("A1", "A2", "A3", "A4", "OPERATOR"):
            raise ValueError("AUDIT_ROLE_INVALID")
        if reason not in ("FIXTURE_COMPLETE", "REQUEST_DENIED", "STOP_LATCHED", "BACKUP_VERIFIED"):
            raise ValueError("AUDIT_REASON_INVALID")
        ident = correlation_id or uuid.uuid4().hex
        object_id(ident)
        self.db.execute("BEGIN IMMEDIATE")
        try:
            row = self.db.execute("SELECT seq, record_hash FROM audit ORDER BY seq DESC LIMIT 1").fetchone()
            seq, prev = (row[0] + 1, row[1]) if row else (1, "0" * 64)
            record = [seq, datetime.now(timezone.utc).isoformat(), ident, role, reason, "1.1", prev]
            digest = hashlib.sha256(canonical(record).encode()).hexdigest()
            self.db.execute("INSERT INTO audit VALUES (?,?,?,?,?,?,?,?)", (*record, digest))
            self.db.commit()
        except BaseException:
            self.db.rollback()
            raise
        return digest

    def verify_audit(self):
        previous, sequence = "0" * 64, 0
        for row in self.db.execute("SELECT * FROM audit ORDER BY seq"):
            if row[0] != sequence + 1 or row[6] != previous or hashlib.sha256(canonical(list(row[:7])).encode()).hexdigest() != row[7]:
                return False
            sequence, previous = row[0], row[7]
        return True

    def backup(self, destination):
        # The destination is trusted operator configuration, never a worker argument.
        destination = Path(destination)
        destination.parent.mkdir(parents=True, exist_ok=True)
        if destination.exists():
            raise ValueError("BACKUP_ALREADY_EXISTS")
        with closing(sqlite3.connect(destination)) as target:
            self.db.backup(target)
            if target.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                raise ValueError("BACKUP_INTEGRITY_FAILED")
        digest = hashlib.sha256(destination.read_bytes()).hexdigest()
        return {"sha256": digest, "bytes": destination.stat().st_size,
                "note": "Contains private artifacts; retention/access protection requires deployment setup."}


def verify_backup(path, digest):
    path = Path(path)
    if hashlib.sha256(path.read_bytes()).hexdigest() != digest:
        raise ValueError("BACKUP_HASH_MISMATCH")
    with closing(sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)) as db:
        if db.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise ValueError("BACKUP_INTEGRITY_FAILED")
        return db.execute("SELECT COUNT(*) FROM artifacts").fetchone()[0]
