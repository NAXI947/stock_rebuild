from copy import deepcopy
from decimal import Decimal as D
from unittest import TestCase

from modules.strategy_hermes import account_v22 as engine, ratchet_v22 as rules
from modules.strategy_hermes.simulator import Calendar, moment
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


# ---------------- OCTOP v2.2.1 revision rules (section 4.1) ----------------
import json as _json
import os as _os
from datetime import timedelta as _timedelta
from pathlib import Path as _Path
from types import SimpleNamespace as _NS
from unittest import skipUnless as _skip_unless
from unittest.mock import MagicMock as _Mock, patch as _patch

V221 = dict(REVISION, id="v221-20261210", sys_risk=dict(rules.SYS_RISK_DEFAULTS))
GOLDEN = _Path(__file__).parent / "fixtures" / "v22_replay_golden_40ea665.json"


class V221Revision(TestCase):
    setUp = FreezeRules.setUp
    report = FreezeRules.report
    run_event = FreezeRules.run_event

    def test_frozen_event_streams_replay_field_by_field(self):
        fixture = _json.loads(GOLDEN.read_text(encoding="utf-8"))
        for name, case in fixture["cases"].items():
            with self.subTest(case=name):
                state = (engine.account("50000", strategy_revision=deepcopy(case["revision"])) if case["revision"]
                         else engine.account("50000"))
                for item in case["events"]:
                    apply(state, deepcopy(item), Calendar(fixture["days"]))
                self.assertEqual(_json.loads(_json.dumps(state)), case["state"])

    def test_weak_stream_under_v221_and_after_a_switch(self):
        fixture = _json.loads(GOLDEN.read_text(encoding="utf-8"))
        events, golden = fixture["cases"]["freeze_weak"]["events"], fixture["cases"]["freeze_weak"]["state"]
        sales = lambda state: [(o["etf"], o["reason"], o["state"], o["at"]) for o in state["orders"] if o["action"] != "BUY"]
        fresh = []                                     # the 5-second monitor's quote right before each round
        for i, item in enumerate(events):
            if item["kind"] == "report" and item["slot"] in ("10:35", "13:05"):
                stamp = (moment(item["at"]) - _timedelta(seconds=5)).isoformat()
                for later in events[i + 1:]:
                    if later["kind"] != "quote":
                        break
                    q = deepcopy(later)
                    q["at"] = q["data_at"] = q["quote"]["observed_at"] = stamp
                    q["id"] += "-fresh"
                    fresh.append((i, q))
        stream = list(events)
        for i, q in reversed(fresh):
            stream.insert(i, q)
        state = engine.account("50000", strategy_revision=deepcopy(V221))
        for item in stream:
            apply(state, deepcopy(item), Calendar(fixture["days"]))
        skips = [(a["reason"], a["etf"]) for a in state["audit"] if a["reason"].startswith("SKIP_WEAK")]
        self.assertEqual(skips, [("SKIP_WEAK_T0_LOCKED", "510001.SH"), ("SKIP_WEAK_T0_LOCKED", "510002.SH"),
                                 ("SKIP_WEAK_MORNING_SLOT", "510001.SH"), ("SKIP_WEAK_MORNING_SLOT", "510003.SH")])
        self.assertEqual([(etf, reason, st) for etf, reason, st, _ in sales(state)],
                         [("510002.SH", "AI_FIRST_WEAK_REDUCE", "FILLED"), ("510003.SH", "AI_FIRST_WEAK_REDUCE", "FILLED"),
                          ("510002.SH", "AI_WEAK_CROSS_DAY_2", "FILLED"), ("510003.SH", "AI_WEAK_CROSS_DAY_2", "FILLED")])
        self.assertEqual(state["positions"]["510001.SH"]["weak_days"], [])  # no blind 09:30 sale, no 09:35 count
        switched = engine.account("50000", strategy_revision=deepcopy(REVISION))
        for item in events:
            if item["kind"] == "premarket" and item["at"].startswith(DAYS[1]):
                self.switch(switched)                   # positions opened before keep the frozen rules
            apply(switched, deepcopy(item), Calendar(fixture["days"]))
        self.assertEqual(switched["strategy_revision"]["id"], V221["id"])
        self.assertEqual(sales(switched), sales(golden))

    def test_registered_revisions_and_upgrade_path(self):
        rules.validate_revision(REVISION)
        rules.validate_revision(V221)
        for bad in (dict(V221, id="v221-2026"), dict(V221, id="v222-20261210"), dict(REVISION, sys_risk={}),
                    dict(V221, sys_risk=dict(V221["sys_risk"], lock_minutes=0)),
                    dict(V221, sys_risk={k: v for k, v in V221["sys_risk"].items() if k != "b_drop"}),
                    dict(V221, sys_risk=dict(V221["sys_risk"], late_slots=["14:30"]))):
            with self.assertRaises(ValueError):
                rules.validate_revision(bad)
        self.assertTrue(rules.revision_upgrade_allowed(REVISION, V221))
        self.assertTrue(rules.revision_upgrade_allowed(V221, dict(V221, id="v221-20261231")))
        self.assertFalse(rules.revision_upgrade_allowed(V221, REVISION))
        self.assertFalse(rules.revision_upgrade_allowed(V221, V221))

    def switch(self, state, day=1, hour="09:00:00"):
        stamp = DAYS[day] + "T" + hour + "+08:00"
        apply(state, dict(id="revision:" + stamp, kind="strategy_revision", at=stamp, data_at=stamp, revision=V221),
              self.calendar)

    def test_switch_event_records_history_and_keeps_old_positions_on_their_rules(self):
        self.run_event(self.report())
        self.run_event(quote())
        self.switch(self.state)
        self.assertEqual(self.state["strategy_revision"], V221)
        self.assertEqual(self.state["revision_history"][0]["previous"], rules.FREEZE_REVISION)
        self.assertEqual(self.state["positions"][self.code]["strategy_revision"]["id"], rules.FREEZE_REVISION)
        late = engine.account("50000", strategy_revision=REVISION)
        with self.assertRaisesRegex(ValueError, "before the open"):
            self.switch(late, hour="09:31:00")
        pending = engine.account("50000", strategy_revision=REVISION)
        apply(pending, self.report(day=1, hour="08:50:00"), self.calendar)
        with self.assertRaisesRegex(ValueError, "pending buys"):
            self.switch(pending)
        back = deepcopy(self.state)
        with self.assertRaisesRegex(ValueError, "allowed upgrade"):
            apply(back, dict(id="back", kind="strategy_revision", at=DAYS[2] + "T09:00:00+08:00",
                             data_at=DAYS[2] + "T09:00:00+08:00", revision=REVISION), self.calendar)

    def test_both_published_paths_use_the_effective_account_revision(self):
        from modules.strategy_hermes.stage2 import v22_worker

        store = _Mock()
        store.read_locked.return_value = {"strategy_revision": REVISION}
        frozen = object.__new__(v22_worker.FrozenWorker)
        frozen.store, frozen.actions, frozen.next_action = store, [], 0
        frozen.strategy_revision = V221
        frozen.sessions = {DAYS[0]: dict(regime="BEAR_DEFENSE", atr_by_code={})}
        report = dict(at=DAYS[0] + "T09:35:00+08:00", input_meta=dict(octop=dict(etf_choices={"1": ["510001.SH"]})))
        with _patch.object(v22_worker, "published_event", return_value=dict(id="e")) as built:
            frozen.published(_Mock(), report, {})
        self.assertEqual(built.call_args.kwargs["strategy_revision"], REVISION)
        live = object.__new__(v22_worker.LiveV22Worker)
        live.store, live.strategy_revision, live.calendar_path = store, V221, None
        live.source = _Mock()
        live.source._stored_regime.return_value = {"market_regime": "RANGE_ROTATION"}
        live.source._exit_inputs.return_value = {"atr20": None}
        with _patch.object(v22_worker, "published_event", return_value=dict(id="e")) as built, \
                _patch.object(v22_worker, "runtime_calendar", return_value=DAYS):
            live.published(_Mock(), report, {})
        self.assertEqual(built.call_args.kwargs["strategy_revision"], REVISION)
        self.assertIsNone(built.call_args.kwargs["daily_by_code"])


