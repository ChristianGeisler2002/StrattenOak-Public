"""Operator CLI. Every command is local and every demonstration uses fake data."""
import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sys

from . import __version__

from .approvals import ApprovalDenied, ApprovalStore, FixtureEndpoint
from .broker import FixtureBroker, environment_status
from .backup import FixtureAdmissionLock, snapshot_fixture, restore_fixture
from .ledger import ROLE_TOKEN_CAPS
from .roles import demo_contexts
from .safety import OfflineGuard
from .scene import projection
from .state import canonical, verify_backup
from .configuration import load_config
from .database import inspect_databases
from .foundation import initialize_foundation


def package_root():
    return Path(__file__).resolve().parent.parent


def status():
    root = package_root()
    config=load_config(root)
    policy = config.policy
    return {"version": __version__, **environment_status(os.environ),
            "token_day": "UTC", "role_token_caps": {r: {"input": c[0], "output": c[1]} for r, c in ROLE_TOKEN_CAPS.items()},
            "total_daily_input": 100000, "total_daily_output": 17000,
            "deployment_enabled": False, "scene_enabled": False,
            "target": policy["storage"]["requested_project_path"],
            "archive_target": policy["storage"]["archive_project_path"],
            "vm_setup": "DEFERRED_BY_OWNER",
            "deployment_blockers": policy["deployment_blockers"],
            "runtime_note": "Source/fixtures only; no OpenClaw, provider, Telegram or Blender process is started."}


def demo(state_root, report_path=None):
    now = datetime.now(timezone.utc)
    state_root = Path(state_root)
    if state_root.exists() and any(state_root.iterdir()):
        raise ValueError("DEMO_REQUIRES_EMPTY_SACRIFICIAL_STATE_DIRECTORY")
    if report_path is not None and Path(report_path).exists():
        raise ValueError("DEMO_REPORT_ALREADY_EXISTS")
    broker = FixtureBroker(state_root)
    results = {}
    try:
        with OfflineGuard() as guard:
            broker.resume_fixture()
            for role, context in demo_contexts().items():
                token = broker.issue_fixture_capability(role)
                results[role] = broker.request(token, "role.run", {"context": context})["result"]
                broker.request(token, "model.fixture", {"input_tokens": 120, "output_tokens": 40, "route": "fixture.haiku"})
            # A3's additional track and hobby use the same role accounting key.
            token = broker.issue_fixture_capability("A3")
            broker.request(token, "model.fixture", {"input_tokens": 40, "output_tokens": 20, "route": "fixture.arbitrage"})
            broker.request(token, "model.fixture", {"input_tokens": 40, "output_tokens": 20, "route": "fixture.hobby"})
            snapshot = projection({r: {"display_phase": "WAITING_APPROVAL", "verified_count": 0} for r in results}, seq=1, now=now)
            artifact = {"fields": {"statement": "SYNTHETIC DEMO ONLY"}, "attachments": [], "profile_version": "fixture-profile-v1"}
            destination = "https://jobs.example.invalid/apply"
            pending = broker.approvals.create("A1", "fixture-request", destination, "application.submit", artifact, now=now)
            broker.approvals.grant(pending["id"], pending["token"], user_id=100, chat_id=200, now=now)
            endpoint = FixtureEndpoint("timeout")
            unknown = broker.approvals.execute_fixture(pending["id"], artifact, destination, "application.submit", endpoint, role_id="A1", now=now)
            retry_denied = False
            try:
                broker.approvals.execute_fixture(pending["id"], artifact, destination, "application.submit", endpoint, role_id="A1", now=now)
            except ApprovalDenied:
                retry_denied = True
            unresolved = broker.ledger.reserve("A1", 50, 10, route="fixture.timeout")
            broker.ledger.mark_unknown(unresolved)
            stop = broker.stop()
            with FixtureAdmissionLock(admission_closed=True, no_running_tasks=True) as barrier:
                backup = snapshot_fixture(state_root, state_root.parent / (state_root.name + "-snapshot"), barrier=barrier)
                restored = restore_fixture(state_root.parent / (state_root.name + "-snapshot"),
                    state_root.parent / (state_root.name + "-restored"), barrier=barrier,
                    expected_manifest_sha256=backup["manifest_sha256"])
            report = {"label": "OFFLINE SYNTHETIC DEMONSTRATION", "at": now.isoformat(),
                "actual_provider_calls": 0, "actual_live_spend_microusd": 0,
                "python_network_attempts": len(guard.attempts), "os_egress_verified": False,
                "production_quota_credit": 0, "results": results, "scene_snapshot": snapshot,
                "simulated_usage_ledger": broker.ledger.summary(),
                "submission_fixture": {"state": unknown["state"], "invocations": endpoint.invocations, "retry_denied": retry_denied},
                "backup_fixture": {"snapshot": backup, "restore": restored},
                "audit_hashchain_valid": broker.state.verify_audit(), "stop_fixture": stop,
                "deployment": status()}
        if report_path is not None:
            report_path = Path(report_path)
            report_path.parent.mkdir(parents=True, exist_ok=True)
            with report_path.open("x", encoding="utf-8") as report_file:
                report_file.write(json.dumps(report, indent=2, ensure_ascii=True, allow_nan=False))
        return report
    finally:
        broker.close()


def main():
    parser = argparse.ArgumentParser(description="Stratten Oak offline operator tools; live activation is unavailable.")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("status")
    commands.add_parser("foundation",help="Inspect validated Phase 1 configuration and SQLite schemas")
    commands.add_parser("init",help="Initialize versioned local schemas without starting agents or models")
    commands.add_parser("start", help="Report fail-closed production deployment blockers")
    demo_parser = commands.add_parser("demo")
    demo_parser.add_argument("--state-dir", required=True, help="Empty, sacrificial operator-controlled staging directory")
    demo_parser.add_argument("--report")
    stop_parser = commands.add_parser("stop")
    stop_parser.add_argument("--state-dir", required=True)
    args = parser.parse_args()
    try:
        if args.command in ("status", "start"):
            report = status()
        elif args.command in ("foundation","init"):
            config=load_config(package_root())
            report={'config_sha256':config.fingerprint,'provider':config.providers['default'],
                    'databases':initialize_foundation(config) if args.command=='init' else inspect_databases(config.state_root),
                    'live_enabled':False}
        elif args.command == "demo":
            report = demo(args.state_dir, args.report)
            report = {key: report[key] for key in ("label", "actual_provider_calls", "actual_live_spend_microusd", "python_network_attempts", "production_quota_credit", "submission_fixture", "audit_hashchain_valid")}
        else:
            root = Path(args.state_dir)
            if not (root / "actions.sqlite3").is_file():
                raise ValueError("EXISTING_FIXTURE_STATE_REQUIRED")
            store = ApprovalStore(root / "actions.sqlite3", operator_user_id=100, operator_chat_id=200)
            report = store.stop()
        print(json.dumps(report, indent=2))
        return 2 if args.command == "start" else 0
    except (ValueError, OSError) as error:
        print(json.dumps({"status": "DENIED", "reason": str(error), "live_enabled": False}), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
