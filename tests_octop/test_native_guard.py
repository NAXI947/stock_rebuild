"""Run with OCTOP's installed LangChain runtime; no model or network requests."""
import asyncio
from datetime import datetime, timedelta, timezone
import json
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from deploy.octop_native_guard import MAINTENANCE_TOOLS, MAX_MODEL_CALLS, TOOLS, StockNativeRoundsMiddleware, native_filesystem_middleware

INSTRUCTION = "执行北京时间 13:05 板块轮动与ETF穿透本轮任务。"


def message(kind, content="", name=""):
    if kind == "human" and not content:
        content = INSTRUCTION
    return {"type": kind, "content": content, "name": name}


class NativeGuardTests(unittest.TestCase):
    def setUp(self):
        self.guard = StockNativeRoundsMiddleware()
        self.name = "stock-v4-rounds_stock_hermes_status"

    def request(self, messages=None):
        request = SimpleNamespace(state={"messages": messages or [message("human")]},
                                  tools=[SimpleNamespace(name=name) for name in [*TOOLS, *MAINTENANCE_TOOLS, "task", "execute", "web_fetch", "cronjob_create"]])
        request.override = lambda **kwargs: SimpleNamespace(**kwargs)
        return request

    def test_light_deadline_and_single_correction(self):
        from deploy.octop_native_guard import light_timeout, LIGHT_TOOLS
        now=datetime.now(timezone.utc)
        ready=dict(state="READY",slot="10:05",expires_at=(now+timedelta(seconds=90)).isoformat())
        def tool(suffix, body):
            return message("tool",json.dumps(body),next(n for n in LIGHT_TOOLS if n.endswith(suffix)))
        state={"messages":[message("human"),tool("prepare",ready),tool("submit",{"isError":True})]}
        self.assertEqual(light_timeout(state,"light:10:05",now=now),85)
        with self.assertRaisesRegex(RuntimeError,"DEADLINE"):
            light_timeout(state,"light:10:05",now=now+timedelta(seconds=86))
        state["messages"].append(tool("submit",{"isError":True}))
        with self.assertRaisesRegex(RuntimeError,"CORRECTION"):
            light_timeout(state,"light:10:05",now=now)

    def test_only_three_model_tools(self):
        result = self.guard.wrap_model_call(self.request(), lambda r: r)
        self.assertEqual({t.name for t in result.tools}, TOOLS)
        self.assertEqual(len(result.tools), 3)
        self.assertEqual(MAX_MODEL_CALLS, 60)

    def test_ready_timeout_uses_original_deadline_and_reserves_publication(self):
        from deploy.octop_native_guard import analysis_timeout
        now = datetime(2026, 12, 23, 13, 7, tzinfo=timezone(timedelta(hours=8)))
        ready = dict(state="READY", slot="13:05", run_id="r",
                     expires_at=(now + timedelta(seconds=550)).isoformat())
        messages = [message("human"), message("tool", [{"type": "text", "text": json.dumps(ready)}], self.name)]
        state = {"messages": messages}
        self.assertEqual(analysis_timeout(state, "13:05", now=now), 360)
        self.assertIsNone(analysis_timeout(state, "09:35", now=now))
        self.assertIsNone(analysis_timeout(state, "news:N2", now=now))
        self.assertIsNone(analysis_timeout(state, "maintenance:market", now=now))
        messages.append(message("tool", '{"state":"TOOL_ERROR"}', "stock-v4-rounds_stock_hermes_submit"))
        self.assertEqual(analysis_timeout(state, "13:05", now=now + timedelta(seconds=80)), 300)
        with self.assertRaisesRegex(RuntimeError, "ANALYSIS_BUDGET_EXHAUSTED"):
            analysis_timeout(state, "13:05", now=now + timedelta(seconds=380))
        for status in ("SUBMITTED", "PUBLISHING", "PUBLISHED", "FAILED"):
            result = message("tool", json.dumps(dict(ready, state=status)), self.name)
            self.assertIsNone(analysis_timeout({"messages": messages + [result]}, "13:05", now=now))
        self.assertIsNone(analysis_timeout({"messages": messages + [message("human")]}, "13:05", now=now))
        with self.assertRaisesRegex(RuntimeError, "ROUND_NOT_COMMITTED"):
            self.guard.after_agent(state, None)

    def test_real_async_handler_gets_extended_timeout_only_for_valid_ready(self):
        from langchain_core.messages import ToolMessage
        async def handler(request):
            return "ok"
        async def capture(coro, timeout):
            return await coro, timeout
        for expiry, expected in [
            ((datetime.now(timezone.utc) + timedelta(seconds=590)).isoformat(), 360),
            ("invalid", 240), (None, 240), ("2026-12-23T13:15:00", 240),
        ]:
            ready = dict(state="READY", slot="13:05", run_id="r", expires_at=expiry)
            tool = ToolMessage(content=[{"type":"text", "text":json.dumps(ready)}],
                               name="stock-v4-rounds_stock_hermes_prepare", tool_call_id="t")
            with patch("deploy.octop_native_guard.asyncio.wait_for", capture):
                result = asyncio.run(self.guard.awrap_model_call(self.request([message("human"), tool]), handler))
            self.assertEqual(result, ("ok", expected))

    def test_timeout_cancels_handler_and_reports_slot(self):
        stopped = []
        async def blocked(request):
            try:
                await asyncio.sleep(10)
            finally:
                stopped.append(True)
        with patch("deploy.octop_native_guard.analysis_timeout", return_value=0.02):
            with self.assertRaisesRegex(TimeoutError, "STOCK_NATIVE_MODEL_TIMEOUT slot=13:05"):
                asyncio.run(self.guard.awrap_model_call(self.request(), blocked))
        self.assertEqual(stopped, [True])

    def test_commandcode_effort_is_bound_only_to_the_ready_call(self):
        from langchain.agents.middleware import ModelRequest
        from langchain_core.messages import HumanMessage, ToolMessage
        from langchain_openai import ChatOpenAI
        from deploy.octop_native_guard import COMMANDCODE_FLASH

        async def inspect_request(req):
            return req.model_settings

        def invoke(model_id, status, **settings):
            model = ChatOpenAI(model=model_id, api_key="test-only", base_url="http://localhost")
            expiry = (datetime.now(timezone.utc) + timedelta(seconds=480)).isoformat()
            receipt = dict(state=status, run_id="r", slot="13:05", expires_at=expiry)
            messages = [HumanMessage(content=INSTRUCTION),
                        ToolMessage(name=self.name, content=json.dumps(receipt), tool_call_id="t")]
            req = ModelRequest(model=model, messages=messages, state={"messages": messages},
                               model_settings=settings)
            before = dict(settings)
            bound = asyncio.run(self.guard.awrap_model_call(req, inspect_request))
            self.assertEqual(req.model_settings, before)
            self.assertIsNone(model.reasoning_effort)
            return bound

        self.assertEqual(invoke(COMMANDCODE_FLASH, "READY", max_tokens=32000),
                         {"reasoning_effort": "low", "max_tokens": 32000})
        self.assertEqual(invoke(COMMANDCODE_FLASH, "READY", reasoning_effort="medium"),
                         {"reasoning_effort": "medium"})
        for status in ("PREPARING", "SUBMITTED", "PUBLISHED"):
            self.assertEqual(invoke(COMMANDCODE_FLASH, status), {})
        self.assertEqual(invoke("other-provider/deepseek-v4.1-flash", "READY"), {})

    def test_direct_forbidden_calls_never_reach_handler(self):
        for name in ("task", "execute", "read_file", "cronjob_create", "other_stock_hermes_submit", *MAINTENANCE_TOOLS):
            with self.assertRaisesRegex(RuntimeError, "TOOL_NOT_ALLOWED"):
                self.guard.wrap_tool_call(SimpleNamespace(tool_call={"name": name}, state={"messages": [message("human")]}),
                                          lambda _: self.fail("forbidden handler executed"))

    def test_async_allowed_and_forbidden(self):
        async def handler(request):
            return "called"
        self.assertEqual(asyncio.run(self.guard.awrap_tool_call(
            SimpleNamespace(tool_call={"name": self.name}, state={"messages": [message("human")]}), handler)), "called")
        with self.assertRaisesRegex(RuntimeError, "TOOL_NOT_ALLOWED"):
            asyncio.run(self.guard.awrap_tool_call(SimpleNamespace(tool_call={"name": "task"}, state={"messages": [message("human")]}), handler))

    def test_eighth_model_reply_exhausts_budget(self):
        history = [message("human")] + [message("ai", "working")] * MAX_MODEL_CALLS
        with self.assertRaisesRegex(RuntimeError, "MODEL_CALL_BUDGET"):
            self.guard.wrap_model_call(self.request(history), lambda _: self.fail("model called"))
        self.guard.wrap_model_call(self.request(history + [message("human")]), lambda r: r)

    def test_real_nested_published_receipt(self):
        body = {"content": [{"type": "text", "text": json.dumps({"state": "PUBLISHED", "slot": "13:05", "report_id": "report-test", "run_id": "r", "qq": "FAILED"})}]}
        self.guard.after_agent({"messages": [message("human"), message("tool", json.dumps(body), self.name)]}, None)

    def test_skip_is_terminal(self):
        body = dict(state="SKIPPED", slot="13:05", reason="NON_TRADING_DAY")
        self.guard.after_agent({"messages": [message("human"), message("tool", json.dumps(body), self.name)]}, None)

    def test_failed_mcp_envelope_keeps_trusted_stage(self):
        for stage in ("PREPARE", "ANALYZE", "PUBLISH"):
            body = {"isError": True, "content": [{"text": json.dumps(dict(state="FAILED", slot="13:05", stage=stage))}]}
            with self.assertRaisesRegex(RuntimeError, f"STOCK_NATIVE_{stage}_FAILED"):
                self.guard.after_agent({"messages": [message("human"), message("tool", json.dumps(body), self.name)]}, None)

    def test_wrong_slot_and_missing_report_fail(self):
        for body in (dict(state="PUBLISHED", slot="09:35", report_id="old"),
                     dict(state="PUBLISHED", slot="13:05"),
                     dict(state="SKIPPED", slot="13:05", reason="invented")):
            with self.assertRaisesRegex(RuntimeError, "ROUND_NOT_COMMITTED"):
                self.guard.after_agent({"messages": [message("human"), message("tool", json.dumps(body), self.name)]}, None)
        with self.assertRaisesRegex(RuntimeError, "SLOT_MISMATCH"):
            self.guard.wrap_tool_call(SimpleNamespace(state={"messages": [message("human")]},
                tool_call={"name": "stock-v4-rounds_stock_hermes_prepare", "args": {"slot": "09:35"}}),
                lambda _: self.fail("wrong slot executed"))

    def test_fabricated_prose_old_turn_and_failed_receipt_are_rejected(self):
        samples = [
            [message("human"), message("ai", '{"state":"PUBLISHED"}')],
            [message("human"), message("tool", '{"state":"PUBLISHED"}', "unrelated")],
            [message("human"), message("tool", '{"state":"FAILED"}', self.name)],
            [message("human"), message("tool", '{"state":"PUBLISHED"}', self.name), message("human"), message("ai", "done")],
            [message("human"), message("tool", '{"isError":true,"content":[{"text":"{\\"state\\":\\"PUBLISHED\\"}"}]}', self.name)],
        ]
        for messages in samples:
            with self.assertRaisesRegex(RuntimeError, "ROUND_NOT_COMMITTED"):
                self.guard.after_agent({"messages": messages}, None)

    def _graph(self, replies, result):
        from langchain.agents import create_agent
        from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel
        from langchain_core.tools import StructuredTool

        class ToolModel(FakeMessagesListChatModel):
            def bind_tools(self, tools, **kwargs):
                if {tool.name for tool in tools} - TOOLS:
                    raise AssertionError("Model saw an out-of-scope tool")
                return self

        tool = StructuredTool.from_function(lambda: json.dumps(result), name=self.name, description="Frozen test receipt")
        forbidden = StructuredTool.from_function(lambda: self.fail("forbidden tool executed"), name="execute", description="Must be blocked")
        return create_agent(model=ToolModel(responses=replies), tools=[tool, forbidden], middleware=[self.guard])

    def test_actual_async_graph_published(self):
        from langchain_core.messages import AIMessage, HumanMessage
        replies = [AIMessage(content="", tool_calls=[{"name": self.name, "args": {}, "id": "call1", "type": "tool_call"}]),
                   AIMessage(content="报告已保存")]
        graph = self._graph(replies, {"state": "PUBLISHED", "slot": "13:05", "report_id": "test-report", "run_id": "test-only"})
        output = asyncio.run(graph.ainvoke({"messages": [HumanMessage(content=INSTRUCTION)]}))
        self.assertEqual(output["messages"][-1].content, "报告已保存")

    def test_actual_async_graph_false_success_raises(self):
        from langchain_core.messages import AIMessage, HumanMessage
        graph = self._graph([AIMessage(content="已经完成")], {"state": "FAILED"})
        with self.assertRaisesRegex(RuntimeError, "ROUND_NOT_COMMITTED"):
            asyncio.run(graph.ainvoke({"messages": [HumanMessage(content=INSTRUCTION)]}))

    def test_actual_deepagent_large_receipt_stays_in_context(self):
        from deepagents import create_deep_agent
        from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel
        from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
        from langchain_core.tools import StructuredTool

        class ToolModel(FakeMessagesListChatModel):
            def bind_tools(self, tools, **kwargs):
                if {tool.name for tool in tools} - TOOLS:
                    raise AssertionError("Model saw an out-of-scope deepagent tool")
                return self

        content = json.dumps(dict(state="PUBLISHED", slot="13:05", report_id="large-report",
                                  feedback="evidence " * 40000 + "COMPLETE_RECEIPT_END"))
        tool = StructuredTool.from_function(lambda: content, name=self.name, description="Large frozen receipt")
        replies = [AIMessage(content="", tool_calls=[dict(name=self.name, args={}, id="large", type="tool_call")]),
                   AIMessage(content="完成")]
        graph = create_deep_agent(model=ToolModel(responses=replies), tools=[tool],
                                  middleware=[native_filesystem_middleware(), self.guard])
        output = asyncio.run(graph.ainvoke({"messages": [HumanMessage(content=INSTRUCTION)]}))
        results = [m.content for m in output["messages"] if isinstance(m, ToolMessage)]
        self.assertEqual(results, [content])


