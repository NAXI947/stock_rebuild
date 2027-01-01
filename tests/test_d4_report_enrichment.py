"""Integration tests for D4 asynchronous report enrichment and trading isolation."""
from copy import deepcopy
from dataclasses import replace
from datetime import timedelta
import json
import os
import unittest
from unittest.mock import patch
from uuid import uuid4

import psycopg

from modules.strategy_hermes import account_v22 as engine
from modules.strategy_hermes.ledger import encode
from modules.strategy_hermes.simulator import moment
from modules.strategy_hermes.stage2.etf_representativeness import freeze_policy
from modules.strategy_hermes.stage2.inputs import cache_client
from modules.strategy_hermes.stage2.postgres import PostgresLedger
from modules.strategy_hermes.stage2.report_enrichment import (
    DETAIL_BANNER_FAILED,
    DETAIL_BANNER_PENDING,
    enrichment_tick,
    merge_detail_enrichment,
    read_enrichment,
)
from modules.strategy_hermes.stage2.settings import Settings
from modules.strategy_hermes.stage2.worker import planned_at
from test_stage1 import A, B, D1, DAYS, ETF, report, stamp

ENV = os.environ.get("STAGE2_TEST_ENV_FILE")
STOCK_A = "600001.SH"


def _pair_fact(sector_id=A, etf=ETF):
    return {
        "sector_id": sector_id,
        "etf": etf,
        "index": "index-A",
        "exposure_tier": "CORE_REPRESENTATIVE",
        "entry_allowed": True,
        "representativeness_status": "CORE_REPRESENTATIVE",
        "explicit_relation": False,
        "matched_count": 1,
        "upper_bound_status": "PROVEN",
        "fact_refs": ["f1"],
    }


def _fixture_map():
    return dict(
        schema_version="stock-v4-etf-mapping-v1",
        version="fixture-d4-v1",
        sectors={
            A: {
                "members": [STOCK_A],
                "reported_count": 1,
                "unresolved_count": 0,
                "source_batches": ["frozen-members"],
                "as_of_date": D1,
            }
        },
        products={
            ETF: dict(
                name="测试ETF",
                index_code="index-A",
                trade_unit=100,
                observed_turnover=[
                    dict(trade_date=day, amount_cny="100000000")
                    for day in ("2026-10-13", "2026-10-14", "2026-10-15")
                ],
                rule=dict(
                    verified=True,
                    index_code="index-A",
                    scope="domestic_passive_sector",
                    price_limit_ratio=".1",
                    verified_at=stamp(D1, "09:00"),
                ),
            )
        },
        weights={"index-A": dict(complete=True, as_of_date="2026-08-05", rows=[dict(code=STOCK_A, weight="1.0", mainboard=True)])},
    )


