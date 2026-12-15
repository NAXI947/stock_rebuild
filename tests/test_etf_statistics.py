from copy import deepcopy
import os
from datetime import date, datetime, time, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase, skipUnless
from unittest.mock import patch
from uuid import uuid4
from decimal import Decimal

from modules.strategy_hermes.simulator import CHINA
from modules.strategy_hermes.stage2 import etf_statistics as stats

CODE = "512800.SH"
DAYS = [(date(2026,10,1)+timedelta(days=i)).isoformat() for i in range(21)]
AT = datetime(2026,10,22,10,35,tzinfo=CHINA)
AVAILABLE = "2026-10-21T16:00:00+08:00"


def inputs():
    daily = [dict(code=CODE,trade_date=day,close_cny=str(i+1),amount_cny="40000000",
                  available_at=AVAILABLE,batch="daily") for i,day in enumerate(DAYS)]
    factors = [dict(code=CODE,trade_date=day,adj_factor="1",
                    available_at=AVAILABLE,batch="adj") for day in DAYS]
    return daily,factors


class EtfStatistics(TestCase):
    def test_exact_completed_window_and_factor_basis(self):
        daily,factors=inputs()
        result=stats.derive(CODE,daily,factors,DAYS,AT)
        self.assertEqual(result["adv20"],"40000000")
        self.assertEqual(result["adv5"],"40000000")
        self.assertEqual(result["ma5_raw_prev5"],"19")
        self.assertEqual(result["prior_close_cny"],"21")
        self.assertTrue(result["complete20"])
        self.assertEqual(result["history_days"],20)
        self.assertEqual(result["ma5_basis_status"],"VERIFIED")
        self.assertEqual(result["history_available_at"],AVAILABLE)
        self.assertEqual(result["history_batches"],["adj","daily"])

    def test_future_available_current_day_and_missing_rows_do_not_fill_history(self):
        daily,factors=inputs()
        incomplete=stats.derive(CODE,daily[:-1],factors,DAYS,AT)
        self.assertIsNone(incomplete["adv20"])
        self.assertIsNone(incomplete["adv5"])
        self.assertIsNone(incomplete["ma5_raw_prev5"])
        future=deepcopy(daily)
        future[-1]["available_at"]="2026-10-22T11:00:00+08:00"
        self.assertIsNone(stats.derive(CODE,future,factors,DAYS,AT)["adv20"])
        current=deepcopy(daily)
        current.append(dict(current[-1],trade_date="2026-10-22",close_cny="999"))
        result=stats.derive(CODE,current,factors,DAYS+["2026-10-22"],AT)
        self.assertEqual(result["ma5_raw_prev5"],"19")
        current[-2]["available_at"]="2026-10-21T14:00:00+08:00"
        self.assertIsNone(stats.derive(CODE,current,factors,DAYS,AT)["ma5_raw_prev5"])

    def test_factors_missing_changed_and_future_are_distinct(self):
        daily,factors=inputs()
        self.assertEqual(stats.derive(CODE,daily,[],DAYS,AT)["ma5_basis_status"],"UNVERIFIED")
        factors[-1]["adj_factor"]="1.01"
        self.assertEqual(stats.derive(CODE,daily,factors,DAYS,AT)["ma5_basis_status"],"CORP_ACTION_WINDOW")
        factors[-1]["available_at"]="2026-10-22T11:00:00+08:00"
        self.assertEqual(stats.derive(CODE,daily,factors,DAYS,AT)["ma5_basis_status"],"UNVERIFIED")

    def test_retired_poller_cannot_bypass_unified_queue_in_any_trigger_mode(self):
        with patch.object(stats,'refresh') as refresh:
            with self.assertRaisesRegex(ValueError,'POLLING_RETIRED_USE_MAINTENANCE_QUEUE'):
                stats.StatisticsRefresh(object(),'config','calendar','mapping')
            refresh.assert_not_called()

    def test_only_two_maintenance_opportunities_and_trading_calendar(self):
        calendar = DAYS + ["2026-10-22"]
        for hour,minute,expected in ((8,45,None),(9,35,None),(10,0,"market"),(10,14,"market"),
                                     (10,15,None),(14,5,None),(14,15,"retry"),(14,26,"retry"),
                                     (14,27,None),(14,30,None),(18,0,None),(21,0,None)):
            self.assertEqual(stats.maintenance_attempt(calendar,AT.replace(hour=hour,minute=minute)),expected)
        self.assertIsNone(stats.maintenance_attempt(DAYS,AT.replace(hour=10,minute=0)))

    def test_overlay_preserves_original_candidate_statistics(self):
        from contextlib import nullcontext
        from json import dumps
        daily,factors=inputs()
        records=[
            (stats.DAILY,dumps({"rows":daily}),datetime.fromisoformat(AVAILABLE),"daily"),
            (stats.ADJUSTMENT,dumps({"rows":factors}),datetime.fromisoformat(AVAILABLE),"adj"),
        ]
        seen=[(CODE,date(2026,10,21),Decimal("6000000"),datetime(2026,10,21,14,29,tzinfo=CHINA))]
        conn = SimpleNamespace(transaction=lambda:nullcontext(),
                               execute=lambda sql,*a: SimpleNamespace(
                                   fetchall=lambda:seen if "supplier_etf_quote_observations" in sql else records))
        ledger=SimpleNamespace(_connect=lambda:nullcontext(conn))
        original={"products":{CODE:{"stats":{"adv20":"7","aum_yuan":"200000000"}}}}
        enriched=stats.overlay_mapping(ledger,original,DAYS,AT)
        self.assertEqual(enriched["products"][CODE]["observed_turnover"],
                         [dict(trade_date="2026-10-21",amount_cny="6000000",observed_at="2026-10-21T14:29:00+08:00")])
        self.assertNotIn("observed_turnover",original["products"][CODE])
        self.assertEqual(original["products"][CODE]["stats"]["adv20"],"7")
        self.assertEqual(enriched["products"][CODE]["stats"]["adv20"],"7")
        self.assertEqual(enriched["products"][CODE]["recommendation_stats"]["adv20"],"40000000")
        self.assertNotIn("recommendation_stats",original["products"][CODE])


