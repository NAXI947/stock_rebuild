"""Rebuild a Shanghai calendar month's review from immutable fills and local observations."""
import calendar
from collections import defaultdict
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
import json
import os
from pathlib import Path
import re
import unicodedata
from uuid import uuid4
from xml.etree import ElementTree as ET
from zipfile import ZIP_DEFLATED, ZipFile

CHINA = timezone(timedelta(hours=8))
D = Decimal
EXITS = {"TARGET_PROFIT_REDUCE", "TRAILING_TAKE_PROFIT", "TIME_EXIT_MAX_DAYS", "TIME_EXIT_STAGNANT"}
START = date(2026, 11, 30)
# Sector→family mapping is configuration (tools/sector_families.json): exact sector id first, then exact
# name. Anything unmatched stays "待核大类"; niche themes never enter the family-level de-duplication.
FAMILY_FILE = Path(__file__).with_name("sector_families.json")
UNKNOWN_FAMILY = "待核大类"
NICHE_FAMILY = "小众题材"
SKIP_FAMILY = {UNKNOWN_FAMILY, NICHE_FAMILY}
TURNOVER_MIN = 30000000
MIN_BOARDS = 200
GUARD_REASONS = {
    "SKIP_CHASE_DAY_GAIN",
    "SKIP_CHASE_DAY_HIGH",
    "SKIP_INTRADAY_SYS_RISK",
    "SKIP_NON_BULLISH_DAILY_IN_RANGE",
    "SKIP_THIN_BOOK",
    "SKIP_PRIORITY_NOT_GIVEN",
    "SKIP_RATIONALE_CONTRADICTION",
    "SKIP_CARRIER_DIVERGENT",
    "SKIP_PRIORITY_DEMOTED",
    "SKIP_ADD_EXTREME_PANIC",
    "SKIP_ENTRY_WAIT_EXPIRED",
    "ENTRY_ANCHOR_CAP",
}
CHASE_REASONS = {"SKIP_CHASE_DAY_GAIN", "SKIP_CHASE_DAY_HIGH"}


def load_families(path=FAMILY_FILE):
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    return dict(data.get("by_sid") or {}), dict(data.get("by_name") or {})


def family_of(sid, name, tables=None):
    by_sid, by_name = tables or load_families()
    return by_sid.get(sid) or by_name.get(name)


def sell_slippage(pos, fee_known):
    """Sell-side slippage of a cycle whose cost model is verified; legacy zero-cost cycles keep none."""
    if not fee_known:
        return D(0)
    bps = num((pos.get("fee_rules") or {}).get("slippage_bps"))
    return bps / D(10000) if bps else D(0)


def obj(value):
    return json.loads(value) if isinstance(value, str) else value


def stamp(value):
    if value is None:
        return None
    ts = datetime.fromisoformat(value) if isinstance(value, str) else value
    if ts.tzinfo is None:
        raise ValueError("source time needs timezone")
    return ts.astimezone(CHINA)


def num(value):
    return D(str(value)) if value is not None and value != "" else None


def ratio(value, base):
    return value / base if value is not None and base and base > 0 else None


def yn(value):
    return None if value is None else "Y" if value else "N"


def truth(*values):
    return False if False in values else True if all(v is True for v in values) else None


def display_time(ts):
    return ts.isoformat(sep=" ", timespec="seconds")[:19] if ts else None


def fill_at(fill):
    return stamp(fill.get("at") or fill.get("filled_at"))


def clock_text(at):
    return at.isoformat(timespec="microseconds")


def active_seconds(a, b):
    """Continuous trading time on one Shanghai trading day."""
    def end(h, m):
        return a.replace(hour=h, minute=m, second=0, microsecond=0)
    return sum(max(0, (min(b, close) - max(a, start)).total_seconds())
               for start, close in [(end(9,30), end(11,30)), (end(13,0), end(15,0))])


def quote_for(pg, ns, etf, source, received, *, fill=None, order=None):
    if not source or not received:
        return {}
    rows = pg.execute("""SELECT event_id,quote FROM v22_quotes WHERE ns=%s AND etf=%s AND observed_at=%s
        ORDER BY event_id""", (ns, etf, source)).fetchall()
    possible=[]
    for event,raw in rows:
        q=obj(raw)
        seen=stamp(q.get("received_at"))
        if seen is None and event.startswith("quotes:"):
            # The old ledger omitted received_at; the source identity, book clock and actual
            # executed book must all match. The event ID is the receiving poll's watermark.
            try:
                seen=stamp(event.removeprefix("quotes:"))
            except (TypeError,ValueError):
                continue
            if fill:
                side="ask" if fill["action"]=="BUY" else "bid"
                book_at=stamp(q.get("book_observed_at"))
                if not (book_at and source<=book_at<=received and fill.get(side) is not None
                        and num(fill[side])==num(q.get(side+"1_cny"))):
                    continue
            elif not order or not (order.get("id","").startswith(event+":")
                    and num(q.get("price_cny"))==num(order.get("trigger_price"))):
                continue
        if seen is not None and source<=seen<=received:
            possible.append((seen,q))
    return max(possible,key=lambda item:item[0])[1] if possible else {}


def vwap(price, amount, volume):
    avg = ratio(num(amount), num(volume))
    if not avg or avg <= 0:
        return None, None
    return (num(price) > avg if price is not None and avg and avg > 0 else None), avg


def historical_pair(pg, ns, order, code):
    source, received = stamp(order.get("data_at") or order.get("signal_at")), stamp(order.get("at") or order.get("requested_at"))
    q = quote_for(pg, ns, code, source, received, order=order)
    # Report-triggered exits can use an earlier quote than the report's data clock.
    # Never substitute a later or approximate quote for a trigger.
    if q and order.get("trigger_price") is not None and num(q.get("price_cny")) != num(order["trigger_price"]):
        return {}, source
    return q, source


def fee_key(cycle, fill):
    at=fill_at(fill)
    if not at:
        raise ValueError("fill time missing")
    return (cycle,fill.get("order_id") or "",clock_text(at),str(fill.get("quantity")),
            str(fill.get("amount")))


def freeze_fee_basis(db, ns, state):
    """Remember each observed batch's original cost basis across later account reconfiguration."""
    db.execute("""CREATE TABLE IF NOT EXISTS monthly_fill_basis_v1(
        ns TEXT NOT NULL, cycle TEXT NOT NULL, ord TEXT NOT NULL, at TEXT NOT NULL, qty TEXT NOT NULL,
        amount TEXT NOT NULL, basis TEXT NOT NULL, fee TEXT,
        PRIMARY KEY(ns,cycle,ord,at,qty,amount))""")
    configured = (state.get("execution_rules") or {}).get("fee_rate")
    positions = [(p.get("etf"),p) for p in state.get("closed_cycles",[])]
    positions.extend(state.get("positions",{}).items())
    for etf,pos in positions:
        if not etf or not pos.get("day"):
            continue
        cycle = f"v22:{etf}:{pos['day']}"
        for f in (pos.get("book") or {}).get("fills",[]):
            if not isinstance(f,dict):
                continue
            try:
                key = fee_key(cycle,f)
                fee = num(f.get("fee"))
            except (TypeError,ValueError,ArithmeticError):
                continue
            # Legacy zero fills seen for the first time under a positive commission lack
            # historic evidence that this configuration applied to that batch.
            ready = configured is not None and fee is not None and (fee>0 or
                    (num(configured)==0 and not num((state.get("execution_rules") or {}).get("minimum_fee"))))
            basis = "NET" if ready else "GROSS" if configured is None else "UNVERIFIED"
            db.execute("INSERT OR IGNORE INTO monthly_fill_basis_v1 VALUES(?,?,?,?,?,?,?,?)",
                (ns,*key,basis,str(fee) if fee is not None else None))


def recorded_fees(db, ns, cycle, fills):
    for f in fills:
        row = db.execute("""SELECT basis,fee FROM monthly_fill_basis_v1
            WHERE ns=? AND cycle=? AND ord=? AND at=? AND qty=? AND amount=?""",
            (ns,*fee_key(cycle,f))).fetchone()
        if not row or row[0]!="NET" or num(row[1]) != num(f.get("fee")):
            return False
    return True


def followup(db, ns, etf, fill, q0, official_high=None):
    start = fill_at(fill)
    close = start.replace(hour=15, minute=0, second=0, microsecond=0)
    first_price = num(q0.get("price_cny"))
    rows = db.execute("""SELECT observed_at,price_cny,amount_cny,volume_shares,high_cny FROM mq_quotes
        WHERE ns=? AND etf=? AND observed_at>? AND observed_at<=? ORDER BY observed_at""",
        (ns, etf, clock_text(start), clock_text(close))).fetchall()
    prev, high, peak = start, None, first_price
    continuous = first_price is not None
    first_trigger = None
    first_day_high, final_day_high = None, None
    for raw, price, amount, volume, day_high in rows:
        at = stamp(raw)
        if time(11,30) < at.time() < time(13):
            continue
        p = num(price)
        if not p or p <= 0:
            continuous = False
            continue
        if active_seconds(prev, at) > 30:
            continuous = False
        prev = at
        high = max(high or p, p)
        if first_day_high is None:
            first_day_high = num(day_high)
        if at == close:
            final_day_high = num(day_high)
        peak = max(peak or p, p)
        if first_trigger is None and continuous:
            _, avg = vwap(p, amount, volume)
            if p <= peak * D(".994") or (avg is not None and p < avg):
                first_trigger = at
            elif avg is None:
                continuous = False
    full = bool(rows and prev >= close and continuous)
    if first_trigger is None and full:
        first_trigger = close
    bid = None
    if first_trigger:
        # Buy-one may arrive after the triggering trade. Do not use an earlier book.
        end = min(close, first_trigger + timedelta(seconds=30))
        books = db.execute("""SELECT observed_at,bid1_cny,bid1_depth_cny,received_at FROM mq_books
            WHERE ns=? AND etf=? AND observed_at>=? AND observed_at<=? ORDER BY observed_at""",
            (ns, etf, clock_text(first_trigger), clock_text(end))).fetchall()
        bid = next((num(p) for ts,p,depth,received in books if num(p) and num(p)>0
                    and num(depth) is not None and num(depth)>=num(p)*int(fill["quantity"])
                    and received and 0 <= (stamp(received)-stamp(ts)).total_seconds() <= 30), None)
    final_day_high = num(official_high) or final_day_high
    # A sampling interval can miss a trade. A proven daily maximum reached after the fill
    # or an increase in cumulative high after a post-fill observation certifies the result.
    exact_high = final_day_high if final_day_high is not None and (high == final_day_high
                 or first_day_high is not None and final_day_high > first_day_high) else None
    return exact_high, bid, ("首触/收盘有效" if bid is not None else
            "缺足额有效买一" if first_trigger else "卖后行情缺口"), high


def buy_slot(pg, ns, buy, order_map):
    """Resolve the buy order's report slot (e.g. 10:35) from round_tasks."""
    order = order_map.get(buy.get("order_id"), {})
    rid = (order.get("candidate") or {}).get("report_id")
    if not rid:
        oid = buy.get("order_id") or ""
        if ":" in oid:
            rid = oid.split(":", 1)[0]
    if not rid:
        return None
    row = pg.execute(
        "SELECT slot FROM round_tasks WHERE ns=%s AND report_id=%s LIMIT 1",
        (ns, rid),
    ).fetchone()
    return row[0] if row and row[0] else None


def hold_peak(pg, ns, etf, opened, closed, fallback_peak=None):
    """Highest observed trade price during [opened, closed] (never pre-entry daily high)."""
    row = pg.execute(
        """SELECT (observed_at AT TIME ZONE 'Asia/Shanghai')::date AS d,
                  (quote->>'price_cny')::numeric AS p
           FROM v22_quotes
           WHERE ns=%s AND etf=%s AND observed_at>=%s AND observed_at<=%s
             AND (quote->>'price_cny') IS NOT NULL
             AND ((quote->>'price_cny')::numeric) > 0
           ORDER BY (quote->>'price_cny')::numeric DESC, observed_at ASC
           LIMIT 1""",
        (ns, etf, opened, closed),
    ).fetchone()
    if row and row[1] is not None:
        raw_day = row[0]
        peak_day = (
            raw_day.date()
            if isinstance(raw_day, datetime)
            else raw_day
            if isinstance(raw_day, date)
            else date.fromisoformat(str(raw_day)[:10])
        )
        return num(row[1]), peak_day
    return num(fallback_peak), None


