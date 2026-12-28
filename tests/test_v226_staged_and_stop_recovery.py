"""Tests for ETF Strategy v1.4 (v226-*): priority guard, morning gate, staged entry, stop recovery."""
from copy import deepcopy
from decimal import Decimal as D
from unittest import TestCase

from modules.strategy_hermes import (
    account_v22 as engine,
    policy_simulations as jobs,
    ratchet_v22 as rules,
    restriction_impacts as ri,
    rule_dimensions as dims,
    strategy_policy as sp,
    v22_views as views,
)
from modules.strategy_hermes.simulator import Calendar, decimal
from modules.strategy_hermes.stage2.v22_execution_notices import transition_line
from modules.strategy_hermes.stage2.v22_inputs import published_event
from modules.strategy_hermes.stage2.v22_monitor import pending_depth_orders
from modules.strategy_hermes.stage2.v22_replay import apply
from test_engine_v22 import DAYS, candidate, event, published, quote, risk, trend
from test_v225_unified_red import V225, report

V226 = dict(
    deepcopy(V225),
    id="v226-20261229",
    chase_guard=deepcopy(rules.CHASE_GUARD_V226_DEFAULTS),
    priority_guard=deepcopy(rules.PRIORITY_GUARD_V226_DEFAULTS),
    staged_entry=deepcopy(rules.STAGED_ENTRY_V226_DEFAULTS),
    stop_recovery=deepcopy(rules.STOP_RECOVERY_V226_DEFAULTS),
)
CODES = [candidate(i)["etf"] for i in range(1, 5)]
COSTS = dict(fee_rate="0.0001", minimum_fee="5.00", slippage_bps="1")


def q_full(n, day=0, hour="10:00:00", etf=None, price="10.00", high="10.00", low=None,
           prev="10.00", vol=1000000, amt=None, bid=None, ask=None, depth="50000"):
    px = decimal(price)
    low = low or str(min(px, decimal(prev)))
    high = str(max(decimal(high), px))
    amt = amt or str(px * vol)
    bid = bid or str(px)
    ask = ask or str(px)
    e = quote(n, day=day, hour=hour, price=price, prev_close=prev, high_cny=high,
              bid1_cny=bid, ask1_cny=ask, ask1_depth_cny=depth)
    if etf:
        e["etf"] = etf
    e["quote"].update(low_cny=low, volume_shares=vol, amount_cny=amt, book_observed_at=e["at"])
    return e


def risk_ev(n, day=0, hour="09:35:00", state="NORMAL", up="0.50", ld=2):
    e = risk(day, hour, state=state)
    e["id"] = f"r-{n}-{day}-{hour}"
    e["metrics"] = dict(up_ratio=up, board_up_ratio=up, limit_down_count=ld, breadth_at=e["at"])
    return e


class V226RevisionAndPolicyTests(TestCase):
    def test_revision_validation_predicates_and_upgrade(self):
        rules.validate_revision(V226)
        for pred in (rules.is_v221, rules.is_v222, rules.is_v223, rules.is_v224, rules.is_v225, rules.is_v226):
            self.assertTrue(pred(V226), pred.__name__)
        self.assertFalse(rules.is_v226(V225))
        self.assertTrue(rules.revision_upgrade_allowed(V225, V226))
        self.assertFalse(rules.revision_upgrade_allowed(V226, V225))
        bad = deepcopy(V226)
        bad["staged_entry"]["tranche_ratios"] = ["0.40", "0.40"]
        with self.assertRaises(ValueError):
            rules.validate_revision(bad)
        bad2 = deepcopy(V226)
        bad2["sys_risk"]["late_slots"] = ["14:30"]
        with self.assertRaises(ValueError):
            rules.validate_revision(bad2)

    def test_strategy_policy_defaults_stay_compatible_with_v11(self):
        d = sp.defaults(V226)
        self.assertEqual(set(d), set(sp.defaults(V225)))
        self.assertEqual(d["chase_guard"], rules.CHASE_GUARD_V226_DEFAULTS)
        self.assertEqual(sp.validate(d), d)


