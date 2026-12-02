"""Tests for read-only QMT live position snapshot sync, non-strategy isolation,
idempotent actual_trades ingestion, and /api/v1/workspace/qmt-sync."""
from dataclasses import replace
from io import BytesIO
import json
import os
import unittest
from uuid import uuid4

from modules.strategy_hermes import actual_trades, qmt_position_sync
from modules.strategy_hermes.simulator import CHINA, moment
from modules.strategy_hermes.stage2.postgres import PostgresLedger
from modules.strategy_hermes.stage2.settings import Settings
from modules.strategy_hermes.workspace_web import API, application

ENV = os.environ.get("STAGE2_TEST_ENV_FILE")
ALLOWED = ["159253.SZ", "515220.SH", "512480.SH", "512800.SH", "515880.SH", "159805.SZ"]
DAYS = ("2026-12-01", "2026-12-02", "2026-12-03")


def _sample_snapshot(snapshot_at="2026-12-02T15:15:40+08:00"):
    return dict(
        account_alias="stage-auto",
        account_tail="9072",
        snapshot_at=snapshot_at,
        reported_at=snapshot_at,
        statuses=dict(ACCOUNT="OK", POSITION="OK", ORDER="OK", DEAL="OK"),
        cash_available="76793.68",
        cash_frozen="0",
        total_asset="78330.88",
        positions=[
            dict(symbol="515880.SH", total_shares=100, sellable_shares=0,
                 frozen_shares=0, market_value="45.2", unit_cost="0.4480001", float_profit="0.4"),
            dict(symbol="000833.SZ", total_shares=100, sellable_shares=100,
                 frozen_shares=0, market_value="1491", unit_cost="38.9250001", float_profit="-9"),
        ],
        orders_count=2,
        deals_count=3,
        deals=[
            dict(id="0000060004825245", sysid="320995", remark="a93715bb7af17c8ca6e28048",
                 symbol="515880.SH", side="BUY", quantity=100, price="0.448",
                 amount="44.8", day="20261202", time="111517"),
            dict(id="0106000034929599", sysid="320472", remark="0263a870ace1c0260d1a8418",
                 symbol="159805.SZ", side="SELL", quantity=100, price="1.053",
                 amount="105.3", day="20261202", time="111446"),
            dict(id="9999000011112222", sysid="320999", remark="",
                 symbol="000833.SZ", side="BUY", quantity=100, price="15.0",
                 amount="1500", day="20261202", time="100000"),
        ],
    )


class ClassifySnapshotTests(unittest.TestCase):
    def test_non_strategy_excluded_from_asset_base_and_tagged_readonly(self):
        norm = qmt_position_sync.classify_snapshot(_sample_snapshot(), ALLOWED)
        self.assertEqual(norm["total_asset"], "78330.88")
        self.assertEqual(norm["non_strategy_market_value"], "1491")
        self.assertEqual(norm["strategy_asset_base"], "76839.88")
        self.assertEqual([p["symbol"] for p in norm["strategy_positions"]], ["515880.SH"])
        self.assertEqual([p["symbol"] for p in norm["non_strategy_positions"]], ["000833.SZ"])
        self.assertTrue(norm["non_strategy_positions"][0]["read_only"])
        self.assertTrue(norm["non_strategy_positions"][0]["excluded_from_strategy"])

    def test_incomplete_status_rejected(self):
        bad = _sample_snapshot()
        bad["statuses"]["POSITION"] = "ERR:AttributeError"
        with self.assertRaisesRegex(ValueError, "incomplete snapshot status"):
            qmt_position_sync.classify_snapshot(bad, ALLOWED)


