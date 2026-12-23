"""Read-only impact of every trading restriction: did the rule avoid a loss or give up a profit.

The workbench comparison page lists each restriction of the ETF penetration strategy with the number of
times it fired and what followed. Nothing here emits an order, writes a ledger or calls a provider; it only
reads the saved account, candidate records, daily bars and the live follower's relay snapshot.

Sign convention shared by all mechanisms: ``rule_impact_cny > 0`` is a gain brought by the rule (a loss that
was avoided, or a profit that was kept), ``rule_impact_cny < 0`` is its price (profit given up, or a larger
drawdown).
"""
from collections import Counter, defaultdict
from datetime import datetime, time
from decimal import Decimal, InvalidOperation
import json

from .account_v22 import CAPS
from .simulator import CHINA, decimal, moment, money
from .stage2 import candidate_outcomes as co
from .stage2 import market_regime
from .v22_views import cycle_index, project_cycle, read_etf_names, read_live_account
from . import red_light_skips

LIVE_START = "2026-12-07"
STANDARD_CAPITAL = Decimal("50000.00")
LOT = 100

CATEGORIES = (
    ("RED_LIGHT", "红灯风控"),
    ("REGIME_TREND", "档位与禁追高"),
    ("SELECTION_ADMISSION", "选基准入与去重"),
    ("BOOK_EXECUTION", "盘口与价格带"),
    ("EXIT_AND_LIVE", "持仓卖出与实盘"),
)
CATEGORY_LABELS = dict(CATEGORIES)


def _rule(rule_id, category, name, condition, mechanism, diagnostic=False):
    return dict(rule_id=rule_id, category=category, category_label=CATEGORY_LABELS[category], name=name,
                condition=condition, mechanism=mechanism, diagnostic=diagnostic)


CATALOG = (
    _rule("RED_EARLY_BLOCK", "RED_LIGHT", "红灯早午盘禁买与中途撤单",
          "09:35 / 10:35 / 13:05 红灯期间候选不入队；14:05 前亮红灯撤销全部待买单并清空队列（SKIP_INTRADAY_SYS_RISK）",
          "ENTRY_BLOCK"),
    _rule("RED_LATE_LIVE_SKIP", "RED_LIGHT", "红灯尾盘模拟买、实盘永久不跟",
          "14:05 / 14:30 红灯期间模拟放行开仓并标 sys_risk_at_open，实盘跟单永久跳过该周期", "LIVE_SKIP"),
    _rule("RED_OVERLAY_SELL", "RED_LIGHT", "红灯持仓保护线收紧卖出",
          "红灯期间当日可卖持仓按自身与低一档中更紧的保本、止盈、回撤线提前减仓或清仓（trigger_lines=OVERLAY）",
          "EARLY_EXIT"),
    _rule("LIMIT_RANGE_ROTATION", "REGIME_TREND", "震荡档持仓数量与仓位上限",
          "震荡轮动档最多 3 只持仓加待买、总仓位 ≤70% 本金、剩余额度 ≥10%（SKIP_ACCOUNT_LIMIT）", "ENTRY_BLOCK"),
    _rule("LIMIT_BEAR_DEFENSE", "REGIME_TREND", "弱势档持仓数量与仓位上限",
          "弱势防御档最多 2 只持仓加待买、总仓位 ≤40% 本金、剩余额度 ≥10%（SKIP_ACCOUNT_LIMIT）", "ENTRY_BLOCK"),
    _rule("LIMIT_BULL_OFFENSE", "REGIME_TREND", "强势档持仓数量与仓位上限",
          "强势进攻档最多 5 只持仓加待买、总仓位 ≤90% 本金、剩余额度 ≥10%（SKIP_ACCOUNT_LIMIT）", "ENTRY_BLOCK"),
    _rule("RANGE_NON_BULLISH_DAILY", "REGIME_TREND", "震荡档日线非多头过滤",
          "震荡档要求参考价 > MA20 且 MA20 不下行，否则跳过（SKIP_NON_BULLISH_DAILY_IN_RANGE）", "ENTRY_BLOCK"),
    _rule("CHASE_DAY_GAIN", "REGIME_TREND", "弱势/震荡档当日涨幅禁追高",
          "弱势档当日涨幅 ≥2.5%、震荡档 ≥2.0% 跳过或成交前撤单（SKIP_CHASE_DAY_GAIN）", "ENTRY_BLOCK"),
    _rule("CHASE_DAY_HIGH", "REGIME_TREND", "震荡档日内最高涨幅禁追高",
          "震荡档日内最高涨幅曾达 ≥2.0% 跳过或成交前撤单，防冲高回落（SKIP_CHASE_DAY_HIGH）", "ENTRY_BLOCK"),
    _rule("PRE_ADMISSION_UNREADY", "SELECTION_ADMISSION", "AI 明选但配对或准入未就绪",
          "AI 明选 ETF 因已知暴露 <15%、近 5 日均额 <500 万元或产品准入未就绪而未入队列", "ENTRY_BLOCK"),
    _rule("PRIORITY_DEMOTION_UNFILLED", "SELECTION_ADMISSION", "顺位一致性降级致未成交（诊断）",
          "priority-demotion-v1 将未给顺位、缺理由、理由矛盾或载体偏弱的板块降到队尾，且该轮最终未成交；与其他规则样本重叠，单列诊断",
          "ENTRY_BLOCK", True),
    _rule("SECTOR_LOWER_RANK", "SELECTION_ADMISSION", "同板块仅取首选代表 ETF",
          "同板块多只候选按已知暴露度、成交额排序只留第 1 名，次选跳过且首选被拒不替补（SECTOR_LOWER_RANK）",
          "ENTRY_BLOCK"),
    _rule("SKIP_ACTIVE_OR_SECTOR", "SELECTION_ADMISSION", "单标的与同板块不重复开仓",
          "该 ETF 已有持仓或在途订单（SKIP_ACTIVE），或该开仓板块已有持仓或待买单（SECTOR_OCCUPIED）", "ENTRY_BLOCK"),
    _rule("STOP_COOLDOWN_TODAY", "SELECTION_ADMISSION", "硬止损当日冷却禁买",
          "触发硬止损当日及清仓成交当日禁止回购同一 ETF，满足一次性豁免条件除外（SKIP_STOPPED_TODAY）", "ENTRY_BLOCK"),
    _rule("DATA_AND_FEED_SAFETY", "SELECTION_ADMISSION", "资料核验、报告时效与行情异常停买",
          "产品资料未核验、缺备用波动率、开仓事实不达标、方向不符、报告早于上次平仓或行情连续失败暂停开仓",
          "ENTRY_BLOCK"),
    _rule("PRICE_DEVIATION_CANCEL", "BOOK_EXECUTION", "ATR 买入价格带偏离撤单",
          "撮合报价最新价超出冻结参考价 [−0.25×ATR, +0.35×ATR] 价格带立即撤单（SKIP_PRICE_DEVIATION）", "ENTRY_BLOCK"),
    _rule("THIN_BOOK_CANCEL", "BOOK_EXECUTION", "盘口深度不足、宽价差与陈旧盘口撤单",
          "卖一总挂单 <20,000 元、价差 >0.25%、缺盘口、交叉盘、陈旧盘口或停牌，重试 3 次后撤单（SKIP_THIN_BOOK）",
          "ENTRY_BLOCK"),
    _rule("LIMIT_UP_OR_CUTOFF_CANCEL", "BOOK_EXECUTION", "涨停无卖盘、方向撤回与收盘前截止",
          "涨停无卖一、板块转弱或退潮撤回待买、新报告覆盖候补、预算不足 100 份或 14:55 停止开仓", "ENTRY_BLOCK"),
    _rule("WEAK_CONFIRMATION_HOLD", "EXIT_AND_LIVE", "AI 转弱卖出的时段与量价确认限制",
          "09:35 首轮不确认转弱；现价未跌破 VWAP 或昨收、行情超时不确认；尾盘站稳均价清零弱日；隔夜卖单走强复核撤单",
          "EXIT_HOLD"),
    _rule("T0_LOCK_WEAK_HOLD", "EXIT_AND_LIVE", "T+1 交收限制买入当日转弱卖出",
          "买入当日份额处于 T+1 锁定期，出现转弱不计数且当日不可卖出（SKIP_WEAK_T0_LOCKED）", "EXIT_HOLD"),
    _rule("LIVE_LINK_AND_FUSE_SKIP", "EXIT_AND_LIVE", "实盘跟单其他门禁未跟周期核对",
          "实盘启用日之后开仓的非红灯模拟周期，因链路、心跳、开盘对账、人工撤单锁定或保险丝等原因未进入实盘",
          "LIVE_SKIP"),
)
RULES = {row["rule_id"]: row for row in CATALOG}

