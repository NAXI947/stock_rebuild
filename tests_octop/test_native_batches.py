"""Exercise concurrent READY analysis in the installed OCTOP/LangChain runtime, without network."""
import asyncio
from datetime import datetime, timedelta, timezone
import json
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from langchain.agents import create_agent
from langchain.agents.middleware import ModelRequest
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.tools import StructuredTool
from langchain_openai import ChatOpenAI

from deploy import octop_native_guard as guard

STATUS = f"{guard.SERVER}_stock_hermes_status"
PROMPT = "执行北京时间 13:05 板块轮动与ETF穿透本轮任务。"
USAGE = dict(input_tokens=10, output_tokens=5, total_tokens=15)


def ready(count):
    sectors = [dict(sector_id=f"s{i}", etf_options={"products": [dict(etf=f"e{i}")]})
               for i in range(count)]
    return dict(slot="13:05", run_id="run", state="READY",
                expires_at=(datetime.now(timezone.utc) + timedelta(seconds=540)).isoformat(),
                analysis=dict(sectors=sectors, buy_priority_contract="eligible-entries-v1",
                              research_sector_ids=["s0", "s3", "s4"]))


class BatchingTests(IsolatedAsyncioTestCase):
    def setUp(self):
        self.model = ChatOpenAI(model=guard.COMMANDCODE_FLASH, api_key="test-only", base_url="http://localhost")
        self.guard = guard.StockNativeRoundsMiddleware()
        self.parts = []
        self.ranking_calls = 0
        self.response = ready(15)
        self.submissions = []

    def request(self):
        last = ToolMessage(content=json.dumps(self.response), name=STATUS, tool_call_id="status")
        messages = [HumanMessage(content=PROMPT), last]
        return ModelRequest(model=self.model, system_message=SystemMessage(content="scope"),
                            messages=messages, state={"messages": messages},
                            tools=[dict(type="function", function=dict(name=guard.SUBMIT_TOOL, parameters={}))])

    async def draft(self, model, messages, label):
        if label == "rank":
            self.ranking_calls += 1
            self.assertEqual(len(self.parts), 3)
            return [p[0] for p in reversed(self.parts)], USAGE
        info = json.loads(messages[-1].content)
        ids = [s["sector_id"] for s in info["analysis"]["sectors"]]
        self.assertEqual(set(info["analysis"]["research_sector_ids"]), {"s0", "s3", "s4"} & set(ids))
        self.parts.append(ids)
        await asyncio.sleep(0)
        self.assertEqual(len(self.parts), 3)
        rows = [dict(sector_id=sid, phase="NEW", evidence_refs=["ref"], etf_choices=[]) for sid in ids]
        rows[0].update(etf_choices=["e" + ids[0][1:]], buy_priority=1)
        return dict(run_id="run", decisions=json.dumps(rows)), USAGE

    async def test_native_graph_submits_once_after_global_rank(self):
        from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel

        class Model(FakeMessagesListChatModel):
            model_name: str = guard.COMMANDCODE_FLASH

            def bind_tools(self, tools, **kwargs):
                return self

        def submit(run_id: str, decisions: str):
            self.submissions.append((run_id, json.loads(decisions)))
            return json.dumps(dict(state="PUBLISHED", report_id="report-test", run_id=run_id, slot="13:05"))

        tools = [StructuredTool.from_function(lambda: json.dumps(self.response), name=STATUS, description="Status"),
                 StructuredTool.from_function(submit, name=guard.SUBMIT_TOOL, description="Submit")]
        model = Model(responses=[AIMessage(content="", tool_calls=[dict(name=STATUS, id="t", args={})]),
                                 AIMessage(content="完成")])
        graph = create_agent(model, tools=tools, middleware=[self.guard], system_prompt="scope")
        with patch.object(guard, "_stream_draft", self.draft):
            output = await graph.ainvoke({"messages": [HumanMessage(content=PROMPT)]})
        self.assertEqual(len(self.submissions), 1)
        rid, rows = self.submissions[0]
        self.assertEqual(rid, "run")
        self.assertEqual([r["sector_id"] for r in rows], [f"s{i}" for i in range(15)])
        self.assertEqual(self.ranking_calls, 1)
        ranks = {r["sector_id"]: r["buy_priority"] for r in rows if r.get("buy_priority")}
        self.assertEqual(ranks, {part[0]: i for i, part in enumerate(reversed(self.parts), 1)})
        self.assertEqual(guard.current_ai_calls(output), 6)
        self.assertEqual(output["messages"][3].usage_metadata["total_tokens"], 60)

    async def test_transient_503_retries_one_batch_then_recovers(self):
        attempts = {0: 0, 1: 0, 2: 0}
        nominated = []
        async def flaky(model, messages, label):
            if label == "rank":
                return list(reversed(nominated)), USAGE
            attempts[label] += 1
            if label == 1 and attempts[label] == 1:
                error = RuntimeError("temporary provider failure")
                error.status_code = 503
                raise error
            ids = [s["sector_id"] for s in json.loads(messages[-1].content)["analysis"]["sectors"]]
            nominated.append(ids[0])
            rows = [dict(sector_id=sid, phase="NEW", evidence_refs=["ref"], etf_choices=["e" + sid[1:]])
                    for sid in ids]
            rows[0]["buy_priority"] = 1
            return dict(run_id="run", decisions=json.dumps(rows)), USAGE
        with patch.object(guard, "_stream_draft", flaky):
            result = await self.guard.awrap_model_call(self.request(), lambda _: self.fail("unexpected model"))
        self.assertEqual(attempts[1], 2)
        self.assertEqual(result.result[0].additional_kwargs["stock_native_model_calls"], 5)
        self.assertEqual(len(result.result[0].tool_calls), 1)

    async def test_transient_503_exhaustion_fills_unknown_and_submits_complete_report(self):
        self.response = ready(12)
        for sector in self.response["analysis"]["sectors"]:
            sector["current"] = [dict(ref=f"current:{sector['sector_id']}")]
        async def flaky(model, messages, label):
            if label == "rank":
                self.fail("unranked fallback batch must not request global ranking")
            if label == 0:
                error = RuntimeError("temporary provider failure")
                error.status_code = 503
                raise error
            ids = [s["sector_id"] for s in json.loads(messages[-1].content)["analysis"]["sectors"]]
            return dict(run_id="run", decisions=json.dumps([
                dict(sector_id=sid, phase="UNKNOWN", evidence_refs=["ref"], etf_choices=[])
                for sid in ids])), USAGE
        with patch.object(guard, "_stream_draft", flaky):
            result = await self.guard.awrap_model_call(self.request(), lambda _: self.fail("unexpected model"))
        rows = json.loads(result.result[0].tool_calls[0]["args"]["decisions"])
        self.assertEqual([row["sector_id"] for row in rows], [f"s{i}" for i in range(12)])
        fallback = [row for row in rows if row["phase"] == "UNKNOWN"]
        self.assertTrue(fallback)
        self.assertTrue(all(row["etf_choices"] == [] and row["evidence_refs"] for row in fallback))
        self.assertEqual(result.result[0].additional_kwargs["stock_native_model_calls"], 4)

    async def test_invalid_ranking_blocks_submission(self):
        async def duplicate(model, messages, label):
            if label == "rank":
                return ["s0", "s0"], USAGE
            return await self.draft(model, messages, label)
        with patch.object(guard, "_stream_draft", duplicate):
            with self.assertRaisesRegex(RuntimeError, "RANK_COVERAGE"):
                await self.guard.awrap_model_call(self.request(), lambda _: self.fail("unexpected model"))

    async def test_partial_response_cancels_and_joins_siblings(self):
        cancelled = []
        async def incomplete(model, messages, label):
            if label == 0:
                await asyncio.sleep(0.01)
                return dict(run_id="run", decisions="[]"), USAGE
            try:
                await asyncio.sleep(30)
            finally:
                cancelled.append(label)
        with patch.object(guard, "_stream_draft", incomplete):
            with self.assertRaisesRegex(RuntimeError, "DRAFT_COVERAGE"):
                await self.guard.awrap_model_call(self.request(), lambda _: self.fail("unexpected model"))
        self.assertEqual(sorted(cancelled), [1, 2])

    async def test_no_cross_batch_priority_requires_no_rank_request(self):
        self.response = ready(12)
        async def unranked(model, messages, label):
            self.assertNotEqual(label, "rank")
            sectors = json.loads(messages[-1].content)["analysis"]["sectors"]
            rows = [dict(sector_id=s["sector_id"], phase="UNKNOWN", evidence_refs=[], etf_choices=[])
                    for s in sectors]
            return dict(run_id="run", decisions=json.dumps(rows)), USAGE
        with patch.object(guard, "_stream_draft", unranked):
            result = await self.guard.awrap_model_call(self.request(), lambda _: self.fail("unexpected model"))
        self.assertEqual(result.result[0].additional_kwargs["stock_native_model_calls"], 2)

    async def test_insufficient_call_budget_rejects_before_dispatch(self):
        request = self.request()
        request.state["messages"][1:1] = [AIMessage(content="wait")] * 57
        with patch.object(guard, "_stream_draft", side_effect=AssertionError("must not start")):
            with self.assertRaisesRegex(RuntimeError, "MODEL_CALL_BUDGET"):
                await self.guard.awrap_model_call(request, lambda _: self.fail("unexpected model"))

    async def test_original_deadline_cancels_all_unfinished_drafts(self):
        stopped = []
        async def slow(model, messages, label):
            try:
                await asyncio.sleep(30)
            finally:
                stopped.append(label)
        with patch.object(guard, "_stream_draft", slow), patch.object(guard, "analysis_timeout", return_value=0.1):
            with self.assertRaisesRegex(TimeoutError, "STOCK_NATIVE_MODEL_TIMEOUT"):
                await self.guard.awrap_model_call(self.request(), lambda _: self.fail("unexpected model"))
        self.assertEqual(sorted(stopped), [0, 1, 2])

    async def test_mismatched_run_id_cannot_submit(self):
        async def wrong_run(model, messages, label):
            return dict(run_id="another", decisions="[]"), USAGE
        with patch.object(guard, "_stream_draft", wrong_run):
            with self.assertRaisesRegex(RuntimeError, "DRAFT_RUN_MISMATCH"):
                await self.guard.awrap_model_call(self.request(), lambda _: self.fail("unexpected model"))

    async def test_small_round_and_unrelated_model_stay_on_normal_path(self):
        async def ordinary(request):
            return "normal"
        self.response = ready(9)
        self.assertEqual(await self.guard.awrap_model_call(self.request(), ordinary), "normal")
        self.response = ready(15)
        other = self.request().override(model=self.model.model_copy(update={"model_name": "other"}))
        self.assertEqual(await self.guard.awrap_model_call(other, ordinary), "normal")

    async def test_never_stuck_batches_without_reasoning_effort(self):
        seen_effort = []
        async def capture(model, messages, label):
            if label == "rank":
                return list(reversed(self.parts)), USAGE
            seen_effort.append(getattr(model, "kwargs", {}).get("reasoning_effort"))
            ids = [s["sector_id"] for s in json.loads(messages[-1].content)["analysis"]["sectors"]]
            self.parts.append(ids[0])
            rows = [dict(sector_id=sid, phase="NEW", evidence_refs=["ref"], etf_choices=[]) for sid in ids]
            rows[0].update(etf_choices=["e" + ids[0][1:]], buy_priority=1)
            return dict(run_id="run", decisions=json.dumps(rows)), USAGE
        req = self.request().override(model=self.model.model_copy(update={"model_name": guard.NEVER_STUCK_ROUTE}))
        with patch.object(guard, "_stream_draft", capture):
            result = await self.guard.awrap_model_call(req, lambda _: self.fail("unexpected model"))
        self.assertEqual(result.result[0].response_metadata["model_name"], guard.NEVER_STUCK_ROUTE)
        self.assertTrue(all(val is None for val in seen_effort))
        self.assertEqual(len(self.parts), 3)

    async def test_switch_combinations_and_4_5_batches(self):
        import os
        async def ordinary(request):
            return request.model_settings.get("reasoning_effort") if request.model_settings else None
        # off / off
        with patch.dict(os.environ, {"STOCK_NATIVE_BATCH_ENABLED": "0", "STOCK_NATIVE_REASONING_EFFORT_ENABLED": "0"}):
            self.assertIsNone(await self.guard.awrap_model_call(self.request(), ordinary))
        # off / on
        with patch.dict(os.environ, {"STOCK_NATIVE_BATCH_ENABLED": "0", "STOCK_NATIVE_REASONING_EFFORT_ENABLED": "1"}):
            self.assertEqual(await self.guard.awrap_model_call(self.request(), ordinary), "low")
        # 4-batch and 5-batch partitioning for 20 sectors
        groups4 = guard._partition(ready(20)["analysis"], max_groups=4)
        groups5 = guard._partition(ready(20)["analysis"], max_groups=5)
        self.assertEqual(len(groups4), 4)
        self.assertEqual(len(groups5), 5)
        self.assertEqual(sum(len(g) for g in groups5), 20)

    async def test_reasoning_effort_400_downgrades_once_and_generic_400_raises(self):
        calls = []
        async def reject_effort(model, messages, label):
            eff = getattr(model, "kwargs", {}).get("reasoning_effort")
            calls.append((label, eff))
            if eff is not None:
                err = RuntimeError("Unsupported parameter: reasoning_effort is not supported")
                err.status_code = 400
                raise err
            if label == "rank":
                return [p[0] for p in reversed(self.parts)], USAGE
            ids = [s["sector_id"] for s in json.loads(messages[-1].content)["analysis"]["sectors"]]
            self.parts.append(ids)
            rows = [dict(sector_id=sid, phase="NEW", evidence_refs=["ref"], etf_choices=[]) for sid in ids]
            rows[0].update(etf_choices=["e" + ids[0][1:]], buy_priority=1)
            return dict(run_id="run", decisions=json.dumps(rows)), USAGE
        with patch.object(guard, "_stream_draft", reject_effort):
            res = await self.guard.awrap_model_call(self.request(), lambda _: self.fail("unexpected model"))
        self.assertEqual(len(res.result[0].tool_calls), 1)
        self.assertTrue(any(eff is None for _, eff in calls))

        async def generic_400(model, messages, label):
            err = RuntimeError("invalid request payload")
            err.status_code = 400
            raise err
        with patch.object(guard, "_stream_draft", generic_400):
            with self.assertRaisesRegex(RuntimeError, "invalid request payload"):
                await self.guard.awrap_model_call(self.request(), lambda _: self.fail("unexpected model"))

    async def test_exact_budget_boundary_no_double_claim_on_rank(self):
        request = self.request()
        request.state["messages"][1:1] = [AIMessage(content="wait")] * 56
        # 56 prior + 3 batches + 1 rank == 60 must succeed without double claiming the rank slot.
        with patch.object(guard, "_stream_draft", self.draft):
            res = await self.guard.awrap_model_call(request, lambda _: self.fail("unexpected model"))
        self.assertEqual(self.ranking_calls, 1)
        self.assertEqual(res.result[0].additional_kwargs["stock_native_model_calls"], 4)

    async def test_web_ui_unknown_model_falls_back_smoothly(self):
        async def ordinary(request):
            return request.model_settings.get("reasoning_effort") if request.model_settings else "none"
        req = self.request().override(model=self.model.model_copy(update={"model_name": "custom/new-web-model"}))
        self.assertEqual(await self.guard.awrap_model_call(req, ordinary), "none")

    async def test_light_rounds_tool_boundary_completion_and_quota_fuse(self):
        import os
        from types import SimpleNamespace

        p1005 = "执行轮间机会观察 10:05，北京时间10:05。调用 stock_hermes_light_prepare(slot='10:05')。"
        p1450 = "执行轮间退出信号观察 14:50，北京时间14:50。调用 stock_hermes_light_prepare(slot='14:50')。"
        self.assertEqual(guard.expected_slot({"messages": [HumanMessage(content=p1005)]}), "light:10:05")
        self.assertEqual(guard.expected_slot({"messages": [HumanMessage(content=p1450)]}), "light:14:50")
        self.assertEqual(guard.allowed_tools("light:10:05"), guard.LIGHT_TOOLS)
        self.assertIsNone(guard.analysis_timeout({"messages": [HumanMessage(content=p1005)]}, "light:10:05"))

        # Tool filter keeps strictly LIGHT_TOOLS and skips formal skill injection.
        light_prep = f"{guard.SERVER}_stock_hermes_light_prepare"
        light_sub = f"{guard.SERVER}_stock_hermes_light_submit"
        req = ModelRequest(
            model=self.model,
            system_message=SystemMessage(content=guard.SKILL_MARKER),
            messages=[HumanMessage(content=p1005)],
            state={"messages": [HumanMessage(content=p1005)]},
            tools=[
                dict(type="function", function=dict(name=guard.SUBMIT_TOOL, parameters={})),
                dict(type="function", function=dict(name=light_prep, parameters={})),
                dict(type="function", function=dict(name=light_sub, parameters={})),
            ],
        )
        filtered = self.guard._filter(req)
        self.assertEqual({guard.name_of(t) for t in filtered.tools}, {light_prep, light_sub})
        self.assertIn(guard.SKILL_MARKER, filtered.system_message.content)

        # Slot mismatch rejected on prepare; formal submit rejected.
        bad_slot = SimpleNamespace(
            state={"messages": [HumanMessage(content=p1005)]},
            tool_call={"name": light_prep, "args": {"slot": "11:05"}},
        )
        with self.assertRaisesRegex(RuntimeError, "STOCK_NATIVE_SLOT_MISMATCH"):
            self.guard._check_tool(bad_slot)
        bad_tool = SimpleNamespace(
            state={"messages": [HumanMessage(content=p1005)]},
            tool_call={"name": guard.SUBMIT_TOOL, "args": {}},
        )
        with self.assertRaisesRegex(RuntimeError, "STOCK_NATIVE_TOOL_NOT_ALLOWED"):
            self.guard._check_tool(bad_tool)

        # after_agent accepts RECORDED / SKIPPED and rejects uncommitted / FAILED.
        ok_rec = {"messages": [
            HumanMessage(content=p1005),
            ToolMessage(content=json.dumps({"state": "RECORDED", "slot": "10:05", "run_id": "r1"}), name=light_sub, tool_call_id="t1"),
        ]}
        self.assertIsNone(self.guard.after_agent(ok_rec, None))
        ok_skip = {"messages": [
            HumanMessage(content=p1450),
            ToolMessage(content=json.dumps({"state": "SKIPPED", "slot": "14:50", "reason": "NON_TRADING_DAY"}), name=light_prep, tool_call_id="t1"),
        ]}
        self.assertIsNone(self.guard.after_agent(ok_skip, None))
        bad_fail = {"messages": [
            HumanMessage(content=p1005),
            ToolMessage(content=json.dumps({"state": "FAILED", "slot": "10:05", "run_id": "r1"}), name=light_prep, tool_call_id="t1"),
        ]}
        with self.assertRaisesRegex(RuntimeError, "STOCK_NATIVE_LIGHT_FAILED"):
            self.guard.after_agent(bad_fail, None)

        # Quota fuse skips light:10:05 when rolling 5h ratio >= 0.45.
        with patch.dict(os.environ, {"STOCK_NATIVE_QUOTA_RATIO": "0.50"}):
            with self.assertRaisesRegex(RuntimeError, "STOCK_NATIVE_QUOTA_FUSE_SKIP"):
                guard._check_quota_fuse("light:10:05", guard.guard_options())
