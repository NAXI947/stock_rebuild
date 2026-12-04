"""News plan P2: Kaipanla news normalization, scoring validation, heat, windows and the guard boundary."""
from datetime import datetime, timedelta
import importlib.util
import json
import os
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import uuid4

from modules.strategy_hermes.simulator import CHINA
from modules.strategy_hermes.stage2 import news_collect as nc
from modules.strategy_hermes.stage2 import news_rounds as nr

ENV = os.environ.get("STAGE2_TEST_ENV_FILE")
DAY = "2031-03-04"
PREVIOUS = "2031-03-03"


def at(day, hhmm):
    return datetime.fromisoformat(f"{day}T{hhmm}:00+08:00")


def flash(cid, when, content, stocks=()):
    return dict(CID=str(cid), Time=str(int(when.timestamp())), Title="", Content=content, Stocks=[list(s) for s in stocks])


ROWS = [
    flash(1005, at(DAY, "09:20"), "【芯片龙头获大额订单】某公司公告签署重大合同。", [("600001", "甲科技", "1%"), ("801001", "芯片", "2%")]),
    flash(1004, at(DAY, "08:40"), "某公司发布新品，进入量产阶段。", [("000002", "乙股份", "0.5%")]),
    flash(1003, at(DAY, "08:30"), "布伦特原油期货日内涨1.2%。"),
    flash(1002, at(PREVIOUS, "20:00"), "国务院印发低空经济发展方案。"),
    flash(1001, at(PREVIOUS, "14:00"), "前一交易日盘中旧闻，工信部发布通知。"),
]


class Normalize(unittest.TestCase):
    def test_flash_rows_split_plates_and_stocks(self):
        items = nc.flash_items(ROWS, at(DAY, "09:28"))
        first = items[0]
        self.assertEqual(first["item_id"], "kpl:1005")
        self.assertEqual(first["title"], "芯片龙头获大额订单")
        self.assertEqual(first["plates"], [("kaipanla:801001", "芯片")])
        self.assertEqual(first["stocks"], [("600001", "甲科技")])

    def test_prefilter_drops_quote_broadcasts_and_keeps_policy_and_tagged_items(self):
        kept, dropped = nc.prefilter(nc.flash_items(ROWS, at(DAY, "09:28")))
        self.assertEqual({item["item_id"] for item in kept}, {"kpl:1005", "kpl:1004", "kpl:1002", "kpl:1001"})
        self.assertEqual(dropped["quote_broadcast"], 1)

    def test_program_mapping_prefers_direct_plates_then_stock_plates(self):
        items = nc.flash_items(ROWS[:2], at(DAY, "09:28"))
        board = {"kaipanla:801001": ("芯片", 1), "kaipanla:801002": ("消费电子", 2), "kaipanla:801003": ("PCB", 3)}
        plates = {"600001": {"kaipanla:801001", "kaipanla:801003"}, "000002": {"kaipanla:801002", "kaipanla:801003"}}
        nc.map_items(items, board, plates)
        self.assertEqual(items[0]["candidates"], [dict(sid="kaipanla:801001", basis="DIRECT"),
                                                  dict(sid="kaipanla:801003", basis="STOCK")])
        self.assertEqual([row["sid"] for row in items[1]["candidates"]], ["kaipanla:801002", "kaipanla:801003"])
        catalog = nc.catalog(items, board, size=2)
        self.assertEqual(set(catalog), {"kaipanla:801001", "kaipanla:801002", "kaipanla:801003"})


