from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch, Mock
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4
import json
import os
import unittest

from modules.strategy_hermes.stage2 import research_validation as v
from modules.strategy_hermes.stage2.forecast_contract import review_selection, validate_light, trading_decision
from modules.strategy_hermes.stage2.light_etf_evidence import aligned, focus_rows
from modules.strategy_hermes.stage2.light_rounds import LightRounds, light_tick
from modules.strategy_hermes.stage2.opportunity_scan import compute_scan, save_scan
from modules.strategy_hermes.stage2.penetration_collect import SharedPenetrationCollector
from modules.strategy_hermes.stage2.postgres import PostgresLedger
from modules.strategy_hermes.stage2.settings import Settings
from modules.strategy_hermes.stage2.shared_minutes import etf_units, coverage, time_bounds, collect_due, declare
from modules.strategy_hermes.stage2.research_queries import read
from tools.configure_octop_light import preserve_cron, build_bundle, cron_body

DAYS = ["2026-12-31","2027-01-04","2027-01-05","2027-01-06"]
DAY = DAYS[0]
SID = "kaipanla:801001"
ENV = os.getenv("STAGE2_TEST_ENV_FILE")


def sample():
    return dict(sector_id=SID, direction="RANGE", trend_stage="UNKNOWN", persistence="LOW",
                confidence="LOW", expected_horizon="M15", watch_etf=None, etf_direction="UNKNOWN",
                tracking="UNKNOWN", has_tradeable_etf=None, risk_flag="NONE", evidence_refs=["B0"],
                signal_note="无明确转弱信号")


