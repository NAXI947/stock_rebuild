"""Forward-only paper accounting, ordered decisions, data reuse and replay isolation."""
from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal as D
import json
import os
from unittest import TestCase, skipUnless
from unittest.mock import patch
from uuid import uuid4

from modules.stock_penetration.dual_account import account, balances, decide, place, settle, units, position_exit
from modules.stock_penetration.dual_rank import POLICY, BULL, RANGE, BEAR, rank, order, pool, shortlist, window
from modules.stock_penetration.dual_service import config, risk_reason
from modules.stock_penetration.dual_view import compare, read
from modules.stock_penetration.exit_thresholds import template
from modules.strategy_hermes.stage2.dual_collect import FrameBatch
from modules.strategy_hermes.stage2.penetration_collect import SharedPenetrationCollector
from modules.strategy_hermes.stage2.postgres import PostgresLedger
from modules.strategy_hermes.stage2.settings import Settings

T = datetime.fromisoformat("2026-12-25T09:41:00+08:00")
DAY = T.date().isoformat()
A,B = "601398.SH","600256.SH"


def stamp(seconds=0):
    return (T+timedelta(seconds=seconds)).isoformat()


def obs(seconds=0,**payload):
    return dict(source=stamp(seconds),received=stamp(seconds),available=stamp(seconds),
                payload=payload,quality="VALID",batch=str(seconds))


def book(sec,px="8.94",qty=4000):
    return obs(sec,unit="SHARES",ask_prices=[px],bid_prices=[str(D(px)-D(".01"))],
               ask_quantities=[qty],bid_quantities=[qty])


def frame(sec=0):
    report = dict(id="r",cutoff=stamp(-350),seen=stamp(-5),planned=stamp(-351),updated=stamp(-6),ranked=stamp(-5))
    rule = dict(tick_size=".01",limit_up="10",limit_down="7")
    return dict(now=T+timedelta(seconds=sec),deadline=T+timedelta(seconds=25),policy=POLICY[RANGE],
                regime=RANGE,version="v",experiment="x",parameters=template(),report=report,enabled=True,
                risk=None,halt={},fallback=False,quotes={},selected={A,B},next_day="2026-12-28",
                books={A:book(sec),B:book(sec,"8.31")},rules={A:rule,B:rule})


def row(code=A):
    px = "8.94" if code==A else "8.31"
    return dict(code=code,sector=code,board="MAINBOARD",etf="e",depth=4000,ask=px,last=px,
                q_at=stamp(),b_at=stamp(),p0=px,prior=str(D(px)-D(".1")),gain="1",W="90",
                weight=".11",book="first",PURE_rank=1,FUSED_rank=1,base_ok=True,reason=None,
                PURE="86" if code==A else "84",FUSED="79" if code==A else "85",right_status="READY",right="65",
                E="86",F="79",adv5="500",b0="1",floor=67)