class Heat(unittest.TestCase):
    def test_trading_minutes_skip_lunch_and_overnight(self):
        self.assertEqual(nr.trading_minutes(at(DAY, "11:00"), at(DAY, "13:30")), 60)
        self.assertEqual(nr.effective_time(at(PREVIOUS, "20:00"), DAY), at(DAY, "09:30"))
        self.assertEqual(nr.effective_time(at(DAY, "12:00"), DAY), at(DAY, "13:00"))

    def test_overnight_news_keeps_full_weight_before_the_open_and_halves_after_two_hours(self):
        score = dict(strength=4, novelty="F")
        self.assertAlmostEqual(nr.contribution(score, "DIRECT", at(PREVIOUS, "20:00"), DAY, at(DAY, "09:28")), 4.0)
        self.assertAlmostEqual(nr.contribution(score, "DIRECT", at(PREVIOUS, "20:00"), DAY, at(DAY, "11:30")), 2.0)
        self.assertAlmostEqual(nr.contribution(score, "AI", at(DAY, "13:00"), DAY, at(DAY, "13:00"), 100000), 4 * 0.4)

    def test_scores_are_validated_and_sectors_limited_to_candidates_or_catalog(self):
        items = [{"i": 1, "cand_basis": {"kaipanla:801001": "DIRECT", "kaipanla:801003": "STOCK"}},
                 {"i": 2, "cand_basis": {}}]
        scores = [{"i": 1, "p": "+", "s": 4, "n": "F", "h": "D", "e": "ORD", "sec": ["kaipanla:801003", "kaipanla:899999"],
                   "r": "订单落地"},
                  {"i": 2, "p": "?", "s": 3, "n": "F"}, {"i": 9, "p": "+", "s": 1, "n": "S"}]
        accepted, rejected, dropped = nr.validate_scores(scores, items, {"kaipanla:801002": "消费电子"})
        self.assertEqual(rejected, 2)
        self.assertEqual(dropped, 1)
        self.assertEqual(accepted[1]["sectors"], [dict(sid="kaipanla:801001", basis="DIRECT"),
                                                  dict(sid="kaipanla:801003", basis="STOCK")])
        with self.assertRaisesRegex(ValueError, "SCORES_JSON_ARRAY_REQUIRED"):
            nr.validate_scores({"i": 1}, items, {})


class NewsDiscovery(unittest.TestCase):
    def boards(self):
        at = f"{DAY}T10:34:00+08:00"
        return {f"kaipanla:80100{i}": dict(observed_at=at, return_ratio=str(0.01 * (9 - i)), strength=str(100 - i))
                for i in range(10)}

    def test_shadow_records_news_led_sectors_and_on_adds_them(self):
        from modules.strategy_hermes.stage2.discovery import select_directions
        heat = [dict(sector_id="kaipanla:801009", heat_pos=8.0), dict(sector_id="kaipanla:801000", heat_pos=7.0),
                dict(sector_id="kaipanla:899999", heat_pos=6.0), dict(sector_id="kaipanla:801008", heat_pos=1.0)]
        cutoff = at(DAY, "10:35")
        plain, info = select_directions(self.boards(), [], [], cutoff)
        shadow, info = select_directions(self.boards(), [], [], cutoff, news=dict(mode="shadow", window="N2", heat=heat))
        self.assertEqual(shadow, plain)
        self.assertEqual(info["news_led"], ["kaipanla:801009"])  # 801000 already picked; 899999 has no board; 801008 too cold
        added, info = select_directions(self.boards(), [], [], cutoff, news=dict(mode="on", window="N2", heat=heat))
        self.assertEqual(set(added) - set(plain), {"kaipanla:801009"})
        self.assertEqual(info["method"], "market-discovery-v3")


guard_path = Path(__file__).resolve().parents[1] / "deploy/octop_native_guard.py"
spec = importlib.util.spec_from_file_location("news_guard_under_test", guard_path)
guard = importlib.util.module_from_spec(spec)
with patch.dict("sys.modules", {"langchain.agents.middleware": SimpleNamespace(AgentMiddleware=object)}):
    spec.loader.exec_module(guard)


