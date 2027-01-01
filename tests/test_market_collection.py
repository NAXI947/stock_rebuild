"""统一采集监控：互斥归因、四层漏斗、快照一致性、ns 归属、零分母、五态与 diag_v1 最小写入。"""
from dataclasses import replace
from datetime import date, datetime, timedelta
import json
import os
from unittest import TestCase, skipUnless
from unittest.mock import patch
from uuid import uuid4

from modules.strategy_hermes import market_collection as mc
from modules.strategy_hermes.stage2.bulk_collect import RequestLog
from modules.strategy_hermes.stage2.dual_collect import FrameBatch
from modules.strategy_hermes.stage2.market_bootstrap import ProbeError
from modules.strategy_hermes.stage2.penetration_collect import SharedPenetrationCollector
from modules.strategy_hermes.stage2.postgres import PostgresLedger
from modules.strategy_hermes.stage2.settings import Settings
from modules.strategy_hermes.simulator import CHINA

T = datetime.fromisoformat("2026-12-28T10:42:33+08:00")
DAY = T.date().isoformat()
RANKED = T - timedelta(seconds=13)
S1, S2, S3, P = "000026.SZ", "000651.SZ", "600000.SH", "512480.SH"


def stamp(seconds=0):
    return (T + timedelta(seconds=seconds)).isoformat()


def obs(source=0, received=None, available=None, quality="VALID", batch="b", payload=None):
    rec = source if received is None else received
    av = rec if available is None else available
    return dict(source=stamp(source), received=stamp(rec), available=stamp(av),
                quality=quality, batch=batch, payload=payload)


class Attribution(TestCase):
    def test_priority_mutual_exclusion_and_boundaries(self):
        # 恰好 10s 仍新鲜（dual_rank.fresh 用 <=），恰好 5s 不算错位（rank 用 >）。
        row = {"E": "80"}
        q = obs(source=-10, received=-9, available=-9)
        b = obs(source=-5, received=-4, available=-4)
        codes, primary, _, _ = mc.classify(row, q, b, T, RANKED, None, None, {})
        self.assertEqual((codes, primary), ([], None))
        q = obs(source=-10.001, received=-9, available=-9)
        codes, primary, _, _ = mc.classify(row, q, b, T, RANKED, None, None, {})
        self.assertEqual(primary, "STOCK_STALE")
        b = obs(source=-10.001, received=-9, available=-9)
        codes, primary, _, _ = mc.classify(row, q, b, T, RANKED, None, None, {})
        self.assertEqual(primary, "PARENT_STALE")  # 优先级高于 STOCK_STALE
        q = obs(source=-1, received=-1, available=-1)
        b = obs(source=-6.001, received=-5, available=-5)
        codes, primary, _, _ = mc.classify(row, q, b, T, RANKED, None, None, {})
        self.assertEqual(primary, "PAIR_SKEW")
        b = obs(source=-6, received=-5, available=-5)
        codes, primary, _, _ = mc.classify(row, q, b, T, RANKED, None, None, {})
        self.assertEqual(primary, None)

    def test_missing_parent_evidence_is_pending_not_stock_stale(self):
        # 基准 report:110:3：个股证据超时但缺母基证据 → 待核，不得归因为个股自身超时。
        q = obs(source=-23, received=-22, available=-22)
        codes, primary, evidence, _ = mc.classify({"reason": "QUOTE_STALE"}, q, None, T, RANKED, None, None, {})
        self.assertEqual(primary, "EVIDENCE_INCOMPLETE")
        self.assertIn("STOCK_STALE", codes)
        self.assertEqual(evidence, "PARTIAL")
        # diag_v1 确认母基从未采到 → 明确 NO_USABLE_PARENT。
        codes, primary, evidence, _ = mc.classify({"reason": "QUOTE_STALE"}, q, None, T, RANKED, None,
                                                  {"drop_code": "NEVER_SEEN", "role": "PARENT"}, {})
        self.assertEqual(primary, "NO_USABLE_PARENT")
        self.assertEqual(evidence, "DIAG")
        fresh_q = obs(source=-3, received=-2, available=-2)
        codes, primary, _, _ = mc.classify({"reason": "QUOTE_STALE"}, fresh_q, None, T, RANKED, None,
                                           {"drop_code": "OLDER_THAN_10S", "role": "PARENT"}, {})
        self.assertEqual(primary, "PARENT_STALE")

    def test_quality_and_time_order_priority(self):
        q = obs(source=-23, received=-22, available=-22, quality="REJECTED")
        b = obs(source=-1, received=-1, available=-1)
        codes, primary, _, _ = mc.classify({}, q, b, T, RANKED, None, None, {})
        self.assertEqual(primary, "QUALITY_INVALID")
        q = obs(source=-1, received=-2, available=-1)  # 时钟非单调
        codes, primary, _, _ = mc.classify({}, q, b, T, RANKED, None, None, {})
        self.assertEqual(primary, "TIME_ORDER_INVALID")
        q = obs(source=-20, received=-19, available=-19)  # 早于 ranked（-13s）
        codes, primary, _, _ = mc.classify({}, q, b, T, RANKED, None, None, {})
        self.assertEqual(primary, "BEFORE_RANK")

    def test_business_reasons_stay_gray(self):
        self.assertTrue({"STOCK_PARENT_GAIN","STOCK_PARENT_HIGH"} <= mc.BUSINESS_REASONS)
        self.assertNotIn("PARENT_FACTS_MISSING",mc.BUSINESS_REASONS)
        q = obs(source=-1, received=-1, available=-1)
        b = obs(source=-1, received=-1, available=-1)
        codes, primary, _, _ = mc.classify({"E": "80", "reason": "LOW_E"}, q, b, T, RANKED, None, None, {})
        self.assertEqual((codes, primary), ([], None))

    def test_price_fields_invalid_when_clocks_pass(self):
        q = obs(source=-1, received=-1, available=-1, payload={"price_cny": "0", "pre_close_cny": "10"})
        b = obs(source=-1, received=-1, available=-1, payload={"price_cny": "1", "pre_close_cny": "1"})
        codes, primary, _, _ = mc.classify({}, q, b, T, RANKED, None, None, {"p0": "10", "b0": "1"})
        self.assertEqual(primary, "PRICE_FIELDS_INVALID")


