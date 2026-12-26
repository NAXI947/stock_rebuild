"""P2 sampling, 5-level depth normalization, buyability priority, R2 whitelist, and Outbox tests (A13, A17, A18, A19, A20)."""
from dataclasses import replace
from datetime import datetime
from decimal import Decimal
import json
import os
import unittest
from unittest.mock import patch
from uuid import uuid4

from modules.stock_penetration.entry import (
    compute_deadline,
    evaluate_entry,
    pair_source_skew_ok,
    r2_window_id,
    select_first_valid_pair,
    should_trigger_r2,
)
from modules.stock_penetration.notices import dispatch_penetration_notices
from modules.stock_penetration.queries import read_coverage, read_metrics, read_runs
from modules.stock_penetration.sampling import accept_and_lock_report, settle_demand
from modules.strategy_hermes.ledger import encode
from modules.strategy_hermes.stage2.inputs import cache_client
from modules.strategy_hermes.stage2.market_bootstrap import normalize_tickflow_depth_five
from modules.strategy_hermes.stage2.penetration_collect import ingest_shared_intraday_status
from modules.strategy_hermes.stage2.postgres import PostgresLedger
from modules.strategy_hermes.stage2.settings import Settings


def _obs(batch_id, dataset, symbol, source_at, received_at, available_at, payload, *, quality="VALID", unit="SHARES", oid=1):
    return {
        "id": oid,
        "batch_id": batch_id,
        "dataset": dataset,
        "symbol": symbol,
        "source_at": datetime.fromisoformat(source_at),
        "received_at": datetime.fromisoformat(received_at),
        "available_at": datetime.fromisoformat(available_at),
        "quality": quality,
        "unit": unit,
        "payload": payload,
    }


def _known_status():
    return {"status_known": True, "known_st": False, "known_halted": False, "refs": {"daily_st": "b1", "daily_suspend": "b2", "intraday_halt": "b3"}}


def _unknown_status():
    return {"status_known": False, "known_st": False, "known_halted": False, "refs": {}}


