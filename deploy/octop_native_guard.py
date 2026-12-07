"""OCTOP middleware scoped to the dedicated stock native-rounds expert.

Mounted as octop.infra.agents.middleware.stock_native_rounds. The deployment
patch attaches it only when config.stock_native_rounds is explicitly true.
"""
from __future__ import annotations

import asyncio
from hashlib import sha256
import json
import logging
import os
from pathlib import Path
import re
from langchain.agents.middleware import AgentMiddleware

SERVER = "stock-v4-rounds"
TOOLS = frozenset(f"{SERVER}_stock_hermes_{operation}" for operation in ("prepare", "submit", "status"))
MAINTENANCE_TOOLS = frozenset(
    [f"{SERVER}_stock_etf_maintenance_{op}" for op in ('prepare','status')]
    + [f"{SERVER}_stock_etf_verification_{op}" for op in ('context','submit')])
NEWS_TOOLS = frozenset(f"{SERVER}_stock_news_{operation}" for operation in ("prepare", "submit", "status"))
MAX_MODEL_CALLS = 20
NEWS_MODEL_CALLS = 8
MODEL_TIMEOUT_SECONDS = 240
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
    return sum(kind_of(m) in ("ai", "assistant") for m in current_messages(state))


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


def receipts(content, depth=0):
    """Unwrap MCP's text/content envelope; never parse prose as a receipt."""
    if depth > 8:
        return []
    if isinstance(content, str):
        try:
            content = json.loads(content)
        except (ValueError, TypeError):
            return []
    if isinstance(content, list):
        return [item for part in content for item in receipts(part, depth + 1)]
    if not isinstance(content, dict):
        return []
    is_error = content.get("isError") is True
    if content.get("state") in ("PUBLISHED", "SKIPPED", "FAILED", "SUCCEEDED", "PARTIAL", "CANCELLED"):
        return [content] if not is_error or content["state"] == "FAILED" else []
    for key in ("content", "text", "result", "structuredContent"):
        if key in content:
            found = receipts(content[key], depth + 1)
            if found:
                return [item for item in found if item["state"] == "FAILED"] if is_error else found
    return []


def verification_receipts(state,operation):
    def unpack(content,depth=0):
        if depth>8:return []
        if isinstance(content,str):
            try:return unpack(json.loads(content),depth+1)
            except (ValueError,TypeError):return []
        if isinstance(content,list):
            return [row for item in content for row in unpack(item,depth+1)]
        if not isinstance(content,dict) or content.get('isError') is True:return []
        if isinstance(content.get('state'),str):return [content]
        return [row for key in ('content','text','result','structuredContent') if key in content
                for row in unpack(content[key],depth+1)]
    result=[]
    for message in current_messages(state):
        if kind_of(message)=='tool' and name_of(message)==f'{SERVER}_stock_etf_verification_{operation}':
            result.extend(unpack(message.get('content') if isinstance(message,dict) else message.content))
    return result


def submitted_verification_ids(state):
    """Only a validated submit tool receipt authorizes follow-up static checks."""
    return {row['request_id'] for row in verification_receipts(state,'submit')
            if row.get('state')=='PENDING' and isinstance(row.get('request_id'),str)}


def verification_scope(value):
    """OCTOP transports arrays as strings; retain the same bounded ID set."""
    if isinstance(value,str):
        if len(value)>2048:return None
        text=value.strip()
        if text.startswith('['):
            try:value=json.loads(text)
            except ValueError:return None
        else:value=[text]
    if (not isinstance(value,list) or not 1<=len(value)<=8
            or any(not isinstance(item,str) or re.fullmatch(r'pv-[0-9a-f]{40}',item) is None for item in value)
            or len(set(value))!=len(value)):
        return None
    return value


def check_verification_progress(state,observed,mode):
    calls=sum(kind_of(message) in ('ai','assistant') for message in current_messages(state))
    primary = next((row for row in reversed(observed) if row.get('mode') == mode), {})
    awaiting={row.get('target_id') for receipt in [primary]
              if mode in ('market','materials') and receipt.get('state') in ('SUCCEEDED','PARTIAL')
              for row in (receipt.get('verification') or {}).get('items',[])
              if row.get('state')=='AWAITING_REVIEW' and row.get('target_id')}
    context={row.get('target_id') for row in verification_receipts(state,'context')}
    reviewed={row.get('target_id') for row in verification_receipts(state,'submit')
              if row.get('state') in ('PENDING','PUBLISHED','REVIEW_REQUIRED')}
    if awaiting and calls<22 and not awaiting.intersection(context,reviewed):
        raise RuntimeError('STOCK_NATIVE_VERIFICATION_REVIEW_REQUIRED')
    pending=submitted_verification_ids(state)
    checked={rid for row in observed if row.get('mode')=='verify'
             and row.get('state') in ('SUCCEEDED','PARTIAL','FAILED','CANCELLED','SKIPPED')
             for rid in row.get('verification_request_ids',[])}
    if pending-checked and calls<23:
        raise RuntimeError('STOCK_NATIVE_VERIFICATION_NOT_CHECKED')


def etf_format_feedback(request):
    call = request.tool_call
    if call.get("name") != f"{SERVER}_stock_hermes_submit":
        return None
    messages = current_messages(request.state)
    # Retain per-sector fallback if there is too little budget for a correction.
    if sum(kind_of(m) in ("ai", "assistant") for m in messages) >= MAX_MODEL_CALLS - 1:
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
        if sum(kind_of(m) in ("ai", "assistant") for m in current_messages(request.state)) >= limit:
            raise RuntimeError("STOCK_NATIVE_MODEL_CALL_BUDGET_EXHAUSTED")
        allowed = allowed_tools(slot)
        request = request.override(tools=[tool for tool in request.tools or [] if name_of(tool) in allowed])
        if not slot.startswith(('maintenance:', 'news:')):
            request = _with_research_skill(request, slot)
        return request

    def wrap_model_call(self, request, handler):
        return handler(self._filter(request))

    async def awrap_model_call(self, request, handler):
        return await asyncio.wait_for(handler(self._filter(request)), timeout=MODEL_TIMEOUT_SECONDS)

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
            args=request.tool_call.get('args',{})
            ids=verification_scope(args.get('request_ids'))
            # Malformed/missing scope reaches MCP's recoverable tool error;
            # the endpoint requires explicit valid IDs before invoking service.
            if not (maintenance and args.get('mode')=='verify'
                    and (ids is None or set(ids)<=submitted_verification_ids(request.state))):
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
            check_verification_progress(state,observed,expected)
            followup=(last.get('mode')=='verify' and any(row.get('mode')==expected
                      and row.get('state') in ('SUCCEEDED','PARTIAL') for row in observed)
                      and bool(submitted_verification_ids(state)))
            if (last.get('mode') != expected and not followup) or last.get('state') not in ('SUCCEEDED','PARTIAL','SKIPPED'):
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
