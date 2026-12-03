"""LEFT sector returns from saved Tushare SW2021 rows; Kaipanla only joins hot sectors."""
from dataclasses import replace
from datetime import date, datetime, timedelta
from decimal import Decimal
import json
import os
import unittest
from unittest.mock import patch
from uuid import uuid4

from modules.strategy_hermes import data_updates_collect as collect
from modules.strategy_hermes import hot_sectors_info as hot
from modules.strategy_hermes.ledger import encode
from modules.strategy_hermes.simulator import CHINA, moment
from modules.strategy_hermes.stage2.left_right_eod import SECTOR_SOURCE, _database_context
from modules.strategy_hermes.stage2.postgres import PostgresLedger
from modules.strategy_hermes.stage2.settings import Settings

ENV = os.environ.get("STAGE2_TEST_ENV_FILE")
DAYS = [date(1998, 3, 2) + timedelta(days=i) for i in range(5)]  # Monday to Friday
DAY = DAYS[-1]
AS_OF = moment("1998-03-07T06:30:00+08:00")
OBSERVED = moment("1998-03-07T06:10:00+08:00")
CODE = "600001.SH"


def member(code, l1, l2, start, end=None, name="测试股"):
    return dict(ts_code=code, name=name, l1_code=l1, l1_name="一级"+l1[:6], l2_code=l2, l2_name="二级"+(l2 or "")[:6],
                in_date=start, out_date=end)