class ResearchTests(unittest.TestCase):
    def test_end_of_day_horizons_are_measured_from_first_complete_minute(self):
        start, ends = v.windows(v.at(DAY,"14:50:27"),DAYS)
        self.assertEqual(start,v.at(DAY,"14:51"))
        for key, clock in (("M15","09:36"),("M30","09:51"),("M60","10:21")):
            self.assertEqual(ends[key],v.at(DAYS[1],clock))
        self.assertEqual(ends["D3_CLOSE"],v.at(DAYS[3],"15:00"))
        self.assertEqual(v.advance(v.at(DAY,"11:05"),30,DAYS),v.at(DAY,"13:05"))

    def test_chain_and_provisional(self):
        a,b,c = v.at(DAY,"14:51"),v.at(DAY,"15:00"),v.at(DAYS[1],"09:35")
        frames = {a:{SID:Decimal("0.01")}, b:{SID:Decimal("0.02")}, c:{SID:Decimal("-0.01")}}
        changes,_,temp = v.board_returns(frames,set(),a,c,DAYS)
        self.assertIn(SID,temp)
        self.assertAlmostEqual(changes[SID],Decimal("1.02")/Decimal("1.01")*Decimal("0.99")-1)
        self.assertEqual(v.score(changes[SID],"WEAKENING",Decimal("0"),True)["classification"],"TP")

    def test_focus_bounds_and_redaction(self):
        for n in (29,30,31):
            items = [dict(sector_id=str(i),category="MUST_KEEP") for i in range(n)]
            for pnl in ("-3","500"):
                rows,audit=focus_rows(items,False,dict(positions={"A":dict(sector="30",profit=pnl)}))
                self.assertEqual(rows,items[:30])
                self.assertEqual(audit["omitted"],[i["sector_id"] for i in items[30:]])
        from modules.strategy_hermes.stage2.light_rounds import _validate_observations
        self.assertEqual(len(_validate_observations("INTER_ROUND_WATCH",[sample()]*60)),60)
        with self.assertRaises(ValueError):
            _validate_observations("INTER_ROUND_WATCH",[sample()]*61)

    def test_retention(self):
        def item(r):
            return dict(facts=dict(board_return_ratio=r),current=[{}])
        evidence = {"weak":item("-1"),"a":item("0.1"),"b":item("0.2"),"c":item("0.3")}
        base, trial, removed = review_selection(evidence,{"a":{"member":True},"weak":{"member":True}},
            {"c"},fresh=set(),median=Decimal(0),mapped=set(),limit=2)
        self.assertEqual(base, trial)
        self.assertEqual(removed,["c"])
        self.assertNotIn("weak",trial[0])

    def test_late_risk_priority(self):
        items = [dict(sector_id=str(i),data_state="WEAKENING") for i in range(40)]
        rows,audit = focus_rows(items,True,dict(positions={"a":dict(sector="39")}))
        self.assertEqual(len(rows),30)
        self.assertEqual(rows[0]["sector_id"],"39")
        self.assertEqual(len(audit["omitted"]),10)

    def test_contract(self):
        ctx = dict(slot="14:50",focus_sectors=[dict(sector_id=SID,pairs=[],ref="B0",has_tradeable_etf=None)])
        validate_light([sample()],ctx)
        for change in (dict(direction="STRENGTHENING"),dict(watch_etf="123"),dict(evidence_refs=["B1"]),
                       dict(order_action="BUY"),dict(tracking="LAGGING")):
            with self.assertRaises(ValueError):
                validate_light([dict(sample(),**change)],ctx)
        with self.assertRaises(ValueError):
            validate_light([sample(), sample()],ctx)

    def test_forecast_isolation(self):
        base = dict(sector_id=SID,phase="NEW",evidence_refs=["B"])
        item = dict(base, forecast=dict(direction="STRENGTHENING",confidence="HIGH",expected_horizon="M60"))
        self.assertEqual(v.encode(trading_decision(item,{"forecast_version":"v1"})),v.encode(base))
        with self.assertRaises(ValueError):
            trading_decision(item,{})
        self.assertIn("forecast",item)

    def test_bounds_and_multiplier(self):
        collector = SharedPenetrationCollector(None,None)
        with patch.object(collector,"_headers",return_value={}), patch(
                "modules.strategy_hermes.stage2.penetration_collect.fetch",return_value={"data":{}}) as fetch:
            collector._fetch_klines_1m(["516350.SH"],DAY,etf=True)
            params = parse_qs(urlsplit(fetch.call_args.args[0].full_url).query)
            for key,value in time_bounds(DAY).items():
                self.assertEqual(params[key],[str(value)])
            collector._fetch_klines_1m(["516350.SH"],DAY,etf=True,universe=True)
            self.assertIn("intraday/universe?",fetch.call_args.args[0].full_url)
        for m in [1,100]:
            bar = dict(volume="50",amount=str(100*m),low="1.9",high="2.1")
            self.assertEqual(etf_units([bar])[1],m)
        self.assertIsNone(etf_units([])[1])
        self.assertIsNone(coverage([dict(bar_at=DAY+"T15:00")]))

    def test_trade_outcomes_do_not_infer_a_live_fill_from_an_unrelated_buy(self):
        from modules.strategy_hermes.stage2.research_queries import execution_trace
        code="510300.SH"
        fills=[dict(action="BUY",quantity=200,fee="1.2",order_id="a:"+code+":BUY")]
        account=dict(positions={code:dict(day=DAY,book=dict(realized="0",fills=fills))})
        live=dict(followed=set(),skipped={},buy_days={code:{DAY}})
        trace=execution_trace(account,live,"a",code)
        self.assertEqual(trace["sim_status"],"FILLED")
        self.assertEqual(trace["cycle_fees"],"1.2")
        self.assertIsNone(trace["follow_status"])
        live["followed"].add(trace["cycle_id"])
        self.assertEqual(execution_trace(account,live,"a",code)["follow_status"],"FOLLOWED")
        self.assertIsNone(execution_trace(account,live,"b",code)["sim_status"])

    def test_alignment(self):
        t=v.at(DAY,"10:05")
        self.assertEqual(aligned({"observed_at":DAY+"T10:03:00+08:00"},t,t),"OK")
        self.assertEqual(aligned({"observed_at":DAY+"T10:02:59+08:00"},t,t),"QUOTE_STALE")

    def test_preserve(self):
        from copy import deepcopy
        for fail,enabled in ((True,False),(False,False),(False,True)):
            bundle=build_bundle()
            agent=dict(system_prompt="old",config=dict(stock_native_rounds=True))
            jobs=[dict(cron_body(t,enabled or i!=2),id=i,prompt="old") for i,t in enumerate(bundle["tasks"])]
            def call(method,url,data=None):
                if url.endswith("/cron"):
                    return deepcopy(jobs)
                row=jobs[int(url[-1])] if "/cron/" in url else agent
                if method=="PATCH":
                    if fail and url.endswith("/2"):
                        raise RuntimeError("failure")
                    row.update(data)
                return deepcopy(row)
            client=Mock()
            client.call=call
            if fail:
                with self.assertRaises(RuntimeError):
                    preserve_cron(client,"expert",bundle)
                self.assertTrue(all(j["prompt"]=="old" for j in jobs))
            else:
                preserve_cron(client,"expert",bundle)
            self.assertEqual([j["enabled"] for j in jobs],[True,True,enabled,True])