def cycle_milestones(pos, buy_avg, peak_price, reasons):
    """Whether the position ever touched breakeven-arm or target-profit threshold."""
    base_cost = num(pos.get("cost")) or buy_avg
    lines = pos.get("lines") or {}
    arm = num(lines.get("arm"))
    target = num(lines.get("target"))
    ref_peak = max((v for v in (peak_price, num(pos.get("peak"))) if v is not None), default=None)

    if pos.get("breakeven_price") is not None:
        hit_be = True
    elif base_cost and arm is not None and ref_peak is not None:
        hit_be = ref_peak >= base_cost * (1 + arm)
    elif "breakeven_price" in pos:
        hit_be = False
    else:
        hit_be = None

    if bool(pos.get("target_filled")) or "TARGET_PROFIT_REDUCE" in reasons:
        hit_target = True
    elif base_cost and target is not None and ref_peak is not None:
        hit_target = ref_peak >= base_cost * (1 + target)
    elif "target_filled" in pos:
        hit_target = False
    else:
        hit_target = None

    return hit_be, hit_target


def _percent_num(value):
    text = str(value).strip() if value is not None else ""
    if not text:
        return None
    try:
        return D(text[:-1]) / D(100) if text.endswith("%") else D(text) / D(100)
    except Exception:
        return None


def _board_ratio(pages):
    """Exact offline copy of intraday_breadth.board_ratio (MIN_BOARDS = 200)."""
    rows, totals, days = {}, set(), set()
    for body in pages:
        body = obj(body)
        if not isinstance(body, dict):
            return None
        totals.add(body.get("reported_total"))
        days.update(body.get("trade_days") or ())
        for row in body.get("rows") or ():
            if not isinstance(row, list) or len(row) < 4:
                return None
            rows[str(row[0])] = row
    if len(totals) != 1 or len(days) != 1:
        return None
    values = [v for v in (_percent_num(row[3]) for row in rows.values()) if v is not None and v.is_finite()]
    if len(values) < MIN_BOARDS:
        return None
    return D(sum(v > 0 for v in values)) / D(len(values))


def market_breadth_at(pg, at, cache=None):
    """Latest saved Kaipanla 018 market up_ratio and 041 board_up_ratio at or before `at`."""
    if not at:
        return None, None
    key = (at.date().isoformat(), at.strftime("%H:%M"))
    if cache is not None and key in cache:
        return cache[key]
    day_start = datetime.combine(at.date(), time.min, CHINA)
    up_ratio = None
    row18 = pg.execute(
        """SELECT body FROM supplier_market_batches
           WHERE provider='kaipanla' AND endpoint='018'
             AND collected_at>=%s AND collected_at<=%s
           ORDER BY collected_at DESC LIMIT 1""",
        (day_start, at),
    ).fetchone()
    if row18:
        body18 = obj(row18[0]) or {}
        up_ratio = num(body18.get("up_ratio"))
        if up_ratio is None:
            up, down = body18.get("up_count"), body18.get("down_count")
            if type(up) is int and type(down) is int and (up + down) > 0:
                up_ratio = D(up) / D(up + down)
    board_up = None
    day_text = at.date().isoformat()
    min_row = pg.execute(
        """SELECT scope->>'minute' FROM supplier_market_batches
           WHERE provider='kaipanla' AND endpoint='041'
             AND scope->>'purpose'='intraday-boards' AND scope->>'trade_date'=%s
             AND collected_at>=%s AND collected_at<=%s
           ORDER BY collected_at DESC LIMIT 1""",
        (day_text, day_start, at),
    ).fetchone()
    if min_row and min_row[0]:
        pages = pg.execute(
            """SELECT body FROM supplier_market_batches
               WHERE provider='kaipanla' AND endpoint='041'
                 AND scope->>'purpose'='intraday-boards' AND scope->>'trade_date'=%s
                 AND scope->>'minute'=%s AND collected_at>=%s AND collected_at<=%s
               ORDER BY collected_at, batch_id""",
            (day_text, min_row[0], day_start, at),
        ).fetchall()
        if pages:
            board_up = _board_ratio([r[0] for r in pages])
    res = (up_ratio, board_up)
    if cache is not None:
        cache[key] = res
    return res


def live_skipped_cycles(pg, ns):
    """Read-only skipped_cycles map from the latest QMT live snapshot."""
    row = pg.execute(
        "SELECT body FROM qmt_live_snapshots WHERE ns=%s ORDER BY snapshot_at DESC LIMIT 1",
        (ns,),
    ).fetchone()
    if not row:
        return None
    body = obj(row[0]) or {}
    skips = body.get("skipped_cycles")
    return skips if isinstance(skips, dict) else {}


def _is_closed(day, now=None):
    """True only after 15:00 Shanghai on `day`, preventing intraday data from masquerading as EOD."""
    if day is None:
        return False
    ref = now or datetime.now(CHINA)
    return day < ref.date() or (day == ref.date() and ref.time() >= time(15, 0))


def eod_breadth_on(pg, day, cache=None, *, now=None):
    """Close-window (14:55–15:05) Kaipanla 018/041 breadth on a completed trading day."""
    if not _is_closed(day, now):
        return None, None
    key = day.isoformat()
    if cache is not None and key in cache:
        return cache[key]
    win_start = datetime.combine(day, time(14, 55), CHINA)
    win_end = datetime.combine(day, time(15, 5), CHINA)
    up_ratio = None
    row18 = pg.execute(
        """SELECT body FROM supplier_market_batches
           WHERE provider='kaipanla' AND endpoint='018'
             AND collected_at>=%s AND collected_at<=%s
           ORDER BY collected_at DESC LIMIT 1""",
        (win_start, win_end),
    ).fetchone()
    if row18:
        body18 = obj(row18[0]) or {}
        up_ratio = num(body18.get("up_ratio"))
        if up_ratio is None:
            up, down = body18.get("up_count"), body18.get("down_count")
            if type(up) is int and type(down) is int and (up + down) > 0:
                up_ratio = D(up) / D(up + down)
    board_up = None
    min_row = pg.execute(
        """SELECT scope->>'minute' FROM supplier_market_batches
           WHERE provider='kaipanla' AND endpoint='041'
             AND scope->>'purpose'='intraday-boards' AND scope->>'trade_date'=%s
             AND collected_at>=%s AND collected_at<=%s
           ORDER BY collected_at DESC LIMIT 1""",
        (key, win_start, win_end),
    ).fetchone()
    if min_row and min_row[0]:
        pages = pg.execute(
            """SELECT body FROM supplier_market_batches
               WHERE provider='kaipanla' AND endpoint='041'
                 AND scope->>'purpose'='intraday-boards' AND scope->>'trade_date'=%s
                 AND scope->>'minute'=%s AND collected_at>=%s AND collected_at<=%s
               ORDER BY collected_at, batch_id""",
            (key, min_row[0], win_start, win_end),
        ).fetchall()
        if pages:
            board_up = _board_ratio([r[0] for r in pages])
    res = (up_ratio, board_up)
    if cache is not None:
        cache[key] = res
    return res


def next_trade_day(pg, day, cache=None):
    if day is None:
        return None
    if cache is not None and day in cache:
        return cache[day]
    row = pg.execute(
        """SELECT DISTINCT cal_date FROM supplier_trade_calendar
           WHERE exchange='SSE' AND is_open AND cal_date>%s
           ORDER BY cal_date ASC LIMIT 1""",
        (day,),
    ).fetchone()
    nxt = row[0] if row else None
    if cache is not None:
        cache[day] = nxt
    return nxt


def local_close_on(pg, db, etf, day, *, now=None):
    """Pure local read-only close price (SQLite md_bars -> PG quote obs). Never calls Tushare."""
    if not _is_closed(day, now):
        return None
    from tools.monthly_daily import daily_bar
    bar = daily_bar(db, etf, day)
    if bar and bar.get("close") is not None:
        return num(bar["close"])
    row = pg.execute(
        """SELECT price_cny FROM supplier_etf_quote_observations
           WHERE code=%s AND (observed_at AT TIME ZONE 'Asia/Shanghai')::date=%s
             AND price_cny IS NOT NULL AND price_cny > 0
           ORDER BY observed_at DESC LIMIT 1""",
        (etf, day),
    ).fetchone()
    return num(row[0]) if row else None


def local_price_at(pg, ns, etf, at):
    """Pure local read-only reference price at or before `at`."""
    if not etf or not at:
        return None
    day_start = datetime.combine(at.date(), time.min, CHINA)
    row = pg.execute(
        """SELECT price_cny FROM supplier_etf_quote_observations
           WHERE code=%s AND observed_at>=%s AND observed_at<=%s
             AND price_cny IS NOT NULL AND price_cny > 0
           ORDER BY observed_at DESC LIMIT 1""",
        (etf, day_start, at),
    ).fetchone()
    if row:
        return num(row[0])
    qrow = pg.execute(
        """SELECT quote->>'price_cny' FROM v22_quotes
           WHERE ns=%s AND etf=%s AND observed_at>=%s AND observed_at<=%s
             AND (quote->>'price_cny') IS NOT NULL
             AND ((quote->>'price_cny')::numeric) > 0
           ORDER BY observed_at DESC LIMIT 1""",
        (ns, etf, day_start, at),
    ).fetchone()
    return num(qrow[0]) if qrow else None


def _load_param_sets(pg, ns):
    """Read-only historical exit_parameter_sets (gracefully empty on minimal test mocks)."""
    try:
        rows = pg.execute(
            """SELECT version, status, parameters, effective_date::text, applied_at
               FROM exit_parameter_sets WHERE ns=%s AND status IN ('APPLIED', 'SUPERSEDED')
               ORDER BY version ASC""",
            (ns,),
        ).fetchall()
    except Exception:
        return []
    out = []
    for row in rows:
        version, status, params, eff_day, applied_at = row
        out.append(dict(version=int(version), status=status, parameters=obj(params),
                        effective_date=eff_day, applied_at=applied_at))
    return out


def _effective_parameters(state, param_sets, at):
    from modules.strategy_hermes import ratchet_v22 as exits
    day = at.date().isoformat()
    chosen = None
    for row in param_sets or ():
        raw = row.get("parameters")
        if not (isinstance(raw, dict) and set(raw) == set(exits.PARAMETERS)):
            continue
        applied = row.get("applied_at")
        if applied is not None:
            if stamp(applied) <= at:
                chosen = row
        elif row.get("effective_date") and row["effective_date"] <= day:
            chosen = row
    if chosen is not None:
        return chosen["version"], exits.normalize_parameters(chosen["parameters"])
    raw_state = state.get("parameters")
    if not param_sets and isinstance(raw_state, dict) and set(raw_state) == set(exits.PARAMETERS):
        return int(state.get("parameters_version") or 0), exits.normalize_parameters(raw_state)
    return 0, exits.PARAMETERS


