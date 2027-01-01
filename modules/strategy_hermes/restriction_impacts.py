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
from hashlib import sha256
from . import rule_dimensions as dims

_results = dims.SnapshotCache()

from .account_v22 import CAPS, GROSS, execution_rules
from . import ratchet_v22 as exits
from .simulator import CHINA, affordable, buy, decimal, floor_lot, moment, money, new_book, sell, shares
from .stage2 import candidate_outcomes as co
from .stage2 import market_regime
from .stage2.product_admission import price_limit_ratio
from .v22_views import cycle_index, project_cycle, read_etf_names, read_live_account
from . import red_light_skips

LIVE_START = "2026-12-07"
STANDARD_CAPITAL = Decimal("50000.00")
LOT = 100
EVAL_VERSION = "restriction-impact-v8"
ATR_LAG_DAYS = 2
# Sessions after max_days that the strong-trend exemption of the time exit can extend a holding by.
ATR_EXEMPT_DAYS = 2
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
MECHANISMS = (
    ("ENTRY_BLOCK", "入场拦截与撤单"),
    ("EARLY_EXIT", "红灯保护线早卖"),
    ("EXIT_HOLD", "转弱确认与T+1缓卖"),
    ("LIVE_SKIP", "实盘门禁未跟单"),
)


def _rule(rule_id, category, name, condition, mechanism, diagnostic=False):
    return dict(rule_id=rule_id, category=category, category_label=CATEGORY_LABELS[category], name=name,
                condition=condition, mechanism=mechanism, diagnostic=diagnostic)


CATALOG = (
    _rule("RED_EARLY_BLOCK", "RED_LIGHT", "盘中红灯禁买与中途撤单",
          "红灯期间禁买轮次（v225 起全五轮；v224 及以前为 09:35 / 10:35 / 13:05 三轮）候选不入队，亮红灯撤销待买单并清空队列（SKIP_INTRADAY_SYS_RISK）",
          "ENTRY_BLOCK"),
    _rule("RED_LATE_LIVE_SKIP", "RED_LIGHT", "红灯尾盘双轨未跟（历史双轨）",
          "v224 及以前 14:05 / 14:30 红灯期间模拟开仓并标 sys_risk_at_open、实盘跳过；v225 起已合并为全五轮统一禁买", "LIVE_SKIP"),
    _rule("RED_OVERLAY_SELL", "RED_LIGHT", "红灯持仓保护线收紧卖出",
          "红灯期间当日可卖持仓按自身与低一档中更紧的保本、止盈、回撤线提前减仓或清仓（trigger_lines=OVERLAY）",
          "EARLY_EXIT"),
    _rule("LIMIT_RANGE_ROTATION", "REGIME_TREND", "震荡档持仓数量与仓位上限",
          "震荡轮动档按持仓加待买席位、总仓及单只上限控制，剩余额度须达本金 10%（SKIP_ACCOUNT_LIMIT）", "ENTRY_BLOCK"),
    _rule("LIMIT_BEAR_DEFENSE", "REGIME_TREND", "弱势档持仓数量与仓位上限",
          "弱势防御档按持仓加待买席位、总仓及单只上限控制，剩余额度须达本金 10%（SKIP_ACCOUNT_LIMIT）", "ENTRY_BLOCK"),
    _rule("LIMIT_BULL_OFFENSE", "REGIME_TREND", "强势档持仓数量与仓位上限",
          "强势进攻档按持仓加待买席位、总仓及单只上限控制，剩余额度须达本金 10%（SKIP_ACCOUNT_LIMIT）", "ENTRY_BLOCK"),
    _rule("RANGE_NON_BULLISH_DAILY", "REGIME_TREND", "震荡档日线非多头过滤",
          "震荡档要求参考价 > MA20 且 MA20 不下行，否则跳过（SKIP_NON_BULLISH_DAILY_IN_RANGE）", "ENTRY_BLOCK"),
    _rule("CHASE_DAY_GAIN", "REGIME_TREND", "当日涨幅禁追高",
          "当日涨幅达到对应档位启用的上限时，跳过或成交前撤单（SKIP_CHASE_DAY_GAIN）", "ENTRY_BLOCK"),
    _rule("CHASE_DAY_HIGH", "REGIME_TREND", "日内最高涨幅禁追高",
          "日内最高涨幅达到对应档位启用的上限时，跳过或成交前撤单，防冲高回落（SKIP_CHASE_DAY_HIGH）", "ENTRY_BLOCK"),
    _rule("PRE_ADMISSION_UNREADY", "SELECTION_ADMISSION", "AI 明选但配对或准入未就绪",
          "AI 明选 ETF 因已知暴露 <15%、近 5 日均额 <500 万元或产品准入未就绪而未入队列", "ENTRY_BLOCK"),
    _rule("PRIORITY_DEMOTION_UNFILLED", "SELECTION_ADMISSION", "顺位一致性降级致未成交（诊断）",
          "priority-demotion-v1 将未给顺位、缺理由、理由矛盾或载体偏弱的板块降到队尾，且该轮最终未成交（全天五轮诊断，已剔除同板块次选与在持重复并按当档席位上限封顶）；与其他规则样本重叠，单列诊断",
          "ENTRY_BLOCK", True),
    _rule("PRIORITY_DEMOTION_BLOCK", "SELECTION_ADMISSION", "顺位一致性硬拦截（v226）",
          "按勾选原因拦截，命中严格检查的档位或轮次时拦截所有顺位降级与回退候选",
          "ENTRY_BLOCK"),
    _rule("SKIP_ADD_EXTREME_PANIC", "RED_LIGHT", "极端恐慌闸门拦截低位企稳加仓（v226）",
          "分批低位企稳加仓时，上涨家数占比低于下限或跌停家数达到上限即拦截或撤单",
          "ENTRY_BLOCK"),
    _rule("T0_CLOSE_RECOVERED_CANCELLED", "EXIT_AND_LIVE", "T+0 收盘站回止损线上方解锁（v226）",
          "14:55 截止时现价高于含缓冲的止损线，且满足所设均价条件，撤销 T+0 硬止损挂单并恢复日内高点记录",
          "EXIT_HOLD"),
    _rule("SUPERSEDED_BY_STAGED_ADD", "EXIT_AND_LIVE", "分批加仓摊薄后撤销 T+0 止损挂单（v226）",
          "v226 第二批加仓成交摊薄成本后，若现价高于重算后的止损线，自动撤销在途 T+0 WAIT_T1 硬止损挂单",
          "EXIT_HOLD"),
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
          "撮合报价最新价超出冻结参考价按上下界 ATR 倍数计算的价格带立即撤单（SKIP_PRICE_DEVIATION）", "ENTRY_BLOCK"),
    _rule("THIN_BOOK_CANCEL", "BOOK_EXECUTION", "盘口深度不足、宽价差与陈旧盘口撤单",
          "卖一总挂单 <20,000 元、价差 >0.25%、缺盘口、交叉盘、陈旧盘口或停牌，重试 3 次后撤单（SKIP_THIN_BOOK）",
          "ENTRY_BLOCK"),
    _rule("LIMIT_UP_OR_CUTOFF_CANCEL", "BOOK_EXECUTION", "涨停无卖盘、方向撤回与收盘前截止",
          "涨停无卖一、板块转弱或退潮撤回待买、新报告覆盖候补、预算不足 100 份或 14:55 停止开仓", "ENTRY_BLOCK"),
    _rule("WEAK_CONFIRMATION_HOLD", "EXIT_AND_LIVE", "AI 转弱卖出的时段与量价确认限制",
          "按首轮开关、均价或昨收条件确认转弱，行情超时暂不确认，按所选尾盘轮次检查修复",
          "EXIT_HOLD"),
    _rule("T0_LOCK_WEAK_HOLD", "EXIT_AND_LIVE", "T+1 交收限制买入当日转弱卖出",
          "买入当日份额处于 T+1 锁定期，出现转弱不计数且当日不可卖出（SKIP_WEAK_T0_LOCKED）", "EXIT_HOLD"),
    _rule("LIVE_LINK_AND_FUSE_SKIP", "EXIT_AND_LIVE", "实盘跟单其他门禁未跟周期核对",
          "实盘启用日之后开仓的非红灯模拟周期，因链路、心跳、开盘对账、人工撤单锁定或保险丝等原因未进入实盘",
          "LIVE_SKIP"),
    _rule("ENTRY_ANCHOR_CAP", "BOOK_EXECUTION", "首仓锚价封顶保护（3.5.1）",
          "首仓卖一高于按最小价位向下取整的锚价允许上限时进入等待或拦截；早盘与盘中独立配置，滑点单独计成本",
          "ENTRY_BLOCK"),
    _rule("ENTRY_WAIT_RECOVERY", "BOOK_EXECUTION", "首仓超价等待回带确认（3.5.1）",
          "超价后按独立绝对到期时钟等待卖一回带，并以独立新盘口连续确认后进入撮合，超时释放预占",
          "ENTRY_BLOCK"),
    _rule("ENTRY_HIGH_VWAP", "BOOK_EXECUTION", "首仓高位偏离均价观察（3.5.1 诊断）",
          "锚价偏离已知 VWAP 叠加日高特征仅作观察记录，首期禁止服务端开启执行模式",
          "ENTRY_BLOCK", True),
    _rule("ENTRY_PULSE_SUPPORT", "BOOK_EXECUTION", "首仓量价脉冲支撑观察（3.5.1 诊断）",
          "记录 30/60/180 秒量价、成分与资金字段证据仅作观察，首期禁止服务端开启执行模式",
          "ENTRY_BLOCK", True),
    _rule("FOLLOW_BASE_POSITION", "EXIT_AND_LIVE", "实盘跟单底仓防孤立保护（只读）",
          "仅在策略首仓实成且自有持仓 >0 时允许第二批补仓；零底仓终结为 SKIP_NO_BASE_POSITION",
          "LIVE_SKIP"),
    _rule("FOLLOW_TRANCHE_LIMIT", "EXIT_AND_LIVE", "实盘跟单分批独立授权上限（只读）",
          "第二批补仓上限独立按 sim_add*k 计算，首仓部分成交缺口不结转至第二笔；首同步多批阻断",
          "LIVE_SKIP"),
    _rule("FOLLOW_CANCEL_PENDING", "EXIT_AND_LIVE", "实盘跟单撤单在途挂起重审（只读）",
          "首仓撤单在途时持久化 WAIT_BASE_FINAL 挂起补仓，待终态回执到达后再重审一次",
          "LIVE_SKIP"),
)
RULES = {row["rule_id"]: row for row in CATALOG}

