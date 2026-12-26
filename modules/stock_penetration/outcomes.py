"""P3-A fixed T+1 outcomes & full top-15 reference_returns (spec §7.1-7.3, A05, A15, A16)."""
from datetime import date, datetime, time
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP, localcontext
import json

from modules.strategy_hermes.ledger import encode, fingerprint
from modules.strategy_hermes.simulator import CHINA, PRECISION, moment

from . import FILL_BACKFILL_MAX_OPEN_DAYS, LABEL_VERSION
from .universe import next_open_day

QUANT_RET = Decimal("0.00000000000001")
QUANT_PX = Decimal("0.00000001")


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


def net_return(price, entry_price, roundtrip_bps):
    """net(X) = X / entry_price - 1 - roundtrip_bps / 10000 (spec §7.1)."""
    px = _dec(price)
    ep = _dec(entry_price)
    bps = _dec(roundtrip_bps)
    if px is None or ep is None or ep <= 0 or bps is None:
        return None
    with localcontext(PRECISION):
        return (px / ep - Decimal(1) - bps / Decimal("10000")).quantize(QUANT_RET, rounding=ROUND_HALF_UP)


def gross_return(price, frozen_price):
    """reference_r(X) = X / frozen_price - 1 (un-deducted)."""
    px = _dec(price)
    fp = _dec(frozen_price)
    if px is None or fp is None or fp <= 0:
        return None
    with localcontext(PRECISION):
        return (px / fp - Decimal(1)).quantize(QUANT_RET, rounding=ROUND_HALF_UP)


def extract_minute_anchors(bars, target_day_str):
    """Extract exact 09:35 and 10:00 minute closes and extremum order for ``target_day_str``.

    Excludes 09:30 opening auction marker as a full 1-minute bar; never substitutes 09:36 for missing 09:35.
    """
    day_bars = []
    for bar in bars or ():
        ts = bar.get("bar_at")
        if isinstance(ts, str):
            ts = moment(ts)
        elif isinstance(ts, datetime):
            ts = ts.astimezone(CHINA)
        else:
            continue
        if ts.date().isoformat() != target_day_str:
            continue
        # Exclude 09:30 opening marker from completed 1-minute session bars.
        t_local = ts.time().replace(tzinfo=None)
        if t_local == time(9, 30):
            continue
        if not ((time(9, 30) < t_local <= time(11, 30)) or (time(13, 0) < t_local <= time(15, 0))):
            continue
        o, h, l, c = (_dec(bar.get(k)) for k in ("open", "high", "low", "close"))
        if None in (o, h, l, c) or min(o, h, l, c) <= 0 or not (l <= min(o, c) <= max(o, c) <= h):
            continue
        day_bars.append({"bar_at": ts, "time": t_local, "open": o, "high": h, "low": l, "close": c})

    day_bars.sort(key=lambda b: b["bar_at"])
    p0935 = next((b["close"] for b in day_bars if b["time"] == time(9, 35)), None)
    p1000 = next((b["close"] for b in day_bars if b["time"] == time(10, 0)), None)
    return {
        "bars": day_bars,
        "p0935": p0935,
        "p1000": p1000,
        "min_open": day_bars[0]["open"] if day_bars else None,
        "min_close": day_bars[-1]["close"] if day_bars else None,
        "min_high": max((b["high"] for b in day_bars), default=None),
        "min_low": min((b["low"] for b in day_bars), default=None),
    }


def compute_extremum_order(day_bars, daily_high, daily_low):
    """HIGH_FIRST / LOW_FIRST / SAME_BAR / UNKNOWN when minutes cover the daily extremes."""
    if not day_bars or daily_high is None or daily_low is None:
        return "UNKNOWN"
    m_high = max(b["high"] for b in day_bars)
    m_low = min(b["low"] for b in day_bars)
    if m_high != daily_high or m_low != daily_low:
        return "UNKNOWN"
    first_h = next(b["bar_at"] for b in day_bars if b["high"] == daily_high)
    first_l = next(b["bar_at"] for b in day_bars if b["low"] == daily_low)
    if first_h < first_l:
        return "HIGH_FIRST"
    if first_l < first_h:
        return "LOW_FIRST"
    return "SAME_BAR"