class NewsGuard(unittest.TestCase):
    def state(self, *messages, window="N1"):
        return {"messages": [dict(role="user", content=f"执行热点新闻研判 {window}，北京时间09:28。"), *messages]}

    def receipt(self, name, body):
        return dict(role="tool", name=guard.SERVER + "_" + name, content=json.dumps(body))

    def test_news_windows_only_reach_news_tools_with_their_own_window(self):
        middleware = guard.StockNativeRoundsMiddleware()
        request = SimpleNamespace(state=self.state(), tool_call=dict(name=guard.SERVER + "_stock_news_prepare",
                                                                      args=dict(window="N1")))
        middleware._check_tool(request)
        request.tool_call["args"]["window"] = "N2"
        with self.assertRaisesRegex(RuntimeError, "SLOT_MISMATCH"):
            middleware._check_tool(request)
        request.tool_call = dict(name=guard.SERVER + "_stock_hermes_prepare", args=dict(slot="09:35"))
        with self.assertRaisesRegex(RuntimeError, "TOOL_NOT_ALLOWED"):
            middleware._check_tool(request)
        request.state = {"messages": [dict(role="user", content="执行北京时间 09:35 板块轮动")]}
        request.tool_call = dict(name=guard.SERVER + "_stock_news_prepare", args=dict(window="N1"))
        with self.assertRaisesRegex(RuntimeError, "TOOL_NOT_ALLOWED"):
            middleware._check_tool(request)

    def test_completion_requires_the_window_publication(self):
        middleware = guard.StockNativeRoundsMiddleware()
        ready = self.receipt("stock_news_prepare", dict(state="READY", window="N1", window_id="w"))
        with self.assertRaisesRegex(RuntimeError, "ROUND_NOT_COMMITTED"):
            middleware.after_agent(self.state(ready), None)
        published = self.receipt("stock_news_submit", dict(state="PUBLISHED", window="N1", window_id="w"))
        self.assertIsNone(middleware.after_agent(self.state(ready, published), None))
        other = self.receipt("stock_news_submit", dict(state="PUBLISHED", window="N2", window_id="w"))
        with self.assertRaisesRegex(RuntimeError, "NEWS_NOT_COMMITTED"):
            middleware.after_agent(self.state(ready, other), None)
        skipped = self.receipt("stock_news_prepare", dict(state="SKIPPED", window="N1", reason="NON_TRADING_DAY"))
        self.assertIsNone(middleware.after_agent(self.state(skipped), None))
        self.assertEqual(len(guard.NEWS_TOOLS), 3)


class NewsMCP(unittest.TestCase):
    def test_news_tools_are_opt_in_and_submit_decodes_scores_once(self):
        from io import BytesIO
        from unittest.mock import Mock
        from modules.strategy_hermes.native_mcp import application, tools_schema
        self.assertEqual(len(tools_schema()), 3)
        self.assertEqual([t["name"] for t in tools_schema(news=True)][3:],
                         ["stock_news_prepare", "stock_news_submit", "stock_news_status"])
        news = Mock()
        news.submit.return_value = dict(state="PUBLISHED", window="N1", window_id="w", run_id="w")
        app = application(Mock(), "x" * 48, wait_seconds=0, news=news)
        body = dict(jsonrpc="2.0", id=1, method="tools/call", params=dict(name="stock_news_submit", arguments=dict(
            window_id="w", part="1", scores=json.dumps([{"i": 1, "p": "+", "s": 3, "n": "F"}]))))
        raw = json.dumps(body).encode()
        env = dict(REQUEST_METHOD="POST", PATH_INFO="/mcp", CONTENT_TYPE="application/json", CONTENT_LENGTH=str(len(raw)),
                   HTTP_AUTHORIZATION="Bearer " + "x" * 48, **{"wsgi.input": BytesIO(raw)})
        result = json.loads(b"".join(app(env, lambda *a: None)))
        self.assertFalse(result["result"]["isError"])
        raw = json.dumps(dict(jsonrpc="2.0", id=2, method="tools/list")).encode()
        env.update(CONTENT_LENGTH=str(len(raw)), **{"wsgi.input": BytesIO(raw)})
        listed = json.loads(b"".join(app(env, lambda *a: None)))["result"]["tools"]
        self.assertEqual([t["name"] for t in listed][-3:], ["stock_news_prepare", "stock_news_submit", "stock_news_status"])
        news.submit.assert_called_once_with("w", 1, [{"i": 1, "p": "+", "s": 3, "n": "F"}])


class NewsAlerts(unittest.TestCase):
    def test_source_down_queues_one_daily_alert_without_news_text(self):
        from io import BytesIO
        from unittest.mock import Mock
        from modules.strategy_hermes.native_mcp import application
        news = Mock()
        news.status.return_value = dict(state="PUBLISHED", window="N1", window_id="w", run_id="w", trade_date=DAY,
                                        source_down=True, feedback="x")
        app = application(Mock(), "x" * 48, wait_seconds=0, news=news)
        raw = json.dumps(dict(jsonrpc="2.0", id=1, method="tools/call",
                              params=dict(name="stock_news_status", arguments=dict(window_id="w")))).encode()
        env = dict(REQUEST_METHOD="POST", PATH_INFO="/mcp", CONTENT_TYPE="application/json", CONTENT_LENGTH=str(len(raw)),
                   HTTP_AUTHORIZATION="Bearer " + "x" * 48, **{"wsgi.input": BytesIO(raw)})
        with patch("modules.strategy_hermes.qq_task_notices.enabled", return_value=True), \
                patch("modules.strategy_hermes.qq_task_notices.enqueue_status", return_value=dict(state="PENDING")) as queued:
            b"".join(app(env, lambda *a: None))
        args, kwargs = queued.call_args
        self.assertEqual((args[1], args[2], args[3]), (dict(state="FAILED", error="NEWS_SOURCE_DOWN"), "news", "N1"))
        self.assertEqual(kwargs["identity"], DAY + ":NEWS_SOURCE_DOWN")