def stamp(day):
    """TickFlow session timestamp: the Beijing midnight of the day, in milliseconds."""
    return int(datetime.combine(date.fromisoformat(day), time(0), CHINA).timestamp() * 1000)


def series(days, *, close="1.000", volume=1000, amount="100000.0"):
    """A compact TickFlow daily series; prices are strings, as the JSON reader keeps them exact."""
    closes = close if isinstance(close, list) else [close] * len(days)
    return dict(timestamp=[stamp(day) for day in days], open=list(closes), high=list(closes), low=list(closes),
                close=list(closes), volume=[volume] * len(days), amount=[amount] * len(days))


WINDOW = [date.fromisoformat(day) for day in DAYS]
BEFORE = "2026-09-30"
CALENDAR = DAYS + ["2026-10-22"]
MARKET = AT.replace(hour=10, minute=0)


class Budget:
    """RequestLog stand-in: one logical request per source and scope inside a run."""
    history = None

    def __init__(self, ledger=None, key="run"):
        self.key, self.new_calls = key, 0
        self.seen = [] if Budget.history is None else Budget.history

    def call(self, source, scope, operation, *, limit):
        self.seen.append((self.key, source, scope, limit))
        self.new_calls += 1
        return operation()


class TickflowHistory(TestCase):
    """Daily history from TickFlow batches: normalisation, per-product storage and request bounds."""

    def provider(self, data, factors=None, calls=None):
        def fetch(url, config, query):
            if calls is not None:
                calls.append((url, query))
            if url == stats.FACTORS_URL:
                return dict(data=factors or {})
            return dict(data=data)
        return fetch

    def run_refresh(self, codes, data, *, factors=None, now=MARKET, mapping=None, request=None, calls=None, **options):
        stored = []
        mapping = mapping or {"products": {code: {} for code in codes}}
        with patch.object(stats, "research_products", return_value=dict.fromkeys(mapping["products"], 1)), \
             patch.object(stats.Path, "is_file", return_value=True), \
             patch.object(stats, "RequestLog", Budget), patch.object(stats, "_pause"), \
             patch.object(stats, "_tickflow", self.provider(data, factors, calls)), \
             patch.object(stats, "_store", lambda ledger, batches, received: stored.extend(batches)):
            result = stats.refresh(SimpleNamespace(ns="test"), "private", mapping, CALENDAR, now,
                                   symbols=codes, request=request, **options)
        return result, stored

    def test_bars_become_unadjusted_rows_with_the_previous_close(self):
        days = [BEFORE] + DAYS[:3] + ["2026-10-22"]                 # one earlier close, then an unfinished session
        bars = series(days, close=["2.000", "2.100", "2.050", "1.030", "9.999"], volume=12, amount="3456.5")
        bars["high"][3], bars["low"][3] = "1.040", "1.020"
        rows = stats.normalize_klines(bars, CODE, WINDOW, {WINDOW[2]: Decimal("2")})
        self.assertEqual([row["trade_date"] for row in rows], DAYS[:3])   # only completed sessions of the window
        self.assertEqual(rows[0], dict(code=CODE, trade_date=DAYS[0], open_cny="2.100", close_cny="2.100",
                                       pre_close_cny="2.000", high_cny="2.100", low_cny="2.100",
                                       volume_units="1200", amount_cny="3456.5"))
        # An ex-right session takes the previous close divided by its factor, on the 0.001 tick.
        self.assertEqual((rows[2]["pre_close_cny"], rows[2]["high_cny"], rows[2]["low_cny"]), ("1.025", "1.040", "1.020"))
        self.assertEqual(rows[1]["pre_close_cny"], "2.100")

    def test_listing_day_has_no_previous_close_and_is_not_stored(self):
        rows = stats.normalize_klines(series(DAYS[5:8]), CODE, WINDOW, {})
        self.assertEqual([row["trade_date"] for row in rows], DAYS[6:8])
        self.assertEqual(stats.expected_sessions(dict(list_date=DAYS[5].replace("-", "")), WINDOW), len(DAYS) - 6)
        self.assertEqual(stats.expected_sessions(dict(list_date="20200101"), WINDOW), len(DAYS))
        self.assertEqual(stats.expected_sessions({}, WINDOW), len(DAYS))
        self.assertEqual(stats.normalize_klines(series([]), CODE, WINDOW, {}), [])

    def test_inconsistent_bars_are_rejected(self):
        good = series([BEFORE] + DAYS[:2])
        broken = []
        for change in (dict(volume=good["volume"][:-1]),                       # misaligned columns
                       dict(timestamp=[good["timestamp"][0] + 3600000] + good["timestamp"][1:]),   # not a session date
                       dict(timestamp=[good["timestamp"][1], good["timestamp"][0], good["timestamp"][2]]),
                       dict(low=["1.000", "1.200", "1.000"]),                  # low above the open and close
                       dict(close=["1.000", "0", "1.000"]),
                       dict(volume=[1, -1, 1]),
                       dict(open=["1.000", 1.0, "1.000"])):                    # a float never reaches exact arithmetic
            broken.append(good | change)
        broken.append("not a series")
        for case in broken:
            with self.subTest(case=case), self.assertRaises(stats.ProbeError):
                stats.normalize_klines(case, CODE, WINDOW, {})

    def test_ex_factors_and_cumulative_adjustment_rows(self):
        entries = [dict(timestamp=stamp(DAYS[2]), ex_factor="2.0"), dict(timestamp=stamp("2026-10-22"), ex_factor="1.5")]
        factors = stats.normalize_factors(entries, CODE)
        self.assertEqual(factors, {WINDOW[2]: Decimal("2.0"), date(2026, 10, 22): Decimal("1.5")})
        rows = stats.adjustment_rows(CODE, WINDOW[:4], factors, date(2026, 10, 22))
        self.assertEqual([(row["trade_date"], row["adj_factor"]) for row in rows],
                         [(DAYS[0], "1"), (DAYS[1], "1"), (DAYS[2], "2"), (DAYS[3], "2"), ("2026-10-22", "3")])
        # Without a known upcoming session the rows stop at the last completed one.
        self.assertEqual(len(stats.adjustment_rows(CODE, WINDOW[:4], factors)), 4)
        for invalid in ([entries[0], entries[0]], [dict(timestamp=stamp(DAYS[2]), ex_factor="0")],
                        [dict(timestamp="x", ex_factor="1")], [dict(ex_factor="1")]):
            with self.subTest(invalid=invalid), self.assertRaises(stats.ProbeError):
                stats.normalize_factors(invalid, CODE)
        self.assertEqual(stats.normalize_factors(None, CODE), {})

    def test_one_batch_is_two_requests_and_every_product_keeps_its_own_batches(self):
        codes = [CODE, "512480.SH", "159039.SZ"]
        data = {CODE: series([BEFORE] + DAYS), "512480.SH": series([BEFORE] + DAYS[-4:])}      # the third is not served
        factors = {CODE: [dict(timestamp=stamp(DAYS[3]), ex_factor="1.25")]}
        calls = []
        Budget.history = seen = []
        self.addCleanup(setattr, Budget, "history", None)
        result, stored = self.run_refresh(codes, data, factors=factors, calls=calls)
        self.assertEqual([url for url, _ in calls], [stats.FACTORS_URL, stats.KLINES_URL])
        self.assertEqual(calls[1][1], dict(symbols=",".join(codes), period="1d", count=stats.FETCH_DAYS + 2, adjust="none"))
        self.assertEqual(calls[0][1]["start_time"], stamp(DAYS[0]))
        self.assertEqual([(source, limit) for _, source, _, limit in seen],
                         [("tickflow:etf_statistics_adj", stats.MAX_BATCHES), ("tickflow:etf_statistics_daily", stats.MAX_BATCHES)])
        self.assertEqual({scope["count"] for _, _, scope, _ in seen}, {3})
        self.assertEqual({(scope["start_date"], scope["end_date"], scope["history_version"]) for _, _, scope, _ in seen},
                         {("20261001", "20261021", "etf-history-v2")})
        self.assertEqual(result["status"], "READY")
        self.assertEqual({code: (item["status"], item["rows"]) for code, item in result["codes"].items()},
                         {CODE: ("READY", 21), "512480.SH": ("STORED", 4), "159039.SZ": ("EMPTY", 0)})
        self.assertEqual((result["attempt"], result["history_as_of"], result["new_requests"]), ("market", "2026-10-21", 2))
        by_endpoint = {}
        for endpoint, scope, body, count in stored:
            by_endpoint.setdefault(endpoint, []).append((scope, body, count))
        self.assertEqual(len(by_endpoint[stats.RAW_KLINES]), 1)                # the provider response, once
        self.assertEqual(by_endpoint[stats.RAW_KLINES][0][1]["data"], data)
        self.assertEqual({scope["ts_code"] for scope, _, _ in by_endpoint[stats.DAILY]}, {CODE, "512480.SH"})
        daily = {scope["ts_code"]: body for scope, body, _ in by_endpoint[stats.DAILY]}
        self.assertEqual(len(daily[CODE]["rows"]), 21)
        self.assertEqual(daily[CODE]["rows"][3]["pre_close_cny"], "0.800")     # 1.000 / 1.25 on the ex-date
        adjustment = {scope["ts_code"]: body for scope, body, _ in by_endpoint[stats.ADJUSTMENT]}
        self.assertEqual([row["adj_factor"] for row in adjustment[CODE]["rows"]][2:5], ["1", "1.25", "1.25"])
        self.assertEqual(adjustment[CODE]["rows"][-1]["trade_date"], "2026-10-22")   # the upcoming session
        self.assertEqual(adjustment[CODE]["events"], [[DAYS[3], "1.25"]])
        self.assertTrue(all(scope["history_version"] == "etf-history-v2" for scope, _, _ in by_endpoint[stats.DAILY]))

    def test_new_listing_is_complete_once_every_session_since_listing_is_stored(self):
        mapping = {"products": {CODE: dict(list_date=DAYS[-5].replace("-", ""))}}
        result, _ = self.run_refresh([CODE], {CODE: series(DAYS[-5:])}, mapping=mapping)
        self.assertEqual((result["codes"][CODE]["status"], result["codes"][CODE]["rows"]), ("READY", 4))

    def test_window_scope_and_operator_attempt(self):
        data = {CODE: series([BEFORE] + DAYS)}
        self.assertEqual(self.run_refresh([CODE], data, now=AT)[0]["status"], "OUTSIDE_WINDOW")
        self.assertEqual(self.run_refresh([CODE], data, attempt="retry")[0]["status"], "OUTSIDE_WINDOW")
        result, stored = self.run_refresh([CODE], data, now=AT.replace(hour=20), attempt="operator-cutover", operator=True)
        self.assertEqual((result["status"], result["attempt"]), ("READY", "operator-cutover"))
        # After the close the session of the day belongs to the window.
        self.assertEqual(result["history_as_of"], "2026-10-22")
        with self.assertRaises(ValueError):
            self.run_refresh([CODE], data, now=AT.replace(hour=20), attempt="market", operator=True)
        with self.assertRaises(ValueError):
            self.run_refresh([CODE, CODE], data)
        with self.assertRaises(ValueError):
            self.run_refresh([f"51{i:04d}.SH" for i in range(stats.MAX_PRODUCTS + 1)], data,
                             mapping={"products": {f"51{i:04d}.SH": {} for i in range(stats.MAX_PRODUCTS + 1)}})
        self.assertEqual(stats.MAX_PRODUCTS, 200)

    def test_product_outside_the_catalogue_is_never_requested(self):
        calls = []
        mapping = {"products": {CODE: {}}}
        result, stored = self.run_refresh([CODE, "159999.SZ"], {CODE: series([BEFORE] + DAYS)}, mapping=mapping, calls=calls)
        self.assertEqual({query["symbols"] for _, query in calls}, {CODE})
        self.assertEqual(result["codes"]["159999.SZ"], dict(status="EMPTY", rows=0, reason="NOT_IN_CATALOG"))
        self.assertEqual((result["status"], result["codes"][CODE]["status"]), ("READY", "READY"))
        calls.clear()
        gone, _ = self.run_refresh(["159999.SZ"], {}, mapping=mapping, calls=calls)
        self.assertEqual((gone["status"], gone["new_requests"], calls), ("READY", 0, []))

    def test_one_bad_product_does_not_block_the_batch(self):
        bad = series([BEFORE] + DAYS)
        bad["low"][4] = "5.000"
        result, stored = self.run_refresh([CODE, "512480.SH"], {CODE: series([BEFORE] + DAYS), "512480.SH": bad})
        self.assertEqual(result["status"], "PARTIAL")
        self.assertEqual(result["codes"][CODE]["status"], "READY")
        self.assertEqual((result["codes"]["512480.SH"]["status"], result["codes"]["512480.SH"]["error_kind"]),
                         ("FAILED", "FIELD_MISMATCH"))
        self.assertEqual({scope.get("ts_code") for endpoint, scope, _, _ in stored if endpoint == stats.DAILY}, {CODE})

    def test_batch_without_any_usable_product_is_a_provider_fault(self):
        codes = [f"51200{i}.SH" for i in range(5)]
        result, stored = self.run_refresh(codes, {})
        self.assertEqual(result["status"], "PARTIAL")
        self.assertEqual({item["status"] for item in result["codes"].values()}, {"UNAVAILABLE"})
        self.assertEqual({item["error_kind"] for item in result["codes"].values()}, {"NOT_PUBLISHED"})
        self.assertEqual(stored, [])
        # A few quiet products alone are not a fault.
        self.assertEqual(self.run_refresh(codes[:2], {})[0]["status"], "READY")

    def test_provider_failure_retains_typed_safe_details_without_source_text(self):
        response = dict(status='FAILED', error_code='ProviderHTTPError', error_kind='HTTP_STATUS',
                        error_details=dict(http_status=429, retry_after_seconds=30, url='https://private.invalid/token'))
        result, stored = self.run_refresh([CODE, "512480.SH"], {CODE: series([BEFORE] + DAYS)}, request=lambda *args: response)
        self.assertEqual(result['status'], 'PARTIAL')
        for item in result['codes'].values():
            self.assertEqual((item['status'], item['error_kind']), ('UNAVAILABLE', 'HTTP_STATUS'))
            self.assertEqual(item['error_details'], {'http_status': 429, 'retry_after_seconds': 30})
        self.assertNotIn('private.invalid', str(result))
        self.assertEqual(stored, [])

    def test_failed_attempt_is_bounded_and_the_next_window_retries(self):
        history, operations = {}, []

        class Durable:
            def __init__(self, ledger, key):
                self.key, self.new_calls = key, 0

            def call(self, source, scope, operation, *, limit):
                key = (self.key, source, str(scope))
                if key in history:
                    if history[key] is None:
                        raise stats.ProbeError("already attempted")
                    return history[key]
                history[key] = None
                self.new_calls += 1
                history[key] = value = operation()
                return value

        def request(source, scope, operation):
            operations.append((source, scope["attempt"]))
            if scope["attempt"] == "market":
                return dict(status="FAILED", error_code="TEMPORARY")
            return dict(status="SAVED", receipt=operation())
        with patch.object(stats, "research_products", return_value={CODE: 1}), \
             patch.object(stats.Path, "is_file", return_value=True), patch.object(stats, "_pause"), \
             patch.object(stats, "_tickflow", self.provider({CODE: series([BEFORE] + DAYS)})), \
             patch.object(stats, "_store", lambda *args: None), patch.object(stats, "RequestLog", Durable):
            run = lambda hour: stats.refresh(SimpleNamespace(ns="test"), "private", {"products": {CODE: {}}}, CALENDAR,
                                             AT.replace(hour=hour, minute=0 if hour == 10 else 15), symbols=[CODE],
                                             request=request)
            first = run(10)
            self.assertEqual((first["status"], first["codes"][CODE]["status"]), ("PARTIAL", "UNAVAILABLE"))
            self.assertEqual(run(10)["new_requests"], 0)                 # the failed request is not issued again
            self.assertEqual(run(14)["status"], "READY")
            self.assertEqual(run(14)["new_requests"], 0)                 # a stored receipt is replayed
        self.assertEqual(operations, [("tickflow:etf_statistics_adj", "market"),
                                      ("tickflow:etf_statistics_adj", "retry"), ("tickflow:etf_statistics_daily", "retry")])

    def test_operator_backfill_runs_every_batch_under_one_named_attempt(self):
        codes = [f"51{i:04d}.SH" for i in range(stats.MAX_PRODUCTS + 3)]
        runs = []

        def refresh(ledger, config, mapping, calendar, now, *, symbols, attempt, operator):
            runs.append((len(symbols), attempt, operator))
            if len(symbols) == 3:
                return dict(status="CONFIG_UNAVAILABLE", new_requests=0)
            return dict(status="READY", new_requests=2, codes={code: dict(status="READY") for code in symbols})
        with patch.object(stats, "select_targets", return_value=codes), patch.object(stats, "refresh", refresh), \
             patch.object(stats, "_pause") as pause:
            result = stats.backfill(None, "private", {}, CALENDAR, AT.replace(hour=20), name="cutover-test")
        self.assertEqual(runs, [(stats.MAX_PRODUCTS, "operator-cutover-test", True), (3, "operator-cutover-test", True)])
        self.assertEqual(pause.call_count, 1)                           # paced between batches
        self.assertEqual(result, dict(attempt="operator-cutover-test", products=len(codes),
                                      states=dict(READY=stats.MAX_PRODUCTS, CONFIG_UNAVAILABLE=3), new_requests=2))

    def test_next_morning_attempt_stores_the_previous_session(self):
        from modules.strategy_hermes.maintenance_policy import allowed_window, maintenance_attempt
        day = date(2026, 10, 23)
        at = lambda h, m: datetime.combine(day, time(h, m), CHINA)
        self.assertEqual(maintenance_attempt(at(5, 0)), "eod_history")
        self.assertEqual(maintenance_attempt(at(5, 44)), "eod_history")
        self.assertIsNone(maintenance_attempt(at(4, 59)))
        self.assertIsNone(maintenance_attempt(at(5, 45)))
        for hour, minute in ((15, 40), (16, 0), (16, 30)):
            self.assertIsNone(maintenance_attempt(at(hour, minute)))
        self.assertFalse(allowed_window("eod_history", at(10, 5)))
        days = DAYS + ["2026-10-22", "2026-10-23"]
        with patch.object(stats, "research_products", return_value={CODE: 1}), \
             patch.object(stats.Path, "is_file", return_value=True), patch.object(stats, "_pause"), \
             patch.object(stats, "RequestLog", Budget), patch.object(stats, "_store", lambda *args: None), \
             patch.object(stats, "_tickflow", self.provider({CODE: series([BEFORE] + DAYS + ["2026-10-22"])})):
            result = stats.refresh(SimpleNamespace(ns="test"), "private", {"products": {CODE: {}}}, days, at(5, 10),
                                   symbols=[CODE], attempt="eod_history")
        # The previous session is the last day of the window, so 09:35 the same morning has T-20..T-1 stored.
        self.assertEqual((result["attempt"], result["history_as_of"]), ("eod_history", "2026-10-22"))
        self.assertEqual(result["codes"][CODE], dict(status="READY", rows=22))