def _load_local_ohlc(pg, db, etf, days, *, cache=None, now=None):
    """Pure local read-only OHLC bars ``{day: {open, high, low, close, pre_close}}``. Never calls Tushare."""
    from tools.monthly_daily import daily_bar
    valid_days = [d for d in days if _is_closed(d, now)]
    if not valid_days:
        return {}
    result = {}
    missing = []
    for d in valid_days:
        key = (etf, d)
        if cache is not None and key in cache:
            if cache[key]:
                result[d] = cache[key]
            continue
        bar = daily_bar(db, etf, d)
        if bar and all(num(bar.get(k)) is not None for k in ("open", "high", "low", "close")):
            item = dict(open=num(bar["open"]), high=num(bar["high"]), low=num(bar["low"]),
                        close=num(bar["close"]), pre_close=None)
            if cache is not None:
                cache[key] = item
            result[d] = item
        else:
            missing.append(d)
    if missing:
        day_set = {d.isoformat() for d in missing}
        try:
            rows = pg.execute(
                """SELECT body FROM supplier_market_batches
                   WHERE provider='tickflow' AND endpoint='etf_statistics_daily'
                     AND scope->>'ts_code'=%s
                   ORDER BY collected_at DESC, batch_id DESC LIMIT 3""",
                (etf,),
            ).fetchall()
        except Exception:
            rows = []
        found = {}
        for (raw_body,) in rows:
            body = obj(raw_body) or {}
            for row in body.get("rows") or ():
                td = row.get("trade_date")
                if td not in day_set or td in found or row.get("code") != etf:
                    continue
                o, h, l, c = (num(row.get(k)) for k in ("open_cny", "high_cny", "low_cny", "close_cny"))
                if None in (o, h, l, c) or not (0 < l <= min(o, c) <= max(o, c) <= h):
                    continue
                found[td] = dict(open=o, high=h, low=l, close=c, pre_close=num(row.get("pre_close_cny")))
        for d in missing:
            item = found.get(d.isoformat())
            if cache is not None:
                cache[(etf, d)] = item
            if item:
                result[d] = item
    return result


def _local_atr20(pg, db, etf, day, cal_days, *, cache=None, now=None):
    prior = [d for d in cal_days if d < day]
    if len(prior) < 20:
        return None
    need = prior[-(20 + 2):]
    bars = _load_local_ohlc(pg, db, etf, need, cache=cache, now=now)
    for lag in (0, 1):
        end = len(prior) - lag
        if end < 20:
            continue
        window = prior[end - 20:end]
        total, ok = D(0), True
        for i, d in enumerate(window):
            b = bars.get(d)
            if not b:
                ok = False
                break
            base = b.get("pre_close")
            if base is None or base <= 0:
                prev_idx = len(prior) - lag - 20 + i - 1
                if prev_idx >= 0:
                    prev_b = bars.get(prior[prev_idx])
                    base = prev_b["close"] if prev_b else None
            if base is None or base <= 0 or b["low"] <= 0 or b["high"] < b["low"]:
                ok = False
                break
            total += max(b["high"] - b["low"], abs(b["high"] - base), abs(b["low"] - base)) / base
        if ok:
            return (total / 20).quantize(D("0.000001"))
    return None


def _simulate_threshold_exit(ref, day, future_days, bars, lines, exec_rules, *, limit_ratio="0.10", budget=D("10000.00")):
    """Same exit simulation as modules.strategy_hermes.restriction_impacts._entry_outcome."""
    from modules.strategy_hermes.simulator import affordable, buy, floor_lot, money, new_book, sell, shares
    if ref is None or ref <= 0 or not future_days:
        return None, None
    budget = money(budget)
    max_days = int(lines["max_days"])
    avail = []
    for d in future_days[:max_days]:
        if d not in bars:
            break
        avail.append((d, bars[d]))
    if not avail:
        return None, None
    qty = affordable(budget, exec_rules, ref, 100)
    if qty <= 0:
        return D(0), "UNFILLABLE"
    book = new_book(exec_rules)
    book["cash"] = str(money(budget + D("1000.00")))
    buy(book, exec_rules, qty, ref, day, avail[0][0])
    stop_pct, arm_pct = D(str(lines["stop"])), D(str(lines["arm"]))
    target_pct, dd_pct = D(str(lines["target"])), D(str(lines["drawdown"]))
    high_pct = D(str(lines["high"]))
    stagnant_days, stagnant_ret = int(lines["stagnant_days"]), D(str(lines["stagnant_return"]))
    wide = num(limit_ratio) == D("0.20")
    arm_factor = D("1.010") if wide else D("1.005")
    target_factor = D("1.010") if wide else D("1.006")
    up, down = ref * (1 + target_pct), ref * (1 - stop_pct)
    arm_px, high_px = ref * (1 + arm_pct), ref * (1 + high_pct)
    peak, trail, armed_floor = ref, None, None
    reduced, touch = False, None

    def dd_rate(cur_peak):
        return dd_pct * D("0.75") if cur_peak >= high_px else dd_pct

    for index, (when, raw) in enumerate(avail, 1):
        o, h, l, c = raw["open"], raw["high"], raw["low"], raw["close"]
        if shares(book) <= 0:
            break
        if not reduced:
            if armed_floor is not None:
                if o <= armed_floor:
                    sell(book, exec_rules, shares(book), o, when)
                    touch = "BREAKEVEN"
                    break
                if o < up and h >= up and l <= armed_floor:
                    return D(0), "BOTH"
                if o >= up or h >= up:
                    touch = "TARGET"
                    sale_px = o if o >= up else up
                    half = floor_lot(D(shares(book)) / 2, 100)
                    if half <= 0:
                        sell(book, exec_rules, shares(book), sale_px, when)
                        break
                    sell(book, exec_rules, half, sale_px, when)
                    reduced = True
                    armed_floor = max(armed_floor, ref * target_factor)
                    start = o if o >= up else h
                    peak = max(peak, start)
                    trail = max(armed_floor, peak * (1 - dd_rate(peak)))
                    if o >= up and l <= trail:
                        sell(book, exec_rules, shares(book), trail, when)
                        break
                    peak = max(peak, h)
                    trail = max(trail, armed_floor, peak * (1 - dd_rate(peak)))
                    if c <= trail:
                        sell(book, exec_rules, shares(book), trail, when)
                        break
                elif l <= armed_floor:
                    sell(book, exec_rules, shares(book), armed_floor, when)
                    touch = "BREAKEVEN"
                    break
                else:
                    peak = max(peak, h)
            else:
                if o <= down:
                    sell(book, exec_rules, shares(book), o, when)
                    touch = "STOP"
                    break
                if o < up and h >= up and l <= down:
                    return D(0), "BOTH"
                if o >= up or h >= up:
                    touch = "TARGET"
                    sale_px = o if o >= up else up
                    half = floor_lot(D(shares(book)) / 2, 100)
                    if half <= 0:
                        sell(book, exec_rules, shares(book), sale_px, when)
                        break
                    sell(book, exec_rules, half, sale_px, when)
                    reduced = True
                    armed_floor = ref * target_factor
                    start = o if o >= up else h
                    peak = max(peak, start)
                    trail = max(armed_floor, peak * (1 - dd_rate(peak)))
                    if o >= up and l <= trail:
                        sell(book, exec_rules, shares(book), trail, when)
                        break
                    peak = max(peak, h)
                    trail = max(trail, armed_floor, peak * (1 - dd_rate(peak)))
                    if c <= trail:
                        sell(book, exec_rules, shares(book), trail, when)
                        break
                elif l <= down:
                    sell(book, exec_rules, shares(book), down, when)
                    touch = "STOP"
                    break
                elif o >= arm_px or h >= arm_px:
                    armed_floor = ref * arm_factor
                    peak = max(peak, h)
                    if (o >= arm_px and l <= armed_floor) or c <= armed_floor:
                        sell(book, exec_rules, shares(book), armed_floor, when)
                        touch = "BREAKEVEN"
                        break
                else:
                    peak = max(peak, h)
        else:
            if o <= trail:
                sell(book, exec_rules, shares(book), o, when)
                break
            peak = max(peak, o)
            trail = max(trail, armed_floor, peak * (1 - dd_rate(peak)))
            if l <= trail:
                sell(book, exec_rules, shares(book), trail, when)
                break
            peak = max(peak, h)
            trail = max(trail, armed_floor, peak * (1 - dd_rate(peak)))
            if c <= trail:
                sell(book, exec_rules, shares(book), trail, when)
                break
        if shares(book) > 0:
            if index >= max_days:
                sell(book, exec_rules, shares(book), c, when)
                touch = touch or "TIMEOUT"
                break
            if not reduced and index >= stagnant_days and (c / ref - 1) < stagnant_ret:
                sell(book, exec_rules, shares(book), c, when)
                touch = "STAGNANT"
                break
    if shares(book) > 0:
        if not reduced:
            return None, "PARTIAL"
        sell(book, exec_rules, shares(book), avail[-1][1]["close"], avail[-1][0])
    profit = money(D(book["realized"]))
    return profit / budget, touch or "TIMEOUT"


def _same_day_real_buys(state):
    by_key = defaultdict(list)
    for cyc in state.get("closed_cycles") or ():
        bought = [f for f in (cyc.get("book") or {}).get("fills", ()) if f.get("action") == "BUY"]
        qty = sum(int(f["quantity"]) for f in bought)
        if qty:
            avg = sum(num(f["amount"]) for f in bought) / qty
            by_key[(cyc.get("day"), cyc.get("etf"))].append((fill_at(bought[0]), avg))
    for code, pos in (state.get("positions") or {}).items():
        bought = [f for f in (pos.get("book") or {}).get("fills", ()) if f.get("action") == "BUY"]
        qty = sum(int(f["quantity"]) for f in bought)
        if qty:
            avg = sum(num(f["amount"]) for f in bought) / qty
            by_key[(pos.get("day"), code)].append((fill_at(bought[0]), avg))
    return by_key


def _entry_lines_of(pos):
    daily = pos.get("daily") or ()
    first_before = daily[0].get("before") if daily and isinstance(daily[0], dict) else None
    lines = first_before if isinstance(first_before, dict) and "stop" in first_before else (pos.get("lines") or {})
    p_ver = pos.get("parameters_version")
    atr_src = lines.get("atr_source") or ("MEASURED" if pos.get("atr") is not None else "FLOOR")
    eff_atr = num(lines.get("effective_atr")) if lines.get("effective_atr") is not None else num(pos.get("atr"))
    return [
        f"v{p_ver}" if p_ver is not None else "v0",
        atr_src,
        eff_atr,
        num(lines.get("stop")),
        num(lines.get("arm")),
        num(lines.get("target")),
        num(lines.get("drawdown")),
        int(lines["max_days"]) if lines.get("max_days") is not None else None,
    ]


