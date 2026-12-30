"""Read-only stock penetration rule tracking: 4-track comparison and 18-rule impact attribution.

Strictly read-only with zero external provider HTTP/SDK calls. Mirrors
``modules.strategy_hermes.restriction_impacts`` conventions:
- ``rule_impact_cny > 0`` means the rule brought a gain (avoided loss / preserved profit).
- ``rule_impact_cny < 0`` means the rule had a cost (missed profit / larger drawdown).
- ETF comparisons use the simulated ETF account. Stock returns come from entry-linked
  minute exits with a stock version, independent of ETF threshold revisions.
"""
from collections import Counter, defaultdict
from modules.strategy_hermes import rule_dimensions as dims
from datetime import date, datetime, time, timedelta
from decimal import Decimal, InvalidOperation
from functools import lru_cache
from hashlib import sha256
import json
from urllib.parse import parse_qs

from modules.strategy_hermes import ratchet_v22 as exits
from modules.strategy_hermes.account_v22 import CAPS, execution_rules
from modules.strategy_hermes.restriction_impacts import (
    ATR_EXEMPT_DAYS,
    ATR_LAG_DAYS,
    _compact_lines,
    _holding_day_schedule,
    _parameters_at,
    _revision_at,
    _standard_budget,
    _threshold_snapshot,
    _valid_param_table,
)
from modules.strategy_hermes.simulator import (
    CHINA,
    ExecutionRules,
    affordable,
    buy,
    decimal,
    floor_lot,
    moment,
    money,
    new_book,
    sell,
    shares,
)
from modules.strategy_hermes.stage2 import candidate_outcomes as co
from modules.strategy_hermes.stage2 import market_regime
from modules.strategy_hermes.v22_views import read_live_account

from . import TRACKS

EVAL_VERSION = "stk-pen-rule-tracking-v4"
STANDARD_CAPITAL = Decimal("50000.00")
# 30 bps round-trip cost for A-share stocks (7.5 bps fee + 7.5 bps slippage per side).
STOCK_RULES = ExecutionRules(
    version="stk_pen_v14",
    fee_rate="0.00075",
    minimum_fee="0.00",
    slippage_bps="7.5",
)
TOUCH_TARGET = Decimal("0.022")
TOUCH_STOP = Decimal("0.020")
TOUCH_SESSIONS = 3

CATEGORIES = (
    ("SIGNAL_UPSTREAM", "母基信号与上游门禁"),
    ("UNIVERSE_BOARD_STATUS", "范围、状态与流动性"),
    ("CHASE_QUOTE_SCORING", "盘中禁追高与报价时效"),
    ("BOOK_SAMPLING_R2", "五档盘口与 R2 回退"),
    ("STOCK_DYNAMIC_EXIT", "动态退出与跌停受阻"),
)
CATEGORY_LABELS = dict(CATEGORIES)

MECHANISMS = (
    ("ENTRY_BLOCK", "入场拦截与撤单"),
    ("FALLBACK_SWITCH", "R2 备选切换"),
    ("DYNAMIC_EXIT", "动态止盈止损"),
    ("EXIT_HOLD", "跌停受阻与截断"),
)


def _rule(rule_id, category, name, condition, mechanism, diagnostic=False):
    return dict(
        rule_id=rule_id,
        category=category,
        category_label=CATEGORY_LABELS[category],
        name=name,
        condition=condition,
        mechanism=mechanism,
        diagnostic=diagnostic,
        live_connected=False,
        live_status="NOT_CONNECTED",
        live_status_label="尚未接入",
        live_status_note="个股穿透独立研究，未接入实盘发单",
    )


CATALOG = (
    _rule("STK_SIGNAL_PHASE_OR_REUSE", "SIGNAL_UPSTREAM", "非入场阶段或重复证据跳过",
          "母 ETF 信号处于非入场阶段（PHASE_MAINTAIN / PHASE_WEAKEN / PHASE_UNKNOWN）或重复证据（REUSED）未进入主榜（上游阶段诊断，按当档席位上限封顶，不计入个股风控总账）",
          "ENTRY_BLOCK", True),
    _rule("STK_PARENT_ETF_UNREADY", "SIGNAL_UPSTREAM", "母 ETF 准入、配对或权重未就绪",
          "MAPPING_GAP、ETF_QUOTE_*、PRODUCT_*、PAIR_NOT_ALLOWED 或 ELIGIBILITY_* 导致母 ETF 未进入锁榜",
          "ENTRY_BLOCK"),
    _rule("STK_UPSTREAM_RED_OR_LIMIT", "SIGNAL_UPSTREAM", "上游模拟/实盘红灯与档位门禁对照",
          "主榜运行对应 stk_pen_gates 存在 BLOCKED_RED_LIGHT / BLOCKED_CAPACITY / BLOCKED_CHASE / BLOCKED_DAILY_TREND（诊断对照，评估 FUSED 首选）",
          "ENTRY_BLOCK", True),
    _rule("STK_OUT_OF_SCOPE", "UNIVERSE_BOARD_STATUS", "非沪深普通 A 股范围剔除",
          "成分股不属于沪深主板、创业板或科创板（OUT_OF_SCOPE）",
          "ENTRY_BLOCK"),
    _rule("STK_ST_OR_HALTED", "UNIVERSE_BOARD_STATUS", "ST/退市风险警示与停牌剔除",
          "日级 stock_st 命中 ST/退市或 suspend_d / 显式临停命中停牌（EXCLUDED_ST / EXCLUDED_HALTED）",
          "ENTRY_BLOCK"),
    _rule("STK_STATUS_OR_PRICE_LIMIT_GAP", "UNIVERSE_BOARD_STATUS", "状态源未就绪或无常规涨跌幅剔除",
          "STATUS_UNKNOWN 或 NO_NORMAL_PRICE_LIMIT 导致无法确认交易限制",
          "ENTRY_BLOCK"),
    _rule("STK_ADV5_LIQUIDITY", "UNIVERSE_BOARD_STATUS", "近 5 日均额低于 2 亿元剔除",
          "ADV5_BELOW_THRESHOLD 或 ADV5_DATA_MISSING（严格取 T-5..T-1 五个交易日）",
          "ENTRY_BLOCK"),
    _rule("STK_CHASE_GAIN_HARD", "CHASE_QUOTE_SCORING", "锁榜前盘中涨幅超限硬剔除",
          "主板涨幅 >7%、创业板/科创板 >13% 硬剔除（CHASE_GAIN_EXCEEDED）",
          "ENTRY_BLOCK"),
    _rule("STK_AT_LIMIT_UP_FROZEN", "CHASE_QUOTE_SCORING", "锁榜前已触及涨停价剔除",
          "冻结时刻现价 >= 当日涨停价（AT_LIMIT_UP），记不可成交",
          "ENTRY_BLOCK"),
    _rule("STK_QUOTE_STALE_OR_INVALID", "CHASE_QUOTE_SCORING", "个股冻结报价缺失、超时或股基偏差超 60 秒",
          "STOCK_QUOTE_* 或 STOCK_ETF_SKEW_EXCEEDED",
          "ENTRY_BLOCK"),
    _rule("STK_CHASE_SOFT_PENALTY", "CHASE_QUOTE_SCORING", "高涨幅软扣 15 分致落选首选",
          "主板 (5.5%,7%] 等高涨幅软扣分（pen>0）导致原本排名第 1 的合格股落选 FUSED/PURE 首选（诊断对照）",
          "ENTRY_BLOCK", True),
    _rule("STK_P2_LIMIT_LOCKED_OR_POLICY", "BOOK_SAMPLING_R2", "锁榜后封死涨停或涨停价限买拦截",
          "P2 采样判定个股 LIMIT_LOCKED（封板不可买）或 LIMIT_POLICY（涨停价限买）",
          "ENTRY_BLOCK"),
    _rule("STK_P2_CHASE_GUARD", "BOOK_SAMPLING_R2", "锁榜后卖一价突破禁追高线撤单",
          "P2 采样卖一价超过主板 7% / 创业板科创板 13% 禁追高上限（CHASE_GUARD）",
          "ENTRY_BLOCK"),
    _rule("STK_P2_THIN_OR_NO_ASK", "BOOK_SAMPLING_R2", "锁榜后五档无卖盘或卖一不足一手",
          "P2 五档盘口卖盘为空（NO_ASK）或卖一量不足最小委托单位（THIN_BOOK）",
          "ENTRY_BLOCK"),
    _rule("STK_P2_DATA_OR_TIMING_FAULT", "BOOK_SAMPLING_R2", "锁榜后 30 秒窗口超时、陈旧或数据缺失",
          "P2 采样判定 LATE / STALE / DATA_MISSING",
          "ENTRY_BLOCK"),
    _rule("STK_R2_FALLBACK_SWITCH", "BOOK_SAMPLING_R2", "首选受阻触发独立 R2 备选切换",
          "PURE / FUSED 首选触发市场拒绝白名单后激活 R2 窗口，评估 R2 个股相对母 ETF 对照收益",
          "FALLBACK_SWITCH"),
    _rule("STK_EXIT_STOP_AND_TRAIL", "STOCK_DYNAMIC_EXIT", "个股分板止损、阶梯移动止盈与炸板退出",
          "P3-B 动态退出（非 14:50 TIME_EXIT），对比 14:50 时间退出对照收益",
          "DYNAMIC_EXIT"),
    _rule("STK_EXIT_LIMIT_DOWN_BLOCK", "STOCK_DYNAMIC_EXIT", "T+1..T+3 跌停锁死受阻与截断",
          "P3-B 动态退出遭遇 LIMIT_DOWN_BLOCKED / EXIT_PENDING_LIMIT_DOWN / CENSORED_T3 / RELEASE_PRICE_UNKNOWN",
          "EXIT_HOLD"),
)
RULES = {row["rule_id"]: row for row in CATALOG}

