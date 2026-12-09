"""OCTOP v2.2.1 minute breadth collection, isolation, publication and account events (section 5.1/5.3)."""
from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from urllib.parse import parse_qsl, urlsplit

from modules.strategy_hermes import ratchet_v22 as rules
from modules.strategy_hermes.simulator import CHINA, V2_2
from modules.strategy_hermes.stage2.intraday_breadth import IntradayBreadth, load, redis_key, trading_seconds
import test_stage2_postgres as fixtures

DAY = "2026-12-09"
V221 = {"id": "v221-20261210", "fallback_atr": {
    "BEAR_DEFENSE": {"0.10": ".0290", "0.20": ".0406"},
    "RANGE_ROTATION": {"0.10": ".0350", "0.20": ".0490"},
    "BULL_OFFENSE": {"0.10": ".0375", "0.20": ".0525"},
}, "sys_risk": dict(rules.SYS_RISK_DEFAULTS)}


def clock(text):
    return datetime.fromisoformat(f"{DAY}T{text}+08:00").astimezone(CHINA)


class Provider:
    """Fake 018/041 responses; ``up`` and ``board`` set the next minute's breadth and board return sign."""

    def __init__(self):
        self.up, self.positive, self.calls, self.drift = 3000, 130, [], 0

    def __call__(self, request, timeout=None):
        url = urlsplit(request.full_url)
        self.calls.append(url.hostname)
        if url.hostname == "apphwshhq.longhuvip.com":
            return {"errcode": "0", "list": {"SZJS": str(self.up), "XDJS": str(5000 - self.up), "ZTJS": "40",
                                              "DTJS": "2"}}
        offset = int(dict(parse_qsl(url.query))["Index"])
        rows = [[str(800000 + i), f"板块{i}", 1, "1.5" if i < self.positive else "-0.8"] for i in range(243)]
        start = max(0, offset - self.drift)       # ranking drift: later pages repeat earlier boards
        return {"errcode": "0", "list": rows[start:start + 120], "Day": [DAY], "Count": 243}


