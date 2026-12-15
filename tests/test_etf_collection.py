"""The workspace collection page: coverage states, scheduled-run health and the operator history backfill."""
from dataclasses import replace
from datetime import date, datetime, timedelta
from io import BytesIO
import json
import os
from pathlib import Path
import unittest
from unittest.mock import patch
from uuid import uuid4

from modules.strategy_hermes import etf_collection as collection


def weekdays(first, count):
    days, day = [], first
    while len(days) < count:
        if day.weekday() < 5:
            days.append(day.isoformat())
        day += timedelta(days=1)
    return days


DAYS = weekdays(date(2041, 3, 4), 27)            # DAYS[25] is "today" in most cases
TODAY = DAYS[25]
WINDOW = [date.fromisoformat(day) for day in DAYS[5:25]]


def at(day, clock):
    return datetime.fromisoformat(f"{day}T{clock}:00+08:00")


def bars(code, days, collected):
    return [dict(code=code, trade_date=day, close_cny="1.000", high_cny="1.010", low_cny="0.990",
                 pre_close_cny="1.000", amount_cny="1000", available_at=collected.isoformat(), batch="b")
            for day in days]


def history(rows, *, product=None, due=True, receipt=None, window=WINDOW, now=None):
    return collection.product_history("588801.SH", product or {}, rows, window, due, DAYS[5:25], DAYS[:25],
                                      now or at(TODAY, "09:40"), receipt)


class Window(unittest.TestCase):
    def test_newest_session_is_due_only_after_the_next_trading_days_morning_run(self):
        calendar = DAYS[:26]
        for clock, last, due in (("05:30", DAYS[24], False), ("05:45", DAYS[24], True), ("09:40", DAYS[24], True),
                                 ("15:34", DAYS[24], True), ("15:35", TODAY, False), ("23:00", TODAY, False)):
            window, state = collection.collection_window(calendar, at(TODAY, clock))
            self.assertEqual((len(window), window[-1].isoformat(), state), (20, last, due), clock)
        # A day outside the calendar (a weekend): the last session waits for the next trading morning.
        after = (date.fromisoformat(TODAY) + timedelta(days=1)).isoformat()
        window, due = collection.collection_window(calendar, at(after, "12:00"))
        self.assertEqual((window[-1].isoformat(), due), (TODAY, False))
        window, due = collection.collection_window(DAYS, at(DAYS[26], "06:00"))
        self.assertEqual((window[-1].isoformat(), due), (TODAY, True))
        self.assertEqual(collection.collection_window([], at(TODAY, "09:40")), ([], False))


class ProductStates(unittest.TestCase):
    def test_complete_window_gives_measured_atr_and_a_ready_trend(self):
        row = history(bars("588801.SH", DAYS[5:25], at(DAYS[24], "17:00")))
        self.assertEqual((row["state"], row["days"], row["expected"], row["missing"]), ("READY", 20, 20, []))
        self.assertEqual((row["atr20"], row["atr_as_of"], row["atr_lag"], row["trend"]),
                         ("0.020000", DAYS[24], 0, "READY"))
        self.assertEqual((row["latest"], row["pending_last"]), (DAYS[24], False))

    def test_stale_rows_are_a_gap_and_a_missing_previous_session_can_use_the_pre_close(self):
        stale = history(bars("588801.SH", DAYS[5:23], at(DAYS[22], "17:00")))
        self.assertEqual((stale["state"], stale["missing"], stale["atr20"], stale["trend"]),
                         ("GAP", DAYS[23:25], None, "UNKNOWN"))
        late = history(bars("588801.SH", DAYS[5:24], at(DAYS[23], "17:00")))
        self.assertEqual((late["state"], late["missing_count"], late["trend"]), ("GAP", 1, "PRE_CLOSE"))
        # Before the morning run the same rows are complete: the newest session is pending.
        waiting = history(bars("588801.SH", DAYS[5:24], at(DAYS[23], "17:00")), due=False)
        self.assertEqual((waiting["state"], waiting["missing"], waiting["pending_last"]), ("READY", [], True))

    def test_a_fresh_batch_without_some_sessions_is_a_source_limit(self):
        days = [day for day in DAYS[5:25] if day != DAYS[10]]
        row = history(bars("588801.SH", days, at(DAYS[24], "17:00")))
        self.assertEqual((row["state"], row["missing"], row["days"]), ("SHORT", [DAYS[10]], 19))

    def test_listing_inside_the_window_and_products_never_stored(self):
        listed = dict(list_date=DAYS[20].replace("-", ""))
        new = history(bars("588801.SH", DAYS[21:25], at(DAYS[24], "17:00")), product=listed)
        self.assertEqual((new["state"], new["days"], new["expected"], new["list_date"]), ("NEW_LISTING", 4, 4, DAYS[20]))
        behind = history(bars("588801.SH", DAYS[21:23], at(DAYS[22], "17:00")), product=listed)
        self.assertEqual(behind["state"], "GAP")
        self.assertEqual(history([])["state"], "NO_DATA")
        empty = history([], receipt=dict(status="EMPTY", mode="eod_history", at="x", error=None))
        self.assertEqual((empty["state"], empty["receipt"], empty["receipt_mode"]), ("SOURCE_EMPTY", "EMPTY", "eod_history"))

    def test_rows_of_other_products_or_not_yet_available_do_not_count(self):
        rows = bars("588801.SH", DAYS[5:24], at(DAYS[23], "17:00")) + bars("588801.SH", DAYS[24:25], at(TODAY, "11:00")) \
            + bars("588802.SH", DAYS[24:25], at(DAYS[24], "17:00"))
        self.assertEqual(history(rows)["days"], 19)