def cycle_review(pg, db, ns, state, pos, *, skipped_map=None, breadth_cache=None, eod_cache=None, next_day_cache=None, now=None):
    from tools.monthly_daily import daily_bar, metrics
    etf = pos["etf"]
    fills = sorted(pos["book"]["fills"], key=fill_at)
    buys = [f for f in fills if f["action"] == "BUY"]
    sells = [f for f in fills if f["action"] != "BUY"]
    cycle_id = f"v22:{etf}:{pos['day']}"
    if not buys or not sells:
        raise ValueError("closed cycle missing buy or sell fills")
    order_map = {o["id"]: o for o in (pos.get("migration") or {}).get("orders", [])}
    order_map.update({o["id"]: o for o in state["orders"] if o["etf"] == etf})
    buy, opened, closed = buys[0], fill_at(buys[0]), stamp(pos["closed_at"])
    amount_in = sum(num(f["amount"]) for f in buys)
    amount_out = sum(num(f["amount"]) for f in sells)
    n_in = sum(int(f["quantity"]) for f in buys)
    n_out = sum(int(f["quantity"]) for f in sells)
    if n_in != n_out:
        raise ValueError("closed cycle quantity mismatch")
    gross = amount_out - amount_in
    fee_known = recorded_fees(db,ns,cycle_id,fills)
    if pos.get("migration"):
        prior = pos["migration"].get("rule") or {}
        fee_known = fee_known and prior.get("fee_rate") is not None
    fee_known = fee_known and all(f.get("fee") is not None for f in fills)
    fees = sum(num(f["fee"]) for f in fills) if fee_known else None
    net = gross-fees if fees is not None else None
    entry_quote = quote_for(pg, ns, etf, stamp(buy.get("data_at")), opened, fill=buy)
    price = num(entry_quote.get("price_cny"))
    previous = num(entry_quote.get("prev_close") or entry_quote.get("pre_close_cny"))
    _, avg = vwap(price, entry_quote.get("amount_cny"), entry_quote.get("volume_shares"))
    ask = num(buy.get("ask") or entry_quote.get("ask1_cny"))
    change = ratio(price, previous)
    above_vwap = (ask >= avg) if ask and avg and avg > 0 else None
    ma = metrics(db, etf, opened, price, period=20) if price is not None else {}
    bull = truth(ma.get("above"), ma.get("slope_nonnegative"))
    # Detect any same-day stop request including subsequently cancelled/replaced orders.
    afternoon_stop = any((o.get("reason") or o.get("trigger_reason")) == "STOP_LOSS_HIT"
        and (when := stamp(o.get("at") or o.get("requested_at"))) and opened <= when <= closed
        and when.date() == opened.date() and time(13) <= when.time() <= time(15)
        for o in order_map.values()) if opened.time() <= time(11,30) else False
    exit_rows, fill_rows, reasons = [], [], []
    for f in fills:
        order = order_map.get(f.get("order_id"), {})
        reason = order.get("reason") or order.get("trigger_reason")
        f_at = fill_at(f)
        book_ref = num(f.get("ask")) if f["action"] == "BUY" else num(f.get("bid"))
        book_depth = num(f.get("ask_depth_cny")) if f["action"] == "BUY" else num(f.get("bid_depth_cny"))
        fill_rows.append([cycle_id, etf, f["action"], display_time(f_at), display_time(stamp(f.get("data_at"))),
                          num(f["price"]), f["quantity"], num(f["amount"]), num(f.get("fee")) if fee_known else None,
                          reason, f.get("order_id"), book_ref, book_depth])
        if f["action"] == "BUY":
            continue
        reasons.append(reason or "原因缺失")
        if reason not in EXITS:
            continue
        q, source = historical_pair(pg, ns, order, etf)
        trigger_price = num(q.get("price_cny"))
        at = stamp(order.get("at") or order.get("requested_at"))
        m5 = metrics(db, etf, at, trigger_price, period=5) if trigger_price is not None else {}
        above, _ = vwap(trigger_price, q.get("amount_cny"), q.get("volume_shares"))
        # Two different, consecutive observations on the VWAP's upside, maximum 30s apart.
        prior_ok = None
        if q and source and above:
            previous_q = pg.execute("""SELECT quote FROM v22_quotes WHERE ns=%s AND etf=%s
                  AND observed_at<%s AND observed_at>=%s
                  AND (quote->>'received_at')::timestamptz<=%s
                  ORDER BY observed_at DESC,event_id DESC LIMIT 1""",
                  (ns, etf, source, source-timedelta(seconds=30), at)).fetchone()
            if previous_q:
                prev_q = obj(previous_q[0])
                prior_ok, _ = vwap(prev_q.get("price_cny"),prev_q.get("amount_cny"),prev_q.get("volume_shares"))
        strong = truth(m5.get("above"),m5.get("slope_up"),above,prior_ok)
        eod = daily_bar(db, etf, f_at.date()) or {}
        close_price = num(eod.get("close"))
        if close_price is None:
            official_end = f_at.replace(hour=15,minute=0,second=0,microsecond=0)
            closing = db.execute("""SELECT price_cny FROM mq_quotes WHERE ns=? AND etf=? AND observed_at=?""",
                                  (ns,etf,clock_text(official_end))).fetchone()
            close_price = num(closing[0]) if closing else None
        fq = quote_for(pg, ns, etf, stamp(f.get("data_at")), f_at, fill=f)
        post_high, model, status, observed_high = followup(db, ns, etf, f, fq, (eod or {}).get("high"))
        slip = sell_slippage(pos, fee_known)
        if model is not None and slip:
            model = model * (1 - slip)  # same slippage as the actual fill: compare like with like
        delta = ratio(model-num(f["price"]), num(f["price"])) if model is not None else None
        exit_rows.append([cycle_id, etf, reason, display_time(at), display_time(source), display_time(f_at),
             num(f["price"]), f["quantity"], yn(strong),post_high,close_price,model,delta,
             observed_high,status,f.get("order_id")])
    regime = (pos.get("daily") or [{}])[0].get("previous_regime") or pos.get("regime")
    entry_pct = change - 1 if change is not None else None
    buy_avg = amount_in / n_in
    slot = buy_slot(pg, ns, buy, order_map)
    peak_price, peak_day = hold_peak(pg, ns, etf, opened, closed, pos.get("peak"))
    max_float_return = ratio(peak_price - buy_avg, buy_avg) if peak_price is not None else None
    hit_be, hit_target = cycle_milestones(pos, buy_avg, peak_price, reasons)
    rev_id = (pos.get("strategy_revision") or {}).get("id")
    entry_high = num(entry_quote.get("high_cny"))
    entry_high_pct = ratio(entry_high - previous, previous) if entry_high is not None and previous else None
    up_ratio, board_up = market_breadth_at(pg, opened, breadth_cache)
    t0_up, t0_board = eod_breadth_on(pg, opened.date(), eod_cache, now=now)
    t1_day = next_trade_day(pg, opened.date(), next_day_cache)
    t1_up, t1_board = eod_breadth_on(pg, t1_day, eod_cache, now=now)
    raw_risk = pos.get("sys_risk_at_open")
    risk_state = "RED" if raw_risk is True else "NORMAL" if raw_risk is False else None
    if skipped_map is not None and cycle_id in skipped_map:
        live_status = "实盘红灯跳过"
    elif raw_risk is True:
        live_status = "红灯(待核实盘)"
    elif skipped_map is not None and raw_risk is False:
        live_status = "正常"
    else:
        live_status = None
    # For multiple experiments the dedicated batch sheet is authoritative.
    tail = exit_rows[0][8:13] if len(exit_rows) == 1 else [None]*5
    cycle = [cycle_id,etf,regime,display_time(opened),buy_avg,display_time(closed),amount_out/n_out,
              " / ".join(dict.fromkeys(reasons)),gross,ratio(gross,amount_in),fees,net,
              ratio(net,amount_in+sum(num(f["fee"]) for f in buys)) if fee_known else None,entry_pct,
              yn(above_vwap),yn(bull),yn(afternoon_stop),*tail,len(exit_rows),
              "已核" if fee_known else "费用待补",("后补日线复算" if ma.get("reconstructed") and ma.get("status")=="READY"
              else ma.get("status") or "缺入场行情"),display_time(stamp(buy.get("data_at"))),
              slot,max_float_return,peak_day.isoformat() if peak_day else None,
              yn(peak_day == opened.date()) if peak_day else None,yn(hit_be),yn(hit_target),
              rev_id,entry_high_pct,up_ratio,board_up,risk_state,live_status,
              t0_up,t0_board,t1_up,t1_board,*_entry_lines_of(pos)]
    return cycle,fill_rows,exit_rows


def unresolved_cycle(pos):
    """Keep an old or unmatched ledger row in its month along with available evidence."""
    def safe_time(value):
        try:
            return display_time(stamp(value))
        except (TypeError,ValueError,AttributeError):
            return None
    code = pos.get("etf")
    cid = f"v22:{code}:{pos.get('day','?')}"
    fields = [None]*len(CYCLE_HEAD)
    fields[0:3]=[cid,code,pos.get("regime")]
    fields[5]=safe_time(pos.get("closed_at"))
    fields[23]="周期待核（份额或成交字段不全）"
    rows=[]
    for f in (pos.get("book") or {}).get("fills",[]):
        if isinstance(f,dict):
            rows.append([cid,code,f.get("action"),safe_time(f.get("at") or f.get("filled_at")),safe_time(f.get("data_at")),
                         f.get("price"),f.get("quantity"),f.get("amount"),None,None,f.get("order_id"),None,None])
    return fields,rows,[]


def valid_fills(pos):
    fills = (pos.get("book") or {}).get("fills",[])
    if not fills or not pos.get("etf") or not pos.get("day"):
        return False
    buys,sells=0,0
    try:
        for f in fills:
            if (not isinstance(f,dict) or f.get("action") not in ("BUY","REDUCE","EXIT") or
                not f.get("order_id") or fill_at(f) is None or not (num(f.get("price")) or 0)>0 or
                not (num(f.get("amount")) or 0)>0 or int(f.get("quantity"))<=0):
                return False
            if f["action"]=="BUY":
                buys+=int(f["quantity"])
            else:
                sells+=int(f["quantity"])
    except (TypeError,ValueError,ArithmeticError):
        return False
    return buys>0 and buys==sells

def frozen_misses(pg, ns, rid):
    row = None
    for table in ("native_round_jobs","native_round_recovery_jobs","native_round_attempts"):
        row = pg.execute(f"""SELECT decisions, context#>'{{analysis,sectors}}' FROM {table}
            WHERE ns=%s AND report_id=%s AND decisions IS NOT NULL LIMIT 1""",(ns,rid)).fetchone()
        if row and row[0] and row[1]:
            break
    if not row or not row[0] or not row[1]:
        return None
    phases = {s["sector_id"]:s["phase"] for s in obj(row[0])}
    research = obj(row[1])
    ids = {s["sector_id"]:s for s in research if s.get("evidence_grade") == "FULL"
           and phases.get(s["sector_id"]) in ("NEW","STRENGTHEN")}
    if not ids:
        return []
    # Send only the qualifying sector's compact product metrics to the exporter.
    sql = """WITH frozen AS MATERIALIZED (
        SELECT payload#>'{input_meta,etf_recommendations,sectors}' AS rec,
               payload#>'{input_meta,representation,pairs}' AS pairs,
               payload#>'{input_meta,entry_admission}' AS admit
        FROM events WHERE ns=%s AND kind='report' AND id=%s)
        SELECT sid, r IS NOT NULL,
          jsonb_path_exists(r,'$.products[*] ? (@.representativeness.entry_allowed == true && @.execution_eligibility == "READY")'),
          (SELECT jsonb_object_agg(p->>'etf',jsonb_build_array(p->>'execution_eligibility',p->'execution_reasons'))
           FROM jsonb_array_elements(r->'products') p),
          (SELECT jsonb_object_agg(code,jsonb_build_array(f->>'known_exposure',f->'observed_turnover',admit->code->>'status'))
           FROM jsonb_each(pairs->sid) AS pair(code,f)
           WHERE f->>'known_exposure' IS NOT NULL AND (f->>'known_exposure')::numeric>0)
        FROM frozen CROSS JOIN unnest(%s::text[]) sid CROSS JOIN LATERAL (SELECT rec->sid AS r) sectors"""
    result = []
    for sid, found, ready, eligibility, fact_rows in pg.execute(sql,(ns,rid,list(ids))).fetchall():
        if ready:
            continue
        options, facts = obj(eligibility) or {}, obj(fact_rows) or {}
        paused = [code for code, values in facts.items() if values[2] == "PAUSED"]
        pending = [code for code in facts if (options.get(code) or [None])[0] == "PENDING"]
        pool = paused or pending
        max_e = max((num(facts[code][0]) for code in pool), default=None)
        top = sorted(code for code in pool if num(facts[code][0]) == max_e)
        # Keep ties; never choose a 'unique flagship' by ticker order.
        for code in top or [None]:
            exposure, turnover, _ = facts.get(code,(None,None,None))
            status = "PAUSED" if paused else "PENDING（待核暂停）" if top else "缺暂停凭证"
            if not found:
                status = "缺已发布产品明细"
            product = options.get(code) or [None,[]]
            result.append(dict(sid=sid,name=ids[sid].get("sector_name",sid),phase=phases[sid],etf=code,
                status=status,exposure=exposure,turnover=(turnover or {}).get("mean_amount_cny"),
                days=(turnover or {}).get("sessions"),ties=len(top),reason=" / ".join(product[1] or []),
                confirmed=bool(found)))
    return result