class V226PriorityAndMorningGateTests(TestCase):
    def setUp(self):
        self.cal = Calendar(DAYS)
        self.state = engine.account("50000", strategy_revision=deepcopy(V226), costs=COSTS)

    def test_hard_blocks_and_strict_regime_slot_blocks(self):
        e = report(1, regime="BEAR_DEFENSE", day=0, slot="10:35", codes=CODES[:3])
        e["choices"][0]["demotion"] = "PRIORITY_NOT_GIVEN"
        e["choices"][1]["demotion"] = "RATIONALE_CONTRADICTION:分化"
        e["choices"][2]["carrier_note"] = "CARRIER_DIVERGENT"
        apply(self.state, e, self.cal)
        reasons = {a["etf"]: a["reason"] for a in self.state["audit"]}
        self.assertEqual(reasons[CODES[0]], "SKIP_PRIORITY_NOT_GIVEN")
        self.assertEqual(reasons[CODES[1]], "SKIP_RATIONALE_CONTRADICTION")
        self.assertEqual(reasons[CODES[2]], "SKIP_CARRIER_DIVERGENT")
        self.assertEqual([o for o in self.state["orders"] if o["action"] == "BUY"], [])

        # CARRIER_BREADTH_LOW is blocked in BEAR_DEFENSE (strict) but allowed in RANGE_ROTATION 10:35.
        e2 = report(2, regime="BEAR_DEFENSE", day=0, slot="10:35", codes=[CODES[0]])
        e2["choices"][0]["demotion"] = "CARRIER_BREADTH_LOW"
        apply(self.state, e2, self.cal)
        self.assertEqual(self.state["audit"][-1]["reason"], "SKIP_PRIORITY_DEMOTED")

        st_range = engine.account("50000", strategy_revision=deepcopy(V226), costs=COSTS)
        e3 = report(3, regime="RANGE_ROTATION", day=0, slot="10:35", codes=[CODES[0]])
        e3["choices"][0]["demotion"] = "CARRIER_BREADTH_LOW"
        apply(st_range, e3, self.cal)
        self.assertEqual([o["action"] for o in st_range["orders"]], ["BUY"])

        # 09:35 slot is strict even in RANGE_ROTATION.
        st_morn = engine.account("50000", strategy_revision=deepcopy(V226), costs=COSTS)
        e4 = report(4, regime="RANGE_ROTATION", day=0, slot="09:35", codes=[CODES[0]])
        e4["sectors"][e4["choices"][0]["sector"]].pop("buy_priority", None)
        apply(st_morn, e4, self.cal)
        self.assertEqual(st_morn["audit"][-1]["reason"], "SKIP_PRIORITY_DEMOTED")

    def test_morning_gate_defers_0935_fill_until_094115_and_respects_red(self):
        apply(self.state, report(1, regime="RANGE_ROTATION", day=0, slot="09:35", codes=[CODES[0]]), self.cal)
        apply(self.state, q_full(1, day=0, hour="09:38:00", etf=CODES[0]), self.cal)
        o, = self.state["orders"]
        self.assertEqual((o["state"], o["last_block"]), ("PENDING", "WAIT_MORNING_GATE"))
        self.assertFalse(self.state["positions"])

        apply(self.state, q_full(2, day=0, hour="09:41:15", etf=CODES[0]), self.cal)
        self.assertEqual(o["state"], "FILLED")
        self.assertIn(CODES[0], self.state["positions"])

        # If RED turns on during the blind window, the deferred 09:35 order cancels immediately.
        st2 = engine.account("50000", strategy_revision=deepcopy(V226), costs=COSTS)
        apply(st2, report(1, regime="RANGE_ROTATION", day=0, slot="09:35", codes=[CODES[0]]), self.cal)
        apply(st2, q_full(1, day=0, hour="09:38:00", etf=CODES[0]), self.cal)
        apply(st2, risk_ev(1, day=0, hour="09:40:10", state="RED", up="0.18", ld=30), self.cal)
        self.assertEqual((st2["orders"][0]["state"], st2["orders"][0]["close_reason"]),
                         ("CANCELLED", "SKIP_INTRADAY_SYS_RISK"))

    def test_bear_defense_chase_guard_tightened(self):
        e = report(1, regime="BEAR_DEFENSE", day=0, slot="10:35", codes=[CODES[0]], price="10.19")
        e["choices"][0].update(prev_close="10.00", day_high="10.19")
        apply(self.state, e, self.cal)
        self.assertEqual(self.state["audit"][-1]["reason"], "SKIP_CHASE_DAY_GAIN")

        e2 = report(2, regime="BEAR_DEFENSE", day=0, slot="10:35", codes=[CODES[1]], price="10.10")
        e2["choices"][0].update(prev_close="10.00", day_high="10.21")
        apply(self.state, e2, self.cal)
        self.assertEqual(self.state["audit"][-1]["reason"], "SKIP_CHASE_DAY_HIGH")


