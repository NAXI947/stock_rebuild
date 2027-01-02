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
LIGHT_TOOLS = frozenset(f"{SERVER}_stock_hermes_light_{operation}" for operation in ("prepare", "submit", "status"))
MAX_MODEL_CALLS = 60
MAX_BATCH_ATTEMPTS = 3
TRANSIENT_MODEL_STATUS = frozenset((408, 425, 429, 500, 502, 503, 504))
NEWS_MODEL_CALLS = 8
LIGHT_MODEL_CALLS = 12
MODEL_TIMEOUT_SECONDS = 240
ANALYSIS_TIMEOUT_SECONDS = 360
PUBLICATION_RESERVE_SECONDS = 170
COMMANDCODE_FLASH = "commandcode-plan/deepseek/deepseek-v4.1-flash"
NEVER_STUCK_ROUTE = "group/never-stuck"
DEFAULT_BATCH_ROUTES = frozenset((COMMANDCODE_FLASH, NEVER_STUCK_ROUTE))
DEFAULT_REASONING_EFFORT_MODELS = frozenset((COMMANDCODE_FLASH,))
DEFAULT_BATCH_MAX_GROUPS = 3
DEFAULT_QUOTA_WARN_RATIO = 0.45
DEFAULT_QUOTA_FILE = Path("/data/.octop/stock-native-quota.json")
QUOTA_MAX_AGE_SECONDS = 1800
QUOTA_SYNC_MAX_AGE_SECONDS = 300
QUOTA_SOURCE_MAX_AGE_SECONDS = 1800
QUOTA_SERVED_LAG_SECONDS = 120
QUOTA_IDLE_HARD_MAX_AGE_SECONDS = 18000


def _parse_bool_env(name, default):
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _parse_set_env(name, default):
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return set(default)
    return {item.strip() for item in raw.split(",") if item.strip()}


def guard_options():
    """Versioned, decoupled runtime switches for batching, reasoning_effort, and quota fuse."""
    cfg = {}
    raw_json = os.environ.get("STOCK_NATIVE_GUARD_CONFIG", "").strip()
    if raw_json:
        try:
            loaded = json.loads(raw_json)
            if isinstance(loaded, dict):
                cfg = loaded
        except ValueError:
            LOG.warning("STOCK_NATIVE_GUARD_CONFIG_INVALID")
    batch_enabled = cfg.get("native_batch_enabled")
    if not isinstance(batch_enabled, bool):
        batch_enabled = _parse_bool_env("STOCK_NATIVE_BATCH_ENABLED", True)
    batch_routes = cfg.get("native_batch_routes")
    if isinstance(batch_routes, list) and all(isinstance(x, str) and x.strip() for x in batch_routes):
        batch_routes = {x.strip() for x in batch_routes}
    else:
        batch_routes = _parse_set_env("STOCK_NATIVE_BATCH_ROUTES", DEFAULT_BATCH_ROUTES)
    max_groups = cfg.get("native_batch_max_groups")
    if type(max_groups) is not int or not 2 <= max_groups <= 6:
        try:
            val = int(os.environ.get("STOCK_NATIVE_BATCH_MAX_GROUPS", str(DEFAULT_BATCH_MAX_GROUPS)))
            max_groups = val if 2 <= val <= 6 else DEFAULT_BATCH_MAX_GROUPS
        except ValueError:
            max_groups = DEFAULT_BATCH_MAX_GROUPS
    effort_enabled = cfg.get("native_reasoning_effort_enabled")
    if not isinstance(effort_enabled, bool):
        effort_enabled = _parse_bool_env("STOCK_NATIVE_REASONING_EFFORT_ENABLED", True)
    effort_models = cfg.get("native_reasoning_effort_models")
    if isinstance(effort_models, list) and all(isinstance(x, str) and x.strip() for x in effort_models):
        effort_models = {x.strip() for x in effort_models}
    else:
        effort_models = _parse_set_env("STOCK_NATIVE_REASONING_EFFORT_MODELS", DEFAULT_REASONING_EFFORT_MODELS)
    effort_value = cfg.get("native_reasoning_effort_value") or os.environ.get("STOCK_NATIVE_REASONING_EFFORT_VALUE") or "low"
    try:
        warn_ratio = float(cfg.get("quota_warn_ratio", os.environ.get("STOCK_NATIVE_QUOTA_WARN_RATIO", DEFAULT_QUOTA_WARN_RATIO)))
    except (TypeError, ValueError):
        warn_ratio = DEFAULT_QUOTA_WARN_RATIO
    return dict(
        native_batch_enabled=batch_enabled,
        native_batch_routes=frozenset(batch_routes),
        native_batch_max_groups=max_groups,
        native_reasoning_effort_enabled=effort_enabled,
        native_reasoning_effort_models=frozenset(effort_models),
        native_reasoning_effort_value=str(effort_value).strip() or "low",
        quota_warn_ratio=warn_ratio,
    )


