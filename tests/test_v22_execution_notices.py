from dataclasses import replace
import json
import os
import unittest
from uuid import uuid4

from modules.strategy_hermes import account_v22 as engine
from modules.strategy_hermes.simulator import Calendar
from modules.strategy_hermes.v22_views import qq_buy_plan
from modules.strategy_hermes.stage2 import outbox
from modules.strategy_hermes.stage2.postgres import PostgresLedger
from modules.strategy_hermes.stage2.settings import Settings
from modules.strategy_hermes.stage2.notifications import _quote_wait_label
from modules.strategy_hermes.stage2.v22_execution_notices import execution_payloads
from modules.strategy_hermes.stage2.v22_replay import FrozenAccount, apply
from test_engine_v22 import DAYS, candidate, published, quote


class ExecutionNotices(unittest.TestCase):
    def setUp(self):
        self.state = engine.account("50000")
        self.calendar = Calendar(DAYS)

    def transitions(self, event):
        changes = []
        apply(self.state, dict(event, _execution_changes=changes), self.calendar)
        return execution_payloads(event, changes, {})

    def test_spread_cancellation_promotion_and_later_fill(self):
        report = published(3)
        self.assertEqual(self.transitions(report), [])
        for seconds in (5, 10, 15):
            self.assertEqual(self.transitions(quote(hour=f"09:35:{seconds:02}", ask1_cny="10.03")), [])
        first = self.state["orders"][0]
        self.assertEqual(first["last_block"], "SPREAD_TOO_WIDE")
        notice, = self.transitions(quote(hour="09:35:20", ask1_cny="10.03"))
        cancelled, promoted = notice["transitions"]
        self.assertEqual([cancelled["type"], promoted["type"]], ["CANCELLED", "PROMOTED"])
        self.assertEqual(cancelled["block"], "SPREAD_TOO_WIDE")
        self.assertEqual(promoted["report_id"], report["id"])
        self.assertEqual(promoted["predecessor_order_id"], cancelled["order_id"])
        self.assertEqual(promoted["buy_priority"], 3)
        self.assertEqual(promoted["budget"], "10000.00")
        self.assertIn("超过 0.25%", notice["text"])
        self.assertIn("等待节点后新报价", notice["text"])
        self.assertNotIn("买入0份", notice["text"])
        filled, = self.transitions(quote(3, hour="09:35:25"))
        actual = self.state["fills"][-1]
        for field in ("order_id", "quantity", "price", "amount", "fee", "data_at"):
            self.assertEqual(filled["transitions"][0][field], actual[field])
        self.assertIn("买入成交", filled["text"])
        self.assertEqual(self.transitions(quote(3, hour="09:35:30")), [])

    def test_red_light_entry_says_the_live_account_does_not_follow(self):
        from test_engine_v22 import V221, risk

        def late_report():
            report = published(1, hour="14:30:00")
            report.update(slot="14:30", regime="RANGE_ROTATION")
            report["id"] += "14:30"
            for row in report["choices"]:
                row["explicit_selection"] = True
            return report

        self.state = engine.account("50000", strategy_revision=V221)
        self.assertEqual(self.transitions(risk(0, "10:00:00")), [])
        self.transitions(late_report())
        filled, = self.transitions(quote(hour="14:31:00"))
        self.assertIs(filled["transitions"][0]["sys_risk_at_open"], True)
        self.assertIn("买入成交", filled["text"])
        self.assertTrue(filled["text"].endswith("｜红灯期间入场，实盘不跟"), filled["text"])
        # The same entry without the RED light carries neither the flag nor the sentence.
        self.state = engine.account("50000", strategy_revision=V221)
        self.transitions(late_report())
        normal, = self.transitions(quote(hour="14:31:00"))
        self.assertNotIn("sys_risk_at_open", normal["transitions"][0])
        self.assertNotIn("红灯", normal["text"])

    def test_ask_depth_cancellation_wait_label_and_fill_wording(self):
        self.transitions(published(3))
        for seconds in (5, 10, 15):
            self.assertEqual(self.transitions(quote(hour=f"09:35:{seconds:02}", ask1_depth_cny="6724.00")), [])
        self.assertEqual(self.state["orders"][0]["last_block"], "ASK_DEPTH_TOO_LOW")
        self.assertEqual(_quote_wait_label("ASK_DEPTH_TOO_LOW"), "盘口卖一总挂单低于流动性门槛20,000元，等待盘口复核")
        notice, = self.transitions(quote(hour="09:35:20", ask1_depth_cny="6724.00"))
        cancelled = notice["transitions"][0]
        self.assertEqual((cancelled["type"], cancelled["block"]), ("CANCELLED", "ASK_DEPTH_TOO_LOW"))
        self.assertIn("已重试 3 次，末次检查盘口卖一总挂单 6,724.00 元低于流动性门槛 20,000 元", notice["text"])
        self.assertIn("｜未成交，释放预占 10,000.00 元", notice["text"])
        filled, = self.transitions(quote(3, hour="09:35:25", ask1_depth_cny="25000.00"))
        self.assertIn("买入成交", filled["text"])
        self.assertIn("盘口卖一总挂单 25,000.00 元", filled["text"])

    def test_promotion_rank_skips_existing_position_and_preserves_fallback_order(self):
        self.transitions(published())
        self.transitions(quote())
        report = published(3, hour="10:35:00")
        # Priority one is already held. The tied priorities keep the original [3, 2] choice order.
        report["sectors"]["3"]["buy_priority"] = 2
        self.transitions(report)
        ranked, skipped = qq_buy_plan(self.state, report["id"])
        self.assertEqual(skipped[candidate(1)["etf"]], "ALREADY_HELD")
        self.assertEqual([c["etf"] for c, _ in ranked], [candidate(3)["etf"], candidate(2)["etf"]])
        msg, = self.transitions(quote(3, hour="10:35:05", price="11"))
        promoted = msg["transitions"][1]
        self.assertEqual((promoted["etf"], promoted["buy_priority"]), (ranked[1][0]["etf"], 2))
        self.assertIn("第 2 顺位", msg["text"])

    def test_sale_uses_ledger_fill_and_report_reason(self):
        self.transitions(published())
        self.transitions(quote())
        weak = dict(published(day=1), choices=[], sectors={"1": {"state": "WEAK"}})
        self.transitions(weak)
        msg, = self.transitions(quote(day=1))
        item, = msg["transitions"]
        self.assertEqual(item["action"], "REDUCE")
        self.assertEqual(item["report_id"], weak["id"])
        self.assertEqual(item["reason"], "AI_FIRST_WEAK_REDUCE")
        self.assertEqual(item["quantity"], self.state["fills"][-1]["quantity"])
        self.assertIn("减仓成交", msg["text"])


