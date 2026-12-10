"""News plan P1: candidate records, T+1 / three-session labels and the validation summary."""
from datetime import datetime, timedelta
from decimal import Decimal
import json
import os
import unittest
from uuid import uuid4

from modules.strategy_hermes.simulator import CHINA
from modules.strategy_hermes.stage2 import candidate_outcomes as co

ENV = os.environ.get("STAGE2_TEST_ENV_FILE")


def product(code, *, ready=True, price="1.000", matched="0.01", rising="0.7"):
    return dict(etf=code, execution_eligibility="READY" if ready else "BLOCKED",
                quote=dict(price_cny=price, etf_pct_chg="0.005", observed_at="2026-12-01T10:34:00+08:00"),
                matched_weighted_ret=matched, rising_exposure_share=rising,
                representativeness=dict(known_exposure="0.8", exposure_tier="CORE_REPRESENTATIVE"),
                observed_turnover=dict(mean_amount_cny="30000000.0", sessions=5), rule=dict(price_limit_ratio="0.1"))


def round_(guarded=True):
    sectors = {
        "s1": dict(facts=dict(board_return_ratio="0.012", breadth=dict(up_ratio="0.7")), prior_active=True, held=False,
                   products=[product("A"), product("B", ready=False)]),
        "s2": dict(facts=dict(board_return_ratio="0.010"), prior_active=False, held=False,
                   products=[product("C", matched="-0.01")]),
        "s3": dict(facts=dict(board_return_ratio="-0.01"), prior_active=True, held=True, products=[product("D")]),
    }
    octop = dict(order=["s1", "s2"], etfs=dict(s1=["A"], s2=["C"]), warnings={}, submitted=dict(s1=1, s2=2),
                 choices=dict(s1=["A"], s2=["C"], s3=["D"]),
                 explanations=dict(s1=dict(source="AI_WITH_FACTS", qualitative_rationale="主线增强"),
                                   s2=dict(source="AI_WITH_FACTS", qualitative_rationale="新方向启动")))
    if guarded:
        octop.update(guard_version="priority-demotion-v1", demoted=dict(s2="CARRIER_DIVERGENT"),
                     warnings=dict(s2="PRIORITY_DEMOTED:CARRIER_DIVERGENT"))
    phases = dict(s1=dict(phase="STRENGTHEN"), s2=dict(phase="NEW"), s3=dict(phase="WEAKEN"))
    decisions = [dict(sector_id="s1", buy_priority=1), dict(sector_id="s2", buy_priority=2)]
    return dict(sectors=sectors, octop=octop, phases=phases, decisions=decisions)


class CandidateRows(unittest.TestCase):
    def test_entry_sectors_yield_chosen_and_ready_etfs_with_queue_positions(self):
        rows = {(r["sector_id"], r["etf"]): r for r in co.candidate_rows(round_())}
        self.assertEqual(set(rows), {("s1", "A"), ("s2", "C")})  # B is neither chosen nor READY; s3 is WEAKEN
        self.assertEqual((rows["s1", "A"]["queue_position"], rows["s1", "A"]["valid_rank"]), (1, 1))
        self.assertEqual((rows["s2", "C"]["queue_position"], rows["s2", "C"]["valid_rank"]), (2, None))
        self.assertEqual((rows["s2", "C"]["demotion"], rows["s2", "C"]["demotion_source"]),
                         ("CARRIER_DIVERGENT", "RECORDED"))
        self.assertEqual(rows["s1", "A"]["features"]["up_ratio"], "0.7")

    def test_rounds_before_the_guard_get_a_shadow_demotion(self):
        rows = {(r["sector_id"], r["etf"]): r for r in co.candidate_rows(round_(guarded=False))}
        self.assertEqual((rows["s2", "C"]["demotion"], rows["s2", "C"]["demotion_source"]),
                         ("CARRIER_DIVERGENT", "SHADOW"))
        self.assertIsNone(rows["s1", "A"]["demotion"])


def bar(o, h, l, c):
    return dict(open=str(o), high=str(h), low=str(l), close=str(c))


