"""Tests for OCTOP v2.2.3 (v223-*): v2.2.2 plus the no-chase entry guard on the ETF's day gain."""
from copy import deepcopy
from unittest import TestCase

from modules.strategy_hermes import account_v22 as engine, ratchet_v22 as rules
from modules.strategy_hermes.simulator import Calendar
from modules.strategy_hermes.stage2.v22_execution_notices import cancellation_reason
from modules.strategy_hermes.stage2.v22_inputs import published_event
from modules.strategy_hermes.stage2.v22_replay import apply
import test_v22_freeze_rules as freeze
from test_engine_v22 import DAYS, candidate, event, published, quote, risk, trend
from test_v222_weak_policy import V222

V223 = dict(V222, id="v223-20261216", chase_guard=deepcopy(rules.CHASE_GUARD_DEFAULTS))
CODES = [candidate(i)["etf"] for i in range(1, 4)]


def report(n=1, *, regime="RANGE_ROTATION", day=0, slot="10:35", price="10.00", prev="10.00", prices=None):
    e = published(n, day=day, hour=slot + ":00")
    e.update(slot=slot, regime=regime)
    e["id"] += slot
    for row in e["choices"]:
        row.update(atr=None, explicit_selection=True, daily_trend=trend(), prev_close=prev,
                   reference_price=(prices or {}).get(row["etf"], price))
    for sid, row in e["sectors"].items():
        row.update(phase="STRENGTHEN", evidence_key=f"ek:{day}:{slot}:{sid}", data_as_of=e["data_at"])
    return e


def tick(i=1, *, day=0, hour="10:35:05", price="10.00", prev="10.00"):
    fields = {} if prev is None else dict(prev_close=prev, pre_close_cny=prev)
    return quote(i, day=day, hour=hour, price=price, **fields)


