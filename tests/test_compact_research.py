import unittest
from copy import deepcopy
from decimal import Decimal

from modules.strategy_hermes.stage2.compact_research import (
    CONTRACT, _penetration_fields, _quote_fields, buy_order, compact_sector, expand_counter_refs,
)
from modules.strategy_hermes.stage2.research_facts import explanation, judgment_review
from modules.strategy_hermes.simulator import moment


class CompactResearch(unittest.TestCase):
    def test_weight_coverage_and_zero_overlap(self):
        weights = {"a": Decimal(".30"), "b": Decimal(".30"), "c": Decimal(".40")}
        returns = {"a": Decimal(".10")}
        half = _penetration_fields(weights, True, {"a", "b"}, True, returns, {"z"}, {})
        self.assertEqual(Decimal(half["matched_weighted_ret"]), Decimal(".1"))
        self.assertEqual(Decimal(half["rising_exposure_share"]), 1)
        self.assertEqual((half["active12_overlap_count"], Decimal(half["active12_overlap_weight"])), (0, 0))
        weak = _penetration_fields(weights, True, set(weights), True, returns, set(), {})
        self.assertTrue(all(value is None for value in weak.values()))
        partial = _penetration_fields(weights, False, {"a"}, True, returns, {"a"},
                                      {"upper_bound_status": "PROVEN", "max_possible_exposure": ".60"})
        self.assertEqual(Decimal(partial["matched_weighted_ret"]), Decimal(".1"))
        self.assertIsNone(partial["active12_overlap_count"])
        unknown = _penetration_fields(weights, False, {"a"}, True, returns, {"a"}, {})
        self.assertIsNone(unknown["matched_weighted_ret"])
        flat = _penetration_fields(weights, True, {"a"}, True, {"a": Decimal(0)}, {"a"}, {})
        self.assertEqual(Decimal(flat["matched_weighted_ret"]), 0)
        self.assertEqual(Decimal(flat["rising_exposure_share"]), 0)

    def test_previous_close_can_stand_alone_and_future_quote_is_excluded(self):
        cutoff = moment("2026-11-24T14:05:00+08:00")
        row = dict(observed_at="2026-11-24T14:04:00+08:00", pre_close_cny="1", source="source")
        self.assertEqual(_quote_fields(row, cutoff, "2026-11-24", None),
                         dict(prev_close="1", etf_pct_chg=None))
        row["price_cny"] = "1"
        self.assertEqual(_quote_fields(row, cutoff, "2026-11-24", None)["etf_pct_chg"], "0")
        row["observed_at"] = "2026-11-24T14:05:01+08:00"
        self.assertEqual(_quote_fields(row, cutoff, "2026-11-24", None),
                         dict(prev_close=None, etf_pct_chg=None))

    def test_aliases_and_provenance_are_scoped_and_frozen(self):
        base = dict(observed_at="2026-11-24T06:04:00+00:00", source="quotes", membership_as_of="2026-11-23")
        stocks = [dict(base, ref="stock:x", code="600001.SH", batch="a"),
                  dict(base, ref="stock:y", code="600002.SH", batch="b")]
        sector = dict(stock_ref_aliases={"s001": "stock:x", "s002": "stock:y"}, stock_evidence=stocks,
                      current=[{"ref": "board"}], previous=[], facts={"breadth": {"batch": "raw"}})
        source = deepcopy(sector)
        compact = compact_sector(sector)
        self.assertEqual(sector, source)
        self.assertNotIn("stock_ref_aliases", compact)
        self.assertEqual([row["meta"] for row in compact["stock_evidence"]], [0, 1])
        self.assertEqual(compact["stock_evidence"][0]["observed_at"], "14:04:00")
        self.assertEqual([row["batch"] for row in compact["stock_evidence_meta"]], ["a", "b"])
        raw = {"research": {"counter_evidence_refs": ["s001", "board", "s003", "stock:y"]}}
        self.assertEqual(expand_counter_refs(raw, sector)["research"]["counter_evidence_refs"],
                         ["stock:x", "board", None, None])
        self.assertEqual(raw["research"]["counter_evidence_refs"][0], "s001")

    def test_program_numbers_survive_projection_without_ai_references(self):
        facts = {
            "sector_return": {"scope": "SECTOR", "text": "板块+1.00%"},
            "etf_exposure_588100_SH": {"scope": "ETF_SECTOR", "text": "暴露20.00%"},
            "etf_quote_588100_SH": {"scope": "ETF_QUOTE", "text": "参考价1.025元"},
            "stock_600001_SH": {"scope": "STOCK", "text": "涨跌-1.30%"},
        }
        evidence = dict(numeric_contract=CONTRACT, current=[{}], fact_catalog=facts)
        self.assertEqual(judgment_review({"fact_refs": ["etf_quote_588100_SH"]}, evidence),
                         ["FACT_REFERENCES_INVALID"])
        decision = {"fact_refs": ["sector_return"]}
        self.assertEqual(judgment_review(decision, evidence), [])
        shown = explanation(decision, evidence, None, etfs=["588100.SH"], stocks=["600001.SH"])
        self.assertEqual(shown["program_facts"], list(facts.values())[1:])
        self.assertEqual(shown["fact_refs"], ["sector_return"])

    def test_unselected_display_subjects_use_frozen_facts(self):
        catalog = {
            "etf_exposure_159176_SZ": {"scope": "ETF_SECTOR", "text": "家电暴露87.95%"},
            "etf_exposure_512480_SH": {"scope": "ETF_SECTOR", "text": "算力暴露37.28%"},
            "stock_000838_SZ": {"scope": "STOCK", "text": "涨跌+10.00%"},
        }
        evidence = dict(numeric_contract=CONTRACT, fact_catalog=catalog, display_subjects=dict(
            strongest="159176.SZ", held=["512480.SH"], lead_stock="000838.SZ"))
        result = explanation({"fact_refs": [], "etf_choices": []}, evidence, None)
        self.assertEqual(result["program_facts"], list(catalog.values()))
        self.assertEqual(result["fact_refs"], [])

    def test_observation_verification_and_support_survive_both_compaction_levels(self):
        from modules.strategy_hermes.stage2.native_rounds import _native_model_sector
        pair = dict(representativeness_status="BROAD_SECTOR_UNATTRIBUTED", known_exposure=".8",
                    max_possible_exposure=".8", upper_bound_status="PROVEN", exposure_tier="CORE",
                    reason_codes=["BROAD_SECTOR_UNATTRIBUTED"])
        watch = dict(etf="588260.SH", representativeness=pair, rule={"verified": False},
                     execution_eligibility="PENDING", execution_reasons=["PRODUCT_RULE_UNVERIFIED"])
        support = dict(etf="588260.SH", family_id="chip", source_sector_ids=["a", "b"],
                       phase_basis="PREPARED_STATIC", direction_conflicts=[], source_fact_refs=["internal"])
        evidence = dict(numeric_contract=CONTRACT, stock_ref_aliases={}, facts={"breadth": {}},
                        fact_catalog={}, etf_options=dict(products=[], observation_products=[watch],
                                                          support_facts=[support]))
        for brief in (1, 2):
            result = _native_model_sector(evidence, brief=brief)["etf_options"]
            entry, = result["observation_products"]
            self.assertEqual(entry["execution_reasons"], watch["execution_reasons"])
            self.assertEqual(entry["execution_eligibility"], "PENDING")
            self.assertEqual(entry["representativeness"]["representativeness_status"], pair["representativeness_status"])
            self.assertEqual(result["support_facts"], [{k:v for k,v in support.items() if k != "source_fact_refs"}])

    def test_buy_priority_is_global_and_fallback_keeps_submission_order(self):
        decisions = {"a": {"buy_priority": 2}, "b": {"buy_priority": 2},
                     "c": {"buy_priority": True}, "d": {"buy_priority": 3}, "e": {}, "f": {"buy_priority": 1},
                     "g": {"buy_priority": 3}}
        choices = {sid: ["588100.SH"] for sid in decisions if sid != "g"}
        order, warnings = buy_order(decisions, choices)
        self.assertEqual(order, ["f", "d", "a", "b", "c", "e"])
        self.assertEqual(warnings, {"a": "BUY_PRIORITY_DUPLICATE", "b": "BUY_PRIORITY_DUPLICATE",
                                    "c": "BUY_PRIORITY_INVALID", "e": "BUY_PRIORITY_MISSING"})