class Labels(unittest.TestCase):
    def test_touch_order_follows_open_then_range(self):
        self.assertEqual(co.label("1", [bar("1.03", "1.04", "1.02", "1.03")])["touch_first"], "TARGET")
        self.assertEqual(co.label("1", [bar("0.97", "0.99", "0.96", "0.98")])["touch_first"], "STOP")
        both = co.label("1", [bar("1.00", "1.03", "0.97", "1.00")])
        self.assertEqual((both["touch_first"], both["touch_session"]), ("BOTH", 1))
        later = co.label("1", [bar("1.00", "1.01", "0.99", "1.00"), bar("1.00", "1.023", "0.995", "1.02")])
        self.assertEqual((later["touch_first"], later["touch_session"]), ("TARGET", 2))
        self.assertEqual(later["r_t1_close"], Decimal("0"))
        flat = [bar("1.00", "1.01", "0.99", "1.00")] * 3
        self.assertEqual(co.label("1", flat)["touch_first"], "TIMEOUT")
        self.assertIsNone(co.label("1", flat[:2])["touch_first"])
        self.assertIsNone(co.label(None, flat))

    def test_bars_normalise_and_pages_complete_on_a_short_page(self):
        bars = co.normalize_bars([dict(ts_code="A", open=1, high=1.1, low=0.9, close=1.0, pre_close=1, amount=10),
                                  dict(ts_code="bad", open=1, high=0.5, low=0.9, close=1.0)])
        self.assertEqual(list(bars), ["A"])
        self.assertTrue(co.bars_complete({0: (co.PAGE_ROWS, {}), 1: (12, {})}))
        self.assertFalse(co.bars_complete({0: (co.PAGE_ROWS, {})}))
        # An empty first page is a session the provider has not published yet, not a day without bars.
        self.assertFalse(co.bars_complete({0: (0, {})}))

    def test_session_bars_are_requested_from_five_the_next_day(self):
        days = ["2031-03-03", "2031-03-04", "2031-03-05", "2031-03-07"]
        at = lambda d, h, m=0: datetime(2031, 3, d, h, m, tzinfo=CHINA)
        self.assertEqual(co.closed_days(days, at(5, 16, 30)), ["2031-03-03", "2031-03-04"])   # 03-05 closed, not yet published
        self.assertEqual(co.closed_days(days, at(5, 23, 30)), ["2031-03-03", "2031-03-04"])
        self.assertEqual(co.closed_days(days, at(6, 4, 59)), ["2031-03-03", "2031-03-04"])
        self.assertEqual(co.closed_days(days, at(6, 5)), ["2031-03-03", "2031-03-04", "2031-03-05"])
        self.assertEqual(co.closed_days(days, at(8, 3)), ["2031-03-03", "2031-03-04", "2031-03-05"])  # 03-07 waits for 03-08 05:00
        self.assertEqual(co.closed_days(days, at(8, 5)), days)