AUDIT_RULES = {
    "SKIP_INTRADAY_SYS_RISK": "RED_EARLY_BLOCK",
    "SKIP_ADD_EXTREME_PANIC": "SKIP_ADD_EXTREME_PANIC",
    "SKIP_PRIORITY_NOT_GIVEN": "PRIORITY_DEMOTION_BLOCK",
    "SKIP_RATIONALE_CONTRADICTION": "PRIORITY_DEMOTION_BLOCK",
    "SKIP_CARRIER_DIVERGENT": "PRIORITY_DEMOTION_BLOCK",
    "SKIP_PRIORITY_DEMOTED": "PRIORITY_DEMOTION_BLOCK",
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
    "SKIP_PRIORITY_NOT_GIVEN": "未给出明确买入顺位，硬拦截",
    "SKIP_RATIONALE_CONTRADICTION": "买入顺位理由存在矛盾词，硬拦截",
    "SKIP_CARRIER_DIVERGENT": "ETF 载体走势与板块背离，硬拦截",
    "SKIP_PRIORITY_DEMOTED": "弱势档或 09:35 轮次拦截顺位降级/回退",
    "SKIP_ADD_EXTREME_PANIC": "触发极端恐慌闸门，取消低位企稳加仓",
    "T0_CLOSE_RECOVERED_CANCELLED": "T+0 收盘站回止损线上方且守住均价，解锁硬止损挂单",
    "SUPERSEDED_BY_STAGED_ADD": "分批加仓摊薄后现价高于新止损线，撤销原 T+0 硬止损",
}
EXIT_HOLD_REASONS = set(WEAK_AUDIT_RULES) | {
    "OVERNIGHT_REVIEW_CANCELLED", "T0_CLOSE_RECOVERED_CANCELLED", "SUPERSEDED_BY_STAGED_ADD",
}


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
    series = market_regime.stored_series(conn, at=now) if _has(conn, "supplier_market_batches") else {}
    # A date filter never resets an existing capacity position. Load only the
    # earlier reports with capacity skips, and only when the range uses that pool.
    limits = [row for row in state.get("audit", ()) if row.get("reason")=="SKIP_ACCOUNT_LIMIT"
              and row.get("etf") and (row.get("published_at") or row.get("data_at"))]
    limit_days = [(moment(r.get("published_at") or r["data_at"]).date().isoformat(), r.get("event"))
                  for r in limits]
    warm = dims.enabled("RULE_DIMENSIONS") and any(start <= day <= end for day,_ in limit_days)
    prior = sorted({rid for day,rid in limit_days if day < start and str(rid).startswith("octop-")}) if warm else []
    candidates = []
    if _has(conn, "candidate_scores"):
        select = """SELECT report_id, sector_id, etf, trade_date::text, slot, selected, queued, queue_position, demotion,
                      reference_price::text, features, published_at, quote_observed_at
               FROM candidate_scores WHERE ns=%s AND engine='AI'"""
        candidates = conn.execute(select+" AND trade_date BETWEEN %s AND %s", (ns,start,end)).fetchall()
        if prior:
            candidates.extend(conn.execute(select+" AND trade_date<%s AND report_id=ANY(%s)",
                                           (ns,start,prior)).fetchall())
    slots = {}
    if _has(conn, "round_tasks"):
        slots = dict(conn.execute("SELECT report_id, slot FROM round_tasks WHERE ns=%s AND report_id IS NOT NULL",
                                  (ns,)).fetchall())
    param_sets = []
    if _has(conn, "exit_parameter_sets"):
        for version, status, params, eff_day, applied_at in conn.execute(
            """SELECT version, status, parameters, effective_date::text, applied_at
               FROM exit_parameter_sets WHERE ns=%s AND status IN ('APPLIED', 'SUPERSEDED')
               ORDER BY version ASC""",
            (ns,),
        ).fetchall():
            param_sets.append(dict(version=int(version), status=status, parameters=_json(params),
                                   effective_date=eff_day, applied_at=applied_at))
    return dict(state=state, capacity_start=start if warm else None, names=names, skips=skips, follow=follow, held=held, buys=buys, days=sorted(days),
                series=series, candidates=candidates, slots=slots, param_sets=param_sets)


def _valid_param_table(raw):
    return isinstance(raw, dict) and set(raw) == set(exits.PARAMETERS)


def _parameters_at(state, param_sets, at):
    """Return ``(version, normalized_parameters, applied_at_iso)`` in force at ``at``.

    Only versions already applied at ``at`` count. The account's own premarket event time
    (``parameter_history``) is the application clock; a stored row falls back to its ``applied_at``, then to
    09:00 of its ``effective_date``. A later edit never reaches back to an earlier event.
    """
    history = {h.get("version"): _when(h["applied_at"]) for h in state.get("parameter_history") or ()
               if isinstance(h, dict) and h.get("applied_at")}
    chosen, chosen_at = None, None
    for row in param_sets or ():
        if not _valid_param_table(row.get("parameters")):
            continue
        applied = history.get(row["version"])
        if applied is None and row.get("applied_at") is not None:
            applied = _when(row["applied_at"])
        if applied is None and row.get("effective_date"):
            applied = moment(row["effective_date"] + "T09:00:00+08:00")
        if applied is not None and applied <= at:
            chosen, chosen_at = row, applied
    if chosen is not None:
        return chosen["version"], exits.normalize_parameters(chosen["parameters"]), chosen_at.isoformat()
    if not param_sets and _valid_param_table(state.get("parameters")):
        if not history or max(history.values()) <= at:
            return (int(state.get("parameters_version") or 0), exits.normalize_parameters(state["parameters"]), None)
    return 0, exits.PARAMETERS, None


def _revision_at(state, at):
    """The strategy revision the account ran at ``at`` (revision switches are recorded in ``revision_history``)."""
    current = state.get("strategy_revision") if isinstance(state.get("strategy_revision"), dict) else None
    history = sorted((h for h in state.get("revision_history") or () if isinstance(h, dict) and h.get("effective_at")),
                     key=lambda h: moment(h["effective_at"]))
    if not history:
        return current
    known = {}

    def learn(revision):
        if isinstance(revision, dict) and revision.get("id") and "fallback_atr" in revision:
            known.setdefault(revision["id"], revision)

    learn(current)
    for order in state.get("orders", ()):
        learn(order.get("strategy_revision"))
    for pos in state.get("positions", {}).values():
        learn(pos.get("strategy_revision"))
    for cyc in state.get("closed_cycles", ()):
        learn(cyc.get("strategy_revision"))
    if at < moment(history[0]["effective_at"]):
        wanted = history[0].get("previous")
    else:
        wanted = [h for h in history if moment(h["effective_at"]) <= at][-1]["id"]
    return known.get(wanted) or current


def _holding_day_schedule(entry_day, regime, atr_raw, limit_ratio, version, parameters, revision, state, param_sets,
                          days, regimes_of, horizon, *, parameters_at=None):
    """Exit lines the live account runs on each session after an entry, one premarket at a time.

    The position is repriced with the same ``ratchet_v22`` functions as the account: the closed-session regime
    of that morning, and a workbench threshold set applied at or before that 09:00. Nothing later than the
    session itself is read. Returns ``{session: {lines, reset_stop}}`` or ``None`` when the lines cannot be built.
    """
    try:
        pos = exits.open_position("1.000000", entry_day, regime, None if atr_raw is None else str(atr_raw),
                                  str(limit_ratio), parameters, revision=revision)
        current, schedule = version, {}
        last_repriced = None
        for later in co.sessions_after(days, entry_day, horizon):
            at = moment(later + "T09:00:00+08:00")
            new_version, new_params, _ = (
                parameters_at(at) if parameters_at is not None else _parameters_at(state, param_sets, at)
            )
            morning = regimes_of(later)
            reset = new_version != current
            if reset:
                exits.apply_parameters(pos, later, morning, new_params, new_version)
                current = new_version
                last_repriced = None
            elif morning != last_repriced:
                # This schedule only records lines, with no fills or price
                # updates between mornings. Tightening by the same lines
                # twice is idempotent. Keep every session and reset flag.
                exits.reprice(pos, later, morning, new_params)
                last_repriced = morning
            schedule[later] = dict(lines=dict(pos["lines"]), reset_stop=reset)
        return schedule or None
    except (ValueError, KeyError, TypeError, ArithmeticError, InvalidOperation):
        return None


