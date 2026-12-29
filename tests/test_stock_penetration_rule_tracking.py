"""Unit & PostgreSQL tests for stock penetration rule tracking (4-track comparison + 18-rule attribution)."""
import ast
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import date, datetime
from decimal import Decimal
import json
import os
from threading import Event
from pathlib import Path
import unittest
from unittest.mock import patch
from uuid import uuid4

from modules.stock_penetration import rule_tracking as rt
from modules.strategy_hermes.simulator import CHINA
from modules.strategy_hermes.stage2.postgres import PostgresLedger
from modules.strategy_hermes.stage2.settings import Settings

ENV = os.environ.get("STAGE2_TEST_ENV_FILE")
FORBIDDEN_IMPORTS = {"requests", "httpx", "tushare", "websockets", "urllib.request", "http.client"}


class RuleTrackingPureTest(unittest.TestCase):
    def test_cache_coalesces_concurrent_reads_and_retries_errors(self):
        cache = rt._TrackingCache()
        entered, release = Event(), Event()

        def compute():
            entered.set()
            self.assertTrue(release.wait(5))
            return {"rows": [1]}

        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(cache.get, "a", compute)
            self.assertTrue(entered.wait(5))
            second = pool.submit(cache.get, "a", lambda: self.fail("duplicate evaluation"))
            release.set()
            first.result()["rows"].clear()
            self.assertEqual(second.result(), {"rows": [1]})
        with self.assertRaises(ValueError):
            cache.get("b", lambda: int("bad"))
        self.assertEqual(cache.get("b", lambda: {"ok": True}), {"ok": True})

    def test_live_marks_do_not_invalidate_revision_inputs(self):
        position = dict(strategy_revision={"id": "old"}, last_price="11")
        account = dict(revision_history=[{"id": "new"}], positions={"ABC": position})
        original = rt._tracking_state(account)
        position["last_price"] = "12"
        self.assertEqual(original, rt._tracking_state(account))
        position["strategy_revision"] = {"id": "other"}
        self.assertNotEqual(original, rt._tracking_state(account))

    def test_schedule_matches_daily_repricing_across_regime_and_version_changes(self):
        days = [f"2026-12-{d:02}" for d in (14, 15, 16, 17, 18, 21, 22, 23)]
        regimes = dict.fromkeys(days, "RANGE_ROTATION")
        regimes.update(dict.fromkeys(days[3:7], "BULL_OFFENSE"))
        initial = rt.exits.normalize_parameters(rt.exits.PARAMETERS)
        changed = dict(initial)
        changed["BULL_OFFENSE"] = (("1.00", "0.045", "0.060"), *initial["BULL_OFFENSE"][1:])
        changed = rt.exits.normalize_parameters(changed)
        versions = [
            dict(version=1, parameters=initial, effective_date=days[0]),
            dict(version=2, parameters=changed, effective_date=days[4]),
        ]
        expected = {}
        pos = rt.exits.open_position("1.000000", days[0], regimes[days[0]], "0.020000", "0.10", initial)
        for day in days[1:]:
            reset = day == days[4]
            if reset:
                rt.exits.apply_parameters(pos, day, regimes[day], changed, 2)
            else:
                rt.exits.reprice(pos, day, regimes[day], initial if day < days[4] else changed)
            expected[day] = dict(lines=dict(pos["lines"]), reset_stop=reset)
        with patch.object(rt.exits, "reprice", wraps=rt.exits.reprice) as reprice:
            actual = rt._holding_day_schedule(
                days[0], regimes[days[0]], Decimal("0.020000"), "0.10", 1, initial, None,
                {}, versions, days, regimes.get, 7,
            )
        self.assertEqual(actual, expected)
        self.assertEqual([call.args[1] for call in reprice.call_args_list], [days[i] for i in (1, 3, 5, 7)])

    def test_no_forbidden_network_imports(self):
        path = Path(rt.__file__)
        tree = ast.parse(path.read_text(encoding="utf-8"))
        imported = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.update(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported.add(node.module)
        self.assertFalse(imported & FORBIDDEN_IMPORTS, f"forbidden imports: {imported & FORBIDDEN_IMPORTS}")
        self.assertEqual(len(rt.CATALOG), 18)
        self.assertTrue(rt.RULES["STK_SIGNAL_PHASE_OR_REUSE"]["diagnostic"])

    def test_parse_query_supports_start_end_mode(self):
        start, end, mode, sv = rt._parse_query("start=2026-12-01&end=2026-12-25&mode=REPLAY", date(2026, 12, 25))
        self.assertEqual((start, end, mode, sv), ("2026-12-01", "2026-12-25", "REPLAY", None))
        with self.assertRaises(ValueError):
            rt._parse_query("mode=INVALID", date(2026, 12, 25))
        with self.assertRaises(ValueError):
            rt._parse_query("foo=bar", date(2026, 12, 25))
        with self.assertRaises(ValueError):
            rt._parse_query("mode=ALL&mode=REPLAY", date(2026, 12, 25))

    def test_board_lot_rules_and_unfillable(self):
        self.assertEqual(rt._board_spec("MAINBOARD"), ("0.10", 100, 100))
        self.assertEqual(rt._board_spec("CHINEXT"), ("0.20", 100, 100))
        self.assertEqual(rt._board_spec("STAR"), ("0.20", 200, 1))

        days = ["2026-12-24", "2026-12-25", "2026-12-28"]
        bars = {"2026-12-28": {"688981.SH": {"open": "60.00", "high": "62.00", "low": "59.00", "close": "61.00", "pre_close": "60.00"}}}
        # Budget 10,000 can only buy 166 shares (< 200 STAR minimum lot).
        res = rt._stock_entry_outcome("60.00", "2026-12-25", "688981.SH", days, bars, budget="10000.00", board_type="STAR")
        self.assertEqual(res["touch_first"], "UNFILLABLE")
        self.assertEqual(res["impact"], Decimal("0.00"))

        # Mainboard 100-share lot with 10,000 budget fills cleanly and pays 30bp round-trip.
        bars_mb = {"2026-12-28": {"600036.SH": {"open": "10.00", "high": "10.10", "low": "9.90", "close": "10.00", "pre_close": "10.00"}}}
        lines = {"stop": "0.05", "arm": "0.05", "target": "0.10", "drawdown": "0.05", "high": "0.10", "stagnant_days": 5, "stagnant_return": "0.0", "max_days": 1}
        res_mb = rt._stock_entry_outcome("10.00", "2026-12-25", "600036.SH", days, bars_mb, budget="10000.00", board_type="MAINBOARD", lines=lines)
        self.assertEqual(res_mb["touch_first"], "TIMEOUT")
        self.assertLess(res_mb["eval_return"], Decimal("0"))
        self.assertGreater(res_mb["impact"], Decimal("0"))


    def test_not_enabled_when_table_absent(self):
        class _FakeConn:
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def transaction(self): return self
            def execute(self, sql, params=()):
                class _R:
                    def fetchone(self_inner): return (None,)
                return _R()

        class _FakeLedger:
            ns = "test:ns"
            def _connect(self): return _FakeConn()

        res = rt.read_rule_tracking(_FakeLedger(), [], "", now=datetime.fromisoformat("2026-12-25T15:30:00+08:00"))
        self.assertEqual(res["status"], "NOT_ENABLED")


@unittest.skipUnless(ENV, "set STAGE2_TEST_ENV_FILE to run PG rule-tracking integration test")
class RuleTrackingPostgresTest(unittest.TestCase):
    def setUp(self):
        settings = Settings.read(ENV)
        self.ns = settings.redis_prefix + "sp-rt:" + uuid4().hex[:12]
        self.batch_id = "rt-batch-" + uuid4().hex[:8]
        self.ledger = PostgresLedger(replace(settings, namespace=self.ns), "FROZEN")
        self.ledger.migrate()
        self.addCleanup(self.cleanup)

    def cleanup(self):
        with self.ledger._connect() as conn, conn.transaction():
            for tbl in (
                "stk_pen_exit_parameter_sets", "stk_pen_exit_events", "stk_pen_sim_exits", "stk_pen_outcomes",
                "stk_pen_reference_returns", "stk_pen_outbox", "stk_pen_fallbacks",
                "stk_pen_picks", "stk_pen_entries", "stk_pen_demands", "stk_pen_gates",
                "stk_pen_memberships", "stk_pen_candidates", "stk_pen_priors",
                "stk_pen_signals", "stk_pen_runs", "stk_pen_reports", "stk_pen_observations",
            ):
                conn.execute(f"DELETE FROM {tbl} WHERE ns=%s", (self.ns,))
            conn.execute("DELETE FROM supplier_daily_bars WHERE batch_id=%s", (self.batch_id,))
            conn.execute("DELETE FROM supplier_batches WHERE batch_id=%s", (self.batch_id,))
            conn.execute("DELETE FROM exit_parameter_sets WHERE ns=%s", (self.ns,))

    def test_four_tracks_18_rules_dedup_and_export(self):
        days = ["2026-12-24", "2026-12-25", "2026-12-28"]
        with self.ledger._connect() as conn, conn.transaction():
            # Daily stock bars for T+1 session.
            conn.execute(
                """INSERT INTO supplier_batches (batch_id, api, requested_scope, collected_at, row_count, raw_rows, normalized)
                   VALUES (%s, 'daily', '{}'::jsonb, '2026-12-28T15:30:00+08:00', 3, '[]'::jsonb, '[]'::jsonb)""",
                (self.batch_id,),
            )
            for code, close_px, high_px, low_px in (
                ("600036.SH", "10.50", "10.60", "10.00"),
                ("601166.SH", "9.60", "10.05", "9.50"),
                ("601398.SH", "10.20", "10.30", "9.95"),
            ):
                ret_r = (Decimal(close_px) - Decimal("10.00")) / Decimal("10.00")
                conn.execute(
                    """INSERT INTO supplier_daily_bars (code, trade_date, open, high, low, close, pre_close, volume_shares, amount_cny, return_ratio, batch_id)
                       VALUES (%s, '2026-12-28', 10.00, %s, %s, %s, 10.00, 1000000, 10000000, %s, %s)
                       ON CONFLICT DO NOTHING""",
                    (code, high_px, low_px, close_px, ret_r, self.batch_id),
                )
            # Two causal threshold versions: v1 active on 12-25, v2 only after 12-29 (must NOT leak back).
            from modules.strategy_hermes import ratchet_v22 as exits
            p_v1 = {r: [list(x) if isinstance(x, (list, tuple)) else x for x in exits.PARAMETERS[r]] for r in exits.PARAMETERS}
            p_v2 = {r: [["1.00", "0.045", "0.060"], *p_v1[r][1:]] for r in exits.PARAMETERS}
            conn.execute(
                """INSERT INTO exit_parameter_sets (ns, version, status, parameters, sha256, reason, operator, submitted_at, effective_date, applied_at)
                   VALUES (%s, 1, 'SUPERSEDED', %s::jsonb, %s, 'init', 'test', '2026-12-01T08:00:00+08:00', '2026-12-01', '2026-12-01T09:00:00+08:00'),
                          (%s, 2, 'APPLIED', %s::jsonb, %s, 'later', 'test', '2026-12-28T16:00:00+08:00', '2026-12-29', '2026-12-29T09:00:00+08:00')""",
                (self.ns, json.dumps(p_v1), "a" * 64, self.ns, json.dumps(p_v2), "b" * 64),
            )

            rep_id = conn.execute(
                """INSERT INTO stk_pen_reports (ns, report_id, strategy_version, mode, trade_date, slot, cutoff, reported_at, first_seen_at, input_hash, status)
                   VALUES (%s, 'rpt-rt-1', 'v1.4', 'FORWARD', '2026-12-25', '10:35', '2026-12-25T10:35:00+08:00', '2026-12-25T10:36:00+08:00', clock_timestamp(), 'h-rt-1', 'LOCKED')
                   RETURNING id""",
                (self.ns,),
            ).fetchone()[0]
            # Insert both REPLAY and FORWARD runs for the same (report_id, etf); mode=ALL must pick FORWARD.
            run_replay = conn.execute(
                """INSERT INTO stk_pen_runs (ns, report_fk, report_id, etf, strategy_version, mode, trade_date, slot, account_revision, parameters, input_hash, is_primary, sample_quality, status, etf_frozen_quote)
                   VALUES (%s, %s, 'rpt-rt-1', '512800.SH', 'v1.4', 'REPLAY', '2026-12-25', '10:35', 'v225-20261225', '{}'::jsonb, 'hr', true, 'COMPLETE', 'RANKED', %s::jsonb)
                   RETURNING id""",
                (self.ns, rep_id, json.dumps({"price_cny": "1.000"})),
            ).fetchone()[0]
            run_fwd = conn.execute(
                """INSERT INTO stk_pen_runs (ns, report_fk, report_id, etf, strategy_version, mode, trade_date, slot, account_revision, parameters, input_hash, is_primary, sample_quality, status, etf_frozen_quote)
                   VALUES (%s, %s, 'rpt-rt-1', '512800.SH', 'v1.4', 'FORWARD', '2026-12-25', '10:35', 'v225-20261225', '{}'::jsonb, 'hf', true, 'COMPLETE', 'RANKED', %s::jsonb)
                   RETURNING id""",
                (self.ns, rep_id, json.dumps({"price_cny": "1.000"})),
            ).fetchone()[0]
            self.assertNotEqual(run_replay, run_fwd)

            # Candidates on FORWARD run: 1 eligible, 1 CHASE_GAIN_EXCEEDED, 1 AT_LIMIT_UP.
            conn.execute(
                """INSERT INTO stk_pen_candidates (ns, run_id, stock_code, board_type, weight_rank, weight, frozen_quote, eligible, g, pen, f_score, q_score, pure_rank, fused_rank)
                   VALUES (%s, %s, '600036.SH', 'MAINBOARD', 1, 0.12, %s::jsonb, true, 0.020, 0, 80, 80, 1, 1)""",
                (self.ns, run_fwd, json.dumps({"price_cny": "10.00"})),
            )
            conn.execute(
                """INSERT INTO stk_pen_candidates (ns, run_id, stock_code, board_type, weight_rank, weight, frozen_quote, eligible, primary_filter_reason, filter_reasons, g, pen)
                   VALUES (%s, %s, '601166.SH', 'MAINBOARD', 2, 0.10, %s::jsonb, false, 'CHASE_GAIN_EXCEEDED', '["CHASE_GAIN_EXCEEDED"]'::jsonb, 0.080, 0),
                          (%s, %s, '601398.SH', 'MAINBOARD', 3, 0.08, %s::jsonb, false, 'AT_LIMIT_UP', '["AT_LIMIT_UP"]'::jsonb, 0.100, 0)""",
                (self.ns, run_fwd, json.dumps({"price_cny": "10.00"}), self.ns, run_fwd, json.dumps({"price_cny": "10.00"})),
            )
            # Seed QUOTE and DEPTH observation rows required by stk_pen_entries FKs.
            obs_q = conn.execute(
                """INSERT INTO stk_pen_observations (ns, batch_id, dataset, symbol, trade_date, source_at, received_at, available_at, provider, unit, quality, payload_hash, payload)
                   VALUES (%s, 'rt-obs-1', 'QUOTE', '600036.SH', '2026-12-25', '2026-12-25T10:35:04+08:00', '2026-12-25T10:35:05+08:00', '2026-12-25T10:35:05+08:00', 'tickflow', 'CNY', 'OK', 'h-q1', '{}'::jsonb)
                   RETURNING id""",
                (self.ns,),
            ).fetchone()[0]
            obs_d = conn.execute(
                """INSERT INTO stk_pen_observations (ns, batch_id, dataset, symbol, trade_date, source_at, received_at, available_at, provider, unit, quality, payload_hash, payload)
                   VALUES (%s, 'rt-obs-1', 'DEPTH', '600036.SH', '2026-12-25', '2026-12-25T10:35:04+08:00', '2026-12-25T10:35:05+08:00', '2026-12-25T10:35:05+08:00', 'tickflow', 'SHARES', 'OK', 'h-d1', '{}'::jsonb)
                   RETURNING id""",
                (self.ns,),
            ).fetchone()[0]
            # Picks + entries (satisfying all 0031.sql CHECK & FK constraints).
            ent_tw = conn.execute(
                """INSERT INTO stk_pen_entries (ns, run_id, window_id, symbol, purpose, asset_type, sample_qty, rule_ref, quote_ref, depth_ref, status, reason, ask1, ask_qty, entry_price, frozen_last, decision_at)
                   VALUES (%s, %s, 'MAIN', '600036.SH', 'MAIN', 'STOCK', 100, '{}'::jsonb, %s, %s, 'FILLABLE', 'OK', 10.00, 1000, 10.00, 10.00, '2026-12-25T10:35:05+08:00')
                   RETURNING id""",
                (self.ns, run_fwd, obs_q, obs_d),
            ).fetchone()[0]
            ent_rej = conn.execute(
                """INSERT INTO stk_pen_entries (ns, run_id, window_id, symbol, purpose, asset_type, status, reason, ask1, entry_price, frozen_last, decision_at)
                   VALUES (%s, %s, 'MAIN', '601166.SH', 'MAIN', 'STOCK', 'REJECTED', 'LIMIT_POLICY', 10.00, NULL, 10.00, '2026-12-25T10:35:06+08:00')
                   RETURNING id""",
                (self.ns, run_fwd),
            ).fetchone()[0]
            ent_r2 = conn.execute(
                """INSERT INTO stk_pen_entries (ns, run_id, window_id, symbol, purpose, asset_type, sample_qty, rule_ref, quote_ref, depth_ref, status, reason, ask1, ask_qty, entry_price, frozen_last, decision_at)
                   VALUES (%s, %s, 'R2:FUSED:1', '601398.SH', 'R2', 'STOCK', 100, '{}'::jsonb, %s, %s, 'FILLABLE', 'OK', 10.00, 1000, 10.00, 10.00, '2026-12-25T10:35:15+08:00')
                   RETURNING id""",
                (self.ns, run_fwd, obs_q, obs_d),
            ).fetchone()[0]
            conn.execute(
                """INSERT INTO stk_pen_picks (ns, run_id, track, symbol, rank, window_id, entry_id)
                   VALUES (%s, %s, 'ETF', '512800.SH', 1, 'MAIN', NULL),
                          (%s, %s, 'TOP_WEIGHT', '600036.SH', 1, 'MAIN', %s),
                          (%s, %s, 'PURE', '600036.SH', 1, 'MAIN', %s)""",
                (self.ns, run_fwd, self.ns, run_fwd, ent_tw, self.ns, run_fwd, ent_tw),
            )
            fused_pick_id = conn.execute(
                """INSERT INTO stk_pen_picks (ns, run_id, track, symbol, rank, window_id, entry_id)
                   VALUES (%s, %s, 'FUSED', '600036.SH', 1, 'MAIN', %s) RETURNING id""",
                (self.ns, run_fwd, ent_tw),
            ).fetchone()[0]
            conn.execute(
                """INSERT INTO stk_pen_fallbacks (ns, run_id, track, parent_pick_id, trigger_entry_id, trigger_reason, activated_at, r2_symbol, etf_symbol, window_id, r2_entry_id, status)
                   VALUES (%s, %s, 'FUSED', %s, %s, 'LIMIT_POLICY', '2026-12-25T10:35:10+08:00', '601398.SH', '512800.SH', 'R2:FUSED:1', %s, 'SETTLED')""",
                (self.ns, run_fwd, fused_pick_id, ent_rej, ent_r2),
            )
            conn.execute(
                """INSERT INTO stk_pen_sim_exits (ns, run_id, entry_id, exit_policy_version, revision, params_hash, board_type, trade_date, target_day, deadline_day, tier, trigger_at, trigger_reason, exit_status, flags, exit_price, exit_ret_net, last_mark_ret_net, time_exit_control, source_hash, available_at)
                   VALUES (%s, %s, %s, 'v1.4', 1, 'ph1', 'MAINBOARD', '2026-12-25', '2026-12-28', '2026-12-30', 1, '2026-12-28T10:00:00+08:00', 'TRAILING_STOP_T1', 'EXITED_SIM', '[]'::jsonb, 10.45, 0.045, NULL, %s::jsonb, 'sh1', '2026-12-28T15:30:00+08:00'),
                          (%s, %s, %s, 'v1.4', 1, 'ph1', 'MAINBOARD', '2026-12-25', '2026-12-28', '2026-12-30', 0, '2026-12-28T14:50:00+08:00', 'STOP_LOSS', 'CENSORED_T3', '["LIMIT_DOWN_BLOCKED"]'::jsonb, NULL, NULL, -0.080, %s::jsonb, 'sh2', '2026-12-28T15:30:00+08:00')""",
                (
                    self.ns, run_fwd, ent_tw, json.dumps({"exit_ret_net": "0.030"}),
                    self.ns, run_fwd, ent_r2, json.dumps({"exit_ret_net": "-0.050"}),
                ),
            )

        now = datetime.fromisoformat("2026-12-29T10:00:00+08:00")
        query = "start=2026-12-25&end=2026-12-25&mode=ALL"
        with patch.object(rt, "_parameters_at", wraps=rt._parameters_at) as lookup:
            res = rt.read_rule_tracking(self.ledger, days, query, now=now)
            cutoffs = [call.args[2] for call in lookup.call_args_list]
            self.assertGreater(len(cutoffs), 1)
            self.assertEqual(len(cutoffs), len(set(cutoffs)))
            lookup.reset_mock()
            exp = rt.export_rule_tracking(self.ledger, days, query, now=now)
            lookup.assert_not_called()  # Export shares the page's simulation.
            exp["rounds"][0]["slot"] = "edited"
            again = rt.export_rule_tracking(self.ledger, days, query, now=now)
            self.assertNotEqual(again["rounds"][0]["slot"], "edited")
            earlier = rt.read_rule_tracking(self.ledger, days, query, now=now.replace(hour=8))
            self.assertEqual(earlier["thresholds"]["active_version"], 1)
            self.assertEqual(res["thresholds"]["active_version"], 2)
            lookup.assert_not_called()
            # A correction to an existing row must invalidate even with the same run IDs.
            with self.ledger._connect() as conn, conn.transaction():
                conn.execute("UPDATE stk_pen_candidates SET g=0.075 WHERE ns=%s AND stock_code='601166.SH'",
                             (self.ns,))
            changed = rt.read_rule_tracking(self.ledger, days, query, now=now)
            self.assertTrue(lookup.called)
            self.assertNotEqual(changed["impacts"]["events"], res["impacts"]["events"])
        self.assertEqual(res["status"], "OK")
        self.assertEqual(res["direct_supplier_requests"], 0)
        self.assertEqual(res["agreement"]["primary_runs"], 1)  # FORWARD deduped REPLAY.
        self.assertEqual(res["agreement"]["pure_fused_same"], 1)
        self.assertEqual(res["tracks"]["PURE"]["all"]["samples"], 1)

        events = res["impacts"]["events"]
        by_rule = {e["rule_id"]: e for e in events}
        self.assertIn("STK_CHASE_GAIN_HARD", by_rule)
        # ETF parameters never price a blocked individual stock.
        self.assertIsNone(by_rule["STK_CHASE_GAIN_HARD"]["parameters_version"])
        self.assertIsNone(by_rule["STK_CHASE_GAIN_HARD"]["rule_impact_cny"])
        self.assertIsNone(by_rule["STK_R2_FALLBACK_SWITCH"]["rule_impact_cny"])
        self.assertEqual(by_rule["STK_AT_LIMIT_UP_FROZEN"]["touch_first"], "UNFILLABLE")
        self.assertEqual(by_rule["STK_AT_LIMIT_UP_FROZEN"]["rule_impact_cny"], "0.00")
        self.assertIn("STK_EXIT_STOP_AND_TRAIL", by_rule)
        self.assertIsNone(by_rule["STK_EXIT_STOP_AND_TRAIL"]["rule_impact_cny"])
        self.assertIn("STK_EXIT_LIMIT_DOWN_BLOCK", by_rule)
        self.assertIsNone(by_rule["STK_EXIT_LIMIT_DOWN_BLOCK"]["rule_impact_cny"])

        self.assertEqual(len(exp["rounds"]), 1)
        self.assertEqual(len(exp["picks"]), 4)

        # Frozen entry with a tighter stock stop. A later version cannot change this exit.
        from modules.stock_penetration import exit_thresholds as stock, exit_replay
        for day, sl in (("2026-12-25", "0.02"), ("2026-12-28", "0.08")):
            when = datetime.fromisoformat(day+"T08:00:00+08:00")
            values = stock.template()
            values["MAINBOARD"]["RANGE_ROTATION"]["sl"] = sl
            body = dict(parameters=values)
            preview = stock.handle(self.ledger, days, "preview", body, now=when)
            stock.handle(self.ledger, days, "schedule", dict(body, reason="test",
                         preview_id=preview["preview_id"]), now=when)
            stock.apply_due(self.ledger, days, when.replace(hour=9))
        with self.ledger._connect() as conn:
            bars = [dict(bar_at=f"2026-12-28T09:{minute}:00+08:00", open="9.79", low="9.75",
                         high="9.89", close="9.80") for minute in (31,32)]
            conn.execute("""INSERT INTO stk_pen_observations
                (ns,batch_id,dataset,symbol,trade_date,source_at,received_at,available_at,
                 provider,unit,quality,payload_hash,payload)
                VALUES (%s,'min1','KLINE_1M','600036.SH','2026-12-28','2026-12-28 09:32+08',
                        '2026-12-28 09:33+08','2026-12-28 09:34+08','tickflow','CNY_SHARES',
                        'VALID','min1',%s::jsonb)""", (self.ns,json.dumps(dict(bars=bars))))
        with patch.object(rt.market_regime,"classify",return_value=dict(flags=[],market_regime="RANGE_ROTATION")):
            early = datetime.fromisoformat("2026-12-28T09:33:59+08:00")
            exit_replay.replay_due_exits(self.ledger, days, now=early)
            self.assertFalse(stock.handle(self.ledger, days, "read", {})["stats"][0]["closed"])
            # Minute bars alone cannot demonstrate an executable sale without the limit.
            exit_replay.replay_due_exits(self.ledger, days, now=now)
            self.assertFalse(stock.handle(self.ledger, days, "read", {})["stats"][0]["closed"])
            with self.ledger._connect() as conn:
                conn.execute("""INSERT INTO stk_pen_observations
                    (ns,batch_id,dataset,symbol,trade_date,source_at,received_at,available_at,
                     provider,unit,quality,payload_hash,payload)
                    VALUES (%s,'instrument','INSTRUMENT','600036.SH','2026-12-28','2026-12-28 09:00+08',
                            '2026-12-28 09:00+08','2026-12-28 09:00+08','tickflow','CNY',
                            'VALID','limit',%s::jsonb)""", (self.ns,json.dumps(dict(limit_down="9",limit_up="11"))))
            exit_replay.replay_due_exits(self.ledger, days, now=now)
        stats = stock.handle(self.ledger, days, "read", {})["stats"]
        self.assertEqual((stats[0]["version"],stats[0]["closed"]), (1,1))
        after = rt.export_rule_tracking(self.ledger, days, query, now=now)
        pure = next(x for x in after["picks"] if x["track"] == "PURE")
        self.assertEqual(pure["parameters_version"], 1)
        self.assertEqual(Decimal(pure["eval_return"]), Decimal(stats[0]["mean"]).quantize(Decimal("0.000001")))
        from tools.monthly_book import stock_exit_sheet, write_xlsx
        from tempfile import TemporaryDirectory
        from pathlib import Path
        from zipfile import ZipFile
        from xml.etree import ElementTree
        with self.ledger._connect() as conn:
            sheet = stock_exit_sheet(conn,self.ns,"2026-12-01","2027-01-01")
        with TemporaryDirectory() as folder:
            path = Path(folder)/"stock.xlsx"
            write_xlsx(path,[sheet])
            with ZipFile(path) as book:
                xml = ElementTree.fromstring(book.read("xl/worksheets/sheet1.xml"))
            self.assertEqual(xml.find(".//{*}c[@r='E2']/{*}v").text, "1")
            value = xml.find(".//{*}c[@r='M2']")
            self.assertEqual(value.get("s"), "2")
            self.assertEqual(Decimal(value.find("{*}v").text),Decimal(stats[0]["mean"]))
