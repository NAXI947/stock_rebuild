"""OCTOP middleware scoped to the dedicated stock native-rounds expert.

Mounted as octop.infra.agents.middleware.stock_native_rounds. The deployment
patch attaches it only when config.stock_native_rounds is explicitly true.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from hashlib import sha256
import json
import logging
import os
from pathlib import Path
import re
from langchain.agents.middleware import AgentMiddleware

SERVER = "stock-v4-rounds"
TOOLS = frozenset(f"{SERVER}_stock_hermes_{operation}" for operation in ("prepare", "submit", "status"))
MAINTENANCE_TOOLS = frozenset(f"{SERVER}_stock_etf_maintenance_{op}" for op in ('prepare','status'))
NEWS_TOOLS = frozenset(f"{SERVER}_stock_news_{operation}" for operation in ("prepare", "submit", "status"))
MAX_MODEL_CALLS = 60
MAX_BATCH_ATTEMPTS = 3
TRANSIENT_MODEL_STATUS = frozenset((408, 425, 429, 500, 502, 503, 504))
NEWS_MODEL_CALLS = 8
MODEL_TIMEOUT_SECONDS = 240
ANALYSIS_TIMEOUT_SECONDS = 360
PUBLICATION_RESERVE_SECONDS = 170
COMMANDCODE_FLASH = "commandcode-plan/deepseek/deepseek-v4.1-flash"
SUBMIT_TOOL = f"{SERVER}_stock_hermes_submit"
SLOT_PATTERN = re.compile(r"执行北京时间\s+(09:35|10:35|13:05|14:05|14:30)\s+板块轮动")
MAINTENANCE_PATTERN = re.compile(r"执行ETF资料维护\s+(market|retry|verify|materials|close|review|preopen)\b")
NEWS_PATTERN = re.compile(r"执行热点新闻研判\s+(N[0-5])\b")
# The research rules are the workspace skill edited in OCTOP (expert -> skill list -> a-share-hotspot-scout).
# The stored system prompt carries only this marker; every research model call receives the current file.
SKILL_MARKER = "<<STOCK_NATIVE_RESEARCH_SKILL>>"
WORKSPACE_ROOT = Path("/data/.octop/stock-native-workspace/.octop")
SKILL_PATH = WORKSPACE_ROOT / "skills/a-share-hotspot-scout/SKILL.md"
LAST_GOOD_PATH = WORKSPACE_ROOT / "stock-native-skill.last-good.md"
SKILL_MIN_BYTES, SKILL_MAX_BYTES = 2_000, 64_000
SKILL_REQUIRED = ("stock_hermes_submit", "etf_choices", "evidence_refs")
# Deepagents' skill listing tells the model to read_file, which this expert cannot call.
SKILLS_SECTION = re.compile(r"\n*## Skills System\n.*?check if a skill exists for the task!", re.S)
LOG = logging.getLogger("octop.stock_native")


def _skill_problem(data):
    if not SKILL_MIN_BYTES <= len(data) <= SKILL_MAX_BYTES:
        return "SIZE"
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return "ENCODING"
    if SKILL_MARKER in text or any(term not in text for term in SKILL_REQUIRED):
        return "CONTENT"
    return None


def research_skill():
    """Current workspace skill, else the last copy that passed the checks. Returns (text, source, sha256)."""
    reason = "MISSING"
    try:
        data = SKILL_PATH.read_bytes()
        reason = _skill_problem(data)
    except OSError:
        data = None
    if data is not None and reason is None:
        digest = sha256(data).hexdigest()
        try:
            saved = LAST_GOOD_PATH.read_bytes() if LAST_GOOD_PATH.exists() else None
            if saved != data:
                temporary = LAST_GOOD_PATH.with_name(LAST_GOOD_PATH.name + f".{os.getpid()}.tmp")
                temporary.write_bytes(data)
                os.replace(temporary, LAST_GOOD_PATH)
        except OSError as exc:
            LOG.warning("STOCK_NATIVE_SKILL_LAST_GOOD_NOT_SAVED %s", type(exc).__name__)
        return data.decode("utf-8"), "workspace", digest
    try:
        saved = LAST_GOOD_PATH.read_bytes()
    except OSError:
        saved = None
    if saved is not None and _skill_problem(saved) is None:
        LOG.warning("STOCK_NATIVE_SKILL_FALLBACK reason=%s source=last_good", reason)
        return saved.decode("utf-8"), "last_good:" + reason, sha256(saved).hexdigest()
    raise RuntimeError("STOCK_NATIVE_SKILL_UNAVAILABLE")


def _with_research_skill(request, slot):
    """Inject the workspace skill in place of the marker and drop the unusable skill listing."""
    message = getattr(request, "system_message", None)
    content = getattr(message, "content", None)
    blocks = content if isinstance(content, list) else [content]
    texts = [block if isinstance(block, str) else block.get("text") if isinstance(block, dict) else None
             for block in blocks]
    if not any(isinstance(text, str) and SKILL_MARKER in text for text in texts):
        return request
    skill, source, digest = research_skill()
    if not current_ai_calls(request.state):
        LOG.info("STOCK_NATIVE_SKILL slot=%s sha256=%s bytes=%d source=%s",
                 slot, digest, len(skill.encode("utf-8")), source)

    def rewrite(text):
        return SKILLS_SECTION.sub("", text.replace(SKILL_MARKER, skill, 1)) if isinstance(text, str) else text
    if isinstance(content, list):
        content = [rewrite(block) if isinstance(block, str)
                   else {**block, "text": rewrite(block["text"])} if isinstance(block, dict) and "text" in block
                   else block for block in content]
        joined = "".join(b if isinstance(b, str) else str(b.get("text", "")) if isinstance(b, dict) else "" for b in content)
    else:
        content = joined = rewrite(content)
    if SKILL_MARKER in joined:
        raise RuntimeError("STOCK_NATIVE_SKILL_NOT_INJECTED")
    return request.override(system_message=type(message)(content=content))


def current_ai_calls(state):
    count = 0
    for message in current_messages(state):
        if kind_of(message) in ("ai", "assistant"):
            extra = message.get("additional_kwargs") if isinstance(message, dict) else message.additional_kwargs
            calls = (extra or {}).get("stock_native_model_calls", 1)
            count += calls if type(calls) is int and 1 <= calls <= 4 else 1
    return count


def native_filesystem_middleware():
    """Keep complete MCP evidence in context; expose no filesystem tools."""
    from deepagents.backends.filesystem import FilesystemBackend
    from deepagents.middleware.filesystem import FilesystemMiddleware
    return FilesystemMiddleware(
        backend=FilesystemBackend(root_dir="/data/.octop/stock-native-workspace", virtual_mode=True),
        # Deepagents requires read_file in this middleware; the native guard
        # removes it from model tools and rejects direct invocation.
        tools=["read_file"], tool_token_limit_before_evict=None, human_message_token_limit_before_evict=None)


def name_of(value):
    if isinstance(value, dict):
        return str((value.get("function") or {}).get("name") or value.get("name") or "")
    return str(getattr(value, "name", "") or "")


def kind_of(message):
    if isinstance(message, dict):
        return message.get("type") or message.get("role")
    return getattr(message, "type", None)


def current_messages(state):
    messages = list(state.get("messages") or [])
    start = next((i + 1 for i in range(len(messages) - 1, -1, -1)
                  if kind_of(messages[i]) in ("human", "user")), len(messages))
    return messages[start:]


def expected_slot(state):
    for message in reversed(list(state.get("messages") or [])):
        if kind_of(message) in ("human", "user"):
            content = message.get("content") if isinstance(message, dict) else message.content
            match = SLOT_PATTERN.search(content) if isinstance(content, str) else None
            if match:
                return match.group(1)
            maintenance = MAINTENANCE_PATTERN.search(content) if isinstance(content,str) else None
            if maintenance:
                return 'maintenance:' + maintenance.group(1)
            news = NEWS_PATTERN.search(content) if isinstance(content, str) else None
            if news:
                return 'news:' + news.group(1)
            break
    raise RuntimeError("STOCK_NATIVE_SLOT_INSTRUCTION_MISSING")


def receipts(content, depth=0, *, include_progress=False):
    """Unwrap MCP's text/content envelope; never parse prose as a receipt."""
    if depth > 8:
        return []
    if isinstance(content, str):
        try:
            content = json.loads(content)
        except (ValueError, TypeError):
            return []
    if isinstance(content, list):
        return [item for part in content for item in receipts(part, depth + 1, include_progress=include_progress)]
    if not isinstance(content, dict):
        return []
    is_error = content.get("isError") is True
    if include_progress and not is_error and content.get("state") in (
            "QUEUED", "PREPARING", "READY", "SUBMITTED", "PUBLISHING", "PAUSED"):
        return [content]
    if content.get("state") in ("PUBLISHED", "SKIPPED", "FAILED", "SUCCEEDED", "PARTIAL", "CANCELLED"):
        return [content] if not is_error or content["state"] == "FAILED" else []
    for key in ("content", "text", "result", "structuredContent"):
        if key in content:
            found = receipts(content[key], depth + 1, include_progress=include_progress)
            if found:
                return [item for item in found if item["state"] == "FAILED"] if is_error else found
    return []