class V226StagedEntryTests(TestCase):
    def setUp(self):
        self.cal = Calendar(DAYS)
        self.state = engine.account("50000", strategy_revision=deepcopy(V226), costs=COSTS)
        apply(self.state, event("premarket", 0, "09:00:00", regime="BEAR_DEFENSE"), self.cal)

    def _open_bear_half(self, price="10.00", slot="10:35"):
        apply(self.state, report(1, regime="BEAR_DEFENSE", day=0, slot=slot, codes=[CODES[0]], price=price), self.cal)
        o = self.state["orders"][0]
        self.assertEqual((o["budget"], o["staged_add_budget"]), ("5000.00", "5000.00"))
        apply(self.state, q_full(1, day=0, hour="10:36:00", etf=CODES[0], price=price, prev=price), self.cal)
        return self.state["positions"][CODES[0]]

    def test_dip_add_exempt_normal_red_cum_fee_and_supersedes_t0_stop(self):
        pos = self._open_bear_half("10.00")
        self.assertEqual(pos["tranche_count"], 1)
        self.assertEqual(pos["add_budget"], "5000.00")
        # Reservation invariant: strategy_policy.allocation & policy_simulations.mark both include add_budget.
        alloc = sp.allocation(self.state, sp.defaults(V226))
        self.assertEqual(alloc["pending"], "5000.00")
        self.assertEqual(jobs.mark(self.state, set())["reserved"], "5000.00")
        self.assertEqual(alloc["count"], 1)

        # Normal RED arrives (up_ratio=0.22 >= 0.15, ld=20 < 50): dip add stays exempt.
        apply(self.state, risk_ev(1, day=0, hour="10:45:00", state="RED", up="0.22", ld=20), self.cal)
        # Drop below stop loss at 11:00 -> T+0 WAIT_T1 hard stop created.
        stop_px = decimal(pos["stop_loss_price"])
        low_px = str((stop_px - D("0.02")).quantize(D("0.01")))
        rebound_px = str((decimal(low_px) * D("1.005")).quantize(D("0.01")))
        apply(self.state, q_full(2, day=0, hour="11:00:00", etf=CODES[0], price=low_px, low=low_px,
                                 prev="10.00", high="10.00"), self.cal)
        stop_ord = engine.pending_exit(self.state, CODES[0])
        self.assertIsNotNone(stop_ord)
        self.assertEqual(stop_ord["reason"], "STOP_LOSS_HIT")

        # Hold stabilization >= 180s off low_px, then rebound >= 0.35% after >= 1800 trading secs (11:06).
        apply(self.state, q_full(3, day=0, hour="11:06:00", etf=CODES[0], price=rebound_px, low=low_px,
                                 prev="10.00", high="10.00"), self.cal)
        pos = self.state["positions"][CODES[0]]
        self.assertEqual(pos["tranche_count"], 2)
        self.assertEqual(pos["add_budget"], "0.00")
        # Cumulative buy fee: total notional ~9800 -> single 5.00 fee (second fill fee is 0.00!).
        buy_fills = [f for f in pos["book"]["fills"] if f["action"] == "BUY"]
        self.assertEqual(len(buy_fills), 2)
        self.assertEqual(buy_fills[1]["order_action"], "ADD")
        self.assertEqual(buy_fills[1]["tranche"], 2)
        self.assertEqual(sum(decimal(f["fee"]) for f in buy_fills), D("5.00"))
        # Re-averaged cost ~9.90 < 10.00; new stop ~9.702 < 9.82 -> T+0 WAIT_T1 stop superseded!
        self.assertLess(decimal(pos["cost"]), D("10.00"))
        self.assertEqual((stop_ord["state"], stop_ord["close_reason"]), ("CANCELLED", "SUPERSEDED_BY_STAGED_ADD"))
        # Check notices render cleanly.
        self.assertIn("加仓", transition_line(dict(type="FILL", etf=CODES[0], action="ADD",
                                                   reason="STAGED_DIP_ADD", price="9.82", quantity=500, amount="4910.00")))

    def test_dip_add_blocked_by_extreme_panic(self):
        self._open_bear_half("10.00")
        apply(self.state, risk_ev(1, day=0, hour="10:45:00", state="RED", up="0.12", ld=55), self.cal)
        apply(self.state, q_full(2, day=0, hour="11:00:00", etf=CODES[0], price="9.80", low="9.80",
                                 prev="10.00", high="10.00"), self.cal)
        apply(self.state, q_full(3, day=0, hour="11:06:00", etf=CODES[0], price="9.85", low="9.80",
                                 prev="10.00", high="10.00"), self.cal)
        self.assertEqual(self.state["positions"][CODES[0]]["tranche_count"], 1)
        self.assertIn("SKIP_ADD_EXTREME_PANIC", [a["reason"] for a in self.state["audit"]])
        # Cutoff releases unused add_budget.
        apply(self.state, event("cutoff", 0, "14:55:00"), self.cal)
        self.assertEqual(self.state["positions"][CODES[0]]["add_budget"], "0.00")

    def test_confirmation_add_path_2_and_depth_scope(self):
        self._open_bear_half("10.00")
        apply(self.state, risk_ev(1, day=0, hour="10:45:00", state="NORMAL", up="0.55", ld=1), self.cal)
        apply(self.state, q_full(2, day=0, hour="13:00:00", etf=CODES[0], price="10.05", low="9.98",
                                 prev="10.00", high="10.06", amt="10020000", vol=1000000), self.cal)
        e2 = report(2, regime="BEAR_DEFENSE", day=0, slot="13:05", codes=[CODES[1]], price="10.00")
        e2["sectors"][self.state["positions"][CODES[0]]["sector"]] = dict(state="HOLD", evidence_key="ek2")
        apply(self.state, e2, self.cal)
        add_ord = engine.pending_add(self.state, CODES[0])
        self.assertIsNotNone(add_ord)
        self.assertEqual(add_ord["reason"], "STAGED_CONFIRM_ADD")
        # pending_depth_orders MUST include ADD even though T+0 shares are sale-locked.
        ids = {o["id"] for o in pending_depth_orders(self.state, self.cal.days[0])}
        self.assertIn(add_ord["id"], ids)
        apply(self.state, q_full(3, day=0, hour="13:06:00", etf=CODES[0], price="10.06", low="9.98",
                                 prev="10.00", high="10.06", amt="10020000", vol=1000000), self.cal)
        self.assertEqual(self.state["positions"][CODES[0]]["tranche_count"], 2)


