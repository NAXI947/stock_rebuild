import copy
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
        self.cfg=dict(self.msg,session="session-1",ledger=str(root/"state.db"),sftp=dict(host="node",root="/isolated"))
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
