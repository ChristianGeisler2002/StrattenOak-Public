"""Exact-action approvals and a durable *offline fixture* outbox.

This module has no HTTP, Telegram, shell, plugin or production action adapter.
The broker owns this database and API; untrusted workers must not import it.
Numeric sender IDs here are fixture assertions, not service authentication.
"""

from __future__ import annotations

from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import json
from pathlib import Path
import re
import secrets
import sqlite3
from urllib.parse import urlsplit, urlunsplit
import uuid


ROLES = frozenset({"A1", "A2", "A3", "A4"})
OPERATIONS = frozenset({
    "application.submit", "lead.contact", "plan.validate", "artifact.upload",
    "account.update",
})
MAX_ARTIFACT_BYTES = 1_048_576
MAX_OUTBOX_ITEMS = 1_000
_IDENTIFIER = re.compile(r"[A-Za-z0-9_.:-]{1,128}\Z")
_HOST = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+invalid\Z")
UTC = timezone.utc


class ApprovalDenied(ValueError):
    """A request could not satisfy a deterministic approval rule."""


def _identifier(value: object, label: str) -> str:
    if not isinstance(value, str) or not _IDENTIFIER.fullmatch(value):
        raise ApprovalDenied(f"INVALID_{label}")
    return value


def _numeric_id(value: object, label: str) -> int:
    if type(value) is not int or value <= 0 or value > 9_223_372_036_854_775_807:
        raise ApprovalDenied(f"INVALID_{label}")
    return value


def _utc(value: datetime | str | None) -> datetime:
    if value is None:
        return datetime.now(UTC)
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError as exc:
            raise ApprovalDenied("INVALID_TIMESTAMP") from exc
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ApprovalDenied("TIMESTAMP_REQUIRES_TIMEZONE")
    return value.astimezone(UTC)


def _stamp(value: datetime) -> str:
    return value.astimezone(UTC).isoformat(timespec="microseconds")


def canonical_artifact_hash(artifact: dict) -> str:
    """Bind the complete fields/attachments descriptor; never serialize code."""
    if type(artifact) is not dict:
        raise ApprovalDenied("ARTIFACT_REQUIRES_OBJECT")
    def validate(value, depth=0):
        if depth > 32:
            raise ApprovalDenied("ARTIFACT_NESTING_LIMIT")
        if type(value) is dict:
            if any(type(key) is not str for key in value):
                raise ApprovalDenied("ARTIFACT_KEYS_REQUIRE_STRINGS")
            for child in value.values():
                validate(child, depth + 1)
        elif type(value) is list:
            for child in value:
                validate(child, depth + 1)
        elif value is not None and type(value) not in (str, bool, int, float):
            raise ApprovalDenied("INVALID_ARTIFACT_VALUE")
    validate(artifact)
    try:
        wire = json.dumps(artifact, sort_keys=True, ensure_ascii=False,
                          separators=(",", ":"), allow_nan=False).encode("utf-8")
    except (ValueError, TypeError, RecursionError, UnicodeError) as exc:
        raise ApprovalDenied("INVALID_ARTIFACT") from exc
    if len(wire) > MAX_ARTIFACT_BYTES:
        raise ApprovalDenied("ARTIFACT_TOO_LARGE")
    return hashlib.sha256(wire).hexdigest()


def normalize_fixture_destination(destination: str) -> str:
    """Fixture execution is restricted to syntactically safe .invalid HTTPS URLs."""
    if not isinstance(destination, str) or not 1 <= len(destination) <= 2048:
        raise ApprovalDenied("INVALID_DESTINATION")
    if any(ord(c) < 33 or ord(c) > 126 for c in destination) or "\\" in destination or "%" in destination:
        raise ApprovalDenied("INVALID_DESTINATION")
    try:
        parsed = urlsplit(destination)
        host = parsed.hostname or ""
        port = parsed.port
    except ValueError as exc:
        raise ApprovalDenied("INVALID_DESTINATION") from exc
    if (parsed.scheme != "https" or parsed.username is not None or parsed.password is not None
            or parsed.fragment or port not in (None, 443) or not _HOST.fullmatch(host)):
        raise ApprovalDenied("FIXTURE_DESTINATION_REQUIRED")
    return urlunsplit(("https", host, parsed.path or "/", parsed.query, ""))


