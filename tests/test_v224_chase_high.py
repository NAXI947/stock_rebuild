"""Tests for OCTOP v2.2.4 (v224-*): v2.2.3 plus the no-chase guard on the day's high (pull-back after a spike)."""
from copy import deepcopy
from unittest import TestCase

import test_v22_freeze_rules as freeze
from modules.strategy_hermes import account_v22 as engine, ratchet_v22 as rules
from modules.strategy_hermes.simulator import Calendar
from modules.strategy_hermes.stage2.v22_execution_notices import cancellation_reason
from modules.strategy_hermes.stage2.v22_inputs import published_event
from modules.strategy_hermes.stage2.v22_replay import apply
from test_engine_v22 import DAYS, candidate, event, published, quote, risk, trend
from test_v223_chase_guard import V223

V224 = dict(V223, id="v224-20261217", chase_guard=deepcopy(rules.CHASE_GUARD_V224_DEFAULTS))
CODES = [candidate(i)["etf"] for i in range(1, 4)]


def report(n=1, *, regime="RANGE_ROTATION", day=0, slot="13:05", price="10.00", prev="10.00", high=None, highs=None):
    e = published(n, day=day, hour=slot + ":00")
    e.update(slot=slot, regime=regime)
    e["id"] += slot
    for row in e["choices"]:
        row.update(atr=None, explicit_selection=True, daily_trend=trend(), prev_close=prev, reference_price=price,
                   day_high=(highs or {}).get(row["etf"], high))
    for sid, row in e["sectors"].items():
        row.update(phase="STRENGTHEN", evidence_key=f"ek:{day}:{slot}:{sid}", data_as_of=e["data_at"])
    return e


def tick(i=1, *, day=0, hour="13:05:05", price="10.00", prev="10.00", high=None):
    fields = dict(prev_close=prev, pre_close_cny=prev)
    if high is not None:
        fields["high_cny"] = high
    return quote(i, day=day, hour=hour, price=price, **fields)