def _daily_json(daily):
    if daily is None:
        return None
    return {
        k: (str(v) if isinstance(v, Decimal) else v)
        for k, v in daily.items()
    }


def _load_stock_daily(conn, symbol, target_day_str, as_of):
    if conn.execute("SELECT to_regclass('supplier_daily_bars')").fetchone()[0] is None:
        return None
    row = conn.execute(
        """SELECT d.open, d.high, d.low, d.close, d.pre_close, d.batch_id, b.collected_at
           FROM supplier_daily_bars d JOIN supplier_batches b ON b.batch_id = d.batch_id
           WHERE d.code = %s AND d.trade_date = %s::date AND b.collected_at<=%s
           ORDER BY b.collected_at DESC LIMIT 1""",
        (symbol, target_day_str, as_of),
    ).fetchone()
    if row is None:
        return None
    return {
        "open": _dec(row[0]), "high": _dec(row[1]), "low": _dec(row[2]),
        "close": _dec(row[3]), "pre_close": _dec(row[4]),
        "batch_id": row[5], "collected_at": row[6].astimezone(CHINA).isoformat(),
    }


def _load_etf_daily(conn, symbol, target_day_str, as_of):
    if conn.execute("SELECT to_regclass('supplier_market_batches')").fetchone()[0] is None:
        return None
    rows = conn.execute(
        """SELECT batch_id, body, collected_at FROM supplier_market_batches
           WHERE provider='tickflow' AND endpoint='etf_statistics_daily' AND scope->>'ts_code'=%s AND collected_at<=%s
           ORDER BY collected_at DESC, batch_id DESC LIMIT 3""",
        (symbol, as_of),
    ).fetchall()
    for batch_id, body, collected_at in rows:
        for row in (_json(body) or {}).get("rows") or ():
            if row.get("code") == symbol and row.get("trade_date") == target_day_str:
                return {
                    "open": _dec(row.get("open_cny")), "high": _dec(row.get("high_cny")),
                    "low": _dec(row.get("low_cny")), "close": _dec(row.get("close_cny")),
                    "pre_close": _dec(row.get("pre_close_cny")),
                    "batch_id": batch_id, "collected_at": collected_at.astimezone(CHINA).isoformat(),
                }
    return None


def _has_corp_action_change(conn, asset_type, symbol, trade_date_str, target_day_str, as_of):
    """Detect adj_factor change between T and T+1; returns True when comparability is unverified."""
    if asset_type == "STOCK":
        if conn.execute("SELECT to_regclass('supplier_lr_features')").fetchone()[0] is None:
            return False
        rows = conn.execute(
            """SELECT f.trade_date, f.body->>'adj_factor'
               FROM supplier_lr_features f JOIN supplier_market_batches b ON b.batch_id=f.batch_id
               WHERE b.collected_at<=%s AND f.api='adj_factor' AND f.code=%s AND f.trade_date IN (%s::date, %s::date)""",
            (as_of, symbol, trade_date_str, target_day_str),
        ).fetchall()
        vals = {r[0].isoformat(): _dec(r[1]) for r in rows}
    else:
        if conn.execute("SELECT to_regclass('supplier_market_batches')").fetchone()[0] is None:
            return False
        row = conn.execute(
            """SELECT body FROM supplier_market_batches
               WHERE provider='tickflow' AND endpoint='etf_statistics_adj' AND scope->>'ts_code'=%s AND collected_at<=%s
               ORDER BY collected_at DESC, batch_id DESC LIMIT 1""",
            (symbol, as_of),
        ).fetchone()
        if not row:
            return False
        vals = {}
        for item in (_json(row[0]) or {}).get("rows") or ():
            if item.get("code") == symbol and item.get("trade_date") in (trade_date_str, target_day_str):
                vals[item["trade_date"]] = _dec(item.get("adj_factor"))
    a, b = vals.get(trade_date_str), vals.get(target_day_str)
    if a is not None and b is not None and a != b:
        return True
    return False