class StockPenetrationSamplingTest(unittest.TestCase):
    def test_A13_closed_r2_whitelist_and_window_id(self):
        for rsn in ("LIMIT_LOCKED", "CHASE_GUARD", "NO_ASK", "THIN_BOOK", "LIMIT_POLICY"):
            self.assertTrue(should_trigger_r2("PURE", "STOCK", rsn))
            self.assertTrue(should_trigger_r2("FUSED", "STOCK", rsn))
            self.assertFalse(should_trigger_r2("ETF", "STOCK", rsn))
            self.assertFalse(should_trigger_r2("TOP_WEIGHT", "STOCK", rsn))
            self.assertFalse(should_trigger_r2("PURE", "ETF", rsn))
        for bad in ("LATE", "DATA_MISSING", "STALE", "STATUS_UNKNOWN", "HALTED", "INELIGIBLE", "UNKNOWN_CODE"):
            self.assertFalse(should_trigger_r2("PURE", "STOCK", bad))
            self.assertFalse(should_trigger_r2("FUSED", "STOCK", bad))

        # window_id includes run_id + track + trigger_seq (unique across runs & tracks).
        w1 = r2_window_id(101, "PURE", 1)
        w2 = r2_window_id(101, "FUSED", 1)
        w3 = r2_window_id(102, "PURE", 1)
        self.assertEqual(len({w1, w2, w3}), 3)
        self.assertIn("101", w1)
        self.assertIn("PURE", w1)

        # No lunch crossing on deadline.
        dl = compute_deadline("2026-12-25", datetime.fromisoformat("2026-12-25T11:29:50+08:00"))
        self.assertEqual(dl.isoformat(), "2026-12-25T11:30:00+08:00")

    def test_A17_source_time_boundaries_and_pair_skew(self):
        ranked = datetime.fromisoformat("2026-12-25T10:35:10+08:00")
        deadline = datetime.fromisoformat("2026-12-25T10:35:40+08:00")

        # source_at == ranked_at MUST be rejected.
        q_eq = _obs("b1", "QUOTE", "600036.SH", "2026-12-25T10:35:10+08:00", "2026-12-25T10:35:12+08:00", "2026-12-25T10:35:12+08:00", {})
        d_ok = _obs("b2", "DEPTH", "600036.SH", "2026-12-25T10:35:11+08:00", "2026-12-25T10:35:12+08:00", "2026-12-25T10:35:12+08:00", {})
        _, _, err = select_first_valid_pair([q_eq], [d_ok], ranked, deadline)
        self.assertIsNotNone(err)

        # Receive latency 10s accepted, 11s rejected.
        q_10 = _obs("b3", "QUOTE", "600036.SH", "2026-12-25T10:35:11+08:00", "2026-12-25T10:35:21+08:00", "2026-12-25T10:35:21+08:00", {})
        d_10 = _obs("b4", "DEPTH", "600036.SH", "2026-12-25T10:35:16+08:00", "2026-12-25T10:35:21+08:00", "2026-12-25T10:35:21+08:00", {})
        cq, cb, err2 = select_first_valid_pair([q_10], [d_10], ranked, deadline)
        self.assertIsNone(err2)
        self.assertEqual((cq["batch_id"], cb["batch_id"]), ("b3", "b4"))

        # Same-symbol skew 6s rejected.
        d_skew6 = _obs("b5", "DEPTH", "600036.SH", "2026-12-25T10:35:17+08:00", "2026-12-25T10:35:21+08:00", "2026-12-25T10:35:21+08:00", {})
        _, _, err3 = select_first_valid_pair([q_10], [d_skew6], ranked, deadline)
        self.assertEqual(err3, "STALE")

        # Receive latency 11s rejected.
        q_11 = _obs("b6", "QUOTE", "600036.SH", "2026-12-25T10:35:11+08:00", "2026-12-25T10:35:22+08:00", "2026-12-25T10:35:22+08:00", {})
        _, _, err4 = select_first_valid_pair([q_11], [d_10], ranked, deadline)
        self.assertEqual(err4, "STALE")

        # Cross-symbol pair skew <= 5s ok, 6s false.
        e1 = {"quote_source_at": datetime.fromisoformat("2026-12-25T10:35:11+08:00"), "book_source_at": datetime.fromisoformat("2026-12-25T10:35:12+08:00")}
        e2 = {"quote_source_at": datetime.fromisoformat("2026-12-25T10:35:15+08:00"), "book_source_at": datetime.fromisoformat("2026-12-25T10:35:16+08:00")}
        e3 = {"quote_source_at": datetime.fromisoformat("2026-12-25T10:35:17+08:00"), "book_source_at": datetime.fromisoformat("2026-12-25T10:35:17+08:00")}
        self.assertTrue(pair_source_skew_ok(e1, e2))
        self.assertFalse(pair_source_skew_ok(e1, e3))

    def test_A18_five_level_depth_lot_multiplier_buyability_and_status_gate(self):
        recv = datetime.fromisoformat("2026-12-25T10:35:15+08:00")
        raw = {
            "data": {
                "600036.SH": {
                    "symbol": "600036.SH", "timestamp": int(recv.timestamp() * 1000) - 2000,
                    "bid_prices": ["10.00", "9.99"], "bid_volumes": [10, 20],
                    "ask_prices": ["10.01", "10.02"], "ask_volumes": [1, 5],
                },
                "600001.SH": {
                    "symbol": "600001.SH", "timestamp": int(recv.timestamp() * 1000) - 2000,
                    "bid_prices": ["10.00"], "bid_volumes": [5],
                    "ask_prices": ["0.0", "0.0"], "ask_volumes": [0, 0],
                },
                "600002.SH": {
                    "symbol": "600002.SH", "timestamp": int(recv.timestamp() * 1000) - 2000,
                    "bid_prices": ["10.00"], "bid_volumes": [5],
                    "ask_prices": ["10.00"], "ask_volumes": [5],
                },
            }
        }
        accepted, issues = normalize_tickflow_depth_five(raw, ["600036.SH", "600001.SH", "600002.SH", "600003.SH"], recv)
        self.assertEqual(accepted["600036.SH"]["ask_quantities"], [100, 500])  # 1 lot -> 100 shares.
        self.assertTrue(accepted["600001.SH"]["ask_empty"])
        self.assertEqual(accepted["600002.SH"]["quality"], "CROSSED")
        self.assertEqual(issues["600003.SH"], "BOOK_MISSING")  # Distinct from ask_empty.

        ts_q = "2026-12-25T10:35:13+08:00"
        ts_r = "2026-12-25T10:35:15+08:00"
        ranked = datetime.fromisoformat("2026-12-25T10:35:10+08:00")
        decision = datetime.fromisoformat("2026-12-25T10:35:16+08:00")
        rule = {"tick_size": "0.01", "limit_up": "11.00", "limit_down": "9.00", "min_order_qty": 100}

        # Missing intraday status source -> STATUS_UNKNOWN (never FILLABLE).
        q_ok = _obs("q1", "QUOTE", "600036.SH", ts_q, ts_r, ts_r, {"last_price": "10.00", "prev_close": "10.00"}, oid=1)
        d_ok = _obs("d1", "DEPTH", "600036.SH", ts_q, ts_r, ts_r, accepted["600036.SH"], oid=2)
        e_unk = evaluate_entry(
            asset_type="STOCK", board_type="MAINBOARD", symbol="600036.SH", frozen_last="10.00",
            cutoff_at=ranked, ranked_at=ranked, decision_at=decision, status_info=_unknown_status(),
            rule_info=rule, quote_obs=q_ok, depth_obs=d_ok,
        )
        self.assertEqual((e_unk["status"], e_unk["reason"], e_unk["entry_price"]), ("FAULT", "STATUS_UNKNOWN", None))

        # 99 shares -> THIN_BOOK.
        d_99 = _obs("d99", "DEPTH", "600036.SH", ts_q, ts_r, ts_r,
                    {**accepted["600036.SH"], "ask_quantities": [99, 500]}, oid=3)
        e_thin = evaluate_entry(
            asset_type="STOCK", board_type="MAINBOARD", symbol="600036.SH", frozen_last="10.00",
            cutoff_at=ranked, ranked_at=ranked, decision_at=decision, status_info=_known_status(),
            rule_info=rule, quote_obs=q_ok, depth_obs=d_99,
        )
        self.assertEqual((e_thin["status"], e_thin["reason"]), ("REJECTED", "THIN_BOOK"))

        # prev=10, live=10.70, ask1=10.71 -> CHASE_GUARD.
        q_ch = _obs("qc", "QUOTE", "600036.SH", ts_q, ts_r, ts_r, {"last_price": "10.70", "prev_close": "10.00"}, oid=4)
        d_ch = _obs("dc", "DEPTH", "600036.SH", ts_q, ts_r, ts_r,
                    {**accepted["600036.SH"], "ask_prices": ["10.71"], "bid_prices": ["10.69"]}, oid=5)
        e_ch = evaluate_entry(
            asset_type="STOCK", board_type="MAINBOARD", symbol="600036.SH", frozen_last="10.50",
            cutoff_at=ranked, ranked_at=ranked, decision_at=decision, status_info=_known_status(),
            rule_info=rule, quote_obs=q_ch, depth_obs=d_ch,
        )
        self.assertEqual((e_ch["status"], e_ch["reason"]), ("REJECTED", "CHASE_GUARD"))

        # Stock at limit_up with visible ask -> LIMIT_POLICY (triggers R2 for PURE/FUSED).
        q_lu = _obs("qlu", "QUOTE", "600036.SH", ts_q, ts_r, ts_r, {"last_price": "11.00", "prev_close": "10.00"}, oid=6)
        d_lu = _obs("dlu", "DEPTH", "600036.SH", ts_q, ts_r, ts_r,
                    {**accepted["600036.SH"], "ask_prices": ["11.00"], "ask_quantities": [200], "bid_prices": ["10.99"]}, oid=7)
        e_lp = evaluate_entry(
            asset_type="STOCK", board_type="MAINBOARD", symbol="600036.SH", frozen_last="10.50",
            cutoff_at=ranked, ranked_at=ranked, decision_at=decision, status_info=_known_status(),
            rule_info=rule, quote_obs=q_lu, depth_obs=d_lu,
        )
        self.assertEqual((e_lp["status"], e_lp["reason"]), ("RESTRICTED", "LIMIT_POLICY"))
        self.assertTrue(should_trigger_r2("PURE", "STOCK", e_lp["reason"]))
        self.assertFalse(should_trigger_r2("PURE", "ETF", e_lp["reason"]))

        # FILLABLE with exact 20 bp slippage (frozen 10.00 -> ask1 10.02).
        d_20 = _obs("d20", "DEPTH", "600036.SH", ts_q, ts_r, ts_r,
                    {**accepted["600036.SH"], "ask_prices": ["10.02"], "bid_prices": ["10.00"]}, oid=8)
        e_fill = evaluate_entry(
            asset_type="STOCK", board_type="MAINBOARD", symbol="600036.SH", frozen_last="10.00",
            cutoff_at=ranked, ranked_at=ranked, decision_at=decision, status_info=_known_status(),
            rule_info=rule, quote_obs=q_ok, depth_obs=d_20,
        )
        self.assertEqual(e_fill["status"], "FILLABLE")
        self.assertEqual(e_fill["entry_price"], Decimal("10.02"))
        self.assertEqual(e_fill["slippage_bps"], Decimal("20.00000000"))