def _model_name(model):
    for attr in ("model_name", "model"):
        value = getattr(model, attr, None)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def _is_reasoning_effort_error(exc):
    """True only for explicit upstream parameter rejection of reasoning_effort."""
    seen = set()
    current = exc
    for _ in range(6):
        if current is None or id(current) in seen:
            break
        seen.add(id(current))
        response = getattr(current, "response", None)
        status = getattr(current, "status_code", None) or getattr(response, "status_code", None)
        text = str(current).lower()
        if status == 400 and "reasoning_effort" in text and any(
                token in text for token in ("unsupported", "unknown", "invalid", "unrecognized", "extra", "not supported", "not allowed")):
            return True
        current = current.__cause__ or current.__context__
    return False


def _parse_iso_utc(value):
    if not isinstance(value, str) or not value.strip():
        return None
    ts = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    return ts.replace(tzinfo=timezone.utc) if ts.tzinfo is None else ts.astimezone(timezone.utc)


def _quota_ratio():
    """Read optional rolling 5h quota usage ratio (0..1) from env or fresh status file."""
    raw = os.environ.get("STOCK_NATIVE_QUOTA_RATIO")
    if raw is not None and raw.strip():
        try:
            val = float(raw.strip())
            return max(0.0, min(1.0, val))
        except ValueError:
            return None
    configured = os.environ.get("STOCK_NATIVE_QUOTA_FILE")
    path = Path(configured) if configured else DEFAULT_QUOTA_FILE
    if not configured and not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        now = datetime.now(timezone.utc)
        exported = _parse_iso_utc(data.get("exported_at") or data.get("updated_at"))
        is_v1 = ("source_read_at" in data) or (data.get("schema_version") == "stock-native-quota-v1")
        if is_v1:
            if exported is None or (now - exported).total_seconds() > QUOTA_SYNC_MAX_AGE_SECONDS:
                age = (now - exported).total_seconds() if exported is not None else -1
                LOG.warning("STOCK_NATIVE_QUOTA_SYNC_STALE age_s=%.0f max_s=%d", age, QUOTA_SYNC_MAX_AGE_SECONDS)
                return None
            source_read = _parse_iso_utc(data.get("source_read_at"))
            if source_read is None:
                LOG.warning("STOCK_NATIVE_QUOTA_SOURCE_MISSING")
                return None
            last_served = _parse_iso_utc(data.get("last_served_at"))
            source_age = (now - source_read).total_seconds()
            if last_served is not None:
                lag = (last_served - source_read).total_seconds()
                if lag > QUOTA_SERVED_LAG_SECONDS:
                    LOG.warning("STOCK_NATIVE_QUOTA_SOURCE_LAGGING lag_s=%.0f max_s=%d", lag, QUOTA_SERVED_LAG_SECONDS)
                    return None
                if source_age > QUOTA_IDLE_HARD_MAX_AGE_SECONDS:
                    LOG.warning("STOCK_NATIVE_QUOTA_SOURCE_STALE age_s=%.0f max_s=%d", source_age, QUOTA_IDLE_HARD_MAX_AGE_SECONDS)
                    return None
            elif source_age > QUOTA_SOURCE_MAX_AGE_SECONDS:
                LOG.warning("STOCK_NATIVE_QUOTA_SOURCE_STALE age_s=%.0f max_s=%d", source_age, QUOTA_SOURCE_MAX_AGE_SECONDS)
                return None
            # Infer an empty new window only from fresh evidence of no calls
            # since reset; an old window must not hide a missing quota refresh.
            resets_at = _parse_iso_utc(data.get("resets_at"))
            if resets_at is not None and source_read < resets_at <= now:
                if last_served is not None and last_served < resets_at:
                    return 0.0
                LOG.warning("STOCK_NATIVE_QUOTA_RESET_UNREFRESHED")
                return None
        elif exported is not None:
            age = (now - exported).total_seconds()
            if age > QUOTA_MAX_AGE_SECONDS:
                LOG.warning("STOCK_NATIVE_QUOTA_FILE_STALE age_s=%.0f max_s=%d", age, QUOTA_MAX_AGE_SECONDS)
                return None
        val = data.get("rolling_5h_ratio")
        if val is None:
            return None
        return max(0.0, min(1.0, float(val)))
    except (OSError, ValueError, TypeError):
        return None