REASON_TEXT = {
    "PHASE_MAINTAIN": "维持阶段，非入场信号",
    "PHASE_WEAKEN": "减弱阶段，非入场信号",
    "PHASE_UNKNOWN": "阶段未知，非入场信号",
    "REUSED": "重复证据，不计主榜",
    "MAPPING_GAP": "权重映射缺失或不完整",
    "ETF_QUOTE_INVALID": "母 ETF 冻结报价无效",
    "ETF_QUOTE_AGE_EXCEEDED": "母 ETF 冻结报价超 120s",
    "OUT_OF_SCOPE": "非沪深主板/创业板/科创板",
    "EXCLUDED_ST": "ST/退市风险警示",
    "EXCLUDED_HALTED": "停牌剔除",
    "STATUS_UNKNOWN": "状态源缺失未就绪",
    "NO_NORMAL_PRICE_LIMIT": "无常规涨跌幅限制",
    "ADV5_BELOW_THRESHOLD": "ADV5 < 2 亿元",
    "ADV5_DATA_MISSING": "ADV5 缺 5 日完整日线",
    "CHASE_GAIN_EXCEEDED": "盘中涨幅超禁追高上限",
    "AT_LIMIT_UP": "冻结时刻已涨停",
    "STOCK_QUOTE_MISSING": "缺个股冻结报价",
    "STOCK_QUOTE_STALE": "个股冻结报价超 120s",
    "STOCK_QUOTE_FUTURE": "个股报价晚于截点",
    "STOCK_QUOTE_BAD_TIME": "个股报价时间异常",
    "STOCK_QUOTE_FIELDS_MISSING": "个股报价字段缺失",
    "STOCK_QUOTE_INVALID_VALUES": "个股报价数值无效",
    "STOCK_ETF_SKEW_EXCEEDED": "股基报价偏差超 60s",
    "LIMIT_LOCKED": "锁榜后封死涨停",
    "LIMIT_POLICY": "涨停价限买拦截",
    "CHASE_GUARD": "卖一价突破禁追高线",
    "NO_ASK": "五档无卖盘",
    "THIN_BOOK": "卖一量不足最小委托单位",
    "LATE": "超出 30 秒采样窗口",
    "STALE": "报价或盘口陈旧",
    "DATA_MISSING": "五档或报价缺失",
}


def _dec(value):
    if value is None or value == "" or isinstance(value, bool):
        return None
    try:
        d = Decimal(str(value))
        return d if d.is_finite() else None
    except (InvalidOperation, ValueError, TypeError):
        return None


def _json(value):
    if value is None:
        return None
    if isinstance(value, (str, bytes)):
        return json.loads(value, parse_float=str)
    return value


def _text(value, quant=None):
    if value is None:
        return None
    return str(value.quantize(quant)) if quant is not None else str(value)


def _mean(values):
    vals = [v for v in values if v is not None]
    return _text(sum(vals, Decimal(0)) / len(vals), Decimal("0.000001")) if vals else None


def _signed_verdict(val):
    if val is None:
        return "PENDING"
    if val > 0:
        return "AVOIDED_RISK"
    if val < 0:
        return "MISSED_PROFIT"
    return "NEUTRAL"


def _has(conn, table):
    return conn.execute("SELECT to_regclass(%s)", (table,)).fetchone()[0] is not None


def _board_spec(board_type):
    if board_type == "CHINEXT":
        return "0.20", 100, 100
    if board_type == "STAR":
        return "0.20", 200, 1
    return "0.10", 100, 100


def _parse_query(query_string, today):
    params = parse_qs(query_string or "", keep_blank_values=False, max_num_fields=8)
    allowed = {"start", "end", "mode", "strategy_version"}
    unknown = set(params) - allowed
    if unknown:
        raise ValueError(f"unsupported query parameter: {sorted(unknown)[0]}")
    out = {}
    for k, vals in params.items():
        if len(vals) != 1:
            raise ValueError(f"duplicate query parameter: {k}")
        out[k] = vals[0]
    mode = out.get("mode", "ALL")
    if mode not in ("ALL", "FORWARD", "REPLAY"):
        raise ValueError("invalid mode")
    start, end = co._dates(out, today)
    return start, end, mode, out.get("strategy_version")


def _load_stock_bars(conn, days, codes, as_of):
    """Load stock daily bars from global ``supplier_daily_bars`` into {day: {code: row}}."""
    if not days or not codes or not _has(conn, "supplier_daily_bars"):
        return {}
    rows = conn.execute(
        """SELECT d.trade_date::text, d.code, d.open::text, d.high::text, d.low::text,
                  d.close::text, d.pre_close::text
           FROM supplier_daily_bars d JOIN supplier_batches b ON b.batch_id=d.batch_id
           WHERE b.collected_at<=%s AND d.trade_date = ANY(%s::date[]) AND d.code = ANY(%s::text[])""",
        (as_of, sorted(set(days)), sorted(set(codes))),
    ).fetchall()
    out = defaultdict(dict)
    for d_str, code, o, h, l, c, pc in rows:
        if None in (o, h, l, c):
            continue
        out[d_str][code] = dict(open=o, high=h, low=l, close=c, pre_close=pc)
    return out


def _measured_atr20(symbol, day, days, bars):
    prior = [d for d in days if d < day]
    for lag in range(ATR_LAG_DAYS):
        end = len(prior) - lag
        if end < 20:
            continue
        window = prior[end - 20:end]
        total, ok = Decimal(0), True
        for i, d in enumerate(window):
            row = (bars.get(d) or {}).get(symbol)
            if not row:
                ok = False
                break
            high, low = _dec(row.get("high")), _dec(row.get("low"))
            base = _dec(row.get("pre_close"))
            if base is None or base <= 0:
                prev_idx = len(prior) - lag - 20 + i - 1
                if prev_idx >= 0:
                    prev_row = (bars.get(prior[prev_idx]) or {}).get(symbol)
                    base = _dec(prev_row.get("close")) if prev_row else None
            if high is None or low is None or base is None or min(low, base) <= 0 or high < low:
                ok = False
                break
            total += max(high - low, abs(high - base), abs(low - base)) / base
        if ok:
            return (total / 20).quantize(Decimal("0.000001"))
    return None


def _touch_outcome(ref, day, symbol, days, bars):
    """Fixed 3-session touch (+2.2% / -2.0%) for 4-track comparison parity with ETF tracking."""
    ref = _dec(ref)
    if ref is None or ref <= 0:
        return dict(touch=None, t1=None, m3_max=None, m3_min=None)
    sessions = co.sessions_after(days, day, TOUCH_SESSIONS)
    avail = []
    for later in sessions:
        if later not in bars:
            break
        row = bars[later].get(symbol)
        if not row:
            break
        avail.append(row)
    if not avail:
        return dict(touch=None, t1=None, m3_max=None, m3_min=None)
    t1 = Decimal(avail[0]["close"]) / ref - 1
    m3_max = max(Decimal(r["high"]) for r in avail) / ref - 1
    m3_min = min(Decimal(r["low"]) for r in avail) / ref - 1
    up = ref * (1 + TOUCH_TARGET)
    dn = ref * (1 - TOUCH_STOP)
    touch = None
    for r in avail:
        o, h, l = Decimal(r["open"]), Decimal(r["high"]), Decimal(r["low"])
        if o >= up:
            touch = "TARGET"
            break
        if o <= dn:
            touch = "STOP"
            break
        hit_up, hit_dn = h >= up, l <= dn
        if hit_up and hit_dn:
            touch = "BOTH"
            break
        if hit_up:
            touch = "TARGET"
            break
        if hit_dn:
            touch = "STOP"
            break
    if touch is None and len(avail) >= TOUCH_SESSIONS:
        touch = "TIMEOUT"
    return dict(touch=touch, t1=t1, m3_max=m3_max, m3_min=m3_min)


