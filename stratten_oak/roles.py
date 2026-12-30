"""Bounded, deterministic OFFLINE workflows. This module never performs I/O.

Inputs are typed fixture/import records already admitted by the policy broker.
Evidence flags are development fixtures, not proof of a real source's permission.
The returned private decision records must never be sent to Blender. Only the
enum/numeric public_summary is suitable for the presentation projection.
"""
from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
import hashlib
import json
import math
from urllib.parse import urlsplit


ROLES = {"A1": "career_hunter", "A2": "funding_scout", "A3": "opportunity_radar", "A4": "supervisor"}
MAX_RECORDS = 20
MAX_CONTEXT_BYTES = 262_144
MAX_JSON_DEPTH = 32
MAX_JSON_NODES = 10_000
UTC = timezone.utc


class RoleInputError(ValueError):
    """A malformed or oversized broker input was refused before processing."""


def _json_data(value):
    """Bound tree work before any recursive encoder/copy traverses request data."""
    stack, count = [(value, 0)], 0
    while stack:
        item, depth = stack.pop()
        count += 1
        if depth > MAX_JSON_DEPTH or count > MAX_JSON_NODES:
            raise RoleInputError("JSON_STRUCTURE_TOO_COMPLEX")
        if type(item) is dict:
            if len(item) > 1000:
                raise RoleInputError("JSON_STRUCTURE_TOO_COMPLEX")
            if any(type(key) is not str for key in item):
                raise RoleInputError("JSON_STRING_KEYS_REQUIRED")
            stack.extend((child, depth + 1) for child in item.values())
        elif type(item) is list:
            if len(item) > 1000:
                raise RoleInputError("JSON_STRUCTURE_TOO_COMPLEX")
            stack.extend((child, depth + 1) for child in item)
        elif type(item) is str:
            if len(item) > MAX_CONTEXT_BYTES:
                raise RoleInputError("CONTEXT_TOO_LARGE")
        elif item is None or type(item) in (int, bool):
            continue
        elif type(item) is float and math.isfinite(item):
            continue
        else:
            raise RoleInputError("JSON_DATA_ONLY")


def _optional_text(record, key, *, maximum=120):
    value = record.get(key)
    if value is None:
        return None
    return _label(value, maximum=maximum)


def _string_list(value, *, maximum=100):
    if not isinstance(value, list) or len(value) > maximum:
        raise RoleInputError("BOUNDED_STRING_LIST_REQUIRED")
    return [_label(item) for item in value]


def _instant(value):
    if not isinstance(value, str) or len(value) > 64:
        raise RoleInputError("TIMESTAMP_REQUIRED")
    try:
        result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise RoleInputError("INVALID_TIMESTAMP") from exc
    if result.tzinfo is None:
        raise RoleInputError("TIMEZONE_REQUIRED")
    try:
        return result.astimezone(UTC)
    except (ValueError, OverflowError) as exc:
        raise RoleInputError("TIMESTAMP_OUT_OF_RANGE") from exc


def _integer(value, *, maximum=1_000_000):
    if type(value) is not int or not 0 <= value <= maximum:
        raise RoleInputError("NONNEGATIVE_INTEGER_REQUIRED")
    return value


def _label(value, *, maximum=120):
    if not isinstance(value, str) or not 0 < len(value) <= maximum or any(ord(c) < 32 for c in value):
        raise RoleInputError("INVALID_LABEL")
    return value


def _records(context, key):
    records = context.get(key, [])
    if not isinstance(records, list) or len(records) > MAX_RECORDS or any(not isinstance(v, dict) for v in records):
        raise RoleInputError("BOUNDED_RECORD_LIST_REQUIRED")
    return records


def _fact(profile, name, now, *, outbound=False):
    """Unknown/stale/non-provenanced facts stay unknown; no inferred profile."""
    if profile is None:
        return None, "MISSING_PROFILE_FACT"
    if not isinstance(profile, dict):
        raise RoleInputError("PROFILE_OBJECT_REQUIRED")
    if profile.get("facts") is None:
        return None, "MISSING_PROFILE_FACT"
    if not isinstance(profile["facts"], dict):
        raise RoleInputError("PROFILE_FACTS_OBJECT_REQUIRED")
    fact = profile["facts"].get(name)
    if not isinstance(fact, dict) or "value" not in fact or not isinstance(fact.get("artifact_ref"), str) or not fact["artifact_ref"]:
        return None, "MISSING_FACT_PROVENANCE"
    try:
        confirmed = _instant(fact.get("confirmed_at"))
    except RoleInputError:
        return None, "INVALID_FACT_CONFIRMATION"
    if confirmed > now or now - confirmed >= timedelta(days=90):
        return None, "PROFILE_FACT_EXPIRED"
    if type(fact.get("allowed_outbound_use")) is not bool:
        return None, "MISSING_FACT_USE_PERMISSION"
    if outbound and not fact["allowed_outbound_use"]:
        return None, "OUTBOUND_FACT_USE_NOT_APPROVED"
    value = fact["value"]
    if value is None:
        return None, "PROFILE_VALUE_UNKNOWN"
    if name in ("role_families", "skills", "permitted_locations", "employment_types", "timezones", "buyer_types", "regions", "exclusions", "proof", "categories"):
        _string_list(value)
    elif name in ("experience_years", "available_hours", "delivery_capacity", "fulfillment_capacity", "pay_floor"):
        _integer(value)
    elif name in ("remote_preference", "service", "project_description"):
        _label(value, maximum=5000)
    elif name in ("capital_ceiling", "max_loss", "labor_hourly_value"):
        _money(value)
    elif type(value) not in (str, int, bool, float):
        raise RoleInputError("SCALAR_PROFILE_FACT_REQUIRED")
    return deepcopy(value), None


