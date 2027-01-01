"""Tests for D5 minute opportunity scan, isolated OCTOP light rounds, and adaptive depth."""
from dataclasses import replace
from datetime import datetime
from decimal import Decimal
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock
from uuid import uuid4

import psycopg

from modules.strategy_hermes import account_v22 as engine
from modules.strategy_hermes.native_mcp import application, tools_schema
from modules.strategy_hermes.simulator import CHINA, moment
from modules.strategy_hermes.stage2.inputs import cache_client
from modules.strategy_hermes.stage2.intraday import collect_research_books
from modules.strategy_hermes.stage2.light_rounds import (
    LIGHT_SLOTS,
    LightRounds,
    lead_minutes_to_next_formal,
    light_tick,
)
from modules.strategy_hermes.stage2.opportunity_scan import (
    STATUS_NOT_COLLECTED,
    STATUS_NOT_DETAILED,
    STATUS_WEAKENING,
    compute_scan,
    latest_scan,
    read_committed_minute_boards,
    save_scan,
    trading_minutes_between,
)
from modules.strategy_hermes.stage2.postgres import PostgresLedger
from modules.strategy_hermes.stage2.provider_errors import ProviderFailure
from modules.strategy_hermes.stage2.settings import Settings
from modules.strategy_hermes.stage2.v22_monitor import QuoteMonitor, SAMPLE_SECONDS, _needs_fast_depth, batch_research_codes
from tools.configure_octop_light import build_bundle, validate_bundle

ENV = os.environ.get("STAGE2_TEST_ENV_FILE")
DAY = "2026-12-31"