class Ranking(TestCase):
    def test_stock_thresholds_and_shared_observers(self):
        from modules.stock_penetration.dual_rank import parent_gate, OBSERVERS
        from modules.stock_penetration.dual_service import observe_caps, observer_accounts, daily_trial
        stock=dict(row(),report_prev="1",b0="1.021",report_high="1.023",gate="SKIP_CHASE_DAY_GAIN",W="100")
        self.assertIsNone(parent_gate(stock,BEAR,"2.5"))
        self.assertEqual(parent_gate(stock,RANGE,"2.5"),"SKIP_CHASE_DAY_GAIN")
        self.assertEqual(parent_gate(dict(stock,report_high="1.025"),BEAR,"2.5"),"STOCK_PARENT_HIGH")
        self.assertEqual(parent_gate(dict(stock,b0="1.025"),BEAR,"2.5"),"STOCK_PARENT_GAIN")
        self.assertEqual(parent_gate(dict(stock,report_high=None),BEAR,"2.5"),"PARENT_FACTS_MISSING")
        self.assertEqual(parent_gate(dict(stock,gate="SKIP_ENTRY_FACTS"),BEAR,"3"),"SKIP_ENTRY_FACTS")
        main={t:account() for t in ("PURE","FUSED")}
        observers=observer_accounts(main,"paper")
        self.assertFalse(observer_accounts(main,"observe"))
        stock.update(b0="1.028",report_high="1.028")
        for sec in (0,5,10):
            f=frame(sec)
            f.update(regime=BEAR,policy=POLICY[BEAR],blocked={},quotes={
                A:obs(sec,price_cny="8.94",pre_close_cny="8.60",high_cny="8.94",low_cny="8",
                      volume_shares="100",amount_cny="870"),
                "e":obs(sec,price_cny="1.028",pre_close_cny="1")})
            outputs=observe_caps(observers,f,{A:stock},False,{cap:{A} for cap in OBSERVERS})
            self.assertEqual(outputs["2.75"]["PURE"]["events"],[])
            trial=observers["3.0"]["PURE"]
            stats=daily_trial(trial,DAY,"3.0",outputs["3.0"]["PURE"]["events"])
        self.assertEqual((stats["submitted"],stats["filled"]),(1,1))
        self.assertIn(A,trial["positions"])
        self.assertFalse(main["PURE"]["positions"])
        self.assertEqual(main["PURE"]["cash"],"50000")
        self.assertEqual(trial["positions"][A]["entry_cap"],"3.0")

    def test_partial_and_cross_day_exit_per_entry_cap(self):
        from modules.stock_penetration.dual_service import daily_trial
        from modules.stock_penetration.dual_rank import ENTRY_VERSION
        a=account()
        buy=dict(order="buy1",side="BUY",entry_cap="2.75",entry_version=ENTRY_VERSION,fee="1")
        first=daily_trial(a,DAY,"2.75",[dict(buy,kind=k) for k in ("SUBMIT","PARTIAL","FILL")])
        self.assertEqual(first,dict(submitted=1,filled=1,sells=0,pnl="0",fees="2"))
        sell=dict(buy,side="SELL",order="sell1",kind="PARTIAL",pnl="-3")
        second=daily_trial(a,"2026-12-28","2.75",[sell,dict(sell,kind="FILL",pnl="5"),dict(sell,entry_cap="3.0")])
        self.assertEqual(second,dict(submitted=0,filled=0,sells=2,pnl="2",fees="2"))

    def test_parallel_depth_rules_and_quote_refresh(self):
        from threading import Barrier
        from unittest.mock import MagicMock
        collector=MagicMock()
        collector.ledger.ns="parallel"
        batch=FrameBatch(collector,T,"frame",T+timedelta(seconds=10),lambda:False,clock=lambda:T)
        rendezvous=Barrier(2,timeout=5)
        def fetch(lane,dataset,symbols,starts):
            self.assertIs(lane.log,batch.log)
            rendezvous.wait()
            lane.stats.setdefault("bounds",{})[dataset]={}
            lane.diag_required[dataset]=sorted(symbols)
            return {dataset:symbols}
        with patch.object(FrameBatch,"fetch",fetch):
            self.assertEqual(batch.books_and_rules({A},{B},{}),({"DEPTH":{A}},{"INSTRUMENT":{A,B}}))
        self.assertEqual(set(batch.diag_required),{"DEPTH","INSTRUMENT"})
        batch.stats["bounds"]["QUOTE"]=dict(starts={A:stamp(-20),B:stamp(-20)})
        with patch.object(batch,"_share",return_value=[]) as share, patch.object(batch,"read",return_value={
                "QUOTE":{A:obs(-1),B:obs(-8)}}):
            result=batch.refresh_quotes({A:obs(-11),B:obs(-2)})
            share.assert_called_once_with("QUOTE",[A],wait=0)
        self.assertEqual((result[A]["source"],result[B]["source"]),(stamp(-1),stamp(-2)))
        self.assertEqual(batch.stats["refreshed"],1)
        collector._fetch_quotes.assert_not_called()

    def test_parent_uses_existing_stock_request_only(self):
        from unittest.mock import MagicMock
        from modules.strategy_hermes.stage2 import dual_collect
        collector=MagicMock()
        collector.ledger.ns="piggyback"
        etf="512480.SH"
        with patch.object(dual_collect,"uses_live_etf_feed",return_value=True), patch.object(
                dual_collect,"in_flight",return_value=False):
            for stocks,expected in ((set(),set()),({A},{A,etf}),({str(i) for i in range(100)},{str(i) for i in range(100)})):
                batch=FrameBatch(collector,T,"frame",T+timedelta(seconds=10),lambda:False,clock=lambda:T)
                batch.read=MagicMock(return_value={"QUOTE":{}})
                batch._share=MagicMock(return_value=[])
                batch.log=MagicMock()
                wanted=stocks|{etf}
                batch.fetch("QUOTE",wanted,{s:T-timedelta(seconds=10) for s in wanted},{etf})
                self.assertEqual(batch.log.call.call_count,int(bool(expected)))
                if expected:
                    self.assertEqual(set(batch.log.call.call_args.args[1]["codes"]),expected)

    def test_weight_primary_tie_and_missing_right(self):
        a=row()
        stocks=pool([dict(a,priority=5,etf="z"),dict(a,priority=1,etf="e"),
                     dict(a,priority=1,etf="f",weight=".09")])
        self.assertEqual(stocks[A]["etf"],"e")
        self.assertEqual(stocks[A]["sources"],["e","f","z"])
        stocks[A].update(right_status="MISSING",W=100,right="99")
        q={A:obs(price_cny="8.94",pre_close_cny="8.84",high_cny="8.94",low_cny="8",
                 volume_shares="100",amount_cny="870"),"e":obs(price_cny="1",pre_close_cny=".995")}
        def run(regime,sec=0,before=None,fallback=False):
            return rank(stocks,q,frame(sec)["now"],frame()["report"],regime,fallback,before or {},{})[A]
        first=run(RANGE)
        self.assertEqual((first["reason"],first["floor"],D(first["L"])),("WAIT_SECOND",67,50))
        self.assertEqual(D(first["E"]),D("75"))
        self.assertEqual(D(first["F"]),D("67.5"))
        self.assertEqual((run(BULL)["floor"],run(BEAR)["floor"],run(RANGE,fallback=True)["floor"]),(64,72,72))
        self.assertEqual(run(RANGE,5,{A:first})["reason"],"WAIT_SECOND")
        for item in q.values():
            item.update(source=stamp(5),received=stamp(5),available=stamp(5))
        self.assertIsNone(run(RANGE,5,{A:first})["reason"])
        self.assertEqual(run(RANGE,16,{A:first})["reason"],"QUOTE_STALE")
        q[A].update(available=stamp(6))
        self.assertEqual(run(RANGE,5,{A:first})["reason"],"QUOTE_STALE")

    def test_retries_and_spent_intents_do_not_displace_backups(self):
        accounts={t:account() for t in ("PURE","FUSED")}
        rows={str(i):dict(row(),code=str(i),sector=str(i),PURE=100-i,FUSED=100-i) for i in range(8)}
        for a in accounts.values():
            a["tried"]=["r:0"]
        picks=shortlist(rows,accounts,1,{"1":{"misses":2}},report_id="r")
        self.assertEqual(picks,["2","3","4","5","6"])
        again=shortlist(rows,accounts,1,report_id="new")
        self.assertEqual(again,["0","1","2","3","4"])

    def test_window_order_and_risk(self):
        r=frame()["report"]
        self.assertEqual(window(r),T+timedelta(seconds=25))
        self.assertIsNone(window(dict(r,updated=stamp(-68))))
        self.assertIsNone(window(dict(r,planned=stamp(-606))))
        self.assertEqual(order([row(),row(B)],"PURE")[0]["code"],A)
        self.assertEqual(order([row(),row(B)],"FUSED")[0]["code"],B)
        self.assertEqual(risk_reason(dict(trade_date=DAY,state="RED"),T),"RED")
        self.assertEqual(risk_reason({},T),"RISK_STALE")
        with patch.dict(os.environ,STK_DUAL_MODE="invalid"):
            self.assertEqual(config()[0],"off")


