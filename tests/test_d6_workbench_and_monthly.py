"""Tests for D6 rule tracking dual calibers, three-column non-summing summary, and monthly advice."""
from datetime import date
from decimal import Decimal
import unittest

from modules.strategy_hermes import restriction_impacts as ri, rule_configuration as rc
from tools import monthly_book


class D6WorkbenchAndMonthlyTests(unittest.TestCase):
    def test_catalog_and_rule_configuration_cover_entry_and_follow_rules(self):
        etf_rows = {r["rule_id"]: r for r in rc.catalog("etf")["rules"]}
        for rid in ("ENTRY_ANCHOR_CAP", "ENTRY_WAIT_RECOVERY", "ENTRY_HIGH_VWAP", "ENTRY_PULSE_SUPPORT"):
            self.assertIn(rid, etf_rows)
            self.assertEqual(etf_rows[rid]["config"]["editor"], "policy")
            self.assertEqual(etf_rows[rid]["config"]["group"], "entry_guard")
        for rid in ("FOLLOW_BASE_POSITION", "FOLLOW_TRANCHE_LIMIT", "FOLLOW_CANCEL_PENDING"):
            self.assertIn(rid, etf_rows)
            self.assertEqual(etf_rows[rid]["config"]["editor"], "fixed")
            self.assertIn("跟单", etf_rows[rid]["config"]["note"])

    def test_single_opportunity_dedup_and_dual_caliber_split(self):
        # Multiple wait frames for the same opportunity_id must only count once.
        opps = [
            {
                "opportunity_id": "opp-515980-01",
                "trade_date": "2026-12-31",
                "etf": "515980.SH",
                "trial_group": "SHADOW",
                "status": "WAIT_ENTRY_PRICE",
                "would_block": True,
                "resolved_at": "2026-12-31T09:41:20+08:00",
                "checks_count": 3,
            },
            {
                "opportunity_id": "opp-515980-01",
                "trade_date": "2026-12-31",
                "etf": "515980.SH",
                "trial_group": "SHADOW",
                "status": "EXPIRED",
                "would_block": True,
                "resolved_at": "2026-12-31T09:42:46+08:00",
                "checks_count": 18,
            },
            {
                "opportunity_id": "opp-512480-02",
                "trade_date": "2026-12-31",
                "etf": "512480.SH",
                "trial_group": "ENFORCE",
                "status": "EXPIRED",
                "resolved_at": "2026-12-31T10:36:30+08:00",
                "checks_count": 10,
            },
            {
                "opportunity_id": "opp-512880-03",
                "trade_date": "2026-12-31",
                "etf": "512880.SH",
                "trial_group": "SHADOW",
                "status": "EXPIRED",
                "would_block": True,
                "resolved_at": "2026-12-31T13:07:00+08:00",
                "checks_count": 5,
            },
        ]
        actuals = {"opp-515980-01": {"net_pnl_cny": "-300.00"}}
        sims = {
            "opp-515980-01": {"sim_impact_cny": "280.00"},
            "opp-512480-02": {"counterfactual_impact_cny": "-120.50"},
        }
        res = ri.evaluate_entry_opportunities(
            opps, actual_fills=actuals, sim_outcomes=sims, portfolio_delta_cny="140.25"
        )
        self.assertEqual(res["unique_opportunities"], 3)
        by_id = {x["opportunity_id"]: x for x in res["opportunities"]}
        self.assertEqual(by_id["opp-515980-01"]["benchmark_caliber"], "LIVE_ACTUAL_BENCHMARK")
        self.assertEqual(by_id["opp-515980-01"]["live_actual_impact_cny"], "300.00")
        self.assertEqual(by_id["opp-515980-01"]["sim_standard_impact_cny"], "280.00")
        self.assertEqual(by_id["opp-515980-01"]["checks_count"], 18)
        self.assertEqual(by_id["opp-512480-02"]["benchmark_caliber"], "COUNTERFACTUAL_BOOK")
        self.assertEqual(by_id["opp-512480-02"]["counterfactual_impact_cny"], "-120.50")
        # Missing actual fill remains PENDING (None), never coerced to zero.
        self.assertIsNone(by_id["opp-512880-03"]["live_actual_impact_cny"])
        self.assertEqual(by_id["opp-512880-03"]["pending_reason"], "ACTUAL_FILL_MISSING")
        # Three columns explicitly non-summing and segregated by caliber.
        tc = res["three_columns"]
        self.assertTrue(tc["mutually_exclusive_do_not_sum"])
        self.assertEqual(tc["feature_net_contribution"]["value_cny"], "140.25")
        self.assertEqual(tc["single_rule_summary"]["shadow_live_actual"]["net_cny"], "300.00")
        self.assertEqual(tc["single_rule_summary"]["sim_standard"]["net_cny"], "280.00")
        self.assertEqual(tc["single_rule_summary"]["enforce_counterfactual"]["net_cny"], "-120.50")

    def test_monthly_review_recommendations_and_guard_reasons(self):
        self.assertIn("SKIP_ENTRY_WAIT_EXPIRED", monthly_book.GUARD_REASONS)
        self.assertIn("ENTRY_ANCHOR_CAP", monthly_book.GUARD_REASONS)
        self.assertEqual(ri.recommend_monthly_action({"trading_days": 15, "settled_triggers": 35, "portfolio_delta_cny": "100"}), "继续观察")
        self.assertEqual(ri.recommend_monthly_action({"trading_days": 22, "settled_triggers": 29, "portfolio_delta_cny": "100"}), "继续观察")
        self.assertEqual(ri.recommend_monthly_action({"trading_days": 22, "settled_triggers": 35, "portfolio_delta_cny": "100"}), "保留")
        self.assertEqual(ri.recommend_monthly_action({"trading_days": 22, "settled_triggers": 35, "portfolio_delta_cny": "100", "missed_on_strong_breadth": True}), "放宽")
        self.assertEqual(ri.recommend_monthly_action({"trading_days": 22, "settled_triggers": 35, "portfolio_delta_cny": "-50"}), "收紧")
        self.assertEqual(ri.recommend_monthly_action({"trading_days": 22, "settled_triggers": 35, "portfolio_delta_cny": "-50", "consecutive_negative_months": 2}), "回退")
        self.assertEqual(ri.recommend_monthly_action({"safety_fault": True, "trading_days": 22, "settled_triggers": 35, "portfolio_delta_cny": "500"}), "回退")


if __name__ == "__main__":
    unittest.main()
