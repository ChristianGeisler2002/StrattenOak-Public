"""Deterministic offline Friday decisions; no model, timer thread, or I/O adapter.

The trusted broker supplies verifier metrics and controls all ledger admissions.
The scheduler's session limits are additional to, never replacements for, the
same daily UsageLedger. A missing/modified pinned timezone file fails closed.
"""
from __future__ import annotations

from datetime import datetime, time, timedelta, timezone
from contextlib import contextmanager
from copy import deepcopy
import hashlib
import io
import json
from pathlib import Path
import sqlite3
from zoneinfo import ZoneInfo


ROLES = ("A1", "A2", "A3", "A4")
TIMEZONE = "America/New_York"
TZDATA_VERSION = "2026.5"
TZDATA_SHA256 = "d7f2206b3a45989fc9ad63d558922532fa7352280d5f87176bf1db79cb1d1fa9"
SESSION_LIMITS = {"calls": 2, "input_tokens": 3000, "output_tokens": 600, "route": "cheap", "shares_daily_ledger": True}
LEISURE = ("arcade", "nightclub", "living_room")
OFFSETS = {"A1": 0, "A2": 1, "A3": 2, "A4": 0}


class SchedulerDenied(ValueError):
    pass


def new_york_zone(zone_file=None):
    path = Path(zone_file) if zone_file is not None else Path(__file__).resolve().parent.parent / "config" / "tzdata" / "America" / "New_York"
    try:
        data = path.read_bytes()
    except OSError as exc:
        raise SchedulerDenied("TIMEZONE_DATA_UNAVAILABLE") from exc
    if len(data) > 65536 or hashlib.sha256(data).hexdigest() != TZDATA_SHA256:
        raise SchedulerDenied("TIMEZONE_DATA_INTEGRITY_FAILED")
    return ZoneInfo.from_file(io.BytesIO(data), key=TIMEZONE)


def _now(value):
    if value is None:
        value = datetime.now(timezone.utc)
    elif isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError as exc:
            raise SchedulerDenied("INVALID_TIMESTAMP") from exc
    if not isinstance(value, datetime) or value.tzinfo is None:
        raise SchedulerDenied("AWARE_TIMESTAMP_REQUIRED")
    return value.astimezone(timezone.utc)


def leisure_destination(role_id, step):
    if role_id not in OFFSETS or type(step) is not int or not 0 <= step <= 1_000_000:
        raise SchedulerDenied("INVALID_LEISURE_REQUEST")
    return LEISURE[(OFFSETS[role_id] + step) % 3]


def eligibility(role_id, metric):
    """Metrics are verifier-produced aggregate evidence, not agent assertions."""
    if role_id not in ROLES or not isinstance(metric, dict):
        raise SchedulerDenied("INVALID_METRIC_SNAPSHOT")
    if metric.get("operator_targets_approved") is not True:
        return False, "TARGETS_NOT_OPERATOR_APPROVED"
    if not isinstance(metric.get("policy_version"), str) or not metric["policy_version"]:
        return False, "POLICY_VERSION_MISSING"
    if metric.get("demo") is not False:
        return False, "SYNTHETIC_METRICS_NOT_ELIGIBLE"
    counts = metric.get("verified_counts", {})
    quality = metric.get("quality", {})
    if not isinstance(counts, dict) or not isinstance(quality, dict):
        raise SchedulerDenied("INVALID_METRIC_SCHEMA")
    if any(type(v) is not int or v < 0 or v > 1_000_000 for v in counts.values()):
        raise SchedulerDenied("INVALID_VERIFIED_COUNT")
    targets = metric.get("weekly_targets", {})
    if not isinstance(targets, dict) or any(type(v) is not int or v < 0 or v > 1_000_000 for v in targets.values()):
        raise SchedulerDenied("INVALID_WEEKLY_TARGETS")
    required_targets = {"A1": ("verified_jobs",), "A2": ("verified_funding",), "A3": ("qualified_leads", "researched_candidate_plans"), "A4": ("daily_digests",)}[role_id]
    for key in required_targets:
        if key not in targets:
            return False, "WEEKLY_TARGET_MISSING"
        if counts.get(key, 0) < targets[key]:
            return False, "WEEKLY_TARGET_NOT_MET"
    if role_id in ("A1", "A2"):
        if quality.get("all_evidence_current") is not True or quality.get("all_hard_constraints_passed") is not True or quality.get("unsupported_claims_remaining") != 0:
            return False, "EVIDENCE_OR_CLAIM_QUALITY_GATE"
    elif role_id == "A3":
        sample, useful = quality.get("reviewed_sample"), quality.get("owner_confirmed_useful")
        if type(sample) is not int or type(useful) is not int or sample < 5 or useful < 0 or useful > sample:
            return False, "PENDING_OWNER_USEFULNESS_REVIEW"
        if useful * 5 < sample * 4:
            return False, "USEFULNESS_BELOW_80_PERCENT"
        if quality.get("research_quality_complete") is not True:
            return False, "RESEARCH_QUALITY_GATE"
    else:
        if quality.get("on_time_frozen_digests") is not True or quality.get("checkpoint_summary_prepared") is not True or quality.get("material_errors_unreported") != 0:
            return False, "REPORT_COMPLETENESS_OR_ACCURACY_GATE"
    return True, "ELIGIBLE"