@unittest.skipUnless(ENV,"requires test database")
class StoredTests(unittest.TestCase):
    def setUp(self):
        settings = Settings.read(ENV)
        self.ns = settings.redis_prefix+"rv:"+uuid4().hex[:12]
        self.store = PostgresLedger(replace(settings,namespace=self.ns),"FROZEN")
        self.store.migrate()
        self.addCleanup(self.clean)

    def clean(self):
        with self.store._connect() as c:
            for table in ("research_outcome_revisions","research_outcomes"):
                c.execute("DELETE FROM "+table+" WHERE forecast_id IN (SELECT id FROM research_forecasts WHERE ns=%s)",(self.ns,))
            for table in ("research_forecasts","research_round_metrics","native_light_round_jobs","opportunity_scans",
                          "shared_minute_demands","shared_minute_batches","stk_pen_outbox","stk_pen_observations"):
                c.execute("DELETE FROM "+table+" WHERE ns=%s",(self.ns,))

    @patch.dict(os.environ,HERMES_LIGHT_EVIDENCE_VERSION="v2",HERMES_RESEARCH_VALIDATION="on")
    def test_lifecycle(self):
        with TemporaryDirectory() as temp:
            f=Path(temp,"calendar.json")
            f.write_text(json.dumps(dict(schema_version="hotspot_trade_calendar_v1",source="quant.trade_calendar",
                exchange="SSE",range_start=DAY,range_end=DAY,days={DAY:True})))
            queue=LightRounds(self.store,f)
            stamp=DAY+"T10:05:00+08:00"
            with self.store._connect() as c:
                save_scan(c,compute_scan(ns=self.ns,trade_date=DAY,source_minute="10:05",source_at=stamp,
                    boards={SID:dict(observed_at=stamp,return_ratio="0.02")}))
            run=queue.prepare("10:05",now=stamp)["run_id"]
            ready=light_tick(queue)
            self.assertNotIn("_audit",ready["context"])
            self.assertEqual(queue.submit(run,[sample()])["state"],"RECORDED")
            self.assertEqual(queue.submit(run,[sample()])["state"],"RECORDED")
            with self.store._connect() as c:
                c.execute("UPDATE native_light_round_jobs SET updated_at=%s WHERE ns=%s",(stamp,self.ns))
            v.project(self.store,DAYS,"light")
            v.evaluate_run(self.store,run,DAYS,max(v.at(DAY,"16:00"),v.datetime.now(v.CHINA)))
            for view in ("matrix","samples","reviews","performance","outcomes"):
                result=read(self.store,view,{"start":[DAY],"end":[DAY],"window":["M15"]})
                if view!="reviews":
                    self.assertEqual(len(result["rows"]),1)
            with self.store._connect() as c:
                fid=c.execute("SELECT id FROM research_forecasts WHERE ns=%s",(self.ns,)).fetchone()[0]
                for state in ("PROVISIONAL","FINAL","FINAL"):
                    v.save_outcome(c,fid,"M15",state,v.at(DAY,"10:21"),dict(gain="0.1"))
                self.assertEqual(c.execute("SELECT count(*) FROM research_outcome_revisions WHERE forecast_id=%s AND window_code='M15'",(fid,)).fetchone()[0],3)
                stale=queue.prepare("11:05",now=DAY+"T11:05:00+08:00")["run_id"]
                c.execute("UPDATE native_light_round_jobs SET expires_at=now() WHERE run_id=%s",(stale,))
                light_tick(queue)
                self.assertEqual(c.execute("SELECT state FROM native_light_round_jobs WHERE run_id=%s",(stale,)).fetchone()[0],"FAILED")

    @patch.dict(os.environ,HERMES_LIGHT_ROUNDS="on")
    def test_review_cutoff_and_replay(self):
        from modules.strategy_hermes.stage2.native_rounds import _read_inter_round_watch
        for n in (19,20,21):
            with self.store._connect() as c:
                c.execute("""INSERT INTO native_light_round_jobs(ns,run_id,trade_date,slot,mode,state,
                    observations,updated_at) VALUES(%s,%s,%s,'10:05','INTER_ROUND_WATCH','RECORDED',%s,%s)
                    ON CONFLICT(ns,trade_date,slot) DO UPDATE SET observations=excluded.observations""",
                    (self.ns,str(uuid4()),DAY,v.encode([dict(sample(),sector_id=str(i)) for i in range(n)]),v.at(DAY,"10:08")))
            result=_read_inter_round_watch(self.store,DAY,v.at(DAY,"10:35"))
            self.assertEqual([r["sector_id"] for r in result["observations"]],[str(i) for i in range(min(n,20))])
            self.assertEqual(result["omitted_count"],max(0,n-20))
            self.assertIsNone(_read_inter_round_watch(self.store,DAY,v.at(DAY,"10:07")))

    def test_suspend_affects_only_research_and_reactivation_is_idempotent(self):
        from modules.strategy_hermes.stage2.shared_minutes import suspend_research
        with self.store._connect() as c:
            for consumer in ("research","other"):
                declare(c,self.ns,DAY,["510300.SH"],consumer)
            suspend_research(self.store)
            self.assertEqual(dict(c.execute("SELECT consumer,state FROM shared_minute_demands WHERE ns=%s",(self.ns,)).fetchall()),
                             {"research":"CANCELLED","other":"PENDING"})
            declare(c,self.ns,DAY,["510300.SH"])
            self.assertEqual(c.execute("SELECT count(*) FROM shared_minute_demands WHERE ns=%s AND state='PENDING'",(self.ns,)).fetchone()[0],2)

    def test_shared_consumers(self):
        collector=SharedPenetrationCollector(self.store,None)
        with self.store._connect() as c:
            for name in ("consumer1","consumer2"):
                declare(c,self.ns,DAY,["516350.SH","510300.SH"],name)
        with patch.object(collector,"_fetch_klines_1m",return_value=("batch",[])) as fetch:
            collect_due(collector,DAY,lambda: False)
            collect_due(collector,DAY,lambda: False)
            self.assertEqual(fetch.call_count,1)
            self.assertTrue(fetch.call_args.kwargs["universe"])

    @patch.dict(os.environ,HERMES_RESEARCH_VALIDATION="on")
    def test_denied_universe_repair_and_reuse(self):
        codes = ["510300.SH","516350.SH"]
        collector = SharedPenetrationCollector(self.store,None)
        stamps = [int(v.at(DAY,f"{m//60:02}:{m%60:02}").timestamp()*1000)
                  for m in [570,*range(571,691),*range(781,901)]]
        sample_bar = dict(timestamp=stamps,open=[1]*241,close=[1]*241,high=[1.01]*241,
                          low=[0.99]*241,amount=[10000]*241,volume=[100]*241)
        response = {"data":dict.fromkeys(codes,sample_bar)}
        self.check_repair(collector,codes,response)

    def check_repair(self,collector,codes,response):
        with self.store._connect() as c:
            declare(c,self.ns,DAY,codes)
        denied=RuntimeError()
        denied.details={"http_status":403}
        with patch.object(collector,"_headers",return_value={}), patch(
                "modules.strategy_hermes.stage2.penetration_collect.fetch",side_effect=[denied,response]) as fetch:
            collect_due(collector,DAY,lambda: False)
            collect_due(collector,DAY,lambda: False)
            with self.store._connect() as c:
                declare(c,self.ns,DAY,codes,"other")
            collect_due(collector,DAY,lambda: False)
            self.assertEqual(fetch.call_count,2)
            self.assertIn("/klines/batch?",fetch.call_args.args[0].full_url)
        with self.store._connect() as c:
            self.assertEqual(c.execute("SELECT count(*) FROM shared_minute_demands WHERE ns=%s AND state='DONE'",(self.ns,)).fetchone()[0],4)
            self.assertEqual(c.execute("SELECT count(*) FROM stk_pen_outbox WHERE ns=%s",(self.ns,)).fetchone()[0],1)
            self.assertEqual(c.execute("SELECT count(*) FROM stk_pen_observations WHERE ns=%s AND unit='CNY_ETF_LOT_100'",(self.ns,)).fetchone()[0],2)
            run=str(uuid4())
            for code in codes:
                c.execute("""INSERT INTO research_forecasts(ns,kind,run_id,trade_date,slot,sector_id,
                    target_kind,target_key,schema_version,submitted_at,regime,body)
                    VALUES (%s,'light',%s,%s,'10:05',%s,'etf',%s,'light-observation-v2',%s,'UNKNOWN',%s)""",
                    (self.ns,run,DAY,SID,code,v.at(DAY,"10:05:30"),v.encode(dict(
                        horizon="M30",direction="RANGE",pool=codes))))
        factors={code:[dict(trade_date=DAY,adj_factor="1",batch="test")] for code in codes}
        with patch("modules.strategy_hermes.stage2.etf_statistics.stored_rows",return_value=({},factors)):
            for _ in range(2):
                v.evaluate_run(self.store,run,DAYS,max(v.at(DAY,"16:00"),v.datetime.now(v.CHINA)))
        filters={"start":[DAY],"end":[DAY],"target":["etf"],"cohort":["first"]}
        rows=read(self.store,"outcomes",filters)["rows"]
        self.assertEqual(len(rows),2)
        for row in rows:
            self.assertEqual(row["state"],"FINAL")
            self.assertFalse(row["path_gap"])
            self.assertEqual(row["revision"],1)
        matrix=read(self.store,"matrix",filters)["rows"][0]
        self.assertEqual(matrix["coverage"],1)
        self.assertEqual(matrix["valid"],2)
        self.assertEqual(matrix["valid_days"],1)
        self.assertIsNone(matrix["day_ci95"])
        self.assertEqual(Decimal(matrix["equal_sector"]),Decimal(matrix["mean_return"]))
        from modules.strategy_hermes.stage2.research_queries import spreadsheet
        from io import BytesIO
        from zipfile import ZipFile
        download=spreadsheet("matrix",read(self.store,"matrix",filters),filters)
        with ZipFile(BytesIO(download.payload)) as file:
            self.assertIn("研判验证",file.read("xl/workbook.xml").decode())
            self.assertIn("xl/worksheets/sheet2.xml",file.namelist())
        self.assertIsNone(matrix["accuracy"])
        self.assertIsNotNone(matrix["positive"])
        self.assertEqual(read(self.store,"matrix",dict(filters,time_group=["period"]))["rows"][0]["slot"],"早盘")
        self.assertEqual(read(self.store,"execution",filters)["rows"],[])
        closing=dict(filters,window=["CLOSE"])
        self.assertEqual(read(self.store,"matrix",closing)["rows"][0]["provisional"],2)
        daily={code:[dict(trade_date=DAY,open_cny="1",close_cny="1.01",batch="daily")] for code in codes}
        with patch("modules.strategy_hermes.stage2.etf_statistics.stored_rows",return_value=(daily,factors)):
            v.evaluate_run(self.store,run,DAYS,max(v.at(DAY,"16:00"),v.datetime.now(v.CHINA)))
        close=read(self.store,"outcomes",closing)["rows"][0]
        self.assertEqual(close["state"],"FINAL")
        self.assertEqual(close["revision"],2)