def _event_schedule(event, state, param_sets, days, regimes_of, version, atr_raw, limit_ratio, horizon):
    if event.get("frozen_lines") or event["mechanism"] != "ENTRY_BLOCK":
        return None
    day = event["ts"].date().isoformat()
    regime = event.get("regime") or regimes_of(day)
    if regime not in exits.PARAMETERS:
        regime = "RANGE_ROTATION"
    revision = event.get("revision") or _revision_at(state, event["ts"])
    if not isinstance(revision, dict) or "fallback_atr" not in revision:
        revision = None
    _, parameters, _ = _parameters_at(state, param_sets, event["ts"])
    return _holding_day_schedule(day, regime, atr_raw, limit_ratio, version, parameters, revision, state, param_sets,
                                 days, regimes_of, horizon)


def _rule_live_status(rule_id, revision, policy=None):
    """Whether a restriction is part of the live trading chain under the account's current revision."""
    def out(connected, note):
        return dict(live_connected=connected, live_status="LIVE_ACTIVE" if connected else "NOT_CONNECTED",
                    live_status_label="实盘已接入" if connected else "尚未接入", live_status_note=note)

    if policy:
        revision = dict(revision,chase_guard=policy["chase_guard"])
        enabled = {"RED_OVERLAY_SELL":policy["red_overlay"],"RANGE_NON_BULLISH_DAILY":policy["range_ma20"],
                   "PRICE_DEVIATION_CANCEL":policy["band"]["enabled"],
                   "STOP_COOLDOWN_TODAY":policy["cooldown"]!="DISABLED"}
        if "stop_recovery" in policy:
            staged = policy["staged_entry"]
            priority = policy["priority_guard"]
            weak = policy["weak"]
            enabled.update(PRIORITY_DEMOTION_BLOCK=priority["enabled"] and bool(
                priority["strict_block_slots"] or priority["strict_block_regimes"] or priority["hard_block_reasons"]),
                SKIP_ADD_EXTREME_PANIC=staged["enabled"] and bool(staged["regimes"]),
                SUPERSEDED_BY_STAGED_ADD=staged["enabled"] and bool(staged["regimes"]),
                T0_CLOSE_RECOVERED_CANCELLED=policy["stop_recovery"]["t0_close_unlock"],
                WEAK_CONFIRMATION_HOLD=bool(weak["skip_morning"] or weak["check_price"] or
                    weak["late_repair_slots"] or policy["stop_recovery"]["overnight_review_mode"]!="DISABLED"))
        if not enabled.get(rule_id,True):
            return out(False,"政策已关闭，后续对照独立列示")
    known = isinstance(revision, dict)
    sys_risk = (revision.get("sys_risk") or {}) if known else {}
    guard = (revision.get("chase_guard") or {}) if known else {}
    if rule_id in ("ENTRY_ANCHOR_CAP", "ENTRY_WAIT_RECOVERY", "ENTRY_HIGH_VWAP", "ENTRY_PULSE_SUPPORT"):
        eg = (policy or {}).get("entry_guard") if isinstance(policy, dict) else None
        if not isinstance(eg, dict):
            return out(False, "未启用 etf-policy-3 首仓保护（当前按 P0 基线只读观察）")
        if rule_id in ("ENTRY_HIGH_VWAP", "ENTRY_PULSE_SUPPORT"):
            return out(False, "首期仅观察（SHADOW），禁止服务端开启执行模式")
        mode = (eg.get("anchor_cap") or {}).get("mode", "OFF")
        if mode == "ENFORCE":
            return out(True, "etf-policy-3 首仓保护执行中")
        return out(False, "首仓保护处于观察期（SHADOW）" if mode == "SHADOW" else "首仓保护已关闭（OFF）")
    if rule_id in ("FOLLOW_BASE_POSITION", "FOLLOW_TRANCHE_LIMIT", "FOLLOW_CANCEL_PENDING"):
        return out(True, "由实盘跟单版本独立控制，不可通过买点开关或影子配置关闭")
    if rule_id == "PRIORITY_DEMOTION_UNFILLED":
        return out(False, "仅顺位排尾诊断，未启用硬拦截")
    if rule_id in ("PRIORITY_DEMOTION_BLOCK", "SKIP_ADD_EXTREME_PANIC",
                   "T0_CLOSE_RECOVERED_CANCELLED", "SUPERSEDED_BY_STAGED_ADD"):
        on = not known or exits.is_v226(revision)
        return out(on, "v226 现行实盘生效" if on else "仅 v226 及以上启用")
    if rule_id == "RED_LATE_LIVE_SKIP":
        if known and exits.is_v221(revision) and sys_risk.get("late_slots"):
            return out(True, "v224 尾盘双轨未跟")
        return out(False, "v225 已停用尾盘双轨" if known and exits.is_v225(revision) else "已停用尾盘双轨")
    if rule_id == "RED_EARLY_BLOCK":
        if not known or (exits.is_v221(revision) and sys_risk.get("blocked_slots")):
            return out(True, "v225 全五轮生效" if known and exits.is_v225(revision) else "现行实盘生效")
        return out(False, "当前修订未启用盘中红灯")
    if rule_id in ("RED_OVERLAY_SELL", "RANGE_NON_BULLISH_DAILY", "WEAK_CONFIRMATION_HOLD"):
        return out(not known or exits.is_v221(revision), "现行实盘生效" if not known or exits.is_v221(revision)
                   else "当前修订未启用")
    if rule_id == "CHASE_DAY_GAIN":
        on = not known or (exits.is_v223(revision) and any(v is not None for v in (guard.get("max_day_gain") or {}).values()))
        return out(on, "现行实盘生效" if on else "当前修订未设涨幅上限")
    if rule_id == "CHASE_DAY_HIGH":
        on = not known or (exits.is_v224(revision)
                           and any(v is not None for v in (guard.get("max_day_high_gain") or {}).values()))
        return out(on, "现行实盘生效" if on else "当前修订未设日内最高涨幅上限")
    return out(True, "现行实盘生效")


def _measured_atr20(etf, day, days, bars):
    """Pure local 20-session ATR ratio from already-loaded OHLC bars (0 or 1 session lag)."""
    prior = [d for d in days if d < day]
    for lag in range(ATR_LAG_DAYS):
        end = len(prior) - lag
        if end < 20:
            continue
        window = prior[end - 20:end]
        total, ok = Decimal(0), True
        for i, d in enumerate(window):
            row = (bars.get(d) or {}).get(etf)
            if not row:
                ok = False
                break
            high, low = _dec(row.get("high")), _dec(row.get("low"))
            base = _dec(row.get("pre_close"))
            if base is None or base <= 0:
                prev_idx = len(prior) - lag - 20 + i - 1
                if prev_idx >= 0:
                    prev_row = (bars.get(prior[prev_idx]) or {}).get(etf)
                    base = _dec(prev_row.get("close")) if prev_row else None
            if high is None or low is None or base is None or min(low, base) <= 0 or high < low:
                ok = False
                break
            total += max(high - low, abs(high - base), abs(low - base)) / base
        if ok:
            return (total / 20).quantize(Decimal("0.000001"))
    return None


def _threshold_snapshot(state, param_sets, versions_used, now):
    active_ver, active_params, applied_at = _parameters_at(state, param_sets, now)
    rev_id = (state.get("strategy_revision") or {}).get("id") if isinstance(state.get("strategy_revision"), dict) else None
    regimes_out = {}
    for regime in ("BEAR_DEFENSE", "RANGE_ROTATION", "BULL_OFFENSE"):
        stop, arm, target, drawdown, high, stagnant, stag_ret, max_days = active_params[regime]
        base = exits.levels(regime, None, "0.10", active_params)
        regimes_out[regime] = dict(
            stop=list(stop), arm=list(arm), target=list(target), drawdown=list(drawdown),
            high=str(high), stagnant_days=int(stagnant), stagnant_return=str(stag_ret), max_days=int(max_days),
            baseline_lines={k: base[k] for k in ("stop", "arm", "target", "drawdown", "high",
                                                 "stagnant_days", "stagnant_return", "max_days")},
        )
    return dict(active_version=active_ver, applied_at=applied_at, strategy_revision_id=rev_id,
                versions_used=sorted(versions_used), regimes=regimes_out)


def _compact_lines(lines):
    return dict(
        stop=lines["stop"], arm=lines["arm"], target=lines["target"], drawdown=lines["drawdown"],
        high=lines["high"], stagnant_days=int(lines["stagnant_days"]),
        stagnant_return=lines["stagnant_return"], max_days=int(lines["max_days"]),
    )