AUDIT_RULES = {
    "SKIP_INTRADAY_SYS_RISK": "RED_EARLY_BLOCK",
    "SKIP_NON_BULLISH_DAILY_IN_RANGE": "RANGE_NON_BULLISH_DAILY",
    "SKIP_CHASE_DAY_GAIN": "CHASE_DAY_GAIN",
    "SKIP_CHASE_DAY_HIGH": "CHASE_DAY_HIGH",
    "SECTOR_LOWER_RANK": "SECTOR_LOWER_RANK",
    "SKIP_ACTIVE": "SKIP_ACTIVE_OR_SECTOR",
    "SECTOR_OCCUPIED": "SKIP_ACTIVE_OR_SECTOR",
    "SKIP_STOPPED_TODAY": "STOP_COOLDOWN_TODAY",
    "SKIP_UNVERIFIED": "DATA_AND_FEED_SAFETY",
    "SKIP_UNCONFIGURED_ATR_FALLBACK": "DATA_AND_FEED_SAFETY",
    "SKIP_ENTRY_FACTS": "DATA_AND_FEED_SAFETY",
    "SKIP_DIRECTION": "DATA_AND_FEED_SAFETY",
    "SKIP_STALE_REPORT": "DATA_AND_FEED_SAFETY",
    "SKIP_FEED_PAUSED": "DATA_AND_FEED_SAFETY",
    "SKIP_PRICE_DEVIATION": "PRICE_DEVIATION_CANCEL",
    "SKIP_THIN_BOOK": "THIN_BOOK_CANCEL",
    "SKIP_LIMIT_UP": "LIMIT_UP_OR_CUTOFF_CANCEL",
    "ENTRY_WITHDRAWN": "LIMIT_UP_OR_CUTOFF_CANCEL",
    "SUPERSEDED_REPORT": "LIMIT_UP_OR_CUTOFF_CANCEL",
    "SKIP_ENTRY_CUTOFF": "LIMIT_UP_OR_CUTOFF_CANCEL",
}
# Reasons that only count when they cancelled a buy order (the same words also describe sells).
ORDER_ONLY_RULES = {"BELOW_TRADING_UNIT": "LIMIT_UP_OR_CUTOFF_CANCEL", "NEXT_TRADING_DAY_UNKNOWN": "LIMIT_UP_OR_CUTOFF_CANCEL"}
WEAK_AUDIT_RULES = {
    "SKIP_WEAK_MORNING_SLOT": "WEAK_CONFIRMATION_HOLD",
    "SKIP_WEAK_ABOVE_VWAP": "WEAK_CONFIRMATION_HOLD",
    "SKIP_WEAK_ABOVE_PREV_CLOSE": "WEAK_CONFIRMATION_HOLD",
    "SKIP_WEAK_QUOTE_UNAVAILABLE": "WEAK_CONFIRMATION_HOLD",
    "WEAK_CLEARED_LATE_REPAIR": "WEAK_CONFIRMATION_HOLD",
    "SKIP_WEAK_T0_LOCKED": "T0_LOCK_WEAK_HOLD",
}
REGIME_RULES = {"RANGE_ROTATION": "LIMIT_RANGE_ROTATION", "BEAR_DEFENSE": "LIMIT_BEAR_DEFENSE",
                "BULL_OFFENSE": "LIMIT_BULL_OFFENSE"}