class TargetSelection(TestCase):
    """Every incomplete catalogue product is a target; positions and pending buys travel first."""

    def ledger(self, held=(), pending=(), live=True):
        from contextlib import nullcontext

        class Rows(list):
            def fetchone(self):
                return self[0] if self else None

            def fetchall(self):
                return self

        def execute(sql, params=None):
            if "to_regclass('v22_accounts')" in sql:
                return Rows([("v22_accounts",)])
            if "jsonb_object_keys(body->'positions')" in sql:
                return Rows([(c, True) for c in held] + [(c, False) for c in pending])
            if "SELECT etf FROM cycles" in sql:
                self.assertEqual(params[1], ["OPEN", "WAIT_BUY", "WAIT_EXIT"])
                return Rows([(c,) for c in held])
            return Rows()
        conn = SimpleNamespace(transaction=lambda: nullcontext(), execute=execute)
        if not live:
            return SimpleNamespace(ns="test", _connect=lambda: nullcontext(conn))
        return SimpleNamespace(ns="test", origin="LIVE", settings=SimpleNamespace(evaluation_rule="hermes_signal_cycle_v2_2"),
                               _connect=lambda: nullcontext(conn))

    def test_all_incomplete_products_with_positions_and_pending_first(self):
        codes = [f"51{i:04d}.SH" for i in range(450)]
        mapping = {"products": {code: {} for code in codes}}
        complete = {code: ({} if index % 3 else {stats.DAILY: 1, stats.ADJUSTMENT: 1}) for index, code in enumerate(codes)}
        held, pending = [codes[401], codes[200]], [codes[310]]
        with patch.object(stats, "_stored_window", return_value=complete), \
             patch.object(stats, "research_products", return_value=dict.fromkeys(codes, 1)):
            targets = stats.select_targets(self.ledger(held, pending), mapping, CALENDAR, AT)
            capped = stats.select_targets(self.ledger(held, pending), mapping, CALENDAR, AT, limit=3)
            legacy = stats.select_targets(self.ledger(held[:1], live=False), mapping, CALENDAR, AT, limit=2)
            for invalid in (0, -1, "3"):
                with self.assertRaises(ValueError):
                    stats.select_targets(self.ledger(), mapping, CALENDAR, AT, limit=invalid)
        incomplete = [code for index, code in enumerate(codes) if index % 3]
        self.assertEqual(len(targets), len(incomplete))                 # nothing waits for a later run
        self.assertEqual(targets[:3], [codes[200], codes[401], codes[310]])
        self.assertEqual(targets[3:], [code for code in incomplete if code not in targets[:3]])
        self.assertEqual(capped, targets[:3])
        self.assertEqual(legacy, [codes[401], incomplete[0]])

    def test_complete_window_needs_no_request(self):
        codes = ["512480.SH", CODE]
        done = {code: {stats.DAILY: 1, stats.ADJUSTMENT: 1} for code in codes}
        with patch.object(stats, "_stored_window", return_value=done), \
             patch.object(stats, "research_products", return_value=dict.fromkeys(codes, 1)), \
             patch.object(stats.Path, "is_file", return_value=True), patch.object(stats, "RequestLog") as factory:
            self.assertEqual(stats.select_targets(self.ledger(), {"products": {}}, CALENDAR, MARKET), [])
            result = stats.refresh(self.ledger(), "private", {"products": {}}, CALENDAR, MARKET)
        self.assertEqual(result, dict(status="EMPTY_SCOPE", new_requests=0))
        factory.assert_not_called()



