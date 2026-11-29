"""Exercise the independent paper venue snapshot and the server's reconciliation latch."""
import copy
import os
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from qmt_bridge.local import DryLedger
from qmt_bridge.protocol import clock, dump, load, scope, validate
from qmt_bridge.runner import heartbeat
from qmt_bridge.server import Account, order_differences
from test_qmt_bridge import EXAMPLES


class PaperSnapshotTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.now = clock(EXAMPLES[0]["created_at"])
        self.command = dict(EXAMPLES[0], account_alias="recon-" + uuid4().hex, bridge_mode="dry_run")
        self.scope = scope(self.command)
        self.cfg = dict(stop_file=str(Path(folder.name)/"STOP"), allowed_etfs=["512480.SH"],
                        trading_days=[self.now.date().isoformat()], max_quote_age_s=10,
                        max_single_buy_cny="10000", max_daily_buy_cny="10000", max_daily_buy_count=1,
                        minimum_fee="5", fee_rate="0.0001")
        self.quotes = {"512480.SH": dict(at=self.now.isoformat(), tradeable=True,
                        bid="0.708", ask="0.709", tick_size="0.001", lower="0.600", upper="0.810",
                        ask_depth_cny="30000")}
        self.ledger = DryLedger(Path(folder.name)/"orders.sqlite", self.scope, "50000")
        self.addCleanup(self.ledger.close)

    def snapshot(self):
        return heartbeat(self.ledger, self.now, self.cfg, self.quotes, window="RECOVERY")

    def external_order(self, name, time, fill_cap):
        child = dict(attempt_id="a1", order_remark=name, order_id=name, order_sysid="sys-" + name,
                     submitted_at=time.isoformat(), symbol="512480.SH", side="BUY", submitted_shares=100, price="0.709")
        self.ledger.venue.submit(child, time, dict(paper_fill_cap=fill_cap))

    def test_venue_snapshot_survives_missing_local_order_record(self):
        yesterday = self.now - timedelta(days=1)
        self.external_order("yesterday-filled", yesterday, 100)
        self.external_order("yesterday-open", yesterday, 0)
        self.external_order("today-partial", self.now, 25)
        proof = self.snapshot()["reconciliation"]
        self.assertEqual(proof["receipt_watermarks"], {})
        self.assertTrue(proof["orders_query_ok"] and proof["trades_query_ok"])
        self.assertEqual({o["order_remark"]: o["filled_shares"] for o in proof["orders"]},
                         {"yesterday-open": 0, "today-partial": 25})
        self.assertEqual([f["shares"] for f in proof["trades"]], [25])

    def test_shared_contract_number_requires_unique_ownership(self):
        child = dict(order_sysid="exchange-contract", attempt_id="a1", state="CANCELLED", submitted_shares=100)
        events = [dict(client_order_id="p1", symbol="512480.SH", side="BUY", fills=[],
                       children=[dict(child, order_id="desk-1", order_remark="ref-1")]),
                  dict(client_order_id="p2", symbol="159915.SZ", side="BUY", fills=[],
                       children=[dict(child, order_id="desk-2", order_remark="ref-2")])]
        rows = [dict(child, symbol=e["symbol"], side="BUY") for e in events]
        self.assertEqual(order_differences(events, rows), [])
        del rows[0]["symbol"]
        codes = {d["code"] for d in order_differences(events, rows)}
        self.assertIn("AMBIGUOUS_ORDER_IDENTITY", codes)
        rows[0]["order_id"] = "desk-1"
        self.assertEqual(order_differences(events, rows), [])
        rows[0]["order_remark"] = "ref-2"
        self.assertIn("AMBIGUOUS_ORDER_IDENTITY", {d["code"] for d in order_differences(events, rows)})

    def test_legacy_no_side_is_limited_to_uniquely_matched_paper_rows(self):
        child = dict(attempt_id="a1", state="CANCELLED", submitted_shares=100,
                     order_remark="ref-1", order_id="desk-1")
        event = dict(client_order_id="p1", symbol="512480.SH", side="BUY", fills=[], children=[child])
        row = {k: v for k, v in child.items() if k != "order_remark"}
        self.assertEqual(order_differences([event], [row], legacy_paper=True), [])
        self.assertIn("side", [d.get("field") for d in order_differences([event], [row])])
        row = {k: v for k, v in child.items() if k != "order_id"}
        self.assertIn("NO_MATCHING_BROKER_ID", [d["code"] for d in order_differences([event], [row],
                                                                                  legacy_paper=True)])

    def test_failed_venue_query_is_reported(self):
        import sqlite3
        with patch.object(self.ledger.venue, "reconciliation", side_effect=sqlite3.OperationalError):
            proof = self.snapshot()["reconciliation"]
        self.assertFalse(proof["orders_query_ok"])
        self.assertFalse(proof["trades_query_ok"])