class FixtureEndpoint:
    """Finite simulation; never opens a socket or interprets artifact contents."""

    def __init__(self, outcome: str = "success"):
        if outcome not in {"success", "failure", "timeout", "interrupt"}:
            raise ApprovalDenied("INVALID_FIXTURE_OUTCOME")
        self.outcome = outcome
        self.invocations = 0

    def _dispatch(self, execution_id: str) -> dict:
        self.invocations += 1
        if self.outcome == "timeout":
            raise TimeoutError("fixture dispatch outcome unknown")
        if self.outcome == "interrupt":
            raise KeyboardInterrupt("fixture interrupted after dispatch")
        return {"kind": "FIXTURE_RECEIPT", "execution_id": execution_id,
                "confirmed": self.outcome == "success"}


class ApprovalStore:
    """A trusted in-process fixture service; restart always pauses admission.

    Use one service instance per broker. Opening an existing store is a restart
    boundary, pauses admission and converts interrupted attempts to UNKNOWN.
    Caller-supplied paths must come from the trusted volume/storage broker.
    """

    def __init__(self, db_path: str | Path, *, operator_user_id: int = 1,
                 operator_chat_id: int = 1, policy_version: str = "1.1"):
        self.db_path = str(db_path)
        self.operator_user_id = _numeric_id(operator_user_id, "USER_ID")
        self.operator_chat_id = _numeric_id(operator_chat_id, "CHAT_ID")
        self.policy_version = _identifier(policy_version, "POLICY_VERSION")
        if self.db_path == ":memory:" or not Path(self.db_path).parent.is_dir():
            raise ApprovalDenied("PERSISTENT_EXISTING_PROJECT_DIRECTORY_REQUIRED")
        with closing(self._connect()) as conn:
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS approval_meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS approval_records(
                    id TEXT PRIMARY KEY, role_id TEXT NOT NULL, request_id TEXT UNIQUE NOT NULL,
                    destination TEXT NOT NULL, operation TEXT NOT NULL, artifact_hash TEXT NOT NULL,
                    policy_version TEXT NOT NULL, profile_version TEXT NOT NULL,
                    operator_user_id INTEGER NOT NULL, operator_chat_id INTEGER NOT NULL,
                    nonce_hash TEXT NOT NULL, created_at TEXT NOT NULL, expires_at TEXT NOT NULL,
                    state TEXT NOT NULL, execution_id TEXT UNIQUE, receipt_json TEXT,
                    reason_code TEXT, claimed_at TEXT);
                CREATE TABLE IF NOT EXISTS approval_outbox(
                    event_id TEXT PRIMARY KEY, dedup_key TEXT UNIQUE NOT NULL, kind TEXT NOT NULL,
                    payload_json TEXT NOT NULL, state TEXT NOT NULL, created_at TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS approval_updates(
                    update_id TEXT PRIMARY KEY, callback_id TEXT UNIQUE NOT NULL,
                    approval_id TEXT NOT NULL REFERENCES approval_records(id));
            """)
        with self._transaction() as conn:
            identity = json.dumps([self.operator_user_id, self.operator_chat_id])
            saved_identity = self._meta(conn, "operator_identity")
            if saved_identity and saved_identity != identity:
                raise ApprovalDenied("OPERATOR_IDENTITY_CHANGE_REQUIRES_MIGRATION")
            self._set_meta(conn, "operator_identity", identity)
            self._set_meta(conn, "paused", "1")
            if self._meta(conn, "emergency") is None:
                self._set_meta(conn, "emergency", "0")
            conn.execute("UPDATE approval_records SET state='UNKNOWN', reason_code='RESTART_DURING_DISPATCH' WHERE state='EXECUTING'")
            conn.execute("UPDATE approval_outbox SET state='UNKNOWN' WHERE state='SENDING'")

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=10, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA synchronous=FULL")
        return conn

    @contextmanager
    def _transaction(self):
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()

    @staticmethod
    def _meta(conn, key):
        row = conn.execute("SELECT value FROM approval_meta WHERE key=?", (key,)).fetchone()
        return None if row is None else row["value"]

    @staticmethod
    def _set_meta(conn, key, value):
        conn.execute("INSERT INTO approval_meta VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))

    def _admit(self, conn):
        if self._meta(conn, "paused") != "0" or self._meta(conn, "emergency") != "0":
            raise ApprovalDenied("ADMISSION_PAUSED")

    def _clock(self, conn, now):
        previous = self._meta(conn, "clock_highwater")
        stamp = _stamp(now)
        if previous is not None and stamp < previous:
            raise ApprovalDenied("CLOCK_REGRESSION")
        self._set_meta(conn, "clock_highwater", stamp)

    @staticmethod
    def _row(conn, approval_id):
        row = conn.execute("SELECT * FROM approval_records WHERE id=?", (_identifier(approval_id, "APPROVAL_ID"),)).fetchone()
        if row is None:
            raise ApprovalDenied("APPROVAL_NOT_FOUND")
        return row

    @staticmethod
    def _public(row):
        return {key: row[key] for key in ("id", "role_id", "request_id", "destination", "operation",
                                         "artifact_hash", "policy_version", "profile_version", "created_at",
                                         "expires_at", "state", "execution_id", "reason_code")}

    def _event(self, conn, approval_id, role_id, state, now):
        pending = conn.execute("SELECT COUNT(*) FROM approval_outbox WHERE state IN ('PENDING','SENDING','UNKNOWN')").fetchone()[0]
        # Each dispatched action reserves one terminal receipt slot. Routine
        # events cannot consume it and strand a receipt after an action starts.
        reserved_receipts = conn.execute("SELECT COUNT(*) FROM approval_records WHERE state='EXECUTING'").fetchone()[0]
        if pending + reserved_receipts >= MAX_OUTBOX_ITEMS:
            raise ApprovalDenied("OUTBOX_FULL")
        payload = json.dumps({"approval_id": approval_id, "role_id": role_id, "state": state}, sort_keys=True)
        conn.execute("INSERT INTO approval_outbox VALUES(?,?,?,?,?,?)",
                     (uuid.uuid4().hex, f"{approval_id}:{state}", "APPROVAL_STATUS", payload, "PENDING", _stamp(now)))

    def create(self, role_id: str, request_id: str, destination: str, operation: str,
               artifact: dict, *, now=None, deadline=None, ttl_seconds=86400,
               profile_version="fixture-profile-v1") -> dict:
        if type(role_id) is not str or type(operation) is not str or role_id not in ROLES or operation not in OPERATIONS:
            raise ApprovalDenied("ROLE_OR_OPERATION_DENIED")
        _identifier(request_id, "REQUEST_ID")
        _identifier(profile_version, "PROFILE_VERSION")
        if type(ttl_seconds) is not int or not 0 < ttl_seconds <= 86400:
            raise ApprovalDenied("INVALID_APPROVAL_TTL")
        now = _utc(now)
        expires = now + timedelta(seconds=ttl_seconds)
        if deadline is not None:
            expires = min(expires, _utc(deadline))
        if expires <= now:
            raise ApprovalDenied("DEADLINE_PASSED")
        destination = normalize_fixture_destination(destination)
        digest = canonical_artifact_hash(artifact)
        token, approval_id = secrets.token_urlsafe(24), uuid.uuid4().hex
        token_hash = hashlib.sha256(token.encode("ascii")).hexdigest()
        with self._transaction() as conn:
            self._admit(conn)
            self._clock(conn, now)
            try:
                conn.execute("""INSERT INTO approval_records
                    (id,role_id,request_id,destination,operation,artifact_hash,policy_version,profile_version,
                    operator_user_id,operator_chat_id,nonce_hash,created_at,expires_at,state)
                    VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,'PENDING')""",
                    (approval_id,role_id,request_id,destination,operation,digest,self.policy_version,profile_version,
                     self.operator_user_id,self.operator_chat_id,token_hash,_stamp(now),_stamp(expires)))
            except sqlite3.IntegrityError as exc:
                raise ApprovalDenied("DUPLICATE_REQUEST") from exc
            self._event(conn, approval_id, role_id, "PENDING", now)
            result = self._public(self._row(conn, approval_id))
        result["token"] = token
        return result

    def grant(self, approval_id, token, *, user_id, chat_id, now=None,
              edited=False, forwarded=False, private_chat=True,
              update_id=None, callback_id=None) -> dict:
        return self._decision(approval_id, token, "APPROVED", user_id=user_id, chat_id=chat_id,
                              now=now, edited=edited, forwarded=forwarded, private_chat=private_chat,
                              update_id=update_id, callback_id=callback_id)

    def reject(self, approval_id, token, *, user_id, chat_id, now=None) -> dict:
        return self._decision(approval_id, token, "REJECTED", user_id=user_id, chat_id=chat_id, now=now)

    def _decision(self, approval_id, token, decision, *, user_id, chat_id, now=None,
                  edited=False, forwarded=False, private_chat=True, update_id=None, callback_id=None):
        if (type(edited) is not bool or type(forwarded) is not bool or edited or forwarded
                or private_chat is not True):
            raise ApprovalDenied("UNTRUSTED_APPROVAL_MESSAGE")
        if (_numeric_id(user_id, "USER_ID") != self.operator_user_id
                or _numeric_id(chat_id, "CHAT_ID") != self.operator_chat_id):
            raise ApprovalDenied("UNAUTHORIZED_OPERATOR")
        if not isinstance(token, str) or not 1 <= len(token) <= 128:
            raise ApprovalDenied("INVALID_NONCE")
        if (update_id is None) != (callback_id is None):
            raise ApprovalDenied("INCOMPLETE_UPDATE_BINDING")
        if update_id is not None:
            update_id = _identifier(update_id, "UPDATE_ID")
            callback_id = _identifier(callback_id, "CALLBACK_ID")
        now = _utc(now)
        expired = False
        with self._transaction() as conn:
            self._admit(conn)
            self._clock(conn, now)
            row = self._row(conn, approval_id)
            if row["state"] != "PENDING":
                raise ApprovalDenied("APPROVAL_NOT_PENDING")
            if not hmac.compare_digest(hashlib.sha256(token.encode("utf-8")).hexdigest(), row["nonce_hash"]):
                raise ApprovalDenied("INVALID_NONCE")
            if _stamp(now) < row["created_at"]:
                raise ApprovalDenied("CLOCK_REGRESSION")
            if _stamp(now) >= row["expires_at"]:
                decision, expired = "EXPIRED", True
            if update_id is not None:
                try:
                    conn.execute("INSERT INTO approval_updates VALUES(?,?,?)", (update_id, callback_id, approval_id))
                except sqlite3.IntegrityError as exc:
                    raise ApprovalDenied("REPLAYED_UPDATE") from exc
            conn.execute("UPDATE approval_records SET state=?, nonce_hash='' WHERE id=?", (decision, approval_id))
            self._event(conn, approval_id, row["role_id"], decision, now)
            result = self._public(self._row(conn, approval_id))
        if expired:
            raise ApprovalDenied("APPROVAL_EXPIRED")
        return result

    def execute_fixture(self, approval_id, artifact, destination, operation, endpoint,
                        *, role_id, policy_version=None, profile_version="fixture-profile-v1", now=None) -> dict:
        if type(endpoint) is not FixtureEndpoint:
            raise ApprovalDenied("EXACT_FIXTURE_ENDPOINT_REQUIRED")
        digest = canonical_artifact_hash(artifact)
        destination = normalize_fixture_destination(destination)
        now = _utc(now)
        mismatch = None
        with self._transaction() as conn:
            self._admit(conn)
            self._clock(conn, now)
            row = self._row(conn, approval_id)
            if row["state"] != "APPROVED":
                raise ApprovalDenied("APPROVAL_NOT_EXECUTABLE")
            if _stamp(now) >= row["expires_at"]:
                mismatch = "APPROVAL_EXPIRED"
            elif (row["artifact_hash"] != digest or row["destination"] != destination
                    or row["operation"] != operation or row["role_id"] != role_id
                    or row["policy_version"] != self.policy_version
                    or (policy_version is not None and policy_version != self.policy_version)
                    or row["profile_version"] != profile_version):
                mismatch = "APPROVAL_SCOPE_CHANGED"
            if mismatch:
                conn.execute("UPDATE approval_records SET state='INVALIDATED', reason_code=? WHERE id=?", (mismatch, approval_id))
                self._event(conn, approval_id, row["role_id"], "INVALIDATED", now)
            else:
                execution_id = uuid.uuid4().hex
                conn.execute("UPDATE approval_records SET state='EXECUTING', execution_id=?, claimed_at=? WHERE id=?",
                             (execution_id, _stamp(now), approval_id))
                self._event(conn, approval_id, row["role_id"], "EXECUTING", now)
        if mismatch:
            raise ApprovalDenied(mismatch)
        try:
            receipt = endpoint._dispatch(execution_id)
            state = "SUCCEEDED" if receipt.get("confirmed") is True else "FAILED"
            self._finish(approval_id, state, receipt, now)
        except Exception:
            self._finish(approval_id, "UNKNOWN", None, now)
        except BaseException:
            self._finish(approval_id, "UNKNOWN", None, now)
            raise
        return self.get(approval_id)

    def _finish(self, approval_id, state, receipt, now):
        with self._transaction() as conn:
            row = self._row(conn, approval_id)
            if row["state"] != "EXECUTING":
                return  # A stop/recovery already froze the outcome; never overwrite it.
            conn.execute("UPDATE approval_records SET state=?, receipt_json=?, reason_code=? WHERE id=?",
                         (state, None if receipt is None else json.dumps(receipt, sort_keys=True),
                          "FIXTURE_OUTCOME_UNKNOWN" if state == "UNKNOWN" else None, approval_id))
            self._event(conn, approval_id, row["role_id"], state, now)

    def get(self, approval_id):
        with closing(self._connect()) as conn:
            return self._public(self._row(conn, approval_id))

    def status(self):
        with closing(self._connect()) as conn:
            return {"paused": self._meta(conn, "paused") != "0",
                    "emergency_latched": self._meta(conn, "emergency") != "0",
                    "unknown_actions": conn.execute("SELECT COUNT(*) FROM approval_records WHERE state='UNKNOWN'").fetchone()[0],
                    "mode": "OFFLINE_FIXTURE_ONLY"}

    def stop(self):
        """Latch admission and revoke outstanding authority; does not kill host apps."""
        with self._transaction() as conn:
            self._set_meta(conn, "paused", "1")
            self._set_meta(conn, "emergency", "1")
            conn.execute("UPDATE approval_records SET state='REVOKED', nonce_hash='', reason_code='EMERGENCY_STOP' WHERE state IN ('PENDING','APPROVED')")
            conn.execute("UPDATE approval_records SET state='UNKNOWN', reason_code='STOP_DURING_DISPATCH' WHERE state='EXECUTING'")
            conn.execute("UPDATE approval_outbox SET state='UNKNOWN' WHERE state='SENDING'")
        return self.status()

    def resume_fixture(self, *, preflight_passed=False, clear_emergency=False):
        """Trusted local fixture operator only; never enables any live capability."""
        if preflight_passed is not True:
            raise ApprovalDenied("FRESH_PREFLIGHT_REQUIRED")
        with self._transaction() as conn:
            if self._meta(conn, "emergency") != "0" and clear_emergency is not True:
                raise ApprovalDenied("LOCAL_EMERGENCY_CLEAR_REQUIRED")
            if conn.execute("SELECT 1 FROM approval_records WHERE state='UNKNOWN' LIMIT 1").fetchone():
                raise ApprovalDenied("UNRESOLVED_UNKNOWN_ACTION")
            if clear_emergency is True:
                self._set_meta(conn, "emergency", "0")
            self._set_meta(conn, "paused", "0")
        return self.status()

    def reconcile_fixture(self, approval_id, *, user_id, chat_id, confirmed, receipt_id):
        if (_numeric_id(user_id, "USER_ID") != self.operator_user_id
                or _numeric_id(chat_id, "CHAT_ID") != self.operator_chat_id):
            raise ApprovalDenied("UNAUTHORIZED_OPERATOR")
        if type(confirmed) is not bool:
            raise ApprovalDenied("EXPLICIT_CONFIRMATION_REQUIRED")
        receipt_id = _identifier(receipt_id, "RECEIPT_ID")
        with self._transaction() as conn:
            row = self._row(conn, approval_id)
            if row["state"] != "UNKNOWN":
                raise ApprovalDenied("RECONCILIATION_REQUIRES_UNKNOWN")
            state = "SUCCEEDED" if confirmed else "FAILED"
            receipt = json.dumps({"kind": "FIXTURE_OPERATOR_RECEIPT", "receipt_id": receipt_id,
                                  "confirmed": confirmed}, sort_keys=True)
            conn.execute("UPDATE approval_records SET state=?, receipt_json=?, reason_code='OPERATOR_FIXTURE_RECONCILIATION' WHERE id=?",
                         (state, receipt, approval_id))
        return self.get(approval_id)

    def outbox(self):
        with closing(self._connect()) as conn:
            return [{"event_id": row["event_id"], "kind": row["kind"], "state": row["state"],
                     "payload": json.loads(row["payload_json"])}
                    for row in conn.execute("SELECT * FROM approval_outbox ORDER BY rowid")]

    def deliver_fixture(self, event_id, *, outcome="success"):
        """Simulate an owner-only delivery. UNKNOWN is never automatically retried."""
        if outcome not in {"success", "timeout"}:
            raise ApprovalDenied("INVALID_FIXTURE_OUTCOME")
        with self._transaction() as conn:
            row = conn.execute("SELECT state FROM approval_outbox WHERE event_id=?", (_identifier(event_id, "EVENT_ID"),)).fetchone()
            if row is None or row["state"] != "PENDING":
                raise ApprovalDenied("OUTBOX_NOT_DELIVERABLE")
            conn.execute("UPDATE approval_outbox SET state='SENDING' WHERE event_id=?", (event_id,))
        state = "DELIVERED" if outcome == "success" else "UNKNOWN"
        with self._transaction() as conn:
            conn.execute("UPDATE approval_outbox SET state=? WHERE event_id=? AND state='SENDING'", (state, event_id))
        return state