REASON_TEXT = {
    "SKIP_INTRADAY_SYS_RISK": "盘中红灯，暂停开仓", "SKIP_ACCOUNT_LIMIT": "持仓名额或本金占用上限已满",
    "SKIP_NON_BULLISH_DAILY_IN_RANGE": "震荡档日线趋势未达标", "SKIP_CHASE_DAY_GAIN": "当日涨幅触及上限",
    "SKIP_CHASE_DAY_HIGH": "日内最高涨幅触及上限", "SECTOR_LOWER_RANK": "同板块次选，仅取首选",
    "SKIP_ACTIVE": "该 ETF 已有持仓或在途订单", "SECTOR_OCCUPIED": "该板块已有持仓或待买单",
    "SKIP_STOPPED_TODAY": "今日止损后禁止回购", "SKIP_UNVERIFIED": "ETF 资料未通过核验",
    "SKIP_UNCONFIGURED_ATR_FALLBACK": "缺少备用波动率参数", "SKIP_ENTRY_FACTS": "开仓数据缺失或未达标",
    "SKIP_DIRECTION": "板块方向不符合开仓条件", "SKIP_STALE_REPORT": "研判早于上次平仓",
    "SKIP_FEED_PAUSED": "行情异常，暂停买入", "SKIP_PRICE_DEVIATION": "价格超出买入价格带",
    "SKIP_THIN_BOOK": "盘口流动性不足", "SKIP_LIMIT_UP": "涨停无卖盘", "ENTRY_WITHDRAWN": "板块转弱或退潮，撤回待买",
    "SUPERSEDED_REPORT": "被新报告覆盖的候补", "SKIP_ENTRY_CUTOFF": "已过开仓时限",
    "BELOW_TRADING_UNIT": "预算不足一手", "NEXT_TRADING_DAY_UNKNOWN": "下一交易日未知",
    "SKIP_WEAK_MORNING_SLOT": "早盘首轮不确认转弱", "SKIP_WEAK_ABOVE_VWAP": "未跌破日内均价，暂未确认转弱",
    "SKIP_WEAK_ABOVE_PREV_CLOSE": "未跌破昨收，暂未确认转弱", "SKIP_WEAK_QUOTE_UNAVAILABLE": "行情不可用，暂未确认转弱",
    "WEAK_CLEARED_LATE_REPAIR": "尾盘修复，清零转弱日", "SKIP_WEAK_T0_LOCKED": "今日买入，T+1 限制卖出",
    "OVERNIGHT_REVIEW_CANCELLED": "隔夜复核走强，撤销卖单", "PRE_ADMISSION_UNREADY": "明选 ETF 配对或准入未就绪",
    "PRIORITY_DEMOTION": "顺位降级后未成交",
}
EXIT_HOLD_REASONS = set(WEAK_AUDIT_RULES) | {"OVERNIGHT_REVIEW_CANCELLED"}


def _dec(value):
    try:
        return Decimal(str(value)) if value not in (None, "") else None
    except (InvalidOperation, ValueError):
        return None


def _json(value):
    return json.loads(value) if isinstance(value, (str, bytes)) else value


def _text(value, quant=None):
    if value is None:
        return None
    return str(value.quantize(quant)) if quant is not None else str(value)


def _gain(value):
    value = _dec(value)
    return "—" if value is None else f"{value * 100:+.2f}%"


def _when(value):
    return value.astimezone(CHINA) if isinstance(value, datetime) else moment(value)


def _has(conn, table):
    return conn.execute("SELECT to_regclass(%s)", (table,)).fetchone()[0] is not None


def _calendar_days(calendar):
    return {d.isoformat() if hasattr(d, "isoformat") else str(d) for d in (calendar or ())}


def _standard_budget(capital, regime):
    limit, ratio = CAPS.get(regime) or CAPS["RANGE_ROTATION"]
    return money(min(capital * ratio / limit, capital * Decimal("0.25")))


