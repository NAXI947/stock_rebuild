"""Terminal fills, delayed cancellation and recovery of superseded bridge sales."""
from datetime import date
from decimal import Decimal
import json
import os
from uuid import uuid4
from unittest import TestCase, skipUnless
from unittest.mock import Mock

from modules.strategy_hermes import account_v22 as engine
from modules.strategy_hermes.simulator import Calendar
from qmt_bridge.integration import project, recover_exit_replacements
from qmt_bridge.strategy import Dispatch


SYMBOL = "510300.SH"
DAYS = ["2026-11-25", "2026-11-26", "2026-11-27"]


def event(day, time, kind):
    at = f"{DAYS[day]}T{time}+08:00"
    return dict(id=f"{kind}-{at}", at=at, data_at=at, kind=kind)


class ReplacementTests(TestCase):
    def setUp(self):
        self.state = engine.account("50000")
        self.state["regime"] = "BEAR_DEFENSE"
        opened = event(0, "13:05:00", "report")
        entry = engine.order(self.state, opened, SYMBOL, "BUY", "REPORT_ENTRY",
                             candidate=dict(sector="fixture", limit_ratio=".10"))
        engine.book_buy_fill(self.state, opened, entry, dict(observed_at=opened["at"]), 1000,
                             Decimal("10.00"), date.fromisoformat(DAYS[0]), date.fromisoformat(DAYS[1]))
        self.state["positions"][SYMBOL]["bridge_cycle"] = "old-cycle"
        reduce = event(1, "10:05:00", "report")
        engine.request_sale(self.state, reduce, SYMBOL, "AI_FIRST_WEAK_REDUCE", "10.00")
        self.reduce = self.state["orders"][-1]
        self.reduce.update(bridge_parent="old-parent", bridge_cycle="old-cycle", bridge_day=DAYS[1],
                           bridge_quote=dict(observed_at=reduce["at"]))
        self.exit = event(1, "10:35:00", "report")
        engine.request_sale(self.state, self.exit, SYMBOL, "AI_RETREAT", "9.93")
        self.account = Mock(scope=("test", "dry_run", "fixture"), key="test/dry_run/fixture")
        self.account.conn.execute.return_value.fetchone.return_value = (2, "old-cycle")
        self.dispatch = Dispatch(self.account)

    def terminal(self, filled, when, day=1):
        at = event(day, when, "broker")["at"]
        receipt = dict(event_type="ORDER_STATE", is_final=True, filled_shares=filled,
                       status="FILLED" if filled == 500 else "PARTIAL_CANCELLED" if filled else "CANCELLED",
                       filled_avg_price="10.00" if filled else None, filled_amount_cny=str(filled * 10),
                       fee_cny="5.00" if filled else "0.00", fills=[dict(traded_at=at)] if filled else [],
                       reported_at=at)
        command = dict(client_order_id="old-parent", source_order_id=self.reduce["id"],
                       side="SELL", symbol=SYMBOL, trade_date=DAYS[1])
        project(self.state, command, receipt)

    def quote(self, day, time):
        observation = event(day, time, "quote")
        q = dict(observed_at=observation["at"], book_observed_at=observation["at"], tradeable=True,
                 price_cny="10.00", bid1_cny="10.00", ask1_cny="10.00")
        engine.quote(self.state, dict(observation, etf=SYMBOL, quote=q), Calendar(DAYS), self.dispatch)

    def test_fully_filled_reduction_still_closes_remaining_position(self):
        self.dispatch.controls(self.state, self.exit)
        self.dispatch.controls(self.state, self.exit)
        self.account.cancel.assert_called_once()
        self.terminal(500, "10:35:10")
        pending = engine.active(self.state, SYMBOL)
        self.assertEqual((pending["reason"], pending["remaining"], pending["report_id"], pending["trigger_price"]),
                         ("AI_RETREAT", 500, self.exit["id"], "9.93"))
        self.quote(1, "10:35:05")  # Delivered after settlement, stamped before it.
        self.account.authorize.assert_not_called()
        self.quote(1, "10:35:15")
        self.quote(1, "10:35:20")
        self.account.authorize.assert_called_once()
        command = self.account.authorize.call_args.args[0]
        self.assertEqual((command["action_type"], command["target_shares"]), ("CLOSE_ALL", 500))

    def test_late_partial_terminal_keeps_exit_until_eligible_next_session(self):
        self.terminal(200, "14:56:30")
        self.assertEqual(engine.active(self.state, SYMBOL)["bridge_wait_after"], DAYS[1])
        self.quote(1, "14:56:40")
        self.quote(1, "14:57:05")
        self.quote(2, "09:32:05")
        self.account.authorize.assert_not_called()
        self.quote(2, "09:35:05")
        command = self.account.authorize.call_args.args[0]
        self.assertEqual((command["trade_date"], command["target_shares"]), (DAYS[2], 800))

    def test_old_inflight_order_without_new_signal_metadata(self):
        self.reduce.pop("replacement_signal")
        self.terminal(0, "14:57:00")
        pending = engine.active(self.state, SYMBOL)
        self.assertEqual((pending["reason"], pending["remaining"]), ("AI_RETREAT", 1000))
        self.quote(2, "09:35:05")
        self.account.authorize.assert_called_once()

    def test_legacy_terminal_after_midnight_keeps_overnight_check(self):
        self.reduce.pop("replacement_signal")
        self.terminal(200, "09:31:00", day=2)
        self.quote(2, "09:32:05")
        self.account.authorize.assert_not_called()
        self.quote(2, "09:35:05")
        self.assertEqual(self.account.authorize.call_args.args[0]["target_shares"], 800)

    def old_settled_state(self):
        self.terminal(500, "10:36:00")
        self.state["orders"].pop()  # Previous version dropped the replacement.
        self.reduce.pop("replacement_resumed")
        self.reduce.pop("replacement_signal")
        return json.loads(json.dumps(self.state))

    def test_persisted_orphan_repaired_once(self):
        state = self.old_settled_state()
        self.assertTrue(recover_exit_replacements(state))
        pending = engine.active(state, SYMBOL)
        self.assertEqual((pending["action"], pending["target"]), ("EXIT", 500))
        self.assertFalse(recover_exit_replacements(json.loads(json.dumps(state))))

    def test_recovery_does_not_resurrect_a_reviewed_exit_or_target_a_reopened_position(self):
        state = self.old_settled_state()
        engine.request_sale(state, self.exit, SYMBOL, "STOP_LOSS_HIT", "9.90")
        later_exit = engine.active(state, SYMBOL)
        self.assertFalse(recover_exit_replacements(state))
        later_exit["state"] = "CANCELLED"
        self.assertFalse(recover_exit_replacements(state))
        state["orders"].pop()
        state["positions"][SYMBOL]["bridge_cycle"] = "new-cycle"
        self.assertFalse(recover_exit_replacements(state))

    def test_normal_cutoff_remains_in_force(self):
        state = self.old_settled_state()
        engine.request_sale(state, event(1, "14:56:30", "report"), SYMBOL, "AI_RETREAT", "9.90")
        self.assertIsNone(engine.active(state, SYMBOL))
        self.assertEqual(state["audit"][-1]["reason"], "SKIP_SELL_CUTOFF")



    @skipUnless(os.environ.get("QMT_TEST_DSN"), "isolated PostgreSQL DSN required")
    def test_restart_repairs_persisted_exit_once_in_postgres(self):
        import psycopg
        from modules.strategy_hermes.ledger import encode
        from modules.strategy_hermes.stage2.postgres import PostgresLedger
        from modules.strategy_hermes.stage2.settings import Settings
        from qmt_bridge.integration import StrategyAccount
        from qmt_bridge.protocol import dump

        dsn = os.environ["QMT_TEST_DSN"]
        with psycopg.connect(dsn) as conn:
            conn.execute("CREATE SCHEMA IF NOT EXISTS stock_v4_stage2")
        alias = "exit-" + uuid4().hex
        ns = "stock-v4:test:qmt:" + alias
        ledger = PostgresLedger(Settings("test", dsn, "", "", ns, "hermes_signal_cycle_v2_2", "DUAL"), "FROZEN")
        store = StrategyAccount(ledger, config=dict(environment="test", bridge_mode="dry_run", account_alias=alias))
        store.initialize("50000", DAYS)
        state = self.old_settled_state()
        state["orders"][-1]["bridge_control"] = "old-control"
        with ledger._connect() as conn, conn.transaction():
            conn.execute("UPDATE qmt_strategy_accounts SET body=%s WHERE ns=%s", (encode(state), ns))
            conn.execute("INSERT INTO qmt_publish VALUES (%s, 'control', 'old-control.json', %s, true)",
                         ("/".join(store.key), dump(dict(reason_code="SUPERSEDED", created_at=self.exit["at"]))))
        store.initialize("50000", DAYS)
        repaired = store.read()
        pending = engine.active(repaired, SYMBOL)
        self.assertEqual((pending["remaining"], pending["at"]), (500, self.exit["at"]))
        store.initialize("50000", DAYS)
        self.assertEqual(store.read(), repaired)