def _resolve_event_thresholds(event, state, param_sets, days, bars, regimes_of):
    day = event["ts"].date().isoformat()
    regime = event.get("regime") or regimes_of(day)
    if regime not in exits.PARAMETERS:
        regime = "RANGE_ROTATION"
    if event.get("frozen_lines"):
        fl = event["frozen_lines"]
        return (int(event.get("frozen_version") or 0), _dec(event.get("frozen_atr")),
                fl.get("atr_source") or ("MEASURED" if event.get("frozen_atr") is not None else "FLOOR"),
                fl.get("effective_atr") or event.get("frozen_atr"), fl,
                str(event.get("limit_ratio") or "0.10"))
    ver, params, _ = _parameters_at(state, param_sets, event["ts"])
    limit = event.get("limit_ratio")
    if not limit:
        limit, _ = price_limit_ratio(event["etf"], event.get("name"))
    atr_raw = _dec(event.get("atr"))
    if atr_raw is None:
        atr_raw = _measured_atr20(event["etf"], day, days, bars)
    revision = event.get("revision") or _revision_at(state, event["ts"])
    if not isinstance(revision, dict) or "fallback_atr" not in revision:
        revision = None
    lines = exits.levels(regime, str(atr_raw) if atr_raw is not None else None, str(limit), params, revision=revision)
    atr_source = lines.get("atr_source") or ("MEASURED" if atr_raw is not None else "FLOOR")
    eff_atr = lines.get("effective_atr")
    return ver, atr_raw, atr_source, eff_atr, lines, str(limit)


def _event(rule_id, at, etf, *, stage, reason, detail, regime=None, slot=None, sector=None, ref=None, fallback=None,
           budget=None, need=None, cycle=None, **extra):
    return dict(rule_id=rule_id, ts=at, etf=etf, stage=stage, reason=reason, detail=detail, regime=regime, slot=slot,
                sector_id=sector, ref=ref, fallback=fallback, budget=budget, need=need, cycle=cycle, **extra)


def _position_context(pos, at):
    if not pos:
        return {}
    daily = pos.get("daily") or []
    entry = daily[0].get("previous_regime") if daily else pos.get("regime")
    regime = entry
    for step in daily:
        if step.get("day") and step["day"]<=at.date().isoformat():
            regime = step.get("regime") or regime
    return dict(entry_regime=entry, execution_regime=regime,
                entry_policy_version=pos.get("policy_version",0),
                entry_revision=(pos.get("strategy_revision") or {}).get("id"))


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
        if order.get("action") in ("BUY", "ADD") and order.get("state") == "CANCELLED":
            cancels[(order.get("closed_at"), order.get("etf"), order.get("close_reason"))] += 1
            buy_cancels.append(order)

    seen_event = set()
    report_reasons = defaultdict(list)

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
        if candidate.get("report_id"):
            report_reasons[(candidate["report_id"], order["etf"])].append(reason)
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
            atr=candidate.get("atr"), limit_ratio=candidate.get("limit_ratio"),
            revision=order.get("strategy_revision"), band=order.get("band"), book_block=block,
            day_gain=guard.get("day_gain"),day_high_gain=guard.get("day_high_gain"),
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
        if not in_range(at) and not (data.get("capacity_start") and reason=="SKIP_ACCOUNT_LIMIT"
                                     and at.date().isoformat()<start):
            continue
        dedup = (reason, at.isoformat(), etf)
        if dedup in seen_event:
            continue
        seen_event.add(dedup)
        report = row.get("event") if str(row.get("event") or "").startswith("octop-") else None
        if report:
            report_reasons[(report, etf)].append(reason)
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
                             day_gain=row.get("day_gain"),day_high_gain=row.get("day_high_gain"),
                             ref=None, fallback=info.get("ref") or _dec(row.get("last_price")),
                             limit_ratio=(info.get("features") or {}).get("price_limit_ratio"),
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
                                 ref=None, fallback=info["ref"], limit_ratio=f.get("price_limit_ratio"),
                                 quote_at=quote_at, need="ask", mechanism="ENTRY_BLOCK"))
        if info["queued"] and info["demotion"] and (report, etf) not in filled:
            other_rsns = report_reasons.get((report, etf), ())
            # 次选 ETF 实盘永远不买，已持仓/板块占用属于持仓去重，不计入顺位降级致未成交
            if any(r in ("SECTOR_LOWER_RANK", "SKIP_ACTIVE", "SECTOR_OCCUPIED") for r in other_rsns):
                continue
            extra_note = f"（当轮实因：{REASON_TEXT.get(other_rsns[0], other_rsns[0])}）" if other_rsns else ""
            events.append(_event("PRIORITY_DEMOTION_UNFILLED", at, etf, stage="顺位降级", reason="PRIORITY_DEMOTION",
                                 detail=f"{REASON_TEXT['PRIORITY_DEMOTION']}：{str(info['demotion']).split(':')[0]}{extra_note}",
                                 regime=regimes_of(day), slot=info["slot"], sector=info["sector"], ref=None,
                                 fallback=info["ref"], limit_ratio=(info["features"] or {}).get("price_limit_ratio"),
                                 quote_at=quote_at, need="ask", mechanism="ENTRY_BLOCK"))

    # Holdings: who was held when a sell was withheld, and what the position did next.
    cycles = [dict(c, etf=c["etf"]) for c in state.get("closed_cycles", ())]
    cycles += [dict(p, etf=k) for k, p in state.get("positions", {}).items()]

    def fill_at(fill):
        return moment(fill.get("at") or fill.get("filled_at"))

    order_by_id = {o["id"]: o for o in state.get("orders", ()) if o.get("id")}
    for order in state.get("orders", ()):
        cancel_reason = order.get("close_reason")
        if order.get("action") != "BUY" and order.get("state") == "CANCELLED" \
                and cancel_reason in ("OVERNIGHT_REVIEW_CANCELLED", "T0_CLOSE_RECOVERED_CANCELLED",
                                      "SUPERSEDED_BY_STAGED_ADD"):
            at = moment(order.get("closed_at") or order["at"])
            if in_range(at):
                rule_id = "WEAK_CONFIRMATION_HOLD" if cancel_reason == "OVERNIGHT_REVIEW_CANCELLED" else cancel_reason
                events.append(_event(rule_id, at, order["etf"], stage="持仓卖出确认",
                                     reason=cancel_reason, detail=REASON_TEXT[cancel_reason],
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
                                     regime=(owner or {}).get("regime") or regimes_of(at.date().isoformat()),
                                     ref=sell_px, qty=qty, compare=base_compare, mechanism="EARLY_EXIT",
                                     context=_position_context(owner,at),
                                     cycle=order["id"], frozen_lines=(owner or {}).get("lines"),
                                     frozen_version=(owner or {}).get("parameters_version"),
                                     frozen_atr=(owner or {}).get("atr"),
                                     limit_ratio=(owner or {}).get("limit_ratio")))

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
            sold_after_qty = sum(int(f["quantity"]) for f in sells_after)
            sold_after_amt = sum(decimal(f["amount"]) for f in sells_after)
            if not cyc.get("closed_at") and 0 < sold_after_qty < qty:
                mark_px = _dec(((state.get("quotes") or {}).get(etf) or {}).get("price_cny"))
                if mark_px is not None:
                    after = (sold_after_amt + mark_px * (qty - sold_after_qty)) / qty
                else:
                    after = sold_after_amt / sold_after_qty
            else:
                after = sold_after_amt / sold_after_qty
        elif not cyc.get("closed_at"):
            after = _dec(((state.get("quotes") or {}).get(etf) or {}).get("price_cny"))
        event.update(context=_position_context(cyc,at),qty=max(qty, 0), compare=after, cycle=f"v22:{etf}:{cyc['day']}",
                     hold_batch=len(sells_before),
                     frozen_lines=cyc.get("lines"), frozen_version=cyc.get("parameters_version"),
                     frozen_atr=cyc.get("atr"), limit_ratio=cyc.get("limit_ratio"))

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
        sim_shares = row["sim"].get("shares")
        sim_p = _dec(row["sim"].get("profit"))
        sim_part = (f"模拟 {sim_shares} 份" + (f"（{sim_p:+.2f} 元）" if sim_p is not None else "")) if sim_shares else None
        if row["live"].get("shares") is not None:
            live_cap = _dec(row["live"].get("capital"))
            live_ratio = _dec(row["live"].get("ratio"))
            live_part = f"实盘本金 {live_cap:.2f} 元 ×{live_ratio:.4f} → {row['live']['shares']} 份"
            detail += f"；{sim_part}，{live_part}" if sim_part else f"；{live_part}"
        elif sim_part:
            detail += f"；{sim_part}（无当日实盘本金，按模拟计）"
        events.append(_event(rule_id, opened_at, code, stage="实盘未跟", reason="SKIP_INTRADAY_SYS_RISK" if red else "LIVE_NOT_FOLLOWED",
                             detail=detail, regime=position.get("regime"), sector=position.get("sector"),
                             ref=_dec(row["sim"]["price"]), cycle=key, mechanism="LIVE_SKIP", profit=profit,
                             context=_position_context(position,opened_at),return_pct=_dec(row["sim"]["return_pct"]),
                             amount=_dec(row["live"]["amount"]) or _dec(row["sim"]["entry_cost"]),
                             frozen_lines=position.get("lines"), frozen_version=position.get("parameters_version"),
                             frozen_atr=position.get("atr"), limit_ratio=position.get("limit_ratio")))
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
        if not q_buy or cyc.get("sys_risk_at_open") is True:
            # Cycles opened under the red light were never followed live, so they hold no live capacity.
            continue
        b_buy = sum(decimal(f["amount"]) + decimal(f.get("fee") or 0) for f in bought)
        real_cycles.append(dict(
            etf=cyc["etf"], sector=cyc.get("sector"), open_at=fill_at(bought[0]),
            close_at=moment(cyc["closed_at"]) if cyc.get("closed_at") else None,
            q_buy=q_buy, b_buy=b_buy, cost=_dec(cyc.get("cost")) or b_buy / q_buy,
            sells=[f for f in fills if f.get("action") != "BUY"]))
    buy_orders = []
    for o in state.get("orders", ()):
        if o.get("action") not in ("BUY", "ADD"):
            continue
        opened = moment(o["at"])
        closed = moment(o["closed_at"]) if o.get("closed_at") else (None if o.get("state") == "PENDING" else opened)
        buy_orders.append(dict(
            action=o.get("action"), etf=o["etf"], sector=(o.get("candidate") or {}).get("sector"),
            budget=_dec(o.get("budget")) or Decimal(0), open_at=opened, close_at=closed))
    return events, capital, real_cycles, buy_orders