def _batch_prices(conn, ns, items):
    """Latest saved ETF price at or before each ``(index, etf, at)`` on the same day: ``{index: Decimal}``.

    The TickFlow observation table covers the whole pool all day and is indexed by (provider, code, time),
    so it answers first. The account's own quotes exist only while a position or order is live; one range
    read fills what the observations miss.
    """
    groups = defaultdict(list)
    for idx, code, at in items:
        groups[(code, at)].append(idx)
    keys = list(groups)
    resolved = {}
    start_of = lambda at: datetime.combine(at.date(), time.min, CHINA)
    if keys and _has(conn, "supplier_etf_quote_observations"):
        rows = conn.execute(
            """SELECT q.k_idx, r.px::text
               FROM unnest(%s::int[], %s::text[], %s::timestamptz[], %s::timestamptz[]) AS q(k_idx, code, s_at, e_at)
               CROSS JOIN LATERAL (SELECT price_cny AS px FROM supplier_etf_quote_observations
                 WHERE provider='tickflow' AND code=q.code AND observed_at>=q.s_at AND observed_at<=q.e_at
                   AND price_cny IS NOT NULL AND price_cny>0
                 ORDER BY observed_at DESC LIMIT 1) r""",
            (list(range(len(keys))), [code for code, _ in keys], [start_of(at) for _, at in keys],
             [at for _, at in keys])).fetchall()
        for k, px in rows:
            value = _dec(px)
            if value is not None and value > 0:
                resolved[k] = value
    remaining = [(k, code, at) for k, (code, at) in enumerate(keys) if k not in resolved]
    if remaining and _has(conn, "v22_quotes"):
        by_code = defaultdict(list)
        low = min(start_of(at) for _, _, at in remaining)
        high = max(at for _, _, at in remaining)
        for code, observed, px in conn.execute(
                """SELECT etf, observed_at, quote->>'price_cny' FROM v22_quotes
                   WHERE ns=%s AND etf=ANY(%s) AND observed_at>=%s AND observed_at<=%s
                     AND (quote->>'price_cny') IS NOT NULL AND ((quote->>'price_cny')::numeric)>0
                   ORDER BY observed_at""",
                (ns, sorted({code for _, code, _ in remaining}), low, high)).fetchall():
            value = _dec(px)
            if value is not None and value > 0:
                by_code[code].append((_when(observed), value))
        for k, code, at in remaining:
            floor = start_of(at)
            hit = next((v for obs, v in reversed(by_code.get(code, ())) if floor <= obs <= at), None)
            if hit is not None:
                resolved[k] = hit
    return {idx: value for k, value in resolved.items() for idx in groups[keys[k]]}


def _load(conn, ns, start, end, now, day_set):
    state = read_live_account(conn, ns) or {}
    names = read_etf_names(conn, ns, now) if state else {}
    skips, follow, held = {}, {}, set()
    if _has(conn, "qmt_live_snapshots"):
        row = conn.execute("SELECT body FROM qmt_live_snapshots WHERE ns=%s ORDER BY snapshot_at DESC LIMIT 1",
                           (ns,)).fetchone()
        body = _json(row[0]) if row else {}
        skips = body.get("skipped_cycles") if isinstance(body.get("skipped_cycles"), dict) else {}
        follow = body.get("follow_cycles") if isinstance(body.get("follow_cycles"), dict) else {}
        held = {p.get("symbol") for p in body.get("strategy_positions") or () if isinstance(p, dict)}
    buys = defaultdict(list)
    if _has(conn, "actual_trades"):
        for (raw,) in conn.execute("SELECT body FROM actual_trades WHERE ns=%s", (ns,)).fetchall():
            body = _json(raw)
            if body.get("side") == "BUY":
                buys[body.get("etf")].append(str(body.get("executed_at") or "")[:10])
    days = set(day_set)
    if _has(conn, "supplier_trade_calendar"):
        days |= {d.isoformat() for (d,) in conn.execute(
            "SELECT DISTINCT cal_date FROM supplier_trade_calendar WHERE exchange='SSE' AND is_open").fetchall()}
    series = market_regime.stored_series(conn) if _has(conn, "supplier_market_batches") else {}
    candidates = []
    if _has(conn, "candidate_scores"):
        candidates = conn.execute(
            """SELECT report_id, sector_id, etf, trade_date::text, slot, selected, queued, queue_position, demotion,
                      reference_price::text, features, published_at
               FROM candidate_scores WHERE ns=%s AND engine='AI' AND trade_date BETWEEN %s AND %s""",
            (ns, start, end)).fetchall()
    slots = {}
    if _has(conn, "round_tasks"):
        slots = dict(conn.execute("SELECT report_id, slot FROM round_tasks WHERE ns=%s AND report_id IS NOT NULL",
                                  (ns,)).fetchall())
    return dict(state=state, names=names, skips=skips, follow=follow, held=held, buys=buys, days=sorted(days),
                series=series, candidates=candidates, slots=slots)


def _event(rule_id, at, etf, *, stage, reason, detail, regime=None, slot=None, sector=None, ref=None, fallback=None,
           budget=None, need=None, cycle=None, **extra):
    return dict(rule_id=rule_id, ts=at, etf=etf, stage=stage, reason=reason, detail=detail, regime=regime, slot=slot,
                sector_id=sector, ref=ref, fallback=fallback, budget=budget, need=need, cycle=cycle, **extra)


