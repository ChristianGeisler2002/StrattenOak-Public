"""Deterministic fixture safeguards, not a replacement for VM/OS restrictions."""
from contextlib import ExitStack
from dataclasses import dataclass
import math
import re
import socket
from unittest.mock import patch


class SafetyDenied(ValueError):
    pass


class OfflineGuard:
    """Block Python socket creation/DNS while executing trusted synthetic fixtures.

    This is process-local defense and instrumentation. It cannot constrain native
    libraries or another process. Actual egress/VM gates remain PENDING.
    """
    def __init__(self):
        self.attempts = []
        self._stack = ExitStack()

    def _deny(self, *args, **kwargs):
        self.attempts.append("NETWORK_ATTEMPT_BLOCKED")
        raise SafetyDenied("OFFLINE_NETWORK_DENIED")

    def __enter__(self):
        for name in ("socket", "create_connection", "getaddrinfo", "gethostbyname",
                     "gethostbyname_ex", "gethostbyaddr", "getnameinfo"):
            self._stack.enter_context(patch.object(socket, name, self._deny))
        return self

    def __exit__(self, *exc):
        return self._stack.__exit__(*exc)


def object_id(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{32}", value):
        raise SafetyDenied("OBJECT_ID_INVALID")
    return value


def relative_name(value):
    """Syntax filter only. No model-supplied pathname is used for file access."""
    if not isinstance(value, str) or not value.isascii() or len(value) > 100:
        raise SafetyDenied("PATH_DENIED")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", value) or ".." in value or value.endswith((".", " ")):
        raise SafetyDenied("PATH_DENIED")
    base = value.split(".")[0].upper()
    if base in {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(10)), *(f"LPT{i}" for i in range(10))}:
        raise SafetyDenied("PATH_DENIED")
    return value


class WorkerFiles:
    """No generic filesystem capability is shipped, even for an approved-looking path."""
    def read(self, *args, **kwargs):
        raise SafetyDenied("WORKER_FILESYSTEM_DISABLED")

    write = read
    list = read


@dataclass(frozen=True)
class HealthSample:
    logical_cpus: int = 0
    aggregate_cpu_percent_60s: float | None = None
    services_memory_bytes: int | None = None
    blender_memory_bytes: int = 0
    available_memory_bytes: int | None = None
    external_free_bytes: int | None = None
    external_total_bytes: int | None = None
    host_free_bytes: int | None = None
    battery_percent: int | None = None
    battery_saver: bool = False
    temperature_c: float | None = None
    hot_seconds: int = 0
    volume_matches: bool = False
    watchdog_alive: bool = False
    queue_depth: int = 0
    clock_stable: bool = True
    sleep_resumed: bool = False


def health_decision(sample: HealthSample):
    reasons = []
    gib = 1024**3
    if type(sample) is not HealthSample:
        return {"dispatch_allowed": False, "reasons": ["INVALID_HEALTH_SAMPLE"],
                "blender_allowed": False, "temperature_verified": False,
                "os_resource_enforcement_verified": False}
    optional_counts = (sample.services_memory_bytes, sample.available_memory_bytes,
                       sample.external_free_bytes, sample.external_total_bytes, sample.host_free_bytes)
    integers = (sample.logical_cpus, sample.blender_memory_bytes, sample.hot_seconds, sample.queue_depth)
    booleans = (sample.battery_saver, sample.volume_matches, sample.watchdog_alive,
                sample.clock_stable, sample.sleep_resumed)
    measurements = (sample.aggregate_cpu_percent_60s, sample.temperature_c)
    invalid = (any(type(v) is not int or not 0 <= v <= (1 << 63)-1 for v in integers)
        or any(v is not None and (type(v) is not int or not 0 <= v <= (1 << 63)-1) for v in optional_counts)
        or any(type(v) is not bool for v in booleans)
        or any(v is not None and (type(v) not in (int, float) or not 0 <= v <= 1000000 or not math.isfinite(v)) for v in measurements)
        or (sample.battery_percent is not None and (type(sample.battery_percent) is not int or not 0 <= sample.battery_percent <= 100))
        or (sample.external_free_bytes is not None and sample.external_total_bytes is not None and sample.external_free_bytes > sample.external_total_bytes))
    if invalid:
        return {"dispatch_allowed": False, "reasons": ["INVALID_HEALTH_SAMPLE"],
                "blender_allowed": False, "temperature_verified": False,
                "os_resource_enforcement_verified": False}
    if type(sample.logical_cpus) is not int or sample.logical_cpus < 1:
        reasons.append("CPU_METRICS_UNKNOWN")
    cpu = sample.aggregate_cpu_percent_60s
    if cpu is None or not isinstance(cpu, (int, float)) or not math.isfinite(cpu) or cpu < 0:
        reasons.append("CPU_METRICS_UNKNOWN")
    elif cpu > min(25.0, 200.0 / max(1, sample.logical_cpus)):
        reasons.append("CPU_LIMIT")
    if sample.services_memory_bytes is None or sample.services_memory_bytes > 4 * gib:
        reasons.append("SERVICES_MEMORY_LIMIT_OR_UNKNOWN")
    if sample.available_memory_bytes is None:
        reasons.append("HOST_MEMORY_UNKNOWN")
    elif sample.available_memory_bytes < 2 * gib:
        reasons.append("HOST_MEMORY_PRESSURE")
    blender_allowed = (sample.available_memory_bytes is not None and
                       sample.available_memory_bytes >= 4 * gib and sample.blender_memory_bytes <= 2 * gib)
    if sample.blender_memory_bytes and not blender_allowed:
        reasons.append("BLENDER_MEMORY_LIMIT")
    if sample.external_free_bytes is None or sample.external_total_bytes is None or sample.external_free_bytes < max(20 * gib, (sample.external_total_bytes or 0) // 10):
        reasons.append("EXTERNAL_SPACE_LIMIT_OR_UNKNOWN")
    if sample.host_free_bytes is None or sample.host_free_bytes < 15 * gib:
        reasons.append("HOST_SPACE_LIMIT_OR_UNKNOWN")
    if sample.battery_saver or sample.battery_percent is None or sample.battery_percent < 25:
        reasons.append("BATTERY_LIMIT_OR_UNKNOWN")
    if sample.temperature_c is not None and (not math.isfinite(sample.temperature_c) or
                                             (sample.temperature_c >= 85 and sample.hot_seconds >= 30)):
        reasons.append("THERMAL_LIMIT_OR_INVALID")
    if not sample.volume_matches:
        reasons.append("VOLUME_LOST_OR_CHANGED")
    if not sample.watchdog_alive:
        reasons.append("WATCHDOG_LOST")
    if sample.queue_depth > 100:
        reasons.append("QUEUE_LIMIT")
    if not sample.clock_stable or sample.sleep_resumed:
        reasons.append("FRESH_PREFLIGHT_REQUIRED")
    return {"dispatch_allowed": not reasons, "reasons": reasons,
            "blender_allowed": blender_allowed and not reasons,
            "temperature_verified": sample.temperature_c is not None,
            "os_resource_enforcement_verified": False}