def _check_quota_fuse(slot, opts, state=None):
    """Tiered fuse: 正式五轮 > 持仓转弱复核 > 轮间轻轮 > 影子反证.

    Never interrupts an already-started round (after prepare or first model call)
    so no READY job is left dangling until deadline expiry.
    """
    if not slot.startswith(("light:", "counter:")):
        return
    if state is not None:
        if current_ai_calls(state) > 0:
            return
        if any(kind_of(m) == "tool" for m in current_messages(state)):
            return
    used = _quota_ratio()
    if used is not None and used >= opts["quota_warn_ratio"]:
        LOG.warning("STOCK_NATIVE_QUOTA_FUSE_SKIP slot=%s used=%.3f warn=%.3f",
                    slot, used, opts["quota_warn_ratio"])
        raise RuntimeError("STOCK_NATIVE_QUOTA_FUSE_SKIP")
SUBMIT_TOOL = f"{SERVER}_stock_hermes_submit"
SLOT_PATTERN = re.compile(r"执行北京时间\s+(09:35|10:35|13:05|14:05|14:30)\s+板块轮动")
MAINTENANCE_PATTERN = re.compile(r"执行ETF资料维护\s+(market|retry|verify|materials|close|review|preopen)\b")
NEWS_PATTERN = re.compile(r"执行热点新闻研判\s+(N[0-5])\b")
LIGHT_PATTERN = re.compile(r"执行轮间(?:机会|退出信号)观察\s+(10:05|11:05|13:35|14:50)\b")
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


ALLOWED_NATIVE_WORKSPACES = (
    "/data/.octop/stock-native-workspace",
    "/data/stock-native-workspace",
    "/data/stock-light-workspace",
)


