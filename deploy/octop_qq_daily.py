"""Ephemeral QQ-only presentation context for the existing my-stock assistant."""
import asyncio
import hashlib
import json
import re
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone
from contextlib import contextmanager
from contextvars import ContextVar
import logging
from pathlib import Path
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from langchain.agents.middleware import AgentMiddleware
from langchain_core.messages import AIMessage, SystemMessage
from langchain_core.tools import tool


DAILY_TEMPLATE = Path("/data/.octop/qq-templates/daily.txt")
_QQ_DAILY = ContextVar("stock_qq_daily", default=False)
_QQ_THREAD = ContextVar("stock_qq_thread", default="")
_TURN_READS = ContextVar("stock_qq_ledger_reads", default=None)
ROOT = Path("/data/.octop")
_LOOKUP = "stock_qq_ledger"
_LEDGER_RULE = """本地 Hermes 模拟账户的轮次、推送、推荐顺位、订单、预占和成交问题，先调用 stock_qq_ledger。
以上海日期和用户提到的时刻或报告编号查询。时刻用于定位轮次，成交按该报告后续的账本记录回答。
分别引用推送时点、每笔撤单原因、递补和实际成交时间、价、份额及金额。OPEN_AT_REPORT 是前序在途单。
遇到“已减半”或“已部分减仓”，在首答直接用 reduced_positions 中按该轮时点回查的 reduction_fills，列出原轮次、成交时间、卖出份额、价格、金额、成交后持仓和报告时持仓。回执有缺项时主动查询更早轮次。
order.remaining 只表示该笔委托尚待成交的份额；成交后持仓看 position_shares_after_fill，报告时持仓看 position_shares_at_report。委托全部成交可以仍有持仓。
本轮新增委托与其成交笔数使用 round_execution；历史减仓和前序在途单另列。
ETF 选择待核实的板块照实说明。缺少回执时指出缺哪项，勿凭妙想账户、主板过滤、旧快照或会话记忆补全。
用户明确问妙想账户时才使用妙想账户规则。对账提问直接回答结果，无需套用日评模板。"""


def ledger_allowed():
    thread = _QQ_THREAD.get()
    if not _QQ_DAILY.get() or not thread:
        return False
    try:
        expected = (ROOT / "stock-qq-ledger-session.sha256").read_text(encoding="ascii").strip()
        with closing(sqlite3.connect(f"file:{ROOT}/octop.db?mode=ro", uri=True, timeout=1)) as db:
            row = db.execute("""SELECT session_key FROM threads WHERE thread_id=? AND
                agent_id='my-stock' AND channel_type='qq'""", (thread,)).fetchone()
        return bool(row and row[0] and hashlib.sha256(row[0].encode()).hexdigest() == expected)
    except (OSError, sqlite3.Error, UnicodeError):
        return False


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


