"""Coordinated SQLite snapshots for a paused, finite offline fixture broker.

Trusted operator utility only. A Python admission lock plus caller assertions is
not an OS process barrier, authenticated service or race-proof file sandbox.
No worker API exposes paths or any operation from this module.
"""

from __future__ import annotations

from contextlib import closing
from datetime import datetime, timezone
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import threading


REQUIRED_DATABASES = ("artifacts.sqlite3", "actions.sqlite3", "usage.sqlite3")
OPTIONAL_DATABASE = "scheduler.sqlite3"
MANIFEST_NAME = "snapshot_manifest.json"
MAX_SNAPSHOT_BYTES = 10 * 1024**3
TABLES = {
    "artifacts.sqlite3": {"artifacts", "audit"},
    "actions.sqlite3": {"approval_meta", "approval_records", "approval_outbox", "approval_updates"},
    "usage.sqlite3": {"ledger_metadata", "usage_reservations"},
    "scheduler.sqlite3": {"tt_meta", "tt_sessions", "tt_call_reservations"},
}
OFFLINE_FLAGS = {"mode": "OFFLINE_FIXTURE_ONLY", "live_enabled": False,
                 "external_actions_enabled": False, "telegram_enabled": False}
_DIGEST = re.compile(r"[0-9a-f]{64}\Z")
_DB_NAME = re.compile(r".*\.(?:db|sqlite|sqlite3)(?:-(?:wal|shm|journal))?\Z", re.IGNORECASE)


class BackupDenied(ValueError):
    """A fixed-scope fixture backup or restore failed closed."""


class FixtureAdmissionLock:
    """Caller-held proof of fixture quiescence, not a runtime isolation claim.

    The caller must close admission and finish every task before entering. All
    fixture operations participating in a concurrent test must share this same
    lock. Production requires a separately verified cross-process barrier.
    """

    def __init__(self, *, admission_closed, no_running_tasks):
        if admission_closed is not True or no_running_tasks is not True:
            raise BackupDenied("CLOSED_ADMISSION_AND_QUIESCENT_FIXTURES_REQUIRED")
        self._lock = threading.RLock()
        self._owner = None
        self._depth = 0

    def __enter__(self):
        self._lock.acquire()
        self._owner = threading.get_ident()
        self._depth += 1
        return self

    def __exit__(self, *exc):
        self._depth -= 1
        if not self._depth:
            self._owner = None
        self._lock.release()

    def assert_held(self):
        if self._owner != threading.get_ident() or self._depth < 1:
            raise BackupDenied("CALLER_HELD_FIXTURE_ADMISSION_LOCK_REQUIRED")


def _barrier(value):
    if type(value) is not FixtureAdmissionLock:
        raise BackupDenied("CALLER_HELD_FIXTURE_ADMISSION_LOCK_REQUIRED")
    value.assert_held()


def _absolute_path(value) -> Path:
    if not isinstance(value, (str, Path)) or not str(value) or str(value).startswith(("\\\\", "//")):
        raise BackupDenied("LOCAL_OPERATOR_PROJECT_PATH_REQUIRED")
    path = Path(value)
    if ".." in path.parts:
        raise BackupDenied("PARENT_TRAVERSAL_DENIED")
    return path.absolute()


def _no_link(path: Path, *, directory=False):
    try:
        info = path.lstat()
    except OSError as exc:
        raise BackupDenied("PROJECT_ENTRY_UNAVAILABLE") from exc
    if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
        raise BackupDenied("LINK_OR_REPARSE_POINT_DENIED")
    if directory:
        if not stat.S_ISDIR(info.st_mode):
            raise BackupDenied("PROJECT_DIRECTORY_REQUIRED")
    elif not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise BackupDenied("REGULAR_SINGLE_LINK_FILE_REQUIRED")
    return info


def _directory(value, *, create=False, empty=False) -> Path:
    path = _absolute_path(value)
    # Check existing components without first resolving a link to an outside root.
    for component in reversed((path, *path.parents)):
        try:
            component.lstat()
        except FileNotFoundError:
            if component != path or not create:
                raise BackupDenied("EXISTING_PROJECT_PARENT_REQUIRED")
            component.mkdir()
        _no_link(component, directory=True)
    if empty and any(path.iterdir()):
        raise BackupDenied("EMPTY_SACRIFICIAL_DESTINATION_REQUIRED")
    return path


def _sha256(path: Path) -> str:
    _no_link(path)
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while block := stream.read(1024 * 1024):
            digest.update(block)
    return digest.hexdigest()


def _readonly(path: Path):
    # No immutable=1 for source databases: supported SQLite backup reads WAL too.
    conn = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=10)
    conn.execute("PRAGMA trusted_schema=OFF")
    conn.execute("PRAGMA query_only=ON")
    return conn