def native_filesystem_middleware(root_dir="/data/.octop/stock-native-workspace"):
    """Keep complete MCP evidence in context; expose no filesystem tools."""
    from deepagents.backends.filesystem import FilesystemBackend
    from deepagents.middleware.filesystem import FilesystemMiddleware
    if root_dir not in ALLOWED_NATIVE_WORKSPACES:
        raise ValueError("Stock native rounds require an allowed isolated filesystem backend")
    return FilesystemMiddleware(
        backend=FilesystemBackend(root_dir=root_dir, virtual_mode=True),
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
            light = LIGHT_PATTERN.search(content) if isinstance(content, str) else None
            if light:
                return 'light:' + light.group(1)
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
    if content.get("state") in ("PUBLISHED", "RECORDED", "SKIPPED", "FAILED", "SUCCEEDED", "PARTIAL", "CANCELLED"):
        return [content] if not is_error or content["state"] == "FAILED" else []
    for key in ("content", "text", "result", "structuredContent"):
        if key in content:
            found = receipts(content[key], depth + 1, include_progress=include_progress)
            if found:
                return [item for item in found if item["state"] == "FAILED"] if is_error else found
    return []


def light_timeout(state, slot, *, now=None):
    attempts = 0
    for message in reversed(current_messages(state)):
        if kind_of(message) != "tool" or name_of(message) not in LIGHT_TOOLS:
            continue
        content = message.get("content") if isinstance(message,dict) else message.content
        observed = receipts(content, include_progress=True)
        if observed and observed[-1].get("state") in ("RECORDED","FAILED","SKIPPED","PAUSED"):
            return MODEL_TIMEOUT_SECONDS
        if name_of(message).endswith("_submit"):
            attempts += 1
            if attempts >= 2:
                raise RuntimeError("STOCK_NATIVE_LIGHT_CORRECTION_EXHAUSTED")
        if observed and observed[-1].get("state")=="READY":
            receipt = observed[-1]
            if receipt.get("slot")==slot.split(":",1)[1] and receipt.get("expires_at"):
                deadline = datetime.fromisoformat(receipt["expires_at"])
                remaining = (deadline-(now or datetime.now(timezone.utc))).total_seconds()-5
                if remaining <= 0:
                    raise RuntimeError("STOCK_NATIVE_LIGHT_DEADLINE")
                return min(MODEL_TIMEOUT_SECONDS,remaining)
    return MODEL_TIMEOUT_SECONDS


def analysis_timeout(state, slot, *, now=None):
    """Return the remaining READY budget, or None outside the analysis phase."""
    if slot.startswith(("maintenance:", "news:", "light:")):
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


def _partition(analysis, *, max_groups=DEFAULT_BATCH_MAX_GROUPS):
    """Balance payload and explanation work while keeping the original order within each batch."""
    sectors = analysis["sectors"]
    research = set(analysis.get("research_sector_ids", []))
    sizes = [len(json.dumps(s, ensure_ascii=False)) + (3500 if s["sector_id"] in research else 0)
             for s in sectors]
    if len(sectors) <= 14:
        count = 2
    elif len(sectors) >= 20 and max_groups >= 4:
        count = min(max_groups, len(sectors) // 4)
    else:
        count = min(max_groups, 3)
    groups = [[] for _ in range(max(2, count))]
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


async def _retry_sector_draft(request, ready, group, index, claim_model_call, effort_state=None):
    usage = None
    downgraded_once = False
    for attempt in range(1, MAX_BATCH_ATTEMPTS + 1):
        if not claim_model_call():
            LOG.warning("STOCK_NATIVE_BATCH_FALLBACK slot=%s part=%s reason=CALL_BUDGET", ready["slot"], index)
            return _unknown_batch_rows(group), usage, attempt - 1
        eff_req = request
        if effort_state is not None and not effort_state.get("active"):
            stripped = dict(request.model_settings or {})
            stripped.pop("reasoning_effort", None)
            eff_req = request.override(model_settings=stripped)
        try:
            rows, stats = await _sector_draft(eff_req, ready, group, index)
            usage = stats
            if attempt > 1:
                LOG.info("STOCK_NATIVE_BATCH_RECOVERED slot=%s part=%s attempts=%d", ready["slot"], index, attempt)
            return rows, usage, attempt
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if (not downgraded_once and effort_state is not None and effort_state.get("injected")
                    and effort_state.get("active") and _is_reasoning_effort_error(exc)
                    and attempt < MAX_BATCH_ATTEMPTS):
                downgraded_once = True
                effort_state["active"] = False
                LOG.warning("STOCK_NATIVE_EFFORT_DOWNGRADE slot=%s model=%s part=%s",
                            ready["slot"], effort_state.get("model"), index)
                continue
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
    raw_dec = args.get("decisions")
    rows = raw_dec if isinstance(raw_dec, list) else json.loads(raw_dec)
    if not isinstance(rows, list) or sorted(r["sector_id"] for r in rows) != sorted(ids):
        raise RuntimeError("STOCK_NATIVE_DRAFT_COVERAGE_MISMATCH")
    for row in rows:
        if not analysis.get("forecast_version") or row.get("phase") in ("UNKNOWN", "NOT_COVERED"):
            row.pop("forecast", None)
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
                         decision={k: v for k, v in d.items() if k not in ("buy_priority", "forecast")},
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


async def _retry_rank_drafts(request, analysis, candidates, claim_model_call, effort_state=None):
    downgraded_once = False
    for attempt in range(1, MAX_BATCH_ATTEMPTS + 1):
        if not claim_model_call(ranking=True):
            return None, attempt - 1, False
        eff_req = request
        if effort_state is not None and not effort_state.get("active"):
            stripped = dict(request.model_settings or {})
            stripped.pop("reasoning_effort", None)
            eff_req = request.override(model_settings=stripped)
        try:
            usage = await _rank_drafts(eff_req, analysis, candidates)
            return usage, attempt, True
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if (not downgraded_once and effort_state is not None and effort_state.get("injected")
                    and effort_state.get("active") and _is_reasoning_effort_error(exc)
                    and attempt < MAX_BATCH_ATTEMPTS):
                downgraded_once = True
                effort_state["active"] = False
                LOG.warning("STOCK_NATIVE_EFFORT_DOWNGRADE slot=rank model=%s",
                            effort_state.get("model"))
                continue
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


async def _batched_response(request, ready, *, max_groups=DEFAULT_BATCH_MAX_GROUPS, effort_state=None, model_label=None):
    from contextvars import Context
    from uuid import uuid4
    from langchain.agents.middleware import ModelResponse
    from langchain_core.messages import AIMessage
    from langchain_core.messages.ai import add_usage

    analysis = ready["analysis"]
    groups = _partition(analysis, max_groups=max_groups)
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
    LOG.info("STOCK_NATIVE_BATCH slot=%s model=%s sizes=%s call_budget=%d",
             ready["slot"], model_label or "unknown", [len(group) for group in groups], MAX_MODEL_CALLS)
    tasks = [asyncio.create_task(_retry_sector_draft(request, ready, group, i, claim_model_call, effort_state),
                                 context=Context())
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
        if used_calls[0] >= MAX_MODEL_CALLS:
            raise RuntimeError("STOCK_NATIVE_MODEL_CALL_BUDGET_EXHAUSTED")
        rank_task = asyncio.create_task(_retry_rank_drafts(request, analysis, candidates, claim_model_call, effort_state),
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
    LOG.info("STOCK_NATIVE_MERGED slot=%s model=%s sectors=%d calls=%d",
             ready["slot"], model_label or "unknown", len(rows), calls)
    return ModelResponse(result=[AIMessage(content="", usage_metadata=usage,
        additional_kwargs={"stock_native_model_calls": calls},
        response_metadata={"model_name": model_label or _model_name(request.model) or "unknown",
                           "finish_reason": "tool_calls"},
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
    if slot.startswith('light:'):
        return LIGHT_TOOLS
    return MAINTENANCE_TOOLS if slot.startswith('maintenance:') else TOOLS


def light_completed(observed, slot_time):
    """A light observation completes only with its own RECORDED or server SKIPPED receipt."""
    last = observed[-1]
    if last.get("slot") == slot_time and last.get("state") == "FAILED":
        raise RuntimeError("STOCK_NATIVE_LIGHT_FAILED")
    if not (last.get("slot") == slot_time and (
            (last.get("state") == "RECORDED" and isinstance(last.get("run_id"), str) and last["run_id"])
            or (last.get("state") == "SKIPPED" and last.get("reason") in ("NON_TRADING_DAY", "OUTSIDE_LIGHT_WINDOW")))):
        raise RuntimeError("STOCK_NATIVE_LIGHT_NOT_COMMITTED")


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
        limit = NEWS_MODEL_CALLS if slot.startswith('news:') else LIGHT_MODEL_CALLS if slot.startswith('light:') else 24 if maintenance else MAX_MODEL_CALLS
        if current_ai_calls(request.state) >= limit:
            raise RuntimeError("STOCK_NATIVE_MODEL_CALL_BUDGET_EXHAUSTED")
        allowed = allowed_tools(slot)
        request = request.override(tools=[tool for tool in request.tools or [] if name_of(tool) in allowed])
        if not slot.startswith(('maintenance:', 'news:', 'light:')):
            request = _with_research_skill(request, slot)
        return request

    def wrap_model_call(self, request, handler):
        return handler(self._filter(request))

    async def awrap_model_call(self, request, handler):
        filtered = self._filter(request)
        slot = expected_slot(request.state)
        opts = guard_options()
        _check_quota_fuse(slot, opts, request.state)
        budget = analysis_timeout(request.state, slot)
        timeout = MODEL_TIMEOUT_SECONDS if budget is None else budget
        if slot.startswith("light:"):
            timeout = light_timeout(request.state,slot)
        model = getattr(filtered, "model", None)
        model_label = _model_name(model) or "unknown"
        ready = None
        effort_state = {"injected": False, "active": False, "model": model_label}
        batch_reason = "NOT_ANALYSIS_PHASE"
        if budget is not None:
            raw_settings = getattr(filtered, "model_settings", None)
            settings = dict(raw_settings or {})
            if opts["native_reasoning_effort_enabled"] and model_label in opts["native_reasoning_effort_models"]:
                if "reasoning_effort" not in settings:
                    settings["reasoning_effort"] = opts["native_reasoning_effort_value"]
                    effort_state["injected"] = True
                effort_state["active"] = True
                filtered = filtered.override(model_settings=settings)
                LOG.info("STOCK_NATIVE_ANALYSIS_EFFORT slot=%s model=%s effort=%s",
                         slot, model_label, settings["reasoning_effort"])
            elif "reasoning_effort" in settings and not opts["native_reasoning_effort_enabled"]:
                settings.pop("reasoning_effort", None)
                filtered = filtered.override(model_settings=settings)
            if not opts["native_batch_enabled"]:
                batch_reason = "BATCH_SWITCH_OFF"
            elif model_label not in opts["native_batch_routes"]:
                batch_reason = "ROUTE_NOT_IN_ALLOWLIST"
            else:
                ready = _batch_input(filtered, slot)
                batch_reason = "MATCHED" if ready is not None else "INPUT_NOT_ELIGIBLE"
            cur_settings = getattr(filtered, "model_settings", None) or {}
            LOG.info("STOCK_NATIVE_GUARD_DECISION slot=%s model=%s batch=%s effort=%s reason=%s",
                     slot, model_label, ready is not None,
                     cur_settings.get("reasoning_effort"),
                     batch_reason)
        try:
            if ready is not None:
                work = _batched_response(filtered, ready, max_groups=opts["native_batch_max_groups"],
                                         effort_state=effort_state, model_label=model_label)
                return await asyncio.wait_for(work, timeout=timeout)
            try:
                return await asyncio.wait_for(handler(filtered), timeout=timeout)
            except Exception as exc:
                if (effort_state["injected"] and effort_state["active"]
                        and _is_reasoning_effort_error(exc)
                        and current_ai_calls(request.state) + 1 < MAX_MODEL_CALLS):
                    stripped = dict(filtered.model_settings or {})
                    stripped.pop("reasoning_effort", None)
                    LOG.warning("STOCK_NATIVE_EFFORT_DOWNGRADE slot=%s model=%s part=single", slot, model_label)
                    return await asyncio.wait_for(handler(filtered.override(model_settings=stripped)), timeout=timeout)
                raise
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
        if slot.startswith('light:'):
            if (request.tool_call["name"].endswith("_prepare")
                    and request.tool_call.get("args", {}).get("slot") != slot.split(':', 1)[1]):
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
        if slot.startswith('light:'):
            light_completed(observed, slot.split(':', 1)[1])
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