def _collect(data, start, end, days, regimes_of):
    state, names = data["state"], data["names"]
    capital = decimal(state["capital"]) if state.get("capital") else STANDARD_CAPITAL
    cand = {}
    for rid, sid, etf, day, slot, selected, queued, qpos, demotion, ref, features, published in data["candidates"]:
        prior = cand.get((rid, etf))
        if prior is None or (queued and not prior["queued"]):
            cand[(rid, etf)] = dict(sector=sid, day=day, slot=slot, selected=selected, queued=queued,
                                    demotion=demotion, ref=_dec(ref), features=_json(features) or {}, at=published)
    in_range = lambda ts: start <= ts.date().isoformat() <= end
    events = []

    cancels = Counter()
    buy_cancels = []
    for order in state.get("orders", ()):
        if order.get("action") == "BUY" and order.get("state") == "CANCELLED":
            cancels[(order.get("closed_at"), order.get("etf"), order.get("close_reason"))] += 1
            buy_cancels.append(order)

    # Buy orders cancelled before filling carry their own budget and quote evidence.
    for order in buy_cancels:
        reason = order.get("close_reason")
        rule_id = AUDIT_RULES.get(reason) or ORDER_ONLY_RULES.get(reason)
        if rule_id is None:
            continue
        at = moment(order.get("closed_at") or order["at"])
        if not in_range(at):
            continue
        candidate = order.get("candidate") or {}
        guard = order.get("chase_guard") or {}
        block = order.get("last_block")
        detail = REASON_TEXT.get(reason, reason) + (f"（{block}）" if block else "")
        if reason == "SKIP_CHASE_DAY_HIGH" and guard.get("day_high_gain") is not None:
            detail = f"最高 {_gain(guard['day_high_gain'])} ≥ 上限 {_gain(guard.get('max_day_high_gain'))}"
        if reason == "SKIP_CHASE_DAY_GAIN" and guard.get("day_gain") is not None:
            detail = f"现价 {_gain(guard['day_gain'])} ≥ 上限 {_gain(guard.get('max_day_gain'))}"
        regime = guard.get("regime") or regimes_of(at.date().isoformat())
        events.append(_event(
            rule_id, at, order["etf"], stage="成交前撤单", reason=reason, detail=detail, regime=regime,
            slot=candidate.get("slot") or data["slots"].get(candidate.get("report_id")), sector=candidate.get("sector"),
            ref=_dec(guard.get("last_price")), fallback=_dec(candidate.get("reference_price")),
            budget=_dec(order.get("budget")), need=None if _dec(guard.get("last_price")) else "ref",
            mechanism="ENTRY_BLOCK"))

    for row in state.get("audit", ()):
        reason, etf = row.get("reason"), row.get("etf")
        key = (row.get("published_at"), etf, reason)
        if cancels.get(key):
            cancels[key] -= 1
            continue
        if not etf:
            continue
        at = moment(row.get("published_at") or row.get("data_at"))
        if not in_range(at):
            continue
        report = row.get("event") if str(row.get("event") or "").startswith("octop-") else None
        info = cand.get((report, etf)) or {}
        day = at.date().isoformat()
        regime = row.get("regime") or regimes_of(day)
        if reason == "SKIP_ACCOUNT_LIMIT":
            rule_id = REGIME_RULES.get(regime, "LIMIT_RANGE_ROTATION")
        elif reason in WEAK_AUDIT_RULES:
            events.append(_event(WEAK_AUDIT_RULES[reason], at, etf, stage="持仓卖出确认", reason=reason,
                                 detail=REASON_TEXT[reason] + (f"（{row['quote_issue']}）" if row.get("quote_issue") else ""),
                                 regime=regime, slot=info.get("slot") or data["slots"].get(report), need="block",
                                 mechanism="EXIT_HOLD"))
            continue
        else:
            rule_id = AUDIT_RULES.get(reason)
        if rule_id is None:
            continue
        detail = REASON_TEXT.get(reason, reason)
        if reason == "SKIP_CHASE_DAY_HIGH" and row.get("day_high_gain") is not None:
            detail = f"最高 {_gain(row['day_high_gain'])} ≥ 上限 {_gain(row.get('max_day_high_gain'))}（现价 {_gain(row.get('day_gain'))}）"
        elif reason == "SKIP_CHASE_DAY_GAIN" and row.get("day_gain") is not None:
            detail = f"当日涨幅 {_gain(row['day_gain'])} ≥ 上限 {_gain(row.get('max_day_gain'))}"
        elif reason == "SKIP_ACCOUNT_LIMIT":
            detail = f"{REASON_TEXT[reason]}（{regime}）"
        ref = info.get("ref") or _dec(row.get("last_price"))
        events.append(_event(rule_id, at, etf, stage="报告期跳过", reason=reason, detail=detail, regime=regime,
                             slot=info.get("slot") or data["slots"].get(report), sector=info.get("sector"), ref=ref,
                             need=None if ref else "ref", mechanism="ENTRY_BLOCK"))

    # Every fill the account holds: its own list plus the books of open and closed cycles.
    order_reports = {o["id"]: (o.get("candidate") or {}).get("report_id") or str(o["id"]).partition(":")[0]
                     for o in state.get("orders", ()) if o.get("id")}
    all_fills, seen_fill = [], set()

    def add_fill(fill, etf=None):
        key = (fill.get("order_id"), fill.get("at") or fill.get("filled_at"), fill.get("quantity"), fill.get("amount"))
        if key not in seen_fill:
            seen_fill.add(key)
            all_fills.append(dict(fill, etf=fill.get("etf") or etf))

    for fill in state.get("fills", ()):
        add_fill(fill)
    for cyc in state.get("closed_cycles", ()):
        for fill in (cyc.get("book") or {}).get("fills", ()):
            add_fill(fill, cyc.get("etf"))
    for code, pos in state.get("positions", {}).items():
        for fill in (pos.get("book") or {}).get("fills", ()):
            add_fill(fill, code)
    filled = {(order_reports.get(f["order_id"], str(f["order_id"]).partition(":")[0]), f.get("etf"))
              for f in all_fills if f.get("action") == "BUY" and f.get("order_id")}
    filled |= {(order_reports.get(o["id"]), o.get("etf")) for o in state.get("orders", ())
               if o.get("action") == "BUY" and o.get("state") == "FILLED" and o.get("id")}
    for (report, etf), info in cand.items():
        at = _when(info["at"]) if info.get("at") else None
        if at is None or not in_range(at):
            continue
        day = at.date().isoformat()
        if info["selected"] and not info["queued"]:
            f = info["features"]
            detail = (f"已知暴露 {_gain(f.get('known_exposure'))}，近 5 日均额 "
                      f"{(_dec(f.get('mean_amount_cny')) or Decimal(0)) / 10000:.0f} 万元，资格 {f.get('execution_eligibility')}")
            events.append(_event("PRE_ADMISSION_UNREADY", at, etf, stage="准入前未入队", reason="PRE_ADMISSION_UNREADY",
                                 detail=detail, regime=regimes_of(day), slot=info["slot"], sector=info["sector"],
                                 ref=info["ref"], need=None if info["ref"] else "ref", mechanism="ENTRY_BLOCK"))
        if info["queued"] and info["demotion"] and (report, etf) not in filled:
            events.append(_event("PRIORITY_DEMOTION_UNFILLED", at, etf, stage="顺位降级", reason="PRIORITY_DEMOTION",
                                 detail=f"{REASON_TEXT['PRIORITY_DEMOTION']}：{str(info['demotion']).split(':')[0]}",
                                 regime=regimes_of(day), slot=info["slot"], sector=info["sector"], ref=info["ref"],
                                 need=None if info["ref"] else "ref", mechanism="ENTRY_BLOCK"))

    # Holdings: who was held when a sell was withheld, and what the position did next.
    cycles = [dict(c, etf=c["etf"]) for c in state.get("closed_cycles", ())]
    cycles += [dict(p, etf=k) for k, p in state.get("positions", {}).items()]

    def fill_at(fill):
        return moment(fill.get("at") or fill.get("filled_at"))

    for order in state.get("orders", ()):
        if order.get("action") != "BUY" and order.get("state") == "CANCELLED" \
                and order.get("close_reason") == "OVERNIGHT_REVIEW_CANCELLED":
            at = moment(order.get("closed_at") or order["at"])
            if in_range(at):
                events.append(_event("WEAK_CONFIRMATION_HOLD", at, order["etf"], stage="持仓卖出确认",
                                     reason="OVERNIGHT_REVIEW_CANCELLED", detail=REASON_TEXT["OVERNIGHT_REVIEW_CANCELLED"],
                                     regime=regimes_of(at.date().isoformat()), need="block", mechanism="EXIT_HOLD",
                                     order_target=order.get("target")))
        if order.get("trigger_lines") == "OVERLAY" and order.get("state") == "FILLED":
            at = moment(order.get("closed_at") or order["at"])
            if not in_range(at):
                continue
            fills = [f for f in all_fills if f.get("order_id") == order["id"]]
            qty = sum(int(f["quantity"]) for f in fills)
            if qty:
                sell_px = sum(decimal(f["amount"]) for f in fills) / qty
                events.append(_event("RED_OVERLAY_SELL", at, order["etf"], stage="红灯收紧卖出", reason=order.get("reason"),
                                     detail=f"{order.get('reason')} 实际卖出 {qty} 份，均价 {sell_px:.4f}",
                                     regime=regimes_of(at.date().isoformat()), ref=sell_px, qty=qty,
                                     mechanism="EARLY_EXIT", cycle=order["id"]))

    for event in events:
        if event["mechanism"] != "EXIT_HOLD":
            continue
        at, etf = event["ts"], event["etf"]
        for cyc in cycles:
            fills = (cyc.get("book") or {}).get("fills", ())
            bought = [f for f in fills if f.get("action") == "BUY"]
            if cyc["etf"] != etf or not bought:
                continue
            opened = fill_at(bought[0])
            closed = moment(cyc["closed_at"]) if cyc.get("closed_at") else None
            if opened <= at and (closed is None or at <= closed):
                break
        else:
            event["need"] = None
            continue
        sells_before = [f for f in fills if f.get("action") != "BUY" and fill_at(f) <= at]
        sells_after = [f for f in fills if f.get("action") != "BUY" and fill_at(f) > at]
        remaining = sum(int(f["quantity"]) for f in bought) - sum(int(f["quantity"]) for f in sells_before)
        if event.get("order_target"):
            qty = int(event["order_target"])
        elif any(f.get("action") == "REDUCE" for f in sells_before) or remaining < 2 * LOT:
            qty = remaining
        else:
            qty = remaining // 2 // LOT * LOT
        after = None
        if sells_after:
            after = sum(decimal(f["amount"]) for f in sells_after) / sum(int(f["quantity"]) for f in sells_after)
        elif not cyc.get("closed_at"):
            after = _dec(((state.get("quotes") or {}).get(etf) or {}).get("price_cny"))
        event.update(qty=max(qty, 0), compare=after, cycle=f"v22:{etf}:{cyc['day']}")

    # Simulated cycles whose live counterpart did not buy.
    sim_capital = capital
    first_buys = data["buys"]
    followed = set(data["follow"])
    at_now = moment(state["last_event_at"]) if state.get("last_event_at") else None
    for key, code, opened, position in cycle_index(state) if state else ():
        if "book" not in position:
            continue
        opened_at = moment(opened)
        if not in_range(opened_at):
            continue
        red = position.get("sys_risk_at_open") is True
        if red:
            rule_id = "RED_LATE_LIVE_SKIP"
        elif (opened_at.date().isoformat() >= LIVE_START and key not in followed and code not in data["held"]
              and not any(d >= opened_at.date().isoformat() for d in first_buys.get(code, ()))):
            rule_id = "LIVE_LINK_AND_FUSE_SKIP"
        else:
            continue
        identifier = f"{key}:{position['closed_at']}" if position.get("closed_at") else key
        row = red_light_skips._row(project_cycle(state, identifier, at_now or opened_at, days, names),
                                   capital, data["skips"].get(key))
        profit = _dec(row["live"]["profit"]) if row["live"].get("profit") is not None else _dec(row["sim"]["profit"])
        detail = ("红灯期间入场，实盘永久跳过" if red else "实盘链路未跟单")
        detail += "；" + ("已平仓" if row["status"] == "CLOSED" else "持有中，按最新采样价浮动盈亏")
        events.append(_event(rule_id, opened_at, code, stage="实盘未跟", reason="SKIP_INTRADAY_SYS_RISK" if red else "LIVE_NOT_FOLLOWED",
                             detail=detail, regime=position.get("regime"), sector=position.get("sector"),
                             ref=_dec(row["sim"]["price"]), cycle=key, mechanism="LIVE_SKIP", profit=profit,
                             return_pct=_dec(row["sim"]["return_pct"]),
                             amount=_dec(row["live"]["amount"]) or _dec(row["sim"]["entry_cost"])))
    for event in events:
        event.setdefault("mechanism", RULES[event["rule_id"]]["mechanism"])
        event["name"] = names.get(event["etf"])
    return events, capital


