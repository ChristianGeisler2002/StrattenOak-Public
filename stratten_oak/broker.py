"""Trusted, finite offline fixture broker. No production workers are launched."""
from datetime import datetime, timedelta, timezone
import hmac
import json
from pathlib import Path
import secrets

from .approvals import ApprovalStore
from .ledger import UsageLedger, ROLE_TOKEN_CAPS
from .roles import run_role
from .state import StateStore, canonical


class BrokerDenied(ValueError):
    pass


def environment_status(environment):
    """Inspect only non-secret mode flags; never read an ENV file or key values."""
    flags = ("SO_MODE", "SO_LIVE_ENABLED", "SO_EXTERNAL_ACTIONS_ENABLED", "SO_TELEGRAM_ENABLED")
    allowed = {"SO_MODE": {None, "offline"}, **{name: {None, "false"} for name in flags[1:]}}
    invalid = [name for name in flags if environment.get(name) not in allowed[name]]
    return {"mode": "OFFLINE_FIXTURE_ONLY", "live_enabled": False,
            "external_actions_enabled": False, "telegram_enabled": False,
            "configuration_blockers": ["UNSUPPORTED_ENABLE_FLAG_" + name for name in invalid]}


class FixtureBroker:
    """The only caller-facing operations have a fixed per-role tool map.

    Capabilities are random, process-scoped and invalidated on stop/restart. This
    in-process fixture interface does not prove authenticated OS worker identity.
    Production start stays blocked until the separate isolation gates pass.
    """
    def __init__(self, state_root):
        self.root = Path(state_root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.state = StateStore(self.root / "artifacts.sqlite3")
        self.ledger = UsageLedger(self.root / "usage.sqlite3")
        self.ledger.recover_inflight()
        self.approvals = ApprovalStore(self.root / "actions.sqlite3", operator_user_id=100, operator_chat_id=200)
        self.tokens = {}
        self.paused = True

    def close(self):
        self.tokens.clear()
        self.state.close()

    def resume_fixture(self):
        self.approvals.resume_fixture(preflight_passed=True)
        self.paused = False

    def issue_fixture_capability(self, role_id, *, now=None):
        persistent = self.approvals.status()
        if self.paused or persistent["paused"] or persistent["emergency_latched"] or role_id not in ROLE_TOKEN_CAPS:
            raise BrokerDenied("CAPABILITY_ADMISSION_DENIED")
        now = now or datetime.now(timezone.utc)
        token = secrets.token_urlsafe(32)
        self.tokens[token] = (role_id, now + timedelta(minutes=5))
        return token

    def _role(self, token, *, now=None):
        persistent = self.approvals.status()
        if persistent["paused"] or persistent["emergency_latched"]:
            self.paused = True
            self.tokens.clear()
        if self.paused or type(token) is not str or not token.isascii() or not 1 <= len(token) <= 128:
            raise BrokerDenied("BROKER_PAUSED_OR_UNAUTHENTICATED")
        now = now or datetime.now(timezone.utc)
        found = next((value for key, value in self.tokens.items() if hmac.compare_digest(key, token)), None)
        if found is None or now >= found[1]:
            raise BrokerDenied("CAPABILITY_INVALID_OR_EXPIRED")
        return found[0]

    def request(self, token, operation, payload):
        role = self._role(token)
        if type(payload) is not dict:
            raise BrokerDenied("TYPED_PAYLOAD_REQUIRED")
        try:
            wire = canonical(payload).encode()
        except (ValueError, TypeError, RecursionError) as error:
            raise BrokerDenied("INVALID_JSON_PAYLOAD") from error
        if len(wire) > 65536:
            raise BrokerDenied("PAYLOAD_LIMIT")
        if operation == "role.run":
            if set(payload) != {"context"} or type(payload["context"]) is not dict:
                raise BrokerDenied("ROLE_RUN_SCHEMA_INVALID")
            if role == "A4" and any(field in payload["context"] for field in
                                      ("career_profile", "funding_profile", "offer_profile", "arbitrage_profile", "drafts", "raw_tasks")):
                raise BrokerDenied("SUPERVISOR_PRIVATE_DATA_DENIED")
            result = run_role(role, payload["context"])
            artifact = self.state.save_artifact(role, "role_result", result)
            self.state.audit(role, "FIXTURE_COMPLETE", artifact["id"])
            return {"artifact": artifact, "result": result}
        if operation == "artifact.read":
            if set(payload) != {"artifact_id"}:
                raise BrokerDenied("ARTIFACT_READ_SCHEMA_INVALID")
            return self.state.read_artifact(role, payload["artifact_id"])
        if operation == "model.fixture":
            if set(payload) != {"input_tokens", "output_tokens", "route"}:
                raise BrokerDenied("FIXTURE_MODEL_SCHEMA_INVALID")
            if payload["route"] not in ("fixture.haiku", "fixture.gpt", "fixture.hobby", "fixture.leads", "fixture.arbitrage"):
                raise BrokerDenied("FIXTURE_ROUTE_DENIED")
            reservation = self.ledger.reserve(role, payload["input_tokens"], payload["output_tokens"], route=payload["route"])
            self.ledger.settle(reservation, payload["input_tokens"], payload["output_tokens"])
            return {"mode": "SIMULATED_ACCOUNTING", "reservation_id": reservation, "actual_provider_calls": 0}
        self.state.audit(role, "REQUEST_DENIED")
        raise BrokerDenied("TOOL_NOT_GRANTED")

    def stop(self):
        self.paused = True
        self.tokens.clear()
        status = self.approvals.stop()
        self.state.audit("OPERATOR", "STOP_LATCHED")
        return status | {"worker_processes_started": 0, "network_transports_present": 0,
                         "host_process_killing": False}