def analysis_timeout(state, slot, *, now=None):
    """Return the remaining READY budget, or None outside the analysis phase."""
    if slot.startswith(("maintenance:", "news:")):
        return None
    for message in reversed(current_messages(state)):
        if kind_of(message) != "tool" or name_of(message) not in TOOLS:
            continue
        content = message.get("content") if isinstance(message, dict) else message.content
        observed = receipts(content, include_progress=True)
        if not observed:  # A recoverable tool error keeps the original READY deadline.
            continue
        latest = observed[-1]
        if latest.get("state") != "READY" or latest.get("slot") != slot or not latest.get("run_id"):
            break
        try:
            deadline = datetime.fromisoformat(latest["expires_at"])
            remaining = (deadline - (now or datetime.now(timezone.utc))).total_seconds()
        except (KeyError, TypeError, ValueError):
            break
        timeout = min(ANALYSIS_TIMEOUT_SECONDS, remaining - PUBLICATION_RESERVE_SECONDS)
        LOG.info("STOCK_NATIVE_ANALYSIS_BUDGET slot=%s remaining=%.1f timeout=%.1f reserve=%d",
                 slot, remaining, max(0, timeout), PUBLICATION_RESERVE_SECONDS)
        if timeout <= 0:
            raise RuntimeError("STOCK_NATIVE_ANALYSIS_BUDGET_EXHAUSTED")
        return timeout
    return None