@_skip_unless(_os.environ.get("STAGE2_TEST_ENV_FILE"), "requires isolated PostgreSQL")
class V221Switch(TestCase):
    def setUp(self):
        from dataclasses import replace
        from uuid import uuid4

        from modules.strategy_hermes.simulator import V2_2
        from modules.strategy_hermes.stage2.postgres import PostgresLedger
        from modules.strategy_hermes.stage2.settings import Settings

        settings = Settings.read(_os.environ["STAGE2_TEST_ENV_FILE"])
        self.ns = settings.redis_prefix + "v221-switch:" + uuid4().hex
        self.ledger = PostgresLedger(replace(settings, namespace=self.ns, env="development", evaluation_rule=V2_2), "LIVE")
        self.ledger.migrate()
        self.addCleanup(self.clean)

    def clean(self):
        with self.ledger._connect() as conn, conn.transaction():
            for table in ("v22_quotes", "v22_receipts", "v22_accounts"):
                conn.execute(f"DELETE FROM {table} WHERE ns=%s", (self.ns,))
            conn.execute("DELETE FROM outbox WHERE ns=%s", (self.ns,))

    def account(self, revision):
        from modules.strategy_hermes.stage2.v22_replay import LiveAccount

        store = LiveAccount(self.ledger)
        store.initialize("50000", DAYS, strategy_revision=revision)
        return store

    def stored(self):
        with self.ledger._connect() as conn:
            config, body = conn.execute("SELECT config,body FROM v22_accounts WHERE ns=%s", (self.ns,)).fetchone()
        load = lambda v: _json.loads(v) if isinstance(v, str) else v
        return load(config)["strategy_revision"], load(body)["strategy_revision"]

    def test_pending_start_switch_in_one_transaction_and_restart(self):
        self.assertIsNone(self.account(REVISION).pending_revision)
        store = self.account(V221)                                   # configured upgrade: starts pending
        self.assertEqual(store.pending_revision, V221)
        self.assertEqual(self.stored(), (REVISION, REVISION))
        stamp = DAYS[1] + "T09:00:00+08:00"
        store.process(dict(id="revision:" + stamp, kind="strategy_revision", at=stamp, data_at=stamp, revision=V221))
        self.assertEqual(self.stored(), (V221, V221))
        self.assertIsNone(store.pending_revision)
        self.assertIsNone(self.account(V221).pending_revision)       # restart after the switch passes
        with self.assertRaisesRegex(ValueError, "account configuration changed"):
            self.account(REVISION)                                    # rollback stays rejected
        with self.assertRaises(ValueError):
            self.account(dict(V221, id="v221-bad"))

    def test_worker_switches_before_premarket_only(self):
        from modules.strategy_hermes.stage2 import v22_worker

        self.account(REVISION)
        store = self.account(V221)                                   # pending switch
        worker = object.__new__(v22_worker.LiveV22Worker)
        worker.store, worker.strategy_revision = store, V221
        worker._switch_revision(DAYS[1])
        self.assertEqual(self.stored(), (V221, V221))
        self.assertEqual(store.read()["revision_history"][0]["effective_at"], DAYS[1] + "T09:00:00+08:00")