@unittest.skipUnless(os.environ.get("STAGE2_TEST_ENV_FILE"), "requires isolated PostgreSQL and Redis")
class IntradayBreadthTest(unittest.TestCase):
    clean = fixtures.StageTwo.clean

    def setUp(self):
        from modules.strategy_hermes.stage2.postgres import PostgresLedger
        from modules.strategy_hermes.stage2.v22_replay import LiveAccount

        fixtures.StageTwo.setUp(self)
        self.addCleanup(self.clean_breadth)
        self.live = PostgresLedger(replace(self.settings, env="development", evaluation_rule=V2_2), "LIVE")
        self.account = LiveAccount(self.live)
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        (root / "018_breadth.json").write_text(json.dumps(
            {"专属接口链接": "https://apphwshhq.longhuvip.com/w1/api/index.php?a=GetZsReal"}), encoding="utf-8")
        (root / "041_boards.json").write_text(json.dumps(
            {"专属接口链接": "https://apphq.longhuvip.com/w1/api/index.php?a=RealRankingInfo&st=120&Type=1&Order=1&Index=0"}),
            encoding="utf-8")
        self.provider = Provider()
        self.now = clock("10:00:05")
        self.task = self.breadth()

    def breadth(self):
        return IntradayBreadth(self.live, Path(self.temp.name), [DAY], clock=lambda: self.now, fetcher=self.provider)

    def clean_breadth(self):
        with self.live._connect() as conn, conn.transaction():
            conn.execute("""DELETE FROM supplier_market_batches WHERE provider='kaipanla'
                AND scope->>'purpose' IN ('intraday-breadth','intraday-boards','market-background')
                AND (scope->>'trade_date'=%s OR scope->>'fixture'=%s)""", (DAY, self.ns))
            conn.execute("DELETE FROM collection_requests WHERE run_key LIKE %s OR run_key LIKE %s",
                         (f"intraday-breadth:{DAY}:%", f"intraday-boards:{DAY}:%"))
            for table in ("v22_quotes", "v22_receipts", "v22_accounts"):
                if conn.execute("SELECT to_regclass(%s)", (table,)).fetchone()[0]:
                    conn.execute(f"DELETE FROM {table} WHERE ns=%s", (self.ns,))
            conn.execute("DELETE FROM outbox WHERE ns=%s", (self.ns,))
            conn.execute("DELETE FROM snapshot_state WHERE ns=%s", (self.ns,))

    def requests(self, prefix):
        with self.live._connect() as conn:
            return conn.execute("SELECT count(*) FROM collection_requests WHERE run_key LIKE %s AND status='SAVED'",
                                (prefix + "%",)).fetchone()[0]

    def test_once_per_minute_with_request_accounting(self):
        self.task.tick()
        self.now = clock("10:00:40")
        self.task.tick()
        self.assertEqual(len(self.provider.calls), 4)                    # 018 + three 041 pages
        self.now = clock("10:01:02")
        status = self.task.tick()
        self.assertEqual(len(self.provider.calls), 8)
        self.assertEqual(status["requests"], 8)
        self.assertEqual(self.requests(f"intraday-breadth:{DAY}:"), 2)
        self.assertEqual(self.requests(f"intraday-boards:{DAY}:"), 6)
        # A restarted task reuses the minute's durable receipts instead of calling again.
        self.task = self.breadth()
        self.task.tick()
        self.assertEqual(len(self.provider.calls), 8)
        self.assertEqual(status["state"], "NORMAL")

    def test_isolated_from_panorama_board_rankings_and_round_snapshots(self):
        from modules.strategy_hermes.stage2.market_bootstrap import save
        from modules.strategy_hermes.stage2.market_panorama import load_background
        from modules.strategy_hermes.stage2.news_collect import sector_board

        page = dict(up_count=4000, down_count=1000, schema_version="stock-v4-market-breadth-v1", fixture=self.ns)
        save(self.live, "kaipanla", "018", dict(purpose="market-background", fixture=self.ns), page, 1, None,
             clock("09:50:00"))
        self.task.tick()
        self.assertEqual(load_background(self.live)["up_count"], 4000)
        with self.live._connect() as conn:
            boards = sector_board(conn)
            purposes = {row[0] for row in conn.execute(
                "SELECT DISTINCT scope->>'purpose' FROM supplier_market_batches WHERE scope->>'trade_date'=%s", (DAY,))}
            snapshots = conn.execute("SELECT dataset FROM snapshot_state WHERE ns=%s", (self.ns,)).fetchall()
        self.assertFalse(any(sid.startswith("kaipanla:8000") for sid in boards))
        self.assertEqual(purposes, {"intraday-breadth", "intraday-boards"})
        self.assertEqual(snapshots, [("intraday-risk",)])                # no shared research snapshot written

    def test_publishes_every_minute_including_lunch_to_prefixed_key(self):
        from modules.strategy_hermes.stage2.market_snapshots import dispatch_market

        self.task.tick()
        dispatch_market(self.live, self.cache)
        key = redis_key(self.live)
        self.assertTrue(key.startswith(self.settings.redis_prefix) and key.endswith("snap:hermes:intraday_risk"))
        first = json.loads(self.cache.get(key))
        self.assertEqual((first["state"], first["trade_date"]), ("NORMAL", DAY))
        self.now = clock("11:29:30")
        self.task.tick()
        calls = len(self.provider.calls)
        for minute in ("11:45:10", "12:30:10"):
            self.now = clock(minute)
            self.task.tick()
            dispatch_market(self.live, self.cache)
            current = json.loads(self.cache.get(key))
            self.assertEqual((current["state"], current["evaluated_at"]), ("NORMAL", self.now.isoformat()))
        self.assertEqual(len(self.provider.calls), calls)                 # no lunch collection
        self.now = clock("12:59:05")
        self.task.tick()
        self.assertEqual(len(self.provider.calls), calls + 4)
        self.assertEqual(load(self.live)["state"], "NORMAL")

    def test_red_reaches_v221_account_once_and_survives_restart(self):
        self.account.initialize("50000", [DAY], strategy_revision=V221)
        self.live.v22_worker = SimpleNamespace(store=self.account)
        self.provider.up, self.provider.positive = 500, 10
        for minute in ("10:00:05", "10:01:05", "10:02:05"):
            self.now = clock(minute)
            status = self.task.tick()
        self.assertEqual((status["state"], status["trigger"]), ("RED", "A"))
        state = self.account.read()
        self.assertEqual((state["sys_risk"]["state"], state["sys_risk"]["lit_at"]), ("RED", status["lit_at"]))
        events = [a for a in state["audit"] if a["reason"].startswith("SYS_RISK_")]
        self.now = clock("10:02:40")
        self.task = self.breadth()                                        # worker restart
        again = self.task.tick()
        self.assertEqual((again["state"], again["lit_at"]), ("RED", status["lit_at"]))
        self.assertIsNone(again["account_event"])
        self.assertEqual(len([a for a in self.account.read()["audit"] if a["reason"].startswith("SYS_RISK_")]),
                         len(events))

    def test_ranking_drift_duplicates_still_give_a_board_ratio(self):
        self.provider.drift = 3
        self.task.tick()
        with self.live._connect() as conn:
            from modules.strategy_hermes.stage2.intraday_breadth import read_samples
            sample = read_samples(conn, DAY)[-1]
        self.assertEqual(sample["board_up_ratio"], Decimal(130) / Decimal(243))
        self.assertEqual(load(self.live)["state"], "NORMAL")

    def test_trading_clock(self):
        self.assertEqual(trading_seconds(clock("09:30:00")), 0)
        self.assertEqual(trading_seconds(clock("11:30:00")), 7200)
        self.assertEqual(trading_seconds(clock("12:15:00")), 7200)
        self.assertEqual(trading_seconds(clock("13:01:00")), 7260)
        self.assertEqual(trading_seconds(clock("15:20:00")), 14400)
        self.assertLess(trading_seconds(clock("09:25:30")), 0)
