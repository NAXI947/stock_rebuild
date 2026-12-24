"""Tests for OCTOP v2.2.5 (v225-*): unified 5-round red-light entry block and live capacity alignment."""
from copy import deepcopy
from unittest import TestCase

import test_v22_freeze_rules as freeze
from modules.strategy_hermes import account_v22 as engine, ratchet_v22 as rules
from modules.strategy_hermes.simulator import Calendar
from modules.strategy_hermes.stage2.v22_replay import apply
from test_engine_v22 import DAYS, candidate, event, published, quote, risk, trend
from test_v224_chase_high import V224

V225 = dict(V224, id="v225-20261225", sys_risk=deepcopy(rules.SYS_RISK_V225_DEFAULTS))
CODES = [candidate(i)["etf"] for i in range(1, 5)]


def report(n=1, *, regime="BEAR_DEFENSE", day=0, slot="14:30", codes=None, price="10.00"):
    e = published(n, day=day, hour=slot + ":00")
    e.update(slot=slot, regime=regime)
    e["id"] += slot
    if codes is not None:
        base = candidate(1)
        sid_of = lambda c: f"kaipanla:80100{CODES.index(c) + 1}"
        e["choices"] = [dict(base, etf=code, sector=sid_of(code), atr=None, explicit_selection=True,
                             daily_trend=trend(), prev_close=price, reference_price=price, day_high=price)
                        for code in codes]
        e["sectors"] = {sid_of(code): dict(state="UP", phase="STRENGTHEN", buy_priority=i,
                                           evidence_key=f"ek:{day}:{slot}:{sid_of(code)}", data_as_of=e["data_at"])
                        for i, code in enumerate(codes, 1)}
    else:
        for row in e["choices"]:
            row.update(atr=None, explicit_selection=True, daily_trend=trend(), prev_close=price,
                       reference_price=price, day_high=price)
        for sid, row in e["sectors"].items():
            row.update(phase="STRENGTHEN", evidence_key=f"ek:{day}:{slot}:{sid}", data_as_of=e["data_at"])
    return e