def _batch_input(request, slot):
    """Only split a fresh READY receipt. Corrective calls retain the complete history."""
    messages = getattr(request, "messages", None)
    if not messages or kind_of(messages[-1]) != "tool" or name_of(messages[-1]) not in (
            f"{SERVER}_stock_hermes_prepare", f"{SERVER}_stock_hermes_status"):
        return None
    if not any(name_of(tool) == SUBMIT_TOOL for tool in request.tools):
        return None
    observed = receipts(messages[-1].content, include_progress=True)
    if not observed:
        return None
    ready = observed[-1]
    analysis = ready.get("analysis") or {}
    sectors = analysis.get("sectors") or []
    if (ready.get("state") == "READY" and ready.get("slot") == slot and ready.get("run_id")
            and analysis.get("buy_priority_contract") == "eligible-entries-v1" and len(sectors) >= 10):
        return ready
    return None


def _partition(analysis):
    """Balance payload and explanation work while keeping the original order within each batch."""
    sectors = analysis["sectors"]
    research = set(analysis.get("research_sector_ids", []))
    sizes = [len(json.dumps(s, ensure_ascii=False)) + (3500 if s["sector_id"] in research else 0)
             for s in sectors]
    groups = [[] for _ in range(2 if len(sectors) <= 14 else 3)]
    for i in sorted(range(len(sectors)), key=sizes.__getitem__, reverse=True):
        min(groups, key=lambda group: sum(sizes[j] for j in group)).append(i)
    return [[sectors[i] for i in sorted(group)] for group in groups]


