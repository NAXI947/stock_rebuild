import unittest

from modules.strategy_hermes.stage2 import priority_guard
from modules.strategy_hermes.stage2.compact_research import finalize_buy_priority
from modules.strategy_hermes.stage2.octop_analyst import MAX_RESEARCH_SECTORS, research_sector_ids
from modules.strategy_hermes.stage2.research_contract import BUY_PRIORITY_CONTRACT, compact_instructions, skill_sha256
from modules.strategy_hermes.stage2.v22_inputs import published_event

AI = "AI_WITH_FACTS"


def context(board="0.0101", matched="0.012", rising="0.7", code="X"):
    return dict(facts=dict(board_return_ratio=board),
                etf_options=dict(products=[dict(etf=code, matched_weighted_ret=matched, rising_exposure_share=rising)]))


def research(text="广度与核心权重同步走强，载体同步", source=AI):
    return dict(source=source, qualitative_rationale=text)


class PriorityGuard(unittest.TestCase):
    def test_contradiction_ignores_denials(self):
        self.assertEqual(priority_guard.contradiction("板块由跌转涨，属修复性反弹而非主线增强"), "修复性")
        self.assertEqual(priority_guard.contradiction("广度改善，但ETF跟踪成分加权仍回落，载体未同步"), "载体未同步")
        self.assertIsNone(priority_guard.contradiction("资金温和承接，未见透支，载体同步"))
        self.assertIsNone(priority_guard.contradiction(None))

    def test_sector_level_reasons(self):
        cases = [
            ({}, research(), "PRIORITY_NOT_GIVEN"),
            ({"buy_priority": 1}, None, "RESEARCH_MISSING"),
            ({"buy_priority": 1}, research(source="PROGRAM_FACTS"), "RESEARCH_MISSING"),
            ({"buy_priority": 2}, research("由跌转涨但权重中军回落，属修复性反弹"), "RATIONALE_CONTRADICTION:修复性"),
        ]
        for decision, explanation, reason in cases:
            with self.subTest(reason=reason):
                flagged = priority_guard.evaluate("STRENGTHEN", decision, explanation, context(), ["X", "Z"])
                self.assertEqual(flagged, dict(sector=reason, etfs={}))
                self.assertEqual(priority_guard.demotion({"s": flagged}, "s", ["X", "Z"]), (reason, {}))

    def test_carrier_flags_demote_only_when_every_admitted_etf_is_flagged(self):
        decision, explanation = {"buy_priority": 1}, research()
        divergent = priority_guard.evaluate("NEW", decision, explanation, context(matched="-0.0122"), ["X"])
        self.assertEqual(divergent, dict(sector=None, etfs={"X": "CARRIER_DIVERGENT"}))
        self.assertEqual(priority_guard.demotion({"s": divergent}, "s", ["X"]),
                         ("CARRIER_DIVERGENT", {"X": "CARRIER_DIVERGENT"}))
        # Another admitted ETF without a flag keeps the sector's rank; the flag is kept as a note.
        self.assertEqual(priority_guard.demotion({"s": divergent}, "s", ["X", "Y"]), (None, {"X": "CARRIER_DIVERGENT"}))
        thin = priority_guard.evaluate("NEW", decision, explanation, context(rising="0.41"), ["X"])
        self.assertEqual(thin, dict(sector=None, etfs={"X": "CARRIER_BREADTH_LOW"}))
        self.assertIsNone(priority_guard.evaluate("NEW", decision, explanation, context(), ["X"]))
        self.assertIsNone(priority_guard.evaluate("NEW", decision, explanation,
                                                  context(matched=None, rising=None), ["X", "UNLISTED"]))

    def test_non_entry_phases_are_untouched(self):
        for phase in ("MAINTAIN", "WEAKEN", "RETREAT", "UNKNOWN", "EVENT_ONLY", "NOT_COVERED"):
            self.assertIsNone(priority_guard.evaluate(phase, {}, None, context(matched="-0.1"), ["X"]))