class V225UnifiedRedTests(TestCase):
    def setUp(self):
        self.calendar = Calendar(DAYS)
        self.state = engine.account("50000", strategy_revision=deepcopy(V225))

    def run_event(self, e, state=None):
        apply(self.state if state is None else state, e, self.calendar)

    def buys(self, state=None):
        return [(o["etf"], o["state"]) for o in (self.state if state is None else state)["orders"] if o["action"] == "BUY"]

    def audit(self, reason, state=None):
        return [a for a in (self.state if state is None else state)["audit"] if a["reason"] == reason]

    def test_revision_validation_and_upgrade_matrix(self):
        rules.validate_revision(V225)
        self.assertTrue(all(f(V225) for f in (rules.is_v221, rules.is_v222, rules.is_v223, rules.is_v224, rules.is_v225)))
        self.assertFalse(rules.is_v225(V224))
        for bad in (
            dict(V225, sys_risk=deepcopy(rules.SYS_RISK_DEFAULTS)),                 # late_slots non-empty
            dict(V225, id="v225-2026"),
            dict(V225, chase_guard=dict(max_day_gain=deepcopy(rules.CHASE_GUARD_DEFAULTS["max_day_gain"]))),
        ):
            with self.assertRaises(ValueError):
                rules.validate_revision(bad)
        self.assertTrue(rules.revision_upgrade_allowed(V224, V225))
        self.assertFalse(rules.revision_upgrade_allowed(V225, V224))
        self.assertTrue(rules.revision_upgrade_allowed(V225, dict(V225, id="v225-20261226")))

    def test_all_five_rounds_blocked_under_red_light(self):
        for slot in ("09:35", "10:35", "13:05", "14:05", "14:30"):
            st = engine.account("50000", strategy_revision=deepcopy(V225))
            self.run_event(risk(0, "09:31:00", state="RED"), st)
            self.run_event(report(day=0, slot=slot, codes=[CODES[0]]), st)
            self.assertEqual(self.buys(st), [], slot)
            self.assertEqual([a["etf"] for a in self.audit("SKIP_INTRADAY_SYS_RISK", st)], [CODES[0]], slot)
            self.assertFalse(st["positions"], slot)

    def test_late_red_light_cancels_pending_order_and_clears_queue(self):
        self.run_event(report(day=0, slot="14:05", codes=[CODES[0]]))
        self.assertEqual(self.buys(), [(CODES[0], "PENDING")])
        self.run_event(risk(0, "14:10:00", state="RED"))
        order, = self.state["orders"]
        self.assertEqual((order["state"], order["close_reason"]), ("CANCELLED", "SKIP_INTRADAY_SYS_RISK"))
        self.assertEqual(self.state["queue"], [])

    def test_buy_quote_guards_against_active_red_light(self):
        self.run_event(report(day=0, slot="14:05", codes=[CODES[0]]))
        # Force a RED state directly onto the account without calling sys_risk's queue sweep.
        self.state["sys_risk"] = dict(id="r-force", trade_date=DAYS[0], state="RED", trigger="A", lit_at=DAYS[0] + "T14:05:30+08:00")
        self.run_event(quote(1, day=0, hour="14:06:00", price="10.00", prev_close="10.00", high_cny="10.00"))
        order, = self.state["orders"]
        self.assertEqual((order["state"], order["close_reason"]), ("CANCELLED", "SKIP_INTRADAY_SYS_RISK"))
        self.assertFalse(self.state["positions"])

    def test_legacy_red_light_position_releases_live_capacity_after_switch(self):
        st = engine.account("50000", strategy_revision=deepcopy(V224))
        # Day 0: one red-light tail entry (unfollowed live) and one normal entry fill BEAR_DEFENSE (2 slots).
        self.run_event(risk(0, "10:00:00", state="RED"), st)
        self.run_event(report(day=0, slot="14:30", regime="BEAR_DEFENSE", codes=[CODES[0]]), st)
        self.run_event(quote(1, day=0, hour="14:31:00", price="10.00", prev_close="10.00", high_cny="10.00"), st)
        self.run_event(risk(0, "14:40:00", state="NORMAL"), st)
        # Switch day 0 second entry under NORMAL: day 1 premarket opens with 1 legacy red + 1 live.
        self.run_event(event("premarket", 1, "09:00:00", regime="BEAR_DEFENSE"), st)
        self.run_event(report(day=1, slot="09:35", regime="BEAR_DEFENSE", codes=[CODES[1]]), st)
        self.run_event(quote(2, day=1, hour="09:36:00", price="10.00", prev_close="10.00", high_cny="10.00"), st)
        self.assertIs(st["positions"][CODES[0]]["sys_risk_at_open"], True)
        self.assertIs(st["positions"][CODES[1]]["sys_risk_at_open"], False)

        # Under v224 the 2-slot BEAR_DEFENSE cap is full -> CODES[2] is rejected.
        blocked = deepcopy(st)
        self.run_event(report(day=1, slot="10:35", regime="BEAR_DEFENSE", codes=[CODES[2]]), blocked)
        self.assertEqual([a["etf"] for a in self.audit("SKIP_ACCOUNT_LIMIT", blocked)], [CODES[2]])

        # Switching to v225 excludes the legacy unfollowed red-light cycle from capacity, admitting CODES[2],
        # while a duplicate entry for CODES[0] itself stays blocked by SKIP_ACTIVE.
        self.run_event(dict(event("strategy_revision", 2, "09:00:00"), revision=deepcopy(V225)), st)
        self.run_event(report(day=2, slot="09:35", regime="BEAR_DEFENSE", codes=[CODES[0], CODES[2]]), st)
        self.assertIn((CODES[2], "PENDING"), self.buys(st))
        self.assertIn(CODES[0], [a["etf"] for a in self.audit("SKIP_ACTIVE", st)])
        self.assertEqual(self.audit("SKIP_ACCOUNT_LIMIT", st), [])


class V225Switch(freeze.V221Switch):
    test_pending_start_switch_in_one_transaction_and_restart = None
    test_worker_switches_before_premarket_only = None

    def test_v224_account_switches_to_v225_before_premarket(self):
        from modules.strategy_hermes.stage2 import v22_worker

        store = self.account(V224)
        self.assertIsNone(store.pending_revision)
        upgraded = self.account(V225)
        self.assertEqual(upgraded.pending_revision, V225)
        worker = object.__new__(v22_worker.LiveV22Worker)
        worker.store, worker.strategy_revision = upgraded, V225
        worker._switch_revision(DAYS[1])
        self.assertEqual(self.stored(), (V225, V225))
        history, = upgraded.read()["revision_history"]
        self.assertEqual((history["id"], history["previous"]), (V225["id"], V224["id"]))
