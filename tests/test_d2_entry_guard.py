"""Unit tests for D2: entry guard (anchor cap, wait/recovery, independent expiry, slippage decoupling, P0 & v3)."""
from copy import deepcopy
from datetime import date, datetime, timedelta
from decimal import Decimal as D
import unittest

from modules.strategy_hermes import account_v22 as engine
from modules.strategy_hermes import entry_guard
from modules.strategy_hermes import strategy_policy as sp
from modules.strategy_hermes.simulator import Calendar, affordable, buy, new_book
from modules.strategy_hermes.stage2 import v22_monitor, v22_replay
from test_v226_staged_and_stop_recovery import COSTS, V226


DAYS = ["2026-12-30", "2026-12-31", "2027-01-04"]


def _policy_v3(*, mode="ENFORCE", morning_gap="0.004", intraday_gap="0.004", wait_seconds=90, recheck=2):
    base = sp.normalize_policy(None, sp.VALIDATOR, V226)
    base["entry_guard"] = dict(
        anchor_cap=dict(
            mode=mode,
            max_anchor_gap_morning=morning_gap,
            max_anchor_gap_intraday=intraday_gap,
            tick_size="0.001",
            paths=["REPORT_ENTRY"],
        ),
        wait_recovery=dict(
            mode=mode,
            wait_seconds=wait_seconds,
            recheck_samples=recheck,
        ),
        high_vwap=dict(mode="SHADOW", high_vwap_gap="0.005"),
        pulse_support=dict(mode="SHADOW", windows_seconds=[30, 60, 180]),
    )
    return base


def _report_515980(*, slot="09:35", at="2026-12-31T09:35:05+08:00", ref="0.744", etf="515980.SH", rid="rep-ai"):
    return dict(
        id=rid,
        kind="report",
        published=True,
        at=at,
        data_at=at,
        slot=slot,
        regime="BEAR_DEFENSE",
        sectors={"kaipanla:ai": {"state": "UP", "buy_priority": 1, "evidence_key": "ev-ai"}},
        choices=[dict(
            sector="kaipanla:ai",
            etf=etf,
            verified=True,
            limit_ratio="0.10",
            exposure="0.60",
            turnover="200000000",
            reference_price=ref,
            prev_close="0.740",
            day_high="0.744",
            atr="0.020",
        )],
    )


def _quote(at, obs, *, etf="515980.SH", price="0.746", ask="0.746", bid="0.745",
           book_at=None, ask_depth="50000", tradeable=True, pre_close="0.740", high="0.749"):
    return dict(
        id=f"q:{at}:{obs}:{book_at or obs}:{ask}",
        kind="quote",
        etf=etf,
        at=at,
        data_at=obs,
        depth_order_ids=None,
        quote=dict(
            code=etf,
            observed_at=obs,
            book_observed_at=book_at or obs,
            price_cny=price,
            pre_close_cny=pre_close,
            high_cny=high,
            bid1_cny=bid,
            ask1_cny=ask,
            ask1_depth_cny=ask_depth,
            tradeable=tradeable,
            volume_shares="10000000",
            amount_cny="7442000",
        ),
    )