@unittest.skipUnless(os.environ.get("STAGE2_TEST_ENV_FILE"), "isolated PostgreSQL required")
class DurableNotices(unittest.TestCase):
    def test_rollback_replay_and_ordered_retry(self):
        settings = Settings.read(os.environ["STAGE2_TEST_ENV_FILE"])
        self.assertEqual(settings.env, "test")
        ns = "stock-v4:test:v22:" + uuid4().hex
        ledger = PostgresLedger(replace(settings, namespace=ns), "FROZEN")
        ledger.migrate()
        store = FrozenAccount(ledger)
        store.qq_enabled = True
        store.initialize("50000", DAYS)
        try:
            report = published(3)
            store.process(report)
            with ledger._connect() as conn:
                conn.execute("INSERT INTO outbox(ns,report_id,event_key,target,payload) VALUES"
                             "(%s,%s,%s,'octop','{}')", (ns, report["id"], "report:" + report["id"]))
            for second in (5, 10, 15):
                store.process(quote(hour=f"09:35:{second:02}", ask1_cny="10.03"))
            failed = quote(hour="09:35:20", ask1_cny="10.03")
            with self.assertRaisesRegex(RuntimeError, "rollback"):
                with ledger._connect() as conn, conn.transaction():
                    store.process_locked(conn, failed)
                    raise RuntimeError("rollback")
            self.assertEqual(store.read()["orders"][0]["state"], "PENDING")
            store.process(failed)
            store.process(failed)
            fill = quote(3, hour="09:35:25")
            store.process(fill)
            store.process(fill)
            with ledger._connect() as conn:
                records = conn.execute("SELECT payload FROM outbox WHERE ns=%s ORDER BY id", (ns,)).fetchall()
            self.assertEqual(len(records), 3)
            self.assertEqual([x["type"] for x in json.loads(records[1][0])["transitions"]], ["CANCELLED", "PROMOTED"])
            self.assertEqual(json.loads(records[2][0])["transitions"][0]["etf"], candidate(3)["etf"])
            report_msg = outbox.claim(ledger, "octop")
            self.assertTrue(report_msg.event_key.startswith("report:"))
            outbox.finish(ledger, report_msg, None)
            first = outbox.claim(ledger, "octop")
            self.assertEqual(first.payload["account_event_id"], failed["id"])
            outbox.finish(ledger, first, "TimeoutError", retry_delay=60)
            self.assertIsNone(outbox.claim(ledger, "octop"))
            with ledger._connect() as conn:
                conn.execute("UPDATE outbox SET next_attempt=clock_timestamp() WHERE ns=%s AND id=%s", (ns,first.id))
            retry = outbox.claim(ledger, "octop")
            self.assertEqual(first.payload, retry.payload)
            outbox.finish(ledger, retry, "DeliveryPermanent", terminal=True)
            self.assertEqual(outbox.claim(ledger, "octop").payload["account_event_id"], fill["id"])
        finally:
            with ledger._connect() as conn, conn.transaction():
                for table in ("outbox", "v22_test_receipts", "v22_test_accounts"):
                    conn.execute(f"DELETE FROM {table} WHERE ns=%s", (ns,))