async def _stream_draft(model, messages, label):
    """Collect private argument fragments, never execute tools or stream drafts to the cron session."""
    started = asyncio.get_running_loop().time()
    arguments, names, content = [], [], []
    usage, finish = None, None
    async for chunk in model.astream(messages, config={"callbacks": []}):
        usage = chunk.usage_metadata or usage
        finish = chunk.response_metadata.get("finish_reason") or finish
        if isinstance(chunk.content, str):
            content.append(chunk.content)
        for item in chunk.tool_call_chunks:
            if item.get("index") not in (0, None):
                raise RuntimeError("STOCK_NATIVE_MULTIPLE_DRAFT_CALLS")
            names.append(item.get("name") or "")
            arguments.append(item.get("args") or "")
    LOG.info("STOCK_NATIVE_DRAFT part=%s seconds=%.1f finish=%s output_tokens=%s",
             label, asyncio.get_running_loop().time() - started, finish, (usage or {}).get("output_tokens"))
    if finish not in ("tool_calls", "stop"):
        raise RuntimeError("STOCK_NATIVE_INCOMPLETE_DRAFT")
    if label == "rank":
        return json.loads("".join(content))["order"], usage
    if "".join(names) != SUBMIT_TOOL:
        raise RuntimeError("STOCK_NATIVE_DRAFT_TOOL_MISSING")
    return json.loads("".join(arguments)), usage


def _transient_model_error(exc):
    """Retry only provider/network failures that may clear on a new request."""
    seen = set()
    current = exc
    for _ in range(6):
        if current is None or id(current) in seen:
            break
        seen.add(id(current))
        response = getattr(current, "response", None)
        status = getattr(current, "status_code", None) or getattr(response, "status_code", None)
        if status in TRANSIENT_MODEL_STATUS:
            return True
        if type(current).__name__ in {
                "APIConnectionError", "ConnectError", "ReadTimeout", "WriteTimeout",
                "RemoteProtocolError", "ConnectionResetError", "TimeoutError"}:
            return True
        current = current.__cause__ or current.__context__
    return False


def _unknown_batch_rows(group):
    """Preserve complete report coverage without inventing a direction or ETF choice."""
    rows = []
    for sector in group:
        current = sector.get("current") or []
        if isinstance(current, dict):
            current = [current]
        refs = [row["ref"] for row in current if isinstance(row, dict) and isinstance(row.get("ref"), str)]
        rows.append(dict(sector_id=sector["sector_id"], phase="UNKNOWN" if refs else "NOT_COVERED",
                         evidence_refs=refs, etf_choices=[]))
    return rows


async def _retry_sector_draft(request, ready, group, index, claim_model_call):
    usage = None
    for attempt in range(1, MAX_BATCH_ATTEMPTS + 1):
        if not claim_model_call():
            LOG.warning("STOCK_NATIVE_BATCH_FALLBACK slot=%s part=%s reason=CALL_BUDGET", ready["slot"], index)
            return _unknown_batch_rows(group), usage, attempt - 1
        try:
            rows, stats = await _sector_draft(request, ready, group, index)
            usage = stats
            if attempt > 1:
                LOG.info("STOCK_NATIVE_BATCH_RECOVERED slot=%s part=%s attempts=%d", ready["slot"], index, attempt)
            return rows, usage, attempt
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if not _transient_model_error(exc):
                raise
            if attempt < MAX_BATCH_ATTEMPTS:
                delay = min(2 ** (attempt - 1), 4)
                LOG.warning("STOCK_NATIVE_BATCH_RETRY slot=%s part=%s attempt=%d status=%s delay=%d",
                            ready["slot"], index, attempt,
                            getattr(exc, "status_code", type(exc).__name__), delay)
                await asyncio.sleep(delay)
                continue
            LOG.warning("STOCK_NATIVE_BATCH_FALLBACK slot=%s part=%s reason=TRANSIENT_EXHAUSTED attempts=%d status=%s",
                        ready["slot"], index, attempt,
                        getattr(exc, "status_code", type(exc).__name__))
            return _unknown_batch_rows(group), usage, attempt
    raise RuntimeError("STOCK_NATIVE_BATCH_ATTEMPT_EXHAUSTED")