if __name__ == "__main__":
    unittest.main()


class EtfFieldFeedbackTests(unittest.TestCase):
    """eligible-entries-v1: a buy priority is optional; only malformed or duplicate values are returned."""

    def request(self, decisions):
        ready = {"state": "READY", "run_id": "run-1", "analysis": {"etf_selection_contract": "explicit-etfs-v1"}}
        messages = [message("human"), message("tool", json.dumps(ready), "stock-v4-rounds_stock_hermes_status")]
        call = {"id": "call-1", "name": "stock-v4-rounds_stock_hermes_submit",
                "args": {"run_id": "run-1", "decisions": json.dumps(decisions)}}
        return SimpleNamespace(tool_call=call, state={"messages": messages})

    def feedback(self, decisions):
        from deploy.octop_native_guard import etf_format_feedback
        result = etf_format_feedback(self.request(decisions))
        return None if result is None else json.loads(result.content)

    def test_choices_without_priority_pass_to_backend(self):
        self.assertIsNone(self.feedback([
            {"sector_id": "a", "phase": "MAINTAIN", "etf_choices": ["159001.SZ"]},
            {"sector_id": "b", "phase": "STRENGTHEN", "etf_choices": ["159002.SZ"], "buy_priority": 1},
            {"sector_id": "c", "phase": "WEAKEN", "etf_choices": []},
        ]))

    def test_invalid_or_duplicate_priority_and_malformed_choices_are_returned(self):
        result = self.feedback([
            {"sector_id": "a", "etf_choices": ["159001.SZ"], "buy_priority": 1},
            {"sector_id": "b", "etf_choices": ["159002.SZ"], "buy_priority": 1},
            {"sector_id": "c", "etf_choices": ["159003.SZ"], "buy_priority": 0},
            {"sector_id": "d", "etf_choices": "159004.SZ"},
        ])
        self.assertEqual(result["error"], "ETF_FIELDS_INVALID")
        self.assertEqual(sorted(set(result["sectors"])), ["a", "b", "c", "d"])

    def test_single_model_call_limit_is_240_seconds(self):
        from deploy.octop_native_guard import MODEL_TIMEOUT_SECONDS
        self.assertEqual(MODEL_TIMEOUT_SECONDS, 240)