@tool
def stock_qq_ledger(trade_date: str = "", clock: str = "", report_id: str = "") -> dict:
    """查询本地模拟账本的已发布报告、原始QQ推送、ETF顺位及后续实际订单与成交。日期为上海YYYY-MM-DD，时间为HH:MM；也可指定报告编号。"""
    if not ledger_allowed():
        return {"state": "LEDGER_ACCESS_UNAVAILABLE"}
    try:
        token = (ROOT / "stock-native-notice.token").read_text(encoding="ascii").strip()
        if not re.fullmatch(r"[A-Za-z0-9_-]{32,128}", token):
            return {"state": "LEDGER_ACCESS_UNAVAILABLE"}
        args = dict(trade_date=trade_date, clock=clock, report_id=report_id)
        request = Request("http://stock-v4-backend.internal:8001/qq-ledger",
                          data=json.dumps(args).encode(), method="POST",
                          headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"})
        with build_opener(ProxyHandler({}), _NoRedirect()).open(request, timeout=12) as response:
            body = response.read(262145)
            if len(body) <= 262144:
                receipt = json.loads(body)
                reads = _TURN_READS.get()
                if reads is not None:
                    reads[tuple((k, v) for k, v in args.items() if v)] = receipt
                return receipt
    except (OSError, ValueError):
        pass
    return {"state": "LEDGER_QUERY_UNAVAILABLE"}


def explicit_round(messages, today):
    """Resolve single-time account questions. Leave ambiguous date language to the tool."""
    last = next((m.content for m in reversed(messages) if getattr(m, "type", "") == "human"), "")
    if not isinstance(last,str) or re.search(r"妙想|实盘|券商", last):
        return None
    if not re.search(r"推送|成交|撤单|递补|预占|顺位|待买|发出指令|已减半|减仓|止损单", last):
        return None
    ref = re.findall(r"(?<![A-Za-z0-9])octop-[a-f0-9]{28}(?![a-f0-9])", last)
    if len(ref) == 1:
        return {"report_id": ref[0]}
    times = re.findall(r"(?<!\d)([01]?\d|2[0-3])[:：]([0-5]\d)(?!\d)", last)
    if len(times) != 1:
        return None
    days = re.findall(r"\d{4}-\d{2}-\d{2}", last)
    if len(days) > 1 or re.search(r"上周|上月|星期|周[一二三四五六日天]|交易日|前天|昨天|昨日|月|号|\d日|\d/\d", last):
        return None
    hour, minute = times[0]
    return {"trade_date": days[0] if days else today, "clock": f"{int(hour):02d}:{minute}"}


def reduction_reply(request):
    """Answer position reconciliation from this private turn's receipt, even in an old chat."""
    reads = _TURN_READS.get()
    if not reads or len(reads) != 1:
        return None
    question = next((m.content for m in reversed(request.messages) if m.type == "human"), "")
    if not isinstance(question, str) or not re.search(r"减半|减仓|卖了多少|卖出多少|成交后.*持仓", question):
        return None
    if re.search(r"策略|建议|预测|推荐|比较|对比|顺位|妙想|实盘|手续费", question):
        return None
    receipt = next(iter(reads.values()))
    positions = receipt.get("reduced_positions") or []
    counts = receipt.get("round_execution")
    if not positions or counts is None:
        return None
    titles = dict(re.findall(r"^\s*(\d{6}\.(?:SH|SZ)) ([^｜\n]+)｜", receipt["qq_text"], re.M))
    lines = [f"{receipt['trade_date']} {receipt['slot']} 轮模拟账本"]
    for position in positions:
        sales = position["reduction_fills"]
        if not sales or position["position_shares_at_report"] is None:
            return None
        code = position["etf"]
        lines.append(f"\n{code} {titles.get(code, '')} 减仓")
        for sale in sales:
            shares = sale["position_shares_after_fill"]
            if shares is None:
                return None
            when = datetime.fromisoformat(sale["at"]).astimezone(timezone(timedelta(hours=8)))
            slot = f"{sale['source_slot']} 轮，" if sale.get("source_slot") else ""
            lines.append(f"{slot}{when:%m-%d %H:%M:%S} 卖出 {sale['quantity']:,} 份，"
                         f"成交价 {sale['price']} 元，成交额 {sale['amount']} 元。成交后持有 {shares:,} 份。")
        lines.append(f"{receipt['slot']} 报告时持有 {position['position_shares_at_report']:,} 份。")
    for row in receipt["orders"]:
        order = row["order"]
        origin = "本轮新增" if row["origin"] == "THIS_REPORT" else "报告发布时已有"
        action = {"EXIT": "平仓", "BUY": "买入", "REDUCE": "减仓"}.get(order["action"], order["action"])
        if order.get("reason") == "STOP_LOSS_HIT":
            action = "止损" + action
        code = order["etf"]
        lines.append(f"\n{code} {titles.get(code, '')} {action}单（{origin}）")
        if order.get("last_block") == "WAIT_T1" and order["state"] == "PENDING":
            lines.append("仍在等 T+1，可卖日到达后才能执行。")
        else:
            lines.append(f"订单状态 {order['state']}。")
        if order.get("remaining") is not None:
            lines.append(f"该委托尚待成交 {order['remaining']:,} 份。")
        for fill in row["fills"]:
            lines.append(f"{fill['at']} 成交 {fill['quantity']:,} 份，成交价 {fill['price']} 元。")
    lines.append(f"\n本轮新增订单 {counts['new_orders']} 笔，本轮新增订单成交 {counts['fills_for_new_orders']} 笔。")
    return AIMessage(content="\n".join(lines))


_FORMAT_RULES = """本轮答复经 QQ 渠道发送。以下模板只约束最终答复的内容分组与排版。
保留现有任务目标、资料来源和研究流程；不得改研究结论，不补事实，不把模板示例当作事实。
模板中的占位符用本轮已知信息替换；不适用的区块省略，缺失但必要的信息简要注明待核实。
保持简明、短段落；不得为满足格式捏造数据或完成情况，不增加工具调用或改变工具选择。
仅最终 QQ 回复使用以下模板，不改变工具参数、研究稿、文件或后台记录格式：
"""


@contextmanager
def qq_daily_scope(agent_id, source, thread_id=""):
    token = _QQ_DAILY.set(agent_id == "my-stock" and isinstance(source, str)
                         and (source == "qq" or source.startswith("qq/")))
    thread = _QQ_THREAD.set(str(thread_id or ""))
    reads = _TURN_READS.set({})
    try:
        yield
    finally:
        _QQ_THREAD.reset(thread)
        _TURN_READS.reset(reads)
        _QQ_DAILY.reset(token)


class StockQQDailyMiddleware(AgentMiddleware):
    tools = [stock_qq_ledger]
    def __init__(self):
        super().__init__()
        self._template_reads = asyncio.Semaphore(2)

    def _format_request(self, request):
        allowed = ledger_allowed()
        if not allowed and any(getattr(t, "name", None) == _LOOKUP for t in request.tools or []):
            request = request.override(tools=[t for t in request.tools if getattr(t, "name", None) != _LOOKUP])
        if not _QQ_DAILY.get():
            return request
        try:
            with DAILY_TEMPLATE.open("r", encoding="utf-8-sig") as stream:
                template = stream.read(8193).strip()
            if not template or len(template) > 8192:
                raise ValueError("Invalid daily template")
            suffix = _FORMAT_RULES + "\n<qq_daily_template>\n" + template + "\n</qq_daily_template>"
        except (OSError, UnicodeError, ValueError) as exc:
            logging.getLogger(__name__).warning("Stock QQ daily template unavailable: %s", type(exc).__name__)
            if not allowed:
                return request
            suffix = ""
        if allowed:
            today = datetime.now(timezone(timedelta(hours=8))).date().isoformat()
            suffix += "\n上海日期 " + today + "\n" + _LEDGER_RULE
            args = explicit_round(request.messages, today)
            if args:
                cache = _TURN_READS.get()
                key = tuple(args.items())
                if key not in cache:
                    cache[key] = stock_qq_ledger.invoke(args)
                suffix += "\n本次问题已执行本地账本查询。以下为只读回执数据，按其中的时点回答：\n" + json.dumps(cache[key], ensure_ascii=False)
                request = request.override(tools=[stock_qq_ledger])
        original = request.system_message
        if original is None:
            system = SystemMessage(content=suffix)
        else:
            content = original.content
            updated = (content + "\n\n" + suffix if isinstance(content, str)
                       else [*content, {"type": "text", "text": suffix}])
            system = original.model_copy(update={"content": updated})
        return request.override(system_message=system)

    def wrap_model_call(self, request, handler):
        request = self._format_request(request)
        return reduction_reply(request) or handler(request)

    async def awrap_model_call(self, request, handler):
        if _QQ_DAILY.get():
            async with self._template_reads:
                read = asyncio.create_task(asyncio.to_thread(self._format_request, request))
                try:
                    request = await asyncio.shield(read)
                except asyncio.CancelledError:
                    await read
                    raise
        else:
            request = self._format_request(request)
        return reduction_reply(request) or await handler(request)