def _profile_values(profile, names, now):
    values, unknown = {}, []
    for name in names:
        value, reason = _fact(profile, name, now)
        values[name] = value
        if reason:
            unknown.append(name + ":" + reason)
    return values, unknown


def _evidence(record, now):
    refs = record.get("evidence", [])
    if not isinstance(refs, list) or not refs or len(refs) > 12:
        return False, "MISSING_EVIDENCE"
    for ref in refs:
        if not isinstance(ref, dict) or not isinstance(ref.get("id"), str) or not ref["id"]:
            return False, "MISSING_EVIDENCE_REFERENCE"
        try:
            observed, expires = _instant(ref.get("observed_at")), _instant(ref.get("expires_at"))
        except RoleInputError:
            return False, "INVALID_EVIDENCE_TIME"
        if observed > now or expires <= now or expires <= observed:
            return False, "STALE_EVIDENCE"
        if ref.get("source_approved") is not True or ref.get("terms_verified") is not True:
            return False, "SOURCE_NOT_REVIEWED"
    return True, None


def _required_record_fields(record, names):
    return ["MISSING_RECORD_FIELD:" + name for name in names if not isinstance(record.get(name), str) or not record[name]]


def _source_gate(record):
    """Fixture classifier only. Real DNS/ownership/redirect policy is broker-owned."""
    if record.get("source_category") != "independent":
        return False, "SOURCE_OWNERSHIP_UNAPPROVED"
    if record.get("school_related") is True or record.get("email_required") is True:
        return False, "PROHIBITED_SCHOOL_OR_EMAIL"
    value = record.get("url", "")
    try:
        parsed = urlsplit(value)
        host = parsed.hostname or ""
        port = parsed.port
    except (TypeError, ValueError):
        return False, "INVALID_SOURCE_URL"
    if parsed.scheme != "https" or not host or parsed.username or parsed.password or port not in (None, 443):
        return False, "INVALID_SOURCE_URL"
    if host.endswith(".edu") or host in ("localhost", "127.0.0.1", "::1") or record.get("redirect_blocked") is True:
        return False, "PROHIBITED_SOURCE"
    if record.get("requires_payment") is True or record.get("requires_executable") is True or record.get("credential_request") is True:
        return False, "UNSAFE_REQUIREMENT"
    return True, None


def _result(role, stage, decisions, artifacts=None, blockers=None, **extra):
    counts = {}
    for decision in decisions:
        state = decision["status"]
        counts[state] = counts.get(state, 0) + 1
    result = {
        "role_id": role, "role": ROLES[role], "mode": "offline", "demo": True,
        "phase": stage, "decisions": decisions, "artifacts": artifacts or [],
        "blockers": sorted(set(blockers or [])), "counts": counts,
        "production_quota_credit": 0, "external_actions": [],
        "public_summary": {"role_id": role, "stage_code": stage,
                           "completed": len(decisions), "total": len(decisions),
                           "progress_known": True, "mode": "offline", "demo": True},
    }
    result.update(extra)
    return result


