"""Tests for OCTOP v2.2.2 (v222-*): v2.2.1 plus late-slot MAINTAIN repair clearing of weak_days."""
from copy import deepcopy
from decimal import Decimal as D
from unittest import TestCase

from modules.strategy_hermes import account_v22 as engine, ratchet_v22 as rules
from modules.strategy_hermes.simulator import Calendar, shares
from modules.strategy_hermes.stage2.v22_replay import apply
from test_engine_v22 import candidate, published, quote
from test_v22_freeze_rules import REVISION, V221

DAYS = ["2026-12-07", "2026-12-08", "2026-12-09", "2026-12-10", "2026-12-11", "2026-12-14", "2026-12-15"]
V222 = dict(REVISION, id="v222-20261214", sys_risk=dict(rules.SYS_RISK_DEFAULTS),
            weak_policy=dict(rules.WEAK_POLICY_DEFAULTS))


def _quote_ev(index=1, *, day=0, hour="14:04:55", price="10.00", prev_close="10.00", vwap_price=None,
              no_vwap=False, **extra):
    ev = quote(index, day=0, hour=hour, price=price, **extra)
    stamp = f"{DAYS[day]}T{hour}+08:00"
    ev["at"] = ev["data_at"] = ev["quote"]["observed_at"] = stamp
    ev["quote"]["book_observed_at"] = stamp
    ev["id"] = f"quotes:{DAYS[day]}:{hour}:{ev['etf']}:{price}"
    ev["quote"]["prev_close"] = ev["quote"]["pre_close_cny"] = str(prev_close)
    avg = D(str(vwap_price if vwap_price is not None else price))
    ev["quote"]["volume_shares"] = "1000"
    ev["quote"]["amount_cny"] = None if no_vwap else str(avg * D("1000"))
    ev["quote"]["low_cny"] = str(min(D(str(price)), avg) * D("0.98"))
    ev["quote"]["high_cny"] = str(max(D(str(price)), avg) * D("1.02"))
    return ev


def _report_ev(count=1, *, day=0, slot="14:30", states=None, choices=None, dup=False):
    hour = slot + ":00"
    ev = published(count, day=0, hour=hour)
    stamp = f"{DAYS[day]}T{hour}+08:00"
    ev["id"] = f"octop:{DAYS[day]}:{slot}"
    ev["at"] = ev["data_at"] = stamp
    ev["slot"] = slot
    for sid, row in ev["sectors"].items():
        row.update(phase="STRENGTHEN", evidence_key=f"ek:{DAYS[day]}:{slot}:{sid}", data_as_of=stamp,
                   duplicate_evidence=dup)
    if states is not None:
        ev["sectors"] = {
            sid: dict(state=st, phase=("WEAKEN" if st == "WEAK" else "MAINTAIN" if st == "HOLD" else "STRENGTHEN"),
                      evidence_key=f"ek:{DAYS[day]}:{slot}:{sid}", data_as_of=stamp, duplicate_evidence=dup)
            for sid, st in states.items()
        }
    if choices is not None:
        ev["choices"] = choices
    else:
        for c in ev["choices"]:
            c.update(atr=None, explicit_selection=True, daily_trend=dict(status="READY", above=True, slope_nonnegative=True))
    return ev


def _min_before(slot):
    h, m = map(int, slot.split(":"))
    return f"{h:02d}:{m - 1:02d}:55"