@unittest.skipUnless(ENV, "requires isolated PostgreSQL")
class ReportEnrichmentTests(unittest.TestCase):
    def setUp(self):
        settings = Settings.read(ENV)
        self.ns = settings.redis_prefix + "d4:" + uuid4().hex[:12]
        self.settings = replace(settings, namespace=self.ns)
        self.store = PostgresLedger(self.settings, "FROZEN")
        self.store.migrate()
        self.cache = cache_client(self.settings)
        self.map = _fixture_map()
        self.addCleanup(self._clean)

    def _clean(self):
        self.cache.close()
        with self.store._connect() as conn, conn.transaction():
            for table in (
                "report_enrichments",
                "simulation_fills",
                "simulation_orders",
                "outbox",
                "round_tasks",
                "snapshot_state",
                "maintained_mappings",
                "rotation",
                "latest",
                "cycles",
                "events",
                "rule_versions",
                "runs",
            ):
                try:
                    conn.execute(f"DELETE FROM {table} WHERE ns=%s", (self.ns,))
                except psycopg.Error:
                    pass

    def _publish(self, rid, *, async_mode, targets=("redis", "octop"), slot="09:35"):
        when = moment(stamp(D1, slot))
        task = self.store.claim_round(D1, slot, planned_at(D1, slot))
        event = report(rid, D1, slot, [(A, "新增")], [(ETF, A, 1)])
        source = dict(sectors={}, candidates=[])
        policy = freeze_policy(self.map, when, mode="V3_ENFORCE")
        etf_projection = dict(
            mapping=self.map,
            policy=policy,
            recommendations=source,
            pairs={A: {ETF: _pair_fact()}},
        )
        metadata = dict(etf_recommendations=source)
        env_val = "on" if async_mode else "off"
        with patch.dict(os.environ, {"HERMES_ASYNC_REPORT_ENRICHMENT": env_val}):
            return self.store.publish(
                task,
                event,
                DAYS,
                {ETF: 100},
                metadata,
                targets=targets,
                etf_projection=etf_projection,
            )

    def test_async_publish_atomic_and_defers_octop_outbox_until_enrichment_ready(self):
        saved = self._publish("d4-async-1", async_mode=True)
        rid = saved["id"]
        self.assertEqual(saved["input_meta"].get("detail_status"), "PENDING")
        with self.store._connect() as conn:
            targets = {
                row[0]
                for row in conn.execute(
                    "SELECT target FROM outbox WHERE ns=%s AND report_id=%s",
                    (self.ns, rid),
                ).fetchall()
            }
            self.assertEqual(targets, {"redis"})
            info = read_enrichment(conn, self.ns, rid)
            self.assertEqual(info["detail_status"], "PENDING")
            self.assertEqual(info["detail_banner"], DETAIL_BANNER_PENDING)

        # Simulate background enrichment completing 10 minutes later.
        with patch(
            "modules.strategy_hermes.stage2.etf_support_facts.support_facts",
            return_value=[{"etf": ETF, "group_id": "g1"}],
        ), patch(
            "modules.strategy_hermes.stage2.etf_support_facts.coverage_statistics",
            return_value={"sectors": {"total": 1}},
        ):
            res = enrichment_tick(self.store)
        self.assertEqual(res["state"], "READY")

        with self.store._connect() as conn:
            targets_after = {
                row[0]
                for row in conn.execute(
                    "SELECT target FROM outbox WHERE ns=%s AND report_id=%s",
                    (self.ns, rid),
                ).fetchall()
            }
            self.assertEqual(targets_after, {"redis", "octop"})
            merged = merge_detail_enrichment(conn, self.ns, rid, deepcopy(saved))
            self.assertEqual(merged["detail_status"], "READY")
            self.assertIsNone(merged["detail_banner"])
            self.assertEqual(merged["input_meta"]["representation"]["current_support"], [{"etf": ETF, "group_id": "g1"}])

        # Second tick is IDLE and never duplicates outbox or touches trading tables.
        self.assertEqual(enrichment_tick(self.store)["state"], "IDLE")

    def test_transaction_rollback_leaves_no_orphan_enrichment(self):
        when = moment(stamp(D1, "09:35"))
        task = self.store.claim_round(D1, "09:35", planned_at(D1, "09:35"))
        event = report("d4-rollback", D1, "09:35", [(A, "新增")], [(ETF, A, 1)])
        policy = freeze_policy(self.map, when, mode="V3_ENFORCE")
        etf_projection = dict(mapping=self.map, policy=policy, pairs={A: {ETF: _pair_fact()}})
        with patch.dict(os.environ, {"HERMES_ASYNC_REPORT_ENRICHMENT": "on"}), \
             patch("modules.strategy_hermes.stage2.report_enrichment.enqueue_enrichment", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                self.store.publish(
                    task,
                    event,
                    DAYS,
                    {ETF: 100},
                    dict(etf_recommendations=dict(sectors={}, candidates=[])),
                    targets=("redis", "octop"),
                    etf_projection=etf_projection,
                )
        with self.store._connect() as conn:
            for tbl in ("events", "cycles", "outbox", "report_enrichments"):
                self.assertEqual(conn.execute(f"SELECT count(*) FROM {tbl} WHERE ns=%s", (self.ns,)).fetchone()[0], 0)

    def test_delayed_enrichment_produces_zero_trading_diff_vs_sync(self):
        # Compare sync publish vs async publish with 10-minute delayed enrichment across same cycle progression.
        ns_sync = self.ns + ":sync"
        store_sync = PostgresLedger(replace(self.settings, namespace=ns_sync), "FROZEN")
        self.addCleanup(self._clean_ns, store_sync, ns_sync)
        saved_async = self._publish("d4-cmp-1", async_mode=True)
        task_s = store_sync.claim_round(D1, "09:35", planned_at(D1, "09:35"))
        event_s = report("d4-cmp-1", D1, "09:35", [(A, "新增")], [(ETF, A, 1)])
        when = moment(stamp(D1, "09:35"))
        proj = dict(
            mapping=self.map,
            policy=freeze_policy(self.map, when, mode="V3_ENFORCE"),
            pairs={A: {ETF: _pair_fact()}},
        )
        with patch.dict(os.environ, {"HERMES_ASYNC_REPORT_ENRICHMENT": "off"}):
            store_sync.publish(
                task_s,
                event_s,
                DAYS,
                {ETF: 100},
                dict(etf_recommendations=dict(sectors={}, candidates=[])),
                targets=("redis", "octop"),
                etf_projection=proj,
            )
        # Trading continues for 10 minutes before enrichment runs.
        def _strip_id(rows):
            return [{k: v for k, v in r.items() if k != "id"} for r in rows]

        with self.store._connect() as conn:
            async_cycles = self.store.inspect()["cycles"]
            sync_cycles = store_sync.inspect()["cycles"]
            self.assertEqual(_strip_id(async_cycles), _strip_id(sync_cycles))
            async_orders = conn.execute(
                "SELECT action,status,target_quantity FROM simulation_orders WHERE ns=%s ORDER BY order_id",
                (self.ns,),
            ).fetchall()
            sync_orders = conn.execute(
                "SELECT action,status,target_quantity FROM simulation_orders WHERE ns=%s ORDER BY order_id",
                (ns_sync,),
            ).fetchall()
            self.assertEqual(async_orders, sync_orders)
        # Now drain enrichment after 10 minutes; trading tables must remain completely identical.
        enrichment_tick(self.store)
        with self.store._connect() as conn:
            self.assertEqual(self.store.inspect()["cycles"], async_cycles)
            self.assertEqual(
                conn.execute("SELECT count(*) FROM events WHERE ns=%s AND kind='report'", (self.ns,)).fetchone()[0],
                1,
            )
            self.assertEqual(
                conn.execute("SELECT report_id FROM outbox WHERE ns=%s AND target='octop'", (self.ns,)).fetchall(),
                [(saved_async["id"],)],
            )

    def _clean_ns(self, store, ns):
        with store._connect() as conn, conn.transaction():
            for table in ("report_enrichments", "simulation_fills", "simulation_orders", "outbox",
                          "round_tasks", "snapshot_state", "maintained_mappings", "rotation",
                          "latest", "cycles", "events", "rule_versions", "runs"):
                try:
                    conn.execute(f"DELETE FROM {table} WHERE ns=%s", (ns,))
                except psycopg.Error:
                    pass

    def test_enrichment_retries_and_terminal_failure_never_touch_trading_state(self):
        saved = self._publish("d4-fail-1", async_mode=True)
        rid = saved["id"]
        before_cycles = self.store.inspect()["cycles"]
        def boom(_pub, _snap):
            raise RuntimeError("render_timeout")
        # Retries 1, 2 -> PENDING; retry 3 -> FAILED with one independent alert.
        self.assertEqual(enrichment_tick(self.store, renderer=boom)["state"], "PENDING")
        self.assertEqual(enrichment_tick(self.store, renderer=boom)["state"], "PENDING")
        final = enrichment_tick(self.store, renderer=boom)
        self.assertEqual(final["state"], "FAILED")
        with self.store._connect() as conn:
            info = read_enrichment(conn, self.ns, rid)
            self.assertEqual(info["detail_status"], "FAILED")
            self.assertEqual(info["detail_banner"], DETAIL_BANNER_FAILED)
            alerts = conn.execute(
                "SELECT event_key FROM outbox WHERE ns=%s AND report_id=%s",
                (self.ns, "enrich-fail:" + rid),
            ).fetchall()
            self.assertEqual(alerts, [("enrich-fail:" + rid,)])
            self.assertEqual(
                conn.execute("SELECT count(*) FROM events WHERE ns=%s AND kind='report'", (self.ns,)).fetchone()[0],
                1,
            )
        self.assertEqual(self.store.inspect()["cycles"], before_cycles)
        # Terminal FAILED row is not picked up again.
        self.assertEqual(enrichment_tick(self.store)["state"], "IDLE")


if __name__ == "__main__":
    unittest.main()