@skipUnless(os.environ.get("STAGE2_TEST_ENV_FILE"), "requires isolated PostgreSQL")
class ObservedTurnoverPostgres(TestCase):
    """The rounds' stored quotes, read back through the real query."""
    def setUp(self):
        from modules.strategy_hermes.stage2.postgres import PostgresLedger
        from modules.strategy_hermes.stage2.settings import Settings
        settings=Settings.read(os.environ["STAGE2_TEST_ENV_FILE"])
        self.assertEqual(settings.env,"test")
        self.store=PostgresLedger(settings,"FROZEN")
        self.store.migrate()
        self.provider="turnover-"+uuid4().hex
        self.batch="turnover-batch-"+uuid4().hex
        self.addCleanup(self.delete_batch,self.batch)
        with self.store._connect() as conn:
            conn.execute("INSERT INTO supplier_market_batches VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
                         (self.batch,self.provider,"quotes","{}",datetime(2031,3,3,tzinfo=CHINA),None,1,"{}"))

    def delete_batch(self, batch):
        with self.store._connect() as conn:
            conn.execute("DELETE FROM supplier_etf_quote_observations WHERE batch_id=%s",(batch,))
            conn.execute("DELETE FROM supplier_market_batches WHERE batch_id=%s",(batch,))

    def save(self, code, day, clock, amount, batch=None):
        with self.store._connect() as conn:
            conn.execute("INSERT INTO supplier_etf_quote_observations VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
                         (self.provider,code,datetime.combine(day,clock,CHINA),"1","1","100",amount,batch or self.batch))

    def test_last_amount_of_each_completed_session_with_an_afternoon_capture(self):
        busy,quiet,absent="560001.SH","560002.SH","560003.SH"
        days=[date(2031,3,day) for day in (3,4,5,6,7,10,11)]
        at=datetime(2031,3,11,9,35,tzinfo=CHINA)
        for day in days:
            self.save(busy,day,time(9,35),"1000000")
            if day!=days[3]:
                self.save(busy,day,time(14,29),"8000000")
            # A quiet ETF keeps its morning trade time in the afternoon capture.
            self.save(quiet,day,time(10,39),"300000")
        self.save(quiet,days[0],time(14,30),None)
        actual=stats.observed_turnover(self.store,[busy,quiet,absent],[day.isoformat() for day in days],at)
        # Five completed sessions before the round; the one without an afternoon capture and today are left out.
        expected=[day.isoformat() for day in (days[1],days[2],days[4],days[5])]
        self.assertEqual([row["trade_date"] for row in actual[busy]],expected)
        self.assertEqual({row["amount_cny"] for row in actual[busy]},{"8000000"})
        self.assertEqual([(row["trade_date"],row["amount_cny"]) for row in actual[quiet]],
                         [(day,"300000") for day in expected])
        self.assertEqual(actual[quiet][0]["observed_at"],days[1].isoformat()+"T10:39:00+08:00")
        self.assertNotIn(absent,actual)
        self.assertEqual(stats.observed_turnover(self.store,[busy],[],at),{})

    def test_quote_received_after_the_round_is_not_read_back_into_it(self):
        code="560004.SH"
        days=[date(2031,3,day) for day in (3,4,5)]
        at=datetime(2031,3,5,9,35,tzinfo=CHINA)
        self.save(code,days[1],time(14,29),"8000000")
        late=self.batch+"-late"
        self.addCleanup(lambda: self.delete_batch(late))
        with self.store._connect() as conn:
            conn.execute("INSERT INTO supplier_market_batches VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
                         (late,self.provider,"quotes","{}",datetime(2031,3,5,9,36,tzinfo=CHINA),None,1,"{}"))
        self.save(code,days[1],time(15),"90000000",batch=late)
        self.save(code,days[0],time(14,29),"90000000",batch=late)
        calendar=[day.isoformat() for day in days]
        self.assertEqual([(row["trade_date"],row["amount_cny"]) for row in
                          stats.observed_turnover(self.store,[code],calendar,at)[code]],
                         [(days[1].isoformat(),"8000000")])
        self.assertEqual([row["amount_cny"] for row in stats.observed_turnover(
            self.store,[code],calendar,datetime(2031,3,5,10,35,tzinfo=CHINA))[code]],["90000000","90000000"])