def freeze_supervisor_digest_metrics(metric, checkpoint_at, zone):
    """Count only immutable reports actually due inside this rolling week.

    The current Friday 18:15 digest is deliberately outside Friday15:55's
    checkpoint. Receipt fields are broker-verifier data, never model output.
    """
    result = deepcopy(metric)
    end = _now(checkpoint_at)
    local_end = end.astimezone(zone)
    start = (local_end - timedelta(days=7)).astimezone(timezone.utc)
    receipts = metric.get("digest_receipts", [])
    if not isinstance(receipts, list) or len(receipts) > 14:
        raise SchedulerDenied("INVALID_DIGEST_RECEIPTS")
    seen, valid = set(), 0
    for receipt in receipts:
        if not isinstance(receipt, dict):
            raise SchedulerDenied("INVALID_DIGEST_RECEIPT")
        result_id = receipt.get("result_id")
        if not isinstance(result_id, str) or not result_id or result_id in seen:
            continue
        seen.add(result_id)
        if receipt.get("verified") is not True or receipt.get("demo") is not False or not receipt.get("frozen_metric_revision"):
            continue
        if receipt.get("due_at") is None or receipt.get("prepared_at") is None:
            continue
        due, prepared = _now(receipt["due_at"]), _now(receipt["prepared_at"])
        if start <= due <= end and prepared <= due:
            valid += 1
    result.setdefault("verified_counts", {})["daily_digests"] = valid
    return result