def job(mode, day, status, **extra):
    return dict(dict(job_id="lr-backfill-" + mode, mode=mode, scheduled_date=day, status=status, operator=False,
                     attention=False, issues=[], notes=["ETF历史统计：日线就绪3只"], finished_at=f"{day}T05:02:00+08:00"),
                **extra)


class Schedule(unittest.TestCase):
    def test_runs_that_did_not_happen_are_missed_once_their_window_closed(self):
        jobs = [job("eod_history", TODAY, "SUCCEEDED"),
                job("operator_history", TODAY, "SUCCEEDED", operator=True),
                job("retry", DAYS[24], "PARTIAL", attention=True, issues=["ETF历史统计：日线就绪1只，待补2只"])]
        states = lambda clock: [cell["state"] for cell in collection._schedule(jobs, DAYS[:26], at(TODAY, clock))[0]["cells"]]
        self.assertEqual(states("09:40"), ["SUCCEEDED", "UPCOMING", "UPCOMING"])
        self.assertEqual(states("10:16"), ["SUCCEEDED", "DUE", "UPCOMING"])
        self.assertEqual(states("10:18"), ["SUCCEEDED", "MISSED", "UPCOMING"])
        rows = collection._schedule(jobs, DAYS[:26], at(TODAY, "10:18"))
        self.assertEqual([row["day"] for row in rows], DAYS[25:20:-1])
        self.assertEqual((rows[0]["operator_runs"], rows[1]["operator_runs"]), (1, 0))
        self.assertEqual([(cell["state"], cell["attention"]) for cell in rows[1]["cells"]],
                         [("MISSED", True), ("MISSED", True), ("PARTIAL", True)])
        today = collection._maintenance_dataset(rows, jobs)
        self.assertEqual((today["status"], today["complete"], today["total"]), ("BAD", 1, 2))
        self.assertEqual(today["details"], ["10:00 主维护没有执行"])
        self.assertIn("手动补采 1 次", today["summary"])
        flagged = collection._maintenance_dataset(rows[1:], jobs)
        self.assertEqual(flagged["status"], "BAD")
        self.assertIn("14:15 缺项复核：ETF历史统计：日线就绪1只，待补2只", flagged["details"])
        quiet = collection._maintenance_dataset(collection._schedule(jobs, DAYS[:26], at(TODAY, "09:40")), jobs)
        self.assertEqual((quiet["status"], quiet["total"]), ("OK", 1))

    def test_job_items_split_into_notes_and_issues(self):
        result = dict(progress=dict(phase="COMPLETE"), items=[
            dict(dataset="reference", status="CURRENT", message="基础资料未到期，复用已存资料"),
            dict(dataset="mapping", label="板块与ETF资料", status="PARTIAL", message="资料更新24项；本轮名额外13个板块待后续维护"),
            dict(dataset="etf_history", label="ETF历史统计", status="PARTIAL", message="日线就绪1只，待补2只",
                 details=dict(products=3, states=dict(READY=1, UNAVAILABLE=2))),
            dict(dataset="maintenance", status="PARTIAL", message="MAINTENANCE_WINDOW_ENDED")])
        body = dict(mode="market", scheduled_date=TODAY, business_date=DAYS[24])
        stamp = at(TODAY, "10:00")
        row = collection._job(("lr-backfill-1", "PARTIAL", json.dumps(body), 120, 84, None, stamp, stamp,
                               stamp + timedelta(seconds=151), 151.4, json.dumps(result), 3))
        self.assertEqual((row["mode_label"], row["operator"], row["elapsed_seconds"], row["planned"]), ("10:00", False, 151, 3))
        self.assertEqual(len(row["notes"]), 2)
        self.assertEqual(row["issues"], ["ETF历史统计：日线就绪1只，待补2只", "maintenance：维护窗口结束，未完成的部分留给下一个窗口"])
        self.assertTrue(row["attention"])
        self.assertEqual(row["history"]["states"], dict(READY=1, UNAVAILABLE=2))
        failed = collection._job(("lr-backfill-2", "FAILED", json.dumps(dict(mode="operator_history")), 96, 0,
                                  "WORKER_LEASE_EXPIRED", stamp, stamp, stamp, 0, None, 0))
        self.assertEqual((failed["mode_label"], failed["operator"], failed["issues"], failed["attention"]),
                         ("手动补采", True, ["worker 中断，任务租约过期"], True))