class OpportunityScanPureTests(unittest.TestCase):
    def test_committed_041_small_moves_are_percentage_points(self):
        # First three values are stored 2026-12-31 14:51 production 041 inputs.
        # Cover both sides of the former 0.5 threshold and missing values.
        values = ("0.489", "0.163", "-0.045", "0.5", "-0.5", "0.501", "-0.501", "0", None, "invalid")
        expected = ("0.00489", "0.00163", "-0.00045", "0.005", "-0.005", "0.00501", "-0.00501", "0", None, None)
        rows = [[str(801000+i), "sector", "10", value] for i, value in enumerate(values)]
        conn = Mock()
        conn.execute.return_value.fetchall.return_value = [
            ("stored-041", json.dumps({"minute": "14:51"}), json.dumps({"rows": rows}), moment(f"{DAY}T14:51:02+08:00"))
        ]
        frame, = read_committed_minute_boards(conn, DAY)
        actual = [frame["boards"][f"kaipanla:{801000+i}"]["return_ratio"] for i in range(len(values))]
        self.assertEqual(actual, [Decimal(v) if v is not None else None for v in expected])

    def test_041_19col_enables_strength_flow_slope_watch_and_cutoff_bounds(self):
        # 19-column real Kaipanla 041 layout: [id, name, strength, pct, speed, turnover, net_inflow, ...]
        def _row(sid, name, strength, pct, speed, turnover, net_inflow):
            return [sid, name, strength, pct, speed, turnover, net_inflow, 0, 0, "1", 0, "1", 0, 0, 0, "1", "1", strength, pct]

        rows_1002 = [
            _row("801001", "S1", 100, "0.200", "0.10", 100000000, -5000000),
            _row("801002", "S2", 200, "0.100", "0.00", 100000000, 1000000),
            _row("801003", "S3", 50, "0.000", "0.00", 100000000, 0),
        ]
        # Build 11 sectors so the rising sector isn't swallowed into FORMAL_DISCOVERY (max 8 new directions).
        for idx in range(4, 13):
            rows_1002.append(_row(f"8010{idx:02d}", f"H{idx}", 500 + idx, f"{0.5 + idx * 0.1:.3f}", "0.2", 200000000, 1000000))
        rows_1005 = [
            _row("801001", "S1", 160, "0.450", "0.25", 130000000, 8000000),
            _row("801002", "S2", 180, "-0.100", "-0.10", 110000000, -2000000),
            _row("801003", "S3", 50, "0.000", "0.00", 100000000, 0),
        ]
        for idx in range(4, 13):
            rows_1005.append(_row(f"8010{idx:02d}", f"H{idx}", 500 + idx, f"{0.5 + idx * 0.1:.3f}", "0.2", 200000000, 1000000))
        rows_1010 = [_row("801001", "S1", 999, "5.000", "1.0", 900000000, 90000000)]

        # SQL returns rows DESC; future 10:10 row must be excluded by cutoff=10:05:10.
        conn = Mock()
        conn.execute.return_value.fetchall.return_value = [
            ("b-1010", json.dumps({"minute": "10:10"}), json.dumps({"rows": rows_1010}), moment(f"{DAY}T10:10:02+08:00")),
            ("b-1005", json.dumps({"minute": "10:05"}), json.dumps({"rows": rows_1005}), moment(f"{DAY}T10:05:02+08:00")),
            ("b-1002", json.dumps({"minute": "10:02"}), json.dumps({"rows": rows_1002}), moment(f"{DAY}T10:02:02+08:00")),
        ]
        frames = read_committed_minute_boards(conn, DAY, cutoff=f"{DAY}T10:05:10+08:00")
        sql_text, sql_params = conn.execute.call_args.args
        self.assertIn("ORDER BY collected_at DESC, batch_id DESC", sql_text)
        self.assertIn("LIMIT %s", sql_text)
        self.assertIn("scope->>'minute' <= %s", sql_text)
        self.assertEqual(sql_params[3], "10:05")
        self.assertEqual([f["minute"] for f in frames], ["10:02", "10:05"])

        scan = compute_scan(
            ns="ns-d5",
            trade_date=DAY,
            source_minute="10:05",
            source_at=frames[-1]["source_at"],
            boards=frames[-1]["boards"],
            history_frames=frames[:-1],
            research_capacity=12,
        )
        by_sid = {item["sector_id"]: item for item in scan["items"]}
        self.assertEqual(by_sid["kaipanla:801001"]["fund_flow_status"], "KNOWN")
        self.assertEqual(by_sid["kaipanla:801001"]["slope_basis"], "STRENGTH_FLOW_3M")
        self.assertEqual(by_sid["kaipanla:801001"]["category"], "SLOPE_WATCH")
        self.assertEqual(by_sid["kaipanla:801001"]["data_state"], STATUS_NOT_DETAILED)
        self.assertEqual(scan["coverage"]["slope_watch_count"], 1)
        self.assertEqual(scan["coverage"]["slope_basis_counts"]["STRENGTH_FLOW_3M"], 12)
        self.assertEqual(by_sid["kaipanla:801002"]["data_state"], STATUS_WEAKENING)

        # latest_scan enforces source_at <= as_of when provided.
        conn2 = Mock()
        conn2.execute.return_value.fetchone.return_value = None
        self.assertIsNone(latest_scan(conn2, "ns-d5", DAY, as_of=f"{DAY}T10:05:10+08:00"))
        self.assertIn("source_at <= %s", conn2.execute.call_args.args[0])

    def test_early_morning_preheat_window_covers_method_a_fill(self):
        empty_state = engine.account("100000.00")
        self.assertTrue(_needs_fast_depth(empty_state, moment(f"{DAY}T09:37:05+08:00")))
        self.assertTrue(_needs_fast_depth(empty_state, moment(f"{DAY}T09:41:05+08:00")))
        self.assertFalse(_needs_fast_depth(empty_state, moment(f"{DAY}T09:39:00+08:00")))
        self.assertFalse(_needs_fast_depth(empty_state, moment(f"{DAY}T10:15:00+08:00")))

    def test_lunch_break_excluded_1105_to_1305_is_30_trading_minutes(self):
        self.assertEqual(trading_minutes_between(f"{DAY}T11:05:00+08:00", f"{DAY}T13:05:00+08:00"), Decimal("30"))
        self.assertEqual(lead_minutes_to_next_formal(DAY, "11:05"), 30.0)
        self.assertEqual(lead_minutes_to_next_formal(DAY, "10:05"), 30.0)
        self.assertEqual(lead_minutes_to_next_formal(DAY, "13:35"), 30.0)
        self.assertIsNone(lead_minutes_to_next_formal(DAY, "14:50"))

    def test_scan_classifies_must_keep_zero_omission_slope_and_three_states(self):
        prev_boards = {
            "kaipanla:801001": {"observed_at": f"{DAY}T10:02:00+08:00", "return_ratio": "0.010", "up_count": 20, "down_count": 80, "member_count": 100},
            "kaipanla:801002": {"observed_at": f"{DAY}T10:02:00+08:00", "return_ratio": "0.010", "up_count": 50, "down_count": 50, "member_count": 100},
            "kaipanla:801003": {"observed_at": f"{DAY}T10:02:00+08:00", "return_ratio": "0.005", "up_count": 30, "down_count": 70, "member_count": 100},
        }
        cur_boards = {
            "kaipanla:801001": {"observed_at": f"{DAY}T10:05:00+08:00", "return_ratio": "0.025", "up_count": 65, "down_count": 35, "member_count": 100},
            "kaipanla:801002": {"observed_at": f"{DAY}T10:05:00+08:00", "return_ratio": "0.002", "up_count": 30, "down_count": 70, "member_count": 100},
            "kaipanla:801003": {"observed_at": f"{DAY}T10:05:00+08:00", "return_ratio": "0.010", "up_count": 40, "down_count": 60, "member_count": 100},
        }
        scan = compute_scan(
            ns="ns-d5",
            trade_date=DAY,
            source_minute="10:05",
            source_at=f"{DAY}T10:05:00+08:00",
            boards=cur_boards,
            history_frames=[{"source_at": f"{DAY}T10:02:00+08:00", "boards": prev_boards}],
            must_keep=["kaipanla:801999"],
            research_capacity=12,
        )
        by_sid = {item["sector_id"]: item for item in scan["items"]}
        # MUST_KEEP without quote stays present with NOT_COLLECTED + needs_backfill.
        self.assertEqual(scan["coverage"]["must_keep_omitted"], 0)
        self.assertEqual(by_sid["kaipanla:801999"]["category"], "MUST_KEEP")
        self.assertEqual(by_sid["kaipanla:801999"]["data_state"], STATUS_NOT_COLLECTED)
        self.assertTrue(by_sid["kaipanla:801999"]["needs_backfill"])
        # Rising excess + improving breadth -> NOT_DETAILED; falling excess -> WEAKENING.
        self.assertEqual(by_sid["kaipanla:801001"]["data_state"], STATUS_NOT_DETAILED)
        self.assertEqual(by_sid["kaipanla:801002"]["data_state"], STATUS_WEAKENING)
        self.assertEqual(by_sid["kaipanla:801001"]["fund_flow_status"], "UNKNOWN")

    def test_octop_light_bundle_and_research_batching(self):
        bundle = build_bundle(model_ref="magpie_tel/group/never-stuck")
        self.assertTrue(validate_bundle(bundle))
        self.assertEqual([t["slot"] for t in bundle["tasks"]], list(LIGHT_SLOTS))
        codes = [f"51{i:04d}.SH" for i in range(230)]
        chunks = batch_research_codes(codes)
        self.assertEqual([len(c) for c in chunks], [100, 100, 30])
        res = collect_research_books(codes, lambda chunk: {c: {"ask1_cny": "1.0"} for c in chunk})
        self.assertEqual((res["batches"], res["requested"], len(res["books"])), (3, 230, 230))

    def test_mcp_light_tools_are_opt_in_and_keep_default_three(self):
        self.assertEqual(len(tools_schema()), 3)
        light_tools = tools_schema(light=True)
        self.assertEqual(len(light_tools), 6)
        self.assertEqual(
            [t["name"] for t in light_tools[3:]],
            ["stock_hermes_light_prepare", "stock_hermes_light_submit", "stock_hermes_light_status"],
        )

    def test_fast_depth_auto_degrades_to_5s_on_429_and_consecutive_timeouts(self):
        def _mock_state():
            st = engine.account("100000.00")
            st["regime"] = "BEAR_DEFENSE"
            st["quotes"] = {}
            st["orders"].append({
                "id": "o1", "etf": "515980.SH", "action": "BUY", "state": "PENDING",
                "at": f"{DAY}T09:35:00+08:00",
                "budget": "10000.00",
                "retries": 0,
                "candidate": {
                    "at": f"{DAY}T09:35:00+08:00",
                    "slot": "09:35",
                    "reference_price": "0.744",
                    "limit_ratio": "0.10",
                },
                "entry_wait": {"deadline_at": f"{DAY}T09:42:45+08:00"},
            })
            return st

        for exc in (ProviderFailure("429", kind="HTTP_STATUS", details={"http_status": 429}),):
            store = Mock()
            store.read.return_value = _mock_state()
            now = moment(f"{DAY}T09:41:00+08:00")
            mon = QuoteMonitor(
                store, [DAY], lambda: {"515980.SH": {"observed_at": now.isoformat(), "price_cny": "0.745", "tradeable": True}},
                lambda codes: (_ for _ in ()).throw(exc),
                lambda: now, failure_threshold=3, fast_depth_enabled=True, fast_depth_seconds=1.5,
            )
            mon._apply_frame(now, {"kind": "snapshot", "id": "q1", "at": now.isoformat(), "data_at": now.isoformat(),
                                   "quotes": {"515980.SH": {"observed_at": now.isoformat(), "price_cny": "0.745", "tradeable": True}}})
            self.assertTrue(mon.health()["fast_depth_degraded"])
            self.assertGreaterEqual(mon.health()["depth_interval_seconds"], SAMPLE_SECONDS)
            # Once depth recovers, fast-depth remains degraded at the 5s baseline instead of 1.5s.
            mon.depth = lambda codes: {c: {"observed_at": now.isoformat(), "ask1_cny": "0.745", "bid1_cny": "0.744"} for c in codes}
            mon._apply_frame(now, {"kind": "snapshot", "id": "q-rec", "at": now.isoformat(), "data_at": now.isoformat(),
                                   "quotes": {"515980.SH": {"observed_at": now.isoformat(), "price_cny": "0.745", "tradeable": True}}})
            self.assertTrue(mon.health()["fast_depth_degraded"])
            self.assertEqual(mon.health()["depth_interval_seconds"], SAMPLE_SECONDS)

        # Two consecutive timeouts also degrade cleanly back to 5s.
        store2 = Mock()
        store2.read.return_value = _mock_state()
        now = moment(f"{DAY}T09:41:00+08:00")
        mon2 = QuoteMonitor(
            store2, [DAY], lambda: {}, lambda codes: (_ for _ in ()).throw(TimeoutError("t")),
            lambda: now, failure_threshold=3, fast_depth_enabled=True, fast_depth_seconds=1.5,
        )
        ev = {"kind": "snapshot", "id": "q1", "at": now.isoformat(), "data_at": now.isoformat(),
              "quotes": {"515980.SH": {"observed_at": now.isoformat(), "price_cny": "0.745", "tradeable": True}}}
        mon2._apply_frame(now, dict(ev))
        self.assertFalse(mon2.health()["fast_depth_degraded"])
        mon2._apply_frame(now, dict(ev, id="q2"))
        self.assertTrue(mon2.health()["fast_depth_degraded"])
        self.assertGreaterEqual(mon2.health()["depth_interval_seconds"], SAMPLE_SECONDS)