@unittest.skipUnless(ENV, "set STAGE2_TEST_ENV_FILE to run PostgreSQL integration")
class CandidatePipeline(unittest.TestCase):
    def setUp(self):
        from dataclasses import replace
        from modules.strategy_hermes.stage2.postgres import PostgresLedger
        from modules.strategy_hermes.stage2.settings import Settings
        settings = Settings.read(ENV)
        self.ns = settings.redis_prefix + "candidates:" + uuid4().hex
        self.store = PostgresLedger(replace(settings, namespace=self.ns), "FROZEN")
        self.store.migrate()
        self.addCleanup(self.clean)

    def clean(self):
        with self.store._connect() as conn, conn.transaction():
            for table in ("candidate_outcomes", "candidate_scores", "candidate_rounds", "native_round_jobs",
                          "events", "v22_accounts"):
                if conn.execute("SELECT to_regclass(%s)", (table,)).fetchone()[0] is not None:
                    conn.execute(f"DELETE FROM {table} WHERE ns=%s", (self.ns,))
            conn.execute("DELETE FROM supplier_market_batches WHERE endpoint=%s AND scope->>'purpose'='candidate-outcomes' "
                         "AND scope->>'trade_date' LIKE '2031-%%'", (co.BAR_ENDPOINT,))
            conn.execute("DELETE FROM runs WHERE ns=%s", (self.ns,))

    def seed_round(self, report_id="octop-r1", day="2031-03-03", slot="10:35"):
        data = round_()
        analysis = dict(sectors=[dict(sector_id=sid, **info, etf_options=dict(products=info["products"]))
                                 for sid, info in data["sectors"].items()])
        context = dict(request=dict(buy_priority_contract="eligible-entries-v1"), analysis=analysis)
        payload = dict(sectors={sid: dict(phase=value["phase"], state="UP") for sid, value in data["phases"].items()},
                       input_meta=dict(octop=dict(
                           buy_priority_order=data["octop"]["order"], buy_priority_etfs=data["octop"]["etfs"],
                           buy_priority_warnings=data["octop"]["warnings"], buy_priority_submitted=data["octop"]["submitted"],
                           buy_priority_demoted=data["octop"]["demoted"],
                           buy_priority_guard_version=data["octop"]["guard_version"], etf_choices=data["octop"]["choices"],
                           research_explanations=data["octop"]["explanations"])))
        at = f"{day}T{slot}:30+08:00"
        with self.store._connect() as conn, conn.transaction():
            conn.execute("INSERT INTO runs VALUES (%s,'{}',NULL,'FROZEN') ON CONFLICT DO NOTHING", (self.ns,))
            conn.execute("INSERT INTO events VALUES (%s,'report',%s,%s,'fp',%s)", (self.ns, report_id, at, json.dumps(payload)))
            conn.execute("""INSERT INTO native_round_jobs (ns,run_id,trade_date,slot,state,context,decisions,report_id)
                            VALUES (%s,%s,%s,%s,'PUBLISHED',%s,%s,%s)""",
                         (self.ns, uuid4(), day, slot, json.dumps(context), json.dumps(data["decisions"]), report_id))
            account = dict(orders=[dict(id=report_id + ":A:BUY", state="FILLED", action="BUY")], positions={},
                           closed_cycles=[], audit=[dict(event=report_id, etf="C", reason="SKIP_ACCOUNT_LIMIT")])
            # Same DDL as LiveAccount.initialize, which owns this table.
            conn.execute("""CREATE TABLE IF NOT EXISTS v22_accounts
                (ns text PRIMARY KEY, config jsonb NOT NULL, body jsonb NOT NULL)""")
            conn.execute("INSERT INTO v22_accounts (ns, config, body) VALUES (%s,'{}',%s)", (self.ns, json.dumps(account)))

    def store_bars(self, day, rows):
        from modules.strategy_hermes.stage2.market_bootstrap import save
        save(self.store, "tushare", co.BAR_ENDPOINT, dict(purpose="candidate-outcomes", trade_date=day, page=0),
             dict(bars=co.normalize_bars(rows), raw_rows=len(rows)), len(rows), None, datetime.now(CHINA))

    def test_projection_labels_and_summary_on_real_tables(self):
        self.seed_round()
        self.assertEqual(co.project(self.store), 1)
        self.assertEqual(co.project(self.store), 0)  # idempotent
        days = ["2031-03-03", "2031-03-04", "2031-03-05", "2031-03-06"]
        now = datetime(2031, 3, 7, 5, 10, tzinfo=CHINA)
        self.assertEqual(co.missing_bar_page(self.store, days, now), ("2031-03-04", 0))
        self.store_bars("2031-03-04", [])                                  # provider had not published yet
        self.assertEqual(co.missing_bar_page(self.store, days, now), ("2031-03-04", 0))
        self.assertEqual(co.refresh_labels(self.store, days, now), 0)   # no NO_BAR from an empty page
        self.store_bars("2031-03-04", [dict(ts_code="A", open=1.0, high=1.01, low=0.99, close=1.005),
                                       dict(ts_code="C", open=0.99, high=1.0, low=0.975, close=0.98)])
        self.assertEqual(co.refresh_labels(self.store, days, now), 2)
        result = co.summary(self.store, "2031-03-01", "2031-03-31")
        self.assertEqual(result["by_queue"]["Q2"]["decided"], 1)       # C hit the stop on T+1
        self.assertEqual(result["by_queue"]["Q2"]["stop_first"], "1.0000")
        self.assertEqual(result["by_queue"]["Q1"]["decided"], 0)       # A still open after one session
        accounts = {row["etf"]: row["account_status"] for row in result["rows"]}
        self.assertEqual(accounts, dict(A="FILLED", C="SKIP_ACCOUNT_LIMIT"))
        self.assertEqual(result["by_demotion"]["CARRIER_DIVERGENT"]["samples"], 1)
        for day in days[2:]:
            self.store_bars(day, [dict(ts_code="A", open=1.0, high=1.01, low=0.99, close=1.0)])
        self.assertIsNone(co.missing_bar_page(self.store, days, now))
        co.refresh_labels(self.store, days, now)
        final = {row["etf"]: row for row in co.summary(self.store, "2031-03-01", "2031-03-31")["rows"]}
        self.assertEqual((final["A"]["status"], final["A"]["touch_first"]), ("COMPLETE", "TIMEOUT"))

    def test_attempted_pages_are_skipped_and_a_failed_page_does_not_block_labels(self):
        from modules.strategy_hermes.stage2.bulk_collect import RequestLog
        self.seed_round()
        co.project(self.store)
        days = ["2031-03-03", "2031-03-04", "2031-03-05", "2031-03-06"]
        now = datetime(2031, 3, 5, 5, 0, tzinfo=CHINA)
        run = "candidate-outcomes:test-" + uuid4().hex[:8]
        self.addCleanup(self.clean_requests, run)
        self.assertEqual(co.missing_bar_page(self.store, days, now, run), ("2031-03-04", 0))
        def fail():
            raise OSError("provider down")
        with self.assertRaises(OSError):
            RequestLog(self.store, run).call(co.BAR_SOURCE, co.bar_scope("2031-03-04", 0), fail,
                                             limit=co.DAILY_BAR_REQUESTS)
        self.assertIsNone(co.missing_bar_page(self.store, days, now, run))
        self.store_bars("2031-03-04", [dict(ts_code="A", open=1.0, high=1.01, low=0.99, close=1.0),
                                       dict(ts_code="C", open=1.0, high=1.0, low=0.97, close=0.98)])
        self.assertEqual(co.refresh_labels(self.store, days, now), 2)

    def clean_requests(self, run):
        with self.store._connect() as conn, conn.transaction():
            conn.execute("DELETE FROM collection_requests WHERE run_key=%s", (run,))

    def test_refresh_waits_for_the_close_on_trading_days(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        with TemporaryDirectory() as folder:
            calendar = Path(folder) / "calendar.json"
            calendar.write_text(json.dumps(dict(schema_version="hotspot_trade_calendar_v1", source="quant.trade_calendar",
                exchange="SSE", range_start="2031-03-01", range_end="2031-03-31",
                days={f"2031-03-{d:02d}": d not in (1, 2, 8, 9) for d in range(1, 32)})))
            job = co.CandidateOutcomeRefresh(self.store, None, calendar)
            self.assertEqual(job.tick(0, now=datetime(2031, 3, 3, 11, 0, tzinfo=CHINA))["state"], "WAITING_CLOSE")
            self.assertEqual(job.tick(500, now=datetime(2031, 3, 3, 9, 0, tzinfo=CHINA))["state"], "WAITING_CLOSE")
            self.seed_round()
            status = job.tick(1000, now=datetime(2031, 3, 3, 15, 30, tzinfo=CHINA))
            self.assertEqual((status["state"], status["projected_rounds"]), ("UPDATED", 1))
            # The 05:00 morning slot of a trading day is active so the previous session's bars can be requested.
            self.assertIn(job.tick(2000, now=datetime(2031, 3, 4, 5, 5, tzinfo=CHINA))["state"], ("UPDATED", "UP_TO_DATE"))


if __name__ == "__main__":
    unittest.main()