def sector_review(pg, db, ns, start, stop):
    from tools.monthly_daily import daily_bar, request_turnover
    db.execute("""CREATE TABLE IF NOT EXISTS monthly_sector_reports_v1
        (ns TEXT NOT NULL,report_id TEXT NOT NULL,result TEXT NOT NULL,PRIMARY KEY(ns,report_id))""")
    details, missing = [], []
    tasks = pg.execute("""SELECT trade_date,slot,report_id FROM round_tasks WHERE ns=%s AND state='PUBLISHED'
        AND trade_date>=%s AND trade_date<%s ORDER BY trade_date,slot""",(ns,start,stop)).fetchall()
    calendars, amounts_by_day = {}, {}
    tables = load_families()
    for day,slot,rid in tasks:
        saved = db.execute("SELECT result FROM monthly_sector_reports_v1 WHERE ns=? AND report_id=?",(ns,rid)).fetchone()
        rows = json.loads(saved[0]) if saved else frozen_misses(pg,ns,rid)
        if rows is None:
            missing.append(f"{day} {slot} {rid}")
            continue
        if saved is None:
            db.execute("INSERT OR IGNORE INTO monthly_sector_reports_v1 VALUES(?,?,?)",
                       (ns,rid,json.dumps(rows,ensure_ascii=False)))
        if rows and day not in calendars:
            calendars[day] = [r[0] for r in pg.execute("""SELECT DISTINCT cal_date FROM supplier_trade_calendar
                WHERE exchange='SSE' AND is_open AND cal_date<%s ORDER BY cal_date DESC LIMIT 5""",(day,)).fetchall()]
        for r in rows:
            family = family_of(r["sid"], r["name"], tables)
            dates = calendars.get(day,[])
            if r["confirmed"] and r["etf"]:
                request_turnover(db,ns,r["etf"],day)
            lookup=(day,r["etf"])
            if r["etf"] and lookup not in amounts_by_day:
                amounts={d:(daily_bar(db,r["etf"],d) or {}).get("amount") for d in dates}
                missing_dates=[d for d,v in amounts.items() if v is None]
                if missing_dates:
                    amounts.update(pg.execute("""SELECT trade_date,amount_cny FROM supplier_daily_bars
                        WHERE code=%s AND trade_date=ANY(%s::date[])""",(r["etf"],missing_dates)).fetchall())
                amounts_by_day[lookup]=list(amounts.values())
            full_amounts = amounts_by_day.get(lookup,[])
            full = (sum(num(v) for v in full_amounts)/5 if len(full_amounts)==5
                    and all(v is not None for v in full_amounts) else None)
            candidate = yn(full >= TURNOVER_MIN) if r["etf"] and full is not None else None
            details.append([day.isoformat(),slot,(day-timedelta(days=day.weekday())).isoformat(),family or UNKNOWN_FAMILY,
                r["name"],r["sid"],r["phase"],"FULL","无" if r["confirmed"] else "待核",r["etf"],r["status"],
                num(r["exposure"]),num(r["turnover"]),r["days"],full,candidate,r["ties"],r["reason"],rid])
    return (*group_sectors(details),missing)


def group_sectors(details):
    grouped = defaultdict(set)
    by_trigger = defaultdict(list)
    for row in details:
        by_trigger[(row[18],row[5])].append(row)
        if row[8] != "无":
            continue
        for scope in (("周", row[2]),("月",row[0][:7])):
            if row[3] not in SKIP_FAMILY:
                grouped[(*scope,row[3],"大类去重","")].add(row[18])
            grouped[(*scope,row[3],row[4],row[5])].add(row[18])
    summary = [[*k,len(v)] for k,v in sorted(grouped.items())]
    main = []
    for rows in by_trigger.values():
        item=list(rows[0])
        if len(rows)>1:
            item[9]=f"并列 {len(rows)} 只，见候选明细"
            item[12:16]=[None]*4
            item[17]="最高暴露并列，单只成交额见候选明细"
            known=[r for r in rows if r[14] is not None]
            if known:
                best=max(known,key=lambda r:r[14])
                item[14],item[15]=best[14],best[15]
                item[17]=f"最高暴露并列；完整五日均额与初选取并列中最高者 {best[9]}，其余见候选明细"
        main.append(item)
    return main,details,summary


def _audit_risk_timeline(audit):
    by_day = defaultdict(list)
    for item in audit or ():
        reason = item.get("reason")
        if reason not in ("SYS_RISK_RED", "SYS_RISK_NORMAL"):
            continue
        ts = stamp(item.get("published_at") or item.get("data_at") or item.get("at"))
        if ts:
            by_day[ts.date()].append((ts, "RED" if reason == "SYS_RISK_RED" else "NORMAL"))
    for entries in by_day.values():
        entries.sort(key=lambda x: x[0])
    return by_day


def _risk_state_at(timeline, ts):
    state = None
    for when, label in timeline.get(ts.date(), ()):
        if when <= ts:
            state = label
        else:
            break
    return state


def guard_review(pg, db, ns, state, first, stop, *, breadth_cache=None, eod_cache=None, next_day_cache=None,
                 param_sets=None, now=None):
    """Entry-gate skips and cancelled BUY orders with local-only T+1/T+3 and threshold simulation."""
    from modules.strategy_hermes import account_v22, ratchet_v22 as exits
    from modules.strategy_hermes.simulator import money
    from modules.strategy_hermes.stage2 import market_regime
    from modules.strategy_hermes.stage2.product_admission import price_limit_ratio
    rows = []
    risk_timeline = _audit_risk_timeline(state.get("audit"))
    slot_cache = {}
    cal_cache = {}
    ohlc_cache = {}
    param_sets = _load_param_sets(pg, ns) if param_sets is None else param_sets
    exec_rules = account_v22.execution_rules(state)
    same_day_buys = _same_day_real_buys(state)
    day_regime_hint = {}
    for a in state.get("audit") or ():
        if a.get("regime") in exits.PARAMETERS:
            ts0 = stamp(a.get("published_at") or a.get("data_at") or a.get("at"))
            if ts0:
                day_regime_hint.setdefault(ts0.date(), a["regime"])
    try:
        all_cal = [r[0] for r in pg.execute(
            "SELECT DISTINCT cal_date FROM supplier_trade_calendar WHERE exchange='SSE' AND is_open ORDER BY cal_date ASC"
        ).fetchall()]
    except Exception:
        all_cal = []
    try:
        regime_series = market_regime.stored_series(pg)
    except Exception:
        regime_series = {}
    regime_cache = {}

    def regime_on(day_date):
        if day_date not in regime_cache:
            prior = [d for d in all_cal if d < day_date]
            if prior and regime_series:
                regime_cache[day_date] = market_regime.classify(
                    regime_series, prior[-1].isoformat(), "DUAL"
                )["market_regime"]
            else:
                regime_cache[day_date] = day_regime_hint.get(day_date) or "RANGE_ROTATION"
        return regime_cache[day_date]

    def slot_for(rid):
        if not rid or not rid.startswith("octop-"):
            return None
        if rid not in slot_cache:
            r = pg.execute(
                "SELECT slot FROM round_tasks WHERE ns=%s AND report_id=%s LIMIT 1",
                (ns, rid),
            ).fetchone()
            slot_cache[rid] = r[0] if r and r[0] else None
        return slot_cache[rid]

    def follow_returns(etf, day, ref_price):
        if not etf or not ref_price or ref_price <= 0:
            return None, None
        if day not in cal_cache:
            cal_cache[day] = [
                r[0]
                for r in pg.execute(
                    """SELECT DISTINCT cal_date FROM supplier_trade_calendar
                       WHERE exchange='SSE' AND is_open AND cal_date>%s
                       ORDER BY cal_date ASC LIMIT 3""",
                    (day,),
                ).fetchall()
            ]
        days = cal_cache[day]
        t1 = None
        if len(days) >= 1:
            c1 = local_close_on(pg, db, etf, days[0], now=now)
            t1 = ratio(c1 - ref_price, ref_price) if c1 is not None else None
        t3 = None
        if len(days) >= 3:
            c3 = local_close_on(pg, db, etf, days[2], now=now)
            t3 = ratio(c3 - ref_price, ref_price) if c3 is not None else None
        return t1, t3

    def threshold_sim(etf, ts, regime, ref_price, reason, cand_atr=None, cand_limit=None, rev=None):
        if regime in exits.PARAMETERS:
            eff_regime = regime
        elif reason == "SKIP_NON_BULLISH_DAILY_IN_RANGE":
            eff_regime = "RANGE_ROTATION"
        else:
            eff_regime = regime_on(ts.date())
        p_ver, params = _effective_parameters(state, param_sets, ts)
        limit = str(cand_limit) if cand_limit else price_limit_ratio(etf)[0]
        atr_val = num(cand_atr)
        if atr_val is None and all_cal:
            atr_val = _local_atr20(pg, db, etf, ts.date(), all_cal, cache=ohlc_cache, now=now)
        revision = rev if isinstance(rev, dict) and "fallback_atr" in rev else (
            state.get("strategy_revision") if isinstance(state.get("strategy_revision"), dict) and "fallback_atr" in state.get("strategy_revision") else None
        )
        lines = exits.levels(eff_regime, str(atr_val) if atr_val is not None else None, limit, params, revision=revision)
        atr_src = lines.get("atr_source") or ("MEASURED" if atr_val is not None else "FLOOR")
        eff_atr = num(lines.get("effective_atr"))
        sim_ret, touch = None, None
        if reason == "SKIP_LIMIT_UP":
            touch = "UNFILLABLE"
        else:
            later = [b for b in same_day_buys.get((ts.date().isoformat(), etf), ()) if b[0] > ts]
            if later and ref_price and ref_price > 0:
                _, buy_px = min(later, key=lambda b: b[0])
                slip = num(getattr(exec_rules, "slippage_bps", None)) or D(0)
                est = ref_price * (1 + slip / 10000)
                sim_ret = buy_px / est - 1 if est > 0 else None
                touch = "SAME_DAY_BOUGHT"
            elif ref_price and ref_price > 0 and all_cal:
                from modules.strategy_hermes import restriction_impacts as _ri
                cal_iso = [d.isoformat() for d in all_cal]
                max_h = int(lines["max_days"]) + _ri.ATR_EXEMPT_DAYS
                for _ps in param_sets or ():
                    _raw_p = _ps.get("parameters")
                    if isinstance(_raw_p, dict) and set(_raw_p) == set(exits.PARAMETERS):
                        max_h = max(max_h, max(int(_raw_p[r][7]) for r in exits.PARAMETERS) + _ri.ATR_EXEMPT_DAYS)
                future = [d for d in all_cal if d > ts.date()][:max_h]
                raw_bars = _load_local_ohlc(pg, db, etf, future, cache=ohlc_cache, now=now)
                bars_iso = {
                    d.isoformat(): {
                        etf: dict(open=str(b["open"]), high=str(b["high"]), low=str(b["low"]), close=str(b["close"]))
                    }
                    for d, b in raw_bars.items()
                }
                budget = account_v22.CAPS.get(eff_regime, account_v22.CAPS["RANGE_ROTATION"])
                cap = num(state.get("capital")) or D("50000.00")
                unit = money(min(cap * budget[1] / budget[0], cap * D("0.25")))
                day_iso = ts.date().isoformat()
                sched = _ri._holding_day_schedule(
                    day_iso, eff_regime, atr_val, limit, p_ver, params, revision, state, param_sets,
                    cal_iso, lambda d_s: regime_on(date.fromisoformat(d_s)), max_h,
                )
                res_out = _ri._entry_outcome(
                    ref_price, day_iso, etf, cal_iso, bars_iso,
                    budget=unit, exec_rules=exec_rules, lines=lines, limit_ratio=limit,
                    day_schedule=sched, measured_atr=atr_val,
                )
                sim_ret = res_out.get("eval_return")
                touch = res_out.get("touch_first") or (res_out.get("status") if res_out.get("status") in ("PARTIAL", "NO_BAR") else None)
        return [f"v{p_ver}", atr_src, eff_atr, num(lines["stop"]), num(lines["arm"]),
                num(lines["target"]), int(lines["max_days"]), sim_ret, touch]

    # Match restriction_impacts: account_v22.cancel() writes both a CANCELLED order and an audit row.
    cancel_counts = defaultdict(int)
    for o in state.get("orders") or ():
        if o.get("action") in ("BUY", "ADD") and o.get("state") == "CANCELLED":
            c_ts = stamp(o.get("closed_at") or o.get("at"))
            c_reason = o.get("close_reason")
            if c_ts and c_reason:
                cancel_counts[(c_ts, o.get("etf"), c_reason)] += 1

    for a in state.get("audit") or ():
        reason = a.get("reason")
        if reason not in GUARD_REASONS:
            continue
        ts = stamp(a.get("published_at") or a.get("data_at") or a.get("at"))
        if not ts or not (first <= ts.date() < stop):
            continue
        etf = a.get("etf")
        ckey = (ts, etf, reason)
        if cancel_counts.get(ckey):
            cancel_counts[ckey] -= 1
            continue
        event = a.get("event") or ""
        stage = "成交前跳过" if reason == "SKIP_THIN_BOOK" and event.startswith("quotes:") else "报告期跳过"
        rid = event if event.startswith("octop-") else None
        slot = slot_for(rid)
        threshold = num(a.get("max_day_gain")) if reason == "SKIP_CHASE_DAY_GAIN" else (
            num(a.get("max_day_high_gain")) if reason == "SKIP_CHASE_DAY_HIGH" else None
        )
        day_gain = num(a.get("day_gain"))
        day_high_gain = num(a.get("day_high_gain"))
        # Prefer real-time snapshot at/before decision timestamp to avoid stale sys_risk metrics
        b_up, b_board = market_breadth_at(pg, ts, breadth_cache)
        up_ratio = b_up if b_up is not None else num(a.get("up_ratio"))
        board_up = b_board if b_board is not None else num(a.get("board_up_ratio"))
        risk_state = a.get("sys_risk_state") or _risk_state_at(risk_timeline, ts)
        if risk_state is None and reason == "SKIP_INTRADAY_SYS_RISK":
            risk_state = "RED"
        ref_price = num(a.get("last_price")) or local_price_at(pg, ns, etf, ts)
        t1, t3 = follow_returns(etf, ts.date(), ref_price)
        t0_up, t0_board = eod_breadth_on(pg, ts.date(), eod_cache, now=now)
        t1_day = next_trade_day(pg, ts.date(), next_day_cache)
        t1_up, t1_board = eod_breadth_on(pg, t1_day, eod_cache, now=now)
        tail = threshold_sim(etf, ts, a.get("regime"), ref_price, reason)
        rows.append([
            ts.date().isoformat(), ts.strftime("%H:%M:%S"), slot, etf, a.get("regime"),
            stage, reason, threshold, day_gain, day_high_gain,
            up_ratio, board_up, risk_state, ref_price, t1, t3, event,
            t0_up, t0_board, t1_up, t1_board, *tail,
        ])

    for o in state.get("orders") or ():
        if o.get("action") not in ("BUY", "ADD") or o.get("state") != "CANCELLED":
            continue
        ts = stamp(o.get("closed_at") or o.get("at"))
        if not ts or not (first <= ts.date() < stop):
            continue
        etf = o.get("etf")
        oid = o.get("id") or ""
        cg = o.get("chase_guard") or {}
        cand = o.get("candidate") or {}
        reason = o.get("close_reason") or o.get("last_block") or ("CANCEL_CHASE_GUARD" if cg else "CANCELLED_BUY")
        rid = cand.get("report_id") or (oid.split(":", 1)[0] if oid.startswith("octop-") else None)
        slot = slot_for(rid)
        threshold = num(cg.get("max_day_gain")) if cg.get("max_day_gain") is not None else num(cg.get("max_day_high_gain"))
        day_gain = num(cg.get("day_gain"))
        if day_gain is None and cg.get("last_price") is not None and cg.get("prev_close") is not None:
            prev = num(cg.get("prev_close"))
            day_gain = ratio(num(cg.get("last_price")) - prev, prev) if prev else None
        day_high_gain = num(cg.get("day_high_gain"))
        b_up, b_board = market_breadth_at(pg, ts, breadth_cache)
        up_ratio = b_up if b_up is not None else num(cg.get("up_ratio"))
        board_up = b_board if b_board is not None else num(cg.get("board_up_ratio"))
        risk_state = cg.get("sys_risk_state") or _risk_state_at(risk_timeline, ts)
        ref_price = num(cg.get("last_price")) or local_price_at(pg, ns, etf, ts)
        t1, t3 = follow_returns(etf, ts.date(), ref_price)
        t0_up, t0_board = eod_breadth_on(pg, ts.date(), eod_cache, now=now)
        t1_day = next_trade_day(pg, ts.date(), next_day_cache)
        t1_up, t1_board = eod_breadth_on(pg, t1_day, eod_cache, now=now)
        tail = threshold_sim(etf, ts, cg.get("regime"), ref_price, reason,
                             cand_atr=cand.get("atr"), cand_limit=cand.get("limit_ratio"),
                             rev=o.get("strategy_revision"))
        rows.append([
            ts.date().isoformat(), ts.strftime("%H:%M:%S"), slot, etf, cg.get("regime"),
            "成交前撤单", reason, threshold, day_gain, day_high_gain,
            up_ratio, board_up, risk_state, ref_price, t1, t3, oid,
            t0_up, t0_board, t1_up, t1_board, *tail,
        ])

    rows.sort(key=lambda r: (r[0], r[1], r[3] or ""))
    return rows


