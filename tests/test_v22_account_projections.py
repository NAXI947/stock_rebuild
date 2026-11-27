"""Report and cache projections share the live ledger and keep independent clocks."""
from dataclasses import replace
import json
import os
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from modules.strategy_hermes.ledger import encode
from modules.strategy_hermes.simulator import V2_2, moment
from modules.strategy_hermes.stage2.etf_representativeness import freeze_policy
from modules.strategy_hermes.stage2.market_notices import stream_key
from modules.strategy_hermes.stage2.outbox import ACCOUNT_PUBLISH, dispatch, redis_delivery
from modules.strategy_hermes.stage2.postgres import PostgresLedger
from modules.strategy_hermes.stage2.v22_replay import LiveAccount
from modules.strategy_hermes.stage2.worker import planned_at
from modules.strategy_hermes.v22_views import report_order_statistics
from test_engine_v22 import DAYS, candidate, published, quote
from test_stage1 import A, report
import test_stage2_postgres as fixtures
from tools import production_live_audit, stage2_live_audit


class OrderScope(unittest.TestCase):
    def test_origin_including_promotion_and_older_exit(self):
        day = DAYS[0]
        at = day + "T10:35:00+08:00"
        src = dict(etf="A", action="BUY", state="FILLED", at=at)
        state = dict(orders=[
            dict(src, id="later:A:BUY", candidate={"report_id": "r"}),
            dict(src, id="r:B:EXIT", etf="B", action="EXIT", state="PENDING"),
            dict(src, id="x", report_id="r", state="PENDING", last_block="HALTED"),
            dict(src, id="r:A:BUY", candidate={"report_id": "previous"}),
            dict(src, id="r:suffix:A:BUY", state="CANCELLED"),
        ], positions={"B": {"book": {"lots": [{"remaining": 100, "sellable_from": DAYS[1]}]}}}, last_event_at=at)
        self.assertEqual(report_order_statistics(state, "r"),
                         dict(total=3, by_action={"BUY": 2, "EXIT": 1}, by_status={"FILLED": 1, "PENDING": 2},
                              by_block={"WAIT_T1": 1, "HALTED": 1}))