class ResearchSkillInjectionTests(unittest.TestCase):
    """The OCTOP-edited workspace skill replaces the marker on every research model call."""

    def setUp(self):
        import tempfile
        from pathlib import Path
        import deploy.octop_native_guard as guard
        self.guard = guard
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        root = Path(self.dir.name)
        self.skill, self.last_good = root / "skills/a-share-hotspot-scout/SKILL.md", root / "last-good.md"
        self.skill.parent.mkdir(parents=True)
        self.saved = guard.SKILL_PATH, guard.LAST_GOOD_PATH
        guard.SKILL_PATH, guard.LAST_GOOD_PATH = self.skill, self.last_good
        self.addCleanup(lambda: setattr(guard, "SKILL_PATH", self.saved[0]) or setattr(guard, "LAST_GOOD_PATH", self.saved[1]))

    def rules(self, tag):
        return f"# 规则 {tag}\n" + "调用 stock_hermes_submit 提交 etf_choices 与 evidence_refs。\n" * 60

    def run_graph(self, slot_instruction=INSTRUCTION):
        from deepagents import create_deep_agent
        from langchain.agents.middleware import AgentMiddleware
        from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel
        from langchain_core.messages import AIMessage, HumanMessage
        from langchain_core.tools import StructuredTool
        seen = []

        class Probe(AgentMiddleware):
            async def awrap_model_call(self, request, handler):
                seen.append(request.system_message.content)
                return await handler(request)

        class ToolModel(FakeMessagesListChatModel):
            def bind_tools(self, tools, **kwargs):
                return self

        name = "stock-v4-rounds_stock_hermes_status"
        receipt = json.dumps({"state": "PUBLISHED", "slot": "13:05", "report_id": "r", "run_id": "x"})
        tool = StructuredTool.from_function(lambda: receipt, name=name, description="receipt")
        replies = [AIMessage(content="", tool_calls=[dict(name=name, args={}, id="c1", type="tool_call")]),
                   AIMessage(content="完成")]
        graph = create_deep_agent(model=ToolModel(responses=replies), tools=[tool],
                                  system_prompt=self.guard.SKILL_MARKER + "\n说明行",
                                  middleware=[native_filesystem_middleware(), StockNativeRoundsMiddleware(), Probe()])
        asyncio.run(graph.ainvoke({"messages": [HumanMessage(content=slot_instruction)]}))
        return seen

    def test_every_research_call_receives_the_current_workspace_skill(self):
        self.skill.write_text(self.rules("A"), encoding="utf-8")
        seen = self.run_graph()
        self.assertEqual(len(seen), 2)
        for content in seen:
            self.assertIn("# 规则 A", content)
            self.assertNotIn(self.guard.SKILL_MARKER, content)
            self.assertNotIn("## Skills System", content)
        self.assertEqual(self.last_good.read_text(encoding="utf-8"), self.rules("A"))
        self.skill.write_text(self.rules("B"), encoding="utf-8")
        self.assertIn("# 规则 B", self.run_graph()[0])

    def test_broken_skill_falls_back_to_last_good_and_missing_both_fails(self):
        self.skill.write_text(self.rules("A"), encoding="utf-8")
        self.guard.research_skill()
        self.skill.write_text("too short", encoding="utf-8")
        text, source, _ = self.guard.research_skill()
        self.assertEqual((text, source), (self.rules("A"), "last_good:SIZE"))
        self.skill.unlink()
        self.assertEqual(self.guard.research_skill()[1], "last_good:MISSING")
        self.last_good.unlink()
        with self.assertRaisesRegex(RuntimeError, "STOCK_NATIVE_SKILL_UNAVAILABLE"):
            self.guard.research_skill()

    def test_maintenance_and_news_prompts_are_untouched(self):
        self.skill.write_text(self.rules("A"), encoding="utf-8")
        request = SimpleNamespace(state={"messages": [message("human", "执行热点新闻研判 N1，北京时间09:28。")]},
                                  tools=[], system_message=SimpleNamespace(content=self.guard.SKILL_MARKER))
        request.override = lambda **kwargs: SimpleNamespace(**{**vars(request), **kwargs})
        result = StockNativeRoundsMiddleware()._filter(request)
        self.assertEqual(result.system_message.content, self.guard.SKILL_MARKER)