@unittest.skipUnless(os.environ.get("QMT_TEST_DSN"), "isolated PostgreSQL test DSN required")
class OrderReconciliationTests(unittest.TestCase):
    setUp = PaperSnapshotTests.setUp
    snapshot = PaperSnapshotTests.snapshot
    external_order = PaperSnapshotTests.external_order

    def connect_account(self):
        import psycopg
        self.conn = psycopg.connect(os.environ["QMT_TEST_DSN"], autocommit=True)
        self.addCleanup(self.conn.close)
        self.account = Account(self.conn, self.scope, "50000")
        self.initial = self.snapshot()
        self.account.heartbeat(self.initial, self.now)
        self.assertTrue(self.account.reconcile(self.now, acknowledge=True, operator="test-initialization"))

    def buy(self, fill_cap, *, legacy=False):
        self.account.authorize(self.command, self.now)
        filename = validate("pending", self.command, self.scope)
        self.ledger.ingest("pending", filename, dump(self.command), self.now)
        self.quotes["512480.SH"]["paper_fill_cap"] = fill_cap
        self.ledger.execute(self.command["client_order_id"], self.now, self.cfg, self.quotes)
        for (raw,) in self.ledger.db.execute("select raw from events order by rev"):
            receipt = load(raw)
            if legacy:
                for child in receipt["children"]:
                    for field in ("symbol", "side", "order_record_version"):
                        child.pop(field, None)
            self.account.receive(dump(receipt))

    def check(self, sample):
        self.account.heartbeat(sample, self.now)
        good = self.account.reconcile(self.now)
        differences = self.conn.execute("select differences from qmt_recon_result where scope=%s and seq=%s",
                                        (self.account.key, sample["sequence"])).fetchone()[0]
        return good, differences

    def test_unmatched_real_venue_order_halts_until_review_of_new_snapshot(self):
        self.connect_account()
        self.external_order("outside", self.now, 0)
        sample = self.snapshot()
        good, diff = self.check(sample)
        self.assertFalse(good)
        self.assertIn(dict(code="UNMATCHED_VENUE_ORDER", remark="outside", state="SUBMITTED"), diff)
        self.assertTrue(self.account.lock()[2])
        # A replay of a previously passing sequence cannot reverse the halt.
        self.assertFalse(self.account.reconcile(self.now, sample=self.initial, acknowledge=True, operator="test-review"))
        self.assertTrue(self.account.lock()[2])
        self.assertFalse(self.account.reconcile(self.now, acknowledge=True, operator="test-review"))
        conflict = copy.deepcopy(sample)
        conflict["reconciliation"]["orders"] = []
        with self.assertRaisesRegex(ValueError, "conflicting reconciliation heartbeat"):
            self.account.heartbeat(conflict, self.now)
        with self.ledger.venue.db:
            self.ledger.venue.db.execute("delete from orders where remark='outside'")
        self.assertTrue(self.check(self.snapshot())[0])
        self.assertTrue(self.account.lock()[2])
        self.assertTrue(self.account.reconcile(self.now, acknowledge=True, operator="test-review"))
        self.assertFalse(self.account.lock()[2])

    def test_settled_children_match_after_fee_event_and_from_legacy_heartbeat(self):
        self.connect_account()
        self.buy(100000, legacy=True)
        final = load(self.ledger.db.execute("select raw from events order by rev desc limit 1").fetchone()[0])
        self.assertEqual(final["status"], "FILLED")
        self.account.receive(dump(dict(EXAMPLES[4], environment=self.scope[0], bridge_mode=self.scope[1],
                    account_alias=self.scope[2], client_order_id=self.command["client_order_id"],
                    trade_date=self.command["trade_date"], settled_revision=final["revision"],
                    revision=final["revision"]+1, fee_cny=final["fee_cny"])))
        self.assertEqual(self.check(self.snapshot()), (True, []))
        legacy = self.snapshot()
        legacy["reconciliation"]["orders"] = [{k: v for k, v in c.items() if k not in
                                              ("side", "order_record_version")} for c in final["children"]]
        self.assertNotIn("filled_shares", legacy["reconciliation"]["orders"][0])
        self.assertEqual(self.check(legacy), (True, []))
        # The protocol example lacks the optional child symbol. Independently
        # match a uniquely identifiable legacy query without a strategy remark.
        for broker_id in ("order_id", "order_sysid"):
            sample = self.snapshot()
            child = sample["reconciliation"]["orders"][0]
            sample["reconciliation"]["orders"] = [{k: child[k] for k in ("state", "submitted_shares", broker_id)}]
            self.assertEqual(self.check(sample), (True, []))

    def test_order_identity_state_and_quantities_with_conflicting_receipts(self):
        self.connect_account()
        self.buy(100000)
        for field, value in (("state", "CANCEL_PENDING"), ("submitted_shares", 1), ("filled_shares", 0),
                             ("symbol", "510300.SH"), ("side", "SELL"), ("order_id", "different"), ("order_sysid", "different")):
            with self.subTest(field=field):
                sample = self.snapshot()
                child = sample["reconciliation"]["orders"][0]
                child[field] = value
                good, diff = self.check(sample)
                self.assertFalse(good)
                self.assertIn(field, [d.get("field") for d in diff if d["code"] == "ORDER_FIELD_MISMATCH"])
        sample = self.snapshot()
        child = sample["reconciliation"]["orders"][0]
        self.assertEqual((child.pop("side"), child.pop("order_record_version")), ("BUY", 2))
        good, diff = self.check(sample)
        self.assertFalse(good)
        self.assertIn("side", [d.get("field") for d in diff])
        sample = self.snapshot()
        sample["reconciliation"]["receipt_watermarks"] = {}
        self.assertIn("RECEIPT_WATERMARK_BEHIND", [d["code"] for d in self.check(sample)[1]])
        sample = self.snapshot()
        sample["reconciliation"]["orders"] = []
        self.assertIn("MISSING_VENUE_ORDER", [d["code"] for d in self.check(sample)[1]])
        sample = self.snapshot()
        child = sample["reconciliation"]["orders"][0]
        sample["reconciliation"]["orders"].append(dict(child, order_remark="another"))
        self.assertIn("DUPLICATE_ORDER_ID", [d["code"] for d in self.check(sample)[1]])
        sample = self.snapshot()
        child = sample["reconciliation"]["orders"][0]
        sample["reconciliation"]["orders"].append(copy.copy(child))
        self.assertIn("DUPLICATE_ORDER_REMARK", [d["code"] for d in self.check(sample)[1]])

    def test_unsettled_parent_stays_halted_even_when_venue_agrees(self):
        self.connect_account()
        self.buy(100)
        sample = self.snapshot()
        self.assertEqual(sample["reconciliation"]["orders"][0]["state"], "PARTIAL_FILLED")
        good, diff = self.check(sample)
        self.assertFalse(good)
        self.assertEqual([d["code"] for d in diff], ["UNSETTLED_PARENT"])