@unittest.skipUnless(ENV, "requires isolated PostgreSQL")
class LightRoundsIntegrationTests(unittest.TestCase):
    def setUp(self):
        settings = Settings.read(ENV)
        self.ns = settings.redis_prefix + "d5:" + uuid4().hex[:12]
        self.store = PostgresLedger(replace(settings, namespace=self.ns), "FROZEN")
        self.store.migrate()
        self.cache = cache_client(self.store.settings)
        self.work = TemporaryDirectory()
        self.addCleanup(self.work.cleanup)
        self.calendar = Path(self.work.name, "calendar.json")
        self.calendar.write_text(
            json.dumps(dict(
                schema_version="hotspot_trade_calendar_v1",
                source="quant.trade_calendar",
                exchange="SSE",
                range_start=DAY,
                range_end=DAY,
                days={DAY: True},
            )),
            encoding="utf-8",
        )
        self.light = LightRounds(self.store, self.calendar)
        self.addCleanup(self._clean)

    def _clean(self):
        self.cache.close()
        with self.store._connect() as conn, conn.transaction():
            for tbl in ("native_light_round_jobs", "opportunity_scans", "round_tasks", "events", "rotation", "cycles", "runs"):
                try:
                    conn.execute(f"DELETE FROM {tbl} WHERE ns=%s", (self.ns,))
                except psycopg.Error:
                    pass

    def test_scan_dedup_and_light_rounds_isolated_from_formal_tables(self):
        scan1 = compute_scan(
            ns=self.ns, trade_date=DAY, source_minute="10:05", source_at=f"{DAY}T10:05:00+08:00",
            boards={"kaipanla:801001": {"observed_at": f"{DAY}T10:05:00+08:00", "return_ratio": "0.02"}},
        )
        with self.store._connect() as conn, conn.transaction():
            self.assertTrue(save_scan(conn, scan1)["inserted"])
            self.assertFalse(save_scan(conn, scan1)["inserted"])
        # Supplier revision at same minute yields a new scan_id without overwriting.
        scan2 = compute_scan(
            ns=self.ns, trade_date=DAY, source_minute="10:05", source_at=f"{DAY}T10:05:10+08:00",
            boards={"kaipanla:801001": {"observed_at": f"{DAY}T10:05:10+08:00", "return_ratio": "0.025"}},
        )
        with self.store._connect() as conn, conn.transaction():
            self.assertTrue(save_scan(conn, scan2)["inserted"])
            cnt = conn.execute("SELECT count(*) FROM opportunity_scans WHERE ns=%s", (self.ns,)).fetchone()[0]
            self.assertEqual(cnt, 2)

        # Light round 10:05 lifecycle.
        q = self.light.prepare("10:05", now=f"{DAY}T10:05:10+08:00")
        self.assertEqual(q["state"], "QUEUED")
        ready = light_tick(self.light)
        self.assertEqual(ready["state"], "READY")
        self.assertEqual(ready["context"]["lead_trading_minutes_to_next_formal"], 30.0)
        rec = self.light.submit(q["run_id"], [{"sector_id": "kaipanla:801001", "signal_note": "升温观察", "has_tradeable_etf": True}])
        self.assertEqual(rec["state"], "RECORDED")
        self.assertFalse(rec["trade_authorized"])

        # All light modes strictly forbid buy authorization keys.
        q1105 = self.light.prepare("11:05", now=f"{DAY}T11:05:10+08:00")
        light_tick(self.light)
        with self.assertRaisesRegex(ValueError, "LIGHT_WATCH_CANNOT_AUTHORIZE_BUY"):
            self.light.submit(q1105["run_id"], [{"sector_id": "kaipanla:801001", "buy_priority": 1}])

        # 14:50 strictly forbids buy authorization keys.
        q1450 = self.light.prepare("14:50", now=f"{DAY}T14:50:10+08:00")
        light_tick(self.light)
        with self.assertRaisesRegex(ValueError, "LIGHT_EXIT_WATCH_CANNOT_AUTHORIZE_BUY"):
            self.light.submit(q1450["run_id"], [{"sector_id": "kaipanla:801001", "buy_priority": 1}])

        # Formal tables remain completely untouched.
        with self.store._connect() as conn:
            for tbl in ("round_tasks", "events", "rotation", "cycles"):
                self.assertEqual(conn.execute(f"SELECT count(*) FROM {tbl} WHERE ns=%s", (self.ns,)).fetchone()[0], 0)

        # Formal round inter_round_watch reads latest non-14:50 RECORDED light observation + scan <= cutoff
        # even when a newer post-cutoff scan (e.g. 15:00) already exists in opportunity_scans.
        scan_late = compute_scan(
            ns=self.ns, trade_date=DAY, source_minute="15:00", source_at=f"{DAY}T15:00:00+08:00",
            boards={"kaipanla:801001": {"observed_at": f"{DAY}T15:00:00+08:00", "return_ratio": "0.04"}},
        )
        with self.store._connect() as conn, conn.transaction():
            save_scan(conn, scan_late)
        from unittest.mock import patch
        from modules.strategy_hermes.stage2.native_rounds import _read_inter_round_watch
        with self.store._connect() as conn, conn.transaction():
            conn.execute(
                "UPDATE native_light_round_jobs SET updated_at=%s WHERE ns=%s AND run_id=%s",
                (f"{DAY}T10:05:20+08:00", self.ns, q["run_id"]),
            )
        with patch.dict(os.environ, {"HERMES_LIGHT_ROUNDS": "on"}):
            watch = _read_inter_round_watch(self.store, DAY, moment(f"{DAY}T10:35:00+08:00"))
        self.assertIsNotNone(watch)
        self.assertFalse(watch["trade_authorized"])
        self.assertEqual(watch["light_slot"], "10:05")
        self.assertEqual(watch["scan_minute"], "10:05")
        self.assertEqual(watch["observations"][0]["sector_id"], "kaipanla:801001")

        # 14:50 exit watch is excluded from formal inter_round_watch.
        bid = f"d5-041-{uuid4().hex[:8]}"
        self.addCleanup(self._drop_batch, bid)
        with self.store._connect() as conn, conn.transaction():
            conn.execute(
                """INSERT INTO supplier_market_batches(batch_id, provider, endpoint, scope, body, row_count, collected_at)
                   VALUES(%s, 'kaipanla', '041', %s, %s, 1, %s) ON CONFLICT DO NOTHING""",
                (
                    bid,
                    json.dumps({"purpose": "intraday-boards", "trade_date": DAY, "minute": "10:05"}),
                    json.dumps({"rows": [["801001", "AI", "10", "0.02"]]}),
                    f"{DAY}T10:05:00+08:00",
                ),
            )
        from modules.strategy_hermes.stage2.opportunity_scan import run_minute_opportunity_scan
        scan_res = run_minute_opportunity_scan(self.store, DAY, f"{DAY}T10:05:30+08:00")
        self.assertIn(scan_res["state"], ("SAVED", "DUPLICATE"))
        self.assertEqual(scan_res["must_keep_omitted"], 0)

        # Confirm configure_octop_light prompts match the exact LIGHT_PATTERN declared in octop_native_guard.py.
        import re
        from pathlib import Path as _P
        guard_src = _P(__file__).resolve().parents[1].joinpath("deploy", "octop_native_guard.py").read_text(encoding="utf-8")
        m_pat = re.search(r'LIGHT_PATTERN\s*=\s*re\.compile\(r"([^"]+)"\)', guard_src)
        self.assertIsNotNone(m_pat)
        pat = re.compile(m_pat.group(1))
        bundle = build_bundle(model_ref="magpie_tel/group/never-stuck")
        for task in bundle["tasks"]:
            m = pat.search(task["prompt"])
            self.assertIsNotNone(m, task["prompt"])
            self.assertEqual(m.group(1), task["slot"])

    def _drop_batch(self, bid):
        with self.store._connect() as conn, conn.transaction():
            conn.execute("DELETE FROM supplier_market_batches WHERE batch_id=%s", (bid,))


if __name__ == "__main__":
    unittest.main()
