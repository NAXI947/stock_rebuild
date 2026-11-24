"""D4 freezes the 15% boundary and keeps pre-activation reports replayable."""
from decimal import Decimal
from unittest import TestCase

from modules.strategy_hermes.simulator import moment
from modules.strategy_hermes.stage2.etf_representativeness import freeze_policy, evaluate_pair_representativeness
from tools.activate_etf_candidate_pool import POLICY


class CandidatePool(TestCase):
    def policy(self, activated=True):
        mapping = dict(version="test")
        if activated:
            mapping["candidate_pool"] = POLICY
        return freeze_policy(mapping, moment("2026-11-24T09:35:00+08:00"), mode="V3_ENFORCE")

    def value(self, exposure, policy):
        weights = None if exposure is None else dict(a=Decimal(exposure), other=1-Decimal(exposure))
        return evaluate_pair_representativeness({"a"}, weights, sector_members_complete=True,
            weights_complete_and_valid=True, explicit_relation=True, policy=policy)

    def test_exact_boundary_and_missing_weights(self):
        policy = self.policy()
        for exposure, allowed in (("0.149999", False), ("0.15", True), ("0.150001", True), (None, False)):
            with self.subTest(exposure=exposure):
                self.assertEqual(self.value(exposure, policy)["entry_allowed"], allowed)
        self.assertEqual(policy["policy_version"], "etf-representativeness-v4")
        self.assertEqual(policy["parameters"]["min_observed_turnover_cny"], "5000000")

    def test_saved_policy_preserves_its_frozen_threshold(self):
        old = self.policy(False)
        self.assertNotIn("entry_exposure_floor", old["parameters"])
        self.assertTrue(self.value("0.10", old)["entry_allowed"])
        self.assertFalse(self.value("0.10", self.policy())["entry_allowed"])


    def test_model_choices_and_publication_both_exclude_low_exposure(self):
        from test_etf_recommendations import fixture, CODES, SID, ETF, AT
        from test_stage1 import report
        from modules.strategy_hermes.stage2.penetration import prepare_etf_facts, evaluate_recommendations

        mapping, market = fixture()
        mapping["candidate_pool"] = POLICY
        for exposure, allowed in (("0.149999", False), ("0.15", True)):
            mapping["weights"]["index"]["rows"] = [
                dict(code=CODES[0],weight=exposure,mainboard=True),
                dict(code=CODES[-1],weight=str(1-Decimal(exposure)),mainboard=True)]
            options = prepare_etf_facts(mapping, market, AT, [SID])[SID]
            self.assertEqual([p["etf"] for p in options["products"]], [ETF] if allowed else [])
            event = report("D4", "2026-11-13", "14:05", [(SID,"新增")],published="14:06")
            result = evaluate_recommendations(event,mapping,market,etf_choices={SID:[ETF]})
            self.assertEqual(bool(result["candidates"]), allowed)