async def _sector_draft(request, ready, group, index):
    from langchain_core.messages import ToolMessage
    ids = [s["sector_id"] for s in group]
    analysis = ready["analysis"]
    part = {**ready, "analysis": {**analysis, "sectors": group, "research_sector_ids": [
        sid for sid in analysis.get("research_sector_ids", []) if sid in ids]},
        "instructions": ready.get("instructions", "") + " 本批仅提交以下板块，全部覆盖，每个恰好一次。"
                        "买入顺位按本批判断，后续全轮复核。" + json.dumps(ids)}
    last = request.messages[-1]
    tool = ToolMessage(content=json.dumps(part, ensure_ascii=False, separators=(",", ":")),
                       name=last.name, tool_call_id=last.tool_call_id)
    model = request.model.bind_tools([t for t in request.tools if name_of(t) == SUBMIT_TOOL],
                                     **request.model_settings)
    args, usage = await _stream_draft(model, [request.system_message, *request.messages[:-1], tool], index)
    if args.get("run_id") != ready["run_id"]:
        raise RuntimeError("STOCK_NATIVE_DRAFT_RUN_MISMATCH")
    rows = json.loads(args["decisions"])
    if not isinstance(rows, list) or sorted(r["sector_id"] for r in rows) != sorted(ids):
        raise RuntimeError("STOCK_NATIVE_DRAFT_COVERAGE_MISMATCH")
    return rows, usage


async def _rank_drafts(request, analysis, candidates):
    """Reconcile only nominated priorities. The model cannot change decisions at this step."""
    from langchain_core.messages import HumanMessage, SystemMessage
    candidates_by_id = {d["sector_id"]: d for d in candidates}
    rows = []
    for s in analysis["sectors"]:
        d = candidates_by_id.get(s["sector_id"])
        if not d:
            continue
        rows.append(dict(evidence={k: s.get(k) for k in ("sector_id", "sector_name", "facts", "evidence_grade")},
                         decision={k: v for k, v in d.items() if k != "buy_priority"},
                         selected=[r for r in s.get("etf_options", {}).get("products", [])
                                   if r["etf"] in d["etf_choices"]]))
    rules = request.system_message.text.split("## ETF 选择与买入顺位")[-1]
    prompt = ("按技能做全轮优先级比较，输入为冻结数据。只比较候选，禁止修改判断、选基或增减候选。"
              "简要比较后仅返回 JSON 对象，唯一键 order，值为按最优先到最末位的所有候选 sector_id，"
              "每个恰好一次。" + json.dumps(dict(market=analysis.get("market_facts"), candidates=rows),
                                          ensure_ascii=False, separators=(",", ":")))
    ranker = request.model.bind(**{**request.model_settings, "response_format": {"type": "json_object"}})
    order, usage = await _stream_draft(ranker, [SystemMessage(content=rules), HumanMessage(content=prompt)], "rank")
    if not isinstance(order, list) or sorted(order) != sorted(candidates_by_id):
        raise RuntimeError("STOCK_NATIVE_RANK_COVERAGE_MISMATCH")
    for rank, sid in enumerate(order, 1):
        candidates_by_id[sid]["buy_priority"] = rank
    return usage


async def _retry_rank_drafts(request, analysis, candidates, claim_model_call):
    for attempt in range(1, MAX_BATCH_ATTEMPTS + 1):
        if not claim_model_call(ranking=True):
            return None, attempt - 1, False
        try:
            usage = await _rank_drafts(request, analysis, candidates)
            return usage, attempt, True
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if not _transient_model_error(exc):
                raise
            if attempt < MAX_BATCH_ATTEMPTS:
                delay = min(2 ** (attempt - 1), 4)
                LOG.warning("STOCK_NATIVE_RANK_RETRY attempt=%d status=%s delay=%d",
                            attempt,
                            getattr(exc, "status_code", type(exc).__name__), delay)
                await asyncio.sleep(delay)
                continue
            LOG.warning("STOCK_NATIVE_RANK_FALLBACK reason=TRANSIENT_EXHAUSTED attempts=%d status=%s",
                        attempt, getattr(exc, "status_code", type(exc).__name__))
            return None, attempt, False
    return None, 0, False


