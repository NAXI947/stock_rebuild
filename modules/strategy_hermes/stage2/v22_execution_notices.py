"""Freeze account transitions as ordered QQ receipts inside the account transaction."""
from ..account_v22 import MAX_BOOK_SPREAD, MIN_ASK_DEPTH_CNY
from ..ledger import encode
from ..simulator import decimal, moment
from ..v22_views import read_etf_names
from .notifications import EXIT_LABELS, QQ_LIMIT


CANCEL_REASONS = {
    "ENTRY_WITHDRAWN": "新报告判定该板块转弱或退潮",
    "SKIP_ENTRY_CUTOFF": "当日买入窗口结束",
    "SKIP_LIMIT_UP": "有买一、无卖一，触发涨停拦截",
    "BELOW_TRADING_UNIT": "预占金额不足买入一手",
    "NEXT_TRADING_DAY_UNKNOWN": "交易日历缺少下一可卖交易日",
    "SKIP_FEED_PAUSED": "行情连续异常，账户暂停新开仓",
    "SUPERSEDED": "新的清仓指令取代原减仓指令",
    "SUPERSEDED_BY_STAGED_ADD": "分批加仓摊薄成本后现价高于新止损线，撤销原 T+0 止损挂单",
    "T0_CLOSE_RECOVERED_CANCELLED": "尾盘站回止损线上方并守住均价，解锁原 T+0 止损挂单",
    "SKIP_ADD_EXTREME_PANIC": "触发极端恐慌闸门，取消低位企稳加仓",
}
BOOK_REASONS = {
    "HALTED": "标的当前不可交易",
    "MISSING_BOOK": "缺少有效买一或卖一报价",
    "CROSSED_BOOK": "买一高于卖一",
    "MISSING_QUOTE": "本次未取得标的报价",
    "STALE_BOOK": "行情或盘口时间未通过核验",
}


def cancellation_reason(change):
    reason = change["reason"]
    if reason == "ENTRY_WITHDRAWN" and change.get("direction") in ("WEAK", "EXIT"):
        return "新报告将原入场板块判为" + ("转弱" if change["direction"] == "WEAK" else "退潮")
    if reason == "SUPERSEDED" and change.get("replacing_reason") in EXIT_LABELS:
        return f"{EXIT_LABELS[change['replacing_reason']]}触发清仓，取代原减仓指令"
    if reason == "SKIP_PRICE_DEVIATION":
        return f"最新价 {change['last_price']} 元超出准入区间 {change['low']}–{change['high']} 元"
    if reason == "SKIP_CHASE_DAY_GAIN":
        return (f"最新价 {change['last_price']} 元较昨收 {change['prev_close']} 元上涨 "
                f"{decimal(change['day_gain']):.2%}，达到当前档位禁追高上限 {decimal(change['max_day_gain']):.2%}")
    if reason == "SKIP_CHASE_DAY_HIGH":
        return (f"日内最高价 {change['day_high']} 元较昨收 {change['prev_close']} 元上涨 "
                f"{decimal(change['day_high_gain']):.2%}，达到当前档位禁追高上限 "
                f"{decimal(change['max_day_high_gain']):.2%}（最新价 {change['last_price']} 元）")
    if reason == "OVERNIGHT_REVIEW_CANCELLED":
        if change.get("trigger_reason") == "TARGET_PROFIT_REDUCE":
            return "隔夜复核时收益已低于目标止盈幅度的 60%"
        return "隔夜止损单满足反包撤销条件"
    if reason != "SKIP_THIN_BOOK":
        return CANCEL_REASONS.get(reason, "撤单原因待核实")
    block = change["block"]
    if block == "SPREAD_TOO_WIDE":
        bid, ask = decimal(change["bid"]), decimal(change["ask"])
        spread = (ask - bid) / ((ask + bid) / 2)
        detail = f"买一 {bid}、卖一 {ask} 元，价差 {spread:.5%} 超过 {MAX_BOOK_SPREAD:.2%}"
    elif block == "ASK_DEPTH_TOO_LOW":
        detail = f"盘口卖一总挂单 {decimal(change.get('ask_depth_cny') or 0):,.2f} 元低于流动性门槛 {MIN_ASK_DEPTH_CNY:,} 元"
    else:
        detail = BOOK_REASONS.get(block, block)
    return f"已重试 {change['retries']} 次，末次检查{detail}"