class LatencyMath(TestCase):
    def test_segments_sum_to_total_and_negative_kept(self):
        q = obs(source=-8, received=-6, available=-3)
        seg = mc._segments(q, T)
        self.assertEqual(seg["segments"], [2.0, 3.0, 3.0])
        self.assertEqual(sum(seg["segments"]), seg["total"])
        self.assertFalse(seg["negative"])
        q = obs(source=-8, received=-9, available=-3)  # 负耗时：保留并标异常，禁止归零
        seg = mc._segments(q, T)
        self.assertEqual(seg["segments"][0], -1.0)
        self.assertTrue(seg["negative"])
        self.assertEqual(sum(seg["segments"]), seg["total"])
        q = obs(source=-8, received=None, available=-3)
        q["received"] = None
        seg = mc._segments(q, T)
        self.assertIsNone(seg["segments"][0])
        self.assertIn(0, seg["missing"])

    def test_percentiles_independent(self):
        values = list(range(1, 101))
        stats = mc._stats(values)
        self.assertEqual((stats["p50"], stats["p95"], stats["max"]), (50, 95, 100))
        self.assertEqual(mc._stats([])["p95"], None)


class Params(TestCase):
    def test_validation(self):
        p = mc.parse_params("")
        self.assertTrue(p["only_issues"])
        self.assertEqual(p["asset_type"], "all")
        for bad in ("asset_type=bond", "page_size=0", "page_size=101", "only_issues=yes",
                    "issue_code=NOT_A_CODE", "q=" + "x" * 41, "unknown=1", "cursor=-1"):
            with self.assertRaises(mc.QueryError, msg=bad):
                mc.parse_params(bad)
        p = mc.parse_params("trade_date=2026-12-28&asset_type=stock&only_issues=false&issue_code=PARENT_ISSUE")
        self.assertEqual((p["trade_date"], p["asset_type"], p["only_issues"], p["issue_code"]),
                         ("2026-12-28", "stock", False, "PARENT_ISSUE"))

    def test_layer_code_sets_cover_actual_and_alias(self):
        self.assertIn("ADV5_DATA_MISSING", mc.LAYER2_CODES)
        self.assertIn("ADV5_INSUFFICIENT_HISTORY", mc.LAYER2_CODES)
        self.assertIn("ADV5_BELOW_THRESHOLD", mc.LAYER3_CODES)
        self.assertIn("ADV5_BELOW_MIN", mc.LAYER3_CODES)
        self.assertIn("QUOTE_STALE", mc.DATA_REASONS)
        self.assertIn("LOW_E", mc.BUSINESS_REASONS)