def _packet(profile, role, record_id, claims, now):
    mapping, text, unresolved = [], [], []
    for fact_name, template in claims:
        value, reason = _fact(profile, fact_name, now, outbound=True)
        if reason:
            text.append("[USER INPUT REQUIRED]")
            unresolved.append(fact_name + ":" + reason)
            continue
        rendered = ", ".join(str(v) for v in value) if isinstance(value, list) else str(value)
        text.append(template.format(value=rendered))
        mapping.append({"fact": fact_name, "artifact_ref": profile["facts"][fact_name]["artifact_ref"]})
    content = {"role_id": role, "record_id": record_id, "profile_version": profile.get("version"),
               "paragraphs": text, "claim_to_fact_mapping": mapping, "unresolved_fields": unresolved,
               "unsupported_claims": [], "status": "NEEDS_INPUT" if unresolved else "DRAFT_REVIEW",
               "manual_submission": True, "demo": True}
    content["content_hash"] = hashlib.sha256(json.dumps(content, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    return content


def _career(context, now):
    profile = context.get("career_profile")
    fields = ("role_families", "skills", "experience_years", "remote_preference", "permitted_locations", "employment_types", "available_hours", "timezones")
    facts, profile_unknowns = _profile_values(profile, fields, now)
    decisions, artifacts, seen = [], [], set()
    for job in _records(context, "jobs"):
        record_id = _label(job.get("id"))
        employer = _optional_text(job, "employer_key")
        posting_id = _optional_text(job, "posting_id")
        role_title = _optional_text(job, "role_title")
        location = _optional_text(job, "location")
        canonical_url = _optional_text(job, "url", maximum=4096)
        dedup = (employer, posting_id) if posting_id else (employer, role_title, location, canonical_url)
        if dedup in seen:
            decisions.append({"id": record_id, "status": "DUPLICATE", "reasons": ["ALREADY_EVALUATED"], "score": None})
            continue
        seen.add(dedup)
        safe, reason = _source_gate(job)
        valid_evidence, evidence_reason = _evidence(job, now)
        mismatch, unknowns = [], list(profile_unknowns) + _required_record_fields(job, ("employer_key", "role_title"))
        if not safe:
            decisions.append({"id": record_id, "status": "MANUAL_REQUIRED", "reasons": [reason], "score": None})
            continue
        if not valid_evidence:
            unknowns.append(evidence_reason)
        if job.get("closed") is True:
            mismatch.append("POSTING_CLOSED")
        if job.get("closing_at"):
            if _instant(job["closing_at"]) <= now:
                mismatch.append("POSTING_CLOSED")
        requirements = (("role_families", "role_family"), ("permitted_locations", "location"), ("employment_types", "employment_type"))
        for profile_key, job_key in requirements:
            if facts[profile_key] is not None:
                if not isinstance(facts[profile_key], list):
                    unknowns.append("INVALID_PROFILE_FIELD:" + profile_key)
                elif not job.get(job_key):
                    unknowns.append("MISSING_REQUIREMENT:" + job_key)
                elif job[job_key] not in facts[profile_key]:
                    mismatch.append("HARD_MISMATCH:" + job_key)
        required_skills = job.get("required_skills")
        if not isinstance(required_skills, list) or not required_skills:
            unknowns.append("MISSING_REQUIRED_SKILLS")
        else:
            _string_list(required_skills)
            if isinstance(facts["skills"], list) and not set(required_skills).issubset(set(facts["skills"])):
                mismatch.append("HARD_MISMATCH:skills")
        if facts["remote_preference"] == "remote" and job.get("remote") is not True:
            mismatch.append("HARD_MISMATCH:remote")
        for fact_key, requirement in (("experience_years", "experience_years"), ("available_hours", "hours_per_week")):
            observed = job.get(requirement)
            if type(observed) is not int or observed < 0:
                unknowns.append("MISSING_REQUIREMENT:" + requirement)
            elif type(facts[fact_key]) is int and facts[fact_key] < observed:
                mismatch.append("HARD_MISMATCH:" + requirement)
        if facts["timezones"] is not None:
            if not isinstance(facts["timezones"], list) or not job.get("timezone"):
                unknowns.append("MISSING_TIMEZONE_COMPATIBILITY")
            elif job["timezone"] not in facts["timezones"]:
                mismatch.append("HARD_MISMATCH:timezone")
        pay_floor, _ = _fact(profile, "pay_floor", now)
        salary_known = type(job.get("pay_min")) is int
        if pay_floor is not None:
            if type(pay_floor) is not int or not salary_known:
                unknowns.append("PAY_UNKNOWN")
            elif job.get("currency") != "USD" or job.get("pay_period") != "hour":
                unknowns.append("PAY_TERMS_INCOMPARABLE")
            elif job["pay_min"] < pay_floor:
                mismatch.append("HARD_MISMATCH:pay")
        if mismatch:
            status, score, reasons = "REJECTED", None, mismatch
        elif unknowns:
            status, score, reasons = "NEEDS_INPUT", None, unknowns
        else:
            # These are component weights, not a claim about hiring probability.
            score = 35 + 20 + 20 + 10 + (10 if salary_known else 0) + 5
            status, reasons = ("VERIFIED_MATCH" if score >= 75 else "RESEARCH_ONLY"), ["HARD_CONSTRAINTS_PASSED"]
        decisions.append({"id": record_id, "status": status, "reasons": sorted(set(reasons)), "score": score,
                          "salary_status": "STATED" if salary_known else "UNKNOWN",
                          "evidence_refs": [v["id"] for v in job.get("evidence", []) if isinstance(v, dict) and "id" in v]})
        if status == "VERIFIED_MATCH" and not artifacts:
            artifacts.append(_packet(profile, "A1", record_id,
                                      [("skills", "Approved skills: {value}."), ("experience_years", "User-confirmed experience: {value} years.")], now))
    return _result("A1", "MATCH_REVIEW", decisions, artifacts, profile_unknowns)


def _compare(value, operator, required):
    if value is None:
        return "UNKNOWN"
    if operator == "eq":
        return "PASS" if type(value) is type(required) and value == required else "FAIL"
    if operator == "in" and isinstance(required, list):
        return "PASS" if value in required else "FAIL"
    if operator == "gte" and type(value) in (int, float) and type(required) in (int, float):
        return "PASS" if value >= required else "FAIL"
    return "UNKNOWN"


def _funding(context, now):
    profile, decisions, artifacts, seen = context.get("funding_profile"), [], [], set()
    for program in _records(context, "programs"):
        record_id = _label(program.get("id"))
        cycle = (_optional_text(program, "provider_key"), _optional_text(program, "cycle_id"))
        if cycle in seen:
            decisions.append({"id": record_id, "status": "DUPLICATE", "reasons": ["ALREADY_EVALUATED"]})
            continue
        seen.add(cycle)
        safe, reason = _source_gate(program)
        if not safe:
            decisions.append({"id": record_id, "status": "MANUAL_REQUIRED", "reasons": [reason]})
            continue
        reasons, rules = _required_record_fields(program, ("provider_key", "cycle_id")), []
        evidence_ok, evidence_reason = _evidence(program, now)
        if not evidence_ok:
            reasons.append(evidence_reason)
        deadline = program.get("deadline_at")
        deadline_status = "VERIFIED" if deadline and program.get("timezone_verified") is True else "UNKNOWN"
        if deadline_status == "UNKNOWN":
            reasons.append("DEADLINE_TIME_OR_ZONE_UNKNOWN")
        elif _instant(deadline) <= now:
            reasons.append("DEADLINE_PASSED")
        if not isinstance(program.get("fees_cents"), int) or isinstance(program.get("fees_cents"), bool):
            reasons.append("FEES_UNKNOWN")
        elif program["fees_cents"] != 0:
            reasons.append("FEE_REQUIRES_MANUAL_REVIEW")
        eligibility = program.get("eligibility_rules", [])
        if not isinstance(eligibility, list) or not eligibility or len(eligibility) > 20:
            reasons.append("MISSING_ELIGIBILITY_RULES")
            eligibility = []
        for rule in eligibility:
            if not isinstance(rule, dict):
                raise RoleInputError("INVALID_ELIGIBILITY_RULE")
            name = _label(rule.get("fact"))
            value, fact_reason = _fact(profile, name, now)
            outcome = "UNKNOWN" if fact_reason else _compare(value, rule.get("operator"), rule.get("required"))
            if not rule.get("evidence_ref"):
                outcome = "UNKNOWN"
            rules.append({"fact": name, "result": outcome, "reason": fact_reason or "COMPARISON:" + outcome,
                          "evidence_ref": rule.get("evidence_ref")})
        if any(rule["result"] == "FAIL" for rule in rules):
            status = "INELIGIBLE"
        elif "DEADLINE_PASSED" in reasons:
            status = "CLOSED"
        elif reasons or any(rule["result"] == "UNKNOWN" for rule in rules):
            status = "NEEDS_INPUT"
        else:
            status = "VERIFIED_ELIGIBLE"
        if program.get("authorship_rule") in ("applicant_only", "academic_assessment"):
            reasons.append("AUTHORSHIP_MANUAL_STEP")
        decisions.append({"id": record_id, "status": status, "eligibility": rules, "reasons": reasons,
                          "deadline_raw": program.get("deadline_raw"), "deadline_status": deadline_status,
                          "award_state": "NOT_AWARDED"})
        if status == "VERIFIED_ELIGIBLE" and not artifacts:
            if program.get("authorship_rule") in ("applicant_only", "academic_assessment"):
                artifacts.append({"record_id": record_id, "status": "MANUAL_REQUIRED", "kind": "CHECKLIST",
                                  "items": ["Applicant completes original narrative", "Applicant reviews obligations"], "demo": True})
            else:
                artifacts.append(_packet(profile, "A2", record_id, [("project_description", "Approved project: {value}.")], now))
    return _result("A2", "ELIGIBILITY_REVIEW", decisions, artifacts)


def _money(value):
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        raise RoleInputError("EXACT_DECIMAL_REQUIRED")
    try:
        result = Decimal(value)
    except InvalidOperation as exc:
        raise RoleInputError("INVALID_DECIMAL") from exc
    if not result.is_finite() or result < 0 or result > Decimal("1000000000"):
        raise RoleInputError("DECIMAL_OUT_OF_RANGE")
    return result


def _plan(plan, profile, now):
    record_id = _label(plan.get("id"))
    names = ("categories", "skills", "available_hours", "capital_ceiling", "max_loss", "fulfillment_capacity", "exclusions", "labor_hourly_value")
    facts, unknowns = _profile_values(profile, names, now)
    if unknowns:
        return {"id": record_id, "status": "HYPOTHESIS", "scope": "GENERAL_BRAINSTORM_ONLY", "research_complete": False,
                "reasons": unknowns, "profit_status": "UNVERIFIED", "realized_profit": None, "execution_authorized": False}
    safe, reason = _source_gate(plan)
    evidence_ok, evidence_reason = _evidence(plan, now)
    missing = []
    if not safe:
        missing.append(reason)
    if not evidence_ok:
        missing.append(evidence_reason)
    if plan.get("mechanism") not in ("price_arbitrage", "service_delivery", "value_added_business"):
        missing.append("MECHANISM_UNKNOWN")
    if plan.get("category") not in facts["categories"]:
        missing.append("OWNER_CATEGORY_NOT_PERMITTED")
    required_skills = plan.get("required_skills")
    if not isinstance(required_skills, list):
        missing.append("OWNER_SKILLS_NOT_VERIFIED")
    else:
        _string_list(required_skills)
        if not set(required_skills).issubset(set(facts["skills"])):
            missing.append("OWNER_SKILLS_NOT_VERIFIED")
    if type(plan.get("fulfillment_units")) is not int or plan["fulfillment_units"] < 1 or plan["fulfillment_units"] > facts["fulfillment_capacity"]:
        missing.append("OWNER_FULFILLMENT_CAPACITY_EXCEEDED")
    if not isinstance(plan.get("activities"), list):
        missing.append("OWNER_ACTIVITY_EXCLUSION")
    else:
        _string_list(plan["activities"])
        if set(plan["activities"]) & set(facts["exclusions"]):
            missing.append("OWNER_ACTIVITY_EXCLUSION")
    if not plan.get("demand_evidence_refs") or not plan.get("sourcing_evidence_refs"):
        missing.append("MISSING_DEMAND_OR_SOURCING_EVIDENCE")
    cost_names = ("acquisition", "platform_fees", "payment_fees", "shipping", "fulfillment", "refund_allowance", "chargeback_allowance", "subscriptions", "tool_cost", "tax_allowance")
    costs, cost_inputs = {}, plan.get("costs", {})
    if not isinstance(cost_inputs, dict):
        raise RoleInputError("COST_OBJECT_REQUIRED")
    for name in cost_names:
        item = cost_inputs.get(name)
        if not isinstance(item, dict) or "amount" not in item or not item.get("evidence_ref"):
            missing.append("MISSING_COST:" + name)
        else:
            costs[name] = _money(item["amount"])
    for field in ("unit_price", "labor_hours", "capital_required", "cash_exposure"):
        if plan.get(field) is None:
            missing.append("MISSING_INPUT:" + field)
    if plan.get("currency") != "USD":
        missing.append("CURRENCY_NOT_SUPPORTED_BY_FIXTURE")
    if plan.get("compatible_terms") is not True:
        missing.append("INCOMPATIBLE_OR_UNKNOWN_TERMS")
    buy, sell = plan.get("buy_terms"), plan.get("sell_terms")
    term_keys = ("product", "quantity", "market", "condition", "delivery_terms", "currency")
    if not isinstance(buy, dict) or not isinstance(sell, dict):
        missing.append("MATCHED_QUOTE_TERMS_MISSING")
    else:
        if any(key not in buy or key not in sell or buy[key] != sell[key] for key in term_keys):
            missing.append("MATCHED_QUOTE_TERMS_INCOMPATIBLE")
        for terms in (buy, sell):
            if terms.get("available") is not True or not terms.get("evidence_ref"):
                missing.append("QUOTE_AVAILABILITY_UNVERIFIED")
            try:
                if _instant(terms.get("observed_at")) > now or _instant(terms.get("expires_at")) <= now:
                    missing.append("QUOTE_STALE")
            except RoleInputError:
                missing.append("QUOTE_TIME_UNKNOWN")
    for permission in ("counterparty_verified", "fulfillment_verified", "returns_verified", "rights_verified", "licenses_verified", "platform_use_permitted"):
        if plan.get(permission) is not True:
            missing.append("REVIEW_BLOCKER:" + permission)
    for step in ("validation_steps", "success_criteria", "stop_conditions", "manual_steps"):
        if not isinstance(plan.get(step), list) or not plan[step]:
            missing.append("MISSING_VALIDATION:" + step)
    if plan.get("price_evidence_type") != "executable_terms":
        missing.append("PRICE_IS_NOT_EXECUTABLE_SALE_EVIDENCE")
    economics = None
    if all(v in plan and plan[v] is not None for v in ("unit_price", "labor_hours", "capital_required", "cash_exposure")) and len(costs) == len(cost_names):
        price = _money(plan["unit_price"])
        cash_cost = sum(costs.values(), Decimal(0))
        labor = _money(plan["labor_hours"]) * _money(facts["labor_hourly_value"])
        cash_margin, adjusted = price - cash_cost, price - cash_cost - labor
        downside = price * Decimal("0.9") - cash_cost * Decimal("1.1") - labor
        economics = {"currency": "USD", "unit_price": str(price), "cash_cost": str(cash_cost),
                     "tax_allowance_status": "UNVERIFIED_ESTIMATE", "labor_cost": str(labor),
                     "cash_contribution": str(cash_margin), "labor_adjusted_margin": str(adjusted),
                     "downside_margin": str(downside), "downside_assumption": "PRICE_MINUS_10_PERCENT_COST_PLUS_10_PERCENT",
                     "break_even_units": None if adjusted <= 0 else "1",
                     "break_even_basis": "ALL_DECLARED_COSTS_ALLOCATED_PER_FULFILLED_UNIT_NO_UNDECLARED_FIXED_COSTS",
                     "basis": "ESTIMATE_NOT_REALIZED_PROFIT"}
        if _money(plan["capital_required"]) > _money(facts["capital_ceiling"]) or _money(plan["cash_exposure"]) > _money(facts["max_loss"]):
            missing.append("OWNER_EXPOSURE_LIMIT_EXCEEDED")
        if _money(plan["labor_hours"]) > _money(facts["available_hours"]):
            missing.append("OWNER_TIME_LIMIT_EXCEEDED")
        if adjusted <= 0:
            missing.append("MARGIN_ERASED_BY_FULL_COSTS")
    quality_blockers = [r for r in missing if r != "MARGIN_ERASED_BY_FULL_COSTS"]
    complete = not quality_blockers
    if complete and "MARGIN_ERASED_BY_FULL_COSTS" in missing:
        status = "REJECTED_AFTER_RESEARCH"
    elif missing:
        status = "NEEDS_INPUT"
    elif plan.get("mechanism") == "price_arbitrage":
        status = "VERIFIED_SPREAD"
    else:
        status = "RESEARCHED_HYPOTHESIS"
    return {"id": record_id, "status": status, "research_complete": complete, "reasons": missing,
            "unit_economics": economics, "profit_status": "UNVERIFIED", "realized_profit": None,
            "execution_authorized": False, "next_step": "OWNER_REVIEW_OR_MANUAL_VALIDATION",
            "profile_version": profile.get("version"), "mechanism": plan.get("mechanism")}


def _radar(context, now):
    offer, profile = context.get("offer_profile"), context.get("arbitrage_profile")
    offer_values, offer_unknown = _profile_values(offer, ("service", "buyer_types", "regions", "delivery_capacity", "exclusions", "proof"), now)
    leads, seen = [], set()
    for lead in _records(context, "leads"):
        record_id = _label(lead.get("id"))
        dedup = _optional_text(lead, "source_record_id") or _optional_text(lead, "url", maximum=4096)
        if dedup in seen:
            leads.append({"id": record_id, "status": "DUPLICATE", "reasons": ["ALREADY_EVALUATED"]})
            continue
        seen.add(dedup)
        safe, reason = _source_gate(lead)
        valid, evidence_reason = _evidence(lead, now)
        reasons = list(offer_unknown) + _required_record_fields(lead, ("source_record_id", "requested_service", "buyer_type", "region"))
        if not safe:
            reasons.append(reason)
        if not valid:
            reasons.append(evidence_reason)
        if lead.get("refuses_contact") is True:
            reasons.append("EXPLICIT_NO_CONTACT")
        if offer_values["service"] is not None and lead.get("requested_service") != offer_values["service"]:
            reasons.append("OFFER_MISMATCH")
        if offer_values["regions"] is not None and lead.get("region") not in offer_values["regions"]:
            reasons.append("REGION_MISMATCH")
        if offer_values["buyer_types"] is not None and lead.get("buyer_type") not in offer_values["buyer_types"]:
            reasons.append("BUYER_TYPE_MISMATCH")
        if offer_values["exclusions"] is not None and lead.get("requested_service") in offer_values["exclusions"]:
            reasons.append("OWNER_OFFER_EXCLUSION")
        if offer_values["delivery_capacity"] is not None and type(lead.get("required_capacity")) is int and lead["required_capacity"] > offer_values["delivery_capacity"]:
            reasons.append("CAPACITY_MISMATCH")
        if reasons:
            status, score = ("NEEDS_INPUT" if offer_unknown or any(r.startswith("MISSING_RECORD_FIELD:") for r in reasons) else "REJECTED"), None
        else:
            intent = {"hire_request": 35, "recommendation_request": 25, "keyword": 5}.get(_optional_text(lead, "intent"), 0)
            published = _instant(lead["published_at"]) if lead.get("published_at") else None
            age = now - published if published is not None else None
            fresh = age is not None and timedelta(0) <= age <= timedelta(days=14)
            timing = _instant(lead["need_by"]) - now if lead.get("need_by") else None
            near = timing is not None and timedelta(0) <= timing <= timedelta(days=30)
            score = intent + 25 + (15 if fresh and near else 0) + 15 + 10
            if age is not None and (age < timedelta(0) or age > timedelta(days=30)):
                status = "STALE"
                reasons.append("SOURCE_TIMING_STALE_OR_INVALID")
            elif intent >= 30 and score >= 80 and fresh and near and lead.get("direct_request") is True:
                status = "HOT"
            elif intent >= 20 and score >= 60:
                status = "WARM"
            else:
                status = "COLD"
        leads.append({"id": record_id, "status": status, "score": score, "reasons": reasons,
                      "budget_status": "STATED" if lead.get("budget_stated") is True else "UNKNOWN",
                      "authority_status": "STATED" if lead.get("authority_stated") is True else "UNKNOWN",
                      "contact_authorized": False})
    plans = [_plan(plan, profile, now) for plan in _records(context, "plans")]
    counters = {"qualified_leads": sum(v["status"] in ("WARM", "HOT") for v in leads),
                "idea_hypotheses": sum(v["status"] == "HYPOTHESIS" for v in plans),
                "researched_candidate_plans": sum(v["research_complete"] for v in plans),
                "rejected_after_research": sum(v["status"] == "REJECTED_AFTER_RESEARCH" for v in plans),
                "verified_spreads": sum(v["status"] == "VERIFIED_SPREAD" for v in plans),
                "approved_validation_tests": 0, "attempted_validation_tests": 0,
                "verified_outcomes": 0, "verified_profit": None}
    return _result("A3", "ARBITRAGE_RESEARCH", leads + plans, blockers=offer_unknown,
                   leads=leads, plans=plans, track_counts=counters,
                   working_allocation={"lead_percent": 70, "plan_percent": 30, "additional_allowance": False})


_METRIC_KINDS = {"candidate", "qualified_lead", "draft_ready", "approved", "attempted", "confirmed", "unknown", "rejected", "hypothesis", "researched_plan", "rejected_after_research", "verified_spread", "validation_approved", "validation_attempted", "verified_outcome", "daily_digest"}


def aggregate_metrics(events):
    """Only verifier-produced records count; display events and replay do not."""
    _json_data(events)
    if not isinstance(events, list) or len(events) > 1000:
        raise RoleInputError("BOUNDED_METRIC_LIST_REQUIRED")
    counts, seen, results_seen, blockers = {}, set(), set(), []
    for event in events:
        if not isinstance(event, dict) or not isinstance(event.get("role_id"), str) or event["role_id"] not in ROLES:
            raise RoleInputError("INVALID_METRIC_EVENT")
        event_id = _label(event.get("event_id"))
        if event_id in seen:
            continue
        seen.add(event_id)
        if event.get("producer") != "trusted_verifier" or event.get("demo") is not False:
            blockers.append("UNVERIFIED_OR_DEMO_METRIC_EXCLUDED")
            continue
        kind = _optional_text(event, "kind")
        if kind not in _METRIC_KINDS:
            blockers.append("UNKNOWN_METRIC_EXCLUDED")
            continue
        result_id = event.get("result_id")
        if not isinstance(result_id, str) or not result_id:
            blockers.append("MISSING_UNIQUE_RESULT_EXCLUDED")
            continue
        result_key = (event["role_id"], kind, result_id)
        if result_key in results_seen:
            continue
        results_seen.add(result_key)
        if kind in ("confirmed", "verified_outcome") and not event.get("receipt_ref"):
            blockers.append("MISSING_RECEIPT_EXCLUDED")
            continue
        counts.setdefault(event["role_id"], {})
        counts[event["role_id"]][kind] = counts[event["role_id"]].get(kind, 0) + 1
    return counts, sorted(set(blockers))


def revenue_metrics(records, cost=None, attributable_benefit=None):
    """Optional imported evidence only; forecasts/grants/salary never become MRR."""
    _json_data(records)
    if not isinstance(records, list) or len(records) > MAX_RECORDS:
        raise RoleInputError("BOUNDED_MONEY_RECORDS_REQUIRED")
    mrr, unknowns = Decimal(0), []
    for record in records:
        if not isinstance(record, dict):
            raise RoleInputError("INVALID_MONEY_RECORD")
        if record.get("kind") != "active_recurring_arrangement":
            continue
        if record.get("verified") is not True or not record.get("evidence_ref") or record.get("currency") != "USD":
            unknowns.append("RECURRING_RECORD_NOT_VERIFIED")
            continue
        amount = _money(record.get("amount"))
        if record.get("period") == "annual":
            amount /= Decimal(12)
        elif record.get("period") != "monthly":
            unknowns.append("RECURRING_PERIOD_UNSUPPORTED")
            continue
        mrr += amount
    roi = None
    if cost is not None and attributable_benefit is not None:
        denominator = _money(cost)
        if denominator != 0:
            roi = str((_money(attributable_benefit) - denominator) / denominator)
    return {"currency": "USD", "mrr": None if unknowns else str(mrr),
            "mrr_method": "VERIFIED_MONTHLY_PLUS_VERIFIED_ANNUAL_DIVIDED_BY_12",
            "roi": roi, "roi_basis": "EXPLICIT_INCLUDED_COSTS_ONLY", "unknowns": unknowns}


def _supervisor(context, now):
    # A4 accepts aggregates only. Private profiles/drafts are not copied out.
    counts, blockers = aggregate_metrics(context.get("metric_events", []))
    money = revenue_metrics(context.get("money_records", []), context.get("included_cost"), context.get("attributable_benefit"))
    health = context.get("health_state", "UNKNOWN")
    if health not in ("SAFE", "PAUSED", "UNKNOWN"):
        raise RoleInputError("UNKNOWN_HEALTH_STATE")
    if health != "SAFE":
        blockers.append("HEALTH_PREFLIGHT_REQUIRED")
    if context.get("unknown_actions", 0):
        blockers.append("RECONCILE_UNKNOWN_ACTIONS")
    if context.get("unknown_charges", 0):
        blockers.append("RECONCILE_UNKNOWN_CHARGES")
    recommendations = [{"code": code, "approval_needed": False, "operation": "REQUEST_REVIEW"} for code in sorted(set(blockers))[:3]]
    report = {"kind": "SUPERVISOR_DIGEST", "generation_mode": "DETERMINISTIC_DEMO", "numeric_facts": counts,
              "money": money, "recommendations": recommendations, "delivery_state": "SIMULATED_OUTBOX",
              "authority": ["READ_SANITIZED_METRICS", "PREPARE_REPORT", "REQUEST_REVIEW"], "policy_changes": []}
    return _result("A4", "REPORT_PREPARATION", [{"id": "demo-report", "status": "DRAFT_REPORT", "reasons": blockers}], [report], blockers)


def run_role(role_id, context):
    """Run one bounded offline task, never an unbounded agent/model loop."""
    if not isinstance(role_id, str) or role_id not in ROLES or not isinstance(context, dict):
        raise RoleInputError("UNKNOWN_ROLE_OR_CONTEXT")
    _json_data(context)
    try:
        encoded = json.dumps(context, allow_nan=False).encode("utf-8")
    except (TypeError, ValueError, RecursionError, UnicodeError) as exc:
        raise RoleInputError("JSON_DATA_ONLY") from exc
    if len(encoded) > MAX_CONTEXT_BYTES:
        raise RoleInputError("CONTEXT_TOO_LARGE")
    now = _instant(context.get("now"))
    try:
        return {"A1": _career, "A2": _funding, "A3": _radar, "A4": _supervisor}[role_id](deepcopy(context), now)
    except RoleInputError:
        raise
    except (TypeError, ValueError, KeyError, RecursionError, OverflowError, AttributeError) as exc:
        # Optional fields can never turn a malformed request into a broker crash.
        # The role functions are pure, so rejecting here has no partial effects.
        raise RoleInputError("INVALID_ROLE_DATA") from exc


def demo_contexts():
    """Synthetic fixtures; no profile fact or prospect describes the owner."""
    now, confirmed = "2026-10-26T16:00:00Z", "2026-10-25T16:00:00Z"
    def profile(values):
        return {"version": "SYNTHETIC-1", "facts": {k: {"value": v, "confirmed_at": confirmed,
                "artifact_ref": "fixture-fact-" + k, "allowed_outbound_use": True} for k, v in values.items()}}
    def evidence():
        return [{"id": "fixture-evidence-1", "observed_at": confirmed, "expires_at": "2026-11-01T16:00:00Z", "source_approved": True, "terms_verified": True}]
    base = {"url": "https://fixtures.example/opportunity", "source_category": "independent", "evidence": evidence()}
    job = {**base, "id": "job-match", "employer_key": "fictional-employer", "posting_id": "J1", "role_title": "Synthetic Python contract", "role_family": "engineering",
           "required_skills": ["Python"], "experience_years": 1, "remote": True, "location": "US", "employment_type": "contract",
           "hours_per_week": 10, "timezone": "America/New_York", "pay_min": 30, "currency": "USD", "pay_period": "hour"}
    career = {"now": now, "career_profile": profile({"role_families": ["engineering"], "skills": ["Python", "testing"], "experience_years": 2,
              "remote_preference": "remote", "permitted_locations": ["US"], "employment_types": ["contract"], "available_hours": 20,
              "timezones": ["America/New_York"]}),
              "jobs": [job, {**job, "id": "job-region-mismatch", "posting_id": "J2", "location": "CA"}, {**job, "id": "job-closed", "posting_id": "J3", "closed": True}]}
    program = {**base, "id": "funding-current", "provider_key": "fictional-foundation", "cycle_id": "2026-autumn", "deadline_raw": "November 1, 2026 at 12:00 Eastern",
               "deadline_at": "2026-11-01T17:00:00Z", "timezone_verified": True, "fees_cents": 0,
               "eligibility_rules": [{"fact": "residency", "operator": "eq", "required": "US", "evidence_ref": "fixture-rule-1"}]}
    funding = {"now": now, "funding_profile": profile({"residency": "US", "project_description": "a fictional neighborhood repair workshop"}),
               "programs": [program, {**program, "id": "funding-ineligible", "cycle_id": "2026-other", "eligibility_rules": [{"fact": "residency", "operator": "eq", "required": "CA", "evidence_ref": "fixture-rule-2"}]},
                            {**program, "id": "funding-unknown", "cycle_id": "2026-third", "eligibility_rules": [{"fact": "business_age", "operator": "gte", "required": 2, "evidence_ref": "fixture-rule-3"}]}]}
    plan = {**base, "id": "plan-cost-rejection", "mechanism": "price_arbitrage", "category": "digital services", "required_skills": ["testing"],
            "fulfillment_units": 1, "activities": ["manual validation"], "currency": "USD", "unit_price": "20", "labor_hours": "0.5", "capital_required": "10", "cash_exposure": "10",
            "demand_evidence_refs": ["fixture-demand"], "sourcing_evidence_refs": ["fixture-source"], "compatible_terms": True,
            "price_evidence_type": "executable_terms", "counterparty_verified": True, "fulfillment_verified": True, "returns_verified": True,
            "rights_verified": True, "licenses_verified": True, "platform_use_permitted": True,
            "validation_steps": ["Owner reviews a no-spend demand check"], "success_criteria": ["Matched written terms"],
            "stop_conditions": ["Any cost or permission uncertainty"], "manual_steps": ["Owner decides independently; no execution authorized"],
            "costs": {k: {"amount": v, "evidence_ref": "fixture-cost-" + k} for k, v in {"acquisition": "10", "platform_fees": "3", "payment_fees": "1", "shipping": "4", "fulfillment": "2", "refund_allowance": "2", "chargeback_allowance": "1", "subscriptions": "0", "tool_cost": "0", "tax_allowance": "1"}.items()}}
    quote = {"product": "synthetic digital service unit", "quantity": 1, "market": "US", "condition": "reviewed specification", "delivery_terms": "one unit within one week", "currency": "USD",
             "available": True, "evidence_ref": "fixture-quote", "observed_at": confirmed, "expires_at": "2026-11-01T16:00:00Z"}
    plan["buy_terms"], plan["sell_terms"] = deepcopy(quote), deepcopy(quote)
    lead = {**base, "id": "lead-current", "source_record_id": "fictional-post-1", "requested_service": "website testing", "buyer_type": "small business", "region": "US", "required_capacity": 1,
            "intent": "hire_request", "published_at": "2026-10-25T16:00:00Z", "need_by": "2026-11-02T16:00:00Z", "direct_request": True}
    radar = {"now": now, "offer_profile": profile({"service": "website testing", "buyer_types": ["small business"], "regions": ["US"], "delivery_capacity": 2, "exclusions": [], "proof": ["fixture-capability"]}),
             "arbitrage_profile": profile({"categories": ["digital services"], "skills": ["testing"], "available_hours": 4, "capital_ceiling": "20", "max_loss": "10", "fulfillment_capacity": 1, "exclusions": ["financial accounts"], "labor_hourly_value": "15"}),
             "leads": [lead, {**lead, "id": "lead-duplicate"}, {**lead, "id": "lead-keyword", "source_record_id": "fictional-post-2", "intent": "keyword"}], "plans": [plan]}
    supervisor = {"now": now, "health_state": "PAUSED", "unknown_actions": 1, "unknown_charges": 1,
                  "metric_events": [{"event_id": "fixture-event-1", "role_id": "A3", "kind": "qualified_lead", "producer": "trusted_verifier", "demo": True}],
                  "money_records": [{"kind": "pipeline_estimate", "amount": "5000", "currency": "USD"}], "included_cost": "0", "attributable_benefit": "0"}
    return deepcopy({"A1": career, "A2": funding, "A3": radar, "A4": supervisor})