async def _batched_response(request, ready):
    from contextvars import Context
    from uuid import uuid4
    from langchain.agents.middleware import ModelResponse
    from langchain_core.messages import AIMessage
    from langchain_core.messages.ai import add_usage

    analysis = ready["analysis"]
    groups = _partition(analysis)
    ids = [s["sector_id"] for s in analysis["sectors"]]
    if len(ids) != len(set(ids)):
        raise RuntimeError("STOCK_NATIVE_DUPLICATE_SECTOR")
    initial_calls = current_ai_calls(request.state)
    if initial_calls + len(groups) + 1 > MAX_MODEL_CALLS:
        raise RuntimeError("STOCK_NATIVE_MODEL_CALL_BUDGET_EXHAUSTED")
    used_calls = [initial_calls]
    def claim_model_call(*, ranking=False):
        limit = MAX_MODEL_CALLS if ranking else MAX_MODEL_CALLS - 1  # keep one slot for global ranking
        if used_calls[0] >= limit:
            return False
        used_calls[0] += 1
        return True
    LOG.info("STOCK_NATIVE_BATCH slot=%s sizes=%s call_budget=%d", ready["slot"], [len(group) for group in groups], MAX_MODEL_CALLS)
    tasks = [asyncio.create_task(_retry_sector_draft(request, ready, group, i, claim_model_call), context=Context())
             for i, group in enumerate(groups)]
    try:
        drafts = await asyncio.gather(*tasks)
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    usage = None
    by_id, nominations = {}, []
    calls = 0
    for rows, stats, attempts in drafts:
        calls += attempts
        if stats:
            usage = add_usage(usage, stats)
        by_id.update((row["sector_id"], row) for row in rows)
        ranked = [row for row in rows if row.get("etf_choices") and "buy_priority" in row]
        if ranked:
            nominations.append(ranked)
    if len(nominations) > 1:
        candidates = [row for group in nominations for row in group]
        if not claim_model_call(ranking=True):
            raise RuntimeError("STOCK_NATIVE_MODEL_CALL_BUDGET_EXHAUSTED")
        rank_task = asyncio.create_task(_retry_rank_drafts(request, analysis, candidates, claim_model_call),
                                        context=Context())
        rank_usage, rank_calls, ranked = await rank_task
        calls += rank_calls
        if rank_usage:
            usage = add_usage(usage, rank_usage)
        if not ranked:
            for candidate in candidates:
                candidate.pop("buy_priority", None)
    rows = [by_id[sid] for sid in ids]
    args = dict(run_id=ready["run_id"], decisions=json.dumps(rows, ensure_ascii=False, separators=(",", ":")))
    LOG.info("STOCK_NATIVE_MERGED slot=%s sectors=%d calls=%d", ready["slot"], len(rows), calls)
    return ModelResponse(result=[AIMessage(content="", usage_metadata=usage,
        additional_kwargs={"stock_native_model_calls": calls},
        response_metadata={"model_name": COMMANDCODE_FLASH, "finish_reason": "tool_calls"},
        tool_calls=[dict(type="tool_call", id="call_" + uuid4().hex, name=SUBMIT_TOOL, args=args)])])