def _stock_entry_outcome(
    ref,
    day,
    symbol,
    days,
    bars,
    *,
    budget,
    asset_type="STOCK",
    board_type="MAINBOARD",
    exec_rules=None,
    lines=None,
    limit_ratio="0.10",
    day_schedule=None,
    measured_atr=None,
):
    """Causal threshold-based T+1..max_days simulation honoring stock board lot rules."""
    ref = _dec(ref)
    budget = money(_dec(budget) or Decimal("10000.00"))
    rules = exec_rules or STOCK_RULES
    if ref is None or ref <= 0:
        return dict(status="NO_REF", verdict="PENDING", touch_first=None, t1=None, eval_return=None, impact=None, amount=budget)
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

    if asset_type == "STOCK":
        _, min_qty, step_qty = _board_spec(board_type)
    else:
        min_qty, step_qty = 100, 100

    horizon = max_days
    if day_schedule:
        horizon = max(int(s["lines"]["max_days"]) for s in day_schedule.values())
    if measured_atr is not None:
        horizon += ATR_EXEMPT_DAYS
    avail = []
    for later in co.sessions_after(days, day, horizon):
        if later not in bars:
            break
        if symbol not in bars[later]:
            return dict(status="NO_BAR", verdict="PENDING", touch_first=None, t1=None, eval_return=None, impact=None, amount=budget)
        avail.append((later, bars[later][symbol]))
    if not avail:
        return dict(status="PENDING", verdict="PENDING", touch_first=None, t1=None, eval_return=None, impact=None, amount=budget)

    t1 = Decimal(avail[0][1]["close"]) / ref - 1
    quantity = affordable(budget, rules, ref, step_qty)
    if quantity < min_qty:
        return dict(status="COMPLETE", touch_first="UNFILLABLE", t1=t1, eval_return=None,
                    impact=Decimal("0.00"), amount=budget, verdict="NEUTRAL")

    book = new_book(rules)
    book["cash"] = str(money(budget + Decimal("1000.00")))
    buy_fill = buy(book, rules, quantity, ref, date.fromisoformat(day), date.fromisoformat(avail[0][0]))
    up, down = ref * (1 + target_pct), ref * (1 - stop_pct)
    arm_px, high_px = ref * (1 + arm_pct), ref * (1 + high_pct)
    peak, trail, armed_floor = ref, None, None
    reduced, touch = False, None

    def dd_rate(cur_peak):
        return dd_pct * Decimal("0.75") if cur_peak >= high_px else dd_pct

    def sell_out(count, price, when):
        if count > 0:
            sell(book, rules, count, price, date.fromisoformat(when))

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
                    return dict(status="COMPLETE", touch_first="BOTH", t1=t1, eval_return=None,
                                impact=Decimal("0.00"), amount=budget, verdict="NEUTRAL")
                if o >= up or h >= up:
                    touch = "TARGET"
                    sale_px = o if o >= up else up
                    half = floor_lot(Decimal(shares(book)) / 2, step_qty)
                    if half < min_qty:
                        sell_out(shares(book), sale_px, when)
                        break
                    sell_out(half, sale_px, when)
                    reduced = True
                    armed_floor = max(armed_floor, ref * target_factor)
                    peak = max(peak, o if o >= up else h)
                    trail = max(armed_floor, peak * (1 - dd_rate(peak)))
                    if o >= up and l <= trail:
                        return dict(status="COMPLETE", touch_first="BOTH", t1=t1, eval_return=None,
                                    impact=Decimal("0.00"), amount=budget, verdict="NEUTRAL")
                    continue
                if l <= armed_floor:
                    sell_out(shares(book), armed_floor, when)
                    touch = "BREAKEVEN"
                    break
            else:
                if o >= up:
                    touch = "TARGET"
                    half = floor_lot(Decimal(shares(book)) / 2, step_qty)
                    if half < min_qty:
                        sell_out(shares(book), o, when)
                        break
                    sell_out(half, o, when)
                    reduced = True
                    armed_floor = ref * target_factor
                    peak = max(peak, o)
                    trail = max(armed_floor, peak * (1 - dd_rate(peak)))
                    if l <= trail:
                        return dict(status="COMPLETE", touch_first="BOTH", t1=t1, eval_return=None,
                                    impact=Decimal("0.00"), amount=budget, verdict="NEUTRAL")
                    continue
                if o <= down:
                    sell_out(shares(book), o, when)
                    touch = "STOP"
                    break
                if h >= up and l <= down:
                    return dict(status="COMPLETE", touch_first="BOTH", t1=t1, eval_return=None,
                                impact=Decimal("0.00"), amount=budget, verdict="NEUTRAL")
                if h >= up:
                    touch = "TARGET"
                    half = floor_lot(Decimal(shares(book)) / 2, step_qty)
                    if half < min_qty:
                        sell_out(shares(book), up, when)
                        break
                    sell_out(half, up, when)
                    reduced = True
                    armed_floor = ref * target_factor
                    peak = max(peak, h)
                    trail = max(armed_floor, peak * (1 - dd_rate(peak)))
                    continue
                if l <= down:
                    sell_out(shares(book), down, when)
                    touch = "STOP"
                    break
            if h >= arm_px:
                armed_floor = ref * arm_factor
            if h > peak:
                peak = h
        else:
            if o <= trail:
                sell_out(shares(book), o, when)
                break
            if h > peak:
                peak = h
                trail = max(trail, armed_floor or Decimal(0), peak * (1 - dd_rate(peak)))
            if l <= trail:
                sell_out(shares(book), trail, when)
                break
        if index >= stagnant_days and index < max_days and c / ref - 1 < stagnant_ret:
            sell_out(shares(book), c, when)
            touch = touch or "STAGNANT"
            break
        if index >= max_days:
            if measured_atr is not None and index < max_days + ATR_EXEMPT_DAYS and c / ref - 1 >= measured_atr:
                continue
            sell_out(shares(book), c, when)
            touch = touch or "TIMEOUT"
            break

    if shares(book) > 0:
        if len(avail) < max_days:
            return dict(status="PENDING", touch_first=touch, t1=t1, eval_return=None, impact=None, amount=budget, verdict="PENDING")
        sell_out(shares(book), Decimal(avail[-1][1]["close"]), avail[-1][0])
        touch = touch or "TIMEOUT"

    cost = decimal(buy_fill["amount"]) + decimal(buy_fill["fee"])
    pnl = money(decimal(book["realized"]))
    ret = pnl / cost if cost > 0 else Decimal(0)
    impact = -pnl
    return dict(
        status="COMPLETE",
        touch_first=touch,
        t1=t1,
        eval_return=ret,
        impact=impact,
        amount=money(cost),
        verdict=_signed_verdict(impact),
    )


def _select_runs(raw_runs, mode):
    """Deduplicate (report_id, etf) preferring FORWARD over REPLAY when mode == ALL."""
    if mode in ("FORWARD", "REPLAY"):
        return [r for r in raw_runs if r["mode"] == mode]
    grouped = {}
    for r in raw_runs:
        key = (r["report_id"], r["etf"])
        prev = grouped.get(key)
        if prev is None or (r["mode"] == "FORWARD" and prev["mode"] != "FORWARD"):
            grouped[key] = r
    return sorted(grouped.values(), key=lambda x: (x["trade_date"], x["slot"], x["id"]))


def _summarize_track(items):
    decided = [x for x in items if x["touch"] in ("TARGET", "STOP", "BOTH", "TIMEOUT")]
    n = len(items)
    d = len(decided)
    targets = sum(1 for x in decided if x["touch"] == "TARGET")
    stops = sum(1 for x in decided if x["touch"] == "STOP")
    t1_vals = [x["t1"] for x in items if x["t1"] is not None]
    t1_up = sum(1 for v in t1_vals if v > 0)
    return dict(
        samples=n,
        decided=d,
        target_first=_text(Decimal(targets) / d, Decimal("0.0001")) if d else None,
        stop_first=_text(Decimal(stops) / d, Decimal("0.0001")) if d else None,
        t1_up=_text(Decimal(t1_up) / len(t1_vals), Decimal("0.0001")) if t1_vals else None,
        mean_t1_close=_mean(t1_vals),
        eval_count=sum(x["eval_return"] is not None for x in items),
        mean_eval_return=_mean([x["eval_return"] for x in items]),
        mean_3d_max=_mean([x["m3_max"] for x in items]),
        mean_3d_min=_mean([x["m3_min"] for x in items]),
    )


_TrackingCache = dims.SnapshotCache
_results = _TrackingCache()


def _tracking_state(account):
    """Ignore live marks and balances. Only strategy revisions are read from trade history."""
    if not account:
        return {}
    state = {key: account.get(key) for key in (
        "capital", "execution_rules", "parameters", "parameters_version", "parameter_history",
        "strategy_revision", "revision_history",
    )}
    if state["revision_history"]:
        # Preserve _revision_at's first-seen order for historical revision IDs.
        def revisions(rows):
            return [{"strategy_revision": row["strategy_revision"]} for row in rows if row.get("strategy_revision")]

        state["orders"] = revisions(account.get("orders", ()))
        state["positions"] = dict(enumerate(revisions(account.get("positions", {}).values())))
        state["closed_cycles"] = revisions(account.get("closed_cycles", ()))
    return state


