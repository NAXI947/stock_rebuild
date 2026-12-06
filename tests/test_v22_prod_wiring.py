"""Unit tests for v2.2 formal entry, configurable costs, live TickFlow adapters, and v22_views."""

from datetime import datetime
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from modules.strategy_hermes import account_v22 as engine, v22_views
from modules.strategy_hermes.simulator import CHINA, Calendar, moment
from modules.strategy_hermes.stage2 import v22_worker
from modules.strategy_hermes.stage2.settings import parse_costs_config
from modules.strategy_hermes.stage2.v22_replay import LiveAccount


class V22ProdWiringTests(TestCase):
    def test_parse_costs_config_and_account_net_fees(self):
        self.assertIsNone(parse_costs_config(None))
        self.assertIsNone(parse_costs_config(""))
        self.assertIsNone(parse_costs_config("{}"))
        costs = parse_costs_config('{"fee_rate":"0.0001","minimum_fee":"5.00","slippage_bps":"0"}')
        self.assertEqual(costs, {"fee_rate": "0.0001", "minimum_fee": "5.00", "slippage_bps": "0"})
        with self.assertRaises(ValueError):
            parse_costs_config('{"unknown_key":"1"}')
        with self.assertRaises(ValueError):
            parse_costs_config("[1,2]")

        state = engine.account("50000.00", costs=costs)
        self.assertEqual(state["execution_rules"]["fee_rate"], "0.0001")
        self.assertEqual(state["execution_rules"]["minimum_fee"], "5.00")
        cal = Calendar(["2026-11-24", "2026-11-25"])
        engine.report(
            state,
            dict(
                id="r1",
                kind="report",
                at="2026-11-24T09:35:00+08:00",
                data_at="2026-11-24T09:35:00+08:00",
                slot="09:35",
                regime="BEAR_DEFENSE",
                sectors={"sec1": {"state": "UP", "buy_priority": 1}},
                choices=[
                    dict(
                        sector="sec1",
                        etf="512480.SH",
                        verified=True,
                        limit_ratio="0.10",
                        exposure="0.60",
                        turnover="100000000",
                        reference_price="1.000",
                        atr="0.025",
                    )
                ],
            ),
        )
        engine.quote(
            state,
            dict(
                id="quotes:1",
                kind="quote",
                etf="512480.SH",
                at="2026-11-24T09:35:10+08:00",
                data_at="2026-11-24T09:35:10+08:00",
                quote=dict(
                    observed_at="2026-11-24T09:35:10+08:00",
                    book_observed_at="2026-11-24T09:35:10+08:00",
                    price_cny="1.000",
                    pre_close_cny="1.000",
                    bid1_cny="0.999",
                    ask1_cny="1.000",
                    ask1_depth_cny="50000.00",
                    bid1_depth_cny="50000.00",
                    tradeable=True,
                ),
            ),
            cal,
        )
        self.assertIn("512480.SH", state["positions"])
        fill = state["fills"][0]
        self.assertEqual(fill["quantity"], 9900)
        self.assertEqual(fill["fee"], "5.00")
        self.assertEqual(Decimal(state["cash"]), Decimal("50000.00") - Decimal("9900.00") - Decimal("5.00"))

    def test_live_tickflow_quote_and_depth_adapters(self):
        at = datetime(2026, 11, 25, 10, 35, 5, tzinfo=CHINA)
        ts_ms = int(at.timestamp() * 1000)
        quote_body = {
            "data": [
                {
                    "symbol": "512480.SH",
                    "last_price": "0.734",
                    "prev_close": "0.759",
                    "volume": "2620660",
                    "amount": "192289300.0",
                    "timestamp": ts_ms,
                }
            ]
        }
        depth_body = {
            "data": {
                "512480.SH": {
                    "symbol": "512480.SH",
                    "timestamp": ts_ms,
                    "bid_prices": ["0.734"],
                    "bid_volumes": ["14516"],
                    "ask_prices": ["0.735"],
                    "ask_volumes": ["28558"],
                }
            }
        }
        with patch.object(v22_worker, "tickflow_config", return_value="test-key"), \
             patch.object(v22_worker, "fetch", return_value=quote_body):
            quotes = v22_worker.fetch_live_etf_quotes("/tmp/tickflow.json", at)
        self.assertIn("512480.SH", quotes)
        self.assertTrue(quotes["512480.SH"]["tradeable"])
        self.assertEqual(quotes["512480.SH"]["volume_shares"], "262066000")

        with patch.object(v22_worker, "tickflow_config", return_value="test-key"), \
             patch.object(v22_worker, "fetch", return_value=depth_body):
            books = v22_worker.fetch_live_etf_depth("/tmp/tickflow.json", ["512480.SH"], at)
        self.assertEqual(books["512480.SH"]["bid1_cny"], "0.734")
        self.assertEqual(books["512480.SH"]["ask1_cny"], "0.735")
        self.assertEqual(books["512480.SH"]["bid1_depth_cny"], "1065474.40")
        self.assertEqual(books["512480.SH"]["ask1_depth_cny"], "2099013.00")

    def test_v22_views_project_workbench_and_qq(self):
        state = engine.account("50000.00")
        cal = Calendar(["2026-11-24", "2026-11-25"])
        engine.report(
            state,
            dict(
                id="rep-1",
                kind="report",
                at="2026-11-24T09:35:00+08:00",
                data_at="2026-11-24T09:35:00+08:00",
                slot="09:35",
                regime="RANGE_ROTATION",
                sectors={"sec1": {"state": "UP", "buy_priority": 1}},
                choices=[
                    dict(
                        sector="sec1",
                        etf="512480.SH",
                        verified=True,
                        limit_ratio="0.10",
                        exposure="0.60",
                        turnover="100000000",
                        reference_price="1.000",
                        atr="0.025",
                    )
                ],
            ),
        )
        at = moment("2026-11-24T09:35:05+08:00")
        summary = v22_views.account_summary(state)
        self.assertEqual(summary["capital"], "50000.00")
        self.assertEqual(summary["pending_orders_count"], 1)
        self.assertEqual(summary["total_realized"], "0.00")
        self.assertEqual(summary["market_value"], "0.00")
        self.assertEqual(summary["equity"], "50000.00")
        self.assertEqual(summary["total_profit"], "0.00")
        self.assertEqual(summary["total_return_pct"], "0.0000")
        self.assertIsInstance(summary["pnl_curve"], list)

        cycles = v22_views.project_cycles(state, at, cal.days, names={"512480.SH": "半导体ETF"})
        self.assertEqual(len(cycles), 1)
        self.assertEqual(cycles[0]["status"], "WAIT_BUY")
        self.assertEqual(cycles[0]["display_name"], "半导体ETF")

        orders, holdings = v22_views.qq_orders_and_holdings(
            state, "rep-1", None, at, cal.days, names={"512480.SH": "半导体ETF"}
        )
        self.assertEqual(len(orders), 1)
        self.assertEqual(orders[0][0], "512480.SH")
        self.assertEqual(orders[0][1], "BUY")
        self.assertEqual(len(holdings), 1)

    def test_live_account_guard_and_skill_v22_consistency(self):
        frozen = SimpleNamespace(origin="FROZEN", settings=SimpleNamespace(evaluation_rule="hermes_signal_cycle_v2_2"))
        with self.assertRaises(ValueError):
            LiveAccount(frozen)
        old_rule = SimpleNamespace(origin="LIVE", settings=SimpleNamespace(evaluation_rule="hermes_signal_cycle_v2_1"))
        with self.assertRaises(ValueError):
            LiveAccount(old_rule)
        valid = SimpleNamespace(origin="LIVE", settings=SimpleNamespace(evaluation_rule="hermes_signal_cycle_v2_2"))
        self.assertEqual(LiveAccount(valid).accounts_table, "v22_accounts")

        skill_text = Path("skills/a-share-hotspot-scout/SKILL.md").read_text(encoding="utf-8")
        self.assertIn("当前运行引擎为 `hermes_signal_cycle_v2_2`", skill_text)
        self.assertNotIn("当前运行引擎为 `hermes_signal_cycle_v2_1`", skill_text)

    def test_buy_quote_pauses_on_entry_paused_and_cancels_on_last_calendar_day(self):
        state = engine.account("50000.00")
        cal = Calendar(["2026-11-24"])
        engine.report(
            state,
            dict(
                id="r1",
                kind="report",
                at="2026-11-24T09:35:00+08:00",
                data_at="2026-11-24T09:35:00+08:00",
                slot="09:35",
                regime="BEAR_DEFENSE",
                sectors={"sec1": {"state": "UP", "buy_priority": 1}},
                choices=[
                    dict(
                        sector="sec1",
                        etf="512480.SH",
                        verified=True,
                        limit_ratio="0.10",
                        exposure="0.60",
                        turnover="100000000",
                        reference_price="1.000",
                        atr="0.025",
                    )
                ],
            ),
        )
        # 1. entry_paused keeps order PENDING without consuming retries or filling
        engine.quote(
            state,
            dict(
                id="q1",
                kind="quote",
                etf="512480.SH",
                at="2026-11-24T09:35:10+08:00",
                data_at="2026-11-24T09:35:10+08:00",
                quote=dict(
                    observed_at="2026-11-24T09:35:10+08:00",
                    book_observed_at="2026-11-24T09:35:10+08:00",
                    price_cny="1.000",
                    pre_close_cny="1.000",
                    bid1_cny="0.999",
                    ask1_cny="1.000",
                    ask1_depth_cny="50000.00",
                    bid1_depth_cny="50000.00",
                    tradeable=True,
                    entry_paused=True,
                    entry_pause_reason="PRODUCT_REVIEW_REQUIRED",
                ),
            ),
            cal,
        )
        self.assertEqual(state["orders"][0]["state"], "PENDING")
        self.assertEqual(state["orders"][0]["last_block"], "PRODUCT_REVIEW_REQUIRED")
        self.assertEqual(state["orders"][0]["retries"], 0)

        # 1b. Repeated snapshot without book while entry_paused must not spend retries
        engine.quote(
            state,
            dict(
                id="q1b",
                kind="snapshot",
                etf="512480.SH",
                at="2026-11-24T09:35:15+08:00",
                data_at="2026-11-24T09:35:15+08:00",
                quote=dict(
                    observed_at="2026-11-24T09:35:10+08:00",
                    price_cny="1.000",
                    pre_close_cny="1.000",
                    tradeable=True,
                    entry_paused=True,
                    entry_pause_reason="PRODUCT_REVIEW_REQUIRED",
                ),
            ),
            cal,
        )
        self.assertEqual(state["orders"][0]["state"], "PENDING")
        self.assertEqual(state["orders"][0]["retries"], 0)

        # 2. Unpaused quote on last known calendar day cancels with NEXT_TRADING_DAY_UNKNOWN
        engine.quote(
            state,
            dict(
                id="q2",
                kind="quote",
                etf="512480.SH",
                at="2026-11-24T09:35:20+08:00",
                data_at="2026-11-24T09:35:20+08:00",
                quote=dict(
                    observed_at="2026-11-24T09:35:20+08:00",
                    book_observed_at="2026-11-24T09:35:20+08:00",
                    price_cny="1.000",
                    pre_close_cny="1.000",
                    bid1_cny="0.999",
                    ask1_cny="1.000",
                    ask1_depth_cny="50000.00",
                    bid1_depth_cny="50000.00",
                    tradeable=True,
                ),
            ),
            cal,
        )
        self.assertEqual(state["orders"][0]["state"], "CANCELLED")
        self.assertEqual(state["audit"][-1]["reason"], "NEXT_TRADING_DAY_UNKNOWN")

    def test_quote_monitor_catches_provider_failure_and_backs_off(self):
        from modules.strategy_hermes.stage2.market_bootstrap import ProbeError
        from modules.strategy_hermes.stage2.v22_monitor import QuoteMonitor

        events = []

        class FakeStore:
            def read(self):
                return {"orders": [], "failures": 0}

            def process(self, event):
                events.append(event)

        at = datetime(2026, 11, 24, 10, 0, 0, tzinfo=CHINA)
        monitor = QuoteMonitor(
            FakeStore(),
            ["2026-11-24"],
            market=lambda: (_ for _ in ()).throw(ProbeError("tickflow 502")),
            depth=lambda codes: {},
            clock=lambda: at,
            failure_threshold=6,
        )
        monitor.tick()
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["kind"], "feed")
        self.assertFalse(events[0]["success"])
        self.assertEqual(monitor.delay, 10)