class ResearchSkillBlockContent(ResearchSkillInjectionTests):
    def test_content_blocks_are_rewritten(self):
        from langchain_core.messages import SystemMessage
        self.skill.write_text(self.rules("C"), encoding="utf-8")
        request = SimpleNamespace(state={"messages": [message("human")]}, tools=[],
                                  system_message=SystemMessage(content=[{"type": "text", "text": self.guard.SKILL_MARKER},
                                                                        {"type": "text", "text": "其他"}]))
        request.override = lambda **kwargs: SimpleNamespace(**{**vars(request), **kwargs})
        result = StockNativeRoundsMiddleware()._filter(request)
        self.assertIn("# 规则 C", result.system_message.content[0]["text"])
        self.assertEqual(result.system_message.content[1]["text"], "其他")


class QuotaFuseTests(unittest.TestCase):
    def setUp(self):
        import importlib
        self.guard = importlib.import_module("deploy.octop_native_guard")

    def quota_at_reset(self, *, source_age=120, served_age=90, export_age=0, reset_age=60):
        import os
        from pathlib import Path
        now = datetime(2027, 1, 2, 3, 0, tzinfo=timezone.utc)
        def stamp(age):
            return None if age is None else (now - timedelta(seconds=age)).isoformat()
        payload = dict(schema_version="stock-native-quota-v1", rolling_5h_ratio=0.52,
                       exported_at=stamp(export_age), source_read_at=stamp(source_age),
                       last_served_at=stamp(served_age), resets_at=stamp(reset_age))
        with patch.dict(os.environ, {"STOCK_NATIVE_QUOTA_FILE": "/synthetic/quota.json"}, clear=True), \
                patch.object(Path, "read_text", return_value=json.dumps(payload)), \
                patch.object(self.guard, "datetime") as clock:
            clock.now.return_value = now
            clock.fromisoformat.side_effect = datetime.fromisoformat
            return self.guard._quota_ratio()

    def test_reset_cannot_bypass_freshness_checks(self):
        cases = [
            (dict(export_age=301), "SYNC_STALE"),
            (dict(source_age=None), "SOURCE_MISSING"),
            (dict(source_age=2400, served_age=10), "SOURCE_LAGGING"),
            (dict(source_age=18001, served_age=18001), "SOURCE_STALE"),
            (dict(source_age=1801, served_age=None), "SOURCE_STALE"),
        ]
        for values, code in cases:
            with self.subTest(values=values):
                with self.assertLogs(self.guard.LOG, level="WARNING") as logs:
                    self.assertIsNone(self.quota_at_reset(**values))
                self.assertIn("STOCK_NATIVE_QUOTA_" + code, " ".join(logs.output))

    def test_reset_needs_last_call_strictly_before_reset(self):
        self.assertEqual(self.quota_at_reset(served_age=90), 0.0)
        for served_age in (None, 60, 10):
            with self.subTest(served_age=served_age):
                with self.assertLogs(self.guard.LOG, level="WARNING") as logs:
                    self.assertIsNone(self.quota_at_reset(served_age=served_age))
                self.assertIn("STOCK_NATIVE_QUOTA_RESET_UNREFRESHED", " ".join(logs.output))

    def test_reset_accepts_inclusive_freshness_limits(self):
        self.assertEqual(self.quota_at_reset(export_age=300, source_age=18000, served_age=17880), 0.0)
        with self.assertLogs(self.guard.LOG, level="WARNING") as logs:
            self.assertIsNone(self.quota_at_reset(source_age=1800, served_age=None))
        self.assertIn("RESET_UNREFRESHED", " ".join(logs.output))

    def test_current_window_reading_is_not_zeroed(self):
        for source_age, served_age, reset_age in ((60, 60, 60), (30, 10, 60), (120, 90, -60), (120, 90, None)):
            with self.subTest(source_age=source_age, reset_age=reset_age):
                self.assertEqual(self.quota_at_reset(source_age=source_age, served_age=served_age, reset_age=reset_age), 0.52)

    def test_quota_ratio_fresh_vs_stale_and_no_mid_round_interrupt(self):
        import os
        from pathlib import Path
        from tempfile import TemporaryDirectory
        with TemporaryDirectory() as tmp:
            p = Path(tmp) / "quota.json"
            fresh = datetime.now(timezone.utc).isoformat()
            p.write_text(json.dumps({"rolling_5h_ratio": 0.52, "exported_at": fresh}), encoding="utf-8")
            with patch.dict(os.environ, {"STOCK_NATIVE_QUOTA_FILE": str(p)}, clear=False):
                os.environ.pop("STOCK_NATIVE_QUOTA_RATIO", None)
                self.assertAlmostEqual(self.guard._quota_ratio(), 0.52)
                opts = self.guard.guard_options()
                # Before any tool call or model call -> fuse triggers.
                with self.assertRaisesRegex(RuntimeError, "STOCK_NATIVE_QUOTA_FUSE_SKIP"):
                    self.guard._check_quota_fuse("light:10:05", opts, {"messages": [message("human", "执行轮间机会观察 10:05。")]})
                # Formal rounds are never fused.
                self.guard._check_quota_fuse("09:35", opts, {"messages": [message("human")]})
                # Already-started light round (ai message present) is allowed to finish cleanly.
                self.guard._check_quota_fuse("light:10:05", opts, {
                    "messages": [
                        message("human", "执行轮间机会观察 10:05。"),
                        message("ai", ""),
                    ]
                })
                # Stale quota file returns None so it cannot false-fuse.
                stale = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
                p.write_text(json.dumps({"rolling_5h_ratio": 0.99, "exported_at": stale}), encoding="utf-8")
                self.assertIsNone(self.guard._quota_ratio())

                # v1 schema: sync older than 300s is rejected even if source_read_at is recent.
                now = datetime.now(timezone.utc)
                p.write_text(json.dumps({
                    "schema_version": "stock-native-quota-v1",
                    "rolling_5h_ratio": 0.55,
                    "exported_at": (now - timedelta(seconds=360)).isoformat(),
                    "source_read_at": (now - timedelta(seconds=60)).isoformat(),
                    "last_served_at": (now - timedelta(seconds=60)).isoformat(),
                }), encoding="utf-8")
                self.assertIsNone(self.guard._quota_ratio())

                # v1 schema: missing source_read_at or served lagging behind source_read_at > 120s is rejected.
                p.write_text(json.dumps({
                    "schema_version": "stock-native-quota-v1",
                    "rolling_5h_ratio": 0.55,
                    "exported_at": now.isoformat(),
                    "source_read_at": (now - timedelta(seconds=2400)).isoformat(),
                    "last_served_at": (now - timedelta(seconds=1800)).isoformat(),
                }), encoding="utf-8")
                self.assertIsNone(self.guard._quota_ratio())

                # v1 schema: without last_served_at, source_read_at older than 1800s is rejected.
                p.write_text(json.dumps({
                    "schema_version": "stock-native-quota-v1",
                    "rolling_5h_ratio": 0.55,
                    "exported_at": now.isoformat(),
                    "source_read_at": (now - timedelta(seconds=1977)).isoformat(),
                }), encoding="utf-8")
                self.assertIsNone(self.guard._quota_ratio())

                # v1 schema: idle period with no new served calls preserves exact reading (e.g. lunch break).
                p.write_text(json.dumps({
                    "schema_version": "stock-native-quota-v1",
                    "rolling_5h_ratio": 0.52,
                    "exported_at": now.isoformat(),
                    "source_read_at": (now - timedelta(seconds=2400)).isoformat(),
                    "last_served_at": (now - timedelta(seconds=2395)).isoformat(),
                    "resets_at": (now + timedelta(hours=2)).isoformat(),
                }), encoding="utf-8")
                self.assertAlmostEqual(self.guard._quota_ratio(), 0.52)

                # v1 schema: crossing resets_at resets rolling usage to 0.0.
                p.write_text(json.dumps({
                    "schema_version": "stock-native-quota-v1",
                    "rolling_5h_ratio": 0.90,
                    "exported_at": now.isoformat(),
                    "source_read_at": (now - timedelta(seconds=2400)).isoformat(),
                    "last_served_at": (now - timedelta(seconds=2395)).isoformat(),
                    "resets_at": (now - timedelta(seconds=60)).isoformat(),
                }), encoding="utf-8")
                self.assertEqual(self.guard._quota_ratio(), 0.0)