def etf(code, state, scope, **extra):
    return dict(dict(code=code, name="名称" + code[:6], state=state, scope=scope, latest=DAYS[24], collected_at=None,
                     atr20="0.02", trend="READY"), **extra)


class Datasets(unittest.TestCase):
    def test_history_status_follows_where_the_faults_are(self):
        fine = [etf("588801.SH", "READY", "ENTRY"), etf("588802.SH", "NEW_LISTING", "ENTRY"),
                etf("588803.SH", "SOURCE_EMPTY", "ADMITTED", latest=None), etf("588804.SH", "SHORT", "HELD")]
        ok = collection._history_dataset(fine, WINDOW, True)
        self.assertEqual((ok["status"], ok["complete"], ok["total"], ok["latest"]), ("OK", 1, 4, DAYS[24]))
        self.assertIn("来源无数据 1 只", ok["summary"])
        warn = collection._history_dataset(fine + [etf("588805.SH", "NO_DATA", "ADMITTED", latest=None)], WINDOW, True)
        self.assertEqual(warn["status"], "WARN")
        self.assertEqual(collection._history_dataset(fine + [etf("588806.SH", "GAP", "CATALOG")], WINDOW, True)["status"], "OK")
        bad = collection._history_dataset(fine + [etf("588807.SH", "GAP", "PENDING")], WINDOW, True)
        self.assertEqual(bad["status"], "BAD")
        self.assertIn("588807.SH", bad["details"][0])
        behind = [etf("588801.SH", "GAP", "CATALOG", latest=DAYS[23])]
        self.assertEqual(collection._history_dataset(behind, WINDOW, True)["status"], "BAD")       # nobody has the due session
        waiting = collection._history_dataset([etf("588801.SH", "READY", "ENTRY", latest=DAYS[23])], WINDOW, False)
        self.assertEqual(waiting["status"], "OK")
        self.assertIn("05:00", waiting["details"][0])
        self.assertEqual(collection._history_dataset(fine, WINDOW[:12], True)["status"], "BAD")    # calendar too short

    def test_readings_follow_the_share_of_measured_atr_in_the_pool(self):
        pool = [etf(f"5888{i:02d}.SH", "READY", "ENTRY") for i in range(10)]
        self.assertEqual(collection._readings_dataset(pool + [etf("588899.SH", "GAP", "CATALOG", atr20=None)])["status"], "OK")
        pool[0]["atr20"] = pool[1]["atr20"] = None
        pool[1]["trend"] = "PRE_CLOSE"
        warn = collection._readings_dataset(pool)
        self.assertEqual((warn["status"], warn["complete"], warn["total"]), ("WARN", 8, 10))
        self.assertIn("588800.SH", warn["details"][0])
        for row in pool[2:7]:
            row["atr20"] = None
        self.assertEqual(collection._readings_dataset(pool)["status"], "BAD")
        self.assertEqual(collection._readings_dataset([etf("588801.SH", "READY", "CATALOG")])["status"], "UNKNOWN")

    def test_minute_samples_are_measured_against_the_minutes_due(self):
        self.assertEqual(collection._minutes_expected(), 248)
        now = at(TODAY, "09:40")
        stamp = at(TODAY, "09:39")
        state = dict(minutes={"018": (15, stamp), "041": (15, stamp)}, risk=dict(trade_date=TODAY, state="NORMAL"))
        live = collection._risk_dataset(state, TODAY, TODAY, now)
        self.assertEqual((live["status"], live["complete"], live["total"]), ("OK", 15, 15))
        self.assertIn("红灯状态 正常", live["summary"])
        state["minutes"]["041"] = (10, stamp)
        self.assertEqual(collection._risk_dataset(state, TODAY, TODAY, now)["status"], "BAD")
        state["minutes"] = {"018": (15, at(TODAY, "09:35")), "041": (15, at(TODAY, "09:35"))}
        stale = collection._risk_dataset(state, TODAY, TODAY, now)
        self.assertEqual((stale["status"], stale["details"]), ("BAD", ["交易时段内超过 3 分钟没有新样本"]))
        # A finished day counts all 248 minutes; lunch is not a collection period.
        state["minutes"] = {"018": (240, at(DAYS[24], "15:00")), "041": (236, at(DAYS[24], "15:00"))}
        done = collection._risk_dataset(dict(state, risk=None), DAYS[24], TODAY, at(TODAY, "08:00"))
        self.assertEqual((done["status"], done["total"]), ("OK", 248))
        noon = dict(minutes={"018": (126, at(TODAY, "11:30")), "041": (126, at(TODAY, "11:30"))}, risk=None)
        self.assertEqual(collection._risk_dataset(noon, TODAY, TODAY, at(TODAY, "12:20"))["status"], "OK")
        self.assertEqual(collection._risk_dataset(dict(minutes={}, risk=None), None, TODAY, now)["status"], "UNKNOWN")

    def test_calendar_and_reference_rows(self):
        self.assertEqual(collection._calendar_dataset(DAYS[:26], TODAY)["status"], "BAD")
        near = collection._calendar_dataset(DAYS, TODAY)
        self.assertEqual((near["status"], near["latest"]), ("WARN", DAYS[26]))
        far = DAYS + [(date.fromisoformat(TODAY) + timedelta(days=40)).isoformat()]
        self.assertEqual(collection._calendar_dataset(far, TODAY)["status"], "OK")
        now = at(TODAY, "09:40")
        mapping = dict(sectors={"a": dict(sector_name="甲", members=["601001.SH"], reported_count=1, unresolved_count=0,
                                          source_batches=["b"], as_of_date=DAYS[20]),
                                "b": dict(sector_name="乙", members=[], as_of_date=DAYS[20])},
                       member_maintenance=dict(pending=["b"], pending_overflow_count=0),
                       weights={"I1": dict(complete=True, as_of_date=DAYS[3], rows=[]),
                                "I2": dict(complete=False, as_of_date=DAYS[2], rows=[])},
                       reference_maintenance=dict(pending={"weights:I2": dict(attempts=5), "weights:I1": dict(attempts=9),
                                                           "weights:I3": dict(attempts=1)},
                                                  checks={"catalog:L": dict(target=DAYS[23], checked_at=at(DAYS[24], "10:00").isoformat())}),
                       products={"588801.SH": dict(index_code="I1", stats=dict(aum_verified=True, aum_as_of=DAYS[24])),
                                 "588802.SH": dict(index_code="I2", stats=dict(aum_verified=True, aum_as_of=DAYS[20]))})
        members = collection._members_dataset(mapping, now)
        self.assertEqual((members["status"], members["complete"], members["total"]), ("WARN", 1, 2))
        self.assertIn("乙", members["details"][0])
        weights = collection._weights_dataset(mapping, now)
        self.assertEqual((weights["status"], weights["complete"], weights["latest"]), ("WARN", 1, DAYS[3]))
        self.assertEqual(weights["details"], ["达到自动重试上限的指数：I2"])
        catalog, aum = collection._catalog_datasets(mapping, DAYS[:25], now)
        self.assertEqual((catalog["status"], catalog["total"], catalog["latest"]), ("OK", 2, DAYS[23]))
        self.assertEqual((aum["status"], aum["latest"], aum["complete"]), ("OK", DAYS[24], 1))
        for product in mapping["products"].values():
            product["stats"]["aum_as_of"] = DAYS[22]
        self.assertEqual(collection._catalog_datasets(mapping, DAYS[:25], now)[1]["status"], "WARN")
        mapping["reference_maintenance"]["checks"] = {}
        self.assertEqual(collection._catalog_datasets(mapping, DAYS[:25], now)[0]["status"], "WARN")