def transition_line(change):
    symbol = change["etf"]
    if change.get("name"):
        symbol += " " + change["name"]
    if change["type"] == "CANCELLED":
        action = {"BUY": "待买", "ADD": "加仓", "REDUCE": "减仓", "EXIT": "清仓"}[change["action"]]
        line = f"撤单｜{symbol}｜{action}单｜{cancellation_reason(change)}"
        if change["action"] in ("BUY", "ADD"):
            line += f"｜未成交，释放预占 {decimal(change['budget']):,.2f} 元"
        return line
    if change["type"] == "PROMOTED":
        rank = f"第 {change['buy_priority']} 顺位" if change.get("buy_priority") else "原买入顺位"
        cause = "开仓额度可用"
        if change.get("predecessor_etf"):
            outcome = "撤单" if change["predecessor_type"] == "CANCELLED" else "成交"
            cause = f"{change['predecessor_etf']} {outcome}后开仓额度可用"
        return (f"候补转待买｜{symbol}｜{cause}，按{rank}递补"
                f"｜预占 {decimal(change['budget']):,.2f} 元，等待节点后新报价核验")
    action = {"BUY": "买入", "ADD": "加仓", "REDUCE": "减仓", "EXIT": "清仓"}[change["action"]]
    reason = EXIT_LABELS.get(change["reason"], "成交原因待核实")
    if change["reason"] in ("REPORT_ENTRY", "STAGED_DIP_ADD", "STAGED_CONFIRM_ADD"):
        lead = {"REPORT_ENTRY": "报告入场", "STAGED_DIP_ADD": "低位企稳加仓", "STAGED_CONFIRM_ADD": "确认加仓"}[change["reason"]]
        reason = f"{lead}，按卖一撮合"
        if change.get("ask") and change.get("bid"):
            bid, ask = decimal(change["bid"]), decimal(change["ask"])
            if min(bid, ask) > 0:
                spread = (ask - bid) / ((ask + bid) / 2)
                reason += f"，买一 {bid}、卖一 {ask} 元，价差 {spread:.5%}（上限 {MAX_BOOK_SPREAD:.2%}）"
        if change.get("ask_depth_cny") is not None:
            reason += f"，盘口卖一总挂单 {decimal(change['ask_depth_cny']):,.2f} 元"
    elif change["action"] in ("REDUCE", "EXIT"):
        if change.get("trigger_price") is not None:
            reason += f"，触发时价格 {change['trigger_price']} 元"
        if change.get("bid"):
            reason += f"，按买一 {change['bid']} 元撮合"
    line = (f"{action}成交｜{symbol}｜{reason}｜成交价 {change['price']} 元"
            f" × {change['quantity']:,} 份｜成交金额 {decimal(change['amount']):,.2f} 元")
    if change.get("remaining"):
        line += f"｜尚待卖出 {change['remaining']:,} 份"
    if change["action"] == "BUY" and change.get("sys_risk_at_open"):
        line += "｜红灯期间入场，实盘不跟"
    return line


def execution_payloads(event, changes, names):
    """Keep every transition in ledger order, including fills of the same partial order."""
    if not changes:
        return []
    header = f"【Hermes 模拟交易】{moment(event['at']):%m-%d %H:%M:%S}（北京时间）"
    batches = []
    text, rows = header, []
    for change in changes:
        name = names.get(change["etf"])
        if isinstance(name, str) and name:
            change = dict(change, name=" ".join(name.split())[:64])
        line = transition_line(change)
        if rows and len(text) + 1 + len(line) > QQ_LIMIT:
            batches.append((text, rows))
            text, rows = header, []
        text += "\n" + line
        rows.append(change)
    batches.append((text, rows))
    return [dict(kind="v22_execution", account_event_id=event["id"], at=event["at"],
                 transitions=batch, text=message) for message, batch in batches]


def pending_execution_notices(conn, ns, event, changes):
    if not changes:
        return []
    names = read_etf_names(conn, ns, moment(event["at"]))
    return execution_payloads(event, changes, names)


def enqueue_execution_notices(conn, ns, payloads):
    for index, payload in enumerate(payloads):
        key = f"v22-execution:{payload['account_event_id']}:{index + 1}"
        # report_id on report deliveries is looked up separately by native_rounds.
        # Each order's source report identifier is preserved in the structured transitions.
        conn.execute(
            """INSERT INTO outbox(ns,report_id,event_key,target,payload)
               VALUES (%s,%s,%s,'octop',%s)""", (ns, key, key, encode(payload)),
        )