def _entry_outcome(ref, day, etf, days, bars, *, budget=None, exec_rules=None, lines=None, limit_ratio="0.10",
                   day_schedule=None, measured_atr=None):
    """What buying ``budget`` at ``ref`` and following the effective regime's v2.2 exits returned.

    Uses ``lines`` (``stop``, ``arm``, ``target``, ``drawdown``, ``high``, ``stagnant_days``,
    ``stagnant_return``, ``max_days``) from ``ratchet_v22.levels``. Same-day dual touches are
    ``BOTH`` (impact 0). Costs come from the account's execution rules.

    ``day_schedule`` (from ``_holding_day_schedule``) replaces the fixed lines by the lines the account runs
    on each following session. ``measured_atr`` enables the live time-exit exemption: from ``max_days`` on,
    a close at or above one ATR20 gain keeps the holding for up to ``ATR_EXEMPT_DAYS`` more sessions.
    """
    ref = _dec(ref)
    budget = money(_dec(budget) or Decimal("10000.00"))
    rules = exec_rules or GROSS
    if ref is None or ref <= 0:
        return dict(status="NO_REF", verdict="PENDING")
    if lines is None:
        lines = exits.levels("RANGE_ROTATION", None, limit_ratio, exits.PARAMETERS)
    stop_pct = Decimal(str(lines["stop"]))
    arm_pct = Decimal(str(lines["arm"]))
    target_pct = Decimal(str(lines["target"]))
    dd_pct = Decimal(str(lines["drawdown"]))
    high_pct = Decimal(str(lines["high"]))
    stagnant_days = int(lines["stagnant_days"])
    stagnant_ret = Decimal(str(lines["stagnant_return"]))
    max_days = int(lines["max_days"])
    wide = _dec(limit_ratio) == Decimal("0.20")
    arm_factor = Decimal("1.010") if wide else Decimal("1.005")
    target_factor = Decimal("1.010") if wide else Decimal("1.006")

    avail = []
    horizon = max_days
    if day_schedule:
        horizon = max(int(s["lines"]["max_days"]) for s in day_schedule.values())
    if measured_atr is not None:
        horizon += ATR_EXEMPT_DAYS
    sessions = co.sessions_after(days, day, horizon)
    for later in sessions:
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
    book["cash"] = str(money(budget + Decimal("1000.00")))
    buy(book, rules, quantity, ref, date.fromisoformat(day), date.fromisoformat(avail[0][0]))
    up, down = ref * (1 + target_pct), ref * (1 - stop_pct)
    arm_px, high_px = ref * (1 + arm_pct), ref * (1 + high_pct)
    peak, trail, armed_floor = ref, None, None
    reduced, touch, last_sell_day = False, None, None

    def dd_rate(cur_peak):
        return dd_pct * Decimal("0.75") if cur_peak >= high_px else dd_pct

    def sell_out(count, price, when):
        nonlocal last_sell_day
        if count > 0:
            sell(book, rules, count, price, date.fromisoformat(when))
            last_sell_day = when

    for index, (when, raw) in enumerate(avail, 1):
        o, h, l, c = (Decimal(raw[key]) for key in ("open", "high", "low", "close"))
        if shares(book) <= 0:
            break
        if day_schedule and when in day_schedule:
            plan = day_schedule[when]
            ln = plan["lines"]
            stop_pct, arm_pct, target_pct = (Decimal(str(ln[key])) for key in ("stop", "arm", "target"))
            dd_pct, high_pct = Decimal(str(ln["drawdown"])), Decimal(str(ln["high"]))
            stagnant_days, stagnant_ret = int(ln["stagnant_days"]), Decimal(str(ln["stagnant_return"]))
            max_days = int(ln["max_days"])
            up, arm_px, high_px = ref * (1 + target_pct), ref * (1 + arm_pct), ref * (1 + high_pct)
            fresh_down = ref * (1 - stop_pct)
            down = fresh_down if plan["reset_stop"] else max(down, fresh_down)
            if trail is not None:
                rebuilt = max(armed_floor or Decimal(0), peak * (1 - dd_rate(peak)))
                trail = rebuilt if plan["reset_stop"] else max(trail, rebuilt)
        if not reduced:
            if armed_floor is not None:
                if o <= armed_floor:
                    sell_out(shares(book), o, when)
                    touch = "BREAKEVEN"
                    break
                if o < up and h >= up and l <= armed_floor:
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
                    armed_floor = max(armed_floor, ref * target_factor)
                    start = o if o >= up else h
                    peak = max(peak, start)
                    trail = max(armed_floor, peak * (1 - dd_rate(peak)))
                    if o >= up and l <= trail:
                        sell_out(shares(book), trail, when)
                        break
                    peak = max(peak, h)
                    trail = max(trail, armed_floor, peak * (1 - dd_rate(peak)))
                    if c <= trail:
                        sell_out(shares(book), trail, when)
                        break
                elif l <= armed_floor:
                    sell_out(shares(book), armed_floor, when)
                    touch = "BREAKEVEN"
                    break
                else:
                    peak = max(peak, h)
            else:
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
                    armed_floor = ref * target_factor
                    start = o if o >= up else h
                    peak = max(peak, start)
                    trail = max(armed_floor, peak * (1 - dd_rate(peak)))
                    if o >= up and l <= trail:
                        sell_out(shares(book), trail, when)
                        break
                    peak = max(peak, h)
                    trail = max(trail, armed_floor, peak * (1 - dd_rate(peak)))
                    if c <= trail:
                        sell_out(shares(book), trail, when)
                        break
                elif l <= down:
                    sell_out(shares(book), down, when)
                    touch = "STOP"
                    break
                elif o >= arm_px or h >= arm_px:
                    armed_floor = ref * arm_factor
                    peak = max(peak, h)
                    if (o >= arm_px and l <= armed_floor) or c <= armed_floor:
                        sell_out(shares(book), armed_floor, when)
                        touch = "BREAKEVEN"
                        break
                else:
                    peak = max(peak, h)
        else:
            if o <= trail:
                sell_out(shares(book), o, when)
                break
            peak = max(peak, o)
            trail = max(trail, armed_floor, peak * (1 - dd_rate(peak)))
            if l <= trail:
                sell_out(shares(book), trail, when)
                break
            peak = max(peak, h)
            trail = max(trail, armed_floor, peak * (1 - dd_rate(peak)))
            if c <= trail:
                sell_out(shares(book), trail, when)
                break
        if shares(book) > 0:
            if index >= max_days:
                exempt = measured_atr is not None and (c / ref - 1) >= Decimal(str(measured_atr))
                if exempt and index < len(sessions):
                    if index >= len(avail) and not reduced:
                        return dict(result, status="PARTIAL")
                    continue
                sell_out(shares(book), c, when)
                touch = touch or "TIMEOUT"
                break
            if not reduced and index >= stagnant_days and (c / ref - 1) < stagnant_ret:
                sell_out(shares(book), c, when)
                touch = "STAGNANT"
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


def _evaluate(event, days, bars, capital, regimes_of, rules=None, *, lines=None, limit_ratio="0.10",
              day_schedule=None, measured_atr=None):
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
            res = _entry_outcome(ref, day, event["etf"], days, bars, budget=budget, exec_rules=rules,
                                 lines=lines, limit_ratio=limit_ratio, day_schedule=day_schedule,
                                 measured_atr=measured_atr)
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
            if o["open_at"] <= at and (o["close_at"] is None or at < o["close_at"])
            and o.get("action", "BUY") == "BUY" and o["etf"] not in held_etfs]