def call(app, method, path_with_query, headers=None, body=None):
    path, _, query = path_with_query.partition("?")
    raw = json.dumps(body).encode() if body is not None else b""
    env = {"REQUEST_METHOD": method, "PATH_INFO": path, "QUERY_STRING": query, "wsgi.input": BytesIO(raw),
           "CONTENT_LENGTH": str(len(raw)), "CONTENT_TYPE": "application/json", **(headers or {})}
    seen = {}
    data = b"".join(app(env, lambda status, _headers: seen.update(status=int(status.split()[0]))))
    return seen["status"], data


READY, GAP, SHORT, NEW, EMPTY, NEVER, BOND, FULL = (f"5888{i:02d}.SH" for i in range(1, 9))


@unittest.skipUnless(os.environ.get("STAGE2_TEST_ENV_FILE"), "requires isolated PostgreSQL")
class CollectionPage(unittest.TestCase):
    def setUp(self):
        from modules.strategy_hermes.stage2.postgres import PostgresLedger
        from modules.strategy_hermes.stage2.settings import Settings
        settings = Settings.read(Path(os.environ["STAGE2_TEST_ENV_FILE"]))
        self.marker = uuid4().hex
        self.ns = settings.redis_prefix + "etf-collection:" + self.marker
        self.ledger = PostgresLedger(replace(settings, env="test", namespace=self.ns), "FROZEN")
        self.ledger.migrate()
        self.addCleanup(self.clean)
        self.token = "test-etf-collection-token-0123456789abcdef"

    def clean(self):
        with self.ledger._connect() as conn, conn.transaction():
            conn.execute("DELETE FROM left_right_backfill_requests WHERE ns=%s", (self.ns,))
            conn.execute("DELETE FROM left_right_backfill_jobs WHERE ns=%s", (self.ns,))
            conn.execute("DELETE FROM maintained_mappings WHERE ns=%s", (self.ns,))
            conn.execute("DELETE FROM snapshot_state WHERE ns=%s", (self.ns,))
            conn.execute("DELETE FROM supplier_market_batches WHERE scope->>'fixture'=%s", (self.marker,))

    def publish(self, since=DAYS[0]):
        from modules.strategy_hermes.stage2.maintenance_store import publish_mapping
        stamp = at(since, "09:00").isoformat()

        def product(name, index, **extra):
            return dict(name=name, index_code=index, list_status="L", source_classification="纯境内", trade_unit=100,
                        catalog_available_at=stamp, **extra,
                        rule=dict(verified=True, verified_at=stamp, available_at=stamp, effective_at=stamp,
                                  index_code=index, scope="domestic_passive_sector", settlement_cycle="T+1",
                                  price_limit_ratio="0.1", review_required=False))
        mapping = dict(
            schema_version="stock-v4-etf-mapping-v1", version="collection-" + self.marker,
            sectors={"kaipanla:900001": dict(sector_name="测试板块", members=["601001.SH", "601002.SH"], reported_count=2,
                                             unresolved_count=0, source_batches=["b"], as_of_date=since, available_at=stamp)},
            weights={"IDX1.CSI": dict(as_of_date=since, complete=True, rows=[dict(code="601001.SH", weight="1")])},
            products={READY: product("齐全ETF", "IDX1.CSI"), GAP: product("落后ETF", "IDX1.CSI"),
                      SHORT: product("停牌ETF", "IDX1.CSI"), NEW: product("新上市ETF", "IDX1.CSI", list_date=DAYS[20].replace("-", "")),
                      EMPTY: product("无源ETF", "IDX1.CSI"), NEVER: product("未采ETF", "IDX1.CSI"),
                      FULL: product("整窗ETF", "IDX1.CSI"),
                      BOND: dict(name="国债ETF", index_code="000012.SH", list_status="L",
                                 rule=dict(verified=False, reason="NAME_EXCLUDED:债"))},
            reference_maintenance=dict(pending={}, checks={"catalog:L": dict(target=DAYS[23], checked_at=at(DAYS[24], "10:00").isoformat())}),
            member_maintenance=dict(pending=[], pending_overflow_count=0, last_attempted_at=at(DAYS[24], "14:15").isoformat()))
        publish_mapping(self.ledger, mapping, dict(status="READY"), at=at(since, "09:30"))

    def store(self, code, days, collected, *, factors=False):
        from modules.strategy_hermes.stage2.etf_statistics import ADJUSTMENT, DAILY, PROVIDER
        from modules.strategy_hermes.stage2.market_bootstrap import save
        rows = [{key: value for key, value in row.items() if key not in ("available_at", "batch")}
                for row in bars(code, days, collected)]
        save(self.ledger, PROVIDER, DAILY, dict(ts_code=code, fixture=self.marker), dict(rows=rows), len(rows), None, collected)
        if factors:
            rows = [dict(code=code, trade_date=day, adj_factor="1") for day in days]
            save(self.ledger, PROVIDER, ADJUSTMENT, dict(ts_code=code, fixture=self.marker), dict(rows=rows), len(rows),
                 None, collected)

    def minutes(self, day, clocks):
        from modules.strategy_hermes.stage2.market_bootstrap import save
        for clock in clocks:
            for endpoint, purpose in (("018", "intraday-breadth"), ("041", "intraday-boards")):
                save(self.ledger, "kaipanla", endpoint, dict(purpose=purpose, trade_date=day, minute=clock, fixture=self.marker),
                     dict(fixture=self.marker, minute=clock), 1, None, at(day, clock) + timedelta(seconds=5))

    def job(self, mode, day, clock, status, *, items=(), plan=None, used=16, budget=96):
        from modules.strategy_hermes.ledger import encode
        job_id = "lr-backfill-" + uuid4().hex
        created = at(day, clock)
        body = dict(request_id="fixture-" + job_id[-12:], task="etf_maintenance", mode=mode, business_date=DAYS[DAYS.index(day) - 1],
                    scheduled_date=day, version="etf-maintenance-v2")
        result = dict(items=list(items), progress=dict(phase="COMPLETE"), hermes="CONTINUES", feedback="x" * 50)
        if plan is not None:
            result["history_plan"] = plan
        with self.ledger._connect() as conn:
            conn.execute("""INSERT INTO left_right_backfill_jobs(ns,job_id,request_id,payload_hash,body,status,request_budget,
                    requests_used,result,created_at,started_at,finished_at,elapsed_seconds)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                (self.ns, job_id, body["request_id"], "hash", encode(body), status, budget, used, encode(result),
                 created, created, created + timedelta(seconds=130), 130))
        return job_id

    def read(self, now, *, held=(), tiers=None):
        overview = dict(kpis=dict(products=dict(entry_ready=sum(tier == "ENTRY_READY" for tier in tiers.values()),
                                                static_ready=len(tiers), missing_strategy_weights=0)),
                        tables=dict(whitelist=[dict(code=code, tier=tier, turnover_days=4) for code, tier in tiers.items()]),
                        meta=dict(turnover_window_days=DAYS[20:25]))
        for item in (patch.object(collection, "_open_days", return_value=list(DAYS)),
                     patch.object(collection, "account_products", return_value=(set(held), set())),
                     patch("modules.strategy_hermes.etf_mapping_overview.read_overview", return_value=overview)):
            item.start()
            self.addCleanup(item.stop)
        return collection.read_overview(self.ledger, DAYS, now=now)

    def test_overview_shows_what_is_stored_and_what_a_round_reads(self):
        self.publish()
        fresh = at(DAYS[24], "17:00")
        self.store(READY, DAYS[5:25], fresh)
        self.store(GAP, DAYS[5:23], at(DAYS[22], "17:00"))
        self.store(SHORT, [day for day in DAYS[5:25] if day != DAYS[12]], fresh)
        self.store(NEW, DAYS[21:25], fresh)
        self.store(FULL, DAYS[:25], fresh, factors=True)          # the whole 25-session window on both endpoints
        plan = {READY: dict(status="READY", rows=25, rank=1), EMPTY: dict(status="EMPTY", rows=0, rank=2),
                NEVER: dict(status="PENDING", rank=3)}
        eod = self.job("eod_history", TODAY, "05:00", "SUCCEEDED", plan=plan, items=[
            dict(dataset="etf_history", label="ETF历史统计", status="READY", message="日线就绪1只，来源无数据1只",
                 details=dict(products=2, states=dict(READY=1, EMPTY=1)))])
        self.minutes(TODAY, [f"09:{minute}" for minute in range(25, 40)])
        with self.ledger._connect() as conn:
            conn.execute("INSERT INTO snapshot_state VALUES (%s,'intraday-risk',%s,0,%s)",
                         (self.ns, at(TODAY, "09:39"), json.dumps(dict(trade_date=TODAY, state="NORMAL", stale_reasons=[]))))
        tiers = {READY: "ENTRY_READY", GAP: "ENTRY_READY", SHORT: "ADMITTED_WITH_WEIGHTS", NEW: "STATIC_LOW_TURNOVER",
                 EMPTY: "ADMITTED_NO_WEIGHTS", NEVER: "ADMITTED_NO_WEIGHTS", BOND: "REJECTED", FULL: "ADMITTED_WITH_WEIGHTS"}
        data = self.read(at(TODAY, "09:40"), held=[SHORT], tiers=tiers)

        self.assertEqual(data["meta"]["window"], dict(first=DAYS[5], last=DAYS[24], sessions=20, due=True))
        self.assertTrue(data["meta"]["trading_day"])
        rows = {row["code"]: row for row in data["etfs"]}
        self.assertEqual({code: row["state"] for code, row in rows.items()},
                         {READY: "READY", GAP: "GAP", SHORT: "SHORT", NEW: "NEW_LISTING", EMPTY: "SOURCE_EMPTY",
                          NEVER: "NO_DATA", BOND: "NO_DATA", FULL: "READY"})
        self.assertEqual({code: row["scope"] for code, row in rows.items()},
                         {READY: "ENTRY", GAP: "ENTRY", SHORT: "HELD", NEW: "ADMITTED", EMPTY: "ADMITTED",
                          NEVER: "ADMITTED", BOND: "CATALOG", FULL: "ADMITTED"})
        self.assertEqual([row["code"] for row in data["etfs"]][:3], [GAP, NEVER, BOND])       # faults first, by scope
        self.assertEqual((rows[READY]["atr20"], rows[READY]["trend"], rows[READY]["name"]), ("0.020000", "READY", "齐全ETF"))
        self.assertEqual((rows[READY]["collected_at"], rows[READY]["receipt"]), (fresh.isoformat(), "READY"))
        self.assertEqual((rows[EMPTY]["receipt"], rows[EMPTY]["receipt_mode"], rows[NEVER].get("receipt")), ("EMPTY", "eod_history", None))
        # ATR20 is measured where an entry can happen; empty fields are left out of the rows.
        self.assertEqual((rows[FULL]["days"], rows[FULL].get("atr20"), rows[FULL]["trend"]), (20, None, "READY"))
        self.assertEqual(sorted(rows[NEVER]), ["code", "days", "expected", "missing", "missing_count", "name", "scope", "state", "trend"])

        sets = {item["key"]: item for item in data["datasets"]}
        self.assertEqual(list(sets), ["etf_daily", "readings", "entry_pool", "members", "weights", "catalog", "aum",
                                      "intraday", "maintenance", "calendar"])
        self.assertEqual((sets["etf_daily"]["status"], sets["etf_daily"]["complete"], sets["etf_daily"]["total"]), ("BAD", 2, 8))
        self.assertIn(GAP, sets["etf_daily"]["details"][0])
        self.assertIn(NEVER, sets["etf_daily"]["details"][1])
        # The held product is suspended inside the window and the stale one has no usable window: one of three is measured.
        self.assertEqual((sets["readings"]["status"], sets["readings"]["complete"], sets["readings"]["total"]), ("BAD", 1, 3))
        self.assertEqual((sets["entry_pool"]["status"], sets["entry_pool"]["complete"]), ("OK", 2))
        self.assertEqual((sets["members"]["status"], sets["weights"]["status"], sets["catalog"]["status"]), ("OK", "OK", "OK"))
        self.assertEqual((sets["catalog"]["complete"], sets["catalog"]["total"]), (7, 8))
        self.assertEqual((sets["intraday"]["status"], sets["intraday"]["complete"], sets["intraday"]["total"]), ("OK", 15, 15))
        self.assertEqual((sets["maintenance"]["status"], sets["maintenance"]["total"]), ("OK", 1))
        self.assertEqual((data["verdict"]["state"], data["verdict"]["bad"]), ("BAD", 2))
        self.assertEqual(data["verdict"]["issues"][0]["key"], "etf_daily")

        self.assertEqual([cell["state"] for cell in data["schedule"][0]["cells"]], ["SUCCEEDED", "UPCOMING", "UPCOMING"])
        self.assertEqual((data["jobs"][0]["job_id"], data["jobs"][0]["planned"], data["jobs"][0]["history"]["states"]),
                         (eod, 3, dict(READY=1, EMPTY=1)))
        self.assertNotIn("feedback", json.dumps(data["jobs"]))
        # Only one product has the 25-session window on both endpoints; the page counts from the rows it read
        # and agrees with the maintenance job's own read.
        self.assertEqual(data["backfill"], dict(allowed=True, reason=None, targets=7, batches=1, requests=2,
                                                 used_today=0, daily_limit=6, active=None))
        from modules.strategy_hermes.stage2 import etf_statistics as stats
        from modules.strategy_hermes.stage2.maintenance_store import live_mapping
        now, mapping = at(TODAY, "09:40"), live_mapping(self.ledger, Path("unused"), at(TODAY, "09:40"))
        direct = stats.select_targets(self.ledger, mapping, DAYS, now)
        self.assertEqual(sorted(direct), sorted(set(rows) - {FULL}))
        self.assertEqual(stats.select_targets(self.ledger, mapping, DAYS, now, stored=stats.stored_rows(self.ledger, sorted(rows), now)), direct)

    def test_morning_run_that_stored_nothing_and_missed_windows_are_reported(self):
        self.publish()
        self.store(READY, DAYS[5:24], at(DAYS[23], "17:00"))
        data = self.read(at(TODAY, "10:30"), tiers={READY: "ENTRY_READY"})
        sets = {item["key"]: item for item in data["datasets"]}
        self.assertEqual(sets["etf_daily"]["status"], "BAD")
        self.assertIn(f"{DAYS[24]} 的日线一只都没有入库", sets["etf_daily"]["details"][0])
        self.assertEqual((sets["maintenance"]["status"], sets["maintenance"]["details"]),
                         ("BAD", ["05:00 日线补采没有执行", "10:00 主维护没有执行"]))
        self.assertEqual(sets["intraday"]["status"], "BAD")                      # a trading morning without one sample
        self.assertEqual({row["code"]: row["trend"] for row in data["etfs"]}[READY], "PRE_CLOSE")
        # After the close the window moves on to today and waits for the next morning.
        evening = collection.read_overview(self.ledger, DAYS, now=at(TODAY, "16:00"))
        self.assertEqual(evening["meta"]["window"], dict(first=DAYS[6], last=TODAY, sessions=20, due=False))
        self.assertTrue({row["code"]: row for row in evening["etfs"]}[READY]["pending_last"])

    def test_backfill_is_queued_once_and_refused_when_a_scheduled_run_covers_it(self):
        from modules.strategy_hermes.etf_maintenance import BackfillRefused
        self.publish()

        def refusal(*args, **extra):
            with self.assertRaises(BackfillRefused) as caught:
                submit(*args, **extra)
            return caught.exception.code

        with patch.object(collection, "_open_days", return_value=list(DAYS)):
            submit = lambda request, clock, day=TODAY, **extra: collection.submit_backfill(
                self.ledger, DAYS, dict(request_id=request), now=at(day, clock), **extra)
            for body in ({}, dict(request_id="a", mode="market"), ["a"]):
                with self.assertRaises(ValueError):
                    collection.submit_backfill(self.ledger, DAYS, body, now=at(TODAY, "16:00"))
            with self.assertRaises(ValueError):
                submit("bad id", "16:00")
            for clock in ("05:10", "10:05", "14:20"):
                self.assertEqual(refusal("in-window", clock), "MAINTENANCE_WINDOW")
            self.assertEqual(refusal("paused", "16:00", paused=lambda: True), "RELEASE_PAUSED")

            first = submit("req-1", "16:00")
            self.assertEqual((first["state"], first["mode"], first["request_budget"], first["business_date"]),
                             ("QUEUED", "operator_history", 96, TODAY))
            self.assertEqual(submit("req-1", "16:01")["run_id"], first["run_id"])        # the same request is its job
            self.assertEqual(refusal("req-2", "16:02"), "MAINTENANCE_ACTIVE")
            with self.ledger._connect() as conn:
                body, = conn.execute("SELECT body FROM left_right_backfill_jobs WHERE ns=%s", (self.ns,)).fetchone()
            body = json.loads(body)
            self.assertRegex(body["attempt_name"], r"^web-[0-9a-f]{16}$")
            self.assertEqual((body["task"], body["scheduled_date"]), ("etf_maintenance", TODAY))
            gate = collection.read_overview(self.ledger, DAYS, now=at(TODAY, "16:03"))["backfill"]
            self.assertEqual((gate["allowed"], gate["reason"], gate["used_today"], gate["active"]["job_id"]),
                             (False, "MAINTENANCE_ACTIVE", 1, first["run_id"]))

            with self.ledger._connect() as conn:
                conn.execute("UPDATE left_right_backfill_jobs SET status='SUCCEEDED',finished_at=clock_timestamp() WHERE ns=%s", (self.ns,))
            for index in range(5):
                self.job("operator_history", TODAY, f"16:{10 + index}", "SUCCEEDED")
            self.assertEqual(refusal("req-7", "17:00"), "BACKFILL_DAILY_LIMIT")
            # A weekend has no scheduled run to wait for, and the limit counts one day.
            weekend = date.fromisoformat(DAYS[26])
            while weekend.weekday() != 5:
                weekend += timedelta(days=1)
            other = submit("req-8", "10:05", weekend.isoformat())
            self.assertEqual((other["state"], other["business_date"]), ("QUEUED", DAYS[26]))

    def test_routes_authorise_and_translate_refusals(self):
        from modules.strategy_hermes.etf_maintenance import BackfillRefused
        from modules.strategy_hermes.left_right_backfill import QueueFull
        from modules.strategy_hermes.workspace_web import API, application
        self.publish("2025-01-06")                # available at the real clock the routes read
        app = application(self.ledger, self.token, calendar=DAYS)
        headers = {"HTTP_AUTHORIZATION": "Bearer " + self.token}
        self.assertEqual(call(app, "GET", API + "/etf-collection")[0], 401)
        self.assertEqual(call(app, "POST", API + "/etf-collection/backfill", body=dict(request_id="a"))[0], 401)
        self.assertEqual(call(app, "GET", API + "/etf-collection?x=1", headers)[0], 400)
        self.assertEqual(call(app, "POST", API + "/etf-collection", headers, dict(request_id="a"))[0], 404)
        self.assertEqual(call(app, "GET", API + "/etf-collection/backfill", headers)[0], 404)
        for path, marker in (("/etf-collection.js", b"renderEtfCollection"), ("/etf-collection.css", b"etf-collection-page")):
            status, raw = call(app, "GET", path)
            self.assertEqual(status, 200)
            self.assertIn(marker, raw)
        # The real clock is years before the fixture calendar: the page still answers with every section.
        status, raw = call(app, "GET", API + "/etf-collection", headers)
        self.assertEqual(status, 200, raw)
        data = json.loads(raw)
        self.assertEqual(sorted(data), ["backfill", "datasets", "etfs", "jobs", "meta", "schedule", "verdict"])
        self.assertEqual(len(data["etfs"]), 7)                               # the 2041 listing is not a product yet
        self.assertEqual(data["meta"]["mapping_version"], "collection-" + self.marker)
        self.assertEqual(len(data["datasets"]), 10)

        target = "modules.strategy_hermes.etf_collection.submit_backfill"
        post = lambda body: call(app, "POST", API + "/etf-collection/backfill", headers, body)
        self.assertEqual(post(dict(request_id="a", extra=1))[0], 400)
        with patch(target, return_value=dict(run_id="lr-backfill-1", state="QUEUED")) as submit:
            status, raw = post(dict(request_id="req-1"))
            self.assertEqual((status, json.loads(raw)["state"]), (202, "QUEUED"))
            self.assertEqual(submit.call_args.args[2], dict(request_id="req-1"))
        for error, expected in ((BackfillRefused("MAINTENANCE_WINDOW"), (409, "MAINTENANCE_WINDOW")),
                                (QueueFull("full"), (429, "BACKFILL_QUEUE_FULL"))):
            with patch(target, side_effect=error):
                status, raw = post(dict(request_id="req-1"))
                self.assertEqual((status, json.loads(raw)["error"]), expected)
        paused = application(self.ledger, self.token, calendar=DAYS, paused=lambda: True)
        self.assertEqual(call(paused, "POST", API + "/etf-collection/backfill", headers, dict(request_id="req-1"))[0], 503)


if __name__ == "__main__":
    unittest.main()
