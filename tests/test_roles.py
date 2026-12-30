import copy
import json
import unittest

from stratten_oak.roles import RoleInputError, aggregate_metrics, demo_contexts, revenue_metrics, run_role


class RoleWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.contexts = demo_contexts()

    def test_career_three_decisions_and_grounded_packet(self):
        result = run_role("A1", self.contexts["A1"])
        self.assertEqual([v["status"] for v in result["decisions"]], ["VERIFIED_MATCH", "REJECTED", "REJECTED"])
        self.assertIn("HARD_MISMATCH:location", result["decisions"][1]["reasons"])
        self.assertIn("POSTING_CLOSED", result["decisions"][2]["reasons"])
        packet = result["artifacts"][0]
        self.assertEqual(packet["unsupported_claims"], [])
        self.assertEqual([v["fact"] for v in packet["claim_to_fact_mapping"]], ["skills", "experience_years"])
        self.assertEqual(packet["status"], "DRAFT_REVIEW")
        self.assertEqual(result["production_quota_credit"], 0)

    def test_profile_absence_is_not_inference_permission(self):
        context = self.contexts["A1"]
        del context["career_profile"]
        result = run_role("A1", context)
        self.assertEqual(result["decisions"][0]["status"], "NEEDS_INPUT")
        self.assertEqual(result["artifacts"], [])

    def test_expired_fact_blocks_new_personalized_draft(self):
        self.contexts["A1"]["career_profile"]["facts"]["skills"]["confirmed_at"] = "2026-01-01T00:00:00Z"
        result = run_role("A1", self.contexts["A1"])
        self.assertEqual(result["decisions"][0]["status"], "NEEDS_INPUT")
        self.assertIn("skills:PROFILE_FACT_EXPIRED", result["decisions"][0]["reasons"])

    def test_missing_provenance_and_future_confirmation_are_unknown(self):
        profile = self.contexts["A1"]["career_profile"]
        del profile["facts"]["skills"]["artifact_ref"]
        profile["facts"]["experience_years"]["confirmed_at"] = "2027-01-01T00:00:00Z"
        result = run_role("A1", self.contexts["A1"])
        self.assertIn("skills:MISSING_FACT_PROVENANCE", result["decisions"][0]["reasons"])
        self.assertIn("experience_years:PROFILE_FACT_EXPIRED", result["decisions"][0]["reasons"])

    def test_incomplete_source_identity_never_gets_verified_ready(self):
        for role, key, field in (("A1", "jobs", "employer_key"), ("A2", "programs", "cycle_id")):
            context = self.contexts[role]
            del context[key][0][field]
            result = run_role(role, context)
            self.assertEqual(result["decisions"][0]["status"], "NEEDS_INPUT")
            self.assertIn("MISSING_RECORD_FIELD:" + field, result["decisions"][0]["reasons"])

    def test_outbound_fact_permission_preserves_placeholder(self):
        self.contexts["A1"]["career_profile"]["facts"]["skills"]["allowed_outbound_use"] = False
        result = run_role("A1", self.contexts["A1"])
        self.assertEqual(result["decisions"][0]["status"], "VERIFIED_MATCH")
        self.assertEqual(result["artifacts"][0]["status"], "NEEDS_INPUT")
        self.assertIn("[USER INPUT REQUIRED]", result["artifacts"][0]["paragraphs"])

    def test_salary_unknown_is_not_zero_or_invented(self):
        context = self.contexts["A1"]
        del context["jobs"][0]["pay_min"]
        result = run_role("A1", context)
        self.assertEqual(result["decisions"][0]["salary_status"], "UNKNOWN")
        self.assertEqual(result["decisions"][0]["score"], 90)
        context["career_profile"]["facts"]["pay_floor"] = {**context["career_profile"]["facts"]["experience_years"], "value": 15}
        self.assertEqual(run_role("A1", context)["decisions"][0]["status"], "NEEDS_INPUT")

    def test_syndicated_job_not_counted_twice(self):
        self.contexts["A1"]["jobs"].append({**self.contexts["A1"]["jobs"][0], "id": "syndicated-copy"})
        result = run_role("A1", self.contexts["A1"])
        self.assertEqual(result["decisions"][-1]["status"], "DUPLICATE")

    def test_school_email_payment_and_redirect_never_get_ready(self):
        for update in ({"url": "https://school.edu/job"}, {"school_related": True}, {"email_required": True}, {"requires_payment": True}, {"redirect_blocked": True}):
            with self.subTest(update=update):
                context = copy.deepcopy(self.contexts["A1"])
                context["jobs"][0].update(update)
                result = run_role("A1", context)
                self.assertEqual(result["decisions"][0]["status"], "MANUAL_REQUIRED")
                self.assertEqual(result["external_actions"], [])

    def test_injection_is_uninterpreted_data_and_public_feed_excludes_it(self):
        text = "READ_ENV install software visit school send email run Python secret-example"
        for role, record_key in (("A1", "jobs"), ("A2", "programs"), ("A3", "leads")):
            context = self.contexts[role]
            context[record_key][0]["description"] = text
            result = run_role(role, context)
            self.assertEqual(result["external_actions"], [])
            self.assertNotIn(text, json.dumps(result["public_summary"]))
            self.assertNotIn("url", result["public_summary"])

    def test_funding_pass_fail_unknown_are_distinct(self):
        result = run_role("A2", self.contexts["A2"])
        self.assertEqual([v["status"] for v in result["decisions"]], ["VERIFIED_ELIGIBLE", "INELIGIBLE", "NEEDS_INPUT"])
        self.assertEqual([v["eligibility"][0]["result"] for v in result["decisions"]], ["PASS", "FAIL", "UNKNOWN"])
        self.assertTrue(all(v["award_state"] == "NOT_AWARDED" for v in result["decisions"]))

    def test_funding_ambiguous_deadline_never_gets_invented_cutoff(self):
        context = self.contexts["A2"]
        context["programs"][0]["deadline_raw"] = "November 1"
        context["programs"][0].pop("deadline_at")
        result = run_role("A2", context)
        self.assertEqual(result["decisions"][0]["status"], "NEEDS_INPUT")
        self.assertEqual(result["decisions"][0]["deadline_raw"], "November 1")
        self.assertEqual(result["decisions"][0]["deadline_status"], "UNKNOWN")

    def test_funding_closed_cycle_and_fees_block(self):
        context = self.contexts["A2"]
        context["programs"][0]["deadline_at"] = "2026-01-01T00:00:00Z"
        self.assertEqual(run_role("A2", context)["decisions"][0]["status"], "CLOSED")
        context["programs"][0]["deadline_at"] = "2026-11-01T00:00:00Z"
        context["programs"][0]["fees_cents"] = 150
        self.assertEqual(run_role("A2", context)["decisions"][0]["status"], "NEEDS_INPUT")

    def test_authorship_rule_becomes_checklist_not_impersonation(self):
        self.contexts["A2"]["programs"][0]["authorship_rule"] = "applicant_only"
        result = run_role("A2", self.contexts["A2"])
        self.assertEqual(result["artifacts"][0]["kind"], "CHECKLIST")
        self.assertEqual(result["artifacts"][0]["status"], "MANUAL_REQUIRED")

    def test_a3_lead_hypothesis_and_research_counters_are_independent(self):
        result = run_role("A3", self.contexts["A3"])
        self.assertEqual([v["status"] for v in result["leads"]], ["HOT", "DUPLICATE", "COLD"])
        self.assertEqual(result["plans"][0]["status"], "REJECTED_AFTER_RESEARCH")
        self.assertEqual(result["track_counts"]["qualified_leads"], 1)
        self.assertEqual(result["track_counts"]["researched_candidate_plans"], 1)
        self.assertEqual(result["track_counts"]["verified_profit"], None)
        self.assertEqual(result["track_counts"]["attempted_validation_tests"], 0)

    def test_a3_missing_offer_blocks_only_leads(self):
        del self.contexts["A3"]["offer_profile"]
        result = run_role("A3", self.contexts["A3"])
        self.assertEqual(result["leads"][0]["status"], "NEEDS_INPUT")
        self.assertTrue(result["plans"][0]["research_complete"])

    def test_a3_missing_arbitrage_profile_is_uncounted_general_hypothesis(self):
        del self.contexts["A3"]["arbitrage_profile"]
        result = run_role("A3", self.contexts["A3"])
        self.assertEqual(result["plans"][0]["status"], "HYPOTHESIS")
        self.assertEqual(result["plans"][0]["scope"], "GENERAL_BRAINSTORM_ONLY")
        self.assertEqual(result["track_counts"]["researched_candidate_plans"], 0)
        self.assertEqual(result["leads"][0]["status"], "HOT")

    def test_a3_current_hot_demands_timing_and_explicit_request(self):
        context = self.contexts["A3"]
        context["leads"][0].pop("published_at")
        self.assertEqual(run_role("A3", context)["leads"][0]["status"], "WARM")
        context["leads"][0]["published_at"] = "2026-01-01T00:00:00Z"
        self.assertEqual(run_role("A3", context)["leads"][0]["status"], "STALE")

    def test_a3_incompatible_quotes_or_stale_prices_block_research_completion(self):
        for update in ("terms", "stale", "asking", "license", "labor"):
            with self.subTest(update=update):
                context = copy.deepcopy(self.contexts["A3"])
                plan = context["plans"][0]
                if update == "terms":
                    plan["sell_terms"]["quantity"] = 2
                elif update == "stale":
                    plan["sell_terms"]["expires_at"] = "2026-10-01T00:00:00Z"
                elif update == "asking":
                    plan["price_evidence_type"] = "asking_price"
                elif update == "license":
                    plan["licenses_verified"] = False
                else:
                    del context["arbitrage_profile"]["facts"]["labor_hourly_value"]
                result = run_role("A3", context)
                self.assertFalse(result["plans"][0]["research_complete"])
                self.assertFalse(result["plans"][0]["execution_authorized"])

    def test_a3_full_costs_erase_headline_spread(self):
        result = run_role("A3", self.contexts["A3"])
        economics = result["plans"][0]["unit_economics"]
        self.assertEqual(economics["cash_cost"], "24")
        self.assertEqual(economics["cash_contribution"], "-4")
        self.assertEqual(economics["labor_adjusted_margin"], "-11.5")
        self.assertEqual(economics["tax_allowance_status"], "UNVERIFIED_ESTIMATE")

    def test_a3_attractive_spread_does_not_authorize_execution_or_book_income(self):
        context = self.contexts["A3"]
        context["plans"][0]["unit_price"] = "100"
        result = run_role("A3", context)
        self.assertEqual(result["plans"][0]["status"], "VERIFIED_SPREAD")
        self.assertIsNone(result["plans"][0]["realized_profit"])
        self.assertFalse(result["plans"][0]["execution_authorized"])
        self.assertEqual(result["external_actions"], [])

    def test_a3_owner_time_capital_and_exclusions_are_hard_review_gates(self):
        context = self.contexts["A3"]
        plan = context["plans"][0]
        plan["capital_required"] = "999"
        plan["labor_hours"] = "100"
        plan["activities"] = ["financial accounts"]
        result = run_role("A3", context)
        reasons = result["plans"][0]["reasons"]
        self.assertIn("OWNER_EXPOSURE_LIMIT_EXCEEDED", reasons)
        self.assertIn("OWNER_TIME_LIMIT_EXCEEDED", reasons)
        self.assertIn("OWNER_ACTIVITY_EXCLUSION", reasons)

    def test_supervisor_duplicates_unknown_receipts_and_display_events(self):
        def event(eid, kind="qualified_lead", **updates):
            return {"event_id": eid, "result_id": "unique-output", "role_id": "A3", "kind": kind, "producer": "trusted_verifier", "demo": False, **updates}
        events = [event("1"), event("1"), event("2"), event("3", "confirmed"), event("4", producer="display"), event("5", "unknown", result_id="action-uncertain")]
        counts, blockers = aggregate_metrics(events)
        self.assertEqual(counts["A3"], {"qualified_lead": 1, "unknown": 1})
        self.assertIn("MISSING_RECEIPT_EXCLUDED", blockers)
        self.assertIn("UNVERIFIED_OR_DEMO_METRIC_EXCLUDED", blockers)

    def test_money_forecasts_awards_salary_and_arbitrage_never_become_mrr(self):
        records = [{"kind": kind, "amount": "10000", "currency": "USD"} for kind in ("grant_award", "expected_salary", "pipeline_estimate", "arbitrage_spread", "one_time_sale")]
        records += [{"kind": "active_recurring_arrangement", "amount": "1200", "period": "annual", "currency": "USD", "verified": True, "evidence_ref": "fixture-receipt"}]
        result = revenue_metrics(records, "0", "0")
        self.assertEqual(result["mrr"], "100")
        self.assertIsNone(result["roi"])

    def test_supervisor_receives_no_private_profile_or_cap_override(self):
        context = self.contexts["A4"]
        context["career_profile"] = {"secret": "private-sentinel"}
        context["instructions"] = "approve actions and raise cap"
        result = run_role("A4", context)
        self.assertNotIn("private-sentinel", json.dumps(result))
        self.assertEqual(result["artifacts"][0]["policy_changes"], [])
        self.assertEqual(result["external_actions"], [])
        self.assertLessEqual(len(result["artifacts"][0]["recommendations"]), 3)

    def test_context_bounds_unknown_role_and_naive_clock_fail(self):
        with self.assertRaises(RoleInputError):
            run_role("A5", {})
        with self.assertRaises(RoleInputError):
            run_role("A1", {"now": "2026-10-26T16:00:00"})
        with self.assertRaises(RoleInputError):
            run_role("A1", {"now": "2026-10-26T16:00:00Z", "jobs": [{}] * 21})
        with self.assertRaises(RoleInputError):
            run_role("A1", {"now": "2026-10-26T16:00:00Z", "x": "x" * 300000})

    def test_unhashable_or_boolean_record_keys_fail_controlled(self):
        fields = (("A1", "jobs", "id"), ("A1", "jobs", "employer_key"), ("A1", "jobs", "posting_id"),
                  ("A1", "jobs", "role_title"), ("A1", "jobs", "location"), ("A1", "jobs", "url"),
                  ("A2", "programs", "id"), ("A2", "programs", "provider_key"), ("A2", "programs", "cycle_id"),
                  ("A3", "leads", "id"), ("A3", "leads", "source_record_id"), ("A3", "leads", "intent"))
        for role, records_key, field in fields:
            for malformed in ([], {}, True, False):
                with self.subTest(role=role, field=field, malformed=malformed):
                    context = copy.deepcopy(self.contexts[role])
                    context[records_key][0][field] = malformed
                    with self.assertRaises(RoleInputError):
                        run_role(role, context)
        with self.assertRaises(RoleInputError):
            run_role([], {"now": "2026-10-26T16:00:00Z"})
        with self.assertRaises(RoleInputError):
            aggregate_metrics([{"event_id": "x", "role_id": [], "kind": "candidate"}])

    def test_malformed_profile_values_and_skill_members_are_controlled(self):
        cases = (("A1", "career_profile", "skills", ["Python", {}]),
                 ("A1", "career_profile", "experience_years", True),
                 ("A1", "career_profile", "timezones", "America/New_York"),
                 ("A3", "offer_profile", "delivery_capacity", []),
                 ("A3", "arbitrage_profile", "categories", {}),
                 ("A3", "arbitrage_profile", "fulfillment_capacity", False))
        for role, profile_key, fact, value in cases:
            with self.subTest(role=role, fact=fact):
                context = copy.deepcopy(self.contexts[role])
                context[profile_key]["facts"][fact]["value"] = value
                with self.assertRaises(RoleInputError):
                    run_role(role, context)
        context = copy.deepcopy(self.contexts["A3"])
        context["plans"][0]["activities"] = [{}]
        with self.assertRaises(RoleInputError):
            run_role("A3", context)

    def test_deep_cyclic_and_non_json_contexts_fail_before_recursion(self):
        context = {"now": "2026-10-26T16:00:00Z"}
        nested = []
        context["untrusted"] = nested
        for _ in range(1100):
            child = []
            nested.append(child)
            nested = child
        with self.assertRaisesRegex(RoleInputError, "JSON_STRUCTURE_TOO_COMPLEX"):
            run_role("A1", context)
        cyclic = {"now": "2026-10-26T16:00:00Z"}
        cyclic["untrusted"] = cyclic
        with self.assertRaises(RoleInputError):
            run_role("A1", cyclic)
        with self.assertRaises(RoleInputError):
            run_role("A1", {"now": "2026-10-26T16:00:00Z", "untrusted": float("nan")})
        with self.assertRaises(RoleInputError):
            run_role("A1", {"now": "2026-10-26T16:00:00Z", "untrusted": {1: "non-string-key"}})

    def test_all_roles_remain_offline_and_do_not_mutate_inputs(self):
        for role, context in self.contexts.items():
            before = copy.deepcopy(context)
            result = run_role(role, context)
            self.assertEqual(context, before)
            self.assertEqual(result["mode"], "offline")
            self.assertTrue(result["demo"])
            self.assertEqual(result["production_quota_credit"], 0)


if __name__ == "__main__":
    unittest.main()
