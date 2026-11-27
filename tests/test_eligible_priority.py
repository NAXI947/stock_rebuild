import unittest

from modules.strategy_hermes.stage2.compact_research import finalize_buy_priority
from modules.strategy_hermes.stage2.research_contract import BUY_PRIORITY_CONTRACT


class EligiblePriority(unittest.TestCase):
    def rank(self, phases, selected, candidates, ranks, **extra):
        meta = {"octop": {"buy_priority_contract": BUY_PRIORITY_CONTRACT,
                          "buy_priority_submitted": ranks, "etf_choices": selected, **extra}}
        sectors = {s: {"phase": p, "state": "UP" if p in ("NEW", "STRENGTHEN") else "HOLD"}
                   for s, p in phases.items()}
        return finalize_buy_priority(meta, sectors, candidates)["octop"]

    def test_rank_only_explicit_ready_after_deduplication_and_review(self):
        phases = dict(a="NEW", b="STRENGTHEN", c="MAINTAIN", d="NEW", e="NEW")
        selected = dict(a=["A", "same-index"], b=["B"], c=["C"], d=["D"], e=["E"])
        candidates = {s.upper(): [{"sector_id":s}] for s in "abce"}
        result = self.rank(phases, selected, candidates, dict(a=2, b=1, c=1, d=2, e=1),
                           judgment_review={"e":"review"})
        self.assertEqual(result["buy_priority_etfs"], dict(a=["A"], b=["B"]))
        self.assertEqual(result["buy_priority_order"], ["b", "a"])
        self.assertEqual(result["buy_priority_warnings"], {})
        self.assertEqual(result["etf_choices"], selected)

    def test_fallback_order_only_for_eligible_duplicate_or_missing(self):
        result = self.rank(dict.fromkeys("abcd","NEW"), {s:[s] for s in "abcd"},
                           {s:[{"sector_id":s}] for s in "abcd"}, dict(a=2,b=2,c=1),
                           buy_priority_sector_order=list("dbca"))
        self.assertEqual(result["buy_priority_order"], list("cdba"))
        self.assertEqual(result["buy_priority_warnings"],
                         dict(a="BUY_PRIORITY_DUPLICATE", b="BUY_PRIORITY_DUPLICATE", d="BUY_PRIORITY_MISSING"))

    def test_four_maintain_and_no_ready(self):
        selected = {s:[s] for s in "abcd"}
        phases = dict.fromkeys(selected,"MAINTAIN")
        for phase, candidates in [(phases,{s:[{"sector_id":s}] for s in selected}),
                                  (dict.fromkeys(selected,"NEW"),{})]:
            result = self.rank(phase,selected,candidates,dict(zip(selected,range(1,5))))
            self.assertEqual((result["buy_priority_order"],result["buy_priority_warnings"]), ([],{}))

    def test_frozen_historical_priority_is_preserved(self):
        meta = {"octop":{"buy_priority_order":["historical"]}}
        self.assertIs(finalize_buy_priority(meta, {}, {}), meta)