@skipUnless(os.environ.get("STAGE2_TEST_ENV_FILE"), "isolated PG required")
class Database(TestCase):
    def setUp(self):
        settings = Settings.read(os.environ["STAGE2_TEST_ENV_FILE"])
        self.assertEqual(settings.env, "test")
        self.ns = settings.redis_prefix + "mc:" + uuid4().hex[:12]
        self.ledger = PostgresLedger(replace(settings, namespace=self.ns), "FROZEN")
        self.ledger.migrate()
        self._run_keys = []
        self.calendar = [date(2026, 12, 25), date(2026, 12, 26), date(2026, 12, 28),
                         date(2026, 12, 29), date(2026, 12, 30)]

    def tearDown(self):
        with self.ledger._connect() as conn, conn.transaction():
            for table in ("stk_dual_events", "stk_dual_daily", "stk_dual_accounts", "stk_dual_frames"):
                conn.execute("DELETE FROM " + table + " WHERE ns=%s", (self.ns,))
            for table in ("stk_pen_candidates", "stk_pen_signals", "stk_pen_runs", "stk_pen_reports",
                          "stk_pen_observations", "stk_pen_status_observations"):
                conn.execute("DELETE FROM " + table + " WHERE ns=%s", (self.ns,))
            conn.execute("DELETE FROM collection_requests WHERE run_key LIKE %s", (self.ns + "%",))
            if self._run_keys:
                conn.execute("DELETE FROM collection_requests WHERE run_key=ANY(%s)", (self._run_keys,))
            conn.execute("DELETE FROM supplier_reference_rows WHERE batch_id=%s", (self.ns + ":ref",))
            conn.execute("DELETE FROM supplier_market_batches WHERE batch_id=%s", (self.ns + ":ref",))

    def _coverage(self, conn):
        for source in ("tushare:stock_st", "tushare:suspend_d"):
            conn.execute("""INSERT INTO stk_pen_status_observations
                (ns,trade_date,symbol,source,valid_from,valid_to,revision,status_type,status_value,
                 source_at,received_at,available_at,coverage_batch_id,completeness)
                VALUES (%s,%s,'*',%s,%s,NULL,0,'COVERAGE','COMPLETE',%s,%s,%s,%s,'COMPLETE')""",
                         (self.ns, DAY, source, DAY + "T00:00:00+08:00",
                          DAY + "T08:00:00+08:00", DAY + "T08:00:00+08:00", DAY + "T08:00:01+08:00",
                          self.ns + ":cov:" + source))

    def _catalog(self, conn, codes):
        conn.execute("""INSERT INTO supplier_market_batches VALUES (%s,'tushare','reference',%s,%s,%s,1,%s)""",
                     (self.ns + ":ref", json.dumps({}), DAY + "T08:00:00+08:00", DAY + "T08:00:00+08:00",
                      json.dumps({})))
        for code in codes:
            dataset = "etf_basic" if code == P else "stock_basic"
            conn.execute("""INSERT INTO supplier_reference_rows VALUES (%s,%s,%s,%s,%s,%s)""",
                         (dataset, code, DAY, DAY + "T08:00:00+08:00",
                          json.dumps({"name": "样本" + code}), self.ns + ":ref"))

    def _report_fixture(self, conn, *, with_diag=False):
        self._coverage(conn)
        self._catalog(conn, [S1, S2, S3, P])
        fk = conn.execute("""INSERT INTO stk_pen_reports
            (ns,report_id,strategy_version,mode,trade_date,slot,planned_at,reported_at,job_updated_at,
             cutoff,first_seen_at,ranked_at,deadline_at,input_hash,status)
            VALUES (%s,'octop-mc-sample','v1.4','FORWARD',%s,'10:35',%s,%s,%s,%s,%s,%s,%s,'h','LOCKED')
            RETURNING id""",
                          (self.ns, DAY, stamp(-453), stamp(-450), stamp(-19), stamp(-453),
                           stamp(-18), stamp(-13), stamp(25))).fetchone()[0]
        rid = conn.execute("""INSERT INTO stk_pen_runs
            (ns,report_fk,report_id,etf,strategy_version,mode,trade_date,slot,account_revision,
             parameters,input_hash,is_primary,sample_quality,expected_count,checked_count,eligible_count,status,
             etf_frozen_quote)
            VALUES (%s,%s,'octop-mc-sample',%s,'v1.4','FORWARD',%s,'10:35','r1','{}','h',true,'FULL',3,3,2,'RANKED',%s)
            RETURNING id""", (self.ns, fk, P, DAY, json.dumps({"price_cny": "1.0"}))).fetchone()[0]
        conn.execute("""INSERT INTO stk_pen_signals (ns,run_id,sector_id,selected,queued,is_primary,priority)
            VALUES (%s,%s,'sec1',true,false,true,1)""", (self.ns, rid))
        candidates = [
            (S1, True, [], {"price_cny": "10.0"}),
            (S2, True, [], {"price_cny": "40.0"}),
            (S3, False, ["EXCLUDED_ST"], {"price_cny": "5.0"}),
        ]
        for i, (code, eligible, reasons, fq) in enumerate(candidates, 1):
            conn.execute("""INSERT INTO stk_pen_candidates
                (ns,run_id,stock_code,weight_rank,weight,eligible,filter_reasons,frozen_quote,adv5,
                 pure_rank,fused_rank)
                VALUES (%s,%s,%s,%s,%s,%s,%s::jsonb,%s::jsonb,50000000,%s,%s)""",
                         (self.ns, rid, code, i, "0.05", eligible, json.dumps(reasons), json.dumps(fq),
                          i if eligible else None, i if eligible else None))
        ranks = {
            S1: dict(code=S1, etf=P, reason="QUOTE_STALE",
                     evidence=dict(quote=dict(source=stamp(-3), received=stamp(-2), available=stamp(-2),
                                              quality="VALID", batch="b1"))),
            S2: dict(code=S2, etf=P, reason="QUOTE_STALE",
                     evidence=dict(quote=dict(source=stamp(-11.5), received=stamp(-10.5), available=stamp(-10.5),
                                              quality="VALID", batch="b2"),
                                   parent=dict(source=stamp(-3), received=stamp(-2), available=stamp(-2),
                                               quality="VALID", batch="b3"))),
        }
        summary = dict(mode="observe", count=2, valid=0, depth=[], version="SIM_TEMPLATE_V1",
                       data=dict(run_key=self.ns + ":frame", requests=[], cached={}, shared={}))
        if with_diag:
            summary["diag_v1"] = dict(diag_version="v1", live_etf_feed_enabled=False, datasets=dict(
                QUOTE=dict(deadline=stamp(25), required_count=3, usable_count=1, missing_symbols={
                    S2: dict(role="STOCK", start_bound=RANKED.isoformat(), drop_code="OLDER_THAN_10S",
                             last_source_at=stamp(-11.5), last_received_at=stamp(-10.5), last_available_at=stamp(-10.5),
                             last_batch_id="b2", quality="VALID", fetch_status="FETCHED_STALE"),
                    P: dict(role="PARENT", start_bound=RANKED.isoformat(), drop_code="NEVER_SEEN",
                            last_source_at=None, last_received_at=None, last_available_at=None,
                            last_batch_id=None, quality=None, fetch_status="SKIPPED_LIVE_ETF_FEED")}),
                DEPTH=dict(required_count=0, usable_count=0, missing_symbols={}),
                INSTRUMENT=dict(required_count=0, usable_count=0, missing_symbols={})))
        conn.execute("INSERT INTO stk_dual_frames VALUES (%s,%s,%s,%s,%s,%s,%s,%s::jsonb,%s::jsonb)",
                     (self.ns, "dual-v1.1:baseline", "report:%d:3" % fk, fk, DAY, T, "RANGE_ROTATION",
                      json.dumps(summary), json.dumps(ranks)))
        for batch, sym, src, payload in (("b1", S1, -3, {"price_cny": "10.0", "pre_close_cny": "9.8"}),
                                         ("b2", S2, -11.5, {"price_cny": "40.0", "pre_close_cny": "39.0"}),
                                         ("b3", P, -3, {"price_cny": "1.0", "pre_close_cny": "0.99"})):
            conn.execute("""INSERT INTO stk_pen_observations
                (ns,batch_id,dataset,symbol,trade_date,source_at,received_at,available_at,provider,unit,
                 lot_multiplier,quality,payload_hash,payload)
                VALUES (%s,%s,'QUOTE',%s,%s,%s,%s,%s,'tickflow:shared','CNY_SHARES',1,'VALID',%s,%s::jsonb)""",
                         (self.ns, batch, sym, DAY, stamp(src), stamp(src + 1), stamp(src + 1),
                          "hash:" + batch, json.dumps(payload)))
        return fk

    def _requests(self, conn):
        rows = [
            # SAVED 行不带 ns，经帧 run_key 链路归属；FAILED 行 audit 携带 ns。
            (self.ns + ":frame", "tickflow:dual:QUOTE", "k1", "SAVED",
             dict(dataset="QUOTE", codes=[S1, S2], batch="b1", count=2)),
            (self.ns + ":frame", "tickflow:dual:QUOTE", "k2", "SAVED",
             dict(dataset="QUOTE", codes=[P], batch="b3", count=1)),
            (self.ns + ":r3", "tickflow:dual:DEPTH", "k3", "FAILED",
             dict(ns=self.ns, dataset="DEPTH", codes=[S1], error="ProbeError")),
            (self.ns + ":unattr", "tickflow:quotes", "k4", "SAVED", dict(batch="x", count=1)),
        ]
        for run_key, source, key, status, result in rows:
            conn.execute("""INSERT INTO collection_requests (run_key,source,request_key,status,result,started_at,finished_at)
                VALUES (%s,%s,%s,%s,%s::jsonb,%s,%s)""",
                         (run_key, source, key, status, json.dumps(result), stamp(-60), stamp(-58)))

    def test_request_log_injects_ns(self):
        log = RequestLog(self.ledger, self.ns + ":audit")
        result = log.call("tickflow:dual:QUOTE", {"codes": [S1]}, lambda: {"batch": "x", "count": 1},
                          limit=2, audit={"dataset": "QUOTE"})
        self.assertEqual(result, {"batch": "x", "count": 1})
        with self.ledger._connect() as conn:
            body = json.loads(conn.execute("""SELECT result FROM collection_requests
                WHERE run_key=%s AND source='tickflow:dual:QUOTE'""", (self.ns + ":audit",)).fetchone()[0])
        # SAVED 行保留操作结果原样（复用返回值不变）；归属经 run_key 链路。
        self.assertEqual(body, {"batch": "x", "count": 1})

        def boom():
            raise ProbeError("no data")
        with self.assertRaises(ProbeError):
            log.call("tickflow:dual:DEPTH", {"codes": [S2]}, boom, limit=2)
        with self.ledger._connect() as conn:
            body = json.loads(conn.execute("""SELECT result FROM collection_requests
                WHERE run_key=%s AND source='tickflow:dual:DEPTH'""", (self.ns + ":audit",)).fetchone()[0])
        self.assertEqual((body["ns"], body["error"]), (self.ns, "ProbeError"))

    def test_frame_diag_missing_only(self):
        collector = SharedPenetrationCollector(self.ledger, self.ns)
        now = T
        with self.ledger._connect() as conn, conn.transaction():
            for sym, src, quality in ((S1, -3, "VALID"), (S2, -11.5, "VALID"), (P, -3, "VALID")):
                conn.execute("""INSERT INTO stk_pen_observations
                    (ns,batch_id,dataset,symbol,trade_date,source_at,received_at,available_at,provider,unit,
                     lot_multiplier,quality,payload_hash,payload)
                    VALUES (%s,%s,'QUOTE',%s,%s,%s,%s,%s,'tickflow:shared','CNY_SHARES',1,%s,%s,'{}')""",
                             (self.ns, "fb:" + sym, sym, DAY, stamp(src), stamp(src + 1), stamp(src + 1),
                              quality, "h:" + sym))
        collector._fetch_quotes = lambda codes, day, **kw: ("fb-empty", [])
        batch = FrameBatch(collector, now, "report:1:1", now + timedelta(seconds=25), lambda: False,
                           clock=lambda: now)
        self._run_keys.append(batch.log.run_key)
        starts = {s: RANKED for s in (S1, S2, S3, P)}
        data = batch.fetch("QUOTE", {S1, S2, S3, P}, starts, {P})
        self.assertIn(S1, data)
        with self.ledger._connect() as conn, conn.transaction():
            batch.receipts(conn)
            diag = batch.diag(conn, now, {P})
        self.assertEqual(diag["diag_version"], "v1")
        quote = diag["datasets"]["QUOTE"]
        self.assertEqual((quote["required_count"], quote["usable_count"]), (4, 2))
        missing = quote["missing_symbols"]
        self.assertEqual(set(missing), {S2, S3})  # 仅记录缺失，体积受控
        self.assertEqual(missing[S2]["drop_code"], "OLDER_THAN_10S")
        self.assertEqual(missing[S2]["fetch_status"], "FETCHED_STALE")
        self.assertEqual(missing[S3]["drop_code"], "NEVER_SEEN")
        self.assertEqual(missing[S3]["fetch_status"], "FETCH_EMPTY")
        self.assertEqual(missing[S2]["role"], "STOCK")
        # 母基由实时流覆盖时跳过直采，fetch_status 如实标注。
        with patch("modules.strategy_hermes.stage2.dual_collect.uses_live_etf_feed", return_value=True):
            batch2 = FrameBatch(collector, now, "report:1:2", now + timedelta(seconds=25), lambda: False,
                                clock=lambda: now)
            self._run_keys.append(batch2.log.run_key)
            batch2.fetch("QUOTE", {S1, P}, {s: RANKED for s in (S1, P)}, {P})
            with self.ledger._connect() as conn, conn.transaction():
                batch2.receipts(conn)
                diag2 = batch2.diag(conn, now, {P})
        self.assertTrue(diag2["live_etf_feed_enabled"])
        self.assertEqual(diag2["datasets"]["QUOTE"]["missing_symbols"], {})

    def test_aggregation_baseline_and_snapshot(self):
        with self.ledger._connect() as conn, conn.transaction():
            fk = self._report_fixture(conn)
            self._requests(conn)
        data = mc.read(self.ledger, self.calendar, "trade_date=" + DAY)
        self.assertEqual(data["meta"]["selected_frame"]["key"], "report:%d:3" % fk)
        self.assertFalse(data["meta"]["diag_available"])
        layers = [l["count"] for l in data["funnel"]["layers"]]
        self.assertEqual(layers, [3, 3, 2, 0])
        self.assertEqual(data["funnel"]["source_status"], "FULL")
        ranking = {e["code"]: e for e in data["attribution"]["primary_counts"]}
        self.assertEqual(ranking["EVIDENCE_INCOMPLETE"]["count"], 1)
        self.assertEqual(ranking["EVIDENCE_INCOMPLETE"]["affected_stocks"], 1)
        self.assertEqual(ranking["EVIDENCE_INCOMPLETE"]["parent_etfs"], [P])
        self.assertEqual(ranking["STOCK_STALE"]["count"], 1)
        self.assertEqual(data["verdict"]["level"], "BAD")  # 存在失败回执
        self.assertEqual((data["verdict"]["issue_count"], data["verdict"]["pending_review_count"]), (1, 2))
        self.assertLessEqual(len(data["verdict"]["summary"]), 30)
        channel = data["nodes"][0]
        self.assertEqual((channel["numerator"], channel["denominator"]), (2, 3))
        self.assertEqual(channel["sub_flags"]["shared"], 0)
        logs = data["request_logs"]
        self.assertEqual((logs["saved"], logs["failed"], logs["unattributed_ns"]), (2, 1, 1))
        self.assertEqual(logs["days"], ["2026-12-25", "2026-12-26", "2026-12-28"])
        codes = [i["code"] for i in data["items"]["rows"]]
        self.assertIn(S1, codes)
        self.assertIn(S2, codes)
        s1 = next(i for i in data["items"]["rows"] if i["code"] == S1)
        self.assertEqual((s1["primary_diag"], s1["state"]), ("EVIDENCE_INCOMPLETE", "PENDING"))
        s2 = next(i for i in data["items"]["rows"] if i["code"] == S2)
        self.assertEqual(s2["primary_diag"], "STOCK_STALE")
        self.assertEqual(s2["skew"], 8.5)
        # 快照一致性：版本不符 → 409；一致 → 分页与导出复用同一筛选。
        version = data["meta"]["snapshot_version"]
        with self.assertRaises(mc.SnapshotChanged):
            mc.items(self.ledger, self.calendar, "trade_date=" + DAY + "&snapshot_version=mc-stale")
        page = mc.items(self.ledger, self.calendar,
                        "trade_date=" + DAY + "&snapshot_version=" + version + "&issue_code=STOCK_STALE")
        self.assertEqual([i["code"] for i in page["items"]["rows"]], [S2])
        download = mc.export(self.ledger, self.calendar,
                             "trade_date=" + DAY + "&snapshot_version=" + version + "&only_issues=false")
        self.assertEqual(download.mime, "text/csv")
        text = download.payload.decode("utf-8-sig")
        self.assertIn(S1, text)
        self.assertIn(S3, text)  # only_issues=false 包含业务剔除行
        self.assertIn(version, text)
        with self.assertRaises(mc.SnapshotChanged):
            mc.export(self.ledger, self.calendar, "trade_date=" + DAY + "&snapshot_version=mc-stale")

    def test_diag_frame_confirms_parent_issue(self):
        with self.ledger._connect() as conn, conn.transaction():
            self._report_fixture(conn, with_diag=True)
        data = mc.read(self.ledger, self.calendar, "trade_date=" + DAY)
        self.assertTrue(data["meta"]["diag_available"])
        ranking = {e["code"]: e for e in data["attribution"]["primary_counts"]}
        self.assertIn("PARENT_ISSUE", ranking)
        self.assertEqual(ranking["PARENT_ISSUE"]["affected_stocks"], 1)
        self.assertEqual(ranking["PARENT_ISSUE"]["parent_etfs"], [P])
        s2 = next(i for i in data["items"]["rows"] if i["code"] == S2)
        self.assertEqual(s2["primary_diag"], "STOCK_STALE")
        self.assertEqual(s2["reuse"], "直采")

    def test_empty_day_and_zero_denominator(self):
        data = mc.read(self.ledger, self.calendar, "trade_date=2026-12-27")
        self.assertEqual(data["meta"]["empty"], "NO_SAMPLES")
        self.assertEqual(data["verdict"]["level"], "IDLE")
        self.assertEqual(data["verdict"]["summary"], "所选日期暂无采集或报告样本")
        self.assertEqual(data["nodes"][0]["state"], "IDLE")  # 零分母：暂无请求，不显示 0%
        self.assertEqual(data["items"]["rows"], [])
        # 不静默回退日期
        self.assertEqual(data["meta"]["trade_date"], "2026-12-27")
