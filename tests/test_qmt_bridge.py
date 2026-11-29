import copy
import json
import os
from pathlib import Path
import re
import tempfile
import unittest
from datetime import timedelta
from decimal import Decimal

from qmt_bridge.local import DryLedger
from qmt_bridge.protocol import clock, dump, load, scope, validate
from qmt_bridge.runner import heartbeat
from qmt_bridge.transport import LocalFiles, QUEUES


ROOT=Path(__file__).resolve().parents[1]
SPEC=ROOT/"docs/hermes_qmt_sftp.md"
if not SPEC.exists():
    SPEC=ROOT.parent/"doc/hermes_qmt_sftp.md"
EXAMPLES=[json.loads(t) for t in re.findall(r"\x60\x60\x60json\n(.*?)\n\x60\x60\x60",
          SPEC.read_text("utf8"),re.S)]


class LocalBridgeTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root=Path(self.tmp.name)
        self.files=LocalFiles(root)
        for queue in QUEUES:
            (root/queue).mkdir()
        self.m=copy.deepcopy(EXAMPLES[0])
        self.m["bridge_mode"]="dry_run"
        self.key=scope(self.m)
        self.now=clock(self.m["created_at"])
        self.cfg=dict(opening_cash="50000.00",allowed_etfs=["512480.SH"],trading_days=["2026-12-07","2026-12-08"],
            max_single_buy_cny="10000",max_daily_buy_cny="10000",max_daily_buy_count=1,force_exit_reasons=["STOP_LOSS_HIT"],
            max_quote_age_s=10,minimum_fee="5",fee_rate="0.0001",stop_file=str(root/"STOP"))
        self.quote={"512480.SH":dict(tradeable=True,at=self.now.isoformat(),bid="0.708",ask="0.709",
                        ask_depth_cny="30000",tick_size="0.001",lower="0.600",upper="0.810")}
        self.dbpath=root/"orders.sqlite"
        self.ledger=DryLedger(self.dbpath,self.key,self.cfg["opening_cash"])
        self.addCleanup(lambda:self.ledger.close())

    def send(self,m=None):
        m=m or self.m
        self.files.publish("pending",validate("pending",m,self.key),dump(m))

    def run_tick(self):
        self.ledger.run_once(self.files,self.now,self.cfg,self.quote)

    def latest(self,parent=None):
        return load(self.ledger.db.execute("select raw from events where parent=? order by rev desc limit 1",
                           (parent or self.m["client_order_id"],)).fetchone()[0])

    def attach_panel(self):
        from qmt_bridge.operator_link import Operator, worker_event
        path=str(self.dbpath)
        Path(path+".enrolled").write_text(json.dumps(self.key),"utf8")
        from unittest.mock import patch
        from qmt_bridge import operator_link
        wall=patch.object(operator_link.time,"time",return_value=self.now.timestamp()-1)
        wall.start()
        self.addCleanup(wall.stop)
        self.cfg.update(ledger=path,environment=self.key[0],bridge_mode=self.key[1],account_alias=self.key[2])
        panel=Operator(self.cfg)
        worker_event(self.ledger.db,"ONLINE")
        return panel

    def test_panel_stop_blocks_first_submit_and_survives_restart(self):
        from qmt_bridge.operator_link import Operator
        panel=self.attach_panel()
        self.send()
        self.run_tick()
        self.assertEqual(self.latest()["reason_code"],"LINK_STOPPED")
        self.assertEqual(Operator(self.cfg).snapshot()["mode"],"STOPPED")
        self.assertEqual(self.ledger.venue.db.execute("select count(*) from orders").fetchone()[0],0)
        self.assertEqual(heartbeat(self.ledger,self.now,self.cfg,self.quote)["request_link_state"],"STOPPED")

    def test_panel_pause_tracks_partial_fill_stop_cancels_even_after_quick_restart(self):
        panel=self.attach_panel()
        panel.set("ACTIVE")
        self.quote[self.m["symbol"]]["paper_fill_cap"]=100
        self.send()
        self.run_tick()
        self.assertEqual(self.latest()["status"],"PARTIAL_FILLED")
        panel.set("PAUSED")
        self.run_tick()
        self.assertEqual(self.latest()["status"],"PARTIAL_FILLED")
        panel.set("STOPPED")
        panel.set("ACTIVE")
        self.run_tick()
        self.assertEqual((self.latest()["status"],self.latest()["filled_shares"]),("PARTIAL_CANCELLED",100))
        self.assertEqual(panel.snapshot()["outstanding"],0)

    def test_upgrade_keeps_legacy_pause_and_history(self):
        from qmt_bridge import operator_link
        panel = self.attach_panel()
        panel.set("PAUSED")
        db = self.ledger.db
        with db:
            db.execute("alter table operator_link rename to panel_new")
            db.execute("""create table operator_link(id integer primary key, mode text check(mode in
                        ('ACTIVE','PAUSED','STOPPED')),armed_after real,lease_until real,worker text,progress real)""")
            db.execute("insert into operator_link select id,mode,armed_after,lease_until,worker,progress from panel_new")
            db.execute("drop table panel_new")
            db.execute("drop table operator_delivery")
        history = db.execute("select * from operator_history order by id").fetchall()
        restored = operator_link.Operator(self.cfg)
        self.assertEqual(restored.snapshot()["mode"],"PAUSED")
        self.assertEqual(db.execute("select * from operator_history order by id").fetchall(),history)
        self.assertEqual(db.execute("select published from operator_delivery").fetchone()[0],history[-1][0])
        restored.set("EXIT_ONLY")
        self.assertEqual(restored.snapshot()["mode"],"EXIT_ONLY")

    def test_exit_only_rejects_buy_and_publishes_final(self):
        panel = self.attach_panel()
        panel.set("ACTIVE")
        panel.set("EXIT_ONLY")
        self.send()
        self.run_tick()
        event = self.latest()
        self.assertEqual((event["status"], event["reason_code"], event["is_final"]),
                         ("REJECTED", "LOCAL_PAUSED_NEW_BUY", True))
        self.assertFalse(event["children"])
        self.assertEqual(self.ledger.db.execute("select count(*) from attempts").fetchone()[0],0)
        hb = heartbeat(self.ledger,self.now,self.cfg,self.quote)
        self.assertEqual((hb["request_link_state"],hb["link_transitions"][-1]["mode"]),("EXIT_ONLY","EXIT_ONLY"))
        panel.set("STOPPED")
        self.assertTrue(heartbeat(self.ledger,self.now,self.cfg,self.quote)["kill_switch_active"])

    def test_exit_only_protective_sale_reasons(self):
        code = self.m["symbol"]
        reasons = ("TRAILING_TAKE_PROFIT","BREAKEVEN_PROTECT","AI_RETREAT")
        self.cfg["force_exit_reasons"] += list(reasons)
        self.attach_panel().set("EXIT_ONLY")
        for i,reason in enumerate(reasons):
            with self.subTest(reason=reason):
                m = dict(EXAMPLES[1],bridge_mode="dry_run",client_order_id=f"protect-{i}",
                         action_type="CLOSE_ALL",sell_ratio="1.0",urgency="FORCE_EXIT",
                         target_shares=1200,reason_code=reason)
                with self.ledger.db:
                    self.ledger.db.execute("insert or replace into holdings values(?,?,?,?,?)",
                                           (code,m["position_version"],1200,1200,m["cycle_id"]))
                self.now=clock(m["created_at"])
                self.quote[code].update(at=self.now.isoformat(),bid="0.730",ask="0.731")
                self.send(m)
                self.run_tick()
                event=self.latest(m["client_order_id"])
                self.assertEqual((event["status"],event["filled_shares"]),("FILLED",1200))

    def test_cutoffs_remain_independent_for_buy_and_sell(self):
        from unittest.mock import patch
        from qmt_bridge import operator_link
        panel = self.attach_panel()
        panel.set("ACTIVE")
        with patch.object(operator_link.time,"time",return_value=self.now.timestamp()+1):
            panel.set("EXIT_ONLY")
            sell = dict(self.m,side="SELL")
            self.assertIsNone(operator_link.reason(self.ledger.db,sell))
            panel.set("ACTIVE")
            self.assertIsNone(operator_link.reason(self.ledger.db,sell))
            self.assertEqual(operator_link.reason(self.ledger.db,self.m),"BEFORE_LINK_OPEN")
            revived = dict(self.m,signal_at=self.m["created_at"],created_at=(self.now+timedelta(seconds=2)).isoformat())
            self.assertEqual(operator_link.reason(self.ledger.db,revived),"BEFORE_LINK_OPEN")

    def test_panel_late_backlog_before_open_is_rejected(self):
        from unittest.mock import patch
        from qmt_bridge import operator_link
        panel=self.attach_panel()
        with patch.object(operator_link.time,"time",return_value=self.now.timestamp()+1):
            operator_link.worker_event(self.ledger.db,"ONLINE")
            panel.set("ACTIVE")
            self.run_tick()
            self.send()
            self.run_tick()
        self.assertEqual(self.latest()["reason_code"],"BEFORE_LINK_OPEN")
        self.assertEqual(self.ledger.venue.db.execute("select count(*) from orders").fetchone()[0],0)

    def test_panel_disconnect_lease_and_interlocks(self):
        from qmt_bridge import operator_link
        panel=self.attach_panel()
        panel.set("ACTIVE")
        with self.ledger.db:
            self.ledger.db.execute("update operator_link set lease_until=0")
        self.assertEqual(panel.snapshot()["mode"],"PAUSED")
        panel.pulse()
        self.assertEqual(panel.snapshot()["mode"],"PAUSED")
        panel.set("ACTIVE")
        operator_link.worker_event(self.ledger.db,"RECONNECTING")
        with self.assertRaisesRegex(ValueError,"等待接收"):
            panel.set("ACTIVE")
        operator_link.worker_event(self.ledger.db,"ONLINE")
        self.assertEqual(panel.snapshot()["mode"],"PAUSED")
        Path(self.cfg["stop_file"]).touch()
        with self.assertRaisesRegex(ValueError,"停止开关"):
            panel.set("ACTIVE")
        Path(self.cfg["stop_file"]).unlink()
        with self.ledger.db:
            self.ledger.db.execute("insert into model_binding values(1)")
        with self.assertRaisesRegex(ValueError,"模型"):
            panel.set("ACTIVE")

    def test_panel_stop_serializes_with_concurrent_submit(self):
        panel=self.attach_panel()
        panel.set("ACTIVE")
        self.send()
        from unittest.mock import patch
        original_submit=self.ledger.venue.submit
        import threading
        entered=threading.Event()
        result=[]
        def switch():
            entered.wait(2)
            panel.set("STOPPED")
            result.append(self.ledger_db_count_from_peer())
        def submit(child,now,quote):
            entered.set()
            original_submit(child,now,quote)
        thread=threading.Thread(target=switch)
        thread.start()
        with patch.object(self.ledger.venue,"submit",side_effect=submit):
            self.run_tick()
        thread.join(3)
        self.assertFalse(thread.is_alive())
        self.assertEqual(result,[1])
        self.assertEqual(panel.snapshot()["mode"],"STOPPED")

    def ledger_db_count_from_peer(self):
        from contextlib import closing
        import sqlite3
        with closing(sqlite3.connect(str(self.dbpath)+".paper.sqlite")) as db:
            return db.execute("select count(*) from orders").fetchone()[0]

    def test_panel_follows_orders_while_transport_is_idle(self):
        import time
        from qmt_bridge.runner import follow_orders
        panel=self.attach_panel()
        panel.set("ACTIVE")
        self.quote[self.m["symbol"]]["paper_fill_cap"]=0
        self.send()
        self.run_tick()
        with follow_orders(self.ledger,self.cfg,lambda:self.now) as errors:
            panel.set("STOPPED")
            end=time.monotonic()+2
            while panel.snapshot()["outstanding"] and time.monotonic()<end:
                time.sleep(0.03)
            self.assertFalse(errors)
            self.assertEqual(self.latest()["status"],"CANCELLED")
    def test_clock_at_submit_blocks_expired_intent(self):
        from unittest.mock import Mock
        self.send()
        self.ledger.business_clock = Mock(side_effect=[self.now, self.now, clock(self.m["expire_at"])])
        self.run_tick()
        self.assertEqual(self.latest()["status"], "EXPIRED")
        for table in ("children", "attempts"):
            self.assertEqual(self.ledger.db.execute("select count(*) from " + table).fetchone()[0], 0)
        self.assertEqual(self.ledger.venue.db.execute("select count(*) from orders").fetchone()[0], 0)

    def test_quote_expires_at_submit(self):
        from unittest.mock import Mock
        self.send()
        self.ledger.business_clock = Mock(side_effect=[self.now,self.now,self.now + timedelta(seconds=11)])
        self.run_tick()
        self.assertEqual(self.latest()["reason_code"], "STALE_QUOTE")
        self.assertEqual(self.ledger.venue.db.execute("select count(*) from orders").fetchone()[0], 0)

    def test_model_receipt_replay_and_scope(self):
        from qmt_bridge.embedded_model import observe
        self.ledger.db.execute("insert into model_binding values(1)")
        self.ledger.db.commit()
        cfg = dict(environment=self.key[0], bridge_mode=self.key[1], account_alias=self.key[2],
                   ledger=str(self.dbpath), require_qmt_model=True)
        self.send()
        self.run_tick()
        self.assertEqual(self.latest()["status"], "ACKED")
        self.assertFalse(self.ledger.model_ready())
        with self.assertRaisesRegex(ValueError, "scope mismatch"):
            observe(dict(cfg,account_alias="other"))
        self.assertEqual(observe(cfg),1)
        self.assertEqual(observe(cfg),0)
        self.assertTrue(self.ledger.model_ready())
        self.run_tick()
        self.assertEqual(self.latest()["status"],"FILLED")
        self.assertTrue(all(self.ledger.db.execute(
            "select received_utc,model_seen_utc,paper_called_utc from model_inbox").fetchone()))
        self.ledger.db.execute("update model_health set seen_utc='2000-01-01T00:00:00Z'")
        self.assertFalse(self.ledger.model_ready())

    def test_no_model_expires_and_never_submits(self):
        self.ledger.db.execute("insert into model_binding values(1)")
        self.ledger.db.commit()
        self.send()
        self.run_tick()
        self.now = clock(self.m["expire_at"])
        self.run_tick()
        self.assertEqual(self.latest()["status"],"EXPIRED")
        self.assertEqual(self.ledger.venue.db.execute("select count(*) from orders").fetchone()[0],0)

    def test_poll_start_to_start(self):
        from qmt_bridge.runner import poll_delay
        self.assertAlmostEqual(poll_delay(100,100.6),0.65)
        self.assertEqual(poll_delay(100,102.2),0)

    def test_no_submit_while_control_queue_has_unread_pages(self):
        control = dict(EXAMPLES[2], bridge_mode="dry_run")
        for n in range(9):
            m = dict(control,control_id="ctrl-%02d" % n,
                     client_order_id="another" if n < 8 else self.m["client_order_id"])
            self.files.publish("control",validate("control",m,self.key),dump(m))
        self.send()
        self.ledger.run_once(self.files,self.now,self.cfg,self.quote,bounded=True)
        self.assertEqual(self.ledger.venue.db.execute("select count(*) from orders").fetchone()[0],0)
        self.ledger.run_once(self.files,self.now,self.cfg,self.quote,bounded=True)
        self.assertEqual(self.latest()["status"],"CANCELLED")

    def test_lunch_boundary_between_commit_and_submit(self):
        from unittest.mock import Mock
        before = self.now.replace(hour=11,minute=29,second=59,microsecond=0)
        self.send(dict(self.m,created_at=before.isoformat(),expire_at=(before+timedelta(seconds=30)).isoformat()))
        self.quote[self.m["symbol"]]["at"] = before.isoformat()
        self.ledger.business_clock = Mock(side_effect=[before,before,before+timedelta(seconds=1)])
        self.run_tick()
        self.assertEqual(self.latest()["reason_code"],"CLOSED")
        self.assertEqual(self.ledger.venue.db.execute("select count(*) from orders").fetchone()[0],0)

    def test_sell_submit_cutoff_after_intent(self):
        from unittest.mock import Mock
        m = dict(EXAMPLES[1],bridge_mode="dry_run",target_shares=600)
        before = clock(m["expire_at"]).replace(hour=14,minute=56,second=29,microsecond=0)
        self.ledger.db.execute("insert into holdings values(?,?,?,?,?)",
                               (m["symbol"],m["position_version"],1200,1200,m["cycle_id"]))
        self.ledger.db.commit()
        self.quote[m["symbol"]].update(at=before.isoformat(),bid="0.730",ask="0.731")
        self.send(m)
        self.ledger.business_clock = Mock(side_effect=[before,before,before+timedelta(seconds=1)])
        self.run_tick()
        self.assertEqual(self.latest(m["client_order_id"])["reason_code"],"CLOSED")
        self.assertEqual(self.ledger.venue.db.execute("select count(*) from orders").fetchone()[0],0)

    def test_protocol_examples(self):
        for kind,m in zip(("pending","pending","control","receipts","receipts","heartbeat"),EXAMPLES,strict=True):
            self.assertTrue(validate(kind,m,scope(m)).endswith(".json"))

    def test_startup_fence_and_missing_state(self):
        from qmt_bridge.runner import initialize, owner, run
        path=str(self.files.root/"enrolled.sqlite")
        cfg=dict(self.cfg,environment=self.key[0],bridge_mode=self.key[1],account_alias=self.key[2],ledger=path)
        initialize(cfg)
        with owner(path), self.assertRaises(OSError), owner(path):
            self.fail("second owner acquired")
        Path(path).unlink()
        with self.assertRaisesRegex(ValueError,"existing dry-run ledgers"):
            run(cfg,once=True)
        with self.assertRaisesRegex(ValueError,"existing enrollment"):
            initialize(cfg)

    def test_daily_windows(self):
        from qmt_bridge.runner import scheduled_window
        db=self.ledger.db
        db.execute("create table windows_sent(day text,window text)")
        self.assertEqual(scheduled_window(db,self.now,self.cfg["trading_days"]),"PRE_OPEN")
        db.execute("insert into windows_sent values(?,?)",(self.now.date().isoformat(),"PRE_OPEN"))
        self.assertIsNone(scheduled_window(db,self.now,self.cfg["trading_days"]))
        self.assertEqual(scheduled_window(db,self.now.replace(hour=15,minute=5),self.cfg["trading_days"]),"POST_CLOSE")

    def test_duplicate_json_invalid_symbol_and_conflict(self):
        with self.assertRaises(ValueError):
            load(b'{"side":"BUY","side":"SELL"}')
        with self.assertRaises(ValueError):
            validate("pending",dict(self.m,symbol="51000.SH"),self.key)
        self.send()
        with self.assertRaises(ValueError):
            self.send(dict(self.m,target_shares=13000))

    def test_restart_and_replay(self):
        self.send()
        self.run_tick()
        self.ledger.close()
        self.ledger=DryLedger(self.dbpath,self.key,self.cfg["opening_cash"])
        self.run_tick()
        final=self.latest()
        self.assertEqual((final["status"],final["filled_amount_cny"],final["fee_cny"]),("FILLED","9926.00","5.00"))
        self.assertEqual(self.ledger.db.execute("select cash from balance").fetchone()[0],"40069.00")
        self.assertEqual(self.ledger.db.execute("select count(*) from attempts").fetchone()[0],1)
        self.assertEqual(len(self.files.list("receipts")),3)

    def test_expiration_and_temp(self):
        (self.files.root/"pending"/".tmp.xxx").write_text("{")
        self.now=clock(self.m["expire_at"])
        self.send()
        self.run_tick()
        self.assertEqual(self.latest()["status"],"EXPIRED")

    def test_wrong_scope(self):
        m=dict(self.m,account_alias="other")
        self.files.publish("pending",self.m["client_order_id"]+".json",dump(m))
        self.run_tick()
        self.assertEqual(self.ledger.db.execute("select count(*) from quarantine").fetchone()[0],1)
        self.assertEqual(self.ledger.db.execute("select count(*) from attempts").fetchone()[0],0)

    def test_control_first(self):
        c=dict(EXAMPLES[2],bridge_mode="dry_run")
        self.files.publish("control",validate("control",c,self.key),dump(c))
        self.run_tick()
        self.send()
        self.run_tick()
        self.assertEqual(self.latest()["status"],"CANCELLED")

    def test_risk_gate_and_budget(self):
        self.send(dict(self.m,target_amount_cny="30000"))
        self.run_tick()
        self.assertEqual(self.latest()["reason_code"],"BUY_LIMIT")

    def test_stop(self):
        Path(self.cfg["stop_file"]).touch()
        self.send()
        self.run_tick()
        self.assertEqual(self.latest()["reason_code"],"STOP_TRADING")

    def test_lost_response_attaches_original_attempt(self):
        from unittest.mock import patch
        submit=self.ledger.venue.submit
        def network_loss(attempt,now,q):
            submit(attempt,now,q)
            raise TimeoutError()
        self.send()
        with patch.object(self.ledger.venue,"submit",side_effect=network_loss), self.assertRaises(TimeoutError):
            self.run_tick()
        self.ledger.close()
        self.ledger=DryLedger(self.dbpath,self.key,self.cfg["opening_cash"])
        self.run_tick()
        self.assertEqual(self.latest()["filled_shares"],14000)
        self.assertEqual(self.ledger.venue.db.execute("select count(*) from orders").fetchone()[0],1)

    def test_unknown_attempt_is_frozen(self):
        from unittest.mock import patch
        self.send()
        with patch.object(self.ledger.venue,"submit",side_effect=TimeoutError), self.assertRaises(TimeoutError):
            self.run_tick()
        self.now+=timedelta(days=1)
        self.run_tick()
        self.run_tick()
        self.assertEqual(self.latest()["status"],"UNKNOWN")
        self.assertEqual(self.ledger.venue.db.execute("select count(*) from orders").fetchone()[0],0)
        self.assertEqual(self.ledger.db.execute("select budget from attempts").fetchone()[0],"10000.00")

    def test_partial_then_cancel(self):
        self.quote["512480.SH"]["paper_fill_cap"]=8000
        self.send()
        self.run_tick()
        self.assertEqual(self.latest()["status"],"PARTIAL_FILLED")
        self.now+=timedelta(seconds=10)
        self.run_tick()
        self.assertEqual((self.latest()["status"],self.latest()["filled_shares"]),("PARTIAL_CANCELLED",8000))
        self.assertEqual(self.ledger.db.execute("select cash from balance").fetchone()[0],"44323.00")

    def test_force_exit_late_fill_then_reprice(self):
        self.attach_panel().set("EXIT_ONLY")
        code="512480.SH"
        self.ledger.db.execute("insert into holdings values(?,?,?,?,?)",(code,1,1200,1200,"cycle-102"))
        self.ledger.db.commit()
        m=dict(EXAMPLES[1],bridge_mode="dry_run",action_type="CLOSE_ALL",sell_ratio="1.0",
               urgency="FORCE_EXIT",target_shares=1200,reason_code="STOP_LOSS_HIT")
        self.now=clock(m["created_at"])
        self.quote[code].update(at=self.now.isoformat(),bid="0.730",ask="0.731",paper_fill_cap=400,paper_cancel_extra=100)
        self.send(m)
        self.run_tick()
        self.now+=timedelta(seconds=8)
        self.run_tick()
        self.quote[code].update(bid2="0.729",paper_fill_cap=1200)
        self.run_tick()
        e=self.latest(m["client_order_id"])
        self.assertEqual([c["submitted_shares"] for c in e["children"]],[1200,700])
        self.assertEqual((e["status"],e["filled_shares"]),("FILLED",1200))
        self.assertEqual(self.ledger.db.execute("select total from holdings").fetchone()[0],0)

    def test_cross_day_pending_sell_and_stale_tick(self):
        m=dict(EXAMPLES[1],bridge_mode="dry_run")
        self.send(m)
        self.now=clock(m["expire_at"])+timedelta(days=1)
        self.run_tick()
        self.assertEqual(self.latest(m["client_order_id"])["status"],"EXPIRED")
        self.now=clock(self.m["created_at"])+timedelta(seconds=11)
        self.send()
        self.run_tick()
        self.assertEqual(self.latest()["reason_code"],"STALE_QUOTE")

    def test_t1_and_authorized_half(self):
        self.send()
        self.run_tick()
        sell=dict(EXAMPLES[1],bridge_mode="dry_run")
        self.attach_panel().set("EXIT_ONLY")
        self.now=clock(sell["created_at"])
        self.quote[sell["symbol"]].update(at=self.now.isoformat(),bid="0.730",ask="0.731")
        self.send(sell)
        self.run_tick()
        self.assertEqual(self.latest(sell["client_order_id"])["filled_shares"],7000)
        self.assertEqual(self.ledger.db.execute("select total,sellable from holdings").fetchone(),(7000,7000))


