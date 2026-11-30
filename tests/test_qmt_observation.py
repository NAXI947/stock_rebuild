from pathlib import Path
from tempfile import TemporaryDirectory
import json
import re
import unittest

from qmt_bridge import embedded_observation as model
from qmt_bridge.observation import Inbox, check_model, micros
from qmt_bridge.protocol import dump,load
from qmt_bridge.transport import LocalFiles,QUEUES


class ObservationTests(unittest.TestCase):
    def setUp(self):
        self.tmp=TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root=Path(self.tmp.name)
        self.files=LocalFiles(root)
        for name in QUEUES:
            (root/name).mkdir()
        spec=Path(__file__).resolve().parents[1]/"docs/hermes_qmt_sftp.md"
        if not spec.exists():
            spec=Path(__file__).resolve().parents[2]/"doc/hermes_qmt_sftp.md"
        self.msg=json.loads(re.findall(r"```json\n(.*?)\n```",spec.read_text("utf8"),re.S)[0])
        self.msg.update(account_alias="observe-test",bridge_mode="dry_run",environment="test")
        self.cfg=dict(self.msg,server_minus_windows_us=0,clock_uncertainty_us=0,session="session-1",ledger=str(root/"state.db"),sftp=dict(host="node",root="/isolated"))
        self.anchor=dict(self.cfg,wall_us=micros(),business_at=self.msg["created_at"])
        self.box=Inbox(self.cfg)
        self.box.enroll(self.files)
        self.name=self.msg["client_order_id"]+".json"
        self.raw=dump(self.msg)
        model.ALIAS=self.cfg["account_alias"]
        model.SESSION=self.cfg["session"]

    def ingest(self):
        self.box.ingest("pending",self.name,self.raw,self.anchor)

    def test_restart_before_and_after_post_and_transfer(self):
        self.ingest()
        raw=self.box.next()
        self.box=Inbox(self.cfg)
        self.assertEqual(self.box.next(),raw)
        reply=model.interpret(raw)
        self.box.confirm(dump(reply))
        self.box=Inbox(self.cfg)
        self.ingest()
        self.assertIsNone(self.box.next())
        self.box.confirm(dump(reply))
        self.box.flush(self.files)
        self.box.flush(self.files)
        proof=load(self.files.read("model_receipts",self.name))
        check_model(raw,proof["model"],self.box.key,self.cfg["session"])
        self.assertEqual(self.files.list("model_receipts"),[self.name])
        self.assertEqual(len(self.files.list("receipts")),2)
        self.assertFalse(any(Path(self.tmp.name).glob("*.paper.sqlite")))
        self.assertEqual((proof["model"]["op_type"],proof["model"]["volume"]),(23,self.msg["target_shares"]))

    def test_mismatch_is_persisted_and_blocked(self):
        self.ingest()
        reply=model.interpret(self.box.next())
        reply["op_type"]=24
        with self.assertRaises(ValueError):
            self.box.confirm(dump(reply))
        self.assertIsNone(Inbox(self.cfg).next())
        with self.box.transaction() as db:
            self.assertEqual(db.execute("select reason from faults").fetchone()[0],"MODEL_MISMATCH")

    def test_same_id_different_payload_blocked(self):
        self.ingest()
        self.box.ingest("pending",self.name,dump(dict(self.msg,target_shares=100)),self.anchor)
        self.assertIsNone(self.box.next())

    def test_scope_expiry_and_existing_ledger(self):
        with self.assertRaises(FileExistsError):
            self.box.enroll(self.files)
        with self.assertRaises(ValueError):
            self.box.ingest("pending",self.name,dump(dict(self.msg,account_alias="other")),self.anchor)
        self.anchor["wall_us"]=1
        self.ingest()
        self.assertIsNone(self.box.next())
        with self.assertRaises(ValueError):
            with Inbox(dict(self.cfg,session="another")).transaction():
                pass

    def test_sell_mapping_and_quantity_type(self):
        for side,op in [("BUY",23),("SELL",24)]:
            self.assertEqual(model.interpret(dump(dict(self.msg,side=side)))["op_type"],op)
        with self.assertRaises(ValueError):
            model.interpret(dump(dict(self.msg,target_shares=True)))

    def test_loopback_actual_get_post_and_duplicate(self):
        import threading
        import urllib.request
        import urllib.error
        from queue import Queue
        from qmt_bridge.observation import serve
        from qmt_bridge.protocol import digest
        stop=threading.Event()
        port=Queue()
        cred="x"*32
        worker=threading.Thread(target=serve,args=(dict(self.cfg,token=cred,port=0),stop,port.put))
        worker.start()
        self.addCleanup(worker.join,3)
        self.addCleanup(stop.set)
        url="http://127.0.0.1:"+str(port.get(timeout=3))
        def request(path, data=None, secret=cred):
            req=urllib.request.Request(url+path,data=data,headers={"Authorization":"Bearer "+secret})
            return urllib.request.urlopen(req,timeout=2)
        with self.assertRaises(urllib.error.HTTPError) as failed:
            request("/v1/instructions/next",secret="wrong")
        self.assertEqual(failed.exception.code,403)
        failed.exception.close()
        self.ingest()
        with request("/v1/instructions/next") as reply:
            body=reply.read()
            self.assertEqual(reply.headers["X-Content-SHA256"],digest(body))
        receipt=dump(model.interpret(body))
        for _ in range(2):
            with request("/v1/model-receipts",receipt) as reply:
                self.assertEqual((reply.status,load(reply.read())),(200,{"stored":True}))
        with request("/v1/instructions/next") as reply:
            self.assertEqual(reply.status,204)

    def test_clock_bound_and_missing_original_database(self):
        cfg=dict(self.cfg,server_minus_windows_us=31000000,clock_uncertainty_us=40000)
        box=Inbox(cfg)
        box.ingest("pending",self.name,self.raw,self.anchor)
        self.assertIsNone(box.next())
        missing=Inbox(dict(self.cfg,ledger=str(Path(self.tmp.name)/"absent.sqlite")))
        import sqlite3
        with self.assertRaises(sqlite3.OperationalError):
            missing.next()
        self.assertFalse(missing.path.exists())