def _verify_database(connection, name):
    if connection.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
        raise BackupDenied("SQLITE_INTEGRITY_FAILED")
    rows = connection.execute("SELECT type,name FROM sqlite_master WHERE type IN ('table','view','trigger') AND name NOT LIKE 'sqlite_%'").fetchall()
    if any(kind != "table" for kind, _ in rows) or {table for _, table in rows} != TABLES[name]:
        raise BackupDenied("UNREVIEWED_DATABASE_SCHEMA")
    if name == "actions.sqlite3":
        paused = connection.execute("SELECT value FROM approval_meta WHERE key='paused'").fetchone()
        if paused is None or paused[0] != "1":
            raise BackupDenied("APPROVAL_ADMISSION_MUST_BE_CLOSED")
        if connection.execute("SELECT COUNT(*) FROM approval_records WHERE state='EXECUTING'").fetchone()[0]:
            raise BackupDenied("DISPATCH_STILL_EXECUTING")
        if connection.execute("SELECT COUNT(*) FROM approval_outbox WHERE state='SENDING'").fetchone()[0]:
            raise BackupDenied("OUTBOX_DELIVERY_STILL_EXECUTING")
    if name == "scheduler.sqlite3" and connection.execute("SELECT COUNT(*) FROM tt_sessions WHERE state='RUNNING'").fetchone()[0]:
        raise BackupDenied("TOKEN_TIME_STILL_RUNNING")


def _sources(root: Path):
    names = list(REQUIRED_DATABASES)
    if (root / OPTIONAL_DATABASE).exists() or (root / OPTIONAL_DATABASE).is_symlink():
        names.append(OPTIONAL_DATABASE)
    allowed = set(names)
    allowed_sidecars = {name + suffix for name in names for suffix in ("-wal", "-shm", "-journal")}
    for entry in root.iterdir():
        if _DB_NAME.fullmatch(entry.name) and entry.name not in allowed | allowed_sidecars:
            raise BackupDenied("UNEXPECTED_DATABASE_FILE")
        if entry.name in allowed_sidecars:
            _no_link(entry)
    total = 0
    for name in names:
        info = _no_link(root / name)
        total += info.st_size
        if total > MAX_SNAPSHOT_BYTES:
            raise BackupDenied("SNAPSHOT_STORAGE_LIMIT")
    return names


