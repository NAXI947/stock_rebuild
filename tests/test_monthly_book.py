"""Regression coverage for month allocation, partial exits, unknown fees and sampled prices."""
import json
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from xml.etree import ElementTree as ET
from zipfile import ZipFile

from tools import monthly_book as book, monthly_daily, monthly_quotes


class Rows:
    def __init__(self, rows):
        self.rows=rows

    def fetchone(self):
        return self.rows[0] if self.rows else None

    def fetchall(self):
        return self.rows


class PG:
    def __init__(self,state):
        self.state=state

    def execute(self,sql,params=None):
        if "to_regclass('stk_dual_daily')" in sql:
            return Rows([(None,)])
        if "FROM stk_pen_sim_exits" in sql:
            return Rows([])
        if "SELECT body FROM v22_accounts" in sql:
            return Rows([(self.state,)])
        if "FROM v22_quotes" in sql:
            return Rows([])
        if "FROM round_tasks" in sql:
            return Rows([])
        if "FROM supplier_market_batches" in sql:
            return Rows([])
        if "FROM qmt_live_snapshots" in sql:
            return Rows([])
        if "FROM supplier_etf_quote_observations" in sql:
            return Rows([])
        if "FROM supplier_trade_calendar" in sql:
            return Rows([])
        raise AssertionError(sql)


def makepos(number,closed="2026-12-01T10:00:00+08:00"):
    etf=f"{510000+number}.SH"
    def fill(action,at,p,q):
        return dict(action=action,at=at,order_id=f"{etf}_{action}",etf=etf,price=p,quantity=q,
                    amount=str(Decimal(p)*q),fee="2.00",data_at=at)
    fs=[fill("BUY","2026-11-26T09:40:00+08:00","10.00",1000),
        fill("REDUCE","2026-11-30T09:40:00+08:00","11.00",500),fill("EXIT",closed,"10.50",500)]
    orders=[dict(id=f["order_id"],etf=etf,at=f["at"],reason={"BUY":"UP","REDUCE":"AI_FIRST_WEAK_REDUCE",
                 "EXIT":"AI_CLEAR"}[f["action"]]) for f in fs]
    return dict(etf=etf,day="2026-11-26",closed_at=closed,book={"fills":fs},regime="BEAR",
                daily=[{"previous_regime":"RANGE"}]),orders