@unittest.skipUnless(ENV, "requires isolated PostgreSQL STAGE2_TEST_ENV_FILE")
class TushareSectorStorage(unittest.TestCase):
    def setUp(self):
        settings = Settings.read(ENV)
        self.store = PostgresLedger(replace(settings, namespace=settings.redis_prefix+"lr-sw:"+uuid4().hex), "FROZEN")
        self.store.migrate()
        self.calendar_batch = "lr-sw-calendar-"+uuid4().hex
        self.batches = [self.calendar_batch]
        with self.store._connect() as conn, conn.transaction():
            conn.execute("""INSERT INTO supplier_batches(batch_id,api,requested_scope,collected_at,row_count,raw_rows,normalized)
                VALUES(%s,'trade_cal','{}',%s,7,'[]','{}')""", (self.calendar_batch, OBSERVED))
            for offset in range(-3, 9):
                when = DAYS[0] + timedelta(days=offset)
                conn.execute("""INSERT INTO supplier_trade_calendar(exchange,cal_date,is_open,batch_id) VALUES('SSE',%s,%s,%s)
                    ON CONFLICT(exchange,cal_date) DO UPDATE SET is_open=excluded.is_open,batch_id=excluded.batch_id""",
                    (when, when.weekday() < 5, self.calendar_batch))
        self.addCleanup(self.clean)

    def clean(self):
        with self.store._connect() as conn, conn.transaction():
            conn.execute("DELETE FROM left_right_assessments WHERE ns=%s", (self.store.ns,))
            conn.execute("DELETE FROM kaipanla_board_member_sets WHERE plate_id LIKE '99000_'")
            conn.execute("DELETE FROM supplier_reference_rows WHERE batch_id=ANY(%s)", (self.batches,))
            conn.execute("DELETE FROM supplier_market_batches WHERE batch_id=ANY(%s)", (self.batches,))
            conn.execute("DELETE FROM supplier_trade_calendar WHERE batch_id=%s", (self.calendar_batch,))
            conn.execute("DELETE FROM supplier_batches WHERE batch_id=%s", (self.calendar_batch,))

    def publish(self, dataset, day, raw, observed=OBSERVED):
        rows, details, scoped = collect.normalize_reference(dataset, raw, day, {}, observed)
        receipt = collect.publish_reference(self.store, dataset, day, "run-"+uuid4().hex, scoped, rows, observed, details)
        self.batches.append(receipt["batch_id"])
        return receipt

    def test_saved_sw_snapshot_and_daily_returns_feed_the_left_sector_input(self):
        snapshot = self.publish("index_member_all", DAY, [
            member(CODE, "801780.SI", "801783.SI", "19980303"),
            member(CODE, "801010.SI", "801016.SI", "19900101", "19980303"),
            member("600002.SH", "801950.SI", "801961.SI", "19900101"),  # unpublished level 2
        ])
        self.assertEqual(snapshot["row_count"], 3)
        for when, change in zip(DAYS, ("1", "-0.5", "0.25", "2", "1.5")):
            self.publish("sw_daily", when, [
                dict(ts_code="801783.SI", trade_date=when.strftime("%Y%m%d"), name="股份制银行Ⅱ", close="1000", pct_change=change),
                dict(ts_code="801950.SI", trade_date=when.strftime("%Y%m%d"), name="煤炭", close="2000", pct_change="1"),
                dict(ts_code="801016.SI", trade_date=when.strftime("%Y%m%d"), name="种植业", close="900", pct_change="9"),
            ])
        context = _database_context(self.store, DAY, [CODE, "600002.SH", "600003.SH"], AS_OF)
        link = context["links"][CODE][0]
        self.assertEqual((link["id"], link["membership_date"], link["snapshot_date"]), ("sw2021:801783.SI", "1998-03-03", str(DAY)))
        value = context["sector_values"][CODE]
        expected = Decimal(1)
        for change in ("1", "-0.5", "0.25", "2", "1.5"):
            expected *= 1+Decimal(change)/100
        # Previous-day (Mar 5) membership is the new industry, not the retired one.
        self.assertEqual((value["sector_id"], value["sector_level"], value["source"]), ("sw2021:801783.SI", "L2", SECTOR_SOURCE))
        self.assertEqual(Decimal(value["value"]), expected-1)
        fallback = context["sector_values"]["600002.SH"]
        self.assertEqual((fallback["sector_id"], fallback["sector_level"]), ("sw2021:801950.SI", "L1"))
        self.assertNotIn("600003.SH", context["sector_values"])
        with self.store._connect() as conn:
            coverage = conn.execute("""SELECT business_date,row_count FROM data_coverage
                WHERE scope='' AND dataset='sw_daily' AND business_date=ANY(%s) ORDER BY 1""", (DAYS,)).fetchall()
        self.assertEqual(coverage, [(day, 3) for day in DAYS])  # the coverage calendar counts saved SW rows
        early = _database_context(self.store, DAY, [CODE], OBSERVED - timedelta(minutes=1))
        self.assertEqual((early["links"], early["sector_values"]), ({}, {}))
        # Retired rows are their own periods, keyed by stock, industry and start date.
        with self.store._connect() as conn:
            keys = sorted(row[0] for row in conn.execute("""SELECT entity_key FROM supplier_reference_rows
                WHERE dataset='index_member_all' AND batch_id=%s""", (snapshot["batch_id"],)).fetchall())
        self.assertEqual(keys, ["600001.SH|801016.SI|1990-01-01", "600001.SH|801783.SI|1998-03-03", "600002.SH|801961.SI|1990-01-01"])

    def test_invalid_sw_rows_are_rejected_before_storage(self):
        with self.assertRaisesRegex(ValueError, "SOURCE_SECTOR_CODE_MISSING"):
            collect.normalize_reference("index_member_all", [member(CODE, "801780.SI", None, "19980303")], DAY, {}, OBSERVED)
        with self.assertRaisesRegex(ValueError, "SOURCE_SECTOR_PERIOD_INVALID"):
            collect.normalize_reference("index_member_all", [member(CODE, "801780.SI", "801783.SI", "19980303", "19980303")], DAY, {}, OBSERVED)
        rows, _, scoped = collect.normalize_reference("sw_daily", [
            dict(ts_code="801783.SI", trade_date="19980306", name="x", close="1", pct_change="1.25"),
            dict(ts_code="801783.SI", trade_date="19980305", name="x", close="1", pct_change="9")], DAY, {}, OBSERVED)
        self.assertEqual([row["body"]["return_ratio"] for row in rows], ["0.0125"])
        self.assertEqual(len(scoped), 1)
        with self.assertRaisesRegex(ValueError, "SOURCE_STOCK_CODE_MISSING"):
            collect.normalize_reference("sw_daily", [dict(ts_code="000001.SZ", trade_date="19980306", name="x", close="1", pct_change="1")],
                                        DAY, {}, OBSERVED)

    def test_collection_requests_only_missing_days_and_a_stale_member_snapshot(self):
        calls = []
        def fake(store, client, dataset, day, body, request, checkpoint):
            calls.append((dataset, day))
            return dict(status="OK")
        issues = []
        now = datetime(1998, 3, 7, 6, 30, tzinfo=CHINA)
        with patch.object(collect, "UpdateTushare"), patch.object(collect, "collect_reference", side_effect=fake):
            self.publish("sw_daily", DAYS[0], [dict(ts_code="801783.SI", trade_date="19980302", name="x", close="1", pct_change="1")])
            collect.collect_sw_sectors(self.store, "/private/tushare.json", DAYS, None, lambda: None, issues, now=now)
            self.assertEqual(calls[0], ("index_member_all", DAY))
            self.assertEqual(calls[1:], [("sw_daily", day) for day in DAYS[1:]])
            calls.clear()
            self.publish("index_member_all", DAY, [member(CODE, "801780.SI", "801783.SI", "19980303")], observed=now-timedelta(days=1))
            collect.collect_sw_sectors(self.store, "/private/tushare.json", DAYS, None, lambda: None, issues, now=now)
            self.assertEqual(calls, [("sw_daily", day) for day in DAYS[1:]])
            collect.collect_sw_sectors(self.store, None, DAYS, None, lambda: None, issues, now=now)
        self.assertEqual(issues, [dict(source="tushare:sw_daily", reason="CONFIG_UNAVAILABLE")])

    def test_sector_and_projection_failures_are_issues_not_job_errors(self):
        issues = []
        collect.collect_sw_sectors(self.store, "/not/a/private/config.json", DAYS, None, lambda: None, issues,
                                   now=datetime(1998, 3, 7, 6, 30, tzinfo=CHINA))
        self.assertEqual([issue["source"] for issue in issues], ["tushare:sw_daily"])
        from modules.strategy_hermes import left_right_backfill_collectors as collectors
        import psycopg
        issues = []
        def page(store, captures, endpoint, day, offset, plate):
            return dict(rows=1, total=1, ids=["990009" if endpoint == "042" else "600001.SH"])
        calendar = {str(DAYS[0] + timedelta(days=offset)): (DAYS[0] + timedelta(days=offset)).weekday() < 5 for offset in range(-3, 9)}
        with patch.object(collectors, "_calendar", return_value=calendar), patch.object(collectors, "_existing_page", return_value=None), \
             patch.object(collectors, "_page", side_effect=page), \
             patch.object(collectors, "project_board_members", side_effect=psycopg.errors.QueryCanceled("timeout")):
            collectors.collect_boards(self.store, dict(date_from=str(DAY), date_to=str(DAY)), DAYS[0]-timedelta(days=10),
                DAY+timedelta(days=2), object(), lambda source, scope, operation: dict(status="SAVED", receipt=operation()),
                lambda: None, issues)
        self.assertEqual([issue["reason"] for issue in issues], ["PROJECTION_QueryCanceled"])

    def page(self, plate, index, codes, total, day="1998-03-05", at=OBSERVED):
        batch = "lr-sw-046-"+uuid4().hex
        self.batches.append(batch)
        scope = dict(Date=day, PlateID=plate, Index=str(index), st="1000", Type="1", Order="1", RStart="0925", REnd="1500")
        body = dict(trade_days=[day], reported_total=total, rows=[[code, "名称", "", 0] for code in codes])
        with self.store._connect() as conn:
            conn.execute("""INSERT INTO supplier_market_batches(batch_id,provider,endpoint,scope,collected_at,source_clock,row_count,body)
                VALUES(%s,'kaipanla','046',%s,%s,NULL,%s,%s)""", (batch, encode(scope), at, len(codes), encode(body)))
        return batch

    def score(self, code, family, value):
        body = dict(ts_code=code, code=code, family=family, setup_score=value, status="READY", trade_date=str(DAY), name=code,
                    sectors=[dict(id="sw2021:801783.SI", membership_date="1998-03-03", source="Tushare", source_batch="x")])
        with self.store._connect() as conn:
            conn.execute("""INSERT INTO left_right_assessments(ns,trade_date,code,family,published_at,evidence_sha256,status,
                setup_score,return_ratio,name,version_id,source,body) VALUES(%s,%s,%s,%s,%s,%s,'READY',%s,0,%s,%s,'fixture',%s)""",
                (self.store.ns, DAY, code, family, AS_OF, "e"*64, value, code,
                 "left_v3.1.3_adj" if family == "LEFT" else "right_v3.1.2_adj", encode(body)))

    def test_complete_046_batches_are_projected_and_join_hot_sector_scores(self):
        first = self.page("990001", 0, ["600001", "600002"], 3)
        self.page("990001", 0, ["600001", "600002"], 3, at=OBSERVED-timedelta(hours=1))  # older revision ignored
        second = self.page("990001", 2, ["600003"], 3)
        self.page("990002", 0, ["600001"], 2)            # second page missing
        self.page("990003", 0, ["600001", "abc"], 2)     # invalid symbol
        with self.store._connect() as conn:
            self.assertEqual(conn.execute("SELECT project_kaipanla_board_members('1998-03-05')").fetchone()[0], 1)
            self.assertEqual(conn.execute("SELECT project_kaipanla_board_members('1998-03-05')").fetchone()[0], 0)
            saved = conn.execute("""SELECT reported_total,source_batches FROM kaipanla_board_member_sets
                WHERE plate_id='990001' AND member_date='1998-03-05'""").fetchone()
            members = [row[0] for row in conn.execute("""SELECT symbol FROM kaipanla_board_members
                WHERE plate_id='990001' ORDER BY symbol""").fetchall()]
        self.assertEqual((saved[0], json.loads(saved[1]) if isinstance(saved[1], str) else saved[1]), (3, [first, second]))
        self.assertEqual(members, ["600001", "600002", "600003"])
        for code, family, value in ((CODE, "LEFT", 80), ("600002.SH", "RIGHT", 72), ("600003.SH", "RIGHT", 60),
                                    ("600002.SH", "LEFT", 74), ("000009.SZ", "LEFT", 90)):
            self.score(code, family, value)
        selections = {str(DAY): ["kaipanla:990001", "kaipanla:990002"], "1998-03-09": ["kaipanla:990001"]}
        groups, days = hot.load_board_groups(self.store, selections)
        self.assertEqual(days, {str(DAY)})
        board, totals = groups[str(DAY)]["kaipanla:990001"]
        self.assertEqual(totals, {"LEFT": 1, "RIGHT": 1})
        self.assertEqual([(row["ts_code"], row["board_membership_date"]) for row in board["LEFT"] + board["RIGHT"]],
                         [(CODE, "1998-03-05"), ("600002.SH", "1998-03-05")])
        self.assertEqual(groups[str(DAY)]["kaipanla:990002"], ({"LEFT": [], "RIGHT": []}, {"LEFT": 0, "RIGHT": 0}))
        # A member batch dated after the score day is never used for that day.
        with self.store._connect() as conn:
            conn.execute("DELETE FROM kaipanla_board_member_sets WHERE plate_id='990001'")
        self.page("990001", 0, ["600001", "600002", "600003"], 3, day="1998-03-09")
        with self.store._connect() as conn:
            conn.execute("SELECT project_kaipanla_board_members('1998-03-09')")
        groups, _ = hot.load_board_groups(self.store, {str(DAY): ["kaipanla:990001"]})
        self.assertEqual(groups[str(DAY)]["kaipanla:990001"][1], {"LEFT": 0, "RIGHT": 0})


if __name__ == "__main__":
    unittest.main()