def _active_pending_funds(buy_orders, at, held_etfs):
    return [o for o in buy_orders
            if o["open_at"] <= at and (o["close_at"] is None or at < o["close_at"])
            and (o.get("action", "BUY") == "ADD" or o["etf"] not in held_etfs)]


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
        markets, runs = dims.market_days(conn, days, start, end, now, ledger.ns)
        shadows = []
        if _has(conn,"strategy_shadows"):
            shadows = [_json(r[0]) for r in conn.execute("""SELECT body FROM strategy_shadows
                WHERE ns=%s AND occurred_at>=%s AND occurred_at<%s AND occurred_at<=%s
                ORDER BY occurred_at DESC, event_id,rule_id,etf LIMIT 1001""",
                (ledger.ns,datetime.combine(date.fromisoformat(start),time.min,CHINA),
                 datetime.combine(date.fromisoformat(end)+timedelta(days=1),time.min,CHINA),now)).fetchall()]
        opps = _read_entry_opportunities_conn(conn, ledger.ns, start, end)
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
    param_sets = data.get("param_sets") or []
    param_tables = [exits.PARAMETERS]
    for row in param_sets:
        if _valid_param_table(row.get("parameters")):
            param_tables.append(exits.normalize_parameters(row["parameters"]))
    if _valid_param_table(data["state"].get("parameters")):
        param_tables.append(exits.normalize_parameters(data["state"]["parameters"]))
    sched_horizon = max(7, max(int(p[reg][7]) for p in param_tables for reg in exits.PARAMETERS))
    max_horizon = sched_horizon + ATR_EXEMPT_DAYS
    needed_set = {d for e in events for d in co.sessions_after(days, e["ts"].date().isoformat(), max_horizon) if d in closed}
    for e_day in {e["ts"].date().isoformat() for e in events}:
        prior_days = [d for d in days if d < e_day]
        needed_set.update(d for d in prior_days[-(20 + ATR_LAG_DAYS + 1):] if d in closed)
    needed = sorted(needed_set)
    codes = {e["etf"] for e in events} | {p["etf"] for p in real_cycles}
    bars = co.load_bars(ledger, needed, codes, as_of=now) if needed else {}
    # Fingerprint resolved inputs, including any backfilled history. Rebuild time-sensitive
    # threshold metadata outside the shared cache.
    inputs = (days, markets, runs, events, capital, real_cycles, buy_orders, list(held_quotes.items()),
              data["series"], data["state"], param_sets, bars, sched_horizon)
    digest = sha256(json.dumps(inputs, default=str, ensure_ascii=False, separators=(",", ":")).encode()).digest()
    key = (ledger.ns, start, end, EVAL_VERSION, dims.enabled("RULE_DIMENSIONS"), now.date(), digest)
    result = _results.get(key, lambda: _calculate(data, days, markets, runs, events, capital, real_cycles,
                          buy_orders, held_quotes, regimes_of, exec_rules, param_sets, bars, sched_horizon))
    available = [d for d in days if d<=now.date().isoformat()]
    first = min((r.get("published_at","9999")[:10] for r in data["state"].get("audit",[]) if r.get("published_at")),default=start)
    opp_eval = evaluate_entry_opportunities(opps)
    result.update(available_days=available[-401:],earliest=max(first,(now.date()-timedelta(days=400)).isoformat()),
                  shadow_events=shadows[:1000],shadow_truncated=len(shadows)>1000,
                  entry_opportunities=opp_eval, three_columns=opp_eval["three_columns"],
                  observed_at=now.isoformat(), range=dict(start=start, end=end),
                  thresholds=_threshold_snapshot(data["state"], param_sets, result.pop("versions_used"), now))
    return result


