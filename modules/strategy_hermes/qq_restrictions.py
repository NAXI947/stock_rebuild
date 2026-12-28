"""User-facing explanations for simulated trading audit events."""

REASONS = {
    "SKIP_WEAK_QUOTE_UNAVAILABLE": "行情不可用，暂未确认转弱",
    "SKIP_WEAK_T0_LOCKED": "今日买入，T+1限制卖出",
    "SKIP_WEAK_MORNING_SLOT": "早盘首轮不确认转弱",
    "SKIP_WEAK_ABOVE_VWAP": "未跌破日内均价，暂未确认转弱",
    "SKIP_WEAK_ABOVE_PREV_CLOSE": "均价缺失且未跌破昨收，暂未确认转弱",
    "SKIP_SELL_CUTOFF": "已过卖出时限",
    "SKIP_INTRADAY_SYS_RISK": "市场风险过高，本轮暂停开仓",
    "SKIP_NON_BULLISH_DAILY_IN_RANGE": "震荡市日线趋势未达标，不买入",
    "SKIP_UNCONFIGURED_ATR_FALLBACK": "缺少备用波动率参数，不买入",
    "ALREADY_HELD": "已有持仓，不重复买入",
    "SKIP_ACTIVE": "已有活动订单，跳过买入",
    "SKIP_ACCOUNT_LIMIT": "额度或持仓名额已满，不买入",
    "SKIP_DIRECTION": "板块方向不符合开仓条件",
    "SKIP_UNVERIFIED": "ETF资料未通过核验，不买入",
    "SKIP_ENTRY_FACTS": "开仓数据缺失或未达标",
    "SKIP_STALE_REPORT": "研判早于上次平仓，等待新研判",
    "SKIP_STOPPED_TODAY": "今日止损后禁止回购",
    "SKIP_FEED_PAUSED": "行情异常，暂停买入",
    "SKIP_ENTRY_CUTOFF": "已过开仓时限",
    "SKIP_CHASE_DAY_GAIN": "当前涨幅触及上限，不追涨",
    "SKIP_CHASE_DAY_HIGH": "盘中最高涨幅触及上限，不追涨",
    "SKIP_PRICE_DEVIATION": "价格超出买入区间，已撤单",
    "SKIP_THIN_BOOK": "盘口流动性不足，已撤单",
    "SKIP_LIMIT_UP": "已涨停，放弃买入",
    "SKIP_PRIORITY_NOT_GIVEN": "未给出明确买入顺位，硬拦截",
    "SKIP_RATIONALE_CONTRADICTION": "买入顺位理由存在矛盾词，硬拦截",
    "SKIP_CARRIER_DIVERGENT": "ETF 载体走势与板块背离，硬拦截",
    "SKIP_PRIORITY_DEMOTED": "弱势档或 09:35 轮次拦截顺位降级/回退",
    "SKIP_ADD_EXTREME_PANIC": "触发极端恐慌闸门，取消低位企稳加仓",
}


QUOTE_ISSUES = {
    "PAUSED": "行情服务暂停", "MISSING": "未收到报价", "INVALID": "报价或时间无效",
    "NOT_TRADEABLE": "行情未标为可交易", "OBSERVED_TIME": "报价时间异常或非当日",
    "POLL_TIME": "缺少有效的当日采集时间", "STALE": "行情更新超时",
    "NO_BASELINE": "缺少日内均价和昨收价",
}


def restriction_lines(skipped):
    groups = {}
    for code, reason in skipped.items():
        for key in reason if isinstance(reason, tuple) else (reason,):
            reason, _, issue = key.partition(":")
            label = REASONS.get(reason, "交易受限，原因待核实")
            if reason == "SKIP_WEAK_QUOTE_UNAVAILABLE" and issue in QUOTE_ISSUES:
                label = QUOTE_ISSUES[issue] + "，暂未确认转弱"
            icon = {
                "SKIP_WEAK_QUOTE_UNAVAILABLE": "⚠️",
                "SKIP_WEAK_T0_LOCKED": "🔒",
                "SKIP_CHASE_DAY_HIGH": "🚫",
                "SKIP_CHASE_DAY_GAIN": "🚫",
                "SKIP_INTRADAY_SYS_RISK": "🛑",
            }.get(reason, "▪")
            groups.setdefault((icon, label), []).append(code)
    lines = []
    for (icon, label), codes in groups.items():
        if len(codes) == 1:
            lines.append(f"{icon} {codes[0]}（{label}）")
        else:
            lines.append(f"{icon} {label}：")
            lines.extend("  " + "、".join(codes[i:i+3]) for i in range(0, len(codes), 3))
    return lines