class V223ChaseGuardTests(TestCase):
    def setUp(self):
        self.calendar = Calendar(DAYS)
        self.state = engine.account("50000", strategy_revision=deepcopy(V223))

    def run_event(self, e, state=None):
        apply(self.state if state is None else state, e, self.calendar)

    def audit(self, reason, state=None):
        return [a for a in (self.state if state is None else state)["audit"] if a["reason"] == reason]

    def buys(self, state=None):
        return [(o["etf"], o["state"]) for o in (self.state if state is None else state)["orders"] if o["action"] == "BUY"]

    def test_revision_validation_and_upgrade_matrix(self):
        rules.validate_revision(V223)
        self.assertTrue(rules.is_v221(V223) and rules.is_v222(V223) and rules.is_v223(V223))
        self.assertFalse(rules.is_v223(V222))
        guard = V223["chase_guard"]
        limits = guard["max_day_gain"]
        for bad in (
            dict(V222, id="v223-20261216"),                                       # chase_guard missing
            dict(V223, id="v223-2026"),
            dict(V223, id="v222-20261216"),                                       # v222 has no chase_guard
            dict(V223, chase_guard=dict(guard, extra=1)),
            dict(V223, chase_guard={}),
            dict(V223, chase_guard=dict(max_day_gain={k: v for k, v in limits.items() if k != "BULL_OFFENSE"})),
            dict(V223, chase_guard=dict(max_day_gain=dict(limits, OTHER="0.02"))),
            dict(V223, chase_guard=dict(max_day_gain=dict(limits, RANGE_ROTATION="1"))),
            dict(V223, chase_guard=dict(max_day_gain=dict(limits, RANGE_ROTATION="0"))),
            dict(V223, chase_guard=dict(max_day_gain=dict(limits, RANGE_ROTATION=0.02))),
        ):
            with self.assertRaises(ValueError, msg=str(bad.get("chase_guard"))):
                rules.validate_revision(bad)
        rules.validate_revision(dict(V223, chase_guard=dict(max_day_gain=dict(limits, BEAR_DEFENSE=None))))
        freeze = {"id": rules.FREEZE_REVISION, "fallback_atr": V223["fallback_atr"]}
        later = dict(V223, id="v223-20261217")
        self.assertTrue(rules.revision_upgrade_allowed(V222, V223))
        self.assertTrue(rules.revision_upgrade_allowed(freeze, V223))
        self.assertTrue(rules.revision_upgrade_allowed(V223, later))
        self.assertFalse(rules.revision_upgrade_allowed(V223, V222))
        self.assertFalse(rules.revision_upgrade_allowed(later, V223))

    def test_chase_gain_inputs(self):
        gain = lambda *a: rules.chase_gain(*a)
        self.assertEqual(gain(V222, "RANGE_ROTATION", "10.30", "10.00"), (None, None))
        self.assertEqual(gain(V223, "BULL_OFFENSE", "10.80", "10.00"), (None, None))
        limit, value = gain(V223, "RANGE_ROTATION", "10.20", "10.00")
        self.assertEqual((str(limit), value == limit), ("0.020", True))
        limit, value = gain(V223, "BEAR_DEFENSE", "0.83", "0.808")
        self.assertEqual(str(limit), "0.025")
        self.assertTrue(value > limit)
        for price, previous in (("10.20", None), (None, "10.00"), ("10.20", "0"), ("0", "10.00"), ("10.20", 10.0), ("x", "10.00")):
            self.assertEqual(gain(V223, "RANGE_ROTATION", price, previous)[1], None, (price, previous))

    def test_report_refuses_at_the_regime_limit_and_admits_below_it(self):
        for regime, below, at_limit in (("RANGE_ROTATION", "10.19", "10.20"), ("BEAR_DEFENSE", "10.24", "10.25")):
            ok = engine.account("50000", strategy_revision=deepcopy(V223))
            self.run_event(report(regime=regime, price=below), ok)
            self.assertEqual(self.buys(ok), [(CODES[0], "PENDING")], regime)
            self.assertEqual(self.audit("SKIP_CHASE_DAY_GAIN", ok), [], regime)
            refused = engine.account("50000", strategy_revision=deepcopy(V223))
            self.run_event(report(regime=regime, price=at_limit), refused)
            self.assertEqual(self.buys(refused), [], regime)
            self.assertFalse(refused["queue"])
            row, = self.audit("SKIP_CHASE_DAY_GAIN", refused)
            self.assertEqual((row["etf"], row["regime"], row["max_day_gain"]),
                             (CODES[0], regime, V223["chase_guard"]["max_day_gain"][regime]))
            self.assertEqual(row["day_gain"], "0.02" if regime == "RANGE_ROTATION" else "0.025")
            self.assertNotIn("up_ratio", row)                                    # no breadth sample that day
        bull = engine.account("50000", strategy_revision=deepcopy(V223))
        self.run_event(report(regime="BULL_OFFENSE", price="10.80"), bull)
        self.assertEqual(self.buys(bull), [(CODES[0], "PENDING")])

    def test_refused_leader_leaves_the_slot_to_the_next_sector(self):
        self.run_event(report(3, prices={CODES[0]: "10.30", CODES[2]: "10.26"}))
        self.assertEqual(self.buys(), [(CODES[1], "PENDING")])
        self.assertEqual([a["etf"] for a in self.audit("SKIP_CHASE_DAY_GAIN")], [CODES[0], CODES[2]])
        self.assertFalse(self.state["queue"])

    def test_free_capacity_does_not_lift_the_guard(self):
        self.assertEqual((len(self.state["positions"]), self.state["cash"]), (0, "50000.00"))
        self.run_event(report(price="10.26", slot="13:05"))
        self.assertEqual(self.buys(), [])
        self.assertEqual(len(self.audit("SKIP_CHASE_DAY_GAIN")), 1)
        self.assertEqual(self.audit("SKIP_ACCOUNT_LIMIT"), [])

    def test_fill_quote_is_checked_again(self):
        self.run_event(report(price="10.19"))
        ran = deepcopy(self.state)
        self.run_event(tick(price="10.21"), ran)                                # inside the price band, +2.1% on the day
        order, = ran["orders"]
        self.assertEqual((order["state"], order["close_reason"]), ("CANCELLED", "SKIP_CHASE_DAY_GAIN"))
        self.assertEqual({k: order["chase_guard"][k] for k in ("day_gain", "max_day_gain", "last_price", "prev_close", "regime")},
                         dict(day_gain="0.021", max_day_gain="0.020", last_price="10.21", prev_close="10.00",
                              regime="RANGE_ROTATION"))
        self.assertFalse(ran["positions"])
        self.assertEqual(ran["cash"], "50000.00")
        self.run_event(tick(price="10.195"))                                    # +1.95%: still below the limit
        self.assertEqual(self.buys(), [(CODES[0], "FILLED")])
        self.assertEqual(self.state["positions"][CODES[0]]["strategy_revision"]["id"], V223["id"])

    def test_unknown_previous_close_passes_with_audit(self):
        self.run_event(report(price="10.60", prev=None))
        self.assertEqual(self.buys(), [(CODES[0], "PENDING")])
        self.assertEqual([a["etf"] for a in self.audit("CHASE_GAIN_UNKNOWN")], [CODES[0]])
        self.run_event(tick(price="10.60", prev=None))
        self.assertEqual(self.buys(), [(CODES[0], "FILLED")])

    def test_breadth_of_the_same_day_is_kept_with_the_refusal(self):
        sample = risk(0, "10:30:00", state="NORMAL")
        sample["metrics"] = dict(up_ratio="0.47", board_up_ratio="0.23", breadth_at=sample["at"])
        self.run_event(sample)
        self.run_event(report(price="10.30"))
        row, = self.audit("SKIP_CHASE_DAY_GAIN")
        self.assertEqual((row["sys_risk_state"], row["up_ratio"], row["board_up_ratio"], row["breadth_at"]),
                         ("NORMAL", "0.47", "0.23", sample["at"]))
        self.run_event(report(price="10.30", day=1))                            # yesterday's sample is not reused
        self.assertNotIn("up_ratio", self.audit("SKIP_CHASE_DAY_GAIN")[-1])

    def test_earlier_revisions_are_not_guarded(self):
        old = engine.account("50000", strategy_revision=deepcopy(V222))
        self.run_event(report(price="10.50"), old)
        self.run_event(tick(price="10.50"), old)
        self.assertEqual(self.buys(old), [(CODES[0], "FILLED")])
        self.assertEqual(self.audit("SKIP_CHASE_DAY_GAIN", old) + self.audit("CHASE_GAIN_UNKNOWN", old), [])

    def test_switch_from_v222_guards_new_entries_and_keeps_open_positions(self):
        st = engine.account("50000", strategy_revision=deepcopy(V222))
        self.run_event(report(price="10.50"), st)
        self.run_event(tick(price="10.50"), st)
        self.run_event(dict(event("strategy_revision", 1, "09:00:00"), revision=deepcopy(V223)), st)
        self.assertEqual(st["strategy_revision"]["id"], V223["id"])
        self.assertEqual(st["positions"][CODES[0]]["strategy_revision"]["id"], V222["id"])
        second = report(2, day=1, prices={CODES[1]: "10.30"})
        second["choices"] = [c for c in second["choices"] if c["etf"] == CODES[1]]
        self.run_event(second, st)
        self.assertEqual([a["etf"] for a in self.audit("SKIP_CHASE_DAY_GAIN", st)], [CODES[1]])
        self.assertEqual(self.buys(st), [(CODES[0], "FILLED")])

    def test_published_event_carries_the_previous_close_only_for_v223(self):
        cutoff = "2026-12-03T14:30:17+08:00"
        product = dict(rule=dict(verified=True, settlement_cycle="T+1", price_limit_ratio="0.1",
                                 scope="domestic_passive_sector"), trade_unit=100)
        frozen = dict(id="r1", at="2026-12-03T14:31:00+08:00", data_as_of=cutoff, round_slot="14:30",
                      sectors=dict(a=dict(state="UP")), candidates={"X": [{"sector_id": "a"}]},
                      input_meta=dict(mapping_version="m1", octop=dict(
                          market_snapshot_id="s1", input_cutoff=cutoff, buy_priority_order=["a"],
                          buy_priority_warnings={}, etf_choices=dict(a=["X"]))))
        ctx = dict(cutoff=cutoff, mapping=dict(version="m1", products=dict(X=product)),
                   request=dict(round_slot="14:30", trade_date="2026-12-03", market_snapshot_id="s1",
                                evidence=dict(a=dict(etf_options=dict(products=[
                                    dict(etf="X", quote=dict(price_cny="1.030", prev_close="1.000"))]))),
                                etf_pair_facts=dict(a=dict(X=dict(entry_allowed=True)))))
        guarded, = published_event(frozen, ctx, "RANGE_ROTATION", {}, strategy_revision=V223)["choices"]
        self.assertEqual((guarded["reference_price"], guarded["prev_close"]), ("1.030", "1.000"))
        earlier, = published_event(frozen, ctx, "RANGE_ROTATION", {}, strategy_revision=V222)["choices"]
        self.assertNotIn("prev_close", earlier)

    def test_cancellation_notice_states_the_gain_and_the_limit(self):
        text = cancellation_reason(dict(reason="SKIP_CHASE_DAY_GAIN", last_price="10.21", prev_close="10.00",
                                        day_gain="0.021", max_day_gain="0.020"))
        self.assertEqual(text, "最新价 10.21 元较昨收 10.00 元上涨 2.10%，达到当前档位禁追高上限 2.00%")

class V223Switch(freeze.V221Switch):
    """The stored v222 account starts with the v223 target pending and switches before the premarket."""

    test_pending_start_switch_in_one_transaction_and_restart = None
    test_worker_switches_before_premarket_only = None

    def test_v222_account_starts_pending_and_the_worker_switches_before_premarket(self):
        from modules.strategy_hermes.stage2 import v22_worker

        self.assertIsNone(self.account(V222).pending_revision)
        store = self.account(V223)                                   # configured upgrade: starts pending
        self.assertEqual(store.pending_revision, V223)
        self.assertEqual(self.stored(), (V222, V222))
        worker = object.__new__(v22_worker.LiveV22Worker)
        worker.store, worker.strategy_revision = store, V223
        worker._switch_revision(DAYS[1])
        self.assertEqual(self.stored(), (V223, V223))
        history, = store.read()["revision_history"]
        self.assertEqual((history["id"], history["previous"], history["effective_at"]),
                         (V223["id"], V222["id"], DAYS[1] + "T09:00:00+08:00"))
        self.assertIsNone(self.account(V223).pending_revision)       # restart after the switch passes
        with self.assertRaisesRegex(ValueError, "account configuration changed"):
            self.account(V222)                                        # rollback stays rejected
