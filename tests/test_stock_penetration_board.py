"""Frozen checkpoints and actual PostgreSQL route checks for the paper workbench."""
import csv
import io
import json
import os
import unittest
import zipfile
from dataclasses import replace
from decimal import Decimal as D
from unittest.mock import patch
from urllib.parse import urlencode
from uuid import uuid4

from modules.stock_penetration import board_ledger as book, board_export as files, board_research as research
from modules.stock_penetration.board_view import filters, read, BoardError
from modules.stock_penetration.dual_account import account
from modules.strategy_hermes.stage2.postgres import PostgresLedger
from modules.strategy_hermes.stage2.settings import Settings
from modules.strategy_hermes.workspace_web import application, API

DAYS = ["2026-12-25", "2026-12-28", "2026-12-29", "2026-12-30"]
EXP = "dual-v1.1:test-board"


def fill(side, qty, px, order="open", at=DAYS[0], **kw):
    return dict(code="S", kind="FILL", side=side, quantity=qty, price=str(px), order=order, fee="0",
                entry_order=order, at=at + "T10:00:00+08:00", etf="E", **kw)


def mark(e, at):
    return dict(price=e.get("parent", "10"), source="frame")


class Accounting(unittest.TestCase):
    def test_cross_period_and_first_day(self):
        daily = {DAYS[0]: dict(nav="11000", closed=True), DAYS[1]: dict(nav="11500", closed=True)}
        series, k = book.timeline(DAYS, daily, dict(start=DAYS[0]), DAYS[1], DAYS[1], DAYS[1])
        self.assertEqual(k["period"]["pnl"], "500.00")
        self.assertEqual(k["today"]["pnl"], "500.00")
        self.assertEqual(series[0]["opening"], "11000")
        self.assertEqual(D("11500") - D("10000"), 1500)
        daily[DAYS[0]]["nav"] = "50100"
        _, k = book.timeline(DAYS, daily, dict(start=DAYS[0]), "2026-12-01", DAYS[0], DAYS[0])
        self.assertEqual((k["period"]["start"], k["period"]["pnl"]), (DAYS[0], "100.00"))
        for issue in (dict(stale=["S"]), dict(closed=False)):
            daily[DAYS[0]] = dict(nav="51000", **issue)
            series, k = book.timeline(DAYS, daily, dict(start=DAYS[0]), DAYS[1], DAYS[2], DAYS[2])
            self.assertIsNone(k["period"]["pnl"])
            self.assertIsNone(series[0]["pnl"])
            self.assertIsNone(series[1]["nav"])

    def test_partial_reentry_cost_and_zero(self):
        events = [fill("BUY", 200, 10), fill("SELL", 100, 13, pnl="300")]
        positions = {"S": dict(qty=100, invested="1000", floating="200")}
        cycles, gaps = book.reconstruct(("ns", "exp", "PURE"), events, positions, mark)
        self.assertFalse(gaps)
        self.assertEqual((cycles[0]["pnl"], cycles[0]["closed"]), ("500.00", None))
        events.extend([fill("SELL", 100, 12), fill("BUY", 200, 10, "new"), fill("SELL", 200, 10, "new")])
        cycles, gaps = book.reconstruct(("ns", "exp", "PURE"), events, {}, mark)
        self.assertFalse(gaps)
        self.assertNotEqual(cycles[0]["id"], cycles[1]["id"])
        self.assertEqual(book.stats(cycles)["win_rate"], "0.5")
        self.assertIsNone(book.stats(cycles)["payoff"])
        self.assertNotEqual(cycles[0]["id"], book.reconstruct(("ns", "exp", "FUSED"), events, {}, mark)[0][0]["id"])

    def test_cost_weighted_etf_with_partial_exits_and_missing_data(self):
        events = [fill("BUY", 100, 10), fill("BUY", 100, 20, parent="20"),
                  fill("SELL", 100, 15, parent="18"), fill("SELL", 100, 15, parent="18")]
        cycle = book.reconstruct(("n", "e", "PURE"), events, {}, mark)[0][0]
        self.assertEqual(D(cycle["benchmark"]["rate"]), D(".2"))
        self.assertEqual(D(cycle["benchmark"]["excess_pp"]), -20)
        for value, label in [(None, "基准待核"), ("10", "日线参考")]:
            cycles, _ = book.reconstruct(("n", "e", "PURE"), events, {}, lambda *_: dict(gap="no", daily=value))
            self.assertEqual(cycles[0]["benchmark"]["label"], label)
            self.assertEqual(book.stats(cycles)["paired"], 0)
        events[1]["sequence_gap"] = True
        cycles, gaps = book.reconstruct(("n", "e", "PURE"), events, {}, mark)
        self.assertTrue(gaps)
        self.assertEqual(book.stats(cycles)["total"], 0)
        self.assertTrue(book.reconstruct(("n", "e", "PURE"), events[2:], {}, mark)[1])

    def test_consensus_and_order_totals(self):
        self.assertEqual(research.classify([dict(reference=["FUSED", "PURE"])]), "双榜共识")
        self.assertEqual(research.classify([dict(reference=["PURE"]), dict(reference=["FUSED"])]), "日内两榜入选")
        events = [dict(order="o", side="BUY", code="S", kind=k, quantity=q, left=q, day=DAYS[0])
                  for k, q in [("SUBMIT", 500), ("PARTIAL", 200), ("PARTIAL", 100), ("CANCEL", 200)]]
        o = research.order_groups(events)[0]
        self.assertEqual((o["submitted"], o["filled"], o["cancelled"]), (500, 300, 200))

    def test_invalid_and_cross_scope_filters(self):
        for q in ("ns=bad", "experiment=foreign", "track=unknown", "account_id=ALL", "start=2020-02-30",
                  "account_revision=rev", "account_id=PURE&account_id=FUSED", "start=2023-01-01&end=2026-01-01"):
            with self.subTest(q=q), self.assertRaises(ValueError):
                filters(q, DAYS, DAYS[-1], EXP, [EXP], [], False)

    def test_csv_cells_and_workbook(self):
        data = dict(effective_filters=dict(account_id="PURE", experiment=EXP),
                    watermark=dict(versions={"ledger": "x"}, as_of="now", quote_time=None, ledger_time=None))
        sheets = [("逐笔流水", ["简称", "已实现"], [["  =A1", "-123.45"]])]
        with patch.dict(os.environ, STORAGE_MIN_FREE_BYTES="0"):
            d = files.render(data, sheets, "ledger", "csv")
            self.assertTrue(d.payload.startswith(b"\xef\xbb\xbf"))
            self.assertEqual(list(csv.reader(io.StringIO(d.payload.decode("utf-8-sig"))))[1][:2], ["'  =A1", "-123.45"])
            w = files.render(data, sheets, "ledger", "xlsx")
            with zipfile.ZipFile(io.BytesIO(w.payload)) as z:
                xml = z.read("xl/worksheets/sheet1.xml")
                self.assertIn(b"<v>-123.45</v>", xml)
                self.assertNotIn(b"<f>", xml)
        with patch.dict(os.environ, STORAGE_MIN_FREE_BYTES=str(2**61)), self.assertRaises(files.LowDisk):
            files.render(data, sheets, "ledger", "csv")