def _load_minute_bars(conn, ns, symbol, target_day_str, as_of):
    rows = conn.execute(
        """SELECT batch_id, payload FROM stk_pen_observations
           WHERE ns = %s AND dataset = 'KLINE_1M' AND symbol = %s AND trade_date = %s::date
           AND available_at<=%s AND source_at<=received_at AND received_at<=available_at
           ORDER BY available_at DESC, batch_id DESC LIMIT 1""",
        (ns, symbol, target_day_str, as_of),
    ).fetchone()
    if not rows:
        return None, []
    batch_id, raw = rows
    payload = _json(raw) or {}
    return batch_id, payload.get("bars") or []


def _is_halted_on_day(conn, ns, symbol, target_day_str, as_of):
    rows = conn.execute(
        """SELECT status_type, status_value FROM stk_pen_status_observations
           WHERE ns = %s AND trade_date = %s::date AND symbol = %s
             AND available_at<=%s AND status_type IN ('SUSPEND', 'INTRADAY_HALT', 'RESUME')
           ORDER BY valid_from DESC, revision DESC LIMIT 5""",
        (ns, target_day_str, symbol, as_of),
    ).fetchall()
    for stype, sval in rows:
        if stype == "RESUME" and sval in ("R", "RESUMED", "TRUE", "1"):
            return False
        if stype in ("SUSPEND", "INTRADAY_HALT") and sval in ("S", "HALTED", "TRUE", "1"):
            return True
    return False


def _open_days_after(calendar_days, start_day_str, as_of_day_str):
    return [d for d in sorted(set(calendar_days)) if start_day_str < d <= as_of_day_str]


def compute_outcome_payload(
    *,
    entry_price,
    roundtrip_bps,
    daily,
    minute_info,
    halted=False,
    corp_action=False,
    missing_calendar=False,
    past_grace=False,
):
    """Pure computation of fixed T+1 outcome fields (spec §7.1, A15, A16)."""
    if missing_calendar:
        return {"status": "WAIT_CALENDAR", "reason": "WAIT_CALENDAR", "point_quality": {}}
    if halted:
        return {"status": "HALTED_T1", "reason": "HALTED_T1", "point_quality": {}}
    if corp_action:
        return {"status": "CORP_ACTION_REVIEW", "reason": "CORP_ACTION_REVIEW", "point_quality": {}}

    pq = {}
    if daily:
        o, h, l, c = daily["open"], daily["high"], daily["low"], daily["close"]
        pq["daily"] = "CONFIRMED"
    elif minute_info["bars"]:
        o, h, l, c = minute_info["min_open"], minute_info["min_high"], minute_info["min_low"], minute_info["min_close"]
        pq["daily"] = "PROVISIONAL"
    else:
        o = h = l = c = None
        pq["daily"] = "MISSING"

    p0935 = minute_info["p0935"]
    p1000 = minute_info["p1000"]
    pq["p0935"] = "OK" if p0935 is not None else "MISSING"
    pq["p1000"] = "OK" if p1000 is not None else "MISSING"

    net_open = net_return(o, entry_price, roundtrip_bps)
    net_0935 = net_return(p0935, entry_price, roundtrip_bps)
    net_1000 = net_return(p1000, entry_price, roundtrip_bps)
    net_close = net_return(c, entry_price, roundtrip_bps)
    mfe = net_return(h, entry_price, roundtrip_bps)
    mae = net_return(l, entry_price, roundtrip_bps)

    order = compute_extremum_order(minute_info["bars"], h, l) if daily else "UNKNOWN"
    if not daily:
        if minute_info["bars"]:
            status, reason = "PROVISIONAL", "WAIT_DAILY"
        elif past_grace:
            status, reason = "FINAL_GAP", "FINAL_GAP"
        else:
            status, reason = "WAIT_DAILY", "WAIT_DAILY"
    elif p0935 is None or p1000 is None:
        status, reason = "PARTIAL", "MINUTE_GAP"
    else:
        status, reason = "CONFIRMED", None

    return {
        "open": o, "p0935": p0935, "p1000": p1000, "close": c, "high": h, "low": l,
        "net_open": net_open, "net_0935": net_0935, "net_1000": net_1000, "net_close": net_close,
        "mfe": mfe, "mae": mae,
        "touch_1pct": (mfe >= Decimal("0.01")) if mfe is not None else None,
        "touch_2pct": (mfe >= Decimal("0.02")) if mfe is not None else None,
        "touch_3pct": (mfe >= Decimal("0.03")) if mfe is not None else None,
        "extremum_order": order,
        "point_quality": pq,
        "status": status,
        "reason": reason,
    }