@unittest.skipUnless(ENV, "set STAGE2_TEST_ENV_FILE to run PostgreSQL sync tests")
class QmtPositionSyncIntegrationTests(unittest.TestCase):
    def setUp(self):
        settings = Settings.read(ENV)
        self.ns = f"stock-v4:test:qmt-sync-{uuid4().hex[:10]}"
        self.ledger = PostgresLedger(replace(settings, namespace=self.ns), "FROZEN")
        self.ledger.migrate()
        self.token = "t" * 32
        self.paused = False
        self.app = application(self.ledger, self.token, calendar=DAYS, paused=lambda: self.paused)

    def tearDown(self):
        with self.ledger._connect() as conn, conn.transaction():
            conn.execute("DELETE FROM qmt_live_snapshots WHERE ns=%s", (self.ns,))
            conn.execute("DELETE FROM actual_trades WHERE ns=%s", (self.ns,))

    def request(self, method, path, body=None, auth=True):
        raw = json.dumps(body).encode() if body is not None else b""
        env = {
            "REQUEST_METHOD": method,
            "PATH_INFO": path,
            "QUERY_STRING": "",
            "CONTENT_LENGTH": str(len(raw)),
            "CONTENT_TYPE": "application/json",
            "wsgi.input": BytesIO(raw),
        }
        if auth:
            env["HTTP_AUTHORIZATION"] = "Bearer " + self.token
        captured = {}
        def start(status, headers):
            captured["status"] = int(status.split()[0])
        chunks = b"".join(self.app(env, start))
        return captured["status"], chunks

    def test_ingest_monotonic_idempotent_and_web_api(self):
        # 1. Auth & pause checks
        self.assertEqual(self.request("GET", API + "/qmt-sync", auth=False)[0], 401)
        self.assertEqual(self.request("POST", API + "/qmt-sync", auth=False)[0], 401)
        self.paused = True
        self.assertEqual(self.request("POST", API + "/qmt-sync", dict(_sample_snapshot(), allowed_etfs=ALLOWED))[0], 503)
        self.paused = False

        # 2. First POST ingests snapshot + records only strategy deals (skips 000833.SZ)
        payload = dict(_sample_snapshot("2026-12-02T15:15:40+08:00"), allowed_etfs=ALLOWED)
        status, raw = self.request("POST", API + "/qmt-sync", payload)
        self.assertEqual(status, 200, raw)
        res = json.loads(raw)
        self.assertTrue(res["stored"])
        self.assertFalse(res["stale_ignored"])
        self.assertEqual(res["strategy_asset_base"], "76839.88")
        self.assertEqual(res["non_strategy_market_value"], "1491")
        self.assertEqual(res["deals_recorded"], 2)
        self.assertEqual(res["deals_ignored_non_strategy"], 1)
        self.assertEqual(res["deals_conflicts"], 0)

        # 3. Re-posting same snapshot is idempotent (0 new deals)
        status2, raw2 = self.request("POST", API + "/qmt-sync", payload)
        self.assertEqual(status2, 200)
        res2 = json.loads(raw2)
        self.assertEqual(res2["deals_recorded"], 0)
        self.assertEqual(res2["deals_skipped"], 2)

        # 4. Stale snapshot (older snapshot_at) is ignored monotonically
        older = dict(_sample_snapshot("2026-12-02T15:10:00+08:00"), allowed_etfs=ALLOWED)
        status3, raw3 = self.request("POST", API + "/qmt-sync", older)
        self.assertEqual(status3, 200)
        res3 = json.loads(raw3)
        self.assertFalse(res3["stored"])
        self.assertTrue(res3["stale_ignored"])

        # 5. GET /qmt-sync returns three-way reconciliation + read-only non-strategy positions
        status4, raw4 = self.request("GET", API + "/qmt-sync")
        self.assertEqual(status4, 200, raw4)
        view = json.loads(raw4)
        self.assertEqual(view["snapshot"]["snapshot_at"], "2026-12-02T15:15:40+08:00")
        self.assertEqual(view["snapshot"]["strategy_asset_base"], "76839.88")
        self.assertEqual([p["symbol"] for p in view["non_strategy_positions"]], ["000833.SZ"])
        recon_by_etf = {r["etf"]: r for r in view["reconciliation"]}
        self.assertIn("515880.SH", recon_by_etf)
        self.assertNotIn("000833.SZ", recon_by_etf)
        self.assertEqual(recon_by_etf["515880.SH"]["qmt_shares"], 100)
        self.assertEqual(recon_by_etf["515880.SH"]["qmt_sellable"], 0)
        self.assertEqual(recon_by_etf["515880.SH"]["ledger_shares"], 100)

        # Verify actual_trades has ONLY the 2 strategy ETF deals
        trades = actual_trades.read(self.ledger, DAYS, moment("2026-12-02T16:00:00+08:00"))
        self.assertEqual(len(trades["fills"]), 2)
        self.assertNotIn("000833.SZ", {f["etf"] for f in trades["fills"]})
