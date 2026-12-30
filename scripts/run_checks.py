"""Reproducible local fixture checks and explicitly scoped verification evidence."""
from __future__ import annotations

import argparse
import ast
from datetime import datetime, timezone
import hashlib
import io
import json
import os
from pathlib import Path
import platform
import re
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from stratten_oak import __version__


class Evidence(unittest.TextTestResult):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.records = []

    def startTest(self, test):
        self.started = datetime.now(timezone.utc).isoformat()
        self.started_clock = time.perf_counter()
        super().startTest(test)

    def record(self, test, outcome):
        self.records.append({"test_id": test.id(), "status": outcome,
            "timestamp": self.started, "duration_seconds": round(time.perf_counter()-self.started_clock, 6),
            "scope": "SYNTHETIC_FIXTURE", "expected": "ASSERTIONS_HOLD_WITHOUT_LIVE_ADAPTERS",
            "observed": outcome, "fixture": test.__class__.__module__})

    def addSuccess(self, test):
        super().addSuccess(test)
        self.record(test, "PASS")

    def addFailure(self, test, err):
        super().addFailure(test, err)
        self.record(test, "FAIL")

    def addError(self, test, err):
        super().addError(test, err)
        self.record(test, "ERROR")

    def addSkip(self, test, reason):
        super().addSkip(test, reason)
        self.record(test, "NOT_RUN")


def digest_files(paths):
    digest = hashlib.sha256()
    for path in sorted(paths):
        digest.update(path.relative_to(ROOT).as_posix().encode())
        digest.update(b"\0")
        digest.update(path.read_bytes())
    return digest.hexdigest()


def static_checks():
    parsed = 0
    findings = []
    forbidden_literals = re.compile(r"(?:sk-(?:ant-)?[A-Za-z0-9_-]{32,}|[0-9]{8,}:[A-Za-z0-9_-]{30,})")
    for path in sorted(ROOT.rglob("*")):
        if not path.is_file() or any(part in ("__pycache__", ".test-tmp") or part.startswith("tmp") for part in path.relative_to(ROOT).parts):
            continue
        relative = path.relative_to(ROOT).as_posix()
        if path.name == ".env" or (path.name.startswith(".env.") and path.name != ".env.example"):
            findings.append({"file": relative, "code": "REAL_ENV_FILE_PRESENT"})
        if path.suffix == ".py":
            try:
                ast.parse(path.read_text(encoding="utf-8"), filename=relative)
                parsed += 1
            except SyntaxError:
                findings.append({"file": relative, "code": "SOURCE_SYNTAX_INVALID"})
        if path.suffix.lower() in (".py", ".json", ".md", ".txt", ".toml", ".lock") and path.stat().st_size < 2_000_000:
            # Never emit matched contents, only the filename and reason.
            if forbidden_literals.search(path.read_text(encoding="utf-8", errors="replace")):
                findings.append({"file": relative, "code": "SECRET_SHAPED_LITERAL_REQUIRES_REVIEW"})
    return {"syntax_files_parsed": parsed, "secret_pattern_findings": findings,
            "status": "PASS" if not findings else "FAIL",
            "limitation": "Heuristic literal scan; not a full secret detector or vulnerability audit. No third-party executable package was installed."}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--scratch", required=True, help="Trusted project-only sacrificial staging directory")
    args = parser.parse_args()
    scratch = Path(args.scratch).resolve()
    scratch.mkdir(parents=True, exist_ok=True)
    tempfile.tempdir = str(scratch)
    os.environ["SO_TEST_TMP"] = str(scratch)
    os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
    sys.dont_write_bytecode = True
    report_dir = ROOT / "reports"
    report_dir.mkdir(exist_ok=True)
    (report_dir / "verification.json").write_text(json.dumps({"fixture_status": "RUNNING", "version": __version__,
        "at": datetime.now(timezone.utc).isoformat(), "deployment": "BLOCKED"}), encoding="utf-8")
    stream = io.StringIO()
    suite = unittest.defaultTestLoader.discover(str(ROOT / "tests"))
    result = unittest.TextTestRunner(stream=stream, verbosity=2, resultclass=Evidence).run(suite)
    static = static_checks()
    config_digest = digest_files([p for p in (ROOT / "config").rglob("*") if p.is_file()])
    source_digest = digest_files([p for p in (ROOT / "stratten_oak").glob("*.py")])
    tests_digest = digest_files([p for p in (ROOT / "tests").glob("*.py")])
    for record in result.records:
        record.update(version=__version__, policy_version="1.1", config_sha256=config_digest,
                      source_sha256=source_digest, evidence_location="reports/test-results.txt")
    report = {"at": datetime.now(timezone.utc).isoformat(), "version": __version__,
        "policy_version": "1.1", "python": platform.python_version(), "platform": sys.platform,
        "config_sha256": config_digest, "source_sha256": source_digest, "tests_sha256": tests_digest,
        "fixture_status": "PASS" if result.wasSuccessful() and static["status"] == "PASS" else "FAIL",
        "tests_run": result.testsRun, "failures": len(result.failures), "errors": len(result.errors), "skipped": len(result.skipped),
        "records": result.records, "static_checks": static,
        "actual_machine_isolation": "NOT_RUN", "actual_os_egress": "NOT_RUN",
        "actual_resource_enforcement": "NOT_RUN", "actual_blender_visual_acceptance": "NOT_RUN",
        "deployment": "BLOCKED", "live_spend_microusd": 0,
        "evidence_limit": "Unit/integration/adversarial fixture results do not mark any actual OS, billing, source, platform or scene release control passed."}
    (report_dir / "test-results.txt").write_text(stream.getvalue(), encoding="utf-8")
    (report_dir / "verification.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(json.dumps({key: report[key] for key in ("fixture_status", "tests_run", "failures", "errors", "skipped", "deployment", "live_spend_microusd")}, indent=2))
    return 0 if report["fixture_status"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