class AfterCloseHistory(TestCase):
    """OCTOP v2.2.1 P0-B coverage: tier-one selection and the 05:00 next-morning history attempt."""

    def ledger(self, held=(), pending=(), recommended=()):
        from contextlib import nullcontext

        class Rows(list):
            def fetchone(self):
                return self[0] if self else None

            def fetchall(self):
                return self

        def execute(sql, params=None):
            if "to_regclass('v22_accounts')" in sql:
                return Rows([("v22_accounts",)])
            if "jsonb_object_keys(body->'positions')" in sql:
                return Rows([(c, True) for c in held] + [(c, False) for c in pending])
            if "recommended_etfs" in sql and "report_summaries" in sql:
                return Rows([(c,) for c in recommended])
            return Rows()
        conn = SimpleNamespace(transaction=lambda: nullcontext(), execute=execute)
        return SimpleNamespace(ns="test", origin="LIVE", settings=SimpleNamespace(evaluation_rule="hermes_signal_cycle_v2_2"),
                               _connect=lambda: nullcontext(conn))

    def test_entry_whitelist_is_the_published_admission_rule(self):
        mapping = {"products": {"512480.SH": {"a": 1}, "512800.SH": {"b": 2}}}
        with patch.object(stats, "product_entry_reason", side_effect=lambda p, now: None if "a" in p else "PAUSED"):
            self.assertEqual(stats.entry_ready(mapping, AT), {"512480.SH"})