CYCLE_HEAD = ["周期 ID","ETF","买入档位","买入时间 · 上海","买入加权价","最终平仓 · 上海","卖出加权价",
    "退出原因（全部批次）","毛收益（元）","毛收益率","费用（元）","净收益（元）","净收益率","买时涨跌",
    "Ask1 ≥ VWAP","买时日线多头","T+0 午后硬止损","卖时日K强","卖后最高","当日收盘","缓冲模拟卖价",
    "缓冲差价率","合格退出批次数","费用状态","入场 MA 状态","入场行情源时",
    "买入轮次","持仓最高浮盈","最高浮盈日期","最高浮盈在买入当天","触及保本线","触及目标线",
    "策略版本","买时最高涨幅","入场全市场上涨占比","入场板块上涨占比","开仓红灯状态","实盘跟随状态",
    "当日收盘全市场上涨占比","当日收盘板块上涨占比","T+1 收盘全市场上涨占比","T+1 收盘板块上涨占比",
    "门限版本","ATR来源","生效ATR","当笔止损线","当笔保本线","当笔目标线","当笔回撤线","最大持有天数"]
EXIT_HEAD = ["周期 ID","ETF","退出原因","触发时间","触发行情源时","实际卖出时间","实际卖价","份额",
             "卖时日K强","卖后最高","当日收盘","缓冲模拟卖价","缓冲差价率","观测到的卖后最高","回放状态","订单 ID"]
FILL_HEAD = ["周期 ID","ETF","成交动作","成交时间","行情源时","成交价","份额","金额（元）","费用（元）","触发原因","订单 ID",
             "盘口参考价","盘口深度（元）"]
GUARD_HEAD = ["日期","时间","轮次","ETF","大盘档位","拦截环节","拦截原因","阈值","当时现价涨幅","当时最高涨幅",
              "全市场上涨占比","板块上涨占比","红灯状态","拦截参考价","T+1 涨跌幅","T+3 涨跌幅","事件 / 订单 ID",
              "当日收盘全市场上涨占比","当日收盘板块上涨占比","T+1 收盘全市场上涨占比","T+1 收盘板块上涨占比",
              "门限版本","ATR来源","生效ATR","当档止损线","当档保本线","当档目标线","最大持有天数","按门限模拟收益率","门限触及结果"]
SECTOR_HEAD = ["日期","轮次","周起始日","大类","板块名称","板块代码","模型原判","证据等级","可开仓 READY",
    "最高暴露候选 ETF","暂停状态","已知暴露","近五日观测均额（元）","有效日数","完整五日全天均额（元）",
    "扩池初选 ≥3000万元","最高暴露并列数","执行原因","报告 ID"]


def stats(cycles, exits, missing):
    nets = [r[11] for r in cycles if r[11] is not None]
    wins = [r for r in cycles if r[11] is not None and r[11]>0]
    losses = [r for r in cycles if r[11] is not None and r[11]<0]
    resolved = [r[16] for r in cycles if r[16] in ("Y","N")]
    exp = [r[12] for r in exits if r[8]=="Y" and r[12] is not None]
    rows = [["最终平仓周期数",len(cycles),None],["已核费用周期数",len(nets),None],
        ["盈利 / 亏损 / 持平",f"{len(wins)} / {len(losses)} / {sum(n == 0 for n in nets)}","只用已核净额"],
        ["净胜率",ratio(D(len(wins)),len(nets)),"净盈利笔数 / 已核净额笔数"],
        ["毛收益合计（元）",sum(r[8] for r in cycles) if cycles and all(r[8] is not None for r in cycles) else None,None],
        ["全月累计净收益（元）",sum(nets) if nets and len(nets)==len(cycles) else None,"全月费用齐备后填报"],
        ["单笔最大净盈利（元）",max((r[11] for r in wins),default=None),"已核费用样本"],
        ["单笔最大净亏损（元）",min((r[11] for r in losses),default=None),"已核费用样本"],
        ["T+0 午后硬止损笔数",resolved.count("Y"),None],
        ["T+0 午后硬止损占比",ratio(D(resolved.count("Y")),len(resolved)),f"可判 {len(resolved)} 笔"]]
    for label, group in [("亏损",losses),("盈利",wins)]:
        for key,index,test in [("入场涨跌 > 2.5%",13,lambda x:x>D(".025")),("Ask1 < VWAP",14,lambda x:x=="N"),
                               ("买时日线多头 = N",15,lambda x:x=="N")]:
            data=[r[index] for r in group if r[index] is not None]
            rows.append([f"{label}组 · {key}",ratio(D(sum(test(x) for x in data)),len(data)),f"有效 {len(data)} / {len(group)}"])
    rows += [["有效缓冲样本（成交批次）",len(exp),"卖时日K强=Y 且回放有效"],
             ["正差价批次",sum(v>0 for v in exp),None],["正差价占比",ratio(D(sum(v>0 for v in exp)),len(exp)),None],
             ["累计缓冲差价率",sum(exp) if exp else None,"各有效成交批次差价率之和"],
             ["缺冻结资料的报告数",len(missing),"；".join(missing) or None]]
    return rows


def col(n):
    s = ""
    while n:
        n,k = divmod(n-1,26)
        s = chr(65+k)+s
    return s