@unittest.skipUnless(os.environ.get("STAGE2_TEST_ENV_FILE"), "needs isolated PostgreSQL")
class Database(unittest.TestCase):
    def setUp(self):
        s = Settings.read(os.environ["STAGE2_TEST_ENV_FILE"])
        self.assertEqual(s.env, "test")
        self.ns = s.redis_prefix + "board:" + uuid4().hex[:12]
        self.ld = PostgresLedger(replace(s, namespace=self.ns), "FROZEN")
        self.ld.migrate()
        self.env = patch.dict(os.environ, STK_DUAL_MODE="paper", STK_DUAL_EXPERIMENT="test-board", STORAGE_MIN_FREE_BYTES="0")
        self.env.start()
        self.addCleanup(self.env.stop)
        self.addCleanup(self.clean)
        self.q = "start=" + DAYS[0] + "&end=" + DAYS[2] + "&focus_date=" + DAYS[1]
        self.at = DAYS[0] + "T09:41:00+08:00"

    def clean(self):
        with self.ld._connect() as c, c.transaction():
            for table in ("stk_dual_events", "stk_dual_frames", "stk_dual_daily", "stk_dual_accounts", "stk_pen_observations"):
                c.execute("DELETE FROM " + table + " WHERE ns=%s", (self.ns,))

    def seed(self):
        a = dict(account(), day=DAYS[0], setup=dict(start=DAYS[0], version="v"))
        with self.ld._connect() as c, c.transaction():
            for track in ("PURE", "FUSED"):
                c.execute("INSERT INTO stk_dual_accounts VALUES(%s,%s,%s,1,%s,%s)", (self.ns, EXP, track, json.dumps(a), self.at))
            for frame in ("a", "b"):
                c.execute("INSERT INTO stk_dual_frames VALUES(%s,%s,%s,NULL,%s,%s,'RANGE_ROTATION','{}','{}')",
                          (self.ns, EXP, frame, DAYS[0], self.at))

    def test_modes_with_and_without_account(self):
        for built in (False, True):
            if built:
                self.seed()
            for mode in ("off", "observe", "paper", "drain"):
                with patch.dict(os.environ, STK_DUAL_MODE=mode):
                    b = read(self.ld, DAYS, self.q)
                    self.assertEqual(b["module_mode"], mode)
                    self.assertEqual(bool(b["account_kpis"]), built)
                    self.assertEqual(b["effective_filters"]["account_id"], "FUSED")
        for mode in ("REPLAY", "ALL"):
            b = read(self.ld, DAYS, self.q + "&mode=" + mode)
            self.assertFalse(b["accounts"] or b["trades"] or b["account_kpis"])
            self.assertNotIn("ledger", b["watermark"]["versions"])

    def test_versions_mutation_and_late_same_time_frames(self):
        self.seed()

        def url():
            b = read(self.ld, DAYS, self.q)
            return urlencode(dict(b["effective_filters"], kind="ledger", format="csv", version=b["watermark"]["versions"]["ledger"]))

        def conflict(q):
            with self.assertRaises(BoardError) as caught:
                read(self.ld, DAYS, q, True)
            self.assertEqual(caught.exception.status, 409)
        old = url()
        self.assertEqual(old, url())
        self.assertTrue(read(self.ld, DAYS, old, True).payload)
        with self.ld._connect() as c:
            c.execute("""UPDATE stk_dual_accounts SET body=jsonb_set(body,'{cash}','"50001"'),revision=revision+1
                WHERE ns=%s AND track='FUSED'""", (self.ns,))
            conflict(old)
            for frame in ("a", "b"):
                old = url()
                e = dict(fill("BUY", 100, 10), order=frame, report="r")
                c.execute("INSERT INTO stk_dual_events VALUES(%s,%s,'FUSED',%s,0,%s,%s)", (self.ns, EXP, frame, self.at, json.dumps(e)))
                conflict(old)
            b = read(self.ld, DAYS, self.q)
            events = b["trades"]["events"]
            self.assertEqual(len({e["id"] for e in events}), 2)
            self.assertTrue(all(e["sequence_gap"] for e in events))
            old = url()
            c.execute("""INSERT INTO stk_pen_observations(ns,trade_date,symbol,dataset,batch_id,source_at,received_at,
                available_at,payload_hash,payload,quality,unit,lot_multiplier,provider)
                VALUES(%s,%s,'S','INSTRUMENT','b',%s,%s,%s,'h','{"name":"新简称"}','VALID','SHARES',1,'test')""",
                      (self.ns, DAYS[0], self.at, self.at, self.at))
            conflict(old)
            self.assertIn("新简称", read(self.ld, DAYS, url(), True).payload.decode())
            self.assertFalse(read(self.ld, DAYS, self.q + "&account_id=PURE")["trades"]["events"])

    def test_auth_and_binary_route(self):
        token = "board_integration_token_123456789"
        app = application(self.ld, token, calendar=DAYS)

        def call(path, q, auth=True):
            env = dict(REQUEST_METHOD="GET", PATH_INFO=API + "/stock-penetration/" + path, QUERY_STRING=q)
            if auth:
                env["HTTP_AUTHORIZATION"] = "Bearer " + token
            status = []
            body = b"".join(app(env, lambda s, h: status.append(int(s[:3]))))
            return status[0], body
        self.assertEqual(call("board", self.q, False)[0], 401)
        b = json.loads(call("board", self.q)[1])
        q = urlencode(dict(b["effective_filters"], kind="ledger", format="xlsx", version=b["watermark"]["versions"]["ledger"]))
        self.assertEqual(call("export", q, False)[0], 401)
        self.assertEqual(call("export", q)[1][:2], b"PK")
        self.assertEqual(call("export", q + "0")[0], 409)
        with patch.dict(os.environ, STORAGE_MIN_FREE_BYTES=str(2**61)):
            self.assertEqual(call("export", q)[0], 503)
