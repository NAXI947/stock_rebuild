"""Execution-side QQ transition journal, loss detection and relay tests."""
import json
import os
import socket
import tempfile
import threading
import unittest
from contextlib import closing
from datetime import timedelta
from pathlib import Path
from unittest.mock import Mock

from qmt_bridge.link_alerts import Monitor, market_open, send
from qmt_bridge.protocol import clock, dump


class LinkAlertsTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.queue = Path(tmp.name)
        for directory in ("heartbeat","heartbeat_archive"):
            (self.queue/directory).mkdir()
        self.at = clock("2026-11-27T10:00:00+08:00")
        self.days = {"2026-11-27":True,"2026-11-28":False}
        self.mon = self.monitor()
        self.seq=0

    def monitor(self):
        m = Monitor(self.queue/"alerts.db","panel")
        self.addCleanup(m.db.close)
        return m

    def scan(self, at):
        self.mon.scan(self.queue,at,lambda t:market_open(self.days,t))

    def publish(self, mode, events):
        self.seq+=1
        ts=self.at.isoformat()
        heartbeat=dict(schema_version="qmt_bridge_v2",environment="test",bridge_mode="dry_run",account_alias="panel",
                       sequence=self.seq,reported_at=ts,executor_progress_at=ts,snapshot_at=None,
                       account_query_ok=False,qmt_connected=False,kill_switch_active=False,position_versions={},
                       request_link_state=mode,link_transitions=[
                           dict(id=i,at=ts,mode=m,source=s) for i,m,s in events])
        (self.queue/"heartbeat"/f"hb_{self.seq}.json").write_bytes(dump(heartbeat))
        self.scan(self.at)

    def test_fast_transitions_archive_replay_and_stale(self):
        self.publish("STOPPED",[(1,"STOPPED","OPERATOR")])
        self.assertEqual(self.mon.db.execute("select count(*) from notices").fetchone()[0],0)
        events=[(2,"ACTIVE","OPERATOR"),(3,"EXIT_ONLY","OPERATOR"),(4,"PAUSED","WORKER_LOST")]
        self.publish("PAUSED",events)
        self.mon=self.monitor()
        (self.queue/"heartbeat/hb_2.json").rename(self.queue/"heartbeat_archive/hb_2.json")
        self.publish("ACTIVE",events+[(5,"ACTIVE","OPERATOR")])
        self.scan(self.at+timedelta(seconds=31))
        self.scan(self.at+timedelta(seconds=32))
        lines=self.mon.db.execute("select text from notices order by rowid").fetchall()
        self.assertEqual(len(lines),3)
        self.assertIn("暂停新开",lines[0][0])
        self.assertIn("接收程序离线",lines[1][0])
        self.assertIn("高优先级",lines[1][0])
        self.assertIn("30 秒",lines[2][0])
        self.assertFalse(market_open(self.days,self.at.replace(hour=12)))
        self.assertFalse(market_open(self.days,self.at+timedelta(days=1)))

    @unittest.skipIf(os.name=="nt","uses Linux execution backend and Unix relay")
    def test_qq_relay_and_uncertain_restart(self):
        from modules.strategy_hermes.stage2.outbox import DeliveryUncertain
        self.scan(self.at)
        self.publish("EXIT_ONLY",[(1,"EXIT_ONLY","OPERATOR")])
        path=self.queue/"bridge.sock"
        received=[]
        with closing(socket.socket(socket.AF_UNIX)) as relay:
            relay.bind(str(path))
            relay.listen()
            relay.settimeout(4)
            def serve():
                conn,_=relay.accept()
                with conn,conn.makefile("rb") as stream:
                    msg=json.loads(stream.readline())
                    received.append(msg)
                    reply=dict(protocol=msg["protocol"],id=msg["id"],result={"status":"ACCEPTED"})
                    conn.sendall(dump(reply)+b"\n")
            worker=threading.Thread(target=serve)
            worker.start()
            self.mon.flush(lambda k,t:send(path,k,t),0)
            worker.join(5)
        self.assertEqual(received[0]["operation"],"qq")
        self.assertEqual(received[0]["payload"]["event_key"],"qmt-link:panel:change:1")
        self.publish("PAUSED",[(2,"PAUSED","LEASE_LOST")])
        self.mon.flush(Mock(side_effect=ConnectionError),1)
        self.mon.flush(Mock(side_effect=DeliveryUncertain("ambiguous")),10)
        self.mon=self.monitor()
        guard=Mock()
        self.mon.flush(guard,999)
        guard.assert_not_called()
        self.assertEqual(self.mon.db.execute("select state from notices order by rowid").fetchall(),
                         [("ACCEPTED",),("UNCERTAIN",)])