def _compute(ledger, calendar, query_string="", *, now=None):
    now = (now or datetime.now(CHINA)).astimezone(CHINA)
    start, end, mode, strategy_version = _parse_query(query_string, now.date())
    day_set = {d.isoformat() if hasattr(d, "isoformat") else str(d) for d in (calendar or ())}

    with ledger._connect() as conn, conn.transaction():
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        if not _has(conn, "stk_pen_runs"):
            return dict(status="NOT_ENABLED", range=dict(start=start, end=end), mode=mode, label_version=EVAL_VERSION)

        state = _tracking_state(read_live_account(conn, ledger.ns))
        days = set(day_set)
        if _has(conn, "supplier_trade_calendar"):
            days |= {d.isoformat() for (d,) in conn.execute(
                "SELECT DISTINCT cal_date FROM supplier_trade_calendar WHERE exchange='SSE' AND is_open"
            ).fetchall()}
        days = sorted(days)
        first = conn.execute("SELECT min(trade_date)::text FROM stk_pen_runs WHERE ns=%s",(ledger.ns,)).fetchone()[0]
        markets, market_runs = dims.market_days(conn, days, start, end, now, ledger.ns)
        series = market_regime.stored_series(conn, at=now) if _has(conn, "supplier_market_batches") else {}

        param_sets = []
        if _has(conn, "exit_parameter_sets"):
            for version, status, params, eff_day, applied_at in conn.execute(
                """SELECT version, status, parameters, effective_date::text, applied_at
                   FROM exit_parameter_sets WHERE ns=%s AND status IN ('APPLIED', 'SUPERSEDED')
                   ORDER BY version ASC""",
                (ledger.ns,),
            ).fetchall():
                param_sets.append(dict(version=int(version), status=status, parameters=_json(params),
                                       effective_date=eff_day, applied_at=applied_at))

        where = ["r.ns=%s", "r.trade_date BETWEEN %s::date AND %s::date"]
        args = [ledger.ns, start, end]
        if strategy_version:
            where.append("r.strategy_version=%s")
            args.append(strategy_version)
        run_rows = conn.execute(
            f"""SELECT r.id, r.report_id, r.etf, r.strategy_version, r.mode, r.trade_date::text, r.slot,
                       r.account_revision, r.index_code, r.is_primary, r.status, r.error_code,
                       r.etf_frozen_quote, rep.cutoff, rep.reported_at
                FROM stk_pen_runs r
                JOIN stk_pen_reports rep ON rep.ns=r.ns AND rep.id=r.report_fk
                WHERE {' AND '.join(where)}
                ORDER BY r.trade_date, r.slot, r.id""",
            tuple(args),
        ).fetchall()
        raw_runs = [
            dict(id=r[0], report_id=r[1], etf=r[2], strategy_version=r[3], mode=r[4], trade_date=r[5],
                 slot=r[6], account_revision=r[7], index_code=r[8], is_primary=r[9], status=r[10],
                 error_code=r[11], etf_frozen_quote=_json(r[12]) or {},
                 cutoff=r[13].astimezone(CHINA) if r[13] else None,
                 reported_at=r[14].astimezone(CHINA) if r[14] else None)
            for r in run_rows
        ]
        runs = _select_runs(raw_runs, mode)
        run_by_id = {r["id"]: r for r in runs}
        run_ids = sorted(run_by_id)

        cands_by_run = defaultdict(list)
        picks_by_run = defaultdict(dict)
        entries_by_run = defaultdict(list)
        gates_by_run = defaultdict(list)
        fallbacks_by_run = defaultdict(list)
        exits_by_run = defaultdict(list)

        if run_ids:
            for row in conn.execute(
                """SELECT run_id, stock_code, board_type, weight_rank, weight, frozen_quote, eligible,
                          primary_filter_reason, filter_reasons, g, pen, f_score, q_score, pure_rank, fused_rank
                   FROM stk_pen_candidates WHERE ns=%s AND run_id=ANY(%s) ORDER BY run_id, weight_rank""",
                (ledger.ns, run_ids),
            ).fetchall():
                cands_by_run[row[0]].append(dict(
                    run_id=row[0], stock_code=row[1], board_type=row[2] or "MAINBOARD", weight_rank=row[3],
                    weight=_dec(row[4]), frozen_quote=_json(row[5]) or {}, eligible=row[6],
                    primary_filter_reason=row[7], filter_reasons=_json(row[8]) or [],
                    g=_dec(row[9]), pen=_dec(row[10]) or Decimal(0),
                    f_score=_dec(row[11]), q_score=_dec(row[12]), pure_rank=row[13], fused_rank=row[14],
                ))

            for rid, trk, sym, rank, r2_sym, eid, emp_rsn in conn.execute(
                "SELECT run_id, track, symbol, rank, r2_symbol, entry_id, empty_reason FROM stk_pen_picks WHERE ns=%s AND run_id=ANY(%s)",
                (ledger.ns, run_ids),
            ).fetchall():
                picks_by_run[rid][trk] = dict(track=trk, symbol=sym, rank=rank, r2_symbol=r2_sym, entry_id=eid, empty_reason=emp_rsn)

            for row in conn.execute(
                """SELECT id, run_id, window_id, symbol, purpose, asset_type, status, reason,
                          ask1, entry_price, frozen_last, decision_at, quote_source_at, book_source_at
                   FROM stk_pen_entries WHERE ns=%s AND run_id=ANY(%s) AND decision_at<=%s ORDER BY id""",
                (ledger.ns, run_ids, now),
            ).fetchall():
                entries_by_run[row[1]].append(dict(
                    id=row[0], run_id=row[1], window_id=row[2], symbol=row[3], purpose=row[4],
                    asset_type=row[5], status=row[6], reason=row[7],
                    ask1=_dec(row[8]), entry_price=_dec(row[9]), frozen_last=_dec(row[10]),
                    decision_at=row[11].astimezone(CHINA) if row[11] else None,
                    quote_source_at=row[12], book_source_at=row[13],
                ))

            for rid, layer, rg, raw_code in conn.execute(
                "SELECT run_id, layer, reason_group, raw_code FROM stk_pen_gates WHERE ns=%s AND run_id=ANY(%s)",
                (ledger.ns, run_ids),
            ).fetchall():
                gates_by_run[rid].append(dict(layer=layer, reason_group=rg, raw_code=raw_code))

            for row in conn.execute(
                """SELECT run_id, track, trigger_reason, activated_at, r2_symbol, etf_symbol,
                          r2_entry_id, paired_etf_entry_id, status
                   FROM stk_pen_fallbacks WHERE ns=%s AND run_id=ANY(%s) AND activated_at<=%s""",
                (ledger.ns, run_ids, now),
            ).fetchall():
                fallbacks_by_run[row[0]].append(dict(
                    run_id=row[0], track=row[1], trigger_reason=row[2],
                    activated_at=row[3].astimezone(CHINA) if row[3] else None,
                    r2_symbol=row[4], etf_symbol=row[5], r2_entry_id=row[6],
                    paired_etf_entry_id=row[7], status=row[8],
                ))

            for row in conn.execute(
                """SELECT DISTINCT ON (s.entry_id)
                          s.run_id, s.entry_id, e.symbol, s.board_type, s.trade_date::text,
                          s.trigger_at, s.trigger_reason, s.exit_status, s.blocked_reason,
                          s.flags, s.exit_ret_net, s.time_exit_control, s.last_mark_ret_net, s.stock_version, s.stock_regime
                   FROM stk_pen_sim_exits s
                   JOIN stk_pen_entries e ON e.ns=s.ns AND e.id=s.entry_id
                   WHERE s.ns=%s AND s.run_id=ANY(%s) AND s.available_at<=%s
                   ORDER BY s.entry_id, (s.stock_version IS NOT NULL) DESC, s.available_at DESC, s.revision DESC, s.id DESC""",
                (ledger.ns, run_ids, now),
            ).fetchall():
                exits_by_run[row[0]].append(dict(
                    run_id=row[0], entry_id=row[1], symbol=row[2], board_type=row[3] or "MAINBOARD",
                    trade_date=row[4], trigger_at=row[5].astimezone(CHINA) if row[5] else None,
                    trigger_reason=row[6], exit_status=row[7], blocked_reason=row[8],
                    flags=_json(row[9]) or [], exit_ret_net=_dec(row[10]),
                    time_exit_control=_json(row[11]) or {}, last_mark_ret_net=_dec(row[12]), stock_version=row[13], stock_regime=row[14],
                ))

        stock_param_sets = []
        if _has(conn, "stk_pen_exit_parameter_sets"):
            for sv, sp_raw, s_eff, s_app in conn.execute(
                """SELECT version, parameters, effective_date::text, applied_at
                   FROM stk_pen_exit_parameter_sets
                   WHERE ns=%s AND status IN ('APPLIED', 'SUPERSEDED') AND applied_at IS NOT NULL
                   ORDER BY applied_at ASC, version ASC""",
                (ledger.ns,),
            ).fetchall():
                stock_param_sets.append(dict(version=int(sv), parameters=_json(sp_raw),
                                             effective_date=s_eff,
                                             applied_at=s_app.astimezone(CHINA)))

        stock_obs_bars = defaultdict(dict)
        stock_obs_limits = defaultdict(dict)
        if stock_param_sets and run_ids and _has(conn, "stk_pen_observations"):
            obs_days = sorted({d for ds in {r["trade_date"] for r in runs} for d in co.sessions_after(days, ds, 3)})
            if obs_days:
                for sym, d_val, raw in conn.execute(
                    """SELECT DISTINCT ON (symbol, trade_date) symbol, trade_date, payload
                       FROM stk_pen_observations
                       WHERE ns=%s AND dataset='KLINE_1M' AND trade_date=ANY(%s::date[])
                         AND available_at<=%s AND source_at<=received_at AND received_at<=available_at
                         AND quality='VALID'
                       ORDER BY symbol, trade_date, available_at DESC, batch_id DESC""",
                    (ledger.ns, obs_days, now),
                ).fetchall():
                    stock_obs_bars[sym][d_val.isoformat()] = (_json(raw) or {}).get("bars") or []
                for sym, d_val, raw in conn.execute(
                    """SELECT DISTINCT ON (symbol, trade_date) symbol, trade_date, payload
                       FROM stk_pen_observations
                       WHERE ns=%s AND dataset='INSTRUMENT' AND trade_date=ANY(%s::date[])
                         AND available_at<=%s AND source_at<=received_at AND received_at<=available_at
                         AND quality='VALID'
                       ORDER BY symbol, trade_date, available_at DESC, batch_id DESC""",
                    (ledger.ns, obs_days, now),
                ).fetchall():
                    pl = _json(raw) or {}
                    stock_obs_limits[sym][d_val.isoformat()] = {"limit_up": pl.get("limit_up"), "limit_down": pl.get("limit_down")}

        # Load daily bars for all referenced stocks & parent ETFs.
        closed = set(co.closed_days(days, now))
        param_tables = [exits.PARAMETERS]
        for row in param_sets:
            if _valid_param_table(row.get("parameters")):
                param_tables.append(exits.normalize_parameters(row["parameters"]))
        if _valid_param_table(state.get("parameters")):
            param_tables.append(exits.normalize_parameters(state["parameters"]))
        sched_horizon = max(7, max(int(p[reg][7]) for p in param_tables for reg in exits.PARAMETERS))
        max_horizon = sched_horizon + ATR_EXEMPT_DAYS

        needed_set = set()
        session_windows = {}
        for day_s in {r["trade_date"] for r in runs}:
            if day_s in closed:
                needed_set.add(day_s)
            future = co.sessions_after(days, day_s, max_horizon)
            prior_days = [d for d in days if d < day_s]
            # Keep unclosed sessions for the simulation's pending/missing-bar
            # checks, but only load bars already available at this cutoff.
            window = prior_days[-(20 + ATR_LAG_DAYS + 1):] + future
            session_windows[day_s] = window
            needed_set.update(d for d in window if d in closed)
        needed = sorted(needed_set)

        stock_codes = {c["stock_code"] for cl in cands_by_run.values() for c in cl}
        etf_codes = {r["etf"] for r in runs}
        stock_bars = _load_stock_bars(conn, needed, stock_codes, now) if needed and stock_codes else {}
        etf_bars = co.load_bars(ledger, needed, etf_codes, as_of=now) if needed and etf_codes else {}

    # Fingerprint the actual inputs rather than just the latest run: backfills,
    # revised exits and corrected bars can all change a previously read date.
    inputs = dict(
        markets=markets, market_runs=market_runs, state=state, param_sets=param_sets,
        stock_param_sets=stock_param_sets, stock_obs_bars=dict(stock_obs_bars), stock_obs_limits=dict(stock_obs_limits),
        days=days, series=series, runs=runs,
        cands_by_run=cands_by_run, picks_by_run=picks_by_run, entries_by_run=entries_by_run,
        gates_by_run=gates_by_run, fallbacks_by_run=fallbacks_by_run, exits_by_run=exits_by_run,
        stock_bars=stock_bars, etf_bars=etf_bars, session_windows=session_windows, sched_horizon=sched_horizon,
    )
    digest = sha256(json.dumps(inputs, sort_keys=True, default=str, ensure_ascii=False,
                               separators=(",", ":")).encode()).digest()
    key = (ledger.ns, start, end, mode, strategy_version, EVAL_VERSION, dims.enabled("RULE_DIMENSIONS"), now.date(), digest)
    data = _results.get(key, lambda: _evaluate(**inputs))
    # Current parameters can take effect between requests without a DB write.
    data["thresholds"] = _threshold_snapshot(state, param_sets, data.pop("versions_used"), now)
    data["impacts"].update(available_days=[d for d in days if d<=now.date().isoformat()][-401:],
                           earliest=max(first or start,(now.date()-timedelta(days=400)).isoformat()))
    data.update(observed_at=now.isoformat(), range=dict(start=start, end=end), mode=mode)
    return data


