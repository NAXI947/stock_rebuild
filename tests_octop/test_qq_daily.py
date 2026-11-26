"""Real ModelRequest verification of ephemeral, channel-specific presentation."""
import asyncio
from threading import get_ident
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, Mock, patch

from langchain.agents.middleware import ModelRequest
from langchain_core.messages import HumanMessage, SystemMessage
from deploy import octop_qq_daily as daily


class DailyFormattingTests(unittest.TestCase):
    def test_reconciliation_uses_fresh_position_even_after_an_incorrect_reply(self):
        from langchain_core.messages import AIMessage
        messages = [AIMessage(content="已清仓"), HumanMessage(content="今天 10:35 减仓后持有多少份？")]
        request = self.request.override(messages=messages)
        receipt = dict(trade_date="2025-01-02", slot="10:35", qq_text="", orders=[],
                       round_execution=dict(new_orders=0, fills_for_new_orders=0),
                       reduced_positions=[dict(etf="510000.SH", position_shares_at_report=300,
                           reduction_fills=[dict(at="2025-01-02T09:40:00+08:00", source_slot="09:35",
                               quantity=300, price="1.2", amount="360.00", position_shares_after_fill=300)])])
        with daily.qq_daily_scope("my-stock", "qq", "example"), patch.object(daily, "ledger_allowed", return_value=True), \
                patch.object(daily, "DAILY_TEMPLATE", self.path), patch.object(daily, "stock_qq_ledger") as tool:
            tool.invoke.return_value = receipt
            handler = Mock(side_effect=AssertionError("receipt already answers the question"))
            reply = self.middleware.wrap_model_call(request, handler)
            self.assertIn("成交后持有 300 份", reply.content)
            self.assertIn("10:35 报告时持有 300 份", reply.content)
            self.assertIn("本轮新增订单 0 笔", reply.content)
        self.assertIsNone(daily.reduction_reply(request))

    def test_timed_ledger_question_reads_once_per_private_turn(self):
        question = self.request.override(messages=[HumanMessage(content="10：37 成交了什么？")])
        with patch.object(daily, "ledger_allowed", return_value=True), daily.qq_daily_scope("my-stock","qq","test"):
            with patch.object(daily, "stock_qq_ledger") as tool:
                tool.invoke.return_value = {"state":"PUBLISHED","report_id":"fixture-report"}
                for _ in range(2):
                    response = self.middleware._format_request(question)
                    self.assertIn("fixture-report", response.system_message.content)
                    self.assertEqual(response.tools, [tool])
                tool.invoke.assert_called_once()
                self.assertEqual(tool.invoke.call_args.args[0]["clock"], "10:37")

    def test_ambiguous_dates_and_external_accounts_leave_lookup_to_the_model(self):
        for question in ("上周10:37成交了什么", "妙想10:37成交了什么", "比较10:35和14:05成交"):
            self.assertIsNone(daily.explicit_round([HumanMessage(content=question)],"2020-01-02"))

    def setUp(self):
        self.middleware = daily.StockQQDailyMiddleware()
        self.request = ModelRequest(model=Mock(), messages=[HumanMessage(content="分析银行")], tools=[Mock()],
                                    system_message=SystemMessage(content="原研判规则", id="system-original"),
                                    model_settings={"temperature": 0.2})
        self.stream = MagicMock()
        self.stream.__enter__.return_value.read.return_value = "【答复】\n{answer}\n【依据】\n{evidence}"
        self.path = SimpleNamespace(open=Mock(return_value=self.stream))

    def test_qq_changes_only_ephemeral_system_presentation(self):
        with patch.object(daily, "DAILY_TEMPLATE", self.path), daily.qq_daily_scope("my-stock", "qq/channel"):
            result = self.middleware._format_request(self.request)
        self.assertIsNot(result, self.request)
        self.assertTrue(result.system_message.content.startswith("原研判规则\n"))
        self.assertIn("不得改研究结论，不补事实", result.system_message.content)
        self.assertIn("【答复】", result.system_message.content)
        self.assertEqual(result.system_message.id, "system-original")
        self.assertEqual(self.request.system_message.content, "原研判规则")
        for name in ("model", "messages", "tools", "state", "runtime", "model_settings", "tool_choice", "response_format"):
            self.assertIs(getattr(result, name), getattr(self.request, name))

    def test_other_channels_and_native_experts_do_not_read_template(self):
        with patch.object(daily, "DAILY_TEMPLATE", self.path):
            for agent, source in (("my-stock", "dashboard/session"), ("my-stock", "wechat/channel"),
                                  ("6T6VMW", "qq/channel"), ("ATAPBR", "dashboard")):
                with daily.qq_daily_scope(agent, source):
                    self.assertIs(self.middleware._format_request(self.request), self.request)
        self.path.open.assert_not_called()

    def test_scope_resets_after_error_and_template_refreshes_each_turn(self):
        with patch.object(daily, "DAILY_TEMPLATE", self.path):
            with self.assertRaisesRegex(RuntimeError, "test"), daily.qq_daily_scope("my-stock", "qq/channel"):
                self.assertIsNot(self.middleware._format_request(self.request), self.request)
                raise RuntimeError("test")
            self.assertIs(self.middleware._format_request(self.request), self.request)
            self.stream.__enter__.return_value.read.return_value = "新版模板"
            with daily.qq_daily_scope("my-stock", "qq/channel"):
                self.assertIn("新版模板", self.middleware._format_request(self.request).system_message.content)
        self.assertEqual(self.path.open.call_count, 2)

    def test_missing_or_oversized_template_preserves_research(self):
        with patch.object(daily, "DAILY_TEMPLATE", self.path), daily.qq_daily_scope("my-stock", "qq/channel"):
            for text in ("", "x" * 8193):
                self.stream.__enter__.return_value.read.return_value = text
                with self.assertLogs(daily.__name__, level="WARNING"):
                    self.assertIs(self.middleware._format_request(self.request), self.request)
            self.path.open.side_effect = FileNotFoundError("private path")
            with self.assertLogs(daily.__name__, level="WARNING") as logs:
                self.assertIs(self.middleware._format_request(self.request), self.request)
            self.assertNotIn("private path", str(logs.output))

    def test_concurrent_web_and_qq_turns_have_isolated_context(self):
        async def run(agent, source):
            with daily.qq_daily_scope(agent, source):
                await asyncio.sleep(0)
                return self.middleware._format_request(self.request)
        async def scenario():
            return await asyncio.gather(run("my-stock", "qq/a"), run("my-stock", "dashboard/b"))
        with patch.object(daily, "DAILY_TEMPLATE", self.path):
            qq, web = asyncio.run(scenario())
        self.assertIsNot(qq, self.request)
        self.assertIs(web, self.request)

    def test_async_template_read_uses_worker_thread_and_preserves_scope(self):
        loop_thread = get_ident()
        read_threads = []
        def read_template(_size):
            read_threads.append(get_ident())
            return "版式"
        self.stream.__enter__.return_value.read.side_effect = read_template
        async def passthrough(request):
            return request
        async def scenario():
            with daily.qq_daily_scope("my-stock", "qq/channel"):
                return await self.middleware.awrap_model_call(self.request, passthrough)
        with patch.object(daily, "DAILY_TEMPLATE", self.path):
            result = asyncio.run(scenario())
        self.assertIn("版式", result.system_message.content)
        self.assertEqual(len(read_threads), 1)
        self.assertNotEqual(read_threads[0], loop_thread)

    def test_structured_system_blocks_are_preserved(self):
        original = SystemMessage(content=[{"type": "text", "text": "原规则"}], id="structured")
        request = self.request.override(system_message=original)
        with patch.object(daily, "DAILY_TEMPLATE", self.path), daily.qq_daily_scope("my-stock", "qq/channel"):
            result = self.middleware._format_request(request)
        self.assertEqual(result.system_message.content[0], original.content[0])
        self.assertEqual(len(original.content), 1)
        self.assertEqual(len(result.system_message.content), 2)


if __name__ == "__main__":
    unittest.main()
