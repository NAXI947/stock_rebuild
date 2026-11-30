from pathlib import Path
from datetime import timedelta
from tempfile import TemporaryDirectory
import time
import unittest
from qmt_bridge import operator_link
from qmt_bridge.observation import Inbox,micros,expected
from qmt_bridge.protocol import clock,dump
from qmt_bridge.transport import LocalFiles,QUEUES
import test_qmt_observation as observation_tests


class ProtectiveChecks(unittest.TestCase):
    def setUp(self):
        observation_tests.ObservationTests.setUp(self)
        self.cfg.update(observation_panel=True,hold_submit_check=True,
                        stop_file=str(Path(self.tmp.name)/"stop"),ledger=str(Path(self.tmp.name)/"managed.db"),
                        windows_start_us=micros()+2000000,business_start=self.msg["created_at"],
                        opening_position=dict(symbol=self.msg["symbol"],cycle=self.msg["cycle_id"],version=0,
                                              total=1200,sellable=1000,mark="1.00"))
        self.box=Inbox(self.cfg)
        self.box.enroll(self.files)
        self.ui=operator_link.Operator(self.cfg)
        self.box.progress("ONLINE")
        self.box.next()
        self.ui.set("EXIT_ONLY")
        self.sell=dict(self.msg,side="SELL",target_shares=1000,action_type="CLOSE_ALL",sell_ratio="1.0",
                       min_sell_price="1.00",max_buy_price=None,target_amount_cny=None,
                       urgency="FORCE_EXIT",reason_code="STOP_LOSS_HIT")
        self.anchor=dict(self.anchor,business_at=self.msg["created_at"],wall_us=micros())

    def get(self,msg):
        self.box.ingest("pending",self.name,dump(msg),self.anchor)
        return self.box.next()

    def receipt(self,raw):
        return dump(dict(expected(raw),session=self.box.session,environment="test",bridge_mode="dry_run",
                         account_alias=self.box.key[2],read_us=micros()))

    def test_exit_only_rejects_new_buy(self):
        self.assertIsNone(self.get(self.msg))
        with self.box.transaction() as db:
            self.assertEqual(db.execute("select blocked,first_read from inbox").fetchone(),("LOCAL_PAUSED_NEW_BUY",None))

    def test_profit_with_owned_position_would_pass(self):
        body=self.receipt(self.get(dict(self.sell,reason_code="TRAILING_TAKE_PROFIT")))
        self.box.path.with_suffix(".release").touch()
        self.assertEqual(self.box.confirm(body),"WOULD_ALLOW")
        self.box.flush(self.files)
        self.assertEqual(self.files.list("model_receipts"),[self.name])

    def test_stopped_after_claim_never_resurrects(self):
        body=self.receipt(self.get(self.sell))
        self.assertEqual(self.box.confirm(body),"WAIT")
        self.ui.set("STOPPED")
        self.box.path.with_suffix(".release").touch()
        self.assertEqual(self.box.confirm(body),"LINK_STOPPED")
        self.ui.set("ACTIVE")
        self.assertEqual(Inbox(self.cfg).confirm(body),"LINK_STOPPED")

    def test_stop_then_resume_before_check(self):
        body=self.receipt(self.get(self.sell))
        self.assertEqual(self.box.confirm(body),"WAIT")
        self.ui.set("STOPPED");self.ui.set("ACTIVE")
        self.box.path.with_suffix(".release").touch()
        self.assertNotEqual(self.box.confirm(body),"WOULD_ALLOW")

    def test_position_bounds(self):
        for changes in (dict(target_shares=1100),dict(position_version=2),dict(cycle_id="foreign")):
            msg=dict(self.sell,**changes)
            msg["client_order_id"]+=str(len(changes))+str(list(changes)[0])
            self.box.ingest("pending",msg["client_order_id"]+".json",dump(msg),self.anchor)
            self.assertIsNone(self.box.next())