def _evaluate(*, state, param_sets, days, series, runs, cands_by_run, picks_by_run, entries_by_run,
              gates_by_run, fallbacks_by_run, exits_by_run, stock_bars, etf_bars, session_windows, sched_horizon,
              markets=None, market_runs=None, stock_param_sets=(), stock_obs_bars=None, stock_obs_limits=None):
    capital = decimal(state["capital"]) if state.get("capital") else STANDARD_CAPITAL
    etf_exec = execution_rules(state) if state else ExecutionRules("etf_default")
    # Helpers for causal market regime & threshold schedules.
    regime_cache = {}

    def regimes_of(day_s):
        if day_s not in regime_cache:
            before = [d for d in days if d < day_s]
            regime_cache[day_s] = (
                market_regime.classify(series, before[-1], "DUAL")["market_regime"]
                if before and series else "RANGE_ROTATION"
            )
        return regime_cache[day_s]

    # All lookups are scoped to this snapshot. Intraday revisions and parameter
    # changes must be resolved at the exact cutoff, not just the trading date.
    @lru_cache(maxsize=1024)
    def parameters_at(at):
        return _parameters_at(state, param_sets, at)

    @lru_cache(maxsize=1024)
    def revision_at(at):
        rev = _revision_at(state, at)
        return rev if isinstance(rev, dict) and "fallback_atr" in rev else None

    @lru_cache(maxsize=4096)
    def measured_atr(symbol, day_s, asset_type):
        bars = etf_bars if asset_type == "ETF" else stock_bars
        return _measured_atr20(symbol, day_s, session_windows[day_s], bars)

    sched_cache = {}
    versions_used = set()

    def resolve_thresholds(symbol, day_s, at_dt, asset_type, board_type):
        if asset_type == "STOCK":
            # Stock exits must be read from the entry-linked minute ledger only.
            return None, None, None, None, None, None, stock_bars
        regime = regimes_of(day_s)
        if regime not in exits.PARAMETERS:
            regime = "RANGE_ROTATION"
        ver, params, _ = parameters_at(at_dt)
        versions_used.add(ver)
        lim = "0.10" if asset_type == "ETF" else _board_spec(board_type)[0]
        bars = etf_bars if asset_type == "ETF" else stock_bars
        atr_raw = measured_atr(symbol, day_s, asset_type)
        rev = revision_at(at_dt)
        # Lines and schedules depend on volatility, not the symbol. Revision
        # objects belong to the account snapshot and stay alive for this read.
        sk = (day_s, ver, lim, atr_raw, id(rev))
        if sk not in sched_cache:
            lines = exits.levels(regime, str(atr_raw) if atr_raw is not None else None, lim, params, revision=rev)
            schedule = _holding_day_schedule(
                day_s, regime, atr_raw, lim, ver, params, rev, state, param_sets, session_windows[day_s],
                regimes_of, sched_horizon,
                parameters_at=parameters_at,
            )
            sched_cache[sk] = lines, schedule
        lines, schedule = sched_cache[sk]
        return ver, regime, atr_raw, lines, lim, schedule, bars

    def stock_params_at(at_dt):
        chosen = None
        for row in stock_param_sets or ():
            if row["applied_at"] <= at_dt:
                chosen = row
        return chosen

    def eval_blocked_stock_with_version(symbol, ref, day_s, at_dt, board_type, budget):
        """Causal minute-bar exit using ONLY an active stock threshold version; never uses ETF parameters."""
        chosen = stock_params_at(at_dt)
        if chosen is None or ref is None or ref <= 0 or board_type not in ("MAINBOARD", "CHINEXT", "STAR"):
            return None
        later_days = co.sessions_after(days, day_s, 3)
        if not later_days:
            return None
        sym_bars = (stock_obs_bars or {}).get(symbol) or {}
        sym_lims = (stock_obs_limits or {}).get(symbol) or {}
        if not sym_bars.get(later_days[0]) or not sym_lims.get(later_days[0]):
            return None
        regime = regimes_of(day_s)
        if regime not in exits.PARAMETERS:
            return None
        from .exit_replay import simulate_exit
        from .exit_thresholds import params as parse_stock_params
        from . import STOCK_ROUNDTRIP_BPS
        cfg = parse_stock_params(chosen["parameters"][board_type][regime])
        all_bars = [b for ds in later_days for b in sym_bars.get(ds, ())]
        if not all_bars:
            return None
        try:
            sim = simulate_exit(
                entry_price=ref, board_type=board_type, trade_date=day_s, params=cfg,
                window_days=later_days, raw_bars=all_bars,
                daily_limits={ds: sym_lims[ds] for ds in later_days if ds in sym_lims},
                roundtrip_bps=STOCK_ROUNDTRIP_BPS,
            )
        except (ValueError, KeyError, TypeError, ArithmeticError):
            return None
        if sim.get("exit_status") != "EXITED_SIM" or sim.get("exit_ret_net") is None:
            return None
        ret = Decimal(str(sim["exit_ret_net"]))
        impact = -money(budget * ret)
        return dict(
            ver=chosen["version"], regime=regime, eval_return=ret, impact=impact,
            touch_first=sim.get("trigger_reason") or "EXITED_SIM", verdict=_signed_verdict(impact),
        )

    @lru_cache(maxsize=4096)
    def eval_stock_or_etf(symbol, ref, day_s, at_dt, asset_type, board_type, budget):
        ver, regime, atr_raw, lines, lim, sched, bars = resolve_thresholds(symbol, day_s, at_dt, asset_type, board_type)
        if asset_type == "STOCK":
            touch = _touch_outcome(ref, day_s, symbol, session_windows[day_s], bars)
            blocked = eval_blocked_stock_with_version(symbol, ref, day_s, at_dt, board_type, budget)
            if blocked is not None:
                return blocked["ver"], blocked["regime"], None, None, dict(
                    t1=touch["t1"], eval_return=blocked["eval_return"], impact=blocked["impact"],
                    touch_first=blocked["touch_first"], verdict=blocked["verdict"], amount=budget,
                ), touch
            pending = dict(t1=touch["t1"], eval_return=None, impact=None, touch_first=None,
                           verdict="PENDING", amount=budget)
            return ver, regime, atr_raw, lines, pending, touch
        rules = etf_exec
        sim = _stock_entry_outcome(
            ref, day_s, symbol, session_windows[day_s], bars, budget=budget,
            asset_type=asset_type, board_type=board_type, exec_rules=rules,
            lines=lines, limit_ratio=lim, day_schedule=sched, measured_atr=atr_raw,
        )
        touch = _touch_outcome(ref, day_s, symbol, session_windows[day_s], bars)
        return ver, regime, atr_raw, lines, sim, touch

    entry_by_id = {e["id"]: e for el in entries_by_run.values() for e in el}
    cand_map_by_run = {rid: {c["stock_code"]: c for c in cl} for rid, cl in cands_by_run.items()}

    # === Part 1: 4-track comparison ===
    track_all = {t: [] for t in TRACKS}
    track_fillable = {t: [] for t in TRACKS}
    bucket_rows = defaultdict(list)
    daily_acc = {t: defaultdict(lambda: {"all": [], "eval": [], "fill": []}) for t in TRACKS}
    agreement = {"primary_runs": 0, "ranked_runs": 0, "pure_fused_pairs": 0, "pure_fused_same": 0, "top_weight_fused_same": 0}
    export_rounds = []
    export_picks = []

    for r in runs:
        if not r["is_primary"]:
            continue
        rid = r["id"]
        day_s = r["trade_date"]
        at_dt = r["cutoff"] or r["reported_at"] or moment(f"{day_s}T{r['slot']}:00+08:00")
        agreement["primary_runs"] += 1
        if r["status"] == "RANKED":
            agreement["ranked_runs"] += 1
        picks = picks_by_run.get(rid, {})
        cmap = cand_map_by_run.get(rid, {})
        budget = _standard_budget(capital, regimes_of(day_s))

        syms = {t: (picks.get(t) or {}).get("symbol") for t in TRACKS}
        if syms["PURE"] and syms["FUSED"]:
            agreement["pure_fused_pairs"] += 1
            if syms["PURE"] == syms["FUSED"]:
                agreement["pure_fused_same"] += 1
        if syms["TOP_WEIGHT"] and syms["FUSED"] and syms["TOP_WEIGHT"] == syms["FUSED"]:
            agreement["top_weight_fused_same"] += 1

        export_rounds.append(dict(
            run_id=rid, report_id=r["report_id"], trade_date=day_s, slot=r["slot"],
            etf=r["etf"], mode=r["mode"], status=r["status"],
            top_weight=syms["TOP_WEIGHT"], pure=syms["PURE"], fused=syms["FUSED"],
            pure_fused_same=(syms["PURE"] == syms["FUSED"]) if (syms["PURE"] and syms["FUSED"]) else None,
        ))

        for t in TRACKS:
            pk = picks.get(t)
            if not pk or not pk["symbol"]:
                continue
            sym = pk["symbol"]
            is_etf = (t == "ETF" or sym == r["etf"])
            atype = "ETF" if is_etf else "STOCK"
            c_info = cmap.get(sym)
            btype = "MAINBOARD" if is_etf else (c_info["board_type"] if c_info else "MAINBOARD")
            ent = entry_by_id.get(pk["entry_id"]) if pk["entry_id"] else None
            is_fillable = bool(ent and ent["status"] == "FILLABLE")
            if is_fillable and ent["entry_price"]:
                ref = ent["entry_price"]
            elif is_etf:
                ref = _dec(r["etf_frozen_quote"].get("price_cny"))
            else:
                ref = _dec((c_info["frozen_quote"] if c_info else {}).get("price_cny"))
            ver, regime, atr_raw, lines, sim, touch = eval_stock_or_etf(sym, ref, day_s, at_dt, atype, btype, budget)
            if not is_etf:
                result = next((x for x in exits_by_run.get(rid, ()) if ent and x["entry_id"] == ent["id"]), None)
                ver = result["stock_version"] if result else None
                regime = result["stock_regime"] if result else None
                realized = result["exit_ret_net"] if (is_fillable and ver is not None and result["exit_status"] == "EXITED_SIM") else None
                sim = dict(sim, eval_return=realized)
            elif ent is not None and not is_fillable:
                sim = dict(sim, eval_return=None)
            item = dict(
                touch=touch["touch"], t1=touch["t1"], eval_return=sim["eval_return"],
                m3_max=touch["m3_max"], m3_min=touch["m3_min"],
            )
            track_all[t].append(item)
            if touch["t1"] is not None:
                daily_acc[t][day_s]["all"].append(touch["t1"])
            if sim["eval_return"] is not None:
                daily_acc[t][day_s]["eval"].append(sim["eval_return"])
            if is_fillable:
                track_fillable[t].append(item)
                if touch["t1"] is not None:
                    daily_acc[t][day_s]["fill"].append(touch["t1"])
            export_picks.append(dict(
                run_id=rid, report_id=r["report_id"], trade_date=day_s, slot=r["slot"],
                etf=r["etf"], track=t, symbol=sym, board_type=btype,
                ref_price=_text(ref), fillable=is_fillable,
                entry_status=ent["status"] if ent else "UNSETTLED",
                entry_reason=ent["reason"] if ent else None,
                touch_first=touch["touch"], t1_return=_text(touch["t1"], Decimal("0.000001")),
                eval_return=_text(sim["eval_return"], Decimal("0.000001")),
                m3_max=_text(touch["m3_max"], Decimal("0.000001")),
                m3_min=_text(touch["m3_min"], Decimal("0.000001")),
                parameters_version=ver, regime=regime,
            ))

        # Gain bucket distribution across eligible top-15 stock candidates.
        for c in cands_by_run.get(rid, ()):
            if not c["eligible"]:
                continue
            g = c["g"]
            if g is None:
                bkt = "UNKNOWN"
            elif g < Decimal("0.01"):
                bkt = "LOW"
            elif g <= Decimal("0.03"):
                bkt = "MID"
            else:
                bkt = "HIGH"
            ref = _dec(c["frozen_quote"].get("price_cny"))
            if ref is None or ref <= 0:
                continue
            ver, regime, atr_raw, lines, sim, touch = eval_stock_or_etf(
                c["stock_code"], ref, day_s, at_dt, "STOCK", c["board_type"], budget
            )
            bucket_rows[bkt].append(dict(
                touch=touch["touch"], t1=touch["t1"], eval_return=sim["eval_return"],
                m3_max=touch["m3_max"], m3_min=touch["m3_min"],
            ))

    tracks_out = {}
    for t in TRACKS:
        daily_list = []
        for day_s in sorted(daily_acc[t]):
            acc = daily_acc[t][day_s]
            daily_list.append(dict(
                trade_date=day_s,
                all_mean=_mean(acc["all"]),
                eval_mean=_mean(acc["eval"]),
                fillable_mean=_mean(acc["fill"]),
            ))
        tracks_out[t] = dict(
            all=_summarize_track(track_all[t]),
            fillable=_summarize_track(track_fillable[t]),
            daily=daily_list,
        )
    by_bucket_out = {b: _summarize_track(bucket_rows[b]) for b in ("LOW", "MID", "HIGH", "UNKNOWN") if bucket_rows[b]}

    # === Part 2: 18-rule stock penetration restriction tracking ===
    events = []

    def add_event(rule_id, r, symbol, *, asset_type="STOCK", board_type="MAINBOARD",
                  stage, reason, detail, ref=None, unfillable=False,
                  fixed_eval=None, fixed_t1=None, fixed_impact=None, fixed_touch=None,
                  compare_price=None, budget_override=None, stock_exit=None):
        rule = RULES[rule_id]
        day_s = r["trade_date"]
        at_dt = r["cutoff"] or r["reported_at"] or moment(f"{day_s}T{r['slot']}:00+08:00")
        budget = budget_override or _standard_budget(capital, regimes_of(day_s))
        if stock_exit is not None or fixed_impact is not None or fixed_eval is not None or rule_id == "STK_R2_FALLBACK_SWITCH":
            ver, regime, atr_raw, lines, _, _, _ = resolve_thresholds(symbol, day_s, at_dt, asset_type, board_type)
            impact = money(fixed_impact) if fixed_impact is not None else (
                money(budget * fixed_eval) if fixed_eval is not None else None
            )
            if stock_exit is not None:
                ver, regime = stock_exit["stock_version"], stock_exit["stock_regime"]
                atr_raw = lines = None
                impact = fixed_impact if ver is not None else None
            t1_val = fixed_t1
            ev_val = fixed_eval
            touch_first = fixed_touch
            verdict = _signed_verdict(impact)
            amt = budget
            use_ref = _dec(ref)
        elif unfillable:
            ver, regime, atr_raw, lines, _, _, bars = resolve_thresholds(symbol, day_s, at_dt, asset_type, board_type)
            use_ref = _dec(ref)
            later = co.sessions_after(days, day_s, 1)
            bar = (bars.get(later[0]) or {}).get(symbol) if later else None
            t1_val = Decimal(bar["close"]) / use_ref - 1 if bar and use_ref and use_ref > 0 else None
            ev_val = None
            impact = Decimal("0.00")
            touch_first = "UNFILLABLE"
            verdict = "NEUTRAL"
            amt = budget
        else:
            use_ref = _dec(ref)
            ver, regime, atr_raw, lines, sim, touch = eval_stock_or_etf(
                symbol, use_ref, day_s, at_dt, asset_type, board_type, budget
            )
            t1_val = sim["t1"]
            ev_val = sim["eval_return"]
            impact = sim["impact"]
            touch_first = sim["touch_first"]
            verdict = sim["verdict"]
            amt = sim["amount"]

        events.append(dict(
            rule_id=rule_id, category=rule["category"], mechanism=rule["mechanism"],
            trade_date=day_s, at=at_dt.isoformat(), slot=r["slot"], run_id=r["id"],
            etf=r["etf"], symbol=symbol, asset_type=asset_type, board_type=board_type,
            research_version=r.get("strategy_version"), research_mode=r.get("mode"),
            regime=regime, stage=stage, reason=reason, detail=detail,
            ref_price=_text(use_ref), compare_price=_text(_dec(compare_price)),
            t1_return=_text(t1_val, Decimal("0.000001")),
            eval_return=_text(ev_val, Decimal("0.000001")),
            touch_first=touch_first,
            budget_or_amount_cny=_text(amt),
            rule_impact_cny=_text(impact),
            verdict=verdict,
            parameters_version=ver,
            atr20=_text(atr_raw),
            threshold_lines=_compact_lines(lines) if lines else None,
            _impact=impact, _t1=t1_val, _eval=ev_val,
        ))

    for r in runs:
        rid = r["id"]
        day_s = r["trade_date"]
        etf_ref = _dec(r["etf_frozen_quote"].get("price_cny"))
        cmap = cand_map_by_run.get(rid, {})
        picks = picks_by_run.get(rid, {})
        budget = _standard_budget(capital, regimes_of(day_s))

        # 1. SIGNAL_UPSTREAM
        if not r["is_primary"]:
            rsn = r["error_code"] or "NOT_READY"
            if rsn.startswith("PHASE_") or rsn == "REUSED":
                add_event("STK_SIGNAL_PHASE_OR_REUSE", r, r["etf"], asset_type="ETF",
                          stage="母基信号筛选", reason=rsn,
                          detail=REASON_TEXT.get(rsn, rsn), ref=etf_ref)
            else:
                add_event("STK_PARENT_ETF_UNREADY", r, r["etf"], asset_type="ETF",
                          stage="母基准入筛选", reason=rsn,
                          detail=REASON_TEXT.get(rsn, rsn), ref=etf_ref)
            continue

        if r["status"] in ("MAPPING_GAP", "ETF_QUOTE_INVALID", "ISOLATED"):
            rsn = r["error_code"] or r["status"]
            add_event("STK_PARENT_ETF_UNREADY", r, r["etf"], asset_type="ETF",
                      stage="母基权重/报价", reason=rsn,
                      detail=REASON_TEXT.get(rsn, rsn), ref=etf_ref)

        # Diagnostic comparison: upstream ETF gates on primary runs (FUSED #1 pick).
        fused_pk = picks.get("FUSED")
        upstream_groups = {
            g["reason_group"] for g in gates_by_run.get(rid, ())
            if g["reason_group"] in ("BLOCKED_RED_LIGHT", "BLOCKED_CAPACITY", "BLOCKED_CHASE", "BLOCKED_DAILY_TREND")
        }
        if upstream_groups and fused_pk and fused_pk["symbol"]:
            fsym = fused_pk["symbol"]
            c_f = cmap.get(fsym)
            add_event("STK_UPSTREAM_RED_OR_LIMIT", r, fsym,
                      board_type=c_f["board_type"] if c_f else "MAINBOARD",
                      stage="上游门禁对照", reason=sorted(upstream_groups)[0],
                      detail="上游母 ETF 门禁：" + " / ".join(sorted(upstream_groups)),
                      ref=_dec((c_f["frozen_quote"] if c_f else {}).get("price_cny")))

        # 2 & 3. Candidate-level filters (UNIVERSE_BOARD_STATUS & CHASE_QUOTE_SCORING).
        for c in cands_by_run.get(rid, ()):
            if c["eligible"]:
                continue
            reasons = c["filter_reasons"] or ([c["primary_filter_reason"]] if c["primary_filter_reason"] else [])
            rsn = c["primary_filter_reason"] or (reasons[0] if reasons else "UNKNOWN")
            ref = _dec(c["frozen_quote"].get("price_cny"))
            detail = REASON_TEXT.get(rsn, rsn)
            if rsn == "OUT_OF_SCOPE":
                add_event("STK_OUT_OF_SCOPE", r, c["stock_code"], board_type=c["board_type"],
                          stage="范围过滤", reason=rsn, detail=detail, ref=ref)
            elif rsn in ("EXCLUDED_ST", "EXCLUDED_HALTED"):
                add_event("STK_ST_OR_HALTED", r, c["stock_code"], board_type=c["board_type"],
                          stage="状态过滤", reason=rsn, detail=detail, ref=ref,
                          unfillable=(rsn == "EXCLUDED_HALTED"))
            elif rsn in ("STATUS_UNKNOWN", "NO_NORMAL_PRICE_LIMIT"):
                add_event("STK_STATUS_OR_PRICE_LIMIT_GAP", r, c["stock_code"], board_type=c["board_type"],
                          stage="状态/涨跌幅门禁", reason=rsn, detail=detail, ref=ref)
            elif rsn in ("ADV5_BELOW_THRESHOLD", "ADV5_DATA_MISSING"):
                add_event("STK_ADV5_LIQUIDITY", r, c["stock_code"], board_type=c["board_type"],
                          stage="流动性过滤", reason=rsn, detail=detail, ref=ref)
            elif rsn == "CHASE_GAIN_EXCEEDED":
                g_pct = f"（当前 {c['g'] * 100:+.2f}%）" if c["g"] is not None else ""
                add_event("STK_CHASE_GAIN_HARD", r, c["stock_code"], board_type=c["board_type"],
                          stage="锁榜前禁追高", reason=rsn, detail=detail + g_pct, ref=ref)
            elif rsn == "AT_LIMIT_UP":
                add_event("STK_AT_LIMIT_UP_FROZEN", r, c["stock_code"], board_type=c["board_type"],
                          stage="锁榜前涨停", reason=rsn, detail=detail, ref=ref, unfillable=True)
            elif rsn.startswith("STOCK_QUOTE_") or rsn == "STOCK_ETF_SKEW_EXCEEDED":
                add_event("STK_QUOTE_STALE_OR_INVALID", r, c["stock_code"], board_type=c["board_type"],
                          stage="报价时效校验", reason=rsn, detail=detail, ref=None)

        # Diagnostic soft penalty: eligible candidate with pen > 0 whose unpenalized score exceeds #1.
        eligible = [c for c in cands_by_run.get(rid, ()) if c["eligible"]]
        if eligible:
            top_f = next((c for c in eligible if c["fused_rank"] == 1), None)
            for c in eligible:
                if c["pen"] <= 0 or c["fused_rank"] == 1 or top_f is None:
                    continue
                if c["f_score"] is not None and top_f["f_score"] is not None:
                    # Unpenalized right contribution would add 0.20 * pen (approx).
                    if c["f_score"] + Decimal("0.20") * c["pen"] > top_f["f_score"]:
                        add_event("STK_CHASE_SOFT_PENALTY", r, c["stock_code"], board_type=c["board_type"],
                                  stage="软扣分对照", reason="SOFT_PENALTY_15",
                                  detail=f"高涨幅软扣 {c['pen']} 分，现第 {c['fused_rank']} 名（首选 {top_f['stock_code']}）",
                                  ref=_dec(c["frozen_quote"].get("price_cny")))

        # 4. P2 sampling entry blocks & independent R2 fallback switch.
        for ent in entries_by_run.get(rid, ()):
            if ent["asset_type"] != "STOCK" or ent["status"] == "FILLABLE":
                continue
            rsn = ent["reason"] or ent["status"]
            c_e = cmap.get(ent["symbol"])
            btype = c_e["board_type"] if c_e else "MAINBOARD"
            ref = ent["ask1"] or ent["frozen_last"]
            detail = REASON_TEXT.get(rsn, rsn)
            if rsn in ("LIMIT_LOCKED", "LIMIT_POLICY"):
                add_event("STK_P2_LIMIT_LOCKED_OR_POLICY", r, ent["symbol"], board_type=btype,
                          stage="P2 五档采样", reason=rsn, detail=detail, ref=ref,
                          unfillable=(rsn == "LIMIT_LOCKED"))
            elif rsn == "CHASE_GUARD":
                add_event("STK_P2_CHASE_GUARD", r, ent["symbol"], board_type=btype,
                          stage="P2 五档采样", reason=rsn, detail=detail, ref=ref)
            elif rsn in ("NO_ASK", "THIN_BOOK"):
                add_event("STK_P2_THIN_OR_NO_ASK", r, ent["symbol"], board_type=btype,
                          stage="P2 五档采样", reason=rsn, detail=detail, ref=ref,
                          unfillable=(rsn == "NO_ASK"))
            elif rsn in ("LATE", "STALE", "DATA_MISSING"):
                ref = None
                add_event("STK_P2_DATA_OR_TIMING_FAULT", r, ent["symbol"], board_type=btype,
                          stage="P2 五档采样", reason=rsn, detail=detail, ref=ref)

        for fb in fallbacks_by_run.get(rid, ()):
            if fb["status"] != "SETTLED" or not fb["r2_entry_id"]:
                continue
            r2_e = entry_by_id.get(fb["r2_entry_id"])
            etf_e = entry_by_id.get(fb["paired_etf_entry_id"]) if fb["paired_etf_entry_id"] else None
            if not r2_e or not r2_e["symbol"]:
                continue
            c_r2 = cmap.get(r2_e["symbol"])
            btype = c_r2["board_type"] if c_r2 else "MAINBOARD"
            at_dt = r["cutoff"] or moment(f"{day_s}T{r['slot']}:00+08:00")
            r2_ref = r2_e["entry_price"] if r2_e["status"] == "FILLABLE" else None
            from .entry import pair_source_skew_ok
            result = next((x for x in exits_by_run.get(rid, ()) if x["entry_id"] == r2_e["id"]), None)
            r2_return = (result["exit_ret_net"] if result and result["stock_version"] is not None
                         and result["exit_status"] == "EXITED_SIM" and r2_ref and pair_source_skew_ok(r2_e, etf_e)
                         else None)
            etf_ref_px = (etf_e["entry_price"] if etf_e and etf_e["status"] == "FILLABLE" else None)
            _, _, _, _, etf_sim, _ = eval_stock_or_etf(r["etf"], etf_ref_px, day_s, at_dt, "ETF", "MAINBOARD", budget)
            diff_ret = None
            diff_imp = None
            if r2_return is not None and etf_sim["eval_return"] is not None:
                diff_ret = r2_return - etf_sim["eval_return"]
                diff_imp = money(budget * diff_ret)
            add_event("STK_R2_FALLBACK_SWITCH", r, r2_e["symbol"], board_type=btype,
                      stage="R2 备选切换", reason=fb["trigger_reason"],
                      detail=f"{fb['track']} 首选 {fb['trigger_reason']} 切换 R2 {r2_e['symbol']} vs 母基 {r['etf']}",
                      ref=r2_ref, fixed_eval=diff_ret, stock_exit=result, fixed_impact=diff_imp,
                      fixed_touch="R2_SWITCH" if diff_ret is not None else None, budget_override=budget)

        # 5. P3-B dynamic exits & limit-down blocks.
        for ex in exits_by_run.get(rid, ()):
            flags = ex["flags"] or []
            is_ld_block = (
                "LIMIT_DOWN_BLOCKED" in flags
                or ex["exit_status"] in ("EXIT_PENDING_LIMIT_DOWN", "CENSORED_T3", "RELEASE_PRICE_UNKNOWN")
                or ex["blocked_reason"] == "EXIT_PENDING_LIMIT_DOWN"
            )
            if is_ld_block:
                ctrl_ret = _dec((ex["time_exit_control"] or {}).get("exit_ret_net"))
                ret_now = ex["exit_ret_net"] if ex["exit_status"] == "EXITED_SIM" else None
                diff_imp = money(budget * (ret_now - ctrl_ret)) if (ret_now is not None and ctrl_ret is not None) else None
                add_event("STK_EXIT_LIMIT_DOWN_BLOCK", r, ex["symbol"], board_type=ex["board_type"],
                          stock_exit=ex, stage="P3-B 跌停受阻", reason=ex["exit_status"],
                          detail=f"出场状态 {ex['exit_status']}，受阻 {ex['blocked_reason'] or '—'}",
                          fixed_eval=ret_now, fixed_impact=diff_imp, fixed_touch=ex["exit_status"],
                          budget_override=budget)
            elif ex["exit_status"] == "EXITED_SIM" and ex["trigger_reason"] and ex["trigger_reason"] != "TIME_EXIT":
                ctrl_ret = _dec((ex["time_exit_control"] or {}).get("exit_ret_net"))
                ex_ret = ex["exit_ret_net"]
                diff_ret = (ex_ret - ctrl_ret) if (ex_ret is not None and ctrl_ret is not None) else None
                diff_imp = money(budget * diff_ret) if diff_ret is not None else None
                add_event("STK_EXIT_STOP_AND_TRAIL", r, ex["symbol"], board_type=ex["board_type"],
                          stock_exit=ex, stage="P3-B 动态退出", reason=ex["trigger_reason"],
                          detail=f"{ex['trigger_reason']} 净收益 {_text(ex_ret * 100, Decimal('0.01')) if ex_ret is not None else '—'}% vs 14:50 {_text(ctrl_ret * 100, Decimal('0.01')) if ctrl_ret is not None else '—'}%",
                          fixed_eval=diff_ret, fixed_impact=diff_imp, fixed_touch=ex["trigger_reason"],
                          budget_override=budget)

    # Deduplicate per (rule_id, trade_date, symbol) and cross-rule ENTRY_BLOCK (trade_date, symbol).
    # All ENTRY_BLOCK rules are capped per day at the regime slot limit; cross-rule virtual slots cap at max_slots.
    seen_rule = set()
    seen_entry = set()
    parent_daily = Counter()
    entry_slot_daily = Counter()
    max_slots = CAPS["BULL_OFFENSE"][0]
    for ev in events:
        key = (ev["rule_id"], ev["trade_date"], ev["symbol"])
        is_primary = key not in seen_rule
        seen_rule.add(key)
        if ev["mechanism"] == "ENTRY_BLOCK" and is_primary and ev.get("touch_first") != "UNFILLABLE":
            day_cap = (CAPS.get(ev["regime"]) or CAPS["RANGE_ROTATION"])[0]
            if parent_daily[(ev["rule_id"], ev["trade_date"])] >= day_cap:
                is_primary = False
                if "超出当档席位上限" not in (ev.get("detail") or ""):
                    ev["detail"] = (ev.get("detail") or "") + "；超出当档席位上限·未累加"
            else:
                parent_daily[(ev["rule_id"], ev["trade_date"])] += 1
        ev["dedup_primary"] = is_primary
        is_diag = RULES[ev["rule_id"]]["diagnostic"]
        if ev["mechanism"] == "ENTRY_BLOCK" and not is_diag and is_primary:
            ek = (ev["trade_date"], ev["symbol"])
            if ek in seen_entry:
                ev["_entry_primary"] = False
            elif ev.get("touch_first") == "UNFILLABLE":
                seen_entry.add(ek)
                ev["_entry_primary"] = True
            elif entry_slot_daily[ev["trade_date"]] < max_slots:
                seen_entry.add(ek)
                entry_slot_daily[ev["trade_date"]] += 1
                ev["_entry_primary"] = True
            else:
                ev["_entry_primary"] = False
        else:
            ev["_entry_primary"] = False

    def _gross_split(rows):
        avoided = money(sum((e["_impact"] for e in rows if e["_impact"] is not None and e["_impact"] > 0), Decimal(0)))
        missed = money(sum((e["_impact"] for e in rows if e["_impact"] is not None and e["_impact"] < 0), Decimal(0)))
        return avoided, missed, avoided + missed

    summary = []
    for rule in CATALOG:
        mine = [e for e in events if e["rule_id"] == rule["rule_id"]]
        primary = [e for e in mine if e["dedup_primary"]]
        cnt = Counter(e["verdict"] for e in primary)
        decided = cnt["AVOIDED_RISK"] + cnt["MISSED_PROFIT"] + cnt["NEUTRAL"]
        priced = [e for e in primary if e["_impact"] is not None]
        avoided, missed, imp = _gross_split(priced)
        t1_avoided = sum(1 for e in primary if e["_t1"] is not None and e["_t1"] < 0)
        t1_missed = sum(1 for e in primary if e["_t1"] is not None and e["_t1"] > 0)
        summary.append(dict(
            rule,
            triggers=len(mine),
            unique_targets=len(primary),
            decided=decided,
            positive_count=cnt["AVOIDED_RISK"],
            negative_count=cnt["MISSED_PROFIT"],
            neutral_count=cnt["NEUTRAL"],
            pending_count=cnt["PENDING"],
            positive_rate=_text(Decimal(cnt["AVOIDED_RISK"]) / decided, Decimal("0.0001")) if decided else None,
            mean_t1_return=_mean([e["_t1"] for e in primary]),
            t1_avoided_count=t1_avoided,
            t1_missed_count=t1_missed,
            eval_count=sum(e["_eval"] is not None for e in primary),
            mean_eval_return=_mean([e["_eval"] for e in primary]),
            avoided_risk_cny=str(avoided),
            missed_profit_cny=str(missed),
            net_impact_cny=str(imp),
            verdict=None if not priced else _signed_verdict(imp),
        ))

    counted = [e for e in events if not RULES[e["rule_id"]]["diagnostic"]]
    primary_counted = [
        e for e in counted
        if (e["_entry_primary"] if e["mechanism"] == "ENTRY_BLOCK" else e["dedup_primary"])
    ]

    def _bucket(bucket_id, label, bucket_rules, triggers_count, primary_rows, *, global_rows=None):
        bc = Counter(e["verdict"] for e in primary_rows)
        b_decided = bc["AVOIDED_RISK"] + bc["MISSED_PROFIT"] + bc["NEUTRAL"]
        b_priced = [e for e in primary_rows if e["_impact"] is not None]
        b_av, b_ms, b_net = _gross_split(b_priced)
        out = dict(
            id=bucket_id, label=label,
            catalog_rules=len(bucket_rules),
            live_connected_rules=0,
            not_connected_rules=len(bucket_rules),
            active_rules=sum(1 for s in bucket_rules if s["triggers"]),
            triggers=triggers_count, unique_triggers=len(primary_rows), decided=b_decided,
            positive_count=bc["AVOIDED_RISK"], negative_count=bc["MISSED_PROFIT"],
            neutral_count=bc["NEUTRAL"], pending_count=bc["PENDING"],
            positive_rate=_text(Decimal(bc["AVOIDED_RISK"]) / b_decided, Decimal("0.0001")) if b_decided else None,
            avoided_risk_cny=str(b_av),
            missed_profit_cny=str(b_ms),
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
        cat_counted = [e for e in counted if e["category"] == cat_id]
        seen_cat = set()
        cat_day_slots = Counter()
        cat_primary = []
        for e in cat_counted:
            if e["mechanism"] == "ENTRY_BLOCK":
                if not e["dedup_primary"]:
                    continue
                ek = (e["trade_date"], e["symbol"])
                if ek in seen_cat:
                    continue
                seen_cat.add(ek)
                if e.get("touch_first") == "UNFILLABLE":
                    cat_primary.append(e)
                else:
                    day_cap = (CAPS.get(e["regime"]) or CAPS["RANGE_ROTATION"])[0]
                    if cat_day_slots[e["trade_date"]] < day_cap:
                        cat_day_slots[e["trade_date"]] += 1
                        cat_primary.append(e)
            elif e["dedup_primary"]:
                cat_primary.append(e)
        cat_global = [
            e for e in cat_counted
            if (e["_entry_primary"] if e["mechanism"] == "ENTRY_BLOCK" else e["dedup_primary"])
        ]
        categories_out.append(_bucket(cat_id, cat_label, cat_rules, len(cat_counted), cat_primary, global_rows=cat_global))

    mechanisms_out = []
    for mech_id, mech_label in MECHANISMS:
        m_rules = [s for s in summary if s["mechanism"] == mech_id and not s["diagnostic"]]
        m_counted = [e for e in counted if e["mechanism"] == mech_id]
        m_primary = [e for e in primary_counted if e["mechanism"] == mech_id]
        mechanisms_out.append(_bucket(mech_id, mech_label, m_rules, len(m_counted), m_primary))

    t_cnt = Counter(e["verdict"] for e in primary_counted)
    entry_av, entry_ms, entry_net = _gross_split([e for e in counted if e["_entry_primary"]])
    r2_av, r2_ms, r2_net = _gross_split([e for e in counted if e["dedup_primary"] and e["mechanism"] == "FALLBACK_SWITCH"])
    dyn_av, dyn_ms, dyn_exit_net = _gross_split([e for e in counted if e["dedup_primary"] and e["mechanism"] == "DYNAMIC_EXIT"])
    hold_av, hold_ms, hold_net = _gross_split([e for e in counted if e["dedup_primary"] and e["mechanism"] == "EXIT_HOLD"])
    total_av, total_ms, total_net = _gross_split(primary_counted)
    totals = dict(
        catalog_rules=len(CATALOG),
        active_rules=sum(1 for s in summary if s["triggers"]),
        live_connected_rules=0,
        not_connected_rules=len(CATALOG),
        triggers=len(counted),
        unique_triggers=len(primary_counted),
        decided=t_cnt["AVOIDED_RISK"] + t_cnt["MISSED_PROFIT"] + t_cnt["NEUTRAL"],
        positive_count=t_cnt["AVOIDED_RISK"],
        negative_count=t_cnt["MISSED_PROFIT"],
        neutral_count=t_cnt["NEUTRAL"],
        pending_count=t_cnt["PENDING"],
        avoided_risk_cny=str(total_av),
        missed_profit_cny=str(total_ms),
        entry_avoided_risk_cny=str(entry_av),
        entry_missed_profit_cny=str(entry_ms),
        entry_net_impact_cny=str(entry_net),
        r2_avoided_risk_cny=str(r2_av),
        r2_missed_profit_cny=str(r2_ms),
        r2_net_impact_cny=str(r2_net),
        dynamic_exit_avoided_risk_cny=str(dyn_av),
        dynamic_exit_missed_profit_cny=str(dyn_ms),
        dynamic_exit_net_impact_cny=str(dyn_exit_net),
        exit_hold_avoided_risk_cny=str(hold_av),
        exit_hold_missed_profit_cny=str(hold_ms),
        exit_hold_net_impact_cny=str(hold_net),
        total_net_impact_cny=str(total_net),
    )

    dimensions = dims.enrich(events, state, RULES, markets or {}, market_runs or {}, stock=True)
    for ev in events:
        for k in ("_impact", "_t1", "_eval", "_entry_primary"):
            ev.pop(k, None)
    events.sort(key=lambda e: e["at"], reverse=True)
    return dict(
        status="OK",
        versions_used=sorted(versions_used),
        label_version=EVAL_VERSION,
        touch_rule=dict(target=str(TOUCH_TARGET), stop=str(TOUCH_STOP), sessions=TOUCH_SESSIONS),
        sim_capital=str(capital),
        direct_supplier_requests=0,
        agreement=agreement,
        tracks=tracks_out,
        by_bucket=by_bucket_out,
        impacts=dict(
            **dimensions,exit_samples=sum(len(x) for x in exits_by_run.values()),
            categories=categories_out,
            mechanisms=mechanisms_out,
            totals=totals,
            rules=summary,
            events=events,
        ),
        _export=dict(rounds=export_rounds, picks=export_picks),
    )


def read_rule_tracking(ledger, calendar, query_string="", *, now=None):
    data = _compute(ledger, calendar, query_string, now=now)
    data.pop("_export", None)
    return data


def export_rule_tracking(ledger, calendar, query_string="", *, now=None):
    data = _compute(ledger, calendar, query_string, now=now)
    if data.get("status") != "OK":
        return data
    exp = data.pop("_export")
    return dict(
        status="OK",
        range=data["range"],
        mode=data["mode"],
        label_version=data["label_version"],
        rounds=exp["rounds"],
        picks=exp["picks"],
    )
