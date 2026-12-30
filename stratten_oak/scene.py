"""Enumerated, bounded status projection. Never copies raw task text to screens."""
from datetime import datetime, timezone
import hashlib
import hmac
import json
import re
import uuid

from .state import canonical

ROLES = ("A1", "A2", "A3", "A4")
PHASES = {"IDLE", "WORKING", "WAITING_APPROVAL", "NEEDS_INPUT", "PAUSED", "OFFLINE", "STALE"}
LABELS = {"IDLE": "Waiting for work", "WORKING": "Processing approved task",
          "WAITING_APPROVAL": "Waiting for owner review", "NEEDS_INPUT": "Owner input required",
          "PAUSED": "Dispatch paused", "OFFLINE": "Offline fixture", "STALE": "Display feed stale"}
LEISURE = ("arcade", "nightclub", "living_room")


class SceneDenied(ValueError):
    pass


def projection(results, *, seq, now=None, epoch=None, integrity_key=None, idle_step=0, mode='OFFLINE'):
    now = now or datetime.now(timezone.utc)
    if not isinstance(now, datetime) or now.tzinfo is None or type(seq) is not int or seq < 1 or type(idle_step) is not int or idle_step < 0:
        raise SceneDenied("SNAPSHOT_CLOCK_OR_SEQUENCE_INVALID")
    entries = []
    for index, role in enumerate(ROLES):
        result = results.get(role, {})
        phase = result.get("display_phase", "OFFLINE")
        if not isinstance(phase, str) or phase not in PHASES:
            phase = "OFFLINE"
        # Only this enumerated schema crosses into the presentation directory.
        count = result.get("verified_count", 0)
        queued = result.get("queue_count", 0)
        if any(type(value) is not int or not 0 <= value <= 100000 for value in (count, queued)):
            raise SceneDenied("COUNT_INVALID")
        entries.append({"role_id": role, "phase": phase, "label": LABELS[phase],
                        "room": f"office_{role}" if phase == "WORKING" else LEISURE[(index + idle_step) % 3],
                        "verified_count": count, "queue_count": queued,
                        "budget_status": "ZERO_LIVE_SPEND", "task_id": None})
    snapshot = {"schema_version": 1, "epoch": epoch or uuid.uuid4().hex, "seq": seq,
                "at": now.astimezone(timezone.utc).isoformat(), "mode": mode, "roles": entries}
    validate(snapshot, now=now)
    if integrity_key is not None:
        snapshot["integrity_tag"] = hmac.new(integrity_key, canonical(snapshot).encode(), hashlib.sha256).hexdigest()
    return snapshot