def backfill_fixed_outcomes(ledger, calendar_days, *, now=None, label_version=LABEL_VERSION, limit=100, enqueue=True):
    """T4: backfill due stk_pen_outcomes (FILLABLE entries) and stk_pen_reference_returns."""
    ns = ledger.ns
    now_dt = (now or datetime.now(CHINA)).astimezone(CHINA)
    today_str = now_dt.date().isoformat()
    outcomes_updated = 0
    refs_updated = 0
    kline_demands = {}

    with ledger._connect() as conn, conn.transaction():
        # 1. FILLABLE entries due for T+1 outcome.
        entries = conn.execute(
            """SELECT e.id, e.run_id, e.symbol, e.asset_type, e.entry_price, e.roundtrip_bps, r.trade_date, r.report_fk
               FROM stk_pen_entries e
               JOIN stk_pen_runs r ON r.ns = e.ns AND r.id = e.run_id
               WHERE e.ns = %s AND e.status = 'FILLABLE'
                 AND NOT EXISTS (
                     SELECT 1 FROM stk_pen_outcomes o
                     WHERE o.ns = e.ns AND o.entry_id = e.id AND o.label_version = %s
                       AND o.status IN ('CONFIRMED', 'FINAL_GAP', 'HALTED_T1', 'CORP_ACTION_REVIEW')
                 )
               ORDER BY r.trade_date ASC, e.id ASC
               LIMIT %s""",
            (ns, label_version, limit),
        ).fetchall()

        for entry_id, run_id, symbol, asset_type, entry_px, bps, t_date, report_fk in entries:
            t_str = t_date.isoformat() if isinstance(t_date, date) else str(t_date)
            target_day = next_open_day(calendar_days, t_str)
            if not target_day:
                continue
            due_at = datetime.combine(date.fromisoformat(target_day), time(15, 30, 0), tzinfo=CHINA)
            if now_dt < due_at:
                continue
            halted = _is_halted_on_day(conn, ns, symbol, target_day, now_dt)
            corp = _has_corp_action_change(conn, asset_type, symbol, t_str, target_day, now_dt)
            daily = _load_stock_daily(conn, symbol, target_day, now_dt) if asset_type == "STOCK" else _load_etf_daily(conn, symbol, target_day, now_dt)
            min_batch, min_bars = _load_minute_bars(conn, ns, symbol, target_day, now_dt)
            if enqueue and not min_bars and not halted and not corp and target_day == today_str:
                kline_demands.setdefault((target_day, report_fk), set()).add(symbol)
            min_info = extract_minute_anchors(min_bars, target_day)
            past_grace = len(_open_days_after(calendar_days, target_day, today_str)) >= FILL_BACKFILL_MAX_OPEN_DAYS

            res = compute_outcome_payload(
                entry_price=entry_px, roundtrip_bps=bps, daily=daily, minute_info=min_info,
                halted=halted, corp_action=corp, past_grace=past_grace,
            )
            daily_ref = _daily_json(daily)
            src_hash = fingerprint([entry_id, target_day, daily_ref, min_batch, halted, corp, res["status"]])
            prev = conn.execute(
                """SELECT revision, source_hash FROM stk_pen_outcomes
                   WHERE ns=%s AND entry_id=%s AND target_day=%s::date AND label_version=%s
                   ORDER BY revision DESC LIMIT 1""",
                (ns, entry_id, target_day, label_version),
            ).fetchone()
            if prev and prev[1] == src_hash:
                continue
            next_rev = 0 if prev is None else prev[0] + 1
            conn.execute(
                """INSERT INTO stk_pen_outcomes (
                       ns, entry_id, run_id, trade_date, target_day, label_version, revision,
                       daily_ref, minute_ref, open, p0935, p1000, close, high, low, point_quality,
                       net_open, net_0935, net_1000, net_close, mfe, mae,
                       touch_1pct, touch_2pct, touch_3pct, extremum_order, status, reason, source_hash, available_at
                   ) VALUES (%s,%s,%s,%s::date,%s::date,%s,%s,%s::jsonb,%s::jsonb,%s,%s,%s,%s,%s,%s,%s::jsonb,
                             %s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                (
                    ns, entry_id, run_id, t_str, target_day, label_version, next_rev,
                    encode(daily_ref) if daily_ref else None,
                    encode({"batch_id": min_batch, "bars": len(min_info["bars"])}) if min_batch else None,
                    res["open"], res["p0935"], res["p1000"], res["close"], res["high"], res["low"],
                    encode(res["point_quality"]), res["net_open"], res["net_0935"], res["net_1000"],
                    res["net_close"], res["mfe"], res["mae"], res["touch_1pct"], res["touch_2pct"],
                    res["touch_3pct"], res["extremum_order"], res["status"], res["reason"], src_hash, now_dt,
                ),
            )
            outcomes_updated += 1

        # 2. Full top-15 + parent ETF reference_returns (gross, un-deducted).
        ref_rows = conn.execute(
            """SELECT rr.id, rr.run_id, rr.trade_date, rr.symbol, rr.asset_type, rr.target_day,
                      rr.frozen_price, rr.frozen_g, rr.bucket, rr.eligible, rr.filter_reasons,
                      rr.revision, rr.source_hash
               FROM stk_pen_reference_returns rr
               WHERE rr.ns = %s AND rr.label_version = %s
                 AND rr.revision = (
                     SELECT max(r2.revision) FROM stk_pen_reference_returns r2
                     WHERE r2.ns = rr.ns AND r2.run_id = rr.run_id AND r2.symbol = rr.symbol
                       AND r2.target_day = rr.target_day AND r2.label_version = rr.label_version
                 )
                 AND rr.status NOT IN ('CONFIRMED', 'FINAL_GAP', 'HALTED_T1', 'CORP_ACTION_REVIEW')
                 AND rr.target_day <= %s::date
                 AND (rr.status <> 'PARTIAL' OR EXISTS (
                     SELECT 1 FROM stk_pen_observations obs
                     WHERE obs.ns=rr.ns AND obs.symbol=rr.symbol AND obs.trade_date=rr.target_day
                       AND obs.dataset='KLINE_1M' AND obs.available_at>rr.available_at
                       AND obs.available_at<=%s AND obs.quality='VALID'
                 ) OR EXISTS (
                     SELECT 1 FROM supplier_batches b JOIN supplier_daily_bars d ON d.batch_id=b.batch_id
                     WHERE d.code=rr.symbol AND d.trade_date=rr.target_day
                       AND b.collected_at>rr.available_at AND b.collected_at<=%s
                 ))
               ORDER BY (rr.status='PARTIAL'), rr.target_day DESC, rr.id ASC
               LIMIT %s""",
            (ns, label_version, today_str, now_dt, now_dt, limit * 2),
        ).fetchall()

        for (rr_id, run_id, t_date, symbol, asset_type, target_date, fpx, fg, bucket,
             elig, freasons, cur_rev, cur_hash) in ref_rows:
            t_str = t_date.isoformat() if isinstance(t_date, date) else str(t_date)
            tgt_str = target_date.isoformat() if isinstance(target_date, date) else str(target_date)
            due_at = datetime.combine(date.fromisoformat(tgt_str), time(15, 30, 0), tzinfo=CHINA)
            if now_dt < due_at:
                continue
            halted = _is_halted_on_day(conn, ns, symbol, tgt_str, now_dt)
            corp = _has_corp_action_change(conn, asset_type, symbol, t_str, tgt_str, now_dt)
            daily = _load_stock_daily(conn, symbol, tgt_str, now_dt) if asset_type == "STOCK" else _load_etf_daily(conn, symbol, tgt_str, now_dt)
            min_batch, min_bars = _load_minute_bars(conn, ns, symbol, tgt_str, now_dt)
            min_info = extract_minute_anchors(min_bars, tgt_str)
            past_grace = len(_open_days_after(calendar_days, tgt_str, today_str)) >= FILL_BACKFILL_MAX_OPEN_DAYS

            if halted:
                st, rsn = "HALTED_T1", "HALTED_T1"
                o = h = l = c = p0935 = p1000 = None
                pq = {}
            elif corp:
                st, rsn = "CORP_ACTION_REVIEW", "CORP_ACTION_REVIEW"
                o = h = l = c = p0935 = p1000 = None
                pq = {}
            elif daily:
                o, h, l, c = daily["open"], daily["high"], daily["low"], daily["close"]
                p0935, p1000 = min_info["p0935"], min_info["p1000"]
                pq = {"daily": "CONFIRMED", "p0935": "OK" if p0935 is not None else "MISSING",
                      "p1000": "OK" if p1000 is not None else "MISSING"}
                st, rsn = ("CONFIRMED", None) if (p0935 is not None and p1000 is not None) else ("PARTIAL", "MINUTE_GAP")
            elif past_grace:
                o = h = l = c = p0935 = p1000 = None
                pq = {"daily": "MISSING"}
                st, rsn = "FINAL_GAP", "FINAL_GAP"
            else:
                continue

            src_hash = fingerprint([run_id, symbol, tgt_str, _daily_json(daily), min_batch, st])
            if src_hash == cur_hash:
                continue
            conn.execute(
                """INSERT INTO stk_pen_reference_returns (
                       ns, run_id, trade_date, symbol, asset_type, target_day, label_version,
                       revision, frozen_price, frozen_g, bucket, eligible, filter_reasons,
                       open, p0935, p1000, close, high, low,
                       ret_open, ret_0935, ret_1000, ret_close, ret_high, ret_low,
                       point_quality, status, reason, source_hash, available_at
                   ) VALUES (%s,%s,%s::date,%s,%s,%s::date,%s,%s,%s,%s,%s,%s,%s::jsonb,
                             %s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb,%s,%s,%s,%s)""",
                (
                    ns, run_id, t_str, symbol, asset_type, tgt_str, label_version,
                    cur_rev + 1, fpx, fg, bucket, elig, encode(_json(freasons) or []),
                    o, p0935, p1000, c, h, l,
                    gross_return(o, fpx), gross_return(p0935, fpx), gross_return(p1000, fpx),
                    gross_return(c, fpx), gross_return(h, fpx), gross_return(l, fpx),
                    encode(pq), st, rsn, src_hash, now_dt,
                ),
            )
            refs_updated += 1

        # Merge missing KLINE_1M demands for the shared collector (zero direct supplier calls here).
        for (tgt_str, report_fk), syms in kline_demands.items():
            win_id = f"KLINE:{tgt_str}"
            not_before = datetime.combine(date.fromisoformat(tgt_str), time(15, 30, 0), tzinfo=CHINA)
            deadline = datetime.combine(date.fromisoformat(tgt_str), time(23, 59, 0), tzinfo=CHINA)
            conn.execute(
                """INSERT INTO stk_pen_demands (
                       ns, report_fk, purpose, window_id, trade_date, symbols, fields,
                       not_before, deadline_at, requested_at, status
                   ) VALUES (%s,%s,'KLINE_T1',%s,%s::date,%s::jsonb,'["KLINE_1M"]'::jsonb,%s,%s,%s,'PENDING')
                   ON CONFLICT (ns, report_fk, purpose, window_id) DO NOTHING""",
                (ns, report_fk, win_id, tgt_str, encode(sorted(syms)), not_before, deadline, now_dt),
            )

    return {"outcomes_updated": outcomes_updated, "reference_returns_updated": refs_updated, "kline_demands": len(kline_demands)}