def write_xlsx(path, sheets):
    """Small macro-free OOXML workbook; no external writer on the production image."""
    office="http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    main="http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    rel="http://schemas.openxmlformats.org/package/2006/relationships"
    types="http://schemas.openxmlformats.org/package/2006/content-types"
    def child(root,tag,**atts):
        return ET.SubElement(root,tag,{k:str(v) for k,v in atts.items()})
    def put(z,path,element):
        z.writestr(path,ET.tostring(element,encoding="utf-8",xml_declaration=True))
    book=ET.Element("workbook",{"xmlns":main,"xmlns:r":office})
    book_sheets=child(book,"sheets")
    relationships=ET.Element("Relationships",xmlns=rel)
    rootrels=ET.Element("Relationships",xmlns=rel)
    child(rootrels,"Relationship",Id="rId1",Type=office+"/officeDocument",Target="xl/workbook.xml")
    content=ET.Element("Types",xmlns=types)
    child(content,"Default",Extension="rels",ContentType="application/vnd.openxmlformats-package.relationships+xml")
    child(content,"Default",Extension="xml",ContentType="application/xml")
    prefix="application/vnd.openxmlformats-officedocument.spreadsheetml."
    child(content,"Override",PartName="/xl/styles.xml",ContentType=prefix+"styles+xml")
    child(content,"Override",PartName="/xl/workbook.xml",ContentType=prefix+"sheet.main+xml")
    child(relationships,"Relationship",Id="style",Type=office+"/styles",Target="styles.xml")
    style='''<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><fonts count="2">
    <font><sz val="11"/><name val="等线"/></font><font><b/><color rgb="FFFFFFFF"/><sz val="11"/><name val="等线"/></font>
    </fonts><fills count="3"><fill><patternFill patternType="none"/></fill><fill><patternFill patternType="gray125"/></fill>
    <fill><patternFill patternType="solid"><fgColor rgb="FF185354"/><bgColor indexed="64"/></patternFill></fill></fills>
    <borders count="1"><border/></borders><cellStyleXfs count="1"><xf/></cellStyleXfs><cellXfs count="5">
    <xf fontId="0" fillId="0" borderId="0" numFmtId="0"/><xf fontId="1" fillId="2" borderId="0" numFmtId="0" applyFill="1" applyFont="1"/>
    <xf numFmtId="10" applyNumberFormat="1"/><xf numFmtId="4" applyNumberFormat="1"/>
    <xf applyAlignment="1"><alignment wrapText="1" vertical="center"/></xf></cellXfs>
    <cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles></styleSheet>'''
    path=Path(path)
    path.parent.mkdir(parents=True,exist_ok=True)
    tmp=path.with_name("."+path.name+"."+uuid4().hex+".part")
    try:
        with ZipFile(tmp,"w",ZIP_DEFLATED) as z:
            z.writestr("xl/styles.xml",style.encode())
            for i,(name,header,rows,pct) in enumerate(sheets,1):
                sheet=ET.Element("worksheet",xmlns=main)
                views=child(sheet,"sheetViews")
                child(child(views,"sheetView",workbookViewId=0),"pane",ySplit=1,topLeftCell="A2",activePane="bottomLeft",state="frozen")
                widths=child(sheet,"cols")
                sizes=[]
                def units(value):
                    return sum(2 if unicodedata.east_asian_width(ch) in "WF" else 1 for ch in value)
                for j,key in enumerate(header):
                    strings = [key]+[str(row[j]) for row in rows[:150] if row[j] is not None]
                    w=min(max(12,max(units(v) for v in strings)+3),84)
                    sizes.append(w)
                    child(widths,"col",min=j+1,max=j+1,width=w,customWidth=1)
                data=child(sheet,"sheetData")
                for ri,values in enumerate([header,*rows],1):
                    lines=max([1]+[(units(v)+sizes[j]-4)//(sizes[j]-3)
                                   for j,v in enumerate(values) if isinstance(v,str)])
                    row=child(data,"row",r=ri,ht=25 if ri==1 else min(400,19*lines),customHeight=1)
                    for ci,val in enumerate(values):
                        if val is None: continue
                        cell=child(row,"c",r=f"{col(ci+1)}{ri}")
                        is_pct = ci in pct or (name=="月度统计" and ci==1 and (values[0] in (
                            "净胜率","T+0 午后硬止损占比","正差价占比","累计缓冲差价率") or "组 · " in values[0]))
                        if ri==1: cell.set("s","1")
                        if isinstance(val,(int,float,D)) and not isinstance(val,bool):
                            if is_pct: cell.set("s","2")
                            child(cell,"v").text=str(val)
                        else:
                            cell.set("t","inlineStr")
                            if ri>1:
                                cell.set("s","4")
                            text=re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]","",str(val))[:32767]
                            child(child(cell,"is"),"t").text=text
                child(sheet,"autoFilter",ref=f"A1:{col(len(header))}{max(1,len(rows)+1)}")
                child(book_sheets,"sheet",name=name,sheetId=i,**{"r:id":f"rId{i}"})
                child(relationships,"Relationship",Id=f"rId{i}",Type=office+"/worksheet",Target=f"worksheets/sheet{i}.xml")
                child(content,"Override",PartName=f"/xl/worksheets/sheet{i}.xml",ContentType=prefix+"worksheet+xml")
                put(z,f"xl/worksheets/sheet{i}.xml",sheet)
            put(z,"[Content_Types].xml",content)
            put(z,"_rels/.rels",rootrels)
            put(z,"xl/workbook.xml",book)
            put(z,"xl/_rels/workbook.xml.rels",relationships)
        os.replace(tmp,path)
    finally:
        tmp.unlink(missing_ok=True)


def stock_dual_sheets(pg, ns, first, stop):
    """Read the persisted paper journal, keeping experiments and ETF balances separate."""
    if not pg.execute("SELECT to_regclass('stk_dual_daily')",()).fetchone()[0]:
        return []
    days = pg.execute("""SELECT day::text,experiment,track,body FROM stk_dual_daily
        WHERE ns=%s AND day>=%s AND day<%s ORDER BY day,experiment,track""",(ns,first,stop)).fetchall()
    if not days:
        return []
    daily, trials = [], []
    for day,experiment,track,data in days:
        a = obj(data)
        for cap, counts in a.get("trials", {}).items():
            trials.append([day,experiment,track,a.get("entry_version"),D(cap)/100,counts["submitted"],
                           counts["filled"],counts["sells"],D(counts["fees"]),
                           D(counts["pnl"]) if counts["sells"] else None])
        daily.append([day,experiment,track,a["regime"],"收盘" if a["closed"] else "盘中",
                      *[D(a[k]) for k in ("nav","cash","locked","free","gross","realized","fees")],
                      D(a["nav"])/D(50000)-1,a["positions"],a["orders"],",".join(a["stale"])])
    rows = pg.execute("""SELECT to_char(occurred_at AT TIME ZONE 'Asia/Shanghai','YYYY-MM-DD HH24:MI:SS.MS'),
        experiment,track,frame_key,body FROM stk_dual_events WHERE ns=%s
        AND occurred_at >= (%s::date::timestamp AT TIME ZONE 'Asia/Shanghai')
        AND occurred_at < (%s::date::timestamp AT TIME ZONE 'Asia/Shanghai')
        ORDER BY occurred_at,experiment,track,seq""",(ns,first,stop)).fetchall()
    events = []
    numeric = ("limit","price","cost","stop","fee","pnl","reserve","released","cash","locked","free")
    for stamp,experiment,track,key,data in rows:
        e = obj(data)
        events.append([stamp,experiment,track,key,e["order"],e.get("replacement"),e.get("report"),
                       e["code"],e["side"],e["kind"],e["reason"],e.get("regime"),e.get("delay"),
                       e.get("quantity",e.get("left")),e.get("remaining"),
                       *[D(e[k]) if e.get(k) is not None else None for k in numeric],
                       e.get("version"),e.get("book"),e.get("entry_order"),e.get("entry_version"),e.get("entry_cap")])
    sheets = [("个股双账户净值",["交易日","实验","账户","市场","估值时点","净值","现金","预占","可用","持仓市值",
                "累计已实现","累计费用","累计净收益率","持股数","在途数","估值待复核"],daily,{12}),
            ("个股双账户流水",["北京时间","实验","账户","决策帧","订单","递补原订单","报告","股票","方向","事件",
                "原因","市场","延迟秒","股数","成交后余量","限价","成交价","持仓成本","保护线","费用","已实现",
                "委托预占","撤余释放","现金","总预占","可用","参数版本","盘口批次","入场订单","准入版本","熊市门限百分比"],events,set())]
    if trials:
        sheets.append(("个股门限对照",["交易日","实验","账户","准入版本","熊市门限","买单","有成交买单",
                         "卖出成交笔数","费用","已实现净额"],trials,{4}))
    return sheets


def stock_exit_sheet(pg, ns, first, stop):
    stock_rows = pg.execute("""SELECT DISTINCT ON (s.entry_id,s.exit_policy_version)
        s.trade_date::text,r.mode,e.symbol,s.entry_id,s.stock_version,s.stock_regime,s.board_type,
        e.entry_price,e.roundtrip_bps,s.trigger_reason,s.exit_status,s.exit_price,
        CASE WHEN s.exit_status='EXITED_SIM' THEN s.exit_ret_net END,
        s.params_hash,s.available_at::text
        FROM stk_pen_sim_exits s JOIN stk_pen_entries e ON e.ns=s.ns AND e.id=s.entry_id
        JOIN stk_pen_runs r ON r.ns=s.ns AND r.id=s.run_id
        WHERE s.ns=%s AND s.trade_date>=%s AND s.trade_date<%s AND s.stock_version IS NOT NULL
        ORDER BY s.entry_id,s.exit_policy_version,s.revision DESC""",(ns,first,stop)).fetchall()
    if stock_rows:
        return ("个股分钟退出",["入场日","模式","标的","入场编号","个股版本","档位","板别",
            "成本","往返费率(bp)","触发原因","状态","退出价格","净收益","参数摘要","可用时间"],stock_rows,{12})


def policy_sheets(pg, namespace, first, stop, now=None):
    """Reuse the exact API projection on the monthly service's read-only connection."""
    from contextlib import nullcontext
    from modules.strategy_hermes import restriction_impacts
    from modules.stock_penetration import rule_tracking

    class MonthlyLedger:
        ns = namespace

        def _connect(self):
            return nullcontext(self)

        def transaction(self):
            return pg.transaction()

        def execute(self,*args):
            # Match PostgresLedger without changing the caller's JSON adapters.
            from psycopg.types.json import set_json_loads
            cur = pg.cursor()
            set_json_loads(lambda raw:raw.decode("utf-8"),context=cur)
            return cur.execute(*args)

    ledger = MonthlyLedger()
    now = now or datetime.now(CHINA)
    config,body = pg.execute("SELECT config,body FROM v22_accounts WHERE ns=%s",(namespace,)).fetchone()
    cal = obj(config).get("calendar",[])
    history = obj(body).get("policy_history",[])
    def policy_at(at):
        active = next((h for h in reversed(history) if h["effective_at"] <= at),None)
        if not active:
            return [0,"P0"]
        from modules.strategy_hermes.strategy_policy import validator
        return [active["version"],validator(active["policy"])]
    query = f"start={first}&end={stop-timedelta(days=1)}"
    rows,events = [],[]
    for label,fn in [("ETF",restriction_impacts.read),("个股",rule_tracking.read_rule_tracking)]:
        result = fn(ledger,cal,query+("&mode=FORWARD" if label=="个股" else ""),now=now)
        data = result.get("impacts",result)
        if not data.get("algorithm"):
            continue
        for dimension,items in [("大盘",data["by_regime"]),*data["by_period"].items(),
                                ("纪元",data["by_lifecycle"]),("规则内子原因",data["sub_breakdowns"])]:
            for r in items:
                key = r.get("id") or r.get("epoch") or r.get("regime") or "/".join(
                    r[k] for k in ("rule_id","board_group","market_regime_at_decision","sub_reason"))
                rows.append([label,dimension,key,r["triggers"],r["unique_triggers"],r["decided"],
                             r["pending"],r["positive_rate"],D(r["avoided"]),D(r["missed"]),
                             D(r["net_impact_cny"]),data["algorithm"],now.isoformat()])
        for r in data["events"]:
            amount = D(r["rule_impact_cny"]) if r["rule_impact_cny"] is not None else None
            events.append([label,r["event_key"],r["at"],r.get("symbol") or r["etf"],r["rule_id"],
                           r["sub_reason"],r["board_group"],r["market_regime_at_decision"],r["execution_regime"],
                           r["entry_regime"],r["epoch"],r["evidence_quality"],r["lifecycle_state"],
                           amount if r["dedup_primary"] else None,amount if r["global_primary"] else None,
                           r.get("pending_reason"),r.get("pending_note"),"是" if r["global_primary"] else "否",
                           *(policy_at(r["at"]) if label=="ETF" else [None,None])])
    from modules.strategy_hermes.rule_configuration import workbook_rows
    return [("规则贡献",["资产","口径","分组","触发","主项","判定","待评估","正向率","规避风险元","丢失利润元","净影响元","算法","截止时间"],rows,set()),
            ("规则主项",["资产","事件键","触发时刻","标的","规则","子原因","板块","大盘","执行档","入场档","纪元",
                        "证据","生命周期","规则内元","总账元","待评估代码","待评估原因","总账主项","事件时策略版本","校验器"],events,set()),
            ("买点机会与口径",["机会ID","交易日","ETF","试验组","状态","基准口径","实盘真单基准元","模拟标准基准元","反事实回算元","待评估原因","检查帧数"],
             _entry_opportunity_rows(pg, namespace, first, stop), set()),
            ("规则配置索引",["资产","规则编号","规则名称","分类","编辑入口","参数组","规则说明","页面定位"],workbook_rows(),set())]