ENV = os.environ.get("STAGE2_TEST_ENV_FILE")


@unittest.skipUnless(ENV, "set STAGE2_TEST_ENV_FILE to run A19/A20 database & Redis integration tests")
class StockPenetrationIntegrationTest(unittest.TestCase):
    def setUp(self):
        settings = Settings.read(ENV)
        self.ns = settings.redis_prefix + "sp-int:" + uuid4().hex[:12]
        self.ledger = PostgresLedger(replace(settings, namespace=self.ns), "FROZEN")
        self.ledger.migrate()
        self.addCleanup(self.cleanup)

    def cleanup(self):
        tables = (
            "stk_pen_exit_events", "stk_pen_sim_exits", "stk_pen_outcomes",
            "stk_pen_reference_returns", "stk_pen_outbox", "stk_pen_fallbacks",
            "stk_pen_picks", "stk_pen_entries", "stk_pen_demands", "stk_pen_gates",
            "stk_pen_memberships", "stk_pen_candidates", "stk_pen_priors",
            "stk_pen_signals", "stk_pen_runs", "stk_pen_reports",
            "stk_pen_observations", "stk_pen_status_observations",
        )
        with self.ledger._connect() as conn, conn.transaction():
            for tbl in tables:
                conn.execute(f"DELETE FROM {tbl} WHERE ns=%s", (self.ns,))
            conn.execute("DELETE FROM native_round_jobs WHERE ns=%s", (self.ns,))
            conn.execute("DELETE FROM events WHERE ns=%s", (self.ns,))
            conn.execute("DELETE FROM runs WHERE ns=%s", (self.ns,))

    def _seed_published_report(self, report_id="sp-rpt-1", slot="10:35"):
        cutoff = f"2026-12-25T{slot}:20+08:00"
        obs_etf = f"2026-12-25T{slot}:05+08:00"
        obs_stk = f"2026-12-25T{slot}:08+08:00"
        product_meta = {
            "index_code": "399986.SZ", "list_status": "L", "trade_unit": 100,
            "rule": {"verified": True, "verified_at": "2026-12-01T00:00:00+08:00",
                     "scope": "domestic_passive_sector", "index_code": "399986.SZ",
                     "settlement_cycle": "T+1", "price_limit_ratio": "0.1", "review_required": False},
        }
        etf_opt = {
            "etf": "512800.SH", "index": "399986.SZ", "execution_eligibility": "READY",
            "quote": {"price_cny": "1.000", "prev_close": "0.990", "observed_at": obs_etf, "source": "tickflow"},
        }
        context = {
            "cutoff": cutoff,
            "calendar": ["2026-12-18", "2026-12-21", "2026-12-22", "2026-12-23", "2026-12-24", "2026-12-25", "2026-12-28"],
            "mapping": {
                "version": "map-v1",
                "products": {"512800.SH": product_meta},
                "weights": {
                    "399986.SZ": {
                        "as_of_date": "2026-11-30", "complete": True,
                        "rows": [
                            {"code": "600036.SH", "weight": "0.60"},
                            {"code": "601166.SH", "weight": "0.40"},
                        ],
                    }
                },
                "sectors": {},
            },
            "request": {
                "buy_priority_contract": "eligible-entries-v1",
                "market_snapshot_id": "snap-1",
                "trade_date": "2026-12-25",
                "round_slot": slot,
                "planned_at": f"2026-12-25T{slot}:00+08:00",
                "etf_pair_facts": {"kaipanla:801027": {"512800.SH": {"entry_allowed": True}}},
                "evidence": {"kaipanla:801027": {"etf_options": {"products": [etf_opt]}}},
            },
            "analysis": {"sectors": [{"sector_id": "kaipanla:801027", "etf_options": {"products": [etf_opt]}}]},
            "market": {
                "stock_research": {
                    "batch": "sr-batch-1",
                    "quotes": {
                        "600036.SH": {"price_cny": "40.20", "pre_close_cny": "40.00", "low_cny": "39.80",
                                      "high_cny": "40.50", "volume_shares": "10000000", "amount_cny": "401000000",
                                      "observed_at": obs_stk, "volume_unit_verified": True, "amount_unit_verified": True},
                        "601166.SH": {"price_cny": "20.20", "pre_close_cny": "20.00", "low_cny": "19.90",
                                      "high_cny": "20.40", "volume_shares": "10000000", "amount_cny": "201000000",
                                      "observed_at": obs_stk, "volume_unit_verified": True, "amount_unit_verified": True},
                    },
                }
            },
        }
        payload = {
            "round_slot": slot,
            "data_as_of": obs_stk,
            "sectors": {"kaipanla:801027": {"phase": "NEW", "evidence_key": "ev-1"}},
            "input_meta": {
                "mapping_version": "map-v1",
                "octop": {
                    "market_snapshot_id": "snap-1",
                    "input_cutoff": cutoff,
                    "etf_choices": {"kaipanla:801027": ["512800.SH"]},
                },
                "entry_admission": {"512800.SH": {"status": "READY", "mapping_version": "map-v1", "trade_unit": 100}},
            },
        }
        with self.ledger._connect() as conn, conn.transaction():
            conn.execute("INSERT INTO runs(ns, config, origin) VALUES (%s, '{}', 'FROZEN') ON CONFLICT DO NOTHING", (self.ns,))
            conn.execute(
                "INSERT INTO events(ns, kind, id, at, fingerprint, payload) VALUES (%s, 'report', %s, %s, 'fp', %s::jsonb)",
                (self.ns, report_id, f"2026-12-25T{slot}:40+08:00", encode(payload)),
            )
            conn.execute(
                """INSERT INTO native_round_jobs(ns, run_id, trade_date, slot, state, report_id, context, updated_at)
                   VALUES (%s, %s::uuid, '2026-12-25', %s, 'PUBLISHED', %s, %s::jsonb, %s)""",
                (self.ns, str(uuid4()), slot, report_id, encode(context), f"2026-12-25T{slot}:45+08:00"),
            )
            # Ensure ADV5 bars exist for T-5..T-1.
            conn.execute(
                """INSERT INTO supplier_batches(batch_id, api, requested_scope, collected_at, row_count, raw_rows, normalized)
                   VALUES ('sp-test-adv5', 'daily', '{}'::jsonb, '2026-12-25T06:00:00+08:00', 10, '[]'::jsonb, '[]'::jsonb)
                   ON CONFLICT DO NOTHING"""
            )
            for d in ("2026-12-18", "2026-12-21", "2026-12-22", "2026-12-23", "2026-12-24"):
                for code in ("600036.SH", "601166.SH"):
                    conn.execute(
                        """INSERT INTO supplier_daily_bars(code, trade_date, open, high, low, close, pre_close, volume_shares, amount_cny, return_ratio, batch_id)
                           VALUES (%s, %s::date, 20, 21, 19, 20, 20, 10000000, 300000000, 0, 'sp-test-adv5')
                           ON CONFLICT (code, trade_date) DO NOTHING""",
                        (code, d),
                    )
        return report_id

    def test_A19_A20_end_to_end_diagnostic_then_gated_fillable_and_outbox_recovery(self):
        # 1) Without daily ST/suspend_d status coverage -> DIAGNOSTIC_ONLY, 0 formal FILLABLE.
        rid1 = self._seed_published_report("sp-rpt-diag")
        res1 = accept_and_lock_report(
            self.ledger, rid1, mode="FORWARD", enable_sampling=True,
            first_seen_override=datetime.fromisoformat("2026-12-25T10:35:50+08:00"),
        )
        self.assertEqual(res1["status"], "LOCKED")
        cov1 = read_coverage(self.ledger)
        self.assertFalse(cov1["status_source_gate"]["gate_passed"])
        self.assertTrue(cov1["status_source_gate"]["intraday_halt_ignored"])
        self.assertEqual(cov1["funnel"]["runs_diagnostic_only"], 1)
        self.assertEqual(cov1["direct_supplier_requests"], 0)

        # Duplicate accept is strictly idempotent and does not reset first_seen_at / add rows.
        res1_dup = accept_and_lock_report(self.ledger, rid1, mode="FORWARD", enable_sampling=True)
        self.assertEqual(res1_dup["status"], "ALREADY_LOCKED")

        # 2) Seed COMPLETE daily status coverage only (no intraday halt coverage) -> gate_passed=True, RANKED + Outbox.
        with self.ledger._connect() as conn, conn.transaction():
            for src in ("tushare:stock_st", "tushare:suspend_d"):
                conn.execute(
                    """INSERT INTO stk_pen_status_observations(
                           ns, trade_date, symbol, source, valid_from, valid_to, revision,
                           status_type, status_value, source_at, received_at, available_at,
                           coverage_batch_id, completeness
                       ) VALUES (%s,'2026-12-25','*',%s,'2026-12-25T00:00:00+08:00','2026-12-25T23:59:59+08:00',0,
                                 'COVERAGE','COMPLETE','2026-12-25T09:20:00+08:00','2026-12-25T09:20:00+08:00','2026-12-25T09:20:00+08:00',
                                 'cov-daily-ok','COMPLETE')""",
                    (self.ns, src),
                )
        rid2 = self._seed_published_report("sp-rpt-full", slot="13:05")
        res2 = accept_and_lock_report(
            self.ledger, rid2, mode="FORWARD", enable_sampling=True,
            first_seen_override=datetime.fromisoformat("2026-12-25T13:05:50+08:00"),
            ranked_at_override=datetime.fromisoformat("2026-12-25T13:05:52+08:00"),
        )
        self.assertEqual(res2["status"], "LOCKED")
        self.assertIsNotNone(res2["demand_id"])

        # Explicit INTRADAY_HALT event row, if present, is still honored per symbol.
        ingest_shared_intraday_status(
            self.ledger, "2026-12-25", source="intraday:explicit-halt-test",
            valid_from=datetime.fromisoformat("2026-12-25T09:30:00+08:00"),
            valid_to=datetime.fromisoformat("2026-12-25T15:00:00+08:00"),
            completeness="COMPLETE",
            available_at=datetime.fromisoformat("2026-12-25T09:30:05+08:00"),
            events=[{
                "symbol": "600036.SH",
                "status_type": "INTRADAY_HALT",
                "status_value": "HALTED",
                "valid_from": datetime.fromisoformat("2026-12-25T10:00:00+08:00"),
                "valid_to": datetime.fromisoformat("2026-12-25T11:00:00+08:00"),
            }],
        )
        from modules.stock_penetration.universe import load_status_as_of
        with self.ledger._connect() as conn:
            st_check = load_status_as_of(
                conn, self.ns, "2026-12-25", ["600036.SH", "601166.SH"],
                datetime.fromisoformat("2026-12-25T10:35:00+08:00"),
            )
            before = load_status_as_of(conn, self.ns, "2026-12-25", ["600036.SH"],
                                       datetime.fromisoformat("2026-12-25T09:19:59+08:00"))
            self.assertFalse(before["gate_passed"])
            self.assertTrue(st_check["gate_passed"])
            self.assertTrue(st_check["intraday_halt_ignored"])
            self.assertTrue(st_check["per_symbol"]["600036.SH"]["known_halted"])
            self.assertFalse(st_check["per_symbol"]["601166.SH"]["known_halted"])

        # Redis outage leaves outbox PENDING; recovery delivers monotonic notice cleanly.
        class _DownCache:
            def eval(self, *args, **kwargs):
                raise ConnectionError("redis down")

        self.assertEqual(dispatch_penetration_notices(self.ledger, _DownCache()), "PENDING")
        with self.ledger._connect() as conn:
            conn.execute("UPDATE stk_pen_outbox SET next_retry_at=clock_timestamp() - interval '1 second' WHERE ns=%s", (self.ns,))
        with cache_client(self.ledger.settings) as cache:
            st = dispatch_penetration_notices(self.ledger, cache)
            self.assertEqual(st, "SENT")

        # Read-only APIs must make zero provider HTTP requests.
        with patch("modules.strategy_hermes.stage2.market_bootstrap.fetch", side_effect=AssertionError("no HTTP")):
            cov2 = read_coverage(self.ledger)
            self.assertTrue(cov2["status_source_gate"]["gate_passed"])
            self.assertTrue(cov2["status_source_gate"]["intraday_halt_ignored"])
            self.assertEqual(cov2["funnel"]["runs_ranked"], 1)
            runs_view = read_runs(self.ledger, "mode=FORWARD")
            self.assertEqual(len(runs_view["items"]), 2)
            met = read_metrics(self.ledger, "mode=FORWARD")
            self.assertEqual(met["fixed_status"], "NOT_ENABLED")


if __name__ == "__main__":
    unittest.main()
