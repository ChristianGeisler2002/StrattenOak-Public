"""Durable, fail-closed accounting for zero-cost OFFLINE fixtures.

This module has no provider client, network operation, or live-enable option.
The caller must be a trusted broker: a role_id is an accounting key, not auth.
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
import re
import sqlite3
import uuid


ROLE_TOKEN_CAPS = {
    "A1": (30_000, 5_000),
    "A2": (25_000, 4_000),
    "A3": (35_000, 6_000),
    "A4": (10_000, 2_000),
}
PROPOSED_DAILY_COST_MICROUSD = 1_000_000
PROPOSED_MONTHLY_COST_MICROUSD = 20_000_000
PROPOSED_ROLE_COST_MICROUSD = {
    "A1": 300_000, "A2": 250_000, "A3": 300_000, "A4": 100_000,
}
_MAX_INTEGER = (1 << 63) - 1
_ROUTE = re.compile(r"[a-z][a-z0-9_.:-]{0,63}\Z", re.ASCII)
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


class LedgerDenied(ValueError):
    """A rejected request with a stable, non-sensitive reason code."""

    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


def _integer(value: int, field: str) -> int:
    # bool is an int subclass; accepting True as a token/cost count is unsafe.
    if type(value) is not int or not 0 <= value <= _MAX_INTEGER:
        raise LedgerDenied(f"INVALID_{field.upper()}")
    return value


def _instant(now: datetime | None) -> tuple[datetime, int]:
    if now is None:
        now = datetime.now(timezone.utc)
    if not isinstance(now, datetime) or now.tzinfo is None or now.utcoffset() is None:
        raise LedgerDenied("TIMEZONE_AWARE_DATETIME_REQUIRED")
    instant = now.astimezone(timezone.utc)
    delta = instant - _EPOCH
    stamp = (delta.days * 86400 + delta.seconds) * 1_000_000 + delta.microseconds
    return instant, stamp


class UsageLedger:
    """SQLite reservations shared by every route and hobby for each role.

    db_path must be an operator-chosen local database file in approved storage.
    Every method opens its own connection, allowing threads/processes to share
    one database. SQLite transactions arbitrate concurrent quota admissions.
    """

    def __init__(self, db_path):
        if str(db_path) in ("", ":memory:") or str(db_path).startswith("file:"):
            raise LedgerDenied("DURABLE_DATABASE_PATH_REQUIRED")
        self.db_path = Path(db_path)
        if not self.db_path.parent.is_dir():
            raise LedgerDenied("DATABASE_PARENT_MISSING")
        connection = self._connect()
        try:
            connection.execute("PRAGMA journal_mode=WAL")
            connection.execute("BEGIN IMMEDIATE")
            version = connection.execute("PRAGMA user_version").fetchone()[0]
            if version not in (0, 1):
                raise LedgerDenied("UNSUPPORTED_LEDGER_VERSION")
            connection.execute("""
                CREATE TABLE IF NOT EXISTS ledger_metadata (
                    key TEXT PRIMARY KEY, value TEXT NOT NULL
                ) STRICT
            """)
            connection.execute("""
                CREATE TABLE IF NOT EXISTS usage_reservations (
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
                ) STRICT
            """)
            connection.execute("""
                CREATE INDEX IF NOT EXISTS usage_day_role
                ON usage_reservations(utc_day, role_id)
            """)
            # Defense for a future separately reviewed implementation; this
            # release rejects every paid reservation before inserting one.
            connection.execute("""
                CREATE UNIQUE INDEX IF NOT EXISTS one_global_paid_slot
                ON usage_reservations((1))
                WHERE max_cost_microusd > 0 AND state IN ('reserved','unknown','overage')
            """)
            connection.execute("PRAGMA user_version=1")
            connection.commit()
        except BaseException:
            connection.rollback()
            raise
        finally:
            connection.close()

    def _connect(self):
        connection = sqlite3.connect(self.db_path, timeout=10, isolation_level=None)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA synchronous=FULL")
        connection.execute("PRAGMA foreign_keys=ON")
        return connection

    @contextmanager
    def _transaction(self):
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            yield connection
            connection.commit()
        except BaseException:
            connection.rollback()
            raise
        finally:
            connection.close()

    @staticmethod
    def _watermark(connection):
        row = connection.execute(
            "SELECT value FROM ledger_metadata WHERE key='utc_high_watermark_us'"
        ).fetchone()
        return int(row[0]) if row else None

    @classmethod
    def _check_clock(cls, connection, stamp):
        previous = cls._watermark(connection)
        if previous is not None and stamp < previous:
            raise LedgerDenied("CLOCK_ROLLBACK")
        connection.execute("""
            INSERT INTO ledger_metadata(key,value) VALUES('utc_high_watermark_us',?)
            ON CONFLICT(key) DO UPDATE SET value=excluded.value
        """, (str(stamp),))

    @staticmethod
    def _row(connection, reservation_id):
        if not isinstance(reservation_id, str) or not 1 <= len(reservation_id) <= 128:
            raise LedgerDenied("INVALID_RESERVATION_ID")
        row = connection.execute(
            "SELECT * FROM usage_reservations WHERE reservation_id=?", (reservation_id,)
        ).fetchone()
        if row is None:
            raise LedgerDenied("RESERVATION_NOT_FOUND")
        return row

    @staticmethod
    def _totals(rows):
        used_input = used_output = reserved_input = reserved_output = 0
        cost_used = cost_reserved = unresolved = overages = 0
        for row in rows:
            if row["state"] == "settled":
                used_input += row["actual_input"]
                used_output += row["actual_output"]
                cost_used += row["actual_cost_microusd"]
            else:
                # Known overage remains an exposure, never silently discarded.
                reserved_input += max(row["reserved_input"], row["actual_input"] or 0)
                reserved_output += max(row["reserved_output"], row["actual_output"] or 0)
                cost_reserved += max(row["max_cost_microusd"], row["actual_cost_microusd"] or 0)
                unresolved += 1
                overages += row["state"] == "overage"
        return {
            "input_used": used_input, "output_used": used_output,
            "input_reserved": reserved_input, "output_reserved": reserved_output,
            "cost_used_microusd": cost_used, "cost_reserved_microusd": cost_reserved,
            "unresolved_reservations": unresolved, "overage_reservations": overages,
        }

    def reserve(self, role_id, input_tokens, output_tokens, *, now=None,
                route="fixture", max_cost_microusd=0) -> str:
        """Reserve worst-case input/output before a local fixture operation.

        route is an audit label only, never provider or network permission.
        """
        if not isinstance(role_id, str) or role_id not in ROLE_TOKEN_CAPS:
            raise LedgerDenied("UNKNOWN_ROLE")
        input_tokens = _integer(input_tokens, "input_tokens")
        output_tokens = _integer(output_tokens, "output_tokens")
        max_cost_microusd = _integer(max_cost_microusd, "max_cost_microusd")
        if not isinstance(route, str) or not _ROUTE.fullmatch(route):
            raise LedgerDenied("INVALID_ROUTE")
        if max_cost_microusd:
            raise LedgerDenied("LIVE_SPEND_DISABLED")
        with self._transaction() as connection:
            instant, stamp = _instant(now)
            day = instant.date().isoformat()
            self._check_clock(connection, stamp)
            if connection.execute(
                "SELECT 1 FROM usage_reservations WHERE state='overage' LIMIT 1"
            ).fetchone():
                raise LedgerDenied("UNRESOLVED_OVERAGE")
            rows = connection.execute(
                "SELECT * FROM usage_reservations WHERE utc_day=? AND role_id=?",
                (day, role_id),
            ).fetchall()
            totals = self._totals(rows)
            input_cap, output_cap = ROLE_TOKEN_CAPS[role_id]
            if totals["input_used"] + totals["input_reserved"] + input_tokens > input_cap:
                raise LedgerDenied("INPUT_CAP_EXCEEDED")
            if totals["output_used"] + totals["output_reserved"] + output_tokens > output_cap:
                raise LedgerDenied("OUTPUT_CAP_EXCEEDED")
            reservation_id = uuid.uuid4().hex
            connection.execute("""
                INSERT INTO usage_reservations (
                    reservation_id,role_id,utc_day,utc_month,route,
                    reserved_input,reserved_output,max_cost_microusd,state,created_utc
                ) VALUES(?,?,?,?,?,?,?,?,'reserved',?)
            """, (reservation_id, role_id, day, day[:7], route, input_tokens,
                  output_tokens, max_cost_microusd, instant.isoformat()))
        return reservation_id

    def settle(self, reservation_id, input_tokens, output_tokens, *,
               actual_cost_microusd=0, now=None):
        """Reconcile exact actual usage; ambiguous requests remain reserved.

        Over-reservation reports are durably recorded and freeze new admissions.
        They cannot be cleared by a worker retry; operator review is required.
        """
        input_tokens = _integer(input_tokens, "input_tokens")
        output_tokens = _integer(output_tokens, "output_tokens")
        actual_cost_microusd = _integer(actual_cost_microusd, "actual_cost_microusd")
        overage = False
        with self._transaction() as connection:
            instant, stamp = _instant(now)
            row = self._row(connection, reservation_id)
            if row["state"] == "settled":
                if (input_tokens, output_tokens, actual_cost_microusd) == (
                    row["actual_input"], row["actual_output"], row["actual_cost_microusd"]
                ):
                    return
                raise LedgerDenied("SETTLEMENT_MISMATCH")
            if row["state"] == "overage":
                raise LedgerDenied("UNRESOLVED_OVERAGE")
            self._check_clock(connection, stamp)
            overage = (input_tokens > row["reserved_input"]
                       or output_tokens > row["reserved_output"]
                       or actual_cost_microusd > row["max_cost_microusd"])
            state = "overage" if overage else "settled"
            connection.execute("""
                UPDATE usage_reservations SET state=?,actual_input=?,actual_output=?,
                    actual_cost_microusd=?,settled_utc=? WHERE reservation_id=?
            """, (state, input_tokens, output_tokens, actual_cost_microusd,
                  instant.isoformat(), reservation_id))
        if overage:
            raise LedgerDenied("USAGE_EXCEEDS_RESERVATION")

    def mark_unknown(self, reservation_id):
        """Retain the complete reservation after a possibly charged timeout."""
        with self._transaction() as connection:
            row = self._row(connection, reservation_id)
            if row["state"] in ("unknown", "overage"):
                return
            if row["state"] == "settled":
                raise LedgerDenied("ALREADY_SETTLED")
            connection.execute(
                "UPDATE usage_reservations SET state='unknown' WHERE reservation_id=?",
                (reservation_id,),
            )

    def recover_inflight(self) -> int:
        """On trusted broker restart, mark all unfinished dispatches UNKNOWN.

        This operation neither refunds tokens nor retries an external action.
        """
        with self._transaction() as connection:
            result = connection.execute(
                "UPDATE usage_reservations SET state='unknown' WHERE state='reserved'"
            )
            return result.rowcount

    def summary(self, now=None):
        """Return a consistent accounting snapshot without advancing the clock."""
        instant, stamp = _instant(now)
        with self._transaction() as connection:
            watermark = self._watermark(connection)
            rollback = watermark is not None and stamp < watermark
            if rollback:
                from datetime import timedelta
                instant = _EPOCH + timedelta(microseconds=watermark)
            day = instant.date().isoformat()
            day_rows = connection.execute(
                "SELECT * FROM usage_reservations WHERE utc_day=?", (day,)
            ).fetchall()
            roles = {}
            for role_id, (input_cap, output_cap) in ROLE_TOKEN_CAPS.items():
                totals = self._totals(row for row in day_rows if row["role_id"] == role_id)
                totals.update({
                    "input_cap": input_cap, "output_cap": output_cap,
                    "input_remaining": max(0, input_cap - totals["input_used"] - totals["input_reserved"]),
                    "output_remaining": max(0, output_cap - totals["output_used"] - totals["output_reserved"]),
                })
                roles[role_id] = totals
            global_totals = self._totals(day_rows)
            for key in ("input_cap", "output_cap", "input_remaining", "output_remaining"):
                global_totals[key] = sum(role[key] for role in roles.values())
            month_rows = connection.execute(
                "SELECT * FROM usage_reservations WHERE utc_month=?", (day[:7],)
            ).fetchall()
            month = self._totals(month_rows)
            all_unknown = connection.execute(
                "SELECT count(*) FROM usage_reservations WHERE state IN ('reserved','unknown','overage')"
            ).fetchone()[0]
            overage_count = connection.execute(
                "SELECT count(*) FROM usage_reservations WHERE state='overage'"
            ).fetchone()[0]
            return {
                "utc_day": day, "utc_month": day[:7], "clock_rollback": rollback,
                "roles": roles, "global": global_totals,
                "unresolved_all_days": all_unknown,
                "admission_blocked_by_overage": bool(overage_count),
                "spend": {
                    "enabled": False,
                    "effective_daily_cap_microusd": 0,
                    "effective_monthly_cap_microusd": 0,
                    "daily_used_microusd": global_totals["cost_used_microusd"],
                    "daily_reserved_microusd": global_totals["cost_reserved_microusd"],
                    "monthly_used_microusd": month["cost_used_microusd"],
                    "monthly_reserved_microusd": month["cost_reserved_microusd"],
                },
            }