class DemotedPriorityOrder(unittest.TestCase):
    def finalize(self, guard, *, version=priority_guard.VERSION):
        octop = {"buy_priority_contract": BUY_PRIORITY_CONTRACT, "buy_priority_submitted": dict(a=1, b=2, c=3),
                 "etf_choices": dict(a=["A1", "A2"], b=["B"], c=["C"]), "buy_priority_guard": guard}
        if version:
            octop["buy_priority_guard_version"] = version
        sectors = {sid: {"phase": "STRENGTHEN", "state": "UP"} for sid in "abc"}
        candidates = {code: [{"sector_id": code[0].lower()}] for code in ("A1", "A2", "B", "C")}
        return finalize_buy_priority({"octop": octop}, sectors, candidates)["octop"]

    def test_demoted_sector_moves_to_the_tail_and_keeps_every_etf(self):
        guard = dict(a=dict(sector="RATIONALE_CONTRADICTION:透支", etfs={}),
                     b=dict(sector=None, etfs={"B": "CARRIER_DIVERGENT"}),
                     c=dict(sector=None, etfs={}))
        result = self.finalize(guard)
        self.assertEqual(result["buy_priority_order"], ["c", "a", "b"])
        self.assertEqual(result["buy_priority_etfs"], dict(a=["A1", "A2"], b=["B"], c=["C"]))
        self.assertEqual(result["buy_priority_demoted"], dict(a="RATIONALE_CONTRADICTION:透支", b="CARRIER_DIVERGENT"))
        self.assertEqual(result["buy_priority_warnings"], dict(a="PRIORITY_DEMOTED:RATIONALE_CONTRADICTION:透支",
                                                               b="PRIORITY_DEMOTED:CARRIER_DIVERGENT"))
        self.assertEqual(result["buy_priority_carrier_notes"], dict(b={"B": "CARRIER_DIVERGENT"}))

    def test_reports_frozen_before_the_guard_keep_their_order(self):
        guard = dict(a=dict(sector="PRIORITY_NOT_GIVEN", etfs={}))
        result = self.finalize(guard, version=None)
        self.assertEqual(result["buy_priority_order"], ["a", "b", "c"])
        self.assertNotIn("buy_priority_demoted", result)


class DemotedAccountChoices(unittest.TestCase):
    def test_demoted_sector_reaches_the_account_without_a_rank(self):
        cutoff = "2026-12-03T14:30:17+08:00"
        product = dict(rule=dict(verified=True, settlement_cycle="T+1", price_limit_ratio="0.1",
                                 scope="domestic_passive_sector"), trade_unit=100)
        option = lambda code: dict(etf=code, quote=dict(price_cny="1.000"))
        report = dict(id="r1", at="2026-12-03T14:31:00+08:00", data_as_of=cutoff, round_slot="14:30",
                      sectors=dict(a=dict(state="UP"), b=dict(state="UP")),
                      candidates={"X": [{"sector_id": "a"}], "Y": [{"sector_id": "b"}]},
                      input_meta=dict(mapping_version="m1", octop=dict(
                          market_snapshot_id="s1", input_cutoff=cutoff, buy_priority_order=["a", "b"],
                          buy_priority_warnings=dict(b="PRIORITY_DEMOTED:CARRIER_DIVERGENT"),
                          etf_choices=dict(a=["X"], b=["Y"]))))
        ctx = dict(cutoff=cutoff, mapping=dict(version="m1", products=dict(X=product, Y=product)),
                   request=dict(round_slot="14:30", trade_date="2026-12-03", market_snapshot_id="s1",
                                evidence=dict(a=dict(etf_options=dict(products=[option("X")])),
                                              b=dict(etf_options=dict(products=[option("Y")]))),
                                etf_pair_facts=dict(a=dict(X=dict(entry_allowed=True)), b=dict(Y=dict(entry_allowed=True)))))
        event = published_event(report, ctx, "RANGE_ROTATION", {})
        self.assertEqual([choice["etf"] for choice in event["choices"]], ["X", "Y"])
        self.assertEqual(event["sectors"]["a"].get("buy_priority"), 1)
        self.assertIsNone(event["sectors"]["b"].get("buy_priority"))


class RoundMxSwitch(unittest.TestCase):
    def test_rounds_skip_mx_unless_explicitly_enabled(self):
        import os
        from unittest.mock import patch
        from modules.strategy_hermes.stage2.octop_analyst import round_mx_query_enabled
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("HERMES_ROUND_MX_QUERY", None)
            self.assertFalse(round_mx_query_enabled())
        with patch.dict(os.environ, {"HERMES_ROUND_MX_QUERY": "on"}):
            self.assertTrue(round_mx_query_enabled())


class CompactReadyText(unittest.TestCase):
    def test_ready_text_states_that_priority_only_orders(self):
        text = compact_instructions()
        # The rules live in the OCTOP workspace skill; READY names the skill and contract, without a digest.
        self.assertNotIn(skill_sha256(), text)
        self.assertIn("a-share-hotspot-scout（version: scoped-facts-v2）", text)
        self.assertIn("仍可能买入", text)


class ResearchSectors(unittest.TestCase):
    def row(self, sid, *, held=False, pending=False, ready=False, active=False, ret="0.01"):
        products = [dict(etf=sid + ".SZ", execution_eligibility="READY" if ready else "BLOCKED")]
        return dict(sector_id=sid, current=[{"ref": sid}], held=held, pending_orders=[1] if pending else [],
                    prior_active=active, facts=dict(board_return_ratio=ret), etf_options=dict(products=products))

    def test_entry_capable_sectors_precede_plain_active_ones(self):
        rows = [self.row("plain-big", active=True, ret="0.09"), self.row("ready", ready=True),
                self.row("held", held=True), self.row("pending", pending=True)]
        self.assertEqual(research_sector_ids(rows), ["held", "pending", "ready", "plain-big"])
        many = [self.row(f"s{index:02d}", ready=True) for index in range(MAX_RESEARCH_SECTORS + 3)]
        self.assertEqual(len(research_sector_ids(many)), MAX_RESEARCH_SECTORS)


if __name__ == "__main__":
    unittest.main()