class FakeClient:
    def __init__(self):
        self.calls = []

    def call(self, operation, payload, *, timeout):
        self.calls.append(payload["query"])
        return dict(status="READY", source="octop:mx-search", requests=1, http_status=200,
                    items=[dict(title="低空经济新规出台", published_at=f"{DAY}T09:10:00+08:00", source="财联社", url=None),
                           dict(title="旧闻", published_at="2031-02-01T09:10:00+08:00", source="财联社", url=None)])


@unittest.skipUnless(ENV, "set STAGE2_TEST_ENV_FILE to run PostgreSQL integration")
class NewsWindowsPipeline(unittest.TestCase):
    def setUp(self):
        from dataclasses import replace
        from modules.strategy_hermes.stage2.postgres import PostgresLedger
        from modules.strategy_hermes.stage2.settings import Settings
        settings = Settings.read(ENV)
        self.ns = settings.redis_prefix + "news:" + uuid4().hex
        self.store = PostgresLedger(replace(settings, namespace=self.ns), "FROZEN")
        self.store.migrate()
        self.addCleanup(self.clean)
        self.news = nr.NewsWindows(self.store, None)
        calendar = patch.object(nr, "runtime_calendar", return_value=[PREVIOUS, DAY])
        calendar.start()
        self.addCleanup(calendar.stop)

    def clean(self):
        with self.store._connect() as conn, conn.transaction():
            conn.execute("DELETE FROM news_windows WHERE ns=%s", (self.ns,))
            conn.execute("DELETE FROM mx_daily_usage WHERE ns=%s", (self.ns,))
            conn.execute("DELETE FROM supplier_market_batches WHERE scope->>'purpose'='news' AND scope->>'window' LIKE '2031-%%'")
            conn.execute("DELETE FROM supplier_market_batches WHERE provider='kaipanla' AND scope->>'test'=%s", (self.ns,))

    def fake_pages(self, root, endpoint, overrides=None, *, timeout=10):
        received = at(DAY, "09:28")
        if endpoint == "096":
            rows = ROWS if int((overrides or {}).get("Index", 0)) == 0 else []
            return dict(List=rows, Time=int(received.timestamp()), errcode="0"), dict(st="100", Index=str((overrides or {}).get("Index", 0))), received
        if endpoint == "097":
            topic = dict(ID="77", Title="低空经济迎来政策催化", Time=str(int(at(DAY, "06:45").timestamp())), HotVal=120000)
            return dict(List=[dict(Day=DAY, List=[topic])], errcode="0"), {}, received
        return dict(List=[], errcode="0"), {}, received

    def fake_fetch(self, request, *, timeout=10):
        return dict(Title="低空经济迎来政策催化", Content="<p>多地出台低空经济支持政策，产业链订单加速落地。</p>", ZSCode="801002",
                    errcode="0")

    def seed_board(self):
        """041 ranking and 046 members far in the future so they are the latest saved pages."""
        clock = datetime(2031, 3, 4, 9, 20, tzinfo=CHINA)
        rows = [["801001", "芯片", 900, "1.2"], ["801002", "低空经济", 800, "0.8"], ["801003", "PCB", 700, "0.5"]]
        members = {"801003": [["600001", "甲科技"]], "801002": [["000002", "乙股份"]]}
        with self.store._connect() as conn, conn.transaction():
            conn.execute("INSERT INTO supplier_market_batches VALUES (%s,'kaipanla','041',%s,%s,%s,3,%s)",
                         (uuid4().hex, json.dumps(dict(Index="0", test=self.ns)), clock, clock + timedelta(days=3650),
                          json.dumps(dict(rows=rows))))
            for index in range(100):
                plate = f"8019{index:02d}"
                body = dict(rows=members.get(plate, [["600999", "占位"]]))
                conn.execute("INSERT INTO supplier_market_batches VALUES (%s,'kaipanla','046',%s,%s,NULL,1,%s)",
                             (uuid4().hex, json.dumps(dict(Date="2041-01-01", PlateID=plate, Index="0", test=self.ns)),
                              clock, json.dumps(body)))
            for plate, body in members.items():
                conn.execute("INSERT INTO supplier_market_batches VALUES (%s,'kaipanla','046',%s,%s,NULL,1,%s)",
                             (uuid4().hex, json.dumps(dict(Date="2041-01-01", PlateID=plate, Index="0", test=self.ns)),
                              clock, json.dumps(dict(rows=body))))

    def test_window_flow_from_prepare_to_heat(self):
        self.seed_board()
        self.assertEqual(self.news.prepare("N1", now=at(DAY, "08:00"))["reason"], "OUTSIDE_NEWS_WINDOW")
        self.assertEqual(self.news.prepare("N1", now=at("2031-03-08", "09:28"))["reason"], "NON_TRADING_DAY")
        queued = self.news.prepare("N1", now=at(DAY, "09:27"))
        self.assertEqual(queued["state"], "QUEUED")
        self.assertEqual(self.news.prepare("N1", now=at(DAY, "09:28"))["window_id"], queued["window_id"])
        job = self.news.claim()
        client = FakeClient()
        with patch.object(nc, "fetch_page", self.fake_pages), patch.object(nc, "fetch", self.fake_fetch), \
                patch.object(nc, "link_file", return_value=Path("/unused/099_topic-article.json")), \
                patch.object(nc, "news_request", return_value=(None, {})):
            ready = self.news.collect(job, "/unused", client, now=at(DAY, "09:28"))
        self.assertEqual(ready["state"], "READY")
        self.assertEqual((ready["part"], ready["parts"]), (1, 1))
        titles = {item["t"]: item for item in ready["items"]}
        self.assertIn("低空经济迎来政策催化", titles)
        self.assertIn("产业链订单加速落地", titles["低空经济迎来政策催化"]["x"])
        self.assertEqual(titles["低空经济迎来政策催化"]["cand"], ["kaipanla:801002"])
        self.assertIn("低空经济新规出台", titles)
        self.assertNotIn("前一交易日盘中旧闻，工信部发布通知。", titles)  # before the previous close
        chip = titles["芯片龙头获大额订单"]
        self.assertEqual(chip["cand"][0], "kaipanla:801001")
        self.assertEqual(chip["cand"][1], "kaipanla:801003")
        self.assertEqual(len(client.calls), 2)
        scores = [dict(i=row["i"], p="+", s=4, n="F", h="D", e="POL", sec=["kaipanla:801002"] if "低空" in row["t"] else [],
                       r="政策催化") for row in ready["items"]]
        with self.assertRaisesRegex(ValueError, "NEWS_PART_MISMATCH"):
            self.news.submit(ready["window_id"], 2, scores, now=at(DAY, "09:30"))
        published = self.news.submit(ready["window_id"], 1, scores, now=at(DAY, "09:30"))
        self.assertEqual((published["state"], published["scoring"]), ("PUBLISHED", "MODEL"))
        top = {row["sector_id"]: row for row in published["top_sectors"]}
        self.assertIn("kaipanla:801002", top)
        self.assertIn("kaipanla:801001", top)
        self.assertIn("热点新闻 N1", published["feedback"])
        again = self.news.submit(ready["window_id"], 1, [], now=at(DAY, "09:31"))
        self.assertEqual(again["state"], "PUBLISHED")
        with self.store._connect() as conn:
            usage = conn.execute("SELECT requests,ok FROM mx_daily_usage WHERE ns=%s", (self.ns,)).fetchone()
            kinds = conn.execute("""SELECT jsonb_typeof(w.stats), jsonb_typeof(w.payload), jsonb_typeof(i.candidates),
                jsonb_typeof(s.sectors), (w.stats->>'scored')::int FROM news_windows w JOIN news_items i USING (ns, window_id)
                JOIN news_scores s USING (ns, item_id) WHERE w.ns=%s LIMIT 1""", (self.ns,)).fetchone()
        self.assertEqual(usage[0], 2)
        self.assertEqual(kinds, ("object", "object", "array", "array", len(scores)))
        view = nr.read_news(self.store, f"day={DAY}&end={DAY}")
        self.assertEqual(view["windows"][0]["state"], "PUBLISHED")
        self.assertEqual(view["heat"][0]["heat_rank"], 1)
        self.assertIn("NO_SNAPSHOT", view["compare_all"])

    def test_unscored_window_publishes_program_only_after_the_deadline(self):
        self.news.prepare("N2", now=at(DAY, "10:28"))
        job = self.news.claim()
        with patch.object(nc, "fetch_page", self.fake_pages):
            ready = self.news.collect(job, "/unused", None, now=at(DAY, "10:28"))
        self.assertEqual(ready["state"], "READY")
        self.news.expire(now=at(DAY, "10:34"))
        status = self.news.status(ready["window_id"])
        self.assertEqual((status["state"], status["scoring"], status["error"]), ("PUBLISHED", "PROGRAM_ONLY", "NEWS_UNSCORED"))
        late = self.news.submit(ready["window_id"], 1, [], now=at(DAY, "10:35"))
        self.assertEqual(late["state"], "PUBLISHED")

    def test_timeliness_counts_news_lead_and_pre_open_value(self):
        with self.store._connect() as conn, conn.transaction():
            ids = {}
            for name, published in (("N0", "09:00"), ("N1", "09:30")):
                ids[name] = uuid4()
                conn.execute("""INSERT INTO news_windows (ns,window_id,trade_date,window_name,state,since,deadline,published_at)
                    VALUES (%s,%s,%s,%s,'PUBLISHED',%s,%s,%s)""", (self.ns, ids[name], DAY, name, at(PREVIOUS, "15:00"),
                                                                  at(DAY, "09:33"), at(DAY, published)))
            heat = [("N0", "kaipanla:801001", 5.0, None, 1), ("N0", "kaipanla:801002", 4.0, None, 2),
                    ("N1", "kaipanla:801003", 6.0, 6.0, 1)]
            for name, sid, pos, change, rank in heat:
                conn.execute("""INSERT INTO sector_news_heat (ns,window_id,trade_date,window_name,sector_id,heat_pos,heat_neg,
                    heat_rank,heat_change,items,news_refs,params_version) VALUES (%s,%s,%s,%s,%s,%s,0,%s,%s,1,'[]','t')""",
                             (self.ns, ids[name], DAY, name, sid, pos, rank, change))
            conn.execute("INSERT INTO runs VALUES (%s,'{}',NULL,'FROZEN') ON CONFLICT DO NOTHING", (self.ns,))
            rounds = [("09:35", {"kaipanla:801001": "0.004", "kaipanla:801002": "0.02", "kaipanla:801003": "0.002",
                                 "kaipanla:801004": "-0.01"}),
                      ("14:30", {"kaipanla:801001": "0.015", "kaipanla:801002": "0.03", "kaipanla:801003": "0.004",
                                 "kaipanla:801004": "-0.02"})]
            for slot, values in rounds:
                evidence = {sid: dict(board_return_ratio=value) for sid, value in values.items()}
                conn.execute("INSERT INTO report_summaries (ns,id,at,body,market_evidence) VALUES (%s,%s,%s,'{}',%s)",
                             (self.ns, "r" + slot, f"{DAY}T{slot}:30+08:00", json.dumps(evidence)))
        with self.store._connect() as conn:
            result = nr.timeliness(conn, self.ns, DAY, DAY)
        self.assertEqual(result["lead"]["NEWS_LED"], 1)      # 801001: below 1% at 09:35, 1.5% at 14:30
        self.assertEqual(result["lead"]["PRICE_FIRST"], 1)   # 801002 already up 2% at the first round
        self.assertEqual(result["lead"]["NO_FOLLOW"], 1)     # 801003 never reached 1%
        self.assertEqual(result["lead"]["ratio"], 0.5)
        self.assertEqual((result["n0"]["samples"], result["n0"]["up_share"]), (2, 1.0))
        with self.store._connect() as conn, conn.transaction():
            conn.execute("DELETE FROM report_summaries WHERE ns=%s", (self.ns,))
            conn.execute("DELETE FROM runs WHERE ns=%s", (self.ns,))

    def test_mx_daily_cap_and_retention(self):
        with self.store._connect() as conn:
            conn.execute("INSERT INTO mx_daily_usage (ns,usage_date,requests) VALUES (%s,%s,%s)",
                         (self.ns, datetime.now(CHINA).date(), nr.MX_DAILY_CAP))
        self.assertFalse(nr.reserve_mx(self.store))
        self.news.prepare("N3", now=at(DAY, "12:58"))
        result = nr.retention(self.store, now=at(DAY, "12:00") + timedelta(days=nr.RETENTION_DAYS + 1))
        self.assertEqual(result["windows"], 1)


if __name__ == "__main__":
    unittest.main()