@unittest.skipUnless(os.environ.get("STAGE2_TEST_ENV_FILE"), "requires isolated PostgreSQL and Redis")
class AccountProjections(unittest.TestCase):
    clean = fixtures.StageTwo.clean

    def setUp(self):
        fixtures.StageTwo.setUp(self)
        self.store = PostgresLedger(replace(self.settings, env="development", evaluation_rule=V2_2), "LIVE")
        self.account = LiveAccount(self.store)
        self.account.initialize("50000", DAYS)
        self.addCleanup(self.clean_account)
        self.publication = published(2)

        def project(conn, saved, context, *, deferred_notices):
            event = dict(self.publication, id=saved["id"], at=saved["at"], data_at=saved["data_as_of"])
            return self.account.process_locked(conn, event, deferred_notices=deferred_notices)

        self.store.v22_worker = SimpleNamespace(is_live=True, published=project)

    def clean_account(self):
        with self.store._connect() as conn:
            conn.execute("DELETE FROM v22_receipts WHERE ns=%s", (self.ns,))
            conn.execute("DELETE FROM v22_accounts WHERE ns=%s", (self.ns,))

    def publish(self):
        slot, day = "09:35", DAYS[0]
        task = self.store.claim_round(day, slot, planned_at(day, slot))
        event = report("entry", day, slot, [(A, "新增")])
        frozen = dict(mapping=self.map, policy=freeze_policy(self.map, moment(self.publication["at"]), mode="V3_ENFORCE"),
                      pairs={})
        return self.store.publish(task, event, DAYS, {}, {"etf_recommendations":{"sectors":{}}},
                                  etf_projection=frozen, v22_context={}, targets=("redis",))

    def deliver(self):
        self.assertEqual(dispatch(self.store, "redis", lambda event: redis_delivery(self.store, self.cache, event)), "SENT")

    def test_committed_report_then_fill_and_cancel_refresh_cache(self):
        saved = self.publish()
        frozen = saved["input_meta"]["representation"]["statistics"]["orders"]
        self.assertEqual(frozen, dict(total=2, by_action={"BUY":2}, by_status={"PENDING":2}, by_block={"WAIT_PRICE":2},
                                      source="v22_accounts", scope="AT_PUBLICATION", as_of=saved["at"]))
        view = self.ns + ":snap:hermes:"
        self.deliver()
        first = json.loads(self.cache.get(view+"cycle_positions"))
        self.assertEqual([row["status"] for row in first["positions"]], ["WAIT_BUY", "WAIT_BUY"])
        self.assertEqual(first["metadata"]["account_revision"], 1)
        self.assertEqual(self.cache.xlen(stream_key(self.ns)), 1)

        tick = quote()
        with patch("modules.strategy_hermes.stage2.entry_admission.read_states",
                   return_value={candidate(i)["etf"]: {"status":"READY"} for i in (1, 2)}):
            self.account.process(tick)
            self.account.process(tick)
            self.account.process(quote(2, hour="09:35:10", ask1_cny=None))
        self.assertEqual(report_order_statistics(self.account.read(), "entry")["by_status"], {"FILLED":1, "CANCELLED":1})
        self.deliver()
        second = json.loads(self.cache.get(view+"cycle_positions"))
        totals = json.loads(self.cache.get(view+"accuracy_stats"))
        self.assertEqual(sorted(row["status"] for row in second["positions"]), ["CANCELLED", "OPEN"])
        self.assertEqual(second["metadata"], totals["metadata"])
        self.assertEqual(totals["evaluation"]["open_or_pending"], 1)
        self.assertEqual(totals["evaluation"]["cancelled_before_entry"], 1)
        self.assertEqual(second["metadata"]["account_revision"], 3)
        self.assertEqual(second["metadata"]["account_as_of"], self.account.read()["last_event_at"])
        self.assertEqual(self.cache.xlen(stream_key(self.ns)), 1)
        self.assertEqual(dispatch(self.store, "redis", None), "EMPTY")
        # A stalled worker read before the later account transitions.
        self.assertEqual(self.cache.eval(ACCOUNT_PUBLISH, 3, view+"account_revision", view+"cycle_positions",
                                         view+"accuracy_stats", 1, encode(first), "{}"), 0)
        self.assertEqual(json.loads(self.cache.get(view+"cycle_positions")), second)
        self.assertEqual(self.store.report("entry")["input_meta"]["representation"]["statistics"]["orders"], frozen)
        with self.store._connect() as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM simulation_orders WHERE ns=%s", (self.ns,)).fetchone()[0], 0)
        now = moment(tick["at"])
        live = production_live_audit.audit(self.store, now.date(), now)
        self.assertEqual(live["day_totals"], dict(simulation_orders=2, simulation_fills=1,
                                                  actual_trades=0, simulation_source="v22_accounts"))
        self.assertEqual(live["rounds"][0]["simulation_orders"], {"BUY": 2})
        next_day = moment(DAYS[1] + "T09:35:00+08:00")
        self.assertEqual(production_live_audit.audit(self.store, next_day.date(), next_day)["day_totals"]["simulation_orders"], 0)
        trial = stage2_live_audit.audit(self.store, next_day.date().isoformat(), next_day)
        self.assertEqual((trial["simulation_orders"], trial["simulation_fills"], trial["simulation_source"]),
                         (2, 1, "v22_accounts"))

    def test_projection_failure_rolls_back_account_report_receipt_and_delivery(self):
        with patch("modules.strategy_hermes.stage2.etf_support_facts.finalize_support_facts", side_effect=ValueError("stop")):
            with self.assertRaisesRegex(ValueError, "stop"):
                self.publish()
        self.assertEqual(self.account.read()["orders"], [])
        with self.store._connect() as conn:
            for table in ("events", "v22_receipts", "outbox"):
                self.assertEqual(conn.execute(f"SELECT count(*) FROM {table} WHERE ns=%s", (self.ns,)).fetchone()[0], 0)