class V222LateRepairTests(TestCase):
    def setUp(self):
        self.calendar = Calendar(DAYS)
        self.code = candidate(1)["etf"]
        self.state = engine.account("50000", strategy_revision=deepcopy(V222))

    def run_event(self, ev, state=None):
        apply(self.state if state is None else state, ev, self.calendar)

    def open_position(self, state=None):
        self.run_event(_report_ev(1, day=0, slot="14:30"), state)
        self.run_event(_quote_ev(1, day=0, hour="14:30:05", price="10.00", prev_close="10.00", vwap_price="10.00"), state)

    def weak(self, day, slot, *, price="9.88", prev="10.00", vwap="9.95", state=None):
        self.run_event(_quote_ev(1, day=day, hour=_min_before(slot), price=price, prev_close=prev, vwap_price=vwap), state)
        self.run_event(_report_ev(day=day, slot=slot, states={"1": "WEAK"}, choices=[]), state)

    def hold(self, day, slot, *, state=None, dup=False, **quote_fields):
        self.run_event(_quote_ev(1, day=day, hour=_min_before(slot), **quote_fields), state)
        self.run_event(_report_ev(day=day, slot=slot, states={"1": "HOLD"}, choices=[], dup=dup), state)

    def pos(self, state=None):
        return (self.state if state is None else state)["positions"][self.code]

    def repairs(self, state=None):
        return [a for a in (self.state if state is None else state)["audit"] if a["reason"] == "WEAK_CLEARED_LATE_REPAIR"]

    def test_revision_validation_upgrade_matrix_and_position_level_scope(self):
        rules.validate_revision(V222)
        self.assertTrue(rules.is_v221(V222) and rules.is_v222(V222) and not rules.is_v222(V221))
        for bad in (
            dict(V221, id="v222-20261214"),  # weak_policy missing
            dict(V222, id="v222-2026"),
            dict(V222, weak_policy=dict(V222["weak_policy"], extra=1)),
            dict(V222, weak_policy={"late_repair_slots": ["14:05", "14:30"]}),
            dict(V222, weak_policy=dict(V222["weak_policy"], late_repair_slots=[])),
            dict(V222, weak_policy=dict(V222["weak_policy"], late_repair_slots=["14:05", "14:05"])),
            dict(V222, weak_policy=dict(V222["weak_policy"], late_repair_slots=["11:00"])),
            dict(V222, weak_policy=dict(V222["weak_policy"], repair_requires_vwap_and_prev_close="yes")),
            dict(V222, weak_policy=dict(V222["weak_policy"], benchmark_etfs=["510300.SH"])),
        ):
            with self.assertRaises(ValueError):
                rules.validate_revision(bad)
        self.assertTrue(rules.revision_upgrade_allowed(REVISION, V222))
        self.assertTrue(rules.revision_upgrade_allowed(V221, V222))
        self.assertTrue(rules.revision_upgrade_allowed(V222, dict(V222, id="v222-20261215")))
        self.assertFalse(rules.revision_upgrade_allowed(V222, V221))
        self.assertFalse(rules.revision_upgrade_allowed(V222, V222))
        self.assertFalse(rules.revision_upgrade_allowed(V222, REVISION))

        # A position opened under v221 keeps v221 rules after the switch: a late repair never clears it.
        st = engine.account("50000", strategy_revision=deepcopy(V221))
        self.open_position(st)
        stamp = f"{DAYS[1]}T09:00:00+08:00"
        self.run_event(dict(id="rev:v222", kind="strategy_revision", at=stamp, data_at=stamp,
                            revision=deepcopy(V222)), st)
        self.assertEqual(st["strategy_revision"]["id"], V222["id"])
        self.assertEqual(self.pos(st)["strategy_revision"]["id"], V221["id"])
        self.weak(1, "10:35", state=st)
        self.assertEqual(self.pos(st)["weak_days"], [DAYS[1]])
        self.hold(1, "14:30", state=st, price="10.05", prev_close="10.00", vwap_price="9.98")
        self.assertEqual(self.pos(st)["weak_days"], [DAYS[1]])
        self.assertEqual(self.repairs(st), [])

    def test_v222_keeps_v221_weak_timing(self):
        self.open_position()
        c1 = self.code
        # 09:35 WEAK is still skipped; 10:35 WEAK below VWAP counts a weak day and reduces at once.
        self.weak(1, "09:35")
        self.assertEqual(self.state["audit"][-1]["reason"], "SKIP_WEAK_MORNING_SLOT")
        self.assertEqual(self.pos()["weak_days"], [])
        self.weak(1, "10:35")
        self.assertEqual(self.pos()["weak_days"], [DAYS[1]])
        self.assertEqual(engine.active(self.state, c1)["reason"], "AI_FIRST_WEAK_REDUCE")
        # 13:05 WEAK at or above VWAP is blocked by the v221 price check and adds nothing new.
        self.weak(2, "13:05", price="10.00", prev="9.90", vwap="9.95")
        self.assertEqual(self.state["audit"][-1]["reason"], "SKIP_WEAK_ABOVE_VWAP")

    def test_late_repair_clears_only_on_late_confirmed_non_duplicate_hold(self):
        self.open_position()
        self.weak(1, "14:30")
        self.run_event(_quote_ev(1, day=1, hour="14:30:05", price="9.88", prev_close="10.00", vwap_price="9.95"))
        self.assertEqual(self.pos()["weak_days"], [DAYS[1]])
        base = deepcopy(self.state)
        # +1.5% over cost: above the stagnant band and below the target, so price rules stay out of the way.
        good = dict(price="10.15", prev_close="10.00", vwap_price="10.10")

        def attempt(slot, *, dup=False, paused=False, **fields):
            st = deepcopy(base)
            st["paused"] = paused
            self.hold(2, slot, state=st, dup=dup, **{**good, **fields})
            return st

        for slot in ("10:35", "13:05"):
            self.assertEqual(self.pos(attempt(slot))["weak_days"], [DAYS[1]], slot)
        for name, st in (
            ("below vwap", attempt("14:05", price="10.05", vwap_price="10.10")),
            ("below prev close", attempt("14:05", price="10.05", prev_close="10.08", vwap_price="10.02")),
            ("duplicate evidence", attempt("14:05", dup=True)),
            ("paused", attempt("14:05", paused=True)),
            ("no vwap", attempt("14:05", no_vwap=True)),
        ):
            self.assertEqual(self.pos(st)["weak_days"], [DAYS[1]], name)
            self.assertEqual(self.repairs(st), [], name)
        stale = deepcopy(base)
        self.run_event(_quote_ev(1, day=2, hour="14:02:00", **good), stale)  # 185 trading seconds before 14:05:00
        self.run_event(_report_ev(day=2, slot="14:05", states={"1": "HOLD"}, choices=[]), stale)
        self.assertEqual(self.pos(stale)["weak_days"], [DAYS[1]])

        st = attempt("14:05")
        self.assertEqual(self.pos(st)["weak_days"], [])
        self.assertEqual(len(self.repairs(st)), 1)
        self.hold(2, "14:30", state=st, **good)  # nothing left to clear: no second audit
        self.assertEqual(len(self.repairs(st)), 1)
        st = attempt("14:30")
        self.assertEqual(self.pos(st)["weak_days"], [])
        self.assertEqual(len(self.repairs(st)), 1)

    def test_late_repair_uses_frames_committed_while_the_report_was_publishing(self):
        self.open_position()
        self.weak(1, "14:30")
        good = dict(price="10.15", prev_close="10.00", vwap_price="10.10")
        self.run_event(_quote_ev(1, day=2, hour="14:04:55", **good))
        # The 14:05 report was stamped 14:05:00 but committed after the 14:06:10 frame advanced the clocks.
        self.run_event(_quote_ev(1, day=2, hour="14:06:10", **good))
        self.run_event(_report_ev(day=2, slot="14:05", states={"1": "HOLD"}, choices=[]))
        self.assertEqual(self.state["last_event_at"], f"{DAYS[2]}T14:06:10+08:00")
        self.assertEqual(self.pos()["weak_days"], [])
        self.assertEqual(len(self.repairs()), 1)

    def test_reduced_position_is_not_cut_again_after_late_repair_reset(self):
        self.open_position()
        full = shares(self.pos()["book"])
        self.weak(1, "14:05")
        self.assertEqual(engine.active(self.state, self.code)["reason"], "AI_FIRST_WEAK_REDUCE")
        self.run_event(_quote_ev(1, day=1, hour="14:05:10", price="9.88", prev_close="10.00", vwap_price="9.95"))
        half = shares(self.pos()["book"])
        self.assertTrue(self.pos()["reduced"])
        self.assertTrue(0 < half < full)
        # 14:30 repair clears the weak day; the one-time first-weak reduce is already spent.
        self.hold(1, "14:30", price="9.97", prev_close="9.95", vwap_price="9.96")
        self.assertEqual(self.pos()["weak_days"], [])
        self.assertEqual(len(self.repairs()), 1)
        self.weak(2, "10:35", price="9.85", prev="9.97", vwap="9.92")
        self.assertEqual(self.pos()["weak_days"], [DAYS[2]])
        self.assertIsNone(engine.active(self.state, self.code))
        self.assertEqual(shares(self.pos()["book"]), half)
        self.assertTrue(self.pos()["reduced"])
        # The next distinct weak day is the second one: a full exit, never another half cut.
        self.weak(3, "10:35", price="9.80", prev="9.85", vwap="9.84")
        self.assertEqual(self.pos()["weak_days"], [DAYS[2], DAYS[3]])
        order = engine.active(self.state, self.code)
        self.assertEqual((order["reason"], order["action"]), ("AI_WEAK_CROSS_DAY_2", "EXIT"))
        self.assertEqual(order["target"], half)