def _entry_outcome(ref, day, etf, days, bars):
    ref = _dec(ref)
    if ref is None or ref <= 0:
        return dict(status="NO_REF", verdict="PENDING")
    avail = []
    for later in co.sessions_after(days, day):
        if later not in bars:
            break
        if etf not in bars[later]:
            return dict(status="NO_BAR", verdict="PENDING")
        avail.append(bars[later][etf])
    if not avail:
        return dict(status="PENDING", verdict="PENDING")
    out = co.label(ref, avail)
    touch = out.get("touch_first")
    result = dict(status="COMPLETE" if touch else "PARTIAL", touch_first=touch, t1=out.get("r_t1_close"),
                  eval_return=None)
    if touch in ("TARGET", "STOP"):
        bar = avail[out["touch_session"] - 1]
        opened = Decimal(bar["open"]) / ref - 1
        result["eval_return"] = max(opened, co.TARGET) if touch == "TARGET" else min(opened, co.STOP)
    elif touch == "BOTH":
        result["eval_return"] = Decimal(avail[out["touch_session"] - 1]["close"]) / ref - 1
    elif touch == "TIMEOUT":
        result["eval_return"] = out["r_last_close"]
    value = result["eval_return"]
    if touch == "STOP" or (touch == "TIMEOUT" and value < 0):
        result["verdict"] = "AVOIDED_RISK"
    elif touch == "TARGET" or (touch == "TIMEOUT" and value > 0):
        result["verdict"] = "MISSED_PROFIT"
    elif touch in ("BOTH", "TIMEOUT"):
        result["verdict"] = "NEUTRAL"
    else:
        result["verdict"] = "PENDING"
    return result