def etf_format_feedback(request):
    call = request.tool_call
    if call.get("name") != f"{SERVER}_stock_hermes_submit":
        return None
    messages = current_messages(request.state)
    # Retain per-sector fallback if there is too little budget for a correction.
    if current_ai_calls(request.state) >= MAX_MODEL_CALLS - 1:
        return None
    args = call.get("args", {})
    try:
        decisions = json.loads(args["decisions"])
    except (KeyError, TypeError, ValueError):
        return None
    def ready(value):
        if isinstance(value, str):
            try:
                value = json.loads(value)
            except ValueError:
                return False
        if isinstance(value, list):
            return any(ready(item) for item in value)
        if not isinstance(value, dict):
            return False
        if value.get("state") == "READY" and value.get("run_id") == args.get("run_id"):
            return (value.get("analysis") or {}).get("etf_selection_contract") == "explicit-etfs-v1"
        return any(ready(value[k]) for k in ("content","text","result","structuredContent") if k in value)
    if not isinstance(decisions, list) or not any(
            ready(m.get("content") if isinstance(m, dict) else m.content)
            for m in reversed(messages) if kind_of(m) == "tool" and name_of(m) in
            (f"{SERVER}_stock_hermes_prepare", f"{SERVER}_stock_hermes_status")):
        return None
    issues, seen = [], {}
    for item in decisions:
        if not isinstance(item, dict):
            return None
        sid, codes, rank = item.get("sector_id"), item.get("etf_choices"), item.get("buy_priority")
        if (not isinstance(codes, list) or len(codes) > 3
                or any(not isinstance(code, str) for code in codes) or len(set(codes)) != len(codes)):
            issues.append(sid)
        elif codes and "buy_priority" in item:
            # eligible-entries-v1: a priority is optional. When given on a sector that chose ETFs it is a
            # run-unique positive integer; sectors without one join the tail of the buy order.
            if type(rank) is not int or rank < 1:
                issues.append(sid)
            elif rank in seen:
                issues.extend((seen[rank], sid))
            else:
                seen[rank] = sid
    if issues:
        from langchain_core.messages import ToolMessage
        return ToolMessage(content=json.dumps(dict(error="ETF_FIELDS_INVALID", sectors=issues,
            expected='etf_choices 为至多3个不重复代码的数组，未选填 []；buy_priority 可省略，填写时须为全轮唯一正整数。修正并重交完整数组。'),
            ensure_ascii=False), tool_call_id=call["id"], name=call["name"], status="error")
    return None


def allowed_tools(slot):
    if slot.startswith('news:'):
        return NEWS_TOOLS
    return MAINTENANCE_TOOLS if slot.startswith('maintenance:') else TOOLS


def news_completed(observed, window):
    """A news window completes only with its own PUBLISHED or a server SKIPPED receipt."""
    last = observed[-1]
    if last.get("window") == window and last.get("state") == "FAILED":
        raise RuntimeError("STOCK_NATIVE_NEWS_FAILED")
    if not (last.get("window") == window and (
            (last.get("state") == "PUBLISHED" and isinstance(last.get("window_id"), str) and last["window_id"])
            or (last.get("state") == "SKIPPED" and last.get("reason") in ("NON_TRADING_DAY", "OUTSIDE_NEWS_WINDOW")))):
        raise RuntimeError("STOCK_NATIVE_NEWS_NOT_COMMITTED")