class Journal(TestCase):
    def start(self):
        a=account()
        a["day"]=DAY
        e=place(a,row(),frame(),"PURE")
        self.assertEqual((e["left"],D(e["locked"])),(600,D(5369)))
        return a

    def test_monitor_keeps_parent_even_for_unfilled_and_legacy_sell(self):
        from modules.stock_penetration.dual_service import parent_symbols, parent_mark
        a=self.start()
        self.assertEqual(parent_symbols({"PURE":a,"FUSED":account()}),{"e"})
        f=frame(5)
        f["report"]=None
        f["books"][A]=book(5,"8.93",400)
        partial=settle(a,f)[0]
        self.assertEqual((partial["kind"],partial["etf"]),("PARTIAL","e"))
        self.assertEqual(parent_mark("e",None,f["now"])["etf_missing"],"NO_QUOTE")
        for sec in (-10,6):
            self.assertIsNone(parent_mark("e",obs(sec,price_cny="1.33"),f["now"])["etf_price"])
        mark=parent_mark("e",obs(2,price_cny="1.33"),f["now"])
        self.assertEqual((mark["etf_price"],mark["etf_quote_at"]),("1.33",stamp(2)))
        self.assertEqual(settle(a,frame(10))[0]["kind"],"CANCEL")
        sec=3*86400
        sell=frame(sec)
        sell["quotes"][A]=obs(sec,price_cny="8.20")
        self.assertEqual(settle(a,sell)[0]["etf"],"e")
        del a["orders"][A]["etf"]
        self.assertEqual(parent_symbols({"PURE":a}),{"e"})
        event=settle(a,frame(sec+5))[0]
        self.assertEqual(event["etf"],"e")
        self.assertFalse(a["positions"])

    def test_monitor_shared_parent_keeps_vendor_time_and_failure_isolated(self):
        from unittest.mock import MagicMock
        from modules.stock_penetration.dual_service import explain_fills
        accounts={"PURE":self.start()}
        f=dict(frame(5),report=None)
        result={"PURE":settle(accounts["PURE"],f)}
        before=balances(accounts["PURE"])
        live=dict(received_at=stamp(4),snapshot_id="etf-observed",
                  quotes={"e":dict(price_cny="1.01",observed_at=stamp(3))})
        conn=MagicMock()
        with patch("modules.stock_penetration.dual_service.read_snapshot",return_value=live):
            summary={}
            explain_fills(conn,"test",f,accounts,result,summary)
            e=result["PURE"][0]
            self.assertEqual((e["etf_price"],e["etf_quote_at"],e["etf_quote_source"]),("1.01",stamp(3),"etf-live"))
            self.assertEqual(summary["parent_gaps"],0)
        import psycopg
        with patch("modules.stock_penetration.dual_service.read_snapshot",side_effect=psycopg.errors.QueryCanceled()):
            summary={}
            explain_fills(conn,"test",f,accounts,result,summary)
            self.assertEqual(summary["parent_gaps"],1)
            self.assertIsNone(result["PURE"][0]["etf_price"])
            self.assertEqual(balances(accounts["PURE"]),before)

    def test_equal_cash_one_seat_and_regime_caps(self):
        acc={t:account() for t in ("PURE","FUSED")}
        f=frame()
        f.update(fallback=True)
        events=decide(acc,{A:row(),B:row(B)},f)
        self.assertEqual(f["reference"],dict(PURE=A,FUSED=B))
        self.assertEqual([len(e) for e in events.values()],[1,1])
        self.assertEqual((events["PURE"][0]["code"],events["FUSED"][0]["code"]),(A,B))
        self.assertEqual(events["PURE"][0]["left"],300)
        self.assertEqual(units("STAR",199),0)
        self.assertEqual(units("STAR",201),201)
        acc["PURE"]["cash"]="1"
        self.assertEqual(acc["FUSED"]["cash"],"50000")

    def test_observe_only_and_post_latency_budget(self):
        f=frame()
        f["enabled"]=False
        acc={t:account() for t in ("PURE","FUSED")}
        rows={A:row(),B:row(B)}
        self.assertEqual(decide(acc,rows,f),{"PURE":[],"FUSED":[]})
        self.assertEqual(rows[A]["PURE_reason"],"OBSERVE")
        self.assertEqual(f["probes"]["FUSED"]["single"]["code"],B)
        self.assertFalse(acc["PURE"]["orders"])
        f=frame()
        f["report"]["cutoff"]=stamp(-480.01)
        ev=place(account(),row(),f,"PURE")
        self.assertEqual((ev["left"],ev["delay"]),(300,481))

    def test_restart_freshness_partial_expire(self):
        a=self.start()
        self.assertEqual(settle(a,frame()),[])
        f=frame(5)
        f["books"][A]=book(5,"8.93",400)
        e=settle(a,f)[0]
        self.assertEqual((e["kind"],e["remaining"],e["quantity"]),("PARTIAL",400,200))
        a=json.loads(json.dumps(a))
        self.assertEqual(settle(a,f),[])
        self.assertEqual(settle(a,frame(10))[0]["kind"],"CANCEL")
        self.assertEqual(a["positions"][A]["qty"],200)
        self.assertEqual(D(balances(a)["locked"]),0)
        self.assertEqual(D(a["cash"])+D(a["positions"][A]["invested"]),50000)
        self.assertEqual(place(a,row(),frame(11),"PURE"),"ALREADY_USED")

    def test_red_drain_and_replacement(self):
        for kwargs in (dict(risk="RED"),dict(enabled=False),dict(halt={A:"HALTED"})):
            a=self.start()
            self.assertEqual(settle(a,dict(frame(5),**kwargs))[0]["kind"],"CANCEL")
            self.assertEqual(D(balances(a)["free"]),50000)
        a=self.start()
        f=frame(5)
        f["books"][A]=book(5,"8.95")
        self.assertEqual(settle(a,f),[])
        cancel=settle(a,frame(10))[0]
        b=place(a,row(B),frame(11),"PURE")
        self.assertEqual((b["replacement"],b["left"],D(b["locked"])),(cancel["order"],700,5822))
        self.assertEqual(place(a,row(),frame(11),"PURE"),"ALREADY_USED")

    def test_t1_stop_new_bid_and_cash(self):
        a=self.start()
        f=frame(5)
        f["quotes"][A]=obs(5,price_cny="8.21")
        settle(a,f)
        self.assertFalse(a["orders"])
        sec=3*86400
        f=frame(sec)
        f["quotes"][A]=obs(sec,price_cny="8.21")
        self.assertEqual(settle(a,f)[0]["reason"],"HARD_STOP")
        self.assertEqual(settle(a,f),[])
        g=frame(sec+5)
        g["books"][A]=book(sec+5,"8.21",0)
        self.assertEqual(settle(a,g),[])
        h=frame(sec+10)
        h["books"][A]=book(sec+10,"8.21")
        self.assertEqual(settle(a,h)[0]["price"],"8.20")
        self.assertEqual(D(a["cash"]),50000+D(a["realized"]))
        self.assertFalse(a["positions"])

    def test_next_minute_protection(self):
        a=self.start()
        settle(a,frame(5))
        p=a["positions"][A]
        sec=3*86400
        for i,px in [(0,"9.5"),(5,"9.16")]:
            position_exit(p,obs(sec+i,price_cny=px),{},frame(sec+i)["now"])
        self.assertNotIn("exit",p)
        position_exit(p,obs(sec+60,price_cny="9.16"),{},frame(sec+60)["now"])
        self.assertEqual(p["exit"],"TRAILING_STOP_T2")

    def test_no_hindsight_or_reusing_a_partial_book(self):
        from modules.stock_penetration.dual_review import simulate
        order=dict(code=A,sector="s",limit="8.94",left=600,board="MAINBOARD",
                   sent=stamp(),expires=stamp(10))
        def quote(i,j,px="8.93"):
            tick=dict(source=stamp(j),ask=px,depth=400,blocked=False)
            return (T+timedelta(seconds=i),None,{A:tick})
        self.assertIsNone(simulate(order,[quote(0,0),quote(5,6),quote(10,10)])["value"])
        self.assertEqual(simulate(order,[quote(5,5),quote(6,5),quote(7,7,"8.95")])["qty"],200)

    def test_only_closed_paired_days_and_pending_valuation(self):
        data={i:dict(PURE=dict(nav="50000",fees="0",closed=True,mode="paper"),
                     FUSED=dict(nav=str(50100+100*i),fees="5",closed=True,mode="paper")) for i in range(60)}
        data[59]["FUSED"]["closed"]=False
        self.assertEqual(compare(data,30)["days"],59)
        data[59]["FUSED"]["closed"]=True
        self.assertEqual(compare(data,30)["verdict"],"FUSED_REVIEW")
        data[59]["FUSED"]["stale"]=[A]
        self.assertEqual(compare(data,30)["verdict"],"STALE_NAV")


