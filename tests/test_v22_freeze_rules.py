from copy import deepcopy
from decimal import Decimal as D
from unittest import TestCase

from modules.strategy_hermes import account_v22 as engine, ratchet_v22 as rules
from modules.strategy_hermes.simulator import Calendar
from modules.strategy_hermes.stage2.v22_replay import apply
from test_engine_v22 import DAYS, candidate, published, quote


# Isolated test fixture; no production fallback values are distributed.
REVISION = {"id": rules.FREEZE_REVISION, "fallback_atr": {
    "BEAR_DEFENSE": {"0.10": ".0290", "0.20": ".0406"},
    "RANGE_ROTATION": {"0.10": ".0350", "0.20": ".0490"},
    "BULL_OFFENSE": {"0.10": ".0375", "0.20": ".0525"},
}}


class FreezeRules(TestCase):
    def setUp(self):
        self.calendar = Calendar(DAYS)
        self.code = candidate(1)["etf"]
        self.state = engine.account("50000", strategy_revision=REVISION)

    def report(self, day=0, hour="09:35:00", key="first", **changes):
        ev = published(day=day, hour=hour)
        ev["choices"][0].update(atr=None, explicit_selection=True)
        ev["sectors"]["1"].update(phase="STRENGTHEN", evidence_key=key, data_as_of=ev["data_at"], **changes)
        return ev

    def run_event(self, event):
        apply(self.state, event, self.calendar)

    def open_and_stop(self):
        self.run_event(self.report())
        self.run_event(quote())
        self.run_event(quote(hour="13:00:00", price="9.7"))
        self.assertEqual(engine.active(self.state, self.code)["reason"], "STOP_LOSS_HIT")
        return self.state["positions"][self.code]

    def rebound(self, clock="09:38:04", price="10", **fields):
        fields = dict(prev_close="9.8", amount_cny="990", volume_shares="100",
                      low_cny="9.5", high_cny="10.5") | fields
        return quote(day=1, hour=clock, price=price, **fields)

    def test_six_cells_missing_and_measured_atr(self):
        for regime, expected in zip(REVISION["fallback_atr"],
                                    ((".02320", ".03248"), (".03150", ".04410"), (".0375", ".0525"))):
            for limit, stop in zip((".10", ".20"), expected):
                lines = rules.levels(regime, None, limit, revision=REVISION)
                self.assertEqual(D(lines["stop"]), D(stop))
                self.assertTrue(lines["atr_missing"])
                measured = rules.levels(regime, ".04", limit, revision=REVISION)
                self.assertEqual(measured["effective_atr"], "0.04")
                self.assertFalse(measured["atr_missing"])
        for bad in ({}, dict(REVISION, fallback_atr={}), dict(REVISION, id="next")):
            with self.assertRaises(ValueError):
                engine.account("1000", strategy_revision=bad)

    def test_entry_and_exit_use_same_basis_and_legacy_orders_keep_rules(self):
        self.run_event(self.report())
        self.state["strategy_revision"]["fallback_atr"]["BEAR_DEFENSE"]["0.10"] = ".021"
        self.run_event(quote(price="10.09"))
        pos = self.state["positions"][self.code]
        self.assertIsNone(pos["atr"])
        self.assertEqual(pos["lines"]["effective_atr"], self.state["orders"][0]["effective_atr"])
        self.assertEqual(pos["atr_facts"]["atr_reason"], "NO_MEASURED_ATR")
        self.state = engine.account("50000")
        self.run_event(self.report())
        self.state["strategy_revision"] = REVISION
        self.run_event(quote(price="10.09"))
        self.assertEqual(self.state["orders"][0]["close_reason"], "SKIP_PRICE_DEVIATION")

    def test_overnight_wait_then_cancel_once_after_restart(self):
        pos = self.open_and_stop()
        self.run_event(self.report(1, key="am"))
        self.run_event(self.rebound("09:36:00", "9.99"))
        self.assertNotIn("reviewed_day", engine.active(self.state, self.code))
        self.state = deepcopy(self.state)
        self.run_event(self.rebound())
        pos = self.state["positions"][self.code]
        self.assertTrue(pos["cancelled_stop"])
        self.assertEqual(D(pos["stop_loss_price"]), D("9.95"))
        self.run_event(self.rebound("09:39:00", "9.94"))
        self.assertNotIn(self.code, self.state["positions"])
        self.run_event(self.report(1, hour="10:35:00", key="next"))
        self.assertEqual(self.state["audit"][-1]["reason"], "SKIP_STOPPED_TODAY")

    def test_deadline_uses_arrival_clock_and_strict_crash_boundaries(self):
        pos = self.open_and_stop()
        o = engine.active(self.state, self.code)
        for observed, received, price, direction, expected in (
            ("09:34:55", "09:34:57", "9.653", None, "WAIT"),
            ("09:34:55", "09:34:57", "9.652", None, "FILL"),
            ("09:35:00", "09:35:01", "10", "HOLD", "CANCEL"),
            ("09:39:59", "09:39:59", "10", None, "WAIT"),
            ("09:39:59", "09:40:00", "10", None, "FILL"),
            ("09:39:59", "09:40:00", "10", "UP", "CANCEL"),
            ("09:39:59", "09:40:01", "10", "UP", "FILL"),
        ):
            q = self.rebound(observed, price)["quote"]
            with self.subTest(observed=observed, received=received, price=price, direction=direction):
                self.assertEqual(rules.overnight(o, pos, q, direction,
                                 received_at=DAYS[1] + "T" + received + "+08:00"), expected)
        q = self.rebound("09:39:58", prev_close=None)["quote"]
        self.assertEqual(rules.overnight(o, pos, q, "UP"), "WAIT")
        self.assertEqual(rules.overnight(o, pos, q | {"price_cny": "9.602"}, None), "FILL")

    def test_last_cutoff_does_not_fill_without_bid(self):
        self.open_and_stop()
        self.run_event(self.rebound("09:40:00", bid1_cny=None))
        item = engine.active(self.state, self.code)
        self.assertEqual(item["last_block"], "WAIT_BID")
        self.assertEqual(item["reviewed_day"], DAYS[1])
        self.run_event(self.report(1, "09:40:01", "late"))
        self.run_event(self.rebound("09:40:02"))
        self.assertNotIn(self.code, self.state["positions"])

    def test_previous_trade_day_net_reentry_requires_each_piece_of_evidence(self):
        pos = self.open_and_stop()
        # Independent monetary fixture including prior reductions; accounting wiring has its own tests.
        pos.update(fee_basis="NET", fee_version="fixture-fee")
        self.run_event(self.rebound("09:40:00"))
        close = self.state["closed"][self.code]
        settled = self.state["stop_settlements"][self.code]
        self.assertEqual(settled["realized_pnl"], "0.00")
        self.assertEqual(settled["stop_triggered_date"], DAYS[0])
        base = deepcopy(self.state)
        for mutation in ("positive", "zero", "loss", "old_gross", "wrong_day", "same_day", "duplicate",
                         "unselected", "wrong_phase", "wrong_sector", "stale", "reused", "missing_key"):
            with self.subTest(mutation=mutation):
                self.state = deepcopy(base)
                record = self.state["stop_settlements"][self.code]
                ev = self.report(1, "10:35:00", "new")
                s = ev["sectors"]["1"]
                if mutation == "positive":
                    record["realized_pnl"] = ".01"
                elif mutation == "loss":
                    record["realized_pnl"] = "-.01"
                elif mutation == "old_gross":
                    record["fee_basis"] = "GROSS"
                elif mutation == "wrong_day":
                    record["stop_triggered_date"] = "2026-11-19"
                elif mutation == "same_day":
                    record["stop_triggered_date"] = DAYS[1]
                elif mutation == "duplicate":
                    s["duplicate_evidence"] = True
                elif mutation == "unselected":
                    ev["choices"][0]["explicit_selection"] = False
                elif mutation == "wrong_phase":
                    s["phase"] = "MAINTAIN"
                elif mutation == "wrong_sector":
                    record["sector"] = "other"
                elif mutation == "stale":
                    s["data_as_of"] = close
                elif mutation == "reused":
                    s["evidence_key"] = "first"
                elif mutation == "missing_key":
                    del s["evidence_key"]
                self.run_event(ev)
                if mutation in ("positive", "zero"):
                    self.assertEqual(engine.active(self.state, self.code)["action"], "BUY")
                    self.assertIn("new", record["evidence_keys"])
                else:
                    self.assertEqual(self.state["audit"][-1]["reason"], "SKIP_STOPPED_TODAY")

    def test_backfill_does_not_grant_old_position_new_time_exit_exemption(self):
        pos = rules.open_position("10", DAYS[0], "BEAR_DEFENSE", None, ".10")
        pos.update(time_exit_atr=None, atr=".005")
        q = quote(day=3, hour="14:05:00", price="10.06")["quote"]
        self.assertEqual(rules.on_price(pos, q, 3), "TIME_EXIT_MAX_DAYS")