def _sqlite_copy(source: Path, destination: Path, name: str, *, max_bytes=MAX_SNAPSHOT_BYTES):
    with closing(_readonly(source)) as original:
        _verify_database(original, name)
        # WAL content can exceed the main-file stat size; enforce the remaining
        # logical snapshot budget before copying any of those pages.
        logical_bytes = original.execute("PRAGMA page_count").fetchone()[0] * original.execute("PRAGMA page_size").fetchone()[0]
        if not 0 < logical_bytes <= max_bytes:
            raise BackupDenied("SNAPSHOT_STORAGE_LIMIT")
        # Reserve the fixed target atomically; never replace an existing file.
        descriptor = os.open(destination, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        os.close(descriptor)
        _no_link(destination)
        with closing(sqlite3.connect(destination.as_uri() + "?mode=rw", uri=True, timeout=10)) as target:
            target.execute("PRAGMA synchronous=FULL")
            original.backup(target)
            # A complete snapshot has no dependency on an uncopied WAL sidecar.
            target.execute("PRAGMA journal_mode=DELETE")
            target.execute("PRAGMA trusted_schema=OFF")
            _verify_database(target, name)


def snapshot_fixture(state_root, snapshot_root, *, barrier: FixtureAdmissionLock) -> dict:
    """Snapshot every fixed broker store while the caller holds admission closed."""
    _barrier(barrier)
    source = _directory(state_root)
    names = _sources(source)
    destination = _directory(snapshot_root, create=True, empty=True)
    if source == destination:
        raise BackupDenied("SOURCE_DESTINATION_MUST_DIFFER")
    records = []
    try:
        for name in names:
            _barrier(barrier)
            _sqlite_copy(source / name, destination / name, name,
                         max_bytes=MAX_SNAPSHOT_BYTES - sum(row["bytes"] for row in records))
            records.append({"name": name, "sha256": _sha256(destination / name),
                            "bytes": (destination / name).stat().st_size})
        if sum(row["bytes"] for row in records) > MAX_SNAPSHOT_BYTES:
            raise BackupDenied("SNAPSHOT_STORAGE_LIMIT")
        manifest = {"schema_version": 1, "scope": "COORDINATED_OFFLINE_FIXTURE",
                    "created_at": datetime.now(timezone.utc).isoformat(),
                    "runtime": dict(OFFLINE_FLAGS), "databases": records}
        wire = json.dumps(manifest, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
        with (destination / MANIFEST_NAME).open("xb") as stream:
            stream.write(wire)
            stream.flush()
            os.fsync(stream.fileno())
        return manifest | {"manifest_sha256": hashlib.sha256(wire).hexdigest(),
                           "actual_os_process_barrier_verified": False}
    except (sqlite3.DatabaseError, OSError) as exc:
        raise BackupDenied("SNAPSHOT_FAILED_DESTINATION_LEFT_FOR_INSPECTION") from exc


def _manifest(root: Path, expected_digest):
    if not isinstance(expected_digest, str) or not _DIGEST.fullmatch(expected_digest):
        raise BackupDenied("TRUSTED_MANIFEST_DIGEST_REQUIRED")
    manifest_path = root / MANIFEST_NAME
    if _no_link(manifest_path).st_size > 65536:
        raise BackupDenied("MANIFEST_TOO_LARGE")
    wire = manifest_path.read_bytes()
    if not hmac.compare_digest(hashlib.sha256(wire).hexdigest(), expected_digest):
        raise BackupDenied("MANIFEST_CHECKSUM_MISMATCH")
    try:
        manifest = json.loads(wire)
    except (ValueError, UnicodeError) as exc:
        raise BackupDenied("MANIFEST_INVALID") from exc
    if (type(manifest) is not dict or set(manifest) != {"schema_version", "scope", "created_at", "runtime", "databases"}
            or type(manifest["schema_version"]) is not int or manifest["schema_version"] != 1
            or manifest["scope"] != "COORDINATED_OFFLINE_FIXTURE" or manifest["runtime"] != OFFLINE_FLAGS):
        raise BackupDenied("MANIFEST_SCHEMA_INVALID")
    records = manifest["databases"]
    if type(records) is not list or not 3 <= len(records) <= 4:
        raise BackupDenied("MANIFEST_DATABASE_SET_INVALID")
    seen, total = set(), 0
    for record in records:
        if (type(record) is not dict or set(record) != {"name", "sha256", "bytes"}
                or type(record["name"]) is not str or record["name"] not in TABLES
                or record["name"] in seen or type(record["sha256"]) is not str
                or not _DIGEST.fullmatch(record["sha256"]) or type(record["bytes"]) is not int
                or not 0 < record["bytes"] <= MAX_SNAPSHOT_BYTES):
            raise BackupDenied("MANIFEST_DATABASE_ENTRY_INVALID")
        seen.add(record["name"])
        total += record["bytes"]
    if not set(REQUIRED_DATABASES) <= seen or total > MAX_SNAPSHOT_BYTES:
        raise BackupDenied("MANIFEST_DATABASE_SET_INVALID")
    if {entry.name for entry in root.iterdir()} != seen | {MANIFEST_NAME}:
        raise BackupDenied("UNEXPECTED_SNAPSHOT_ENTRY")
    return manifest


def restore_fixture(snapshot_root, restore_root, *, barrier: FixtureAdmissionLock,
                    expected_manifest_sha256: str) -> dict:
    """Verify a trusted digest, restore fixed stores, and leave admission paused."""
    _barrier(barrier)
    source = _directory(snapshot_root)
    manifest = _manifest(source, expected_manifest_sha256)
    # Validate every source first; a corrupt late file cannot yield a partial
    # apparently successful restore. No target exists or changes at this stage.
    try:
        for record in manifest["databases"]:
            path = source / record["name"]
            if _no_link(path).st_size != record["bytes"] or not hmac.compare_digest(_sha256(path), record["sha256"]):
                raise BackupDenied("DATABASE_CHECKSUM_MISMATCH")
            with closing(_readonly(path)) as db:
                _verify_database(db, record["name"])
        destination = _directory(restore_root, create=True, empty=True)
        if destination == source:
            raise BackupDenied("SOURCE_DESTINATION_MUST_DIFFER")
        for record in manifest["databases"]:
            _barrier(barrier)
            _sqlite_copy(source / record["name"], destination / record["name"], record["name"],
                         max_bytes=record["bytes"])
        with closing(sqlite3.connect(destination / "actions.sqlite3")) as actions:
            with actions:
                actions.execute("UPDATE approval_meta SET value='1' WHERE key='paused'")
            emergency = actions.execute("SELECT value FROM approval_meta WHERE key='emergency'").fetchone()
            unknown = actions.execute("SELECT COUNT(*) FROM approval_records WHERE state='UNKNOWN'").fetchone()[0]
            outbox_unknown = actions.execute("SELECT COUNT(*) FROM approval_outbox WHERE state='UNKNOWN'").fetchone()[0]
        with closing(_readonly(destination / "usage.sqlite3")) as usage:
            reservations = usage.execute("SELECT COUNT(*) FROM usage_reservations WHERE state IN ('reserved','unknown','overage')").fetchone()[0]
        with closing(_readonly(destination / "artifacts.sqlite3")) as artifacts:
            artifact_count = artifacts.execute("SELECT COUNT(*) FROM artifacts").fetchone()[0]
        return {"scope": "COORDINATED_OFFLINE_FIXTURE_RESTORE", "verified_manifest_sha256": expected_manifest_sha256,
                "databases_restored": [record["name"] for record in manifest["databases"]],
                "admission_paused": True, "emergency_latched": emergency is None or emergency[0] != "0",
                "unknown_actions": unknown, "unknown_outbox_deliveries": outbox_unknown,
                "unresolved_usage_reservations": reservations, "artifact_count": artifact_count,
                "runtime": dict(OFFLINE_FLAGS), "actual_os_process_barrier_verified": False}
    except (sqlite3.DatabaseError, OSError) as exc:
        raise BackupDenied("RESTORE_FAILED_DESTINATION_LEFT_FOR_INSPECTION") from exc