class TokenTimeScheduler:
    """Broker-owned SQLite snapshots. Reopening interrupts running sessions."""
    def __init__(self, db_path, *, zone_file=None):
        self.db_path = str(db_path)
        self.zone = new_york_zone(zone_file)
        with self._db() as db:
            db.executescript("""
              CREATE TABLE IF NOT EXISTS tt_meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
              CREATE TABLE IF NOT EXISTS tt_sessions(
                role_id TEXT NOT NULL, friday TEXT NOT NULL, timezone TEXT NOT NULL,
                checkpoint_at TEXT NOT NULL, metrics_hash TEXT NOT NULL, policy_version TEXT,
                eligible INTEGER NOT NULL, reason TEXT NOT NULL, metrics_json TEXT NOT NULL,
                state TEXT NOT NULL DEFAULT 'SCHEDULED', started_at TEXT, ended_at TEXT,
                calls INTEGER NOT NULL DEFAULT 0, input_tokens INTEGER NOT NULL DEFAULT 0,
                output_tokens INTEGER NOT NULL DEFAULT 0, artifact_hash TEXT,
                PRIMARY KEY(role_id,friday,timezone));
              CREATE TABLE IF NOT EXISTS tt_call_reservations(
                ledger_id TEXT PRIMARY KEY, role_id TEXT NOT NULL, friday TEXT NOT NULL,
                input_tokens INTEGER NOT NULL, output_tokens INTEGER NOT NULL);
            """)
            db.execute("UPDATE tt_sessions SET state='INTERRUPTED', reason='PROCESS_RESTART_NO_REPLAY' WHERE state='RUNNING'")

    @contextmanager
    def _db(self):
        db = sqlite3.connect(self.db_path, timeout=10)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        try:
            with db:
                yield db
        finally:
            db.close()

    @staticmethod
    def _clock(db, instant):
        previous = db.execute("SELECT value FROM tt_meta WHERE key='high_water_utc'").fetchone()
        stamp = instant.isoformat()
        if previous and instant < _now(previous[0]):
            raise SchedulerDenied("CLOCK_ROLLBACK_REQUIRES_PREFLIGHT")
        db.execute("INSERT INTO tt_meta(key,value) VALUES('high_water_utc',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (stamp,))

    def checkpoint(self, now, metrics):
        instant = _now(now)
        local = instant.astimezone(self.zone)
        if local.weekday() != 4 or (local.hour, local.minute) != (15, 55):
            raise SchedulerDenied("CHECKPOINT_MISSED_OR_NOT_DUE")
        if not isinstance(metrics, dict) or set(metrics) != set(ROLES):
            raise SchedulerDenied("FOUR_ROLE_METRICS_REQUIRED")
        serialized = json.dumps(metrics, allow_nan=False, sort_keys=True, separators=(",", ":"))
        if len(serialized.encode()) > 65536:
            raise SchedulerDenied("METRIC_SNAPSHOT_TOO_LARGE")
        friday = local.date().isoformat()
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            self._clock(db, instant)
            for role in ROLES:
                metric = freeze_supervisor_digest_metrics(metrics[role], instant, self.zone) if role == "A4" else metrics[role]
                eligible, reason = eligibility(role, metric)
                blob = json.dumps(metric, allow_nan=False, sort_keys=True, separators=(",", ":"))
                db.execute("""INSERT OR IGNORE INTO tt_sessions(role_id,friday,timezone,checkpoint_at,metrics_hash,policy_version,eligible,reason,metrics_json)
                              VALUES(?,?,?,?,?,?,?,?,?)""", (role, friday, TIMEZONE, instant.isoformat(), hashlib.sha256(blob.encode()).hexdigest(), metric.get("policy_version"), int(eligible), reason, blob))
            return {row["role_id"]: dict(row) for row in db.execute("SELECT role_id,eligible,reason,metrics_hash,state FROM tt_sessions WHERE friday=? AND timezone=?", (friday, TIMEZONE))}

    def admit(self, role_id, now=None):
        if role_id not in ROLES:
            raise SchedulerDenied("UNKNOWN_ROLE")
        instant = _now(now)
        local = instant.astimezone(self.zone)
        if local.weekday() != 4:
            raise SchedulerDenied("NOT_FRIDAY")
        friday = local.date().isoformat()
        index = ROLES.index(role_id)
        hour, minute = 16 + index // 2, 30 * (index % 2)
        starts = datetime.combine(local.date(), time(hour, minute), self.zone)
        ends = starts + timedelta(minutes=30)
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            self._clock(db, instant)
            row = db.execute("SELECT * FROM tt_sessions WHERE role_id=? AND friday=? AND timezone=?", (role_id, friday, TIMEZONE)).fetchone()
            if row is None:
                raise SchedulerDenied("NO_FROZEN_ELIGIBILITY")
            if row["eligible"] != 1:
                raise SchedulerDenied(row["reason"])
            if row["state"] != "SCHEDULED":
                raise SchedulerDenied("SESSION_ALREADY_CONSUMED")
            if local < starts:
                raise SchedulerDenied("WINDOW_NOT_STARTED")
            # A missed scheduled start is not replayed after sleep/restart.
            if local >= starts + timedelta(minutes=1):
                db.execute("UPDATE tt_sessions SET state='MISSED',reason='MISSED_START_NO_CATCHUP' WHERE role_id=? AND friday=? AND timezone=?", (role_id, friday, TIMEZONE))
                return {"role_id": role_id, "state": "MISSED", "reason": "MISSED_START_NO_CATCHUP", "calls_allowed": 0}
            db.execute("UPDATE tt_sessions SET state='RUNNING',started_at=?,ended_at=? WHERE role_id=? AND friday=? AND timezone=?", (instant.isoformat(), ends.astimezone(timezone.utc).isoformat(), role_id, friday, TIMEZONE))
            return {"role_id": role_id, "friday": friday, "timezone": TIMEZONE, "state": "RUNNING",
                    "ends_at": ends.astimezone(timezone.utc).isoformat(), **SESSION_LIMITS}

    def reserve_call(self, role_id, friday, input_tokens, max_output_tokens, *, route="cheap", now=None, ledger_reservation_id=None):
        """Reserve session tokens AFTER the broker's daily-ledger reservation.

        ledger_reservation_id is an opaque correlation reference, not proof of
        payment admission. The trusted broker must validate/settle that ledger.
        These session reservations never release unspent tokens after uncertainty.
        """
        if role_id not in ROLES or route != "cheap" or not isinstance(ledger_reservation_id, str) or not ledger_reservation_id:
            raise SchedulerDenied("DAILY_LEDGER_RESERVATION_REQUIRED")
        if any(type(v) is not int or v < 0 for v in (input_tokens, max_output_tokens)):
            raise SchedulerDenied("INVALID_TOKEN_REQUEST")
        instant = _now(now)
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            self._clock(db, instant)
            row = db.execute("SELECT * FROM tt_sessions WHERE role_id=? AND friday=? AND timezone=?", (role_id, friday, TIMEZONE)).fetchone()
            if row is None or row["state"] != "RUNNING" or instant >= _now(row["ended_at"]):
                raise SchedulerDenied("SESSION_NOT_ACTIVE")
            if row["calls"] >= 2 or row["input_tokens"] + input_tokens > 3000 or row["output_tokens"] + max_output_tokens > 600:
                raise SchedulerDenied("SESSION_BUDGET_EXHAUSTED")
            if db.execute("SELECT 1 FROM tt_call_reservations WHERE ledger_id=?", (ledger_reservation_id,)).fetchone():
                raise SchedulerDenied("DAILY_RESERVATION_ALREADY_USED")
            db.execute("INSERT INTO tt_call_reservations VALUES(?,?,?,?,?)", (ledger_reservation_id, role_id, friday, input_tokens, max_output_tokens))
            db.execute("UPDATE tt_sessions SET calls=calls+1,input_tokens=input_tokens+?,output_tokens=output_tokens+? WHERE role_id=? AND friday=? AND timezone=?", (input_tokens, max_output_tokens, role_id, friday, TIMEZONE))
            return {"calls": row["calls"] + 1, "input_tokens": row["input_tokens"] + input_tokens, "output_tokens": row["output_tokens"] + max_output_tokens, "ledger_reservation_id": ledger_reservation_id}

    def finish(self, role_id, friday, text, *, now=None):
        if role_id not in ROLES or not isinstance(text, str) or len(text.encode()) > 12000:
            raise SchedulerDenied("INVALID_CREATIVE_ARTIFACT")
        paragraphs = [p.strip() for p in text.strip().split("\n\n") if p.strip()]
        if len(paragraphs) != 2:
            raise SchedulerDenied("EXACTLY_TWO_PARAGRAPHS_REQUIRED")
        instant = _now(now)
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            self._clock(db, instant)
            row = db.execute("SELECT * FROM tt_sessions WHERE role_id=? AND friday=? AND timezone=?", (role_id, friday, TIMEZONE)).fetchone()
            if row is None or row["state"] != "RUNNING" or instant >= _now(row["ended_at"]):
                raise SchedulerDenied("SESSION_NOT_ACTIVE")
            digest = hashlib.sha256(text.encode()).hexdigest()
            db.execute("UPDATE tt_sessions SET state='COMPLETED',artifact_hash=? WHERE role_id=? AND friday=? AND timezone=?", (digest, role_id, friday, TIMEZONE))
            return {"state": "COMPLETED", "artifact_hash": digest, "delivery": "LOCAL_ONLY_REQUIRES_SEPARATE_OUTBOX_PERMISSION"}

    def status(self):
        with self._db() as db:
            return [dict(row) for row in db.execute("SELECT role_id,friday,timezone,eligible,reason,state,calls,input_tokens,output_tokens,artifact_hash FROM tt_sessions ORDER BY friday,role_id")]