def _entry_opportunity_rows(pg, ns, first, stop):
    try:
        exists = pg.execute("SELECT to_regclass('entry_opportunities')").fetchone()
        if not exists or not exists[0]:
            return []
        rows = pg.execute(
            """SELECT o.opportunity_id, o.trade_date::text, o.etf, o.guard_mode, o.final_state,
                      (SELECT count(*) FROM entry_checks c WHERE c.ns=o.ns AND c.opportunity_id=o.opportunity_id)
               FROM entry_opportunities o
               WHERE o.ns=%s AND o.trade_date>=%s AND o.trade_date<%s
               ORDER BY o.created_at, o.opportunity_id""",
            (ns, first, stop),
        ).fetchall()
    except Exception:
        return []
    out = []
    for oid, day, etf, group, status, checks in rows:
        caliber = "LIVE_ACTUAL_BENCHMARK" if str(group or "SHADOW").upper() == "SHADOW" else "COUNTERFACTUAL_BOOK"
        out.append([oid, day, etf, group, status, caliber, None, None, None, "PENDING_SETTLEMENT", int(checks or 0)])
    return out


def export_month(pg, db, ns, month, output, *, start_day=None):
    """Replace the generated draft atomically. Store manually signed copies separately."""
    first=date.fromisoformat(month+"-01")
    stop=first+timedelta(days=calendar.monthrange(first.year,first.month)[1])
    observation = date.fromisoformat(start_day) if isinstance(start_day,str) else (start_day or START)
    first=max(first,observation)
    account=pg.execute("SELECT body FROM v22_accounts WHERE ns=%s",(ns,)).fetchone()
    if account is None:
        raise ValueError("v2.2 account unavailable")
    state=obj(account[0])
    freeze_fee_basis(db,ns,state)
    skipped_map = live_skipped_cycles(pg, ns)
    breadth_cache, eod_cache, next_day_cache = {}, {}, {}
    cycles, fills, exits = [],[],[]
    for pos in sorted(state.get("closed_cycles",()),key=lambda p:stamp(p["closed_at"])):
        if first<=stamp(pos["closed_at"]).date()<stop:
            c,f,x=(cycle_review(pg,db,ns,state,pos,skipped_map=skipped_map,breadth_cache=breadth_cache,
                                eod_cache=eod_cache,next_day_cache=next_day_cache)
                   if valid_fills(pos) else unresolved_cycle(pos))
            cycles.append(c)
            fills.extend(f)
            exits.extend(x)
    guards = guard_review(pg, db, ns, state, first, stop, breadth_cache=breadth_cache,
                          eod_cache=eod_cache, next_day_cache=next_day_cache, param_sets=_load_param_sets(pg, ns))
    main,candidates,grouped,missing=sector_review(pg,db,ns,first,stop)
    checks=[
      ["以损定仓","T+0 午后硬止损 ≥30%，或多次单笔净亏接近 300–380 元并拖累净值","人工评审"],
      ["盘中刹车 / 日线过滤","特征在亏损单中 ≥50%，且盈利组明显较低；逐项比较","人工评审"],
      ["K 线缓冲止盈","有效样本累计差价显著为正（参考 +3%）且正差价占比 >50%","人工评审"],
      ["旗舰扩池","同一大类两周 ≥2 次，独家旗舰暴露 ≥60%、完整日均额 ≥3000万–5000万元","人工评审"],
      ["费用","逐批核对费率、费用及完整覆盖后签核","待签"],
      ["Skill / 引擎","逐日核对四处内容和引擎变更记录","待签"],
      ["账本 / 工作台 / Redis","复核观察期每日对账留痕","待签"],
      ["策略结论归档 / QMT","归档签核后由负责人决定后续联调","待签"]]
    notes=[
      ["覆盖月份",month],["复盘起点",observation.isoformat()],["数据范围","历史验数（含正式起点前的数据）" if observation<START else "正式月报"],
      ["来源","v22_accounts / v22_quotes、发布报告及冻结研究、独立 SQLite 行情与日线"],
      ["归属","上海时区最终平仓月份；完整包含跨月开仓和分批卖出。"],
      ["空值","表示缺数、不适用或待核；批次成交与合格退出保留原订单和源时。"],
      ["价格与费用","加权成交价=各批实际成交金额之和 / 总份额。毛收益=卖出总额−买入总额；净额再扣买卖费用。"],
      ["日线","按当时价与已结束交易日日收盘算滚动 MA。MA20 当日价在均线上且斜率≥0；MA5 斜率>0。"],
      ["VWAP 站稳","两次不同源时、间隔≤30秒且在 VWAP 上方。行情来自订单/成交时已收到的记录。"],
      ["卖后模拟","按实际卖出起观测，峰值含成交所用行情价。回撤≥0.6%或跌破 VWAP 首触，取随后的有效买一（≤30秒）；无触发到15:00取收盘买一。费用状态=已核且周期记录了卖出滑点（slippage_bps）时，模拟卖价=有效买一×(1−滑点率)，与实际成交同口径；缺滑点记录的旧周期不扣滑点。"],
      ["持仓过程","买入轮次取买单关联报告 round_tasks.slot；持仓最高浮盈取买入至最终平仓期间 v22_quotes 逐笔观测价最高点相对买入加权价的涨幅（不含买入前当日高点），最高浮盈日期为首次触及该最高价的上海日期；触及保本线按账本 breakeven_price 激活或最高价达到 cost×(1+arm) 判定；触及目标线按目标减半或最高价达到 cost×(1+target) 判定（含 T+0 当日触及但次日未触发减半的情形）。"],
      ["入场门禁与事后表现","汇总 audit 中的禁止追高（SKIP_CHASE_DAY_GAIN / SKIP_CHASE_DAY_HIGH）、盘中红灯（SKIP_INTRADAY_SYS_RISK）、震荡非多头（SKIP_NON_BULLISH_DAILY_IN_RANGE）、盘口深度不足（SKIP_THIN_BOOK）及买单撤单。判定时刻全市场/板块上涨占比优先取 collected_at ≤ 判定时刻的实时快照（无未来数据），仅在本地库缺失时回退 audit 自带值。表末「当日收盘」与「T+1 收盘」广度仅取 14:55–15:05 已收盘窗口，用于回测预判准确性；原始 T+1 / T+3 涨跌幅保留未裁剪走势供调门限使用。「按门限模拟收益率」与「门限触及结果」按与线上工作台相同的三档止盈止损门限版本、ATR20、T+1 规则及账户佣金滑点模拟（仅读取本地已有 md_bars 与 supplier_market_batches 日线，不调用 Tushare 补齐；未收盘或缺失均留空）。"],
      ["门限底座","关闭周期表末追加门限版本、ATR来源、生效ATR、当笔止损线、当笔保本线、当笔目标线、当笔回撤线、最大持有天数，取自周期入场时已冻结的参数快照，用于复盘三档门限松紧。"],
      ["卖后缺口","相邻源时超过30秒（扣午休）后停止首触判定。卖后观测到全天最高价，或卖后累计日高进一步创新高且取得全天最终最高时，确认卖后最高；其余只展示已观测最高。买一需有足额深度。"],
      ["分批","不同退出订单/不同成交批次逐行保留。多合格批次见明细，不用最终退出覆盖前序减半。"],
      ["满10周期决策","各月按自然月展示。以正式起点起整周期累计满10笔作复核；跨月时合并相邻月的周期ID去重。两周踏空按连续两周跨月核对；周月汇总只含本文件覆盖日期。"],
      ["踏空","大类汇总按大类×报告去重，板块汇总按代码×报告去重。大类取自 tools/sector_families.json（板块代码优先，确定性名称兜底），余项进入待核；小众题材单列，不进入大类去重汇总。PENDING 保留原状态。"],
      ["成交额","观测均额取当轮冻结值并附有效日数。完整五日全天均额只用报告日前五个已收盘交易日的完整日线成交额（不足五日留空）；≥3000万元为扩池初选（Y/N）。最高暴露并列时，主线行回填并列候选中完整五日均额最高者，其余见候选明细。"],
      ["归档","此文件是自动生成稿。签字或手工备注请另存独立复核副本，随后重跑只更新生成稿。"]]
    scope_label = "历史验数，包含正式观察期前的成交" if observation < START else "正式月报"
    chase_hits = sum(1 for r in guards if r[6] in CHASE_REASONS or r[6] == "CANCEL_CHASE_GUARD")
    red_hits = sum(1 for r in guards if r[6] == "SKIP_INTRADAY_SYS_RISK")
    other_hits = len(guards) - chase_hits - red_hits
    red_cycles = [r for r in cycles if len(r) > 36 and r[36] == "RED"]
    red_net = sum(r[11] for r in red_cycles if r[11] is not None) if any(r[11] is not None for r in red_cycles) else None
    summary = [["记账月份",month,scope_label],
               ["观察起点",observation.isoformat(),"周期按上海时区最终平仓日归入对应月份。"],
               *stats(cycles,exits,missing),
               ["禁止追高拦截次数", chase_hits, "SKIP_CHASE_DAY_GAIN / SKIP_CHASE_DAY_HIGH / 追高撤单"],
               ["红灯拦截次数", red_hits, "SKIP_INTRADAY_SYS_RISK"],
               ["其他门禁拦截次数", other_hits, "非多头 / 盘口深度不足 / 其他买单撤单"],
               ["红灯开仓周期数（实盘跳过）", len(red_cycles), f"模拟净收益合计：{red_net}" if red_net is not None else "无已核净收益"]]
    notes.extend([
        ["大盘档位","BEAR_DEFENSE 为熊市防守，RANGE_ROTATION 为震荡轮动，BULL_OFFENSE 为牛市进攻。"],
        ["常见退出代码","STOP_LOSS_HIT 为硬止损，AI_FIRST_WEAK_REDUCE 为首次转弱减仓，TIME_EXIT_STAGNANT 为滞涨退出。TARGET_PROFIT_REDUCE 为目标减半，TRAILING_TAKE_PROFIT 为移动止盈，TIME_EXIT_MAX_DAYS 为持有时间上限。"]
    ])
    sheets=[("月度统计",["指标","值","口径 / 覆盖"],summary,set()),
        ("关闭周期",CYCLE_HEAD,cycles,{9,12,13,21,27,33,34,35,38,39,40,41,44,45,46,47,48}),("成交批次",FILL_HEAD,fills,set()),
        ("合格退出",EXIT_HEAD,exits,{12}),("主线踏空明细",SECTOR_HEAD,main,{11}),
        ("踏空候选明细",SECTOR_HEAD,[r for r in candidates if r[9]],{11}),
        ("周月踏空汇总",["范围","周期起点","大类","板块","板块代码","触发次数"],grouped,set()),
        ("决策与签核",["项目","判据 / 签核项","状态"],checks,set()),("填报口径",["项目","说明"],notes,set()),
        ("入场门禁拦截明细",GUARD_HEAD,guards,{7,8,9,10,11,14,15,17,18,19,20,23,24,25,26,28})]
    stock_sheet = stock_exit_sheet(pg, ns, first, stop)
    if stock_sheet:
        sheets.append(stock_sheet)
    sheets.extend(stock_dual_sheets(pg, ns, first, stop))
    if hasattr(pg,"pgconn") and first<stop:
        sheets.extend(policy_sheets(pg,ns,first,stop))
    write_xlsx(output,sheets)
    return dict(month=month,cycles=len(cycles),fills=len(fills),eligible_exits=len(exits),guard_rows=len(guards),
                sector_rows=len(main),
                sector_candidate_rows=sum(bool(r[9]) for r in candidates),
                missing_reports=len(missing),sheets=len(sheets),file=str(output),
                observation=dict(cycles=[r[0] for r in cycles],verified=[r[0] for r in cycles if r[11] is not None],
                                 grouped=[[*r[:-1],r[-1]] for r in grouped]))