class V226StopRecoveryAndLegacyTransitionTests(TestCase):
    def setUp(self):
        self.cal = Calendar(DAYS)

    def test_t0_close_recovery_unlocks_and_restores_peak(self):
        st = engine.account("50000", strategy_revision=deepcopy(V226), costs=COSTS)
        apply(st, event("premarket", 0, "09:00:00", regime="RANGE_ROTATION"), self.cal)
        apply(st, report(1, regime="RANGE_ROTATION", day=0, slot="10:35", codes=[CODES[0]], price="10.00"), self.cal)
        apply(st, q_full(1, day=0, hour="10:36:00", etf=CODES[0], price="10.00", high="10.00", prev="10.00"), self.cal)
        # Intraday high 10.12 seen before emotional dip below stop.
        pos0 = st["positions"][CODES[0]]
        low_px = str((decimal(pos0["stop_loss_price"]) - D("0.02")).quantize(D("0.01")))
        apply(st, q_full(2, day=0, hour="10:40:00", etf=CODES[0], price="10.12", high="10.12", prev="10.00"), self.cal)
        apply(st, q_full(3, day=0, hour="10:50:00", etf=CODES[0], price=low_px, low=low_px, high="10.12", prev="10.00"), self.cal)
        stop_ord = engine.pending_exit(st, CODES[0])
        self.assertIsNotNone(stop_ord)
        self.assertEqual(stop_ord["reason"], "STOP_LOSS_HIT")
        # Recovers to 9.95 (> stop * 1.005) and >= VWAP (9.90) by 14:55 cutoff.
        apply(st, q_full(4, day=0, hour="14:54:00", etf=CODES[0], price="9.95", low=low_px, high="10.12",
                         prev="10.00", amt="9900000", vol=1000000), self.cal)
        apply(st, event("cutoff", 0, "14:55:00"), self.cal)
        self.assertEqual((stop_ord["state"], stop_ord["close_reason"]), ("CANCELLED", "T0_CLOSE_RECOVERED_CANCELLED"))
        pos = st["positions"][CODES[0]]
        self.assertTrue(pos["t0_recovery_unlocked"])
        self.assertEqual(decimal(pos["peak"]), D("10.12"))
        self.assertFalse(pos["cancelled_stop"])

    def test_legacy_v225_position_uses_v226_overnight_review_and_safe_floor(self):
        # Mirror live 515700.SH carried from v225 into v226 (cost 1.659, stop ~1.625, cancel 1.640).
        code = CODES[0]
        st = engine.account("50000", strategy_revision=deepcopy(V225), costs=COSTS)
        apply(st, event("premarket", 0, "09:00:00", regime="BEAR_DEFENSE"), self.cal)
        r1 = report(1, regime="BEAR_DEFENSE", day=0, slot="10:35", codes=[code], price="1.659")
        r1["choices"][0]["atr"] = "0.025"  # 0.8 * 0.025 = 0.020 -> stop ~1.626
        apply(st, r1, self.cal)
        apply(st, q_full(1, day=0, hour="10:36:00", etf=code, price="1.659", prev="1.659", high="1.659"), self.cal)
        apply(st, q_full(2, day=0, hour="10:56:00", etf=code, price="1.625", low="1.625",
                         prev="1.659", high="1.659"), self.cal)
        stop_ord = engine.pending_exit(st, code)
        self.assertIsNotNone(stop_ord)
        self.assertEqual(stop_ord["reason"], "STOP_LOSS_HIT")
        old_stop = decimal(st["positions"][code]["stop_loss_price"])

        # Switch account to v226 before Day 1 premarket.
        apply(st, dict(event("strategy_revision", 1, "08:59:00"), revision=deepcopy(V226)), self.cal)
        apply(st, event("premarket", 1, "09:00:00", regime="BEAR_DEFENSE"), self.cal)

        # Delayed 09:35 report: at 09:41 without morning direction, v226 MUST still WAIT (up to 09:45:00).
        apply(st, q_full(3, day=1, hour="09:41:00", etf=code, price="1.630", low="1.625",
                         prev="1.631", high="1.635", amt="1628000", vol=1000000), self.cal)
        self.assertEqual(stop_ord["state"], "PENDING")

        # 09:42 morning report says HOLD; quote 1.640 > old_stop*1.005 (~1.634) & > VWAP (1.630) -> CANCEL!
        morn = report(2, regime="BEAR_DEFENSE", day=1, slot="09:35", codes=[CODES[1]], price="1.30")
        morn["at"] = DAYS[1] + "T09:42:00+08:00"
        morn["data_at"] = DAYS[1] + "T09:42:00+08:00"
        morn["sectors"][st["positions"][code]["sector"]] = dict(state="HOLD", evidence_key="morn-h")
        apply(st, morn, self.cal)
        apply(st, q_full(4, day=1, hour="09:42:10", etf=code, price="1.640", low="1.625",
                         prev="1.631", high="1.641", amt="1630000", vol=1000000), self.cal)
        self.assertEqual((stop_ord["state"], stop_ord["close_reason"]), ("CANCELLED", "OVERNIGHT_REVIEW_CANCELLED"))
        new_stop = decimal(st["positions"][code]["stop_loss_price"])
        self.assertGreater(new_stop, old_stop)
        self.assertLess(new_stop, D("1.640"))  # Never placed above cancel price!

        # Verify tracking rules registered.
        for rid in ("PRIORITY_DEMOTION_BLOCK", "SKIP_ADD_EXTREME_PANIC",
                    "T0_CLOSE_RECOVERED_CANCELLED", "SUPERSEDED_BY_STAGED_ADD"):
            self.assertIn(rid, ri.RULES)
        self.assertEqual(dims.detail(dict(rule_id="PRIORITY_DEMOTION_BLOCK",
                                          reason="SKIP_PRIORITY_NOT_GIVEN"))[0], "SKIP_PRIORITY_NOT_GIVEN")
        self.assertEqual(dims.detail(dict(rule_id="T0_CLOSE_RECOVERED_CANCELLED",
                                          reason="T0_CLOSE_RECOVERED_CANCELLED"))[0], "T0_CLOSE_RECOVERED_CANCELLED")