class MonthlyBookTest(unittest.TestCase):
    def test_policy_sheets_use_account_namespace_for_entry_opportunities(self):
        from unittest.mock import Mock, patch
        from modules.strategy_hermes import restriction_impacts
        from modules.stock_penetration import rule_tracking

        first, stop = date(2026, 12, 1), date(2027, 1, 1)
        pg = Mock()
        pg.execute.side_effect = [
            Rows([({"calendar": []}, {})]),
            Rows([("entry_opportunities",)]),
            Rows([("opp", "2026-12-31", "510300.SH", "SHADOW", "DONE", 3)]),
        ]
        with patch.object(restriction_impacts, "read", return_value={}), patch.object(
                rule_tracking, "read_rule_tracking", return_value={}) as stocks:
            sheets = book.policy_sheets(pg, "test:monthly", first, stop)
        self.assertEqual(pg.execute.call_args.args[1], ("test:monthly", first, stop))
        self.assertEqual(stocks.call_args.args[0].ns, "test:monthly")
        self.assertEqual(stocks.call_args.args[2], "start=2026-12-01&end=2026-12-31&mode=FORWARD")
        rows = next(s[2] for s in sheets if s[0] == "买点机会与口径")
        self.assertEqual((rows[0][0], rows[0][-1]), ("opp", 3))

    def test_dual_account_journal_in_workbook(self):
        class Dual:
            def execute(self,sql,args):
                if "to_regclass" in sql:
                    return Rows([("stk_dual_daily",)])
                if "FROM stk_dual_daily" in sql:
                    return Rows([("2026-12-25","A","PURE",dict(regime="RANGE",closed=True,nav="50005",
                        cash="50005",locked="0",free="50005",gross="0",realized="5",fees="8",positions=0,
                        orders=0,stale=[]))])
                return Rows([("2026-12-25","A","PURE","f",dict(order="o",code="600256.SH",
                    side="SELL",kind="FILL",reason="TIME_EXIT",price="8.3",fee="4.35",free="50005"))])
        sheets=book.stock_dual_sheets(Dual(),"x",date(2026,12,1),date(2027,1,1))
        self.assertEqual(sheets[0][2][0][12],Decimal(".0001"))
        for _,headers,rows,_ in sheets:
            self.assertEqual(len(headers),len(rows[0]))
        with TemporaryDirectory() as tmp:
            out=Path(tmp)/"dual.xlsx"
            book.write_xlsx(out,sheets)
            with ZipFile(out) as z:
                self.assertIn(b"600256.SH",z.read("xl/worksheets/sheet2.xml"))
                self.assertIn(b"4.35",z.read("xl/worksheets/sheet2.xml"))

    def setUp(self):
        self.db=sqlite3.connect(":memory:")
        monthly_daily.init(self.db)
        monthly_quotes.init(self.db)

    def tearDown(self):
        self.db.close()

    def test_month_uses_final_close_all_cycles_and_keeps_cross_month_fills(self):
        pairs=[makepos(i) for i in range(12)]
        pairs.append(makepos(14,"2027-01-01T00:01:00+08:00"))
        state={"orders":[o for _,orders in pairs for o in orders],"closed_cycles":[p for p,_ in pairs]}
        with TemporaryDirectory() as td:
            file=Path(td)/"dec.xlsx"
            result=book.export_month(PG(state),self.db,"ns","2026-12",file)
            self.assertEqual((result["cycles"],result["fills"]),(12,36))
            with ZipFile(file) as z:
                self.assertIsNone(z.testzip())
                for name in z.namelist():
                    ET.fromstring(z.read(name))
                sheet=ET.fromstring(z.read("xl/worksheets/sheet2.xml"))
                ns={"s":"http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
                def cell(ref):
                    return sheet.find(f".//s:c[@r='{ref}']",ns)
                self.assertEqual(cell("C2").find(".//s:t",ns).text,"RANGE")
                self.assertEqual(Decimal(cell("I2").find("s:v",ns).text),Decimal("750"))
                self.assertIsNone(cell("L2"))
            state["execution_rules"]={"fee_rate":"0.0001"}
            book.freeze_fee_basis(self.db,"ns",state)
            c,_,_=book.cycle_review(PG(state),self.db,"ns",state,state["closed_cycles"][0])
            self.assertIsNone(c[11])  # Earlier gross fills keep their observed basis permanently.
            book.freeze_fee_basis(self.db,"other",state)
            c,_,_=book.cycle_review(PG(state),self.db,"other",state,state["closed_cycles"][0])
            self.assertEqual(c[10:12],[Decimal(6),Decimal(744)])
            self.assertEqual(c[12],Decimal(744)/10002)

    def test_buffer_cannot_bridge_gap_or_use_a_prior_book(self):
        ns,code="n","510000.SH"
        def ts(s): return "2026-11-27T"+s+".000000+08:00"
        def quote(t,p,hi):
            self.db.execute("INSERT INTO mq_quotes VALUES(?,?,?,?,?,?,?,?,?)",
                            (ns,code,ts(t),p,"1000","100","test",ts(t),hi))
        def depth(t):
            self.db.execute("INSERT INTO mq_books VALUES(?,?,?,?,?,?,?,?)",
                            (ns,code,ts(t),"9.97","9.98","test",ts(t),"100000"))
        fill=dict(at=ts("14:59:40"),price="10.00",quantity=100)
        quote("14:59:45","10.03","10.09")
        quote("14:59:50","9.95","10.09")
        quote("15:00:00","10.00","10.09")
        depth("14:59:48")
        high,model,_,observed=book.followup(self.db,ns,code,fill,{"price_cny":"10.01"})
        self.assertIsNone(model)
        self.assertIsNone(high)
        self.assertEqual(observed,Decimal("10.03"))
        depth("14:59:51")
        self.assertEqual(book.followup(self.db,ns,code,fill,{"price_cny":"10.01"})[1],Decimal("9.97"))
        fill["at"]=ts("14:58:00")
        self.assertIsNone(book.followup(self.db,ns,code,fill,{"price_cny":"10.01"})[1])

    def test_proven_high_and_lunch_are_handled_separately(self):
        a,b=map(book.stamp,["2026-11-27T11:29:57+08:00","2026-11-27T13:00:03+08:00"])
        self.assertEqual(book.active_seconds(a,b),6)
        self.assertIsNone(book.truth(True,None))
        self.assertFalse(book.truth(False,None))
        self.assertEqual(book.yn(True),"Y")

    def test_old_quote_without_received_at_requires_matching_trade_and_book(self):
        source=book.stamp("2026-11-25T14:06:30+08:00")
        filled=book.stamp("2026-11-25T14:06:42+08:00")
        raw=dict(ask1_cny="1.099",price_cny="1.099",book_observed_at="2026-11-25T14:06:39+08:00")
        class Quotes:
            def execute(self,sql,args):
                return Rows([("quotes:2026-11-25T14:06:40+08:00",raw)])
        self.assertEqual(book.quote_for(Quotes(),"n","x",source,filled,fill={"action":"BUY","ask":"1.099"}),raw)
        self.assertEqual(book.quote_for(Quotes(),"n","x",source,filled,fill={"action":"BUY","ask":"1.101"}),{})
        self.assertEqual(book.quote_for(Quotes(),"n","x",source,filled),{})

    def test_monthly_stats_unknown_fees_and_missing_binary_are_excluded(self):
        pos,orders=makepos(1)
        state={"orders":orders,"closed_cycles":[pos]}
        book.freeze_fee_basis(self.db,"ns",state)
        c,_,_=book.cycle_review(PG(state),self.db,"ns",state,pos)
        rows={row[0]:row[1] for row in book.stats([c],[],[])}
        self.assertIsNone(rows["全月累计净收益（元）"])
        self.assertIsNone(rows["净胜率"])
        self.assertIsNone(rows["亏损组 · Ask1 < VWAP"])

    def test_shared_family_is_counted_once_and_tied_etfs_preserved(self):
        def hit(sid,etf):
            return ["2026-12-01","09:35","2026-11-30","医药",sid,sid,"NEW","FULL","无",etf,
                "PENDING",None,None,None,None,None,2,"缺资料","report1"]
        main,candidates,summary=book.group_sectors([hit("s1","A"),hit("s1","B"),hit("s2","C")])
        self.assertEqual(len(main),2)
        self.assertEqual(len(candidates),3)
        self.assertEqual([r[-1] for r in summary if r[3]=="大类去重"],[1,1])
        self.assertIn("并列",main[0][9])

    def test_family_mapping_is_config_driven_sid_first_and_niche_not_deduped(self):
        tables=book.load_families()
        self.assertEqual(book.family_of("kaipanla:801843","任意",tables),"军工/商业航天")
        self.assertEqual(book.family_of("x","证券",tables),"证券/金融")
        self.assertIsNone(book.family_of("x","未知板块",tables))
        self.assertEqual(book.family_of("kaipanla:801825","烟花爆竹",tables),book.NICHE_FAMILY)
        def hit(fam,sid,rid):
            return ["2026-12-01","09:35","2026-11-30",fam,sid,sid,"NEW","FULL","无","E",
                    "PAUSED",None,None,None,None,None,1,"",rid]
        _,_,summary=book.group_sectors([hit(book.NICHE_FAMILY,"n","r1"),hit("军工/商业航天","m","r1")])
        self.assertEqual([r[2] for r in summary if r[3]=="大类去重"],["军工/商业航天"]*2)
        self.assertEqual(len([r for r in summary if r[2]==book.NICHE_FAMILY]),2)  # board rows kept, no family row

    def test_tied_main_row_takes_highest_complete_five_day_turnover(self):
        def hit(etf,full,flag):
            return ["2026-12-01","09:35","2026-11-30","军工/商业航天","s","s","NEW","FULL","无",etf,
                    "PAUSED",None,None,None,full,flag,2,"缺资料","r1"]
        main,candidates,_=book.group_sectors([hit("A",Decimal(20000000),"N"),hit("B",Decimal(50000000),"Y"),hit("C",None,None)])
        self.assertEqual((main[0][14],main[0][15]),(Decimal(50000000),"Y"))
        self.assertIn("B",main[0][17])
        self.assertEqual([r[14] for r in candidates],[Decimal(20000000),Decimal(50000000),None])
        main,_,_=book.group_sectors([hit("A",None,None),hit("B",None,None)])
        self.assertEqual((main[0][14],main[0][15]),(None,None))

    def test_sell_slippage_only_for_verified_cost_model(self):
        pos={"fee_rules":{"slippage_bps":"1"}}
        self.assertEqual(book.sell_slippage(pos,True),Decimal("0.0001"))
        self.assertEqual(book.sell_slippage(pos,False),0)
        self.assertEqual(book.sell_slippage({"fee_rules":{"slippage_bps":None}},True),0)
        self.assertEqual(book.sell_slippage({},True),0)
        self.assertEqual(Decimal("1.315")*(1-book.sell_slippage(pos,True)),Decimal("1.3148685"))

    def test_cycle_tail_columns_slot_peak_day_and_milestones(self):
        pos,orders=makepos(1)
        orders[0]["candidate"]={"report_id":"rep-1035"}
        pos["cost"]="10.00"
        pos["peak"]="10.40"
        pos["breakeven_price"]="10.05"
        pos["target_filled"]=False
        pos["lines"]={"arm":"0.02","target":"0.028"}
        state={"orders":orders,"closed_cycles":[pos]}
        class RichPG(PG):
            def execute(self,sql,params=None):
                if "FROM round_tasks" in sql and "report_id=%s" in sql:
                    return Rows([("10:35",)])
                if "FROM v22_quotes" in sql and "ORDER BY (quote->>'price_cny')::numeric DESC" in sql:
                    return Rows([(date(2026,11,26),Decimal("10.35"))])
                return super().execute(sql,params)
        book.freeze_fee_basis(self.db,"ns",state)
        c,_,_=book.cycle_review(RichPG(state),self.db,"ns",state,pos)
        self.assertEqual(len(c),50)
        self.assertEqual(c[26],"10:35")
        self.assertEqual(c[27],Decimal("0.035"))
        self.assertEqual(c[28],"2026-11-26")
        self.assertEqual(c[29],"Y")
        self.assertEqual(c[30],"Y")
        self.assertEqual(c[31],"Y")  # touched target line on peak even when target_filled=False

        with TemporaryDirectory() as td:
            file=Path(td)/"dec32.xlsx"
            book.export_month(RichPG(state),self.db,"ns","2026-12",file)
            with ZipFile(file) as z:
                self.assertEqual(len(ET.fromstring(z.read("xl/workbook.xml")).findall(
                    ".//{http://schemas.openxmlformats.org/spreadsheetml/2006/main}sheet")),10)
                sheet=ET.fromstring(z.read("xl/worksheets/sheet2.xml"))
                ns={"s":"http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
                self.assertEqual(sheet.find(".//s:c[@r='AB2']",ns).get("s"),"2")
                self.assertEqual(sheet.find(".//s:c[@r='AY2']",ns),None)
                self.assertEqual(sheet.find(".//s:c[@r='AF2']//s:t",ns).text,"Y")

        # Next-day peak and neither breakeven nor target touched
        pos2,orders2=makepos(2)
        orders2[0]["candidate"]={"report_id":"rep-1430"}
        pos2["cost"]="10.00"
        pos2["peak"]="10.10"
        pos2["breakeven_price"]=None
        pos2["target_filled"]=False
        pos2["lines"]={"arm":"0.02","target":"0.028"}
        state2={"orders":orders2,"closed_cycles":[pos2]}
        class NextDayPG(PG):
            def execute(self,sql,params=None):
                if "FROM round_tasks" in sql and "report_id=%s" in sql:
                    return Rows([("14:30",)])
                if "FROM v22_quotes" in sql and "ORDER BY (quote->>'price_cny')::numeric DESC" in sql:
                    return Rows([(date(2026,11,27),Decimal("10.10"))])
                return super().execute(sql,params)
        book.freeze_fee_basis(self.db,"ns",state2)
        c2,_,_=book.cycle_review(NextDayPG(state2),self.db,"ns",state2,pos2)
        self.assertEqual(c2[26:32],["14:30",Decimal("0.010"),"2026-11-27","N","N","N"])

    def test_entry_gates_breadth_book_depth_and_local_followup(self):
        pos,orders=makepos(1,closed="2026-12-17T11:00:00+08:00")
        pos["strategy_revision"]={"id":"v224-20261217"}
        pos["sys_risk_at_open"]=True
        pos["book"]["fills"][0]["ask"]="10.00"
        pos["book"]["fills"][0]["ask_depth_cny"]="500000"
        pos["book"]["fills"][1]["bid"]="10.99"
        pos["book"]["fills"][1]["bid_depth_cny"]="300000"
        cid=f"v22:{pos['etf']}:{pos['day']}"
        orders.append({
            "id":"octop-cancel1:512170.SH:BUY","etf":"512170.SH","action":"BUY","state":"CANCELLED",
            "at":"2026-12-17T09:38:00+08:00","closed_at":"2026-12-17T09:39:00+08:00",
            "close_reason":"SKIP_CHASE_DAY_HIGH",
            "chase_guard":{"regime":"RANGE_ROTATION","last_price":"1.02","prev_close":"1.00",
                           "day_high_gain":"0.025","max_day_high_gain":"0.020",
                           "up_ratio":"0.55","board_up_ratio":"0.45","sys_risk_state":"NORMAL"},
        })
        audit=[
            {"etf":"159613.SZ","event":"octop-rep1","reason":"SKIP_CHASE_DAY_GAIN","regime":"RANGE_ROTATION",
             "published_at":"2026-12-16T09:38:00+08:00","day_gain":"0.030","max_day_gain":"0.020",
             "up_ratio":"0.40","board_up_ratio":"0.20","sys_risk_state":"NORMAL","last_price":"1.00"},
            {"etf":"516810.SH","event":"octop-rep2","reason":"SKIP_INTRADAY_SYS_RISK",
             "published_at":"2026-12-16T10:38:00+08:00"},
        ]
        state={"orders":orders,"closed_cycles":[pos],"audit":audit}
        class GatePG(PG):
            def execute(self,sql,params=None):
                if "FROM qmt_live_snapshots" in sql:
                    return Rows([({"skipped_cycles":{cid:{"reason":"SKIP_INTRADAY_SYS_RISK"}}},)])
                if "FROM round_tasks" in sql and "report_id=%s" in sql:
                    return Rows([("09:35",)])
                if "FROM supplier_market_batches" in sql and "endpoint='018'" in sql:
                    win_start=params[0]
                    if getattr(win_start,"hour",0)==14 and getattr(win_start,"minute",0)==55:
                        if win_start.date()==date(2026,12,16):
                            return Rows([({"up_ratio":"0.48"},)])
                        if win_start.date()==date(2026,12,17):
                            return Rows([({"up_ratio":"0.31"},)])
                        return Rows([])
                    return Rows([({"up_ratio":"0.60"},)])
                if "FROM supplier_market_batches" in sql and "endpoint='041'" in sql:
                    return Rows([])
                if "FROM supplier_trade_calendar" in sql:
                    return Rows([(date(2026,12,17),),(date(2026,12,18),),(date(2026,12,21),)])
                if "FROM supplier_etf_quote_observations" in sql:
                    if params[0]=="159613.SZ" and len(params)==2 and params[1]==date(2026,12,17):
                        return Rows([(Decimal("1.05"),)])
                    if params[0]=="159613.SZ" and len(params)==2 and params[1]==date(2026,12,21):
                        return Rows([(Decimal("1.10"),)])
                    return Rows([])
                return super().execute(sql,params)
        after_close=datetime(2026,12,21,15,5,tzinfo=book.CHINA)
        mid_day=datetime(2026,12,21,11,0,tzinfo=book.CHINA)
        book.freeze_fee_basis(self.db,"ns",state)
        skipped=book.live_skipped_cycles(GatePG(state),"ns")
        c,fills,_=book.cycle_review(GatePG(state),self.db,"ns",state,pos,skipped_map=skipped,
                                    breadth_cache={},eod_cache={},next_day_cache={},now=after_close)
        self.assertEqual(c[32],"v224-20261217")
        self.assertEqual(c[34],Decimal("0.60"))
        self.assertEqual(c[36],"RED")
        self.assertEqual(c[37],"实盘红灯跳过")
        self.assertEqual(fills[0][11:13],[Decimal("10.00"),Decimal("500000")])
        self.assertEqual(fills[1][11:13],[Decimal("10.99"),Decimal("300000")])
        # Real-time snapshot at/before decision timestamp wins over stale audit value (0.40)
        guards=book.guard_review(GatePG(state),self.db,"ns",state,date(2026,12,1),date(2027,1,1),
                                 breadth_cache={},eod_cache={},next_day_cache={},now=after_close)
        self.assertEqual(len(guards),3)
        self.assertEqual(len(guards[0]),30)
        by_reason={r[6]:r for r in guards}
        self.assertEqual(by_reason["SKIP_CHASE_DAY_GAIN"][10],Decimal("0.60"))
        self.assertEqual(by_reason["SKIP_CHASE_DAY_GAIN"][14],Decimal("0.05"))
        self.assertEqual(by_reason["SKIP_CHASE_DAY_GAIN"][15],Decimal("0.10"))
        self.assertEqual(by_reason["SKIP_CHASE_DAY_GAIN"][17],Decimal("0.48"))
        self.assertEqual(by_reason["SKIP_CHASE_DAY_GAIN"][19],Decimal("0.31"))
        self.assertEqual(by_reason["SKIP_CHASE_DAY_GAIN"][21],"v0")
        self.assertEqual(by_reason["SKIP_CHASE_DAY_GAIN"][24],Decimal("0.025"))
        self.assertEqual(by_reason["SKIP_CHASE_DAY_GAIN"][27],5)
        self.assertEqual(by_reason["SKIP_INTRADAY_SYS_RISK"][12],"RED")
        self.assertIsNone(by_reason["SKIP_INTRADAY_SYS_RISK"][14])
        self.assertEqual(by_reason["SKIP_CHASE_DAY_HIGH"][5],"成交前撤单")
        self.assertEqual(by_reason["SKIP_CHASE_DAY_HIGH"][8],Decimal("0.02"))
        # Threshold columns on closed cycle (42..49)
        self.assertEqual(c[42],"v0")
        self.assertEqual(len(c),50)
        # Unclosed session (11:00 < 15:00) must never populate close price or EOD breadth
        self.assertIsNone(book.local_close_on(GatePG(state),self.db,"159613.SZ",date(2026,12,21),now=mid_day))
        self.assertEqual(book.eod_breadth_on(GatePG(state),date(2026,12,21),now=mid_day),(None,None))

        with TemporaryDirectory() as td:
            file=Path(td)/"gates.xlsx"
            res=book.export_month(GatePG(state),self.db,"ns","2026-12",file)
            self.assertEqual((res["sheets"],res["guard_rows"]),(10,3))
            with ZipFile(file) as z:
                s1=ET.fromstring(z.read("xl/worksheets/sheet1.xml"))
                ns={"s":"http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
                labels=[el.text for el in s1.findall(".//s:c/s:is/s:t",ns)]
                self.assertIn("禁止追高拦截次数",labels)
                self.assertIn("红灯开仓周期数（实盘跳过）",labels)

    def test_guard_range_budget_rounding_and_missing_regime_uses_range(self):
        audit=[
            {"etf":"159613.SZ","event":"octop-r1","reason":"SKIP_NON_BULLISH_DAILY_IN_RANGE",
             "published_at":"2026-12-16T09:38:00+08:00","last_price":"1.00"},
        ]
        state={"capital":"50000.00","regime":"BEAR_DEFENSE","orders":[],"closed_cycles":[],"audit":audit}
        self.db.execute("INSERT INTO md_bars VALUES(?,?,?,?,?,?,?,?,?,?)",
                        ("159613.SZ","2026-12-17","test","test","2026-12-17T15:00:00+08:00","1.00","1.01","0.99","1.00","1000000"))
        class RangePG(PG):
            def execute(self,sql,params=None):
                if "FROM supplier_trade_calendar" in sql:
                    return Rows([(date(2026,12,17),)])
                return super().execute(sql,params)
        after_close=datetime(2026,12,21,15,5,tzinfo=book.CHINA)
        guards=book.guard_review(RangePG(state),self.db,"ns",state,date(2026,12,1),date(2027,1,1),
                                 breadth_cache={},eod_cache={},next_day_cache={},now=after_close)
        self.assertEqual(len(guards),1)
        self.assertEqual(guards[0][24],Decimal("0.025"))
        self.assertEqual(guards[0][27],5)
        self.assertEqual(guards[0][29],"PARTIAL")

    def test_one_invalid_closed_cycle_keeps_fill_evidence_and_other_rows(self):
        good,og=makepos(1)
        bad,ob=makepos(2)
        bad["book"]["fills"][2]["quantity"]=1
        state={"orders":og+ob,"closed_cycles":[bad,good]}
        with TemporaryDirectory() as td:
            report=book.export_month(PG(state),self.db,"ns","2026-12",Path(td)/"test.xlsx")
            self.assertEqual((report["cycles"],report["fills"]),(2,6))

    def test_guard_review_deduplicates_cancelled_order_audit_row(self):
        state = {
            "capital": "50000.00", "regime": "RANGE_ROTATION", "closed_cycles": [],
            "orders": [{
                "id": "octop-c1:512170.SH:BUY", "etf": "512170.SH", "action": "BUY", "state": "CANCELLED",
                "at": "2026-12-17T09:38:00+08:00", "closed_at": "2026-12-17T09:39:00+08:00",
                "close_reason": "SKIP_CHASE_DAY_HIGH",
                "chase_guard": {"regime": "RANGE_ROTATION", "last_price": "1.02", "prev_close": "1.00",
                                "day_high_gain": "0.025", "max_day_high_gain": "0.020"},
            }],
            "audit": [{
                "event": "octop-c1:512170.SH:BUY", "etf": "512170.SH", "reason": "SKIP_CHASE_DAY_HIGH",
                "published_at": "2026-12-17T09:39:00+08:00", "last_price": "1.02",
            }],
        }
        after_close = datetime(2026, 12, 21, 15, 5, tzinfo=book.CHINA)
        guards = book.guard_review(PG(state), self.db, "ns", state, date(2026, 12, 1), date(2027, 1, 1),
                                   breadth_cache={}, eod_cache={}, next_day_cache={}, now=after_close)
        self.assertEqual(len(guards), 1)
        self.assertEqual(guards[0][5], "成交前撤单")


if __name__=="__main__":
    unittest.main()