def validate(snapshot, *, now=None, integrity_key=None):
    try:
        encoded = canonical(snapshot).encode()
    except (TypeError, ValueError) as error:
        raise SceneDenied("SNAPSHOT_ENCODING_INVALID") from error
    if len(encoded) > 16384:
        raise SceneDenied("SNAPSHOT_TOO_LARGE")
    required = {"schema_version", "epoch", "seq", "at", "mode", "roles"}
    if not isinstance(snapshot, dict) or set(snapshot) - {"integrity_tag"} != required:
        raise SceneDenied("SNAPSHOT_SCHEMA_INVALID")
    if type(snapshot["schema_version"]) is not int or snapshot["schema_version"] != 1 or snapshot["mode"] not in ('OFFLINE','LOCAL_DEV'):
        raise SceneDenied("SNAPSHOT_VERSION_INVALID")
    if type(snapshot["seq"]) is not int or snapshot["seq"] < 1 or not isinstance(snapshot["epoch"], str) or not re.fullmatch(r"[0-9a-f]{32}", snapshot["epoch"]):
        raise SceneDenied("SNAPSHOT_SEQUENCE_INVALID")
    now = now or datetime.now(timezone.utc)
    try:
        at = datetime.fromisoformat(snapshot["at"])
        if not isinstance(now, datetime) or at.tzinfo is None or now.tzinfo is None or not -2 <= (now - at).total_seconds() <= 15:
            raise SceneDenied("SNAPSHOT_STALE")
    except (ValueError, TypeError) as error:
        raise SceneDenied("SNAPSHOT_TIME_INVALID_OR_STALE") from error
    if not isinstance(snapshot["roles"], list) or len(snapshot["roles"]) != 4:
        raise SceneDenied("SNAPSHOT_ROLES_INVALID")
    for index, role in enumerate(ROLES):
        entry = snapshot["roles"][index]
        if not isinstance(entry, dict) or set(entry) != {"role_id", "phase", "label", "room", "verified_count", "queue_count", "budget_status", "task_id"}:
            raise SceneDenied("SNAPSHOT_ENTRY_INVALID")
        phase = entry["phase"]
        if entry["role_id"] != role or not isinstance(phase, str) or phase not in PHASES or entry["label"] != LABELS[phase]:
            raise SceneDenied("SNAPSHOT_ENUM_INVALID")
        if not isinstance(entry["room"], str) or entry["room"] not in ({f"office_{role}"} if phase == "WORKING" else set(LEISURE)):
            raise SceneDenied("SCENE_ROLE_OWNERSHIP_DENIED")
        if any(type(entry[key]) is not int or not 0 <= entry[key] <= 100000 for key in ("verified_count", "queue_count")):
            raise SceneDenied("SCENE_COUNT_INVALID")
        if entry["task_id"] is not None or entry["budget_status"] != "ZERO_LIVE_SPEND":
            raise SceneDenied("SCREEN_FIELDS_DENIED")
    if integrity_key is not None:
        tag = snapshot.get("integrity_tag")
        unsigned = {key: value for key, value in snapshot.items() if key != "integrity_tag"}
        expected = hmac.new(integrity_key, canonical(unsigned).encode(), hashlib.sha256).hexdigest()
        if not isinstance(tag, str) or not hmac.compare_digest(tag, expected):
            raise SceneDenied("SNAPSHOT_INTEGRITY_INVALID")
    return snapshot


class SceneConsumer:
    def __init__(self, epoch, *, integrity_key=None):
        self.epoch = epoch
        self.integrity_key = integrity_key
        self.last_sequence = 0
        self.state = "OFFLINE"
        self.movement_allowed = False

    def accept(self, snapshot, *, now=None):
        try:
            validate(snapshot, now=now, integrity_key=self.integrity_key)
            if snapshot["epoch"] != self.epoch or snapshot["seq"] <= self.last_sequence:
                raise SceneDenied("SNAPSHOT_REPLAY_OR_SESSION_MISMATCH")
        except (SceneDenied, KeyError, TypeError):
            self.state = "STALE"
            self.movement_allowed = False
            raise SceneDenied("DISPLAY_FROZEN_STALE")
        self.last_sequence = snapshot["seq"]
        self.state = snapshot["mode"]
        self.movement_allowed = True
        return snapshot["roles"]


def validate_bindings(bindings):
    """Runtime movement is withheld until inspected bindings and routes are reviewed."""
    if not isinstance(bindings, dict) or bindings.get("reviewed") is not True:
        raise SceneDenied("ACTUAL_SCENE_BINDINGS_PENDING")
    if not isinstance(bindings.get("scene_digest"), str) or not re.fullmatch(r"[0-9a-f]{64}", bindings["scene_digest"]):
        raise SceneDenied("SCENE_DIGEST_INVALID")
    if not isinstance(bindings.get("roles"), dict) or set(bindings["roles"]) != set(ROLES):
        raise SceneDenied("BINDING_ROLES_INVALID")
    mascots, screens = set(), set()
    for role in ROLES:
        entry = bindings.get("roles", {}).get(role, {})
        if not isinstance(entry, dict):
            raise SceneDenied("BINDING_ENTRY_INVALID")
        mascot, screen = entry.get("mascot_root"), entry.get("display_target")
        if not isinstance(mascot, str) or not mascot or not isinstance(screen, str) or not screen:
            raise SceneDenied("BINDING_MISSING")
        if mascot in mascots or screen in screens:
            raise SceneDenied("BINDING_DUPLICATE")
        mascots.add(mascot)
        screens.add(screen)
    # Full path geometry, controllers, linked data, rigs and visual acceptance
    # need actual scene staging. Names alone can never unlock the consumer.
    if not all(bindings.get(field) is True for field in ("waypoints_verified", "assets_reviewed", "controllers_reviewed", "visual_acceptance")):
        raise SceneDenied("SCENE_REVIEW_INCOMPLETE")
    return True