class V226ReviewFixesTests(TestCase):
    def setUp(self):
        self.cal = Calendar(DAYS)

    def test_pending_buy_staged_add_budget_stays_reserved(self):
        st = engine.account("50000", strategy_revision=deepcopy(V226), costs=COSTS)
        apply(st, event("premarket", 0, "09:00:00", regime="BEAR_DEFENSE"), self.cal)
        apply(st, report(1, regime="BEAR_DEFENSE", day=0, slot="09:35", codes=[CODES[0]], price="10.00"), self.cal)
        apply(st, q_full(1, day=0, hour="09:38:00", etf=CODES[0], price="10.00", prev="10.00"), self.cal)
        self.assertEqual(st["orders"][0]["last_block"], "WAIT_MORNING_GATE")
        self.assertEqual(sp.allocation(st, sp.defaults(V226))["pending"], "10000.00")
        self.assertEqual(jobs.mark(st, set())["reserved"], "10000.00")
        self.assertEqual(views.account_summary(st)["reserved"], "10000.00")
        # A second BEAR_DEFENSE report sees only 10000.00 room left (not 15000.00).
        apply(st, report(2, regime="BEAR_DEFENSE", day=0, slot="10:35", codes=CODES[:2], price="10.00"), self.cal)
        second = next(o for o in st["orders"] if o["etf"] == CODES[1])
        self.assertEqual((second["budget"], second["staged_add_budget"]), ("5000.00", "5000.00"))
        self.assertEqual(sp.allocation(st, sp.defaults(V226))["pending"], "20000.00")

    def test_feed_pause_cancels_pending_add_and_clears_add_budget(self):
        from modules.strategy_hermes import risk_v22
        st = engine.account("50000", strategy_revision=deepcopy(V226), costs=COSTS)
        apply(st, event("premarket", 0, "09:00:00", regime="BEAR_DEFENSE"), self.cal)
        apply(st, report(1, regime="BEAR_DEFENSE", day=0, slot="10:35", codes=[CODES[0]], price="10.00"), self.cal)
        apply(st, q_full(1, day=0, hour="10:36:00", etf=CODES[0], price="10.00", prev="10.00"), self.cal)
        apply(st, risk_ev(1, day=0, hour="10:45:00", state="NORMAL", up="0.55", ld=1), self.cal)
        apply(st, q_full(2, day=0, hour="13:00:00", etf=CODES[0], price="10.05", low="9.98",
                         prev="10.00", high="10.06", amt="10020000", vol=1000000), self.cal)
        e2 = report(2, regime="BEAR_DEFENSE", day=0, slot="13:05", codes=[CODES[1]], price="10.00")
        e2["sectors"][st["positions"][CODES[0]]["sector"]] = dict(state="HOLD", evidence_key="ek2")
        apply(st, e2, self.cal)
        add_ord = engine.pending_add(st, CODES[0])
        self.assertIsNotNone(add_ord)
        risk_v22.health(st, dict(id="feed-down", kind="feed", at=DAYS[0] + "T13:05:10+08:00",
                                 data_at=DAYS[0] + "T13:05:10+08:00", success=False, threshold=1))
        self.assertEqual((add_ord["state"], add_ord["close_reason"]), ("CANCELLED", "SKIP_FEED_PAUSED"))
        self.assertEqual(st["positions"][CODES[0]]["add_budget"], "0.00")

    def test_qq_rendering_for_add_and_v226_skip_reasons(self):
        from modules.strategy_hermes.qq_restrictions import restriction_lines
        from modules.strategy_hermes.stage2 import notifications as notif
        from modules.strategy_hermes.simulator import moment
        st = engine.account("50000", strategy_revision=deepcopy(V226), costs=COSTS)
        apply(st, event("premarket", 0, "09:00:00", regime="BEAR_DEFENSE"), self.cal)
        r1 = report(1, regime="BEAR_DEFENSE", day=0, slot="10:35", codes=[CODES[0]], price="10.00")
        apply(st, r1, self.cal)
        apply(st, q_full(1, day=0, hour="10:36:00", etf=CODES[0], price="10.00", prev="10.00"), self.cal)
        apply(st, risk_ev(1, day=0, hour="10:45:00", state="NORMAL", up="0.55", ld=1), self.cal)
        apply(st, q_full(2, day=0, hour="13:00:00", etf=CODES[0], price="10.05", low="9.98",
                         prev="10.00", high="10.06", amt="10020000", vol=1000000), self.cal)
        e2 = report(2, regime="BEAR_DEFENSE", day=0, slot="13:05", codes=[CODES[1]], price="10.00")
        e2["sectors"][st["positions"][CODES[0]]["sector"]] = dict(state="HOLD", evidence_key="ek2")
        apply(st, e2, self.cal)
        orders, _ = views.qq_orders_and_holdings(st, e2["id"], None, moment(e2["at"]), self.cal.days)
        add_tuple = next(o for o in orders if o[1] == "ADD")
        text, by_quote = notif._node(add_tuple, {"BUY": "买入", "ADD": "加仓", "REDUCE": "转弱减", "EXIT": "退潮清"})
        self.assertIn("待加仓", text)
        self.assertFalse(by_quote)
        self.assertEqual(notif._qq_pending_label("ADD", None, moment(e2["at"]), "WAIT_MORNING_GATE", None),
                         "等待早盘09:41:15观察窗口结束")
        skipped = {
            CODES[0]: "SKIP_PRIORITY_NOT_GIVEN",
            CODES[1]: "SKIP_RATIONALE_CONTRADICTION",
            CODES[2]: "SKIP_CARRIER_DIVERGENT",
            CODES[3]: "SKIP_ADD_EXTREME_PANIC",
        }
        rendered = "\n".join(restriction_lines(skipped))
        self.assertNotIn("原因待核实", rendered)
        self.assertIn("未给出明确买入顺位", rendered)
        self.assertIn("极端恐慌", rendered)