class StockNativeRoundsMiddleware(AgentMiddleware):
    """Hard tool boundary, verified completion and per-round model-call limits."""

    def _filter(self, request):
        slot = expected_slot(request.state)
        maintenance = slot.startswith('maintenance:')
        limit = NEWS_MODEL_CALLS if slot.startswith('news:') else 24 if maintenance else MAX_MODEL_CALLS
        if current_ai_calls(request.state) >= limit:
            raise RuntimeError("STOCK_NATIVE_MODEL_CALL_BUDGET_EXHAUSTED")
        allowed = allowed_tools(slot)
        request = request.override(tools=[tool for tool in request.tools or [] if name_of(tool) in allowed])
        if not slot.startswith(('maintenance:', 'news:')):
            request = _with_research_skill(request, slot)
        return request

    def wrap_model_call(self, request, handler):
        return handler(self._filter(request))

    async def awrap_model_call(self, request, handler):
        filtered = self._filter(request)
        slot = expected_slot(request.state)
        budget = analysis_timeout(request.state, slot)
        timeout = MODEL_TIMEOUT_SECONDS if budget is None else budget
        model = getattr(filtered, "model", None)
        ready = None
        if budget is not None and getattr(model, "model_name", None) == COMMANDCODE_FLASH:
            # Bind per request. The cached model also serves news and maintenance.
            settings = dict(filtered.model_settings or {})
            settings.setdefault("reasoning_effort", "low")
            filtered = filtered.override(model_settings=settings)
            ready = _batch_input(filtered, slot)
            LOG.info("STOCK_NATIVE_ANALYSIS_EFFORT slot=%s effort=%s", slot, settings["reasoning_effort"])
        try:
            work = _batched_response(filtered, ready) if ready else handler(filtered)
            return await asyncio.wait_for(work, timeout=timeout)
        except TimeoutError as exc:
            LOG.warning("STOCK_NATIVE_MODEL_TIMEOUT slot=%s budget=%.1f", slot, timeout)
            raise TimeoutError(f"STOCK_NATIVE_MODEL_TIMEOUT slot={slot} budget={timeout:.1f}s") from exc

    @staticmethod
    def _check_tool(request):
        slot = expected_slot(request.state)
        maintenance = slot.startswith('maintenance:')
        allowed = allowed_tools(slot)
        if request.tool_call.get("name") not in allowed:
            raise RuntimeError("STOCK_NATIVE_TOOL_NOT_ALLOWED")
        if slot.startswith('news:'):
            if (request.tool_call["name"].endswith("_prepare")
                    and request.tool_call.get("args", {}).get("window") != slot.split(':', 1)[1]):
                raise RuntimeError("STOCK_NATIVE_SLOT_MISMATCH")
            return
        if (request.tool_call["name"].endswith("_prepare")
                and request.tool_call.get("args", {}).get('mode' if maintenance else 'slot') != (slot.split(':',1)[1] if maintenance else slot)):
            raise RuntimeError("STOCK_NATIVE_SLOT_MISMATCH")

    def wrap_tool_call(self, request, handler):
        self._check_tool(request)
        return etf_format_feedback(request) or handler(request)

    async def awrap_tool_call(self, request, handler):
        self._check_tool(request)
        return etf_format_feedback(request) or await handler(request)

    def after_agent(self, state, runtime):
        slot = expected_slot(state)
        maintenance = slot.startswith('maintenance:')
        allowed = allowed_tools(slot)
        observed = []
        for message in current_messages(state):
            if kind_of(message) != "tool" or name_of(message) not in allowed:
                continue
            content = message.get("content") if isinstance(message, dict) else message.content
            observed.extend(receipts(content))
        if not observed:
            raise RuntimeError("STOCK_NATIVE_ROUND_NOT_COMMITTED")
        last = observed[-1]
        if slot.startswith('news:'):
            news_completed(observed, slot.split(':', 1)[1])
            return None
        if maintenance:
            expected=slot.split(':',1)[1]
            if last.get('mode') == expected and last.get('run_id') and last.get('state') in ('FAILED','CANCELLED'):
                failed = next((item.get('message') for item in (last.get('result') or {}).get('items', [])
                               if item.get('status') == 'FAILED'), None)
                reason = failed or last.get('error')
                if isinstance(reason,str) and re.fullmatch(r'[a-zA-Z][a-zA-Z0-9_]{0,63}',reason):
                    raise RuntimeError(f"STOCK_NATIVE_MAINTENANCE_{last['state']}:{reason}")
                raise RuntimeError('STOCK_NATIVE_MAINTENANCE_NOT_COMMITTED')
            if last.get('mode') != expected or last.get('state') not in ('SUCCEEDED','PARTIAL','SKIPPED'):
                raise RuntimeError('STOCK_NATIVE_MAINTENANCE_NOT_COMMITTED')
            if last['state'] != 'SKIPPED' and not last.get('run_id'):
                raise RuntimeError('STOCK_NATIVE_MAINTENANCE_NOT_COMMITTED')
            return None
        if last.get("slot") == slot and last.get("state") == "FAILED" and last.get("stage") in ("PREPARE", "ANALYZE", "PUBLISH"):
            raise RuntimeError(f"STOCK_NATIVE_{last['stage']}_FAILED")
        valid = (last.get("slot") == slot and (
            (last.get("state") == "PUBLISHED" and isinstance(last.get("report_id"), str) and last["report_id"])
            or (last.get("state") == "SKIPPED" and last.get("reason") in ("NON_TRADING_DAY", "OUTSIDE_ROUND_WINDOW"))))
        if not valid:
            raise RuntimeError("STOCK_NATIVE_ROUND_NOT_COMMITTED")
        return None

    async def aafter_agent(self, state, runtime):
        return self.after_agent(state, runtime)