def _calculate(data, days, markets, runs, events, capital, real_cycles, buy_orders, held_quotes,
               regimes_of, exec_rules, param_sets, bars, sched_horizon):

    max_slots, max_ratio = CAPS["BULL_OFFENSE"]
    min_room = capital * Decimal("0.10")
    max_single = capital * Decimal("0.25")
    bull_unit = money(min(capital * max_ratio / max_slots, max_single))
    shadow_slots = []
    rows = []
    versions_used = set()
    for event in sorted(events, key=lambda e: (e["ts"], e["seq"])):
        day = event["ts"].date().isoformat()
        at = event["ts"]
        capacity_full = False
        p_ver, atr_raw, atr_source, eff_atr, lines, limit_ratio = _resolve_event_thresholds(
            event, data["state"], param_sets, days, bars, regimes_of)
        warmup = bool(data.get("capacity_start") and day < data["capacity_start"])
        if not warmup:
            versions_used.add(p_ver)
        sched = _event_schedule(event, data["state"], param_sets, days, regimes_of, p_ver, atr_raw, limit_ratio,
                                sched_horizon)
        if event["rule_id"] in LIMIT_RULES:
            active_real = _active_real(real_cycles, at)
            real_etfs = {p["etf"] for p in active_real}
            shadow_slots = [slot for slot in shadow_slots
                            if (slot["close_at"] is None or slot["close_at"] > at) and slot["etf"] not in real_etfs]
            same_day = next((slot for slot in shadow_slots if slot["etf"] == event["etf"] and slot["open_day"] == day),
                            None)
            if same_day is not None:
                event["budget"] = same_day["budget"]
                res = _evaluate(event, days, bars, capital, regimes_of, exec_rules, lines=lines, limit_ratio=limit_ratio,
                                 day_schedule=sched, measured_atr=atr_raw)
            else:
                pending = _active_pending_buys(buy_orders, at, real_etfs)
                pending_funds = _active_pending_funds(buy_orders, at, real_etfs)
                used_slots = len(active_real) + len(pending) + len(shadow_slots)
                used_cap = (sum((p["basis_rem"] for p in active_real), Decimal(0))
                            + sum((o["budget"] for o in pending_funds), Decimal(0))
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
                    res = _evaluate(event, days, bars, capital, regimes_of, exec_rules, lines=lines, limit_ratio=limit_ratio,
                                 day_schedule=sched, measured_atr=atr_raw)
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
                    res = _evaluate(event, days, bars, capital, regimes_of, exec_rules, lines=lines, limit_ratio=limit_ratio,
                                 day_schedule=sched, measured_atr=atr_raw)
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
            res = _evaluate(event, days, bars, capital, regimes_of, exec_rules, lines=lines, limit_ratio=limit_ratio,
                                 day_schedule=sched, measured_atr=atr_raw)
        if warmup:
            continue
        rule = RULES[event["rule_id"]]
        rows.append(dict(
            rule_id=event["rule_id"], category=rule["category"], mechanism=event["mechanism"], trade_date=day,
            at=event["ts"].isoformat(), slot=event["slot"], etf=event["etf"], name=event.get("name"),
            sector_id=event["sector_id"], regime=event["regime"], stage=event["stage"], reason=event["reason"],
            detail=event["detail"], ref_price=_text(event["ref"]), compare_price=_text(res["compare"]),
            t1_return=_text(res["t1"], Decimal("0.000001")), eval_return=_text(res["eval_return"], Decimal("0.000001")),
            touch_first=res["touch_first"], budget_or_amount_cny=_text(res["amount"]),
            rule_impact_cny=_text(res["impact"]), verdict=res["verdict"], cycle_id=event.get("cycle"),
            parameters_version=p_ver, atr20=_text(atr_raw), atr_source=atr_source, effective_atr=eff_atr,
            threshold_lines=_compact_lines(lines) if lines else None,
            day_gain=event.get("day_gain"),day_high_gain=event.get("day_high_gain"),
            band=event.get("band"), book_block=event.get("book_block"), **event.get("context",{}),
            _impact=res["impact"], _t1=res["t1"], _eval=res["eval_return"], _capacity_full=capacity_full,
            _hold_batch=event.get("hold_batch", 0)))
    # One count per target per day for entries; EXIT_HOLD deduplicates across days by (cycle_id, hold_batch)
    # so the same withheld lot is never counted three times.
    # Candidates blocked past the 5-slot / 90% ceiling are swap comparisons against actual holdings and never
    # add to the regime-limit net impact.
    seen_rule, bull_daily, rule_daily = set(), Counter(), Counter()
    for row in rows:
        target = row["cycle_id"] or row["etf"]
        if row["mechanism"] == "EXIT_HOLD" and row["cycle_id"]:
            key = (row["rule_id"], row["cycle_id"], row["_hold_batch"])
        else:
            key = (row["rule_id"], row["trade_date"], target)
        row["_entry_primary"] = False
        row["_global_primary"] = False
        overflow = row["rule_id"] in ("LIMIT_BEAR_DEFENSE", "LIMIT_RANGE_ROTATION") and row["_capacity_full"]
        if overflow:
            row["dedup_primary"] = False
            continue
        is_primary = key not in seen_rule
        seen_rule.add(key)
        if row["rule_id"] == "LIMIT_BULL_OFFENSE" and is_primary:
            if bull_daily[row["trade_date"]] >= max_slots:
                is_primary = False
            else:
                bull_daily[row["trade_date"]] += 1
        elif row["mechanism"] == "ENTRY_BLOCK" and is_primary and row.get("touch_first") not in ("SAME_DAY_BOUGHT", "UNFILLABLE"):
            day_cap = (CAPS.get(row["regime"]) or CAPS["RANGE_ROTATION"])[0]
            if rule_daily[(row["rule_id"], row["trade_date"])] >= day_cap:
                is_primary = False
                if "超出当档席位上限" not in (row.get("detail") or ""):
                    row["detail"] = (row.get("detail") or "") + "；超出当档席位上限·未累加"
            else:
                rule_daily[(row["rule_id"], row["trade_date"])] += 1
        row["dedup_primary"] = is_primary

    # Cross-rule global primary selection:
    # 1) ENTRY_BLOCK: pick the best representative per (trade_date, etf) so early 0-CNY/structural skips
    #    never mask later substantive rules (e.g. STOP_COOLDOWN_TODAY / PRICE_DEVIATION_CANCEL); then cap
    #    new virtual slots per day at max_slots (SAME_DAY_BOUGHT / UNFILLABLE take zero new slots).
    structural_rules = frozenset({"SECTOR_LOWER_RANK", "SKIP_ACTIVE_OR_SECTOR"})
    by_day_etf = defaultdict(list)
    for row in rows:
        if row["mechanism"] == "ENTRY_BLOCK" and not RULES[row["rule_id"]]["diagnostic"] and row["dedup_primary"]:
            by_day_etf[(row["trade_date"], row["etf"])].append(row)
    reps_by_day = defaultdict(list)
    for (day, _etf), group_rows in by_day_etf.items():
        winner = min(
            group_rows,
            key=lambda r: (
                r["touch_first"] in ("UNFILLABLE", "BOTH"),
                r["rule_id"] in structural_rules,
                r["_impact"] is None,
                r["at"],
            ),
        )
        reps_by_day[day].append(winner)
    for day, reps in reps_by_day.items():
        slot_used = 0
        ordered = sorted(reps, key=lambda r: (r["rule_id"] in structural_rules, r["at"]))
        for r in ordered:
            if r["touch_first"] in ("SAME_DAY_BOUGHT", "UNFILLABLE"):
                r["_entry_primary"] = True
                r["_global_primary"] = True
            elif slot_used < max_slots:
                r["_entry_primary"] = True
                r["_global_primary"] = True
                slot_used += 1

    # 2) EXIT_HOLD: deduplicate across rules by (cycle_id, hold_batch); EARLY_EXIT / LIVE_SKIP follow dedup_primary.
    seen_hold = set()
    for row in rows:
        if RULES[row["rule_id"]]["diagnostic"] or row["mechanism"] == "ENTRY_BLOCK":
            continue
        if not row["dedup_primary"]:
            continue
        if row["mechanism"] == "EXIT_HOLD":
            hkey = (row["cycle_id"] or row["etf"], row["_hold_batch"])
            if hkey not in seen_hold:
                seen_hold.add(hkey)
                row["_global_primary"] = True
        else:
            row["_global_primary"] = True

    def _gross_split(selected):
        avoided = money(sum((r["_impact"] for r in selected if r["_impact"] is not None and r["_impact"] > 0), Decimal(0)))
        missed = money(sum((r["_impact"] for r in selected if r["_impact"] is not None and r["_impact"] < 0), Decimal(0)))
        return avoided, missed, avoided + missed

    summary = []
    live_revision = data["state"].get("strategy_revision") if isinstance(data["state"].get("strategy_revision"), dict) else None
    for rule in CATALOG:
        mine = [r for r in rows if r["rule_id"] == rule["rule_id"]]
        primary = [r for r in mine if r["dedup_primary"]]
        count = Counter(r["verdict"] for r in primary)
        decided = count["AVOIDED_RISK"] + count["MISSED_PROFIT"] + count["NEUTRAL"]
        priced = [r for r in primary if r["_impact"] is not None]
        avoided, missed, impact = _gross_split(priced)
        verdict = None if not priced else _signed_verdict(impact)
        summary.append(dict(
            rule, triggers=len(mine), unique_targets=len(primary), decided=decided,
            positive_count=count["AVOIDED_RISK"], negative_count=count["MISSED_PROFIT"], neutral_count=count["NEUTRAL"],
            pending_count=count["PENDING"],
            positive_rate=_text(Decimal(count["AVOIDED_RISK"]) / decided, Decimal("0.0001")) if decided else None,
            mean_t1_return=_mean([r["_t1"] for r in primary]), mean_eval_return=_mean([r["_eval"] for r in primary]),
            avoided_risk_cny=str(avoided), missed_profit_cny=str(missed),
            net_impact_cny=str(impact), verdict=verdict, **_rule_live_status(rule["rule_id"], live_revision, data["state"].get("strategy_policy"))))

    counted = [r for r in rows if not RULES[r["rule_id"]]["diagnostic"]]
    primary_counted = [r for r in counted if r["_global_primary"]]
    count = Counter(r["verdict"] for r in primary_counted)

    entry_av, entry_ms, entry = _gross_split([r for r in counted if r["_entry_primary"]])
    early_av, early_ms, early_exit = _gross_split([r for r in counted if r["_global_primary"] and r["mechanism"] == "EARLY_EXIT"])
    hold_av, hold_ms, exit_hold = _gross_split([r for r in counted if r["_global_primary"] and r["mechanism"] == "EXIT_HOLD"])
    exit_ = early_exit + exit_hold
    live_av, live_ms, live = _gross_split([r for r in counted if r["_global_primary"] and r["mechanism"] == "LIVE_SKIP"])
    total_av, total_ms, total_net = _gross_split(primary_counted)

    def _bucket(bucket_id, label, bucket_rules, triggers_count, primary_rows, *, global_rows=None):
        bc = Counter(r["verdict"] for r in primary_rows)
        b_decided = bc["AVOIDED_RISK"] + bc["MISSED_PROFIT"] + bc["NEUTRAL"]
        b_priced = [r for r in primary_rows if r["_impact"] is not None]
        b_av, b_ms, b_net = _gross_split(b_priced)
        out = dict(
            id=bucket_id, label=label,
            catalog_rules=len(bucket_rules),
            live_connected_rules=sum(1 for s in bucket_rules if s["live_connected"]),
            not_connected_rules=sum(1 for s in bucket_rules if not s["live_connected"]),
            active_rules=sum(1 for s in bucket_rules if s["triggers"]),
            triggers=triggers_count, unique_triggers=len(primary_rows), decided=b_decided,
            positive_count=bc["AVOIDED_RISK"], negative_count=bc["MISSED_PROFIT"],
            neutral_count=bc["NEUTRAL"], pending_count=bc["PENDING"],
            positive_rate=_text(Decimal(bc["AVOIDED_RISK"]) / b_decided, Decimal("0.0001")) if b_decided else None,
            avoided_risk_cny=str(b_av), missed_profit_cny=str(b_ms),
            net_impact_cny=str(b_net),
            verdict=None if not b_priced else _signed_verdict(b_net),
        )
        if global_rows is not None:
            g_av, g_ms, g_net = _gross_split(global_rows)
            out["attributed_avoided_risk_cny"] = str(g_av)
            out["attributed_missed_profit_cny"] = str(g_ms)
            out["attributed_net_impact_cny"] = str(g_net)
        return out

    categories_out = []
    for cat_id, cat_label in CATEGORIES:
        cat_rules = [s for s in summary if s["category"] == cat_id]
        cat_counted = [r for r in counted if r["category"] == cat_id]
        cat_entry_by_day_etf = defaultdict(list)
        seen_cat_hold = set()
        cat_primary = []
        for r in cat_counted:
            if not r["dedup_primary"]:
                continue
            if r["mechanism"] == "ENTRY_BLOCK":
                cat_entry_by_day_etf[(r["trade_date"], r["etf"])].append(r)
            elif r["mechanism"] == "EXIT_HOLD":
                hk = (r["cycle_id"] or r["etf"], r["_hold_batch"])
                if hk in seen_cat_hold:
                    continue
                seen_cat_hold.add(hk)
                cat_primary.append(r)
            else:
                cat_primary.append(r)
        cat_reps_by_day = defaultdict(list)
        for (day, _etf), group_rows in cat_entry_by_day_etf.items():
            winner = min(
                group_rows,
                key=lambda r: (
                    r["touch_first"] in ("UNFILLABLE", "BOTH"),
                    r["rule_id"] in structural_rules,
                    r["_impact"] is None,
                    r["at"],
                ),
            )
            cat_reps_by_day[day].append(winner)
        for day, reps in cat_reps_by_day.items():
            slot_used = 0
            ordered = sorted(reps, key=lambda r: (r["rule_id"] in structural_rules, r["at"]))
            for r in ordered:
                if r["touch_first"] in ("SAME_DAY_BOUGHT", "UNFILLABLE"):
                    cat_primary.append(r)
                else:
                    day_cap = (CAPS.get(r["regime"]) or CAPS["RANGE_ROTATION"])[0]
                    if slot_used < day_cap:
                        cat_primary.append(r)
                        slot_used += 1
        cat_global = [r for r in cat_counted if r["_global_primary"]]
        categories_out.append(_bucket(cat_id, cat_label, cat_rules, len(cat_counted), cat_primary, global_rows=cat_global))

    mechanisms_out = []
    for mech_id, mech_label in MECHANISMS:
        mech_rules = [s for s in summary if s["mechanism"] == mech_id and not s["diagnostic"]]
        mech_counted = [r for r in counted if r["mechanism"] == mech_id]
        mech_primary = [r for r in primary_counted if r["mechanism"] == mech_id]
        mechanisms_out.append(_bucket(mech_id, mech_label, mech_rules, len(mech_counted), mech_primary))

    totals = dict(
        catalog_rules=len(CATALOG), active_rules=sum(1 for s in summary if s["triggers"]), triggers=len(counted),
        live_connected_rules=sum(1 for s in summary if s["live_connected"]),
        not_connected_rules=sum(1 for s in summary if not s["live_connected"]),
        unique_triggers=len(primary_counted),
        decided=count["AVOIDED_RISK"] + count["MISSED_PROFIT"] + count["NEUTRAL"],
        positive_count=count["AVOIDED_RISK"], negative_count=count["MISSED_PROFIT"], neutral_count=count["NEUTRAL"],
        pending_count=count["PENDING"],
        avoided_risk_cny=str(total_av), missed_profit_cny=str(total_ms),
        entry_avoided_risk_cny=str(entry_av), entry_missed_profit_cny=str(entry_ms),
        entry_net_impact_cny=str(entry),
        early_exit_avoided_risk_cny=str(early_av), early_exit_missed_profit_cny=str(early_ms),
        early_exit_net_impact_cny=str(early_exit),
        exit_hold_avoided_risk_cny=str(hold_av), exit_hold_missed_profit_cny=str(hold_ms),
        exit_hold_net_impact_cny=str(exit_hold),
        exit_net_impact_cny=str(exit_),
        live_avoided_risk_cny=str(live_av), live_missed_profit_cny=str(live_ms),
        live_net_impact_cny=str(live),
        total_net_impact_cny=str(total_net))
    dimensions = dims.enrich(rows, data["state"], RULES, markets, runs)
    for row in rows:
        for key in ("_impact", "_t1", "_eval", "_entry_primary", "_global_primary", "_capacity_full", "_hold_batch"):
            row.pop(key, None)
    rows.sort(key=lambda r: r["at"], reverse=True)
    return dict(versions_used=sorted(versions_used), label_version=EVAL_VERSION,
                sim_capital=str(capital), **dimensions,
                categories=categories_out, mechanisms=mechanisms_out, totals=totals,
                rules=summary, events=rows)


def _read_entry_opportunities(ledger, start, end):
    with ledger._connect() as conn:
        return _read_entry_opportunities_conn(conn, ledger.ns, start, end)


def _read_entry_opportunities_conn(conn, ns, start, end):
    exists = conn.execute("SELECT to_regclass('entry_opportunities')").fetchone()
    if not exists or not exists[0]:
        return []
    rows = conn.execute(
        """SELECT o.opportunity_id, o.trade_date::text, o.etf, o.guard_mode, o.final_state,
                  o.anchor_price, o.cap_price, o.final_reason, o.created_at, o.updated_at, o.body,
                  (SELECT count(*) FROM entry_checks c WHERE c.ns=o.ns AND c.opportunity_id=o.opportunity_id)
           FROM entry_opportunities o
           WHERE o.ns=%s AND o.trade_date>=%s AND o.trade_date<=%s
           ORDER BY o.created_at, o.opportunity_id""",
        (ns, start, end),
    ).fetchall()
    out = []
    for r in rows:
        body = r[10] if isinstance(r[10], dict) else (json.loads(r[10]) if isinstance(r[10], str) else {})
        out.append(dict(
            opportunity_id=r[0],
            trade_date=r[1],
            etf=r[2],
            trial_group=r[3],
            status=r[4],
            anchor_price=str(r[5]) if r[5] is not None else None,
            cap_price=str(r[6]) if r[6] is not None else None,
            raw_fill_price=body.get("raw_fill_price"),
            wait_reason=r[7],
            first_triggered_at=r[8].astimezone(CHINA).isoformat() if r[8] else None,
            deadline_at=(body.get("entry_wait") or {}).get("deadline_at"),
            resolved_at=r[9].astimezone(CHINA).isoformat() if r[9] else None,
            checks_count=int(r[11] or 0),
        ))
    return out


def evaluate_entry_opportunities(opportunities, *, actual_fills=None, sim_outcomes=None, portfolio_delta_cny=None):
    """Deduplicate by opportunity_id (1 trigger per opportunity) and keep calibers strictly separate.

    - SHADOW period: emits both `LIVE_ACTUAL_BENCHMARK` (real QMT fills/fees) and `SIM_STANDARD_BENCHMARK`.
    - ENFORCE period: emits `COUNTERFACTUAL_BOOK` (blocked ask1 / delayed fill B-A).
    - Missing fills/quotes remain PENDING (never filled with zero).
    """
    actual_fills = actual_fills or {}
    sim_outcomes = sim_outcomes or {}
    by_opp = {}
    for row in opportunities or ():
        oid = row.get("opportunity_id")
        if not oid:
            continue
        # Keep the latest terminal/status snapshot per opportunity_id; never double-count wait frames.
        prev = by_opp.get(oid)
        if prev is None or (row.get("resolved_at") or "") >= (prev.get("resolved_at") or ""):
            by_opp[oid] = row

    items = []
    shadow_live_vals, sim_std_vals, enforce_cf_vals = [], [], []
    for oid in sorted(by_opp):
        opp = by_opp[oid]
        group = str(opp.get("trial_group") or "SHADOW").upper()
        act = actual_fills.get(oid)
        sim = sim_outcomes.get(oid)
        live_impact = None
        sim_impact = None
        cf_impact = None
        pending_reason = None
        if group == "SHADOW":
            caliber = "LIVE_ACTUAL_BENCHMARK"
            if isinstance(act, dict) and act.get("net_pnl_cny") is not None:
                # Positive rule impact = avoided loss if actual PnL < 0; negative = missed profit if actual PnL > 0.
                if opp.get("would_block") is True:
                    live_impact = money(-decimal(str(act["net_pnl_cny"])))
                elif act.get("delayed_delta_cny") is not None:
                    live_impact = money(decimal(str(act["delayed_delta_cny"])))
                else:
                    live_impact = money(Decimal(0))
                shadow_live_vals.append(live_impact)
            else:
                pending_reason = "ACTUAL_FILL_MISSING"
            if isinstance(sim, dict) and sim.get("sim_impact_cny") is not None:
                sim_impact = money(decimal(str(sim["sim_impact_cny"])))
                sim_std_vals.append(sim_impact)
        else:
            caliber = "COUNTERFACTUAL_BOOK"
            if isinstance(sim, dict) and sim.get("counterfactual_impact_cny") is not None:
                cf_impact = money(decimal(str(sim["counterfactual_impact_cny"])))
                enforce_cf_vals.append(cf_impact)
            else:
                pending_reason = (sim or {}).get("pending_reason") or "COUNTERFACTUAL_UNPRICED"
        items.append(dict(
            opportunity_id=oid,
            trade_date=opp.get("trade_date"),
            etf=opp.get("etf"),
            trial_group=group,
            status=opp.get("status"),
            benchmark_caliber=caliber,
            live_actual_impact_cny=str(live_impact) if live_impact is not None else None,
            sim_standard_impact_cny=str(sim_impact) if sim_impact is not None else None,
            counterfactual_impact_cny=str(cf_impact) if cf_impact is not None else None,
            pending_reason=pending_reason,
            checks_count=int(opp.get("checks_count") or 0),
        ))

    def _agg(vals):
        av = money(sum((v for v in vals if v > 0), Decimal(0)))
        ms = money(sum((v for v in vals if v < 0), Decimal(0)))
        return dict(count=len(vals), avoided_risk_cny=str(av), missed_profit_cny=str(ms), net_cny=str(av + ms))

    shadow_live = _agg(shadow_live_vals)
    sim_std = _agg(sim_std_vals)
    enforce_cf = _agg(enforce_cf_vals)
    three_columns = dict(
        mutually_exclusive_do_not_sum=True,
        live_pnl=dict(label="实盘盈亏", caliber="LIVE_ACTUAL", value_cny=None, note="按 QMT 真实成交与费用独立核算"),
        feature_net_contribution=dict(
            label="功能组合净贡献",
            caliber="PORTFOLIO_DELTA",
            value_cny=str(money(decimal(str(portfolio_delta_cny)))) if portfolio_delta_cny is not None else None,
            note="同资金/费用/退出规则下开启减关闭组合期末净资产差",
        ),
        single_rule_summary=dict(
            label="单规则解释",
            caliber="SINGLE_RULE_SPLIT",
            shadow_live_actual=shadow_live,
            sim_standard=sim_std,
            enforce_counterfactual=enforce_cf,
            note="影子期实盘真单基准、模拟标准基准与启用期反事实回算分列展示，严禁跨口径相加",
        ),
    )
    return dict(
        unique_opportunities=len(items),
        opportunities=items,
        totals_by_caliber=dict(
            LIVE_ACTUAL_BENCHMARK=shadow_live,
            SIM_STANDARD_BENCHMARK=sim_std,
            COUNTERFACTUAL_BOOK=enforce_cf,
        ),
        three_columns=three_columns,
    )


def recommend_monthly_action(summary):
    """Section 8.3 monthly review recommendation (human approval required)."""
    trading_days = int(summary.get("trading_days") or 0)
    settled = int(summary.get("settled_triggers") or 0)
    net = summary.get("portfolio_delta_cny")
    safety_fault = bool(summary.get("safety_fault"))
    if safety_fault:
        return "回退"
    if trading_days < 20 or settled < 30 or net is None:
        return "继续观察"
    net_d = decimal(str(net))
    if net_d < 0:
        return "回退" if summary.get("consecutive_negative_months", 1) >= 2 else "收紧"
    if summary.get("missed_on_strong_breadth"):
        return "放宽"
    return "保留"
