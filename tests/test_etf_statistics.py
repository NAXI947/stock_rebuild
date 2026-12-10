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
from modules.strategy_hermes.stage2.tushare_bootstrap import SourceFailure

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
    def test_unverified_catalog_product_can_collect_research_without_execution_grant(self):
        from modules.strategy_hermes.stage2.penetration import instrument_units
        mapping = {'products': {CODE: dict(index_code='399986.SZ', list_status='L',
                    rule=dict(verified=False, reason='PRODUCT_REFERENCE_REQUIRES_VERIFICATION'))}}
        self.assertEqual(instrument_units(mapping, AT), {})
        operations = []
        class Budget:
            new_calls = 0
            def call(self, source, scope, operation, *, limit):
                operations.append((source, scope, limit))
                return operation()
        def request(source, scope, operation):
            return dict(status='SAVED', receipt=dict(status='STORED', batch=source, rows=len(DAYS)))
        with patch.object(stats.Path, 'is_file', return_value=True), \
             patch.object(stats, '_stored_window', return_value={CODE:{}}), \
             patch.object(stats, 'RequestLog', return_value=Budget()):
            result = stats.refresh(SimpleNamespace(ns='test'), 'private', mapping, DAYS+['2026-10-22'],
                AT.replace(hour=10, minute=0), symbols=[CODE], request=request)
        self.assertEqual(result['status'], 'READY')
        self.assertEqual(len(operations), 2)
        self.assertTrue(all(limit == stats.MAX_PRODUCTS for _, _, limit in operations))
        self.assertEqual(instrument_units(mapping, AT), {})

    def test_research_target_rotation_uses_unverified_catalog_with_same_batch_limit(self):
        from contextlib import nullcontext
        codes = [f'51200{i}.SH' for i in range(8)]
        mapping = {'products': {code:dict(index_code='index-'+str(i), rule=dict(verified=False))
                                for i,code in enumerate(codes)}}
        def execute(sql, params=None):
            return SimpleNamespace(fetchall=lambda:[])
        conn = SimpleNamespace(transaction=lambda:nullcontext(), execute=execute)
        ledger = SimpleNamespace(ns='test', _connect=lambda:nullcontext(conn))
        with patch.object(stats, '_stored_window', return_value={code:{} for code in codes}):
            targets = stats.select_targets(ledger, mapping, DAYS+['2026-10-22'], AT, limit=3)
        self.assertEqual(len(targets), 3)
        self.assertTrue(set(targets).issubset(codes))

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

    def test_normalization_uses_supplier_units_once_and_rejects_bad_identity(self):
        row=dict(ts_code=CODE,trade_date="20261021",open="10",high="11",low="9",close="10",
                 pre_close="10",vol="100",amount="1000")
        result=stats.normalize_daily([row],CODE,{date(2026,10,21)})
        self.assertEqual(result[0]["amount_cny"],"1000000")
        self.assertEqual(result[0]["volume_units"],"10000")
        self.assertEqual(stats.normalize_adjustment([dict(ts_code=CODE,trade_date="20261021",adj_factor="1")],
                          CODE,{date(2026,10,21)})[0]["adj_factor"],"1")
        for invalid in ([row,row],[dict(row,vol="-1")],[dict(row,ts_code="512480.SH")]):
            with self.subTest(invalid=invalid),self.assertRaises(SourceFailure):
                stats.normalize_daily(invalid,CODE,{date(2026,10,21)})

    def test_refresh_one_completed_date_range_per_source_in_bounded_window(self):
        now=AT.replace(hour=10,minute=0)
        mapping={"products":{CODE:{}}}
        budget=SimpleNamespace(new_calls=0)
        calls=[]
        def bounded(source,scope,operation,*,limit):
            calls.append((source,scope,limit))
            return {"status":"STORED","batch":"b","rows":len(DAYS)}
        budget.call=bounded
        with patch.object(stats,"research_products",return_value={CODE:100}),patch.object(stats.Path,"is_file",return_value=True),\
             patch.object(stats,"RequestLog",return_value=budget) as factory, \
             patch.object(stats,"select_targets",return_value=[CODE]), \
             patch.object(stats,"_stored_window",return_value={CODE:{}}):
            self.assertEqual(stats.refresh(None,"private",mapping,DAYS+["2026-10-22"],AT)["status"],"OUTSIDE_WINDOW")
            factory.assert_not_called()
            result=stats.refresh(SimpleNamespace(ns="test"),"private",mapping,DAYS+["2026-10-22"],now)
        self.assertEqual(result["status"],"READY")
        self.assertEqual(len(calls),2)
        self.assertEqual({call[0] for call in calls},{"tushare:etf_statistics_daily","tushare:etf_statistics_adj"})
        self.assertTrue(all(call[1]["ts_code"]==CODE and call[1]["start_date"]=="20261001" and call[1]["end_date"]=="20261021" and call[2]==stats.MAX_PRODUCTS for call in calls))


    def test_retired_poller_cannot_bypass_unified_queue_in_any_trigger_mode(self):
        with patch.object(stats,'refresh') as refresh:
            with self.assertRaisesRegex(ValueError,'POLLING_RETIRED_USE_MAINTENANCE_QUEUE'):
                stats.StatisticsRefresh(object(),'config','calendar','mapping')
            refresh.assert_not_called()

    def test_provider_failure_retains_typed_safe_details_without_source_text(self):
        class Budget:
            new_calls=0
            def call(self,source,scope,operation,*,limit):return operation()
        response=dict(status='FAILED',error_code='SourceFailure',error_kind='HTTP_STATUS',
                      error_details=dict(http_status=503,url='https://private.invalid/token'))
        with patch.object(stats,'research_products',return_value={CODE:100}), \
             patch.object(stats.Path,'is_file',return_value=True), \
             patch.object(stats,'_stored_window',return_value={CODE:{}}), \
             patch.object(stats,'RequestLog',return_value=Budget()):
            result=stats.refresh(SimpleNamespace(ns='test'),'private',{'products':{}},DAYS+['2026-10-22'],
                AT.replace(hour=10,minute=0),symbols=[CODE],request=lambda *args:response)
        self.assertEqual(result['status'],'PARTIAL')
        for item in result['items']:
            self.assertEqual(item['error_kind'],'HTTP_STATUS')
            self.assertEqual(item['error_details'],{'http_status':503})
            self.assertNotIn('reason',item)
        self.assertNotIn('private.invalid',str(result))

    def test_only_two_maintenance_opportunities_and_trading_calendar(self):
        calendar = DAYS + ["2026-10-22"]
        for hour,minute,expected in ((8,45,None),(9,35,None),(10,0,"market"),(10,14,"market"),
                                     (10,15,None),(14,5,None),(14,15,"retry"),(14,26,"retry"),
                                     (14,27,None),(14,30,None),(18,0,None),(21,0,None)):
            self.assertEqual(stats.maintenance_attempt(calendar,AT.replace(hour=hour,minute=minute)),expected)
        self.assertIsNone(stats.maintenance_attempt(DAYS,AT.replace(hour=10,minute=0)))

    def test_complete_window_is_reused_and_does_not_consume_external_budget(self):
        existing={endpoint:dict(status="ALREADY_STORED",batch=endpoint,rows=20,complete=True)
                  for endpoint in (stats.DAILY,stats.ADJUSTMENT)}
        with patch.object(stats,"research_products",return_value={CODE:100}), \
             patch.object(stats.Path,"is_file",return_value=True), \
             patch.object(stats,"_stored_window",return_value={CODE:existing}), \
             patch.object(stats,"RequestLog") as factory:
            factory.return_value.new_calls=0
            result=stats.refresh(SimpleNamespace(ns="test"),"private",{"products":{}},DAYS+["2026-10-22"],
                                 AT.replace(hour=14,minute=15),symbols=[CODE],attempt="retry",request=lambda *a:self.fail("HTTP"))
        self.assertEqual(result["status"],"READY")
        self.assertEqual(result["new_requests"],0)
        factory.return_value.call.assert_not_called()

    def test_failed_market_can_retry_once_but_duplicate_retry_is_bounded(self):
        history={}
        operations=[]
        class Budget:
            def __init__(self,ledger,key):self.key,self.new_calls=key,0
            def call(self,source,scope,operation,*,limit):
                key=(self.key,source,str(scope))
                if key in history:
                    if history[key] is None:raise stats.ProbeError("already attempted")
                    return history[key]
                history[key]=None
                self.new_calls+=1
                value=operation();history[key]=value
                return value
        def request(source,scope,operation):
            operations.append((source,scope["attempt"]))
            if scope["attempt"]=="market":return dict(status="FAILED",error_code="TEMPORARY")
            return dict(status="SAVED",receipt=dict(status="STORED",batch="b",rows=len(DAYS)))
        with patch.object(stats,"research_products",return_value={CODE:100}), \
             patch.object(stats.Path,"is_file",return_value=True), \
             patch.object(stats,"_stored_window",return_value={CODE:{}}),patch.object(stats,"RequestLog",Budget):
            run=lambda hour:stats.refresh(SimpleNamespace(ns="test"),"private",{"products":{}},
                       DAYS+["2026-10-22"],AT.replace(hour=hour,minute=0 if hour==10 else 15),symbols=[CODE],request=request)
            self.assertEqual(run(10)["status"],"PARTIAL")
            self.assertEqual(run(10)["new_requests"],0)
            self.assertEqual(run(14)["status"],"READY")
            self.assertEqual(run(14)["new_requests"],0)
        self.assertEqual(len(operations),4)

    def test_expanded_universe_targets_include_unheld_products_after_first_three(self):
        from contextlib import nullcontext
        codes=[f"51200{i}.SH" for i in range(8)]
        def execute(sql,params=None):
            if "SELECT etf FROM cycles" in sql:
                self.assertEqual(params[1],["OPEN","WAIT_BUY","WAIT_EXIT"])
                return SimpleNamespace(fetchall=lambda:[(codes[0],)])
            if "WITH latest_reports" in sql:
                return SimpleNamespace(fetchall=lambda:[(codes[1],),(codes[2],)])
            return SimpleNamespace(fetchall=lambda:[])
        conn=SimpleNamespace(transaction=lambda:nullcontext(),execute=execute)
        ledger=SimpleNamespace(ns="test",_connect=lambda:nullcontext(conn))
        with patch.object(stats,"research_products",return_value=dict.fromkeys(codes,100)), \
             patch.object(stats,"_stored_window",return_value={code:{} for code in codes}):
            a=stats.select_targets(ledger,{"products":{}},DAYS+["2026-10-22"],AT.replace(hour=10,minute=0),limit=3)
            b=stats.select_targets(ledger,{"products":{}},DAYS+["2026-10-22","2026-10-23"],
                                   AT.replace(day=23,hour=10,minute=0),limit=3)
        self.assertEqual(a[0],codes[0])
        self.assertEqual(a[1],codes[1])
        self.assertNotEqual(a[-1],b[-1])
        self.assertTrue(set(a+b)-set(codes[:3]))
        with patch.object(stats,"research_products",return_value=dict.fromkeys(codes,100)), \
             patch.object(stats,"_stored_window",return_value={code:{} for code in codes}):
            full=stats.select_targets(ledger,{"products":{}},DAYS+["2026-10-22"],AT.replace(hour=10,minute=0),limit=8)
        self.assertEqual(full[0],codes[0])
        self.assertEqual(set(full[1:3]),{codes[1],codes[2]})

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

    def test_positions_pending_and_entry_whitelist_share_the_first_tier(self):
        codes = [f"51{i:04d}.SH" for i in range(60)]
        mapping = {"products": {code: {} for code in codes}}
        held, pending, recommended = codes[50:52], codes[52:53], codes[40:45]
        ready = set(codes[:25])
        with patch.object(stats, "_stored_window", return_value={code: {} for code in codes}), \
             patch.object(stats, "research_products", return_value={code: 1 for code in codes}), \
             patch.object(stats, "entry_ready", return_value=ready), \
             patch("modules.strategy_hermes.stage2.postgres.has_report_summary_columns", return_value=True):
            targets = stats.select_targets(self.ledger(held, pending, recommended), mapping, DAYS + ["2026-10-22"], AT,
                                           limit=24)
            wide = stats.select_targets(self.ledger(held, pending, recommended), mapping, DAYS + ["2026-10-22"], AT,
                                        limit=48)
        first = set(held) | set(pending) | ready
        self.assertTrue(set(targets) <= first)                     # 28 first-tier codes fill all 24 slots
        self.assertEqual(len(targets), 24)
        self.assertEqual(set(wide[:28]), first)                    # 48: the whole first tier, then recommended
        self.assertEqual(set(wide[28:33]), set(recommended))
        self.assertEqual(len(wide), 48)
        with self.assertRaises(ValueError):
            stats.select_targets(self.ledger(), mapping, DAYS, AT, limit=49)

    def test_entry_whitelist_is_the_published_admission_rule(self):
        mapping = {"products": {"512480.SH": {"a": 1}, "512800.SH": {"b": 2}}}
        with patch.object(stats, "product_entry_reason", side_effect=lambda p, now: None if "a" in p else "PAUSED"):
            self.assertEqual(stats.entry_ready(mapping, AT), {"512480.SH"})

    def test_next_morning_attempt_window_and_48_product_budget(self):
        from modules.strategy_hermes.maintenance_policy import allowed_window, maintenance_attempt
        # The session 2026-10-22 closed; its bars are collected at 05:00 on the next trading day.
        day = date(2026, 10, 23)
        at = lambda h, m: datetime.combine(day, time(h, m), CHINA)
        self.assertEqual(maintenance_attempt(at(5, 0)), "eod_history")
        self.assertEqual(maintenance_attempt(at(5, 44)), "eod_history")
        self.assertIsNone(maintenance_attempt(at(4, 59)))
        self.assertIsNone(maintenance_attempt(at(5, 45)))
        for hour, minute in ((15, 40), (16, 0), (16, 30)):             # nothing Tushare-dependent on the session day
            self.assertIsNone(maintenance_attempt(at(hour, minute)))
        self.assertFalse(allowed_window("eod_history", at(10, 5)))
        calls = []
        budget = SimpleNamespace(new_calls=0)

        def bounded(source, scope, operation, *, limit):
            calls.append((source, scope["end_date"], limit))
            return {"status": "STORED", "batch": "b", "rows": 21}
        budget.call = bounded
        days = DAYS + ["2026-10-22", "2026-10-23"]
        with patch.object(stats, "research_products", return_value={CODE: 1}), \
             patch.object(stats.Path, "is_file", return_value=True), \
             patch.object(stats, "RequestLog", return_value=budget), \
             patch.object(stats, "_stored_window", return_value={CODE: {}}):
            result = stats.refresh(SimpleNamespace(ns="test"), "private", {"products": {CODE: {}}}, days, at(5, 10),
                                   symbols=[CODE], attempt="eod_history")
        self.assertEqual(result["attempt"], "eod_history")
        self.assertEqual(result["history_as_of"], "2026-10-22")
        # The previous session is the last day of the window, so 09:35 the same morning has T-20..T-1 stored.
        self.assertEqual({(source, end, limit) for source, end, limit in calls},
                         {("tushare:etf_statistics_daily", "20261022", 48), ("tushare:etf_statistics_adj", "20261022", 48)})