class V224DayHighGuardTests(TestCase):
    def setUp(self):
        self.calendar = Calendar(DAYS)
        self.state = engine.account("50000", strategy_revision=deepcopy(V224))

    def run_event(self, e, state=None):
        apply(self.state if state is None else state, e, self.calendar)

    def audit(self, reason, state=None):
        return [a for a in (self.state if state is None else state)["audit"] if a["reason"] == reason]

    def buys(self, state=None):
        return [(o["etf"], o["state"]) for o in (self.state if state is None else state)["orders"] if o["action"] == "BUY"]

    def test_revision_validation_and_upgrade_matrix(self):
        rules.validate_revision(V224)
        self.assertTrue(all(f(V224) for f in (rules.is_v221, rules.is_v222, rules.is_v223, rules.is_v224)))
        self.assertFalse(rules.is_v224(V223))
        guard = V224["chase_guard"]
        for bad in (
            dict(V223, id="v224-20261217"),                                       # max_day_high_gain missing
            dict(V224, id="v223-20261217"),                                       # v223 has no max_day_high_gain
            dict(V224, id="v224-2026"),
            dict(V224, chase_guard=dict(guard, extra={})),
            dict(V224, chase_guard=dict(guard, max_day_high_gain={"RANGE_ROTATION": "0.020"})),
            dict(V224, chase_guard=dict(guard, max_day_high_gain=dict(guard["max_day_high_gain"], RANGE_ROTATION="1"))),
            dict(V224, chase_guard=dict(guard, max_day_high_gain=dict(guard["max_day_high_gain"], RANGE_ROTATION=0.02))),
            dict(V224, chase_guard=dict(guard, max_day_gain=dict(guard["max_day_gain"], BEAR_DEFENSE="0"))),
        ):
            with self.assertRaises(ValueError, msg=str(bad.get("chase_guard"))):
                rules.validate_revision(bad)
        rules.validate_revision(V223)                                             # the stored v223 revision stays valid
        later = dict(V224, id="v224-20261218")
        self.assertTrue(rules.revision_upgrade_allowed(V223, V224))
        self.assertTrue(rules.revision_upgrade_allowed(V224, later))
        self.assertFalse(rules.revision_upgrade_allowed(V224, V223))
        self.assertFalse(rules.revision_upgrade_allowed(later, V224))
        self.assertEqual(rules.CHASE_GUARD_V224_DEFAULTS["max_day_gain"], rules.CHASE_GUARD_DEFAULTS["max_day_gain"])

    def test_chase_high_inputs(self):
        high = lambda *a: rules.chase_high(*a)
        self.assertEqual(high(V223, "RANGE_ROTATION", "10.10", "10.30", "10.00"), (None, None, None))
        for regime in ("BEAR_DEFENSE", "BULL_OFFENSE"):
            self.assertEqual(high(V224, regime, "10.10", "10.90", "10.00"), (None, None, None), regime)
        limit, gain, used = high(V224, "RANGE_ROTATION", "10.10", "10.20", "10.00")
        self.assertEqual((str(limit), gain == limit, str(used)), ("0.020", True, "10.20"))
        limit, gain, used = high(V224, "RANGE_ROTATION", "0.924", "0.937", "0.913")
        self.assertTrue(gain > limit)
        _, gain, used = high(V224, "RANGE_ROTATION", "10.25", "10.10", "10.00")   # a stale high never undercuts the price
        self.assertEqual((str(used), str(gain)), ("10.25", "0.025"))
        _, gain, used = high(V224, "RANGE_ROTATION", None, "10.10", "10.00")
        self.assertEqual((str(used), str(gain)), ("10.10", "0.01"))
        for day_high, previous in ((None, "10.00"), ("10.20", None), ("0", "10.00"), ("10.20", "0"), (10.2, "10.00"), ("x", "10.00")):
            self.assertEqual(high(V224, "RANGE_ROTATION", "10.10", day_high, previous)[1:], (None, None), (day_high, previous))

    def test_report_refuses_a_pull_back_from_the_limit_in_range_only(self):
        ok = deepcopy(self.state)
        self.run_event(report(price="10.12", high="10.19"), ok)
        self.assertEqual(self.buys(ok), [(CODES[0], "PENDING")])
        self.assertEqual(self.audit("SKIP_CHASE_DAY_HIGH", ok), [])
        self.run_event(report(price="10.12", high="10.20"))
        self.assertEqual(self.buys(), [])
        self.assertFalse(self.state["queue"])
        row, = self.audit("SKIP_CHASE_DAY_HIGH")
        self.assertEqual({k: row[k] for k in ("etf", "regime", "day_high", "day_high_gain", "max_day_high_gain", "day_gain")},
                         dict(etf=CODES[0], regime="RANGE_ROTATION", day_high="10.20", day_high_gain="0.02",
                              max_day_high_gain="0.020", day_gain="0.012"))
        self.assertEqual(self.audit("SKIP_CHASE_DAY_GAIN"), [])
        for regime in ("BEAR_DEFENSE", "BULL_OFFENSE"):
            other = engine.account("50000", strategy_revision=deepcopy(V224))
            self.run_event(report(regime=regime, price="10.12", high="10.60"), other)
            self.assertEqual(self.buys(other), [(CODES[0], "PENDING")], regime)

    def test_day_gain_limit_still_applies_and_is_reported_first(self):
        self.run_event(report(price="10.21", high="10.40"))
        self.assertEqual([a["etf"] for a in self.audit("SKIP_CHASE_DAY_GAIN")], [CODES[0]])
        self.assertEqual(self.audit("SKIP_CHASE_DAY_HIGH"), [])
        bear = engine.account("50000", strategy_revision=deepcopy(V224))
        self.run_event(report(regime="BEAR_DEFENSE", price="10.25", high="10.25"), bear)
        self.assertEqual(len(self.audit("SKIP_CHASE_DAY_GAIN", bear)), 1)

    def test_refused_leader_leaves_the_slot_to_the_next_sector(self):
        self.run_event(report(3, price="10.10", highs={CODES[0]: "10.30", CODES[1]: "10.15", CODES[2]: "10.22"}))
        self.assertEqual(self.buys(), [(CODES[1], "PENDING")])
        self.assertEqual([a["etf"] for a in self.audit("SKIP_CHASE_DAY_HIGH")], [CODES[0], CODES[2]])
        self.assertEqual(self.audit("SKIP_ACCOUNT_LIMIT"), [])

    def test_fill_quote_is_checked_again(self):
        self.run_event(report(price="10.10", high="10.15"))
        spiked = deepcopy(self.state)
        self.run_event(tick(price="10.12", high="10.22"), spiked)              # spiked and fell back after the report
        order, = spiked["orders"]
        self.assertEqual((order["state"], order["close_reason"]), ("CANCELLED", "SKIP_CHASE_DAY_HIGH"))
        self.assertEqual({k: order["chase_guard"][k] for k in ("day_high", "day_high_gain", "max_day_high_gain", "last_price", "prev_close")},
                         dict(day_high="10.22", day_high_gain="0.022", max_day_high_gain="0.020", last_price="10.12",
                              prev_close="10.00"))
        self.assertFalse(spiked["positions"])
        self.assertEqual(spiked["cash"], "50000.00")
        self.run_event(tick(price="10.12", high="10.19"))
        self.assertEqual(self.buys(), [(CODES[0], "FILLED")])
        self.assertEqual(self.state["positions"][CODES[0]]["strategy_revision"]["id"], V224["id"])

    def test_unknown_day_high_passes_with_audit(self):
        self.run_event(report(price="10.10", high=None))
        self.assertEqual(self.buys(), [(CODES[0], "PENDING")])
        self.assertEqual([a["etf"] for a in self.audit("CHASE_HIGH_UNKNOWN")], [CODES[0]])
        self.assertEqual(self.audit("CHASE_GAIN_UNKNOWN"), [])
        self.run_event(tick(price="10.10", high=None))                           # a quote without the day high still fills
        self.assertEqual(self.buys(), [(CODES[0], "FILLED")])

    def test_breadth_of_the_same_day_is_kept_with_the_refusal(self):
        sample = risk(0, "13:00:00", state="NORMAL")
        sample["metrics"] = dict(up_ratio="0.36", board_up_ratio="0.27", breadth_at=sample["at"])
        self.run_event(sample)
        self.run_event(report(price="10.10", high="10.30"))
        row, = self.audit("SKIP_CHASE_DAY_HIGH")
        self.assertEqual((row["sys_risk_state"], row["up_ratio"], row["board_up_ratio"]), ("NORMAL", "0.36", "0.27"))

    def test_v223_accounts_ignore_the_day_high(self):
        old = engine.account("50000", strategy_revision=deepcopy(V223))
        self.run_event(report(price="10.10", high="10.60"), old)
        self.run_event(tick(price="10.10", high="10.60"), old)
        self.assertEqual(self.buys(old), [(CODES[0], "FILLED")])
        self.assertEqual(self.audit("SKIP_CHASE_DAY_HIGH", old) + self.audit("CHASE_HIGH_UNKNOWN", old), [])

    def test_switch_from_v223_guards_new_entries_and_keeps_open_positions(self):
        st = engine.account("50000", strategy_revision=deepcopy(V223))
        self.run_event(report(price="10.10", high="10.60"), st)
        self.run_event(tick(price="10.10", high="10.60"), st)
        self.run_event(dict(event("strategy_revision", 1, "09:00:00"), revision=deepcopy(V224)), st)
        self.assertEqual(st["strategy_revision"]["id"], V224["id"])
        self.assertEqual(st["positions"][CODES[0]]["strategy_revision"]["id"], V223["id"])
        second = report(2, day=1, price="10.10", high="10.30")
        second["choices"] = [c for c in second["choices"] if c["etf"] == CODES[1]]
        self.run_event(second, st)
        self.assertEqual([a["etf"] for a in self.audit("SKIP_CHASE_DAY_HIGH", st)], [CODES[1]])
        self.assertEqual(self.buys(st), [(CODES[0], "FILLED")])

    def test_published_event_reads_the_day_high_of_the_same_frozen_quote(self):
        cutoff = "2026-12-16T13:05:06+08:00"
        seen = "2026-12-16T13:04:57+08:00"
        product = dict(rule=dict(verified=True, settlement_cycle="T+1", price_limit_ratio="0.2",
                                 scope="domestic_passive_sector"), trade_unit=100)
        frozen = dict(id="r1", at="2026-12-16T13:10:45+08:00", data_as_of=cutoff, round_slot="13:05",
                      sectors=dict(a=dict(state="UP")), candidates={"X": [{"sector_id": "a"}]},
                      input_meta=dict(mapping_version="m1", octop=dict(
                          market_snapshot_id="s1", input_cutoff=cutoff, buy_priority_order=["a"],
                          buy_priority_warnings={}, etf_choices=dict(a=["X"]))))

        def ctx(market_quote, **extra):
            body = dict(cutoff=cutoff, mapping=dict(version="m1", products=dict(X=product)),
                        request=dict(round_slot="13:05", trade_date="2026-12-16", market_snapshot_id="s1",
                                     evidence=dict(a=dict(etf_options=dict(products=[
                                         dict(etf="X", quote=dict(price_cny="0.924", prev_close="0.913", observed_at=seen))]))),
                                     etf_pair_facts=dict(a=dict(X=dict(entry_allowed=True, known_exposure="1.0", observed_turnover=dict(
                                         mean_amount_cny="50000000", sessions=5))))))
            if market_quote is not None:
                body["market_quotes"] = {"X": market_quote}
            return body

        choice = lambda context, revision=V224: published_event(frozen, context, "RANGE_ROTATION", {},
                                                                strategy_revision=revision)["choices"][0]
        good = dict(observed_at=seen, price_cny="0.924", high_cny="0.937", pre_close_cny="0.913")
        self.assertEqual({k: choice(ctx(good))[k] for k in ("reference_price", "prev_close", "day_high")},
                         dict(reference_price="0.924", prev_close="0.913", day_high="0.937"))
        for name, row in (
            ("no snapshot", None),
            ("no high", {k: v for k, v in good.items() if k != "high_cny"}),
            ("another observation", dict(good, observed_at="2026-12-16T13:04:51+08:00")),
            ("after the cutoff", dict(good, observed_at="2026-12-16T13:05:30+08:00")),
            ("numeric high", dict(good, high_cny=0.937)),
            ("not a quote", "0.937"),
        ):
            self.assertIsNone(choice(ctx(row))["day_high"], name)
        self.assertNotIn("day_high", choice(ctx(good), V223))
        projected = published_event(frozen, ctx(good), "RANGE_ROTATION", {},
                                    strategy_revision=V223, policy_contract=True)
        facts = projected["choices"][0]
        self.assertEqual((projected["projection_version"], facts["prev_close"], facts["day_high"]),
                         (1,"0.913","0.937"))
        self.assertEqual(facts["daily_trend"]["status"],"UNKNOWN")
        late = published_event(frozen, ctx(dict(good,observed_at="2026-12-16T13:10:00+08:00")),
                               "RANGE_ROTATION",{},strategy_revision=V223,policy_contract=True)
        self.assertEqual(late["choices"][0]["fact_quality"]["day_high"],"MISSING_OR_LATE_HIGH")
        st = engine.account("50000", strategy_revision=deepcopy(V224))
        projected = published_event(frozen, ctx(good), "RANGE_ROTATION", {}, strategy_revision=V224)
        projected["choices"][0]["verified"] = True                             # the fixture product has no admission record
        apply(st, projected, Calendar(["2026-12-16", "2026-12-17"]))
        row, = self.audit("SKIP_CHASE_DAY_HIGH", st)                            # 2026-12-16 588200.SH: +1.20% now, +2.63% high
        self.assertEqual((row["day_high"], row["day_high_gain"][:8], row["day_gain"][:8]), ("0.937", "0.026286", "0.012048"))

    def test_cancellation_notice_states_the_high_and_the_limit(self):
        text = cancellation_reason(dict(reason="SKIP_CHASE_DAY_HIGH", last_price="10.12", prev_close="10.00",
                                        day_high="10.22", day_high_gain="0.022", max_day_high_gain="0.020"))
        self.assertEqual(text, "日内最高价 10.22 元较昨收 10.00 元上涨 2.20%，达到当前档位禁追高上限 2.00%（最新价 10.12 元）")


class V224Switch(freeze.V221Switch):
    """The stored v223 account starts with the v224 target pending and switches before the premarket."""

    test_pending_start_switch_in_one_transaction_and_restart = None
    test_worker_switches_before_premarket_only = None

    def test_v223_account_starts_pending_and_the_worker_switches_before_premarket(self):
        from modules.strategy_hermes.stage2 import v22_worker

        self.assertIsNone(self.account(V223).pending_revision)
        store = self.account(V224)                                   # configured upgrade: starts pending
        self.assertEqual(store.pending_revision, V224)
        self.assertEqual(self.stored(), (V223, V223))
        worker = object.__new__(v22_worker.LiveV22Worker)
        worker.store, worker.strategy_revision = store, V224
        worker._switch_revision(DAYS[1])
        self.assertEqual(self.stored(), (V224, V224))
        history, = store.read()["revision_history"]
        self.assertEqual((history["id"], history["previous"], history["effective_at"]),
                         (V224["id"], V223["id"], DAYS[1] + "T09:00:00+08:00"))
        self.assertIsNone(self.account(V224).pending_revision)       # restart after the switch passes
        with self.assertRaisesRegex(ValueError, "account configuration changed"):
            self.account(V223)                                        # rollback stays rejected
