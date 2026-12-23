"""Read-only impact of every trading restriction: did the rule avoid a loss or give up a profit.

The workbench comparison page lists each restriction of the ETF penetration strategy with the number of
times it fired and what followed. Nothing here emits an order, writes a ledger or calls a provider; it only
reads the saved account, candidate records, daily bars and the live follower's relay snapshot.

Sign convention shared by all mechanisms: ``rule_impact_cny > 0`` is a gain brought by the rule (a loss that
was avoided, or a profit that was kept), ``rule_impact_cny < 0`` is its price (profit given up, or a larger
drawdown).
"""
from collections import Counter, defaultdict
from datetime import date, datetime, time, timedelta
from decimal import Decimal, InvalidOperation
import json

from .account_v22 import CAPS, GROSS, execution_rules
from .simulator import CHINA, affordable, buy, decimal, floor_lot, moment, money, new_book, sell, shares
from .stage2 import candidate_outcomes as co
from .stage2 import market_regime
from .v22_views import cycle_index, project_cycle, read_etf_names, read_live_account
from . import red_light_skips

LIVE_START = "2026-12-07"
STANDARD_CAPITAL = Decimal("50000.00")
LOT = 100
EVAL_VERSION = "v22-capacity-shadow-net-3d"
# v2.2 exit shape used for counterfactual entries: the first touch of the target sells half, the rest
# is protected by breakeven (+0.6%) and a 1.5% retracement from the peak.
BREAKEVEN = Decimal("1.006")
DRAWDOWN = Decimal("0.015")
# Book states in which no share could have been bought at all.
UNFILLABLE_BLOCKS = frozenset({"HALTED", "MISSING_BOOK", "CROSSED_BOOK", "STALE_BOOK"})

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
LIMIT_RULES = frozenset(REGIME_RULES.values())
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
    """Freshest saved quote at or before each ``(index, etf, at)`` on the same day.

    Returns ``{index: dict(price, ask, bid, observed_at)}``. The TickFlow observation table covers the whole
    pool and is indexed by (provider, code, time); the account's own second-level quotes (``v22_quotes``,
    primary key ``(ns, event_id, etf)`` with ``quotes:<time>`` event ids) are read in a 15-minute window
    before ``at``. When both answer, the more recent observation wins and brings its ask and bid.
    """
    groups = defaultdict(list)
    for idx, code, at in items:
        groups[(code, at)].append(idx)
    keys = list(groups)
    if not keys:
        return {}
    start_of = lambda at: datetime.combine(at.date(), time.min, CHINA)
    ids = list(range(len(keys)))
    codes = [code for code, _ in keys]
    ends = [at for _, at in keys]
    found = {}
    if _has(conn, "supplier_etf_quote_observations"):
        rows = conn.execute(
            """SELECT q.k_idx, r.observed_at, r.px::text
               FROM unnest(%s::int[], %s::text[], %s::timestamptz[], %s::timestamptz[]) AS q(k_idx, code, s_at, e_at)
               CROSS JOIN LATERAL (SELECT observed_at, price_cny AS px FROM supplier_etf_quote_observations
                 WHERE provider='tickflow' AND code=q.code AND observed_at>=q.s_at AND observed_at<=q.e_at
                   AND price_cny IS NOT NULL AND price_cny>0
                 ORDER BY observed_at DESC LIMIT 1) r""",
            (ids, codes, [start_of(at) for at in ends], ends)).fetchall()
        for k, observed, px in rows:
            value = _dec(px)
            if value is not None and value > 0:
                found[k] = dict(price=value, ask=None, bid=None, observed_at=_when(observed))
    if _has(conn, "v22_quotes"):
        stamp = "%Y-%m-%dT%H:%M:%S"
        first = ["quotes:" + max(start_of(at), at - timedelta(minutes=15)).astimezone(CHINA).strftime(stamp)
                 for at in ends]
        last = ["quotes:" + (at + timedelta(seconds=1)).astimezone(CHINA).strftime(stamp) + "~" for at in ends]
        rows = conn.execute(
            """SELECT q.k_idx, r.observed_at, r.quote->>'price_cny', r.quote->>'ask1_cny', r.quote->>'bid1_cny'
               FROM unnest(%s::int[], %s::text[], %s::text[], %s::text[], %s::timestamptz[])
                    AS q(k_idx, code, w_id, e_id, e_at)
               CROSS JOIN LATERAL (SELECT observed_at, quote FROM v22_quotes
                 WHERE ns=%s AND event_id>=q.w_id AND event_id<=q.e_id AND etf=q.code AND observed_at<=q.e_at
                 ORDER BY event_id DESC LIMIT 1) r""",
            (ids, codes, first, last, ends, ns)).fetchall()
        for k, observed, px, ask, bid in rows:
            value, seen = _dec(px), _when(observed)
            if value is None or value <= 0:
                continue
            prior = found.get(k)
            if prior is None or seen >= prior["observed_at"]:
                ask, bid = _dec(ask), _dec(bid)
                found[k] = dict(price=value, ask=ask if ask and ask > 0 else None,
                                bid=bid if bid and bid > 0 else None, observed_at=seen)
    return {idx: quote for k, quote in found.items() for idx in groups[keys[k]]}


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
                      reference_price::text, features, published_at, quote_observed_at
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
    for rid, sid, etf, day, slot, selected, queued, qpos, demotion, ref, features, published, quote_at \
            in data["candidates"]:
        prior = cand.get((rid, etf))
        if prior is None or (queued and not prior["queued"]):
            cand[(rid, etf)] = dict(sector=sid, day=day, slot=slot, selected=selected, queued=queued,
                                    demotion=demotion, ref=_dec(ref), features=_json(features) or {}, at=published,
                                    quote_at=quote_at)
    in_range = lambda ts: start <= ts.date().isoformat() <= end
    events = []

    cancels = Counter()
    buy_cancels = []
    for order in state.get("orders", ()):
        if order.get("action") == "BUY" and order.get("state") == "CANCELLED":
            cancels[(order.get("closed_at"), order.get("etf"), order.get("close_reason"))] += 1
            buy_cancels.append(order)

    seen_event = set()

    # Buy orders cancelled before filling carry their own budget and quote evidence.
    for order in buy_cancels:
        reason = order.get("close_reason")
        rule_id = AUDIT_RULES.get(reason) or ORDER_ONLY_RULES.get(reason)
        if rule_id is None:
            continue
        at = moment(order.get("closed_at") or order["at"])
        if not in_range(at):
            continue
        key = (reason, at.isoformat(), order["etf"])
        if key in seen_event:
            continue
        seen_event.add(key)
        candidate = order.get("candidate") or {}
        guard = order.get("chase_guard") or {}
        block = order.get("last_block")
        detail = REASON_TEXT.get(reason, reason) + (f"（{block}）" if block else "")
        if reason == "SKIP_CHASE_DAY_HIGH" and guard.get("day_high_gain") is not None:
            detail = f"最高 {_gain(guard['day_high_gain'])} ≥ 上限 {_gain(guard.get('max_day_high_gain'))}"
        if reason == "SKIP_CHASE_DAY_GAIN" and guard.get("day_gain") is not None:
            detail = f"现价 {_gain(guard['day_gain'])} ≥ 上限 {_gain(guard.get('max_day_gain'))}"
        regime = guard.get("regime") or regimes_of(at.date().isoformat())
        guard_px = _dec(guard.get("last_price"))
        events.append(_event(
            rule_id, at, order["etf"], stage="成交前撤单", reason=reason, detail=detail, regime=regime,
            slot=candidate.get("slot") or data["slots"].get(candidate.get("report_id")), sector=candidate.get("sector"),
            ref=guard_px, fallback=_dec(candidate.get("reference_price")),
            budget=_dec(order.get("budget")), need=None if guard_px else "ask",
            unfillable=reason == "SKIP_LIMIT_UP" or (reason == "SKIP_THIN_BOOK" and block in UNFILLABLE_BLOCKS),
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
        dedup = (reason, at.isoformat(), etf)
        if dedup in seen_event:
            continue
        seen_event.add(dedup)
        report = row.get("event") if str(row.get("event") or "").startswith("octop-") else None
        info = cand.get((report, etf)) or {}
        day = at.date().isoformat()
        regime = row.get("regime") or regimes_of(day)
        if reason == "SKIP_ACCOUNT_LIMIT":
            rule_id = REGIME_RULES.get(regime, "LIMIT_RANGE_ROTATION")
        elif reason in WEAK_AUDIT_RULES:
            events.append(_event(WEAK_AUDIT_RULES[reason], at, etf, stage="持仓卖出确认", reason=reason,
                                 detail=REASON_TEXT[reason] + (f"（{row['quote_issue']}）" if row.get("quote_issue") else ""),
                                 regime=regime, slot=info.get("slot") or data["slots"].get(report), need="bid",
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
        events.append(_event(rule_id, at, etf, stage="报告期跳过", reason=reason, detail=detail, regime=regime,
                             slot=info.get("slot") or data["slots"].get(report), sector=info.get("sector"),
                             ref=None, fallback=info.get("ref") or _dec(row.get("last_price")),
                             quote_at=_when(info["quote_at"]) if info.get("quote_at") else None, need="ask",
                             unfillable=reason == "SKIP_LIMIT_UP", mechanism="ENTRY_BLOCK"))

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
        quote_at = _when(info["quote_at"]) if info.get("quote_at") else None
        if info["selected"] and not info["queued"]:
            f = info["features"]
            detail = (f"已知暴露 {_gain(f.get('known_exposure'))}，近 5 日均额 "
                      f"{(_dec(f.get('mean_amount_cny')) or Decimal(0)) / 10000:.0f} 万元，资格 {f.get('execution_eligibility')}")
            events.append(_event("PRE_ADMISSION_UNREADY", at, etf, stage="准入前未入队", reason="PRE_ADMISSION_UNREADY",
                                 detail=detail, regime=regimes_of(day), slot=info["slot"], sector=info["sector"],
                                 ref=None, fallback=info["ref"], quote_at=quote_at, need="ask", mechanism="ENTRY_BLOCK"))
        if info["queued"] and info["demotion"] and (report, etf) not in filled:
            events.append(_event("PRIORITY_DEMOTION_UNFILLED", at, etf, stage="顺位降级", reason="PRIORITY_DEMOTION",
                                 detail=f"{REASON_TEXT['PRIORITY_DEMOTION']}：{str(info['demotion']).split(':')[0]}",
                                 regime=regimes_of(day), slot=info["slot"], sector=info["sector"], ref=None,
                                 fallback=info["ref"], quote_at=quote_at, need="ask", mechanism="ENTRY_BLOCK"))

    # Holdings: who was held when a sell was withheld, and what the position did next.
    cycles = [dict(c, etf=c["etf"]) for c in state.get("closed_cycles", ())]
    cycles += [dict(p, etf=k) for k, p in state.get("positions", {}).items()]

    def fill_at(fill):
        return moment(fill.get("at") or fill.get("filled_at"))

    order_by_id = {o["id"]: o for o in state.get("orders", ()) if o.get("id")}
    for order in state.get("orders", ()):
        if order.get("action") != "BUY" and order.get("state") == "CANCELLED" \
                and order.get("close_reason") == "OVERNIGHT_REVIEW_CANCELLED":
            at = moment(order.get("closed_at") or order["at"])
            if in_range(at):
                events.append(_event("WEAK_CONFIRMATION_HOLD", at, order["etf"], stage="持仓卖出确认",
                                     reason="OVERNIGHT_REVIEW_CANCELLED", detail=REASON_TEXT["OVERNIGHT_REVIEW_CANCELLED"],
                                     regime=regimes_of(at.date().isoformat()), need="bid", mechanism="EXIT_HOLD",
                                     order_target=order.get("target")))
        if order.get("trigger_lines") == "OVERLAY" and order.get("state") == "FILLED":
            at = moment(order.get("closed_at") or order["at"])
            if not in_range(at):
                continue
            fills = [f for f in all_fills if f.get("order_id") == order["id"]]
            qty = sum(int(f["quantity"]) for f in fills)
            if qty:
                sell_px = sum(decimal(f["amount"]) for f in fills) / qty
                # What the same cycle's own base lines later sold the rest for, when they did.
                base_compare = None
                owner = next((c for c in cycles if any(f.get("order_id") == order["id"]
                                                      for f in (c.get("book") or {}).get("fills", ()))), None)
                if owner:
                    later = [f for f in owner["book"]["fills"]
                             if f.get("action") != "BUY" and f.get("order_id") != order["id"] and fill_at(f) > at
                             and (order_by_id.get(f.get("order_id")) or {}).get("trigger_lines") == "BASE"]
                    later_qty = sum(int(f["quantity"]) for f in later)
                    if later_qty:
                        base_compare = sum(decimal(f["amount"]) for f in later) / later_qty
                events.append(_event("RED_OVERLAY_SELL", at, order["etf"], stage="红灯收紧卖出", reason=order.get("reason"),
                                     detail=f"{order.get('reason')} 实际卖出 {qty} 份，均价 {sell_px:.4f}",
                                     regime=regimes_of(at.date().isoformat()), ref=sell_px, qty=qty,
                                     compare=base_compare, mechanism="EARLY_EXIT", cycle=order["id"]))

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
    # An entry refused earlier in the day that the account then made later the same day only costs the price gap.
    same_day_buys = defaultdict(list)
    for cyc in cycles:
        bought = [f for f in (cyc.get("book") or {}).get("fills", ()) if f.get("action") == "BUY"]
        bought_qty = sum(int(f["quantity"]) for f in bought)
        if bought_qty:
            same_day_buys[(cyc.get("day"), cyc["etf"])].append(
                (fill_at(bought[0]), sum(decimal(f["amount"]) for f in bought) / bought_qty, bought_qty,
                 f"v22:{cyc['etf']}:{cyc.get('day')}"))
    for event in events:
        if (event["mechanism"] != "ENTRY_BLOCK" or event.get("unfillable") or RULES[event["rule_id"]]["diagnostic"]
                or event["rule_id"] == "SKIP_ACTIVE_OR_SECTOR"):
            continue
        later = [b for b in same_day_buys.get((event["ts"].date().isoformat(), event["etf"]), ()) if b[0] > event["ts"]]
        if later:
            when, price, bought_qty, cycle_id = min(later, key=lambda b: b[0])
            event["later_buy"] = dict(at=when, price=price, qty=bought_qty, cycle=cycle_id)
    for seq, event in enumerate(events):
        event.setdefault("mechanism", RULES[event["rule_id"]]["mechanism"])
        event["name"] = names.get(event["etf"])
        event["seq"] = seq
    real_cycles = []
    for cyc in cycles:
        fills = (cyc.get("book") or {}).get("fills", ())
        bought = [f for f in fills if f.get("action") == "BUY"]
        q_buy = sum(int(f["quantity"]) for f in bought)
        if not q_buy:
            continue
        b_buy = sum(decimal(f["amount"]) + decimal(f.get("fee") or 0) for f in bought)
        real_cycles.append(dict(
            etf=cyc["etf"], sector=cyc.get("sector"), open_at=fill_at(bought[0]),
            close_at=moment(cyc["closed_at"]) if cyc.get("closed_at") else None,
            q_buy=q_buy, b_buy=b_buy, cost=_dec(cyc.get("cost")) or b_buy / q_buy,
            sells=[f for f in fills if f.get("action") != "BUY"]))
    buy_orders = []
    for o in state.get("orders", ()):
        if o.get("action") != "BUY":
            continue
        opened = moment(o["at"])
        closed = moment(o["closed_at"]) if o.get("closed_at") else (None if o.get("state") == "PENDING" else opened)
        buy_orders.append(dict(
            etf=o["etf"], sector=(o.get("candidate") or {}).get("sector"),
            budget=_dec(o.get("budget")) or Decimal(0), open_at=opened, close_at=closed))
    return events, capital, real_cycles, buy_orders


def _entry_outcome(ref, day, etf, days, bars, *, budget=None, exec_rules=None):
    """What buying ``budget`` at ``ref`` and following the v2.2 exits over the next three sessions returned.

    The first touch of +2.2% sells half, the rest exits at the breakeven line (+0.6%) or a 1.5% retracement
    from the peak; -2.0% sells everything; a bar covering both lines is ``BOTH`` (daily data cannot order them).
    Costs come from the account's execution rules.
    """
    ref = _dec(ref)
    budget = _dec(budget) or Decimal("10000.00")
    rules = exec_rules or GROSS
    if ref is None or ref <= 0:
        return dict(status="NO_REF", verdict="PENDING")
    avail = []
    for later in co.sessions_after(days, day):
        if later not in bars:
            break
        if etf not in bars[later]:
            return dict(status="NO_BAR", verdict="PENDING")
        avail.append((later, bars[later][etf]))
    if not avail:
        return dict(status="PENDING", verdict="PENDING")
    result = dict(status="COMPLETE", touch_first=None, t1=Decimal(avail[0][1]["close"]) / ref - 1, eval_return=None,
                  impact=None, amount=budget, verdict="PENDING")
    quantity = affordable(budget, rules, ref, LOT)
    if quantity <= 0:
        return dict(result, touch_first="UNFILLABLE", impact=Decimal("0.00"), verdict="NEUTRAL")
    book = new_book(rules)
    book["cash"] = str(budget + Decimal("1000.00"))
    buy(book, rules, quantity, ref, date.fromisoformat(day), date.fromisoformat(avail[0][0]))
    up, down, floor_px = ref * (1 + co.TARGET), ref * (1 + co.STOP), ref * BREAKEVEN
    peak, trail, reduced, touch, last_sell_day = ref, None, False, None, None

    def sell_out(count, price, when):
        nonlocal last_sell_day
        if count > 0:
            sell(book, rules, count, price, date.fromisoformat(when))
            last_sell_day = when

    for index, (when, raw) in enumerate(avail, 1):
        o, h, l, c = (Decimal(raw[key]) for key in ("open", "high", "low", "close"))
        if shares(book) <= 0:
            break
        if not reduced:
            if o <= down:
                sell_out(shares(book), o, when)
                touch = "STOP"
                break
            if o < up and h >= up and l <= down:
                return dict(result, status="COMPLETE", touch_first="BOTH", exit_day=when, impact=Decimal("0.00"),
                            verdict="NEUTRAL")
            if o >= up or h >= up:
                touch = "TARGET"
                sale_px = o if o >= up else up
                half = floor_lot(Decimal(shares(book)) / 2, LOT)
                if half <= 0:
                    sell_out(shares(book), sale_px, when)
                    break
                sell_out(half, sale_px, when)
                reduced = True
                start = o if o >= up else h
                trail = max(floor_px, start * (1 - DRAWDOWN))
                if o >= up and l <= trail:
                    sell_out(shares(book), trail, when)
                    break
                peak = max(peak, h, start)
                trail = max(floor_px, peak * (1 - DRAWDOWN))
                if c <= trail:
                    sell_out(shares(book), trail, when)
                    break
            elif l <= down:
                sell_out(shares(book), down, when)
                touch = "STOP"
                break
        else:
            if o <= trail:
                sell_out(shares(book), o, when)
                break
            peak = max(peak, o)
            trail = max(trail, floor_px, peak * (1 - DRAWDOWN))
            if l <= trail:
                sell_out(shares(book), trail, when)
                break
            peak = max(peak, h)
            trail = max(trail, floor_px, peak * (1 - DRAWDOWN))
            if c <= trail:
                sell_out(shares(book), trail, when)
                break
        if shares(book) > 0 and index >= co.SESSIONS:
            sell_out(shares(book), c, when)
            touch = touch or "TIMEOUT"
            break
    if shares(book) > 0:
        if not reduced:
            return dict(result, status="PARTIAL")
        sell_out(shares(book), Decimal(avail[-1][1]["close"]), avail[-1][0])
    profit = money(Decimal(book["realized"]))
    return dict(result, touch_first=touch or "TIMEOUT", exit_day=last_sell_day, eval_return=profit / budget,
                impact=-profit, verdict=_signed_verdict(-profit))


def _signed_verdict(impact):
    if impact is None:
        return "PENDING"
    return "AVOIDED_RISK" if impact > 0 else "MISSED_PROFIT" if impact < 0 else "NEUTRAL"


def _evaluate(event, days, bars, capital, regimes_of, rules=None):
    mech = event["mechanism"]
    day = event["ts"].date().isoformat()
    rules = rules or GROSS
    out = dict(t1=None, eval_return=None, touch_first=None, exit_day=None, impact=None, amount=None,
               verdict="PENDING", compare=None)
    if mech == "ENTRY_BLOCK":
        ref = event["ref"] or event["fallback"]
        event["ref"] = ref
        budget = event["budget"] or _standard_budget(capital, event["regime"] or regimes_of(day))
        later_buy = event.get("later_buy")
        if event.get("unfillable"):
            later = co.sessions_after(days, day, 1)
            bar = (bars.get(later[0]) or {}).get(event["etf"]) if later else None
            t1 = Decimal(bar["close"]) / ref - 1 if bar and ref and ref > 0 else None
            out.update(t1=t1, touch_first="UNFILLABLE", amount=budget, impact=Decimal("0.00"), verdict="NEUTRAL")
        elif later_buy and ref and ref > 0:
            est = ref * (1 + (_dec(getattr(rules, "slippage_bps", None)) or Decimal(0)) / 10000)
            diff = money((est - later_buy["price"]) * later_buy["qty"])
            ret = later_buy["price"] / est - 1
            out.update(t1=ret, eval_return=ret, touch_first="SAME_DAY_BOUGHT", compare=later_buy["price"],
                       amount=money(est * later_buy["qty"]), impact=diff, verdict=_signed_verdict(diff))
        else:
            res = _entry_outcome(ref, day, event["etf"], days, bars, budget=budget, exec_rules=rules)
            out.update(t1=res.get("t1"), eval_return=res.get("eval_return"), touch_first=res.get("touch_first"),
                       exit_day=res.get("exit_day"), amount=res.get("amount") or budget,
                       impact=res.get("impact"), verdict=res["verdict"])
    elif mech == "LIVE_SKIP":
        profit, pct = event["profit"], event["return_pct"]
        out.update(t1=None if pct is None else pct / 100, eval_return=None if pct is None else pct / 100,
                   amount=event["amount"])
        if profit is not None:
            out["impact"] = -money(profit)
            out["verdict"] = _signed_verdict(out["impact"])
    elif mech == "EARLY_EXIT":
        compare = event.get("compare")
        if compare is None:
            later = co.sessions_after(days, day, 1)
            bar = (bars.get(later[0]) or {}).get(event["etf"]) if later else None
            compare = Decimal(bar["close"]) if bar else None
        if compare is not None and event["ref"]:
            out.update(compare=compare, t1=compare / event["ref"] - 1, eval_return=compare / event["ref"] - 1,
                       amount=money(event["ref"] * event["qty"]),
                       impact=money((event["ref"] - compare) * event["qty"]))
            out["verdict"] = _signed_verdict(out["impact"])
    else:  # EXIT_HOLD
        block, after, qty = event.get("ref"), event.get("compare"), event.get("qty") or 0
        if block and after:
            out.update(compare=after, t1=after / block - 1, eval_return=after / block - 1,
                       amount=money(block * qty), impact=money((after - block) * qty))
            out["verdict"] = _signed_verdict(out["impact"])
    return out


def _fill_at(fill):
    return moment(fill.get("at") or fill.get("filled_at"))


def _active_real(real_cycles, at):
    active = []
    for pos in real_cycles:
        if pos["open_at"] <= at and (pos["close_at"] is None or at < pos["close_at"]):
            sold = sum(int(f["quantity"]) for f in pos["sells"] if _fill_at(f) <= at)
            rem = pos["q_buy"] - sold
            if rem > 0:
                active.append(dict(pos, q_rem=rem, basis_rem=pos["b_buy"] * rem / pos["q_buy"]))
    return active


def _active_pending_buys(buy_orders, at, held_etfs):
    return [o for o in buy_orders
            if o["open_at"] <= at and (o["close_at"] is None or at < o["close_at"]) and o["etf"] not in held_etfs]


def _held_portfolio_return(active_real, at, end_day, held_quotes, bars):
    """Value-weighted return of the holdings actually held at ``at`` through ``end_day`` close."""
    if not active_real or not end_day:
        return None
    cutoff = datetime.combine(date.fromisoformat(end_day), time(15, 5), CHINA)
    start_val, end_val = Decimal(0), Decimal(0)
    for pos in active_real:
        px0 = held_quotes.get((pos["etf"], at)) or pos["cost"]
        sells_win = [f for f in pos["sells"] if at < _fill_at(f) <= cutoff]
        raw_sold = sum(int(f["quantity"]) for f in sells_win)
        proceeds = sum((decimal(f["amount"]) - decimal(f.get("fee") or 0) for f in sells_win), Decimal(0))
        if raw_sold > pos["q_rem"] > 0:
            proceeds = proceeds * pos["q_rem"] / raw_sold
        left = pos["q_rem"] - min(pos["q_rem"], raw_sold)
        mark = Decimal(0)
        if left > 0:
            bar = (bars.get(end_day) or {}).get(pos["etf"])
            if not bar:
                return None
            mark = Decimal(bar["close"]) * left
        start_val += px0 * pos["q_rem"]
        end_val += proceeds + mark
    return (end_val / start_val - 1) if start_val > 0 else None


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

        events, capital, real_cycles, buy_orders = _collect(data, start, end, days, regimes_of)
        exec_rules = execution_rules(data["state"])
        lookups = [(i, e["etf"], e["ts"]) for i, e in enumerate(events) if e.get("need")]
        held_keys = {}
        for event in events:
            if event["rule_id"] not in LIMIT_RULES:
                continue
            at = event["ts"]
            for pos in _active_real(real_cycles, at):
                pair = (pos["etf"], at)
                if pair not in held_keys:
                    idx = len(events) + len(held_keys)
                    held_keys[pair] = idx
                    lookups.append((idx, pos["etf"], at))
        prices = _batch_prices(conn, ledger.ns, lookups)
    for i, event in enumerate(events):
        quote = prices.get(i)
        if not quote or event.get("ref"):
            continue
        if event.get("need") == "bid":
            event["ref"] = quote["bid"] or quote["price"]
        elif event.get("quote_at") is None or quote["observed_at"] >= event["quote_at"]:
            event["ref"] = quote["ask"] or quote["price"]
    held_quotes = {}
    for pair, idx in held_keys.items():
        quote = prices.get(idx)
        if quote:
            held_quotes[pair] = quote["bid"] or quote["price"]
    closed = set(co.closed_days(days, now))
    needed = sorted({d for e in events for d in co.sessions_after(days, e["ts"].date().isoformat()) if d in closed})
    codes = {e["etf"] for e in events} | {p["etf"] for p in real_cycles}
    bars = co.load_bars(ledger, needed, codes) if needed else {}

    max_slots, max_ratio = CAPS["BULL_OFFENSE"]
    min_room = capital * Decimal("0.10")
    max_single = capital * Decimal("0.25")
    bull_unit = money(min(capital * max_ratio / max_slots, max_single))
    shadow_slots = []
    rows = []
    for event in sorted(events, key=lambda e: (e["ts"], e["seq"])):
        day = event["ts"].date().isoformat()
        at = event["ts"]
        capacity_full = False
        if event["rule_id"] in LIMIT_RULES:
            active_real = _active_real(real_cycles, at)
            real_etfs = {p["etf"] for p in active_real}
            shadow_slots = [slot for slot in shadow_slots
                            if (slot["close_at"] is None or slot["close_at"] > at) and slot["etf"] not in real_etfs]
            same_day = next((slot for slot in shadow_slots if slot["etf"] == event["etf"] and slot["open_day"] == day),
                            None)
            if same_day is not None:
                event["budget"] = same_day["budget"]
                res = _evaluate(event, days, bars, capital, regimes_of, exec_rules)
            else:
                pending = _active_pending_buys(buy_orders, at, real_etfs)
                used_slots = len(active_real) + len(pending) + len(shadow_slots)
                used_cap = (sum((p["basis_rem"] for p in active_real), Decimal(0))
                            + sum((o["budget"] for o in pending), Decimal(0))
                            + sum((slot["budget"] for slot in shadow_slots), Decimal(0)))
                room = capital * max_ratio - used_cap
                cash_left = capital - used_cap
                occ_etfs = real_etfs | {o["etf"] for o in pending} | {slot["etf"] for slot in shadow_slots}
                occ_sectors = ({p["sector"] for p in active_real if p.get("sector")}
                               | {o["sector"] for o in pending if o.get("sector")}
                               | {slot["sector"] for slot in shadow_slots if slot.get("sector")})
                fits = (event["rule_id"] != "LIMIT_BULL_OFFENSE" and used_slots < max_slots and room >= min_room
                        and cash_left > 0 and event["etf"] not in occ_etfs
                        and (not event["sector_id"] or event["sector_id"] not in occ_sectors))
                if fits:
                    alloc = money(min(bull_unit, max_single, room, cash_left))
                    event["budget"] = alloc
                    res = _evaluate(event, days, bars, capital, regimes_of, exec_rules)
                    if res["touch_first"] != "UNFILLABLE":
                        if event.get("later_buy"):
                            close_at = event["later_buy"]["at"]
                        elif res.get("exit_day"):
                            close_at = datetime.combine(date.fromisoformat(res["exit_day"]), time(15, 0), CHINA)
                        else:
                            close_at = None
                        shadow_slots.append(dict(etf=event["etf"], sector=event["sector_id"], budget=alloc,
                                                 open_day=day, close_at=close_at))
                else:
                    capacity_full = True
                    event["budget"] = bull_unit
                    res = _evaluate(event, days, bars, capital, regimes_of, exec_rules)
                    if not event.get("later_buy") and res["verdict"] != "PENDING":
                        held_ret = _held_portfolio_return(active_real, at, res.get("exit_day"), held_quotes, bars)
                        if res["touch_first"] in ("BOTH", "UNFILLABLE"):
                            event["detail"] += "；封顶满额（候选" + ("同日双触" if res["touch_first"] == "BOTH" else "不可成交") + "）"
                            res.update(touch_first="CAPACITY_FULL", eval_return=None, impact=Decimal("0.00"),
                                       verdict="NEUTRAL")
                        elif held_ret is not None and res["eval_return"] is not None:
                            cand_ret = res["eval_return"]
                            excess = cand_ret - held_ret
                            swap_impact = -money(bull_unit * excess)
                            event["detail"] += f"；封顶满额对照同期在持 {_gain(held_ret)}（候选 {_gain(cand_ret)}）"
                            res.update(touch_first="CAPACITY_FULL", eval_return=excess, impact=swap_impact,
                                       amount=bull_unit, verdict=_signed_verdict(swap_impact))
        else:
            res = _evaluate(event, days, bars, capital, regimes_of, exec_rules)
        rule = RULES[event["rule_id"]]
        rows.append(dict(
            rule_id=event["rule_id"], category=rule["category"], mechanism=event["mechanism"], trade_date=day,
            at=event["ts"].isoformat(), slot=event["slot"], etf=event["etf"], name=event.get("name"),
            sector_id=event["sector_id"], regime=event["regime"], stage=event["stage"], reason=event["reason"],
            detail=event["detail"], ref_price=_text(event["ref"]), compare_price=_text(res["compare"]),
            t1_return=_text(res["t1"], Decimal("0.000001")), eval_return=_text(res["eval_return"], Decimal("0.000001")),
            touch_first=res["touch_first"], budget_or_amount_cny=_text(res["amount"]),
            rule_impact_cny=_text(res["impact"]), verdict=res["verdict"], cycle_id=event.get("cycle"),
            _impact=res["impact"], _t1=res["t1"], _eval=res["eval_return"], _capacity_full=capacity_full))
    # One count per target per day: a rule that fires on the same ETF every round is one decision.
    # Candidates blocked past the 5-slot / 90% ceiling are swap comparisons against actual holdings and never
    # add to the regime-limit net impact.
    seen_rule, seen_entry, bull_daily = set(), set(), Counter()
    for row in rows:
        target = row["cycle_id"] or row["etf"]
        key = (row["rule_id"], row["trade_date"], target)
        overflow = row["rule_id"] in ("LIMIT_BEAR_DEFENSE", "LIMIT_RANGE_ROTATION") and row["_capacity_full"]
        if overflow:
            row["dedup_primary"] = False
            row["_entry_primary"] = False
            continue
        is_primary = key not in seen_rule
        seen_rule.add(key)
        if row["rule_id"] == "LIMIT_BULL_OFFENSE" and is_primary:
            if bull_daily[row["trade_date"]] >= max_slots:
                is_primary = False
            else:
                bull_daily[row["trade_date"]] += 1
        row["dedup_primary"] = is_primary
        entry_key = (row["trade_date"], row["etf"])
        row["_entry_primary"] = (row["mechanism"] == "ENTRY_BLOCK" and not RULES[row["rule_id"]]["diagnostic"]
                                 and entry_key not in seen_entry)
        if row["mechanism"] == "ENTRY_BLOCK" and not RULES[row["rule_id"]]["diagnostic"]:
            seen_entry.add(entry_key)
    summary = []
    for rule in CATALOG:
        mine = [r for r in rows if r["rule_id"] == rule["rule_id"]]
        primary = [r for r in mine if r["dedup_primary"]]
        count = Counter(r["verdict"] for r in primary)
        decided = count["AVOIDED_RISK"] + count["MISSED_PROFIT"] + count["NEUTRAL"]
        priced = [r for r in primary if r["_impact"] is not None]
        impact = sum((r["_impact"] for r in priced), Decimal(0))
        verdict = None if not priced else _signed_verdict(money(impact))
        summary.append(dict(
            rule, triggers=len(mine), unique_targets=len(primary), decided=decided,
            positive_count=count["AVOIDED_RISK"], negative_count=count["MISSED_PROFIT"], neutral_count=count["NEUTRAL"],
            pending_count=count["PENDING"],
            positive_rate=_text(Decimal(count["AVOIDED_RISK"]) / decided, Decimal("0.0001")) if decided else None,
            mean_t1_return=_mean([r["_t1"] for r in primary]), mean_eval_return=_mean([r["_eval"] for r in primary]),
            net_impact_cny=_text(money(impact)), verdict=verdict))

    counted = [r for r in rows if not RULES[r["rule_id"]]["diagnostic"]]
    primary_counted = [r for r in counted if (r["_entry_primary"] if r["mechanism"] == "ENTRY_BLOCK" else r["dedup_primary"])]
    count = Counter(r["verdict"] for r in primary_counted)

    def net(selected):
        return money(sum((r["_impact"] for r in selected if r["_impact"] is not None), Decimal(0)))

    entry = net([r for r in counted if r["_entry_primary"]])
    exit_ = net([r for r in counted if r["dedup_primary"] and r["mechanism"] in ("EARLY_EXIT", "EXIT_HOLD")])
    live = net([r for r in counted if r["dedup_primary"] and r["mechanism"] == "LIVE_SKIP"])
    totals = dict(
        catalog_rules=len(CATALOG), active_rules=sum(1 for s in summary if s["triggers"]), triggers=len(counted),
        unique_triggers=len(primary_counted),
        decided=count["AVOIDED_RISK"] + count["MISSED_PROFIT"] + count["NEUTRAL"],
        positive_count=count["AVOIDED_RISK"], negative_count=count["MISSED_PROFIT"], neutral_count=count["NEUTRAL"],
        pending_count=count["PENDING"], entry_net_impact_cny=str(entry), exit_net_impact_cny=str(exit_),
        live_net_impact_cny=str(live), total_net_impact_cny=str(entry + exit_ + live))
    for row in rows:
        for key in ("_impact", "_t1", "_eval", "_entry_primary", "_capacity_full"):
            row.pop(key)
    rows.sort(key=lambda r: r["at"], reverse=True)
    return dict(observed_at=now.isoformat(), range=dict(start=start, end=end), label_version=EVAL_VERSION,
                sim_capital=str(capital), categories=[dict(id=i, label=l) for i, l in CATEGORIES], totals=totals,
                rules=summary, events=rows)