class D2EntryGuardTests(unittest.TestCase):
    def _state(self, *, mode="ENFORCE", capital="50000.00", costs=COSTS, recheck=2, wait_seconds=90):
        state = engine.account(capital, costs=costs, strategy_revision=V226)
        state["regime"] = "BEAR_DEFENSE"
        if mode is not None:
            pol = _policy_v3(mode=mode, recheck=recheck, wait_seconds=wait_seconds)
            sp.apply_policy(
                state,
                dict(version=1, policy=pol, sha256=sp.fingerprint(pol), validator=sp.V3),
                "2026-12-31T09:00:00+08:00",
            )
        return state

    def test_anchor_cap_calculation_and_slippage_decoupling(self):
        cfg = _policy_v3()["entry_guard"]
        self.assertEqual(str(entry_guard.compute_anchor_cap("0.744", "09:35", cfg)), "0.746")
        self.assertEqual(str(entry_guard.compute_anchor_cap("0.744", "10:35", cfg)), "0.746")
        # Section 5.2 exact example: 6600 @ 0.746, 1bp, min fee 5 -> trade=4923.60, slippage=0.49, cash_deduct=4929.09
        rules = engine._build_rules(COSTS)
        book = new_book(rules)
        book["cash"] = "4929.09"
        self.assertEqual(affordable(D("4929.09"), rules, D("0.746"), 100), 6600)
        self.assertEqual(affordable(D("4928.60"), rules, D("0.746"), 100), 6500)
        filled = buy(book, rules, 6600, D("0.746"), date(2026, 12, 31), date(2027, 1, 4))
        self.assertEqual(filled["raw_price"], "0.746")
        self.assertEqual(filled["trade_amount"], "4923.60")
        self.assertEqual(filled["slippage_cny"], "0.49")
        self.assertEqual(filled["amount"], "4924.09")
        self.assertEqual(filled["fee"], "5.00")
        self.assertEqual(filled["cost_model_version"], "slippage-separated-v1")
        self.assertEqual(book["cash"], "0.00")

    def test_v3_policy_validation_bounds_and_p0_baseline(self):
        pol = _policy_v3(mode="ENFORCE")
        self.assertEqual(sp.validator(pol), "etf-policy-3")
        self.assertEqual(sp.validate(pol), pol)
        # Mode mismatch rejected
        bad_pair = deepcopy(pol)
        bad_pair["entry_guard"]["wait_recovery"]["mode"] = "SHADOW"
        with self.assertRaises(sp.Error):
            sp.validate(bad_pair)
        # ADD path enforce rejected
        bad_path = deepcopy(pol)
        bad_path["entry_guard"]["anchor_cap"]["paths"] = ["REPORT_ENTRY", "STAGED_DIP_ADD"]
        with self.assertRaises(sp.Error):
            sp.validate(bad_path)
        # High VWAP and pulse enforce rejected
        for field in ("high_vwap", "pulse_support"):
            bad = deepcopy(pol)
            bad["entry_guard"][field]["mode"] = "ENFORCE"
            with self.assertRaises(sp.Error):
                sp.validate(bad)
        # Implicit P0 baseline works even with no policy_version
        bare = engine.account("50000.00", costs=COSTS, strategy_revision=V226)
        b1 = entry_guard.p0_baseline_snapshot(bare, fallback_defaults=sp.defaults)
        b2 = entry_guard.p0_baseline_snapshot(bare, fallback_defaults=sp.defaults)
        self.assertTrue(b1["baseline_id"].startswith("P0-"))
        self.assertEqual(b1["baseline_id"], b2["baseline_id"])

    def test_first_pass_at_or_below_cap_fills_immediately_and_preserves_raw_price(self):
        cal = Calendar(DAYS)
        state = self._state(mode="ENFORCE")
        v22_replay.apply(state, _report_515980(), cal)
        o = state["orders"][0]
        self.assertEqual(o["entry_cap_price"], "0.746")
        self.assertTrue(o["opportunity_id"].startswith("opp-"))
        # Gate not yet open at 09:41:14 -> WAIT_MORNING_GATE, no entry_wait started
        v22_replay.apply(state, _quote("2026-12-31T09:41:15+08:00", "2026-12-31T09:41:11+08:00",
                                       book_at="2026-12-31T09:41:14+08:00", ask="0.749", bid="0.748", price="0.748"), cal)
        self.assertEqual(o["last_block"], "WAIT_MORNING_GATE")
        self.assertNotIn("entry_wait", o)
        # First eligible frame at cap (0.746) fills immediately without waiting for second frame
        v22_replay.apply(state, _quote("2026-12-31T09:41:16+08:00", "2026-12-31T09:41:15+08:00",
                                       book_at="2026-12-31T09:41:16+08:00", ask="0.746", bid="0.745", price="0.746"), cal)
        self.assertEqual(o["state"], "FILLED")
        pos = state["positions"]["515980.SH"]
        self.assertEqual(pos["raw_buy_price"], "0.746")
        self.assertNotEqual(pos["first_cost"], "0.746")  # includes simulated slippage
        self.assertEqual(pos["entry_cap_price"], "0.746")

    def test_over_cap_waits_ignores_retry_book_and_confirms_two_independent_samples(self):
        cal = Calendar(DAYS)
        state = self._state(mode="ENFORCE", recheck=2, wait_seconds=90)
        v22_replay.apply(state, _report_515980(), cal)
        o = state["orders"][0]
        # Four consecutive over-cap quotes (0.747 / 0.749) with thin depth never increment retry_book
        for sec, ask in ((16, "0.749"), (22, "0.749"), (28, "0.747"), (34, "0.749")):
            v22_replay.apply(state, _quote(f"2026-12-31T09:41:{sec:02d}+08:00", f"2026-12-31T09:41:{sec-1:02d}+08:00",
                                           book_at=f"2026-12-31T09:41:{sec:02d}+08:00",
                                           ask=ask, bid="0.745", price=ask, ask_depth="100"), cal)
        self.assertEqual(o["state"], "PENDING")
        self.assertEqual(o["last_block"], "WAIT_ENTRY_PRICE")
        self.assertEqual(o["retries"], 0)
        self.assertEqual(o["entry_wait"]["deadline_at"], "2026-12-31T09:42:46+08:00")
        # Pullback sample 1 at 0.746
        v22_replay.apply(state, _quote("2026-12-31T09:41:41+08:00", "2026-12-31T09:41:40+08:00",
                                       book_at="2026-12-31T09:41:41+08:00", ask="0.746", bid="0.745", price="0.746"), cal)
        self.assertEqual(o["state"], "PENDING")
        self.assertEqual(o["last_block"], "WAIT_ENTRY_RECOVERY")
        # Duplicate book_at must NOT count as second confirmation
        v22_replay.apply(state, _quote("2026-12-31T09:41:42+08:00", "2026-12-31T09:41:41+08:00",
                                       book_at="2026-12-31T09:41:41+08:00", ask="0.746", bid="0.745", price="0.746"), cal)
        self.assertEqual(o["state"], "PENDING")
        # Independent pullback sample 2 at 0.746 confirms and fills
        v22_replay.apply(state, _quote("2026-12-31T09:41:44+08:00", "2026-12-31T09:41:43+08:00",
                                       book_at="2026-12-31T09:41:44+08:00", ask="0.746", bid="0.745", price="0.746"), cal)
        self.assertEqual(o["state"], "FILLED")
        self.assertEqual(state["positions"]["515980.SH"]["raw_buy_price"], "0.746")

    def test_independent_expiry_clock_fires_during_outage_and_same_tick_precedence(self):
        cal = Calendar(DAYS)
        state = self._state(mode="ENFORCE", recheck=2, wait_seconds=90)
        v22_replay.apply(state, _report_515980(), cal)
        v22_replay.apply(state, _quote("2026-12-31T09:41:16+08:00", "2026-12-31T09:41:15+08:00",
                                       book_at="2026-12-31T09:41:16+08:00", ask="0.749", bid="0.748", price="0.748"), cal)
        o = state["orders"][0]
        self.assertEqual(o["entry_wait"]["deadline_at"], "2026-12-31T09:42:46+08:00")
        # Even if a valid quote arrives at the exact deadline instant, expiry wins
        v22_replay.apply(state, _quote("2026-12-31T09:42:46+08:00", "2026-12-31T09:42:45+08:00",
                                       book_at="2026-12-31T09:42:46+08:00", ask="0.745", bid="0.744", price="0.745"), cal)
        self.assertEqual(o["state"], "CANCELLED")
        self.assertEqual(o["close_reason"], "ENTRY_WAIT_EXPIRED")

        # Outage expiry via QuoteMonitor.sweep_expiry skips depth calls completely
        state2 = self._state(mode="ENFORCE", recheck=2, wait_seconds=90)
        v22_replay.apply(state2, _report_515980(rid="rep-outage"), cal)
        v22_replay.apply(state2, _quote("2026-12-31T09:41:16+08:00", "2026-12-31T09:41:15+08:00",
                                        book_at="2026-12-31T09:41:16+08:00", ask="0.749", bid="0.748", price="0.748"), cal)
        events_seen = []

        class MemStore:
            class _L:
                ns = "test:d2"
            ledger = _L()
            def read(self):
                return state2
            def process(self, ev):
                events_seen.append(ev)
                v22_replay.apply(state2, ev, cal)
                return state2

        mon = v22_monitor.QuoteMonitor(
            MemStore(), DAYS, lambda: {}, lambda codes: (_ for _ in ()).throw(AssertionError("depth must not be called")),
            lambda: datetime.fromisoformat("2026-12-31T09:42:50+08:00"), failure_threshold=3,
        )
        self.assertEqual(mon.sweep_expiry(), 1)
        self.assertEqual(state2["orders"][0]["state"], "CANCELLED")
        self.assertEqual(state2["orders"][0]["close_reason"], "ENTRY_WAIT_EXPIRED")
        self.assertEqual(events_seen[0]["kind"], "entry_expiry")

    def test_off_and_shadow_modes_match_original_account(self):
        cal = Calendar(DAYS)
        base = self._state(mode=None)
        off = self._state(mode="OFF")
        shadow = self._state(mode="SHADOW")
        for s in (base, off, shadow):
            v22_replay.apply(s, _report_515980(), cal)
            v22_replay.apply(s, _quote("2026-12-31T09:41:16+08:00", "2026-12-31T09:41:15+08:00",
                                       book_at="2026-12-31T09:41:16+08:00", ask="0.749", bid="0.748", price="0.748"), cal)
        self.assertEqual(base["cash"], off["cash"])
        self.assertEqual(base["cash"], shadow["cash"])
        self.assertEqual(base["orders"][0]["state"], "FILLED")
        self.assertEqual(off["orders"][0]["state"], "FILLED")
        self.assertEqual(shadow["orders"][0]["state"], "FILLED")


if __name__ == "__main__":
    unittest.main()