@skipUnless(os.environ.get("STAGE2_TEST_ENV_FILE"),"isolated PG required")
class Batch(TestCase):
    def test_reuse_committed_stock_and_live_etf_after_restart(self):
        settings=Settings.read(os.environ["STAGE2_TEST_ENV_FILE"])
        self.assertEqual(settings.env,"test")
        ns=settings.redis_prefix+"dual:"+uuid4().hex[:12]
        ledger=PostgresLedger(replace(settings,namespace=ns),"FROZEN")
        ledger.migrate()
        collector=SharedPenetrationCollector(ledger,ns)
        etf="510230.SH"
        fields=dict(observed_at=stamp(),price_cny="8.93",pre_close_cny="8.83")
        snap=dict(snapshot_id="live",trade_date=DAY,observed_at=stamp(),received_at=stamp(),quotes={etf:fields})
        try:
            with ledger._connect() as conn,conn.transaction():
                conn.execute("INSERT INTO snapshot_state VALUES(%s,'etf-live',%s,0,%s)",(ns,T,json.dumps(snap)))
                conn.execute("""INSERT INTO supplier_market_batches VALUES
                    (%s,'tickflow','stock_quotes',%s,%s,%s,1,%s)""",
                    (ns,json.dumps(dict(trade_date=DAY)),T,T,json.dumps(dict(quotes={A:fields}))))
            with patch.object(ledger,"origin","LIVE"),patch.object(collector,"_fetch_quotes") as fn:
                batch=FrameBatch(collector,T,"restart",T+timedelta(seconds=30),lambda:False,clock=lambda:T)
                rows=batch.fetch("QUOTE",{A,etf},{s:T-timedelta(seconds=2) for s in (A,etf)},{etf})
                fn.assert_not_called()
                self.assertEqual((rows[etf]["batch"],rows[A]["batch"]),("live",ns))
                self.assertEqual(batch.stats["shared"]["QUOTE"],2)
        finally:
            with ledger._connect() as conn,conn.transaction():
                for table in ("stk_pen_outbox","stk_pen_observations","snapshot_state"):
                    conn.execute("DELETE FROM "+table+" WHERE ns=%s",(ns,))
                conn.execute("DELETE FROM supplier_market_batches WHERE batch_id=%s",(ns,))

    def test_inflight_snapshot_and_partial_cache_reuse(self):
        from modules.strategy_hermes.stage2 import feed_reuse
        from threading import Event,Thread
        settings=Settings.read(os.environ["STAGE2_TEST_ENV_FILE"])
        self.assertEqual(settings.env,"test")
        ns=settings.redis_prefix+"dual:"+uuid4().hex[:12]
        ledger=PostgresLedger(replace(settings,namespace=ns),"FROZEN")
        ledger.migrate()
        collector=SharedPenetrationCollector(ledger,ns)
        calls=[]
        def fetch_quote(codes,day,**kw):
            calls.append(codes)
            raise TimeoutError()
        collector._fetch_quotes=fetch_quote
        batch=FrameBatch(collector,T,"first",T+timedelta(seconds=30),lambda:False,clock=lambda:T)
        raw={"data":[dict(symbol=A,last_price="8.93",prev_close="8.83",timestamp=int(T.timestamp()*1000),volume=40)]}
        ready,release=Event(),Event()
        def produce():
            ready.set()
            release.wait(3)
            return raw
        try:
            with patch.dict(os.environ,STK_DUAL_MODE="observe"),patch.object(feed_reuse,"datetime") as clock:
                clock.now.return_value=T
                t=Thread(target=feed_reuse.observe,args=(ns,"STOCK",produce))
                t.start()
                try:
                    self.assertTrue(ready.wait(2))
                    self.assertTrue(feed_reuse.in_flight(ns,"STOCK"))
                    batch.fetch("QUOTE",{A},{A:T-timedelta(seconds=5)})
                    self.assertEqual(calls,[])
                    self.assertIn("STOCK:IN_FLIGHT",batch.stats["errors"])
                finally:
                    release.set()
                    t.join(4)
                self.assertFalse(t.is_alive())
                starts={s:T-timedelta(seconds=5) for s in (A,B)}
                quotes=batch.fetch("QUOTE",{A,B},starts)
                self.assertEqual(quotes[A]["payload"]["volume_shares"],"4000")
                self.assertEqual(batch.stats["shared"]["QUOTE"],1)
                self.assertEqual(calls,[[B]])
                batch.fetch("QUOTE",{A,B},starts)
                self.assertEqual(batch.stats["cached"]["QUOTE"],1)
                self.assertEqual(calls,[[B]])
                with ledger._connect() as conn:
                    batch.receipts(conn)
                self.assertEqual(batch.stats["calls"],{"QUOTE":1})
                self.assertEqual(batch.stats["requests"][0]["status"],"FAILED")
                self.assertEqual(batch.stats["requests"][0]["codes"],[B])
        finally:
            with ledger._connect() as conn:
                conn.execute("DELETE FROM collection_requests WHERE run_key=%s",(batch.log.run_key,))
                conn.execute("DELETE FROM stk_pen_outbox WHERE ns=%s",(ns,))
                conn.execute("DELETE FROM stk_pen_observations WHERE ns=%s",(ns,))

    def test_101_union_budget_and_repeat(self):
        settings=Settings.read(os.environ["STAGE2_TEST_ENV_FILE"])
        self.assertEqual(settings.env,"test")
        ns=settings.redis_prefix+"dual:"+uuid4().hex[:12]
        ledger=PostgresLedger(replace(settings,namespace=ns),"FROZEN")
        ledger.migrate()
        collector=SharedPenetrationCollector(ledger,None)
        codes={str(600000+i)+".SH" for i in range(101)}
        starts={s:T-timedelta(seconds=5) for s in codes}
        calls=[]
        def fake(dataset):
            def run(batch,day,**kwargs):
                calls.append((dataset,len(batch)))
                return "batch"+str(len(calls)),[]
            return run
        collector._fetch_quotes=fake("QUOTE")
        collector._fetch_depth=fake("DEPTH")
        collector._fetch_instruments=fake("INSTRUMENT")
        batch=FrameBatch(collector,T,"first",T+timedelta(seconds=30),lambda:False,clock=lambda:T)
        try:
            for i in range(2):
                for k in ("QUOTE","DEPTH","INSTRUMENT"):
                    batch.fetch(k,codes,starts)
            self.assertEqual(calls,[("QUOTE",101),("DEPTH",100),("DEPTH",1),("INSTRUMENT",101)])
            self.assertEqual(batch.stats["errors"],[])
            with patch.dict(os.environ,STK_DUAL_MODE="observe"):
                self.assertEqual(read(ledger,tracking=True)["events"],[])
                self.assertEqual(read(ledger,"mode=REPLAY")["mode"],"replay")
            self.assertEqual(len(calls),4)
        finally:
            with ledger._connect() as conn:
                conn.execute("DELETE FROM collection_requests WHERE run_key=%s",(batch.log.run_key,))


    def test_forward_frame_repeat_atomic_failure_and_t1(self):
        self._forward(False)

    def test_only_highest_cap_fills_and_exits_without_main_pnl(self):
        self._forward(True)

    def _forward(self, watch_only):
        """Synthetic two-stock report using real PostgreSQL and the actual consumer service."""
        from modules.stock_penetration.dual_service import tick
        from modules.strategy_hermes.workspace_web import API, _route
        from tools.monthly_book import stock_dual_sheets
        settings=Settings.read(os.environ["STAGE2_TEST_ENV_FILE"])
        self.assertEqual(settings.env,"test")
        ns=settings.redis_prefix+"dual:"+uuid4().hex[:12]
        ledger=PostgresLedger(replace(settings,namespace=ns),"FROZEN")
        ledger.migrate()
        keys=set()
        def cleanup():
            with ledger._connect() as c,c.transaction():
                for table in ("stk_dual_events","stk_dual_daily","stk_dual_accounts","stk_dual_frames",
                              "stk_pen_outbox","stk_pen_candidates","stk_pen_signals","stk_pen_gates","stk_pen_runs",
                              "stk_pen_reports","stk_pen_observations","stk_pen_status_observations","snapshot_state"):
                    c.execute("DELETE FROM "+table+" WHERE ns=%s",(ns,))
                c.execute("DELETE FROM collection_requests WHERE run_key=ANY(%s)",(sorted(keys),))
        self.addCleanup(cleanup)
        etf="510230.SH"
        with ledger._connect() as c,c.transaction():
            fk=c.execute("""INSERT INTO stk_pen_reports(ns,report_id,strategy_version,mode,trade_date,
                slot,planned_at,cutoff,reported_at,job_updated_at,first_seen_at,ranked_at,deadline_at,input_hash,status)
                VALUES(%s,'r','v1.4','FORWARD',%s,'09:35',%s,%s,%s,%s,%s,%s,%s,'h','LOCKED')
                RETURNING id""",(ns,DAY,stamp(-360),stamp(-350),stamp(-5),stamp(-2),stamp(-1),stamp(-1),stamp(29))).fetchone()[0]
            run=c.execute("""INSERT INTO stk_pen_runs(ns,report_fk,report_id,etf,strategy_version,mode,
                trade_date,slot,account_revision,parameters,input_hash,is_primary,sample_quality,status,etf_frozen_quote)
                VALUES(%s,%s,'r',%s,'v1.4','FORWARD',%s,'09:35','v225-20261225','{}','h',true,'COMPLETE',
                    'RANKED','{"price_cny":"1"}') RETURNING id""",(ns,fk,etf,DAY)).fetchone()[0]
            if watch_only:
                c.execute("""UPDATE stk_pen_runs SET etf_frozen_quote=
                    '{"price_cny":"1","prev_close":"0.98","stock_day_high":"1.008"}' WHERE ns=%s AND id=%s""",(ns,run))
                c.execute("""INSERT INTO stk_pen_gates(ns,run_id,scope_key,layer,evidence_key,account_revision,
                    stage_status,raw_code,reason_group,observed_at) VALUES(%s,%s,'x','SIM_ACCOUNT','x','v225-20261225',
                    'BLOCKED','SKIP_CHASE_DAY_GAIN','CHASE',%s)""",(ns,run,T))
            c.execute("""INSERT INTO stk_pen_signals(ns,run_id,sector_id,priority,selected,is_primary)
                VALUES(%s,%s,'1',1,true,true)""",(ns,run))
            for i,code in enumerate((A,B),1):
                c.execute("""INSERT INTO stk_pen_candidates(ns,run_id,stock_code,board_type,weight_rank,weight,
                    frozen_quote,eligible,pure_rank,fused_rank,adv5)
                    VALUES(%s,%s,%s,'MAINBOARD',%s,%s,'{"price_cny":"8.93"}',true,%s,%s,1000000)""",
                    (ns,run,code,i,str(.1/i),i,i))
            for src in ("tushare:stock_st","tushare:suspend_d"):
                c.execute("""INSERT INTO stk_pen_status_observations(ns,trade_date,symbol,source,valid_from,valid_to,
                    revision,status_type,status_value,source_at,received_at,available_at,coverage_batch_id,completeness)
                    VALUES(%s,%s,'*',%s,%s,%s,0,'COVERAGE','COMPLETE',%s,%s,%s,'x','COMPLETE')""",
                    (ns,DAY,src,stamp(-600),stamp(30000),stamp(-500),stamp(-500),stamp(-500)))
            c.execute("INSERT INTO snapshot_state VALUES(%s,'intraday-risk',%s,0,%s)",
                      (ns,T,json.dumps(dict(evaluated_at=stamp(),state="NORMAL",trade_date=DAY))))
        calls=[]
        now=T
        def supplier(dataset):
            def request(codes,day,**kw):
                calls.append((dataset,sorted(codes)))
                ref=dataset+now.isoformat()
                result=[]
                for s in codes:
                    q=dict(price_cny="1",pre_close_cny="0.98" if watch_only else "1") if s==etf else dict(
                        price_cny="8.93" if s==A else "8.91",pre_close_cny="8.65" if watch_only else "8.83",
                        low_cny="8.81",high_cny="8.93",amount_cny="892000" if s==A else "88000",
                        volume_shares="100000" if s==A else "10000")
                    pay={"QUOTE":q,"DEPTH":book(0)["payload"],"INSTRUMENT":frame()["rules"][A]}[dataset]
                    result.append(dict(symbol=s,dataset=dataset,trade_date=day,source_at=now,received_at=now,
                        available_at=now,batch_id=ref,payload_hash="example",payload=pay,unit="SHARES",
                        quality="VALID",provider="frozen"))
                return ref,result
            return request
        cl=SharedPenetrationCollector(ledger,None)
        cl._fetch_quotes=supplier("QUOTE")
        cl._fetch_depth=supplier("DEPTH")
        cl._fetch_instruments=supplier("INSTRUMENT")
        days=["2026-12-24",DAY,"2026-12-28","2026-12-29"]
        def step():
            key=("report:%d:%d"%(fk,int((now-T).total_seconds())//5) if now.date()==T.date()
                 else "monitor:"+str(int(now.timestamp())//5))
            keys.add(FrameBatch(cl,now,key,now,lambda:False).log.run_key)
            return tick(ledger,cl,days,[],lambda:False,clock=lambda:now)
        with patch.dict(os.environ,STK_DUAL_MODE="paper"),patch(
                "modules.strategy_hermes.stage2.market_regime.classify",return_value=dict(market_regime=BEAR if watch_only else RANGE,flags=[])):
            step()
            self.assertEqual(calls[0],("QUOTE",sorted((A,B,etf))))
            self.assertCountEqual(calls[1:],[("DEPTH",[A]),("INSTRUMENT",[A])])
            step()
            self.assertEqual(len(calls),3)
            now+=timedelta(seconds=5)
            with patch("modules.stock_penetration.dual_service._emit_outbox",side_effect=RuntimeError("rollback")):
                with self.assertRaises(RuntimeError):
                    step()
            self.assertFalse(read(ledger,"trade_date="+DAY,tracking=True)["events"])
            before=len(calls)
            step()
            self.assertEqual(before,len(calls))
            selected=read(ledger)
            if watch_only:
                self.assertEqual(selected["ranks"][A]["reason"],"STOCK_PARENT_HIGH")
                now+=timedelta(seconds=5)
                step()
                now=datetime.fromisoformat("2026-12-28T14:50:01+08:00")
                step()
                now+=timedelta(seconds=5)
                step()
                data=read(ledger,"start=2026-12-25&end=2026-12-28",tracking=True)
                self.assertFalse(data["events"])
                self.assertFalse(data["realized_series"])
                self.assertEqual(len(data["trials"]),6)
                for item in data["trials"]:
                    if item["cap"]=="3.0":
                        self.assertEqual((item["submitted"],item["filled"],item["sells"]),(1,1,1))
                        self.assertLess(D(item["pnl"]),0)
                    else:
                        self.assertEqual((item["submitted"],item["filled"],item["pnl"]),(0,0,None))
                with ledger._connect() as conn:
                    sheets=stock_dual_sheets(conn,ns,"2026-12-01","2027-01-01")
                    self.assertEqual(sum(r[-1] is not None for r in sheets[-1][2]),2)
                return
            self.assertEqual(selected["frames"][0]["leaders"],dict(PURE=A,FUSED=A))
            self.assertEqual(D(selected["ranks"][A]["L"]),50)
            self.assertEqual(D(selected["accounts"]["PURE"]["locked"]),5369)
            now+=timedelta(seconds=5)
            step()
            before=len(calls)
            for target,query in (("coverage","trade_date="+DAY),("rule-tracking","mode=ALL&start="+DAY+"&end="+DAY),
                                 ("dual","trade_date="+DAY+"&frame="+selected["selected"])):
                status,body=_route(dict(PATH_INFO=API+"/stock-penetration/"+target,REQUEST_METHOD="GET",
                    QUERY_STRING=query),ledger,None,days,None,None,None,None,None,None)
                self.assertEqual(status,200)
                d=body if target=="dual" else body["dual"]
                self.assertEqual(d["accounts"]["FUSED"]["positions"][A]["qty"],600)
            self.assertEqual(len(calls),before)
            now=datetime.fromisoformat("2026-12-28T14:50:01+08:00")
            step()
            now+=timedelta(seconds=5)
            step()
            data=read(ledger,"start=2026-12-25&end=2026-12-28",tracking=True)
            self.assertEqual(len(data["events"]),8)
            self.assertEqual(len(data["replay"]),2)
            for r in data["replay"]:
                self.assertEqual((r["single"]["code"],r["confirmed"]["code"]),(A,A))
                self.assertEqual(D(r["single"]["value"]),D(5364))
                self.assertEqual(D(r["confirmed"]["value"]),D(5364))
                self.assertEqual(r["calls"],7)
            self.assertFalse(data["accounts"]["PURE"]["positions"])
            from modules.stock_penetration.board_view import read as board
            for track in ("PURE","FUSED"):
                view=board(ledger,days,"start="+DAY+"&end=2026-12-28&focus_date="+DAY+"&account_id="+track)
                fills=[e for e in view["trades"]["events"] if e["kind"]=="FILL"]
                self.assertEqual([e["etf"] for e in fills],[etf,etf])
                self.assertTrue(fills[0]["etf_missing"])
                self.assertEqual(D(fills[1]["etf_price"]),1)
                self.assertEqual(len({e["cycle_id"] for e in fills}),1)
                self.assertEqual(view["trades"]["stats"]["total"],1)
                self.assertEqual(view["trades"]["stats"]["paired"],0)
            with ledger._connect() as conn:
                sheets=stock_dual_sheets(conn,ns,"2026-12-01","2027-01-01")
                self.assertEqual([len(s[2]) for s in sheets],[4,8,12])
                self.assertTrue(all(r[-1] is None for r in sheets[-1][2]))
                self.assertEqual(len(data["realized_series"]),4)
                self.assertEqual(sum(r["sells"] for r in data["realized_series"]),2)
                self.assertNotIn("observers",data["accounts"]["PURE"])
                self.assertFalse(any("variants" in f for f in data["frames"]))
                self.assertEqual(view["entry_policy"]["main"],"2.5")