@unittest.skipUnless(os.environ.get("QMT_TEST_DSN"),"isolated PostgreSQL test DSN required")
class HistoricalIntegration(unittest.TestCase):
    setUp = LocalBridgeTests.setUp
    def test_real_order_quote_pg_bridge(self):
        import psycopg
        from modules.strategy_hermes import account_v22 as engine
        from modules.strategy_hermes.simulator import Calendar
        from qmt_bridge.server import Account
        from qmt_bridge.service import pump
        from qmt_bridge.strategy import Dispatch
        from uuid import uuid4
        record=json.loads((ROOT/"tests/fixtures/qmt_report_order_20261127.json").read_text("utf8"))
        order=copy.deepcopy(record["source_order"])
        q=record["quote"]
        now=clock(q["received_at"])
        code=order["etf"]
        cfg=dict(self.cfg,allowed_etfs=[code],trading_days=[now.date().isoformat()])
        quotes={code:dict(at=q["book_observed_at"],tradeable=True,bid=q["bid1_cny"],ask=q["ask1_cny"],
                          ask_depth_cny=q["ask1_depth_cny"],lower="0.890",upper="1.086",tick_size="0.001")}
        key=("test","dry_run","fixture-"+uuid4().hex[:12])
        conn=psycopg.connect(os.environ["QMT_TEST_DSN"],autocommit=True)
        self.addCleanup(conn.close)
        account=Account(conn,key,"50000")
        local=DryLedger(self.files.root/"historical.sqlite",key,"50000")
        self.addCleanup(local.close)
        hb=heartbeat(local,now,cfg,quotes,window="RECOVERY")
        account.heartbeat(hb,now)
        self.assertTrue(account.reconcile(now,acknowledge=True,operator="fixture-initialization"))
        state=engine.account("50000")
        state["regime"]="BEAR_DEFENSE"
        for field in ("closed_at","checked","last_block"):
            order.pop(field,None)
        order.update(state="PENDING",retries=0)
        state["orders"].append(order)
        published=json.loads((ROOT/"tests/fixtures/qmt_published_20261127.json").read_text("utf8"))
        self.assertTrue(published["published"])
        self.assertEqual(order["candidate"]["report_id"],published["id"])
        event=dict(id="replay-"+record["source_order"]["id"],kind="quote",etf=code,at=q["received_at"],
                   data_at=q["observed_at"],quote=q)
        engine.quote(state,event,Calendar(["2026-11-27","2026-11-30"]),Dispatch(account))
        self.assertEqual(state["positions"],{})
        self.assertEqual(state["fills"],[])
        parent=order["bridge_parent"]
        original=load(bytes(conn.execute("select raw from qmt_parent where scope=%s and id=%s",
                                         (account.key,parent)).fetchone()[0]))
        extra=dict(original,symbol="512480.SH",source_order_id="rollback-source",client_order_id="rollback-order")
        with conn.transaction(force_rollback=True):
            account.heartbeat(dict(hb,sequence=hb["sequence"]+1,request_link_state="PAUSED"),now)
            account.authorize(original,now)
            with self.assertRaisesRegex(ValueError,"local request link disabled"):
                account.authorize(extra,now)
        with conn.transaction(force_rollback=True):
            account.heartbeat(dict(hb,sequence=hb["sequence"]+1,request_link_state="EXIT_ONLY"),now)
            with self.assertRaisesRegex(ValueError,"LOCAL_PAUSED_NEW_BUY"):
                account.authorize(extra,now)
        with self.assertRaisesRegex(RuntimeError,"injected rollback"),conn.transaction():
            account.authorize(extra,now)
            raise RuntimeError("injected rollback")
        self.assertIsNone(conn.execute("select 1 from qmt_publish where scope=%s and name=%s",
                                       (account.key,"rollback-order.json")).fetchone())
        with conn.transaction(force_rollback=True), tempfile.TemporaryDirectory() as folder:
            from qmt_bridge import operator_link
            from qmt_bridge.integration import project
            tmp = Path(folder)
            queue = LocalFiles(tmp)
            for name in QUEUES:
                (tmp/name).mkdir()
            other = DryLedger(tmp/"race.sqlite",key,"50000")
            try:
                with other.db:
                    operator_link.enroll(other.db)
                operator_link.worker_event(other.db,"ONLINE")
                with other.db:
                    operator_link.change(other.db,"EXIT_ONLY","OPERATOR")
                pump(account,queue,now)
                other.run_once(queue,now,cfg,quotes)
                shadow = copy.deepcopy(state)
                for (raw,) in other.db.execute("select raw from events order by rev"):
                    account.receive(bytes(raw),lambda m,e:project(shadow,m,e,account=account))
                pump(account,queue,now)
                self.assertEqual(shadow["orders"][-1]["state"],"REJECTED")
                self.assertEqual(shadow["positions"],{})
                self.assertEqual(shadow["cash"],state["cash"])
                self.assertEqual(conn.execute("select amount_reserved,shares_reserved from qmt_parent where scope=%s and id=%s",
                                              (account.key,parent)).fetchone(),(0,0))
                self.assertEqual(len(list((tmp/"pending_archive").glob("*.json"))),1)
                self.assertEqual(len(list((tmp/"receipts_archive").glob("*.json"))),2)
            finally:
                other.close()
        pump(account,self.files,now)
        local.run_once(self.files,now,cfg,quotes)
        rows=[bytes(r[0]) for r in local.db.execute("select raw from events order by rev desc")]
        account.receive(rows[0])  # final arrives before ACK
        self.assertEqual(conn.execute("select cash from qmt_account where scope=%s",(account.key,)).fetchone()[0],50000)
        pump(account,self.files,now)
        account.receive(rows[0])
        self.assertEqual(conn.execute("select cash from qmt_account where scope=%s",(account.key,)).fetchone()[0],
                         Decimal("40011.00"))
        self.assertEqual(conn.execute("select shares from qmt_position where scope=%s",(account.key,)).fetchone()[0],9600)
        self.assertEqual(conn.execute("select rev,amount_reserved from qmt_parent where scope=%s and id=%s",
                                     (account.key,parent)).fetchone(),(3,0))
        local.run_once(self.files,now,cfg,quotes)  # ingest both archived receipts before a new sale
        good=heartbeat(local,now,cfg,quotes,window="POST_CLOSE")
        account.heartbeat(good,now)
        self.assertTrue(account.reconcile(now))
        with conn.transaction(force_rollback=True):
            account.heartbeat(dict(good,sequence=good["sequence"]+1,request_link_state="EXIT_ONLY"),now)
            sell = dict(EXAMPLES[1], environment=key[0],bridge_mode=key[1],account_alias=key[2],
                        client_order_id="protected-exit",source_order_id="protected-exit",symbol=code,
                        position_version=good["position_versions"][code],cycle_id=original["cycle_id"],
                        trade_date=now.date().isoformat(),created_at=now.isoformat(),
                        expire_at=(now+timedelta(seconds=20)).isoformat(),target_shares=100)
            account.authorize(sell,now)
            self.assertEqual(conn.execute("select shares_reserved from qmt_parent where scope=%s and id=%s",
                                          (account.key,"protected-exit")).fetchone(),(100,))
        mismatch=copy.deepcopy(good)
        mismatch["sequence"]+=1
        mismatch["positions"][0]["sellable_shares"]=1
        account.heartbeat(mismatch,now)
        self.assertFalse(account.reconcile(now))
        newer=dict(good,sequence=mismatch["sequence"]+1)
        account.heartbeat(newer,now)
        self.assertTrue(account.reconcile(now))
        self.assertTrue(account.lock()[2])
        self.assertTrue(account.reconcile(now,acknowledge=True,operator="test-review"))
        self.files.publish("receipts","bad.json",b"{")
        pump(account,self.files,now)
        self.assertTrue(account.lock()[2])
        self.assertEqual(len(list((self.files.root/"quarantine").iterdir())),1)
        fee=dict(EXAMPLES[4],environment=key[0],bridge_mode=key[1],account_alias=key[2],client_order_id=parent,
                 trade_date=now.date().isoformat(),fee_cny="4.80",reported_at=now.isoformat())
        account.receive(dump(fee))
        account.receive(dump(fee))
        self.assertEqual(conn.execute("select cash from qmt_account where scope=%s",(account.key,)).fetchone()[0],
                         Decimal("40011.20"))
        self.assertFalse(account.healthy(hb,now+timedelta(seconds=40)))
        self.assertFalse(account.reconcile(now))
        print("report",order["candidate"]["report_id"],"symbol",code,"parent",parent,"revisions",4,
              "shares",9600,"cash_after_fee",40011.20)