def _signed_verdict(impact):
    if impact is None:
        return "PENDING"
    return "AVOIDED_RISK" if impact > 0 else "MISSED_PROFIT" if impact < 0 else "NEUTRAL"


def _evaluate(event, days, bars, capital, regimes_of):
    mech = event["mechanism"]
    day = event["ts"].date().isoformat()
    out = dict(t1=None, eval_return=None, touch_first=None, impact=None, amount=None, verdict="PENDING", compare=None)
    if mech == "ENTRY_BLOCK":
        ref = event["ref"] or event["fallback"]
        event["ref"] = ref
        res = _entry_outcome(ref, day, event["etf"], days, bars)
        budget = event["budget"] or _standard_budget(capital, event["regime"] or regimes_of(day))
        out.update(t1=res.get("t1"), eval_return=res.get("eval_return"), touch_first=res.get("touch_first"),
                   amount=budget, verdict=res["verdict"])
        if res.get("eval_return") is not None:
            out["impact"] = -money(budget * res["eval_return"])
    elif mech == "LIVE_SKIP":
        profit, pct = event["profit"], event["return_pct"]
        out.update(t1=None if pct is None else pct / 100, eval_return=None if pct is None else pct / 100,
                   amount=event["amount"])
        if profit is not None:
            out["impact"] = -money(profit)
            out["verdict"] = _signed_verdict(out["impact"])
    elif mech == "EARLY_EXIT":
        later = co.sessions_after(days, day, 1)
        bar = (bars.get(later[0]) or {}).get(event["etf"]) if later else None
        if bar and event["ref"]:
            close = Decimal(bar["close"])
            out.update(compare=close, t1=close / event["ref"] - 1, eval_return=close / event["ref"] - 1,
                       amount=money(event["ref"] * event["qty"]),
                       impact=money((event["ref"] - close) * event["qty"]))
            out["verdict"] = _signed_verdict(out["impact"])
    else:  # EXIT_HOLD
        block, after, qty = event.get("ref"), event.get("compare"), event.get("qty") or 0
        if block and after:
            out.update(compare=after, t1=after / block - 1, eval_return=after / block - 1,
                       amount=money(block * qty), impact=money((after - block) * qty))
            out["verdict"] = _signed_verdict(out["impact"])
    return out


def _mean(values):
    values = [v for v in values if v is not None]
    return _text(sum(values) / len(values), Decimal("0.000001")) if values else None


def read(ledger, calendar, query="", *, now=None):
    now = now or datetime.now(CHINA)
    start, end = co._dates(co._range(query), now.date())
    day_set = _calendar_days(calendar)
    with ledger._connect() as conn, conn.transaction():
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        data = _load(conn, ledger.ns, start, end, now, day_set)
        days = data["days"]
        cache = {}

        def regimes_of(day):
            if day not in cache:
                before = [d for d in days if d < day]
                cache[day] = (market_regime.classify(data["series"], before[-1], "DUAL")["market_regime"]
                              if before and data["series"] else "RANGE_ROTATION")
            return cache[day]

        events, capital = _collect(data, start, end, days, regimes_of)
        lookups = [(i, e["etf"], e["ts"]) for i, e in enumerate(events) if e.get("need")]
        prices = _batch_prices(conn, ledger.ns, lookups)
    for i, event in enumerate(events):
        if i in prices:
            event["ref"] = event["ref"] or prices[i]
    closed = set(co.closed_days(days, now))
    needed = sorted({d for e in events for d in co.sessions_after(days, e["ts"].date().isoformat()) if d in closed})
    bars = co.load_bars(ledger, needed, {e["etf"] for e in events}) if needed else {}

    rows = []
    for event in sorted(events, key=lambda e: e["ts"]):
        res = _evaluate(event, days, bars, capital, regimes_of)
        rule = RULES[event["rule_id"]]
        day = event["ts"].date().isoformat()
        rows.append(dict(
            rule_id=event["rule_id"], category=rule["category"], mechanism=event["mechanism"], trade_date=day,
            at=event["ts"].isoformat(), slot=event["slot"], etf=event["etf"], name=event.get("name"),
            sector_id=event["sector_id"], regime=event["regime"], stage=event["stage"], reason=event["reason"],
            detail=event["detail"], ref_price=_text(event["ref"]), compare_price=_text(res["compare"]),
            t1_return=_text(res["t1"], Decimal("0.000001")), eval_return=_text(res["eval_return"], Decimal("0.000001")),
            touch_first=res["touch_first"], budget_or_amount_cny=_text(res["amount"]),
            rule_impact_cny=_text(res["impact"]), verdict=res["verdict"], cycle_id=event.get("cycle"),
            _impact=res["impact"], _t1=res["t1"], _eval=res["eval_return"]))
    # One count per target per day: a rule that fires on the same ETF every round is one decision.
    seen_rule, seen_entry = set(), set()
    for row in rows:
        target = row["cycle_id"] or row["etf"]
        key = (row["rule_id"], row["trade_date"], target)
        row["dedup_primary"] = key not in seen_rule
        seen_rule.add(key)
        entry_key = (row["trade_date"], row["etf"])
        row["_entry_primary"] = (row["mechanism"] == "ENTRY_BLOCK" and not RULES[row["rule_id"]]["diagnostic"]
                                 and entry_key not in seen_entry)
        if row["mechanism"] == "ENTRY_BLOCK" and not RULES[row["rule_id"]]["diagnostic"]:
            seen_entry.add(entry_key)

    summary = []
    for rule in CATALOG:
        mine = [r for r in rows if r["rule_id"] == rule["rule_id"]]
        primary = [r for r in mine if r["dedup_primary"]]
        count = Counter(r["verdict"] for r in mine)
        decided = count["AVOIDED_RISK"] + count["MISSED_PROFIT"] + count["NEUTRAL"]
        impact = sum((r["_impact"] for r in primary if r["_impact"] is not None), Decimal(0))
        priced = [r for r in primary if r["_impact"] is not None]
        verdict = None if not priced else _signed_verdict(money(impact))
        summary.append(dict(
            rule, triggers=len(mine), unique_targets=len(primary), decided=decided,
            positive_count=count["AVOIDED_RISK"], negative_count=count["MISSED_PROFIT"], neutral_count=count["NEUTRAL"],
            pending_count=count["PENDING"],
            positive_rate=_text(Decimal(count["AVOIDED_RISK"]) / decided, Decimal("0.0001")) if decided else None,
            mean_t1_return=_mean([r["_t1"] for r in mine]), mean_eval_return=_mean([r["_eval"] for r in mine]),
            net_impact_cny=_text(money(impact)), verdict=verdict))

    counted = [r for r in rows if not RULES[r["rule_id"]]["diagnostic"]]
    count = Counter(r["verdict"] for r in counted)

    def net(selected):
        return money(sum((r["_impact"] for r in selected if r["_impact"] is not None), Decimal(0)))

    entry = net([r for r in counted if r["_entry_primary"]])
    exit_ = net([r for r in counted if r["dedup_primary"] and r["mechanism"] in ("EARLY_EXIT", "EXIT_HOLD")])
    live = net([r for r in counted if r["dedup_primary"] and r["mechanism"] == "LIVE_SKIP"])
    totals = dict(
        catalog_rules=len(CATALOG), active_rules=sum(1 for s in summary if s["triggers"]), triggers=len(counted),
        decided=count["AVOIDED_RISK"] + count["MISSED_PROFIT"] + count["NEUTRAL"],
        positive_count=count["AVOIDED_RISK"], negative_count=count["MISSED_PROFIT"], neutral_count=count["NEUTRAL"],
        pending_count=count["PENDING"], entry_net_impact_cny=str(entry), exit_net_impact_cny=str(exit_),
        live_net_impact_cny=str(live), total_net_impact_cny=str(entry + exit_ + live))
    for row in rows:
        for key in ("_impact", "_t1", "_eval", "_entry_primary"):
            row.pop(key)
    rows.sort(key=lambda r: r["at"], reverse=True)
    return dict(observed_at=now.isoformat(), range=dict(start=start, end=end), label_version=co.LABEL_VERSION,
                sim_capital=str(capital), categories=[dict(id=i, label=l) for i, l in CATEGORIES], totals=totals,
                rules=summary, events=rows)
