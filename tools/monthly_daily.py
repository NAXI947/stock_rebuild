"""ETF daily evidence for the monthly report. No calls to the trading engine."""
from collections import defaultdict
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal, InvalidOperation
from hashlib import sha256
import re


CN = timezone(timedelta(hours=8))
SYMBOL = re.compile(r"[0-9]{6}\.(SH|SZ)\Z")
MAX_REQUESTS = 24
CLOSE = time(15)
AFTER_CLOSE = time(15, 35)


def init(db):
    for statement in (
        """CREATE TABLE IF NOT EXISTS md_calendar(
           exchange TEXT NOT NULL, day TEXT NOT NULL, is_open INTEGER NOT NULL,
           PRIMARY KEY(exchange,day))""",
        """CREATE TABLE IF NOT EXISTS md_bars(
           etf TEXT NOT NULL, day TEXT NOT NULL, source TEXT NOT NULL, ref TEXT NOT NULL,
           available_at TEXT NOT NULL, open TEXT, high TEXT, low TEXT, close TEXT NOT NULL,
           amount TEXT, PRIMARY KEY(etf,day,source,ref))""",
        """CREATE TABLE IF NOT EXISTS md_requests(
           request_day TEXT NOT NULL, etf TEXT NOT NULL, first_day TEXT NOT NULL,
           last_day TEXT NOT NULL, status TEXT NOT NULL, rows_saved INTEGER NOT NULL DEFAULT 0,
           PRIMARY KEY(request_day,etf))""",
        """CREATE TABLE IF NOT EXISTS md_late_requests(
           request_day TEXT NOT NULL, etf TEXT NOT NULL, first_day TEXT NOT NULL,
           last_day TEXT NOT NULL, status TEXT NOT NULL, rows_saved INTEGER NOT NULL DEFAULT 0,
           PRIMARY KEY(request_day,etf))""",
        """CREATE TABLE IF NOT EXISTS md_turnover_targets(
           ns TEXT NOT NULL,etf TEXT NOT NULL,trigger_day TEXT NOT NULL,ready INTEGER DEFAULT 0,
           PRIMARY KEY(ns,etf,trigger_day))""",
        """CREATE TABLE IF NOT EXISTS md_collected(ns TEXT PRIMARY KEY, last_day TEXT NOT NULL)""",
    ):
        db.execute(statement)
    if "first_was_late" not in {r[1] for r in db.execute("PRAGMA table_info(md_requests)")}:
        db.execute("ALTER TABLE md_requests ADD COLUMN first_was_late INTEGER NOT NULL DEFAULT 0")


def request_turnover(db, ns, etf, day):
    """Register the preceding five sessions for a confirmed major-sector PAUSED leader."""
    _exchange(etf)
    db.execute("INSERT OR IGNORE INTO md_turnover_targets(ns,etf,trigger_day) VALUES(?,?,?)",
               (ns, etf, _day(day).isoformat()))


def _day(value):
    return date.fromisoformat(str(value))


def _time(value):
    obj = value if isinstance(value, datetime) else datetime.fromisoformat(value)
    if obj.tzinfo is None:
        raise ValueError("timezone required")
    return obj.astimezone(CN)


def _number(value):
    try:
        n = Decimal(str(value))
        return n if n.is_finite() else None
    except (TypeError, ValueError, InvalidOperation):
        return None


def _exchange(etf):
    if not SYMBOL.fullmatch(etf):
        raise ValueError("invalid ETF code")
    return "SSE" if etf.endswith(".SH") else "SZSE"


def _window(db, etf, day, size):
    """Walk civil dates, detecting an absent calendar record, including holidays."""
    expected, missing = [], []
    cursor = day
    for record_day, opened in db.execute(
        "SELECT day,is_open FROM md_calendar WHERE exchange=? AND day<? ORDER BY day DESC LIMIT ?",
        (_exchange(etf), day.isoformat(), size * 4 + 30),
    ):
        previous = cursor - timedelta(days=1)
        if record_day != previous.isoformat():
            missing.append(previous.isoformat())
            break
        cursor = previous
        if opened:
            expected.append(record_day)
            if len(expected) == size:
                break
    if len(expected) < size and not missing:
        missing.append((cursor - timedelta(days=1)).isoformat())
    return expected[::-1], missing


def _put(db, etf, day, name, ref, observed, row):
    values = {k: _number(row.get(k)) for k in ("open", "high", "low", "close", "amount")}
    close = values["close"]
    if close is None or close <= 0:
        return False
    if name != "NEXT_SESSION_PRE_CLOSE":
        opening, high, low, amount = (values[k] for k in ("open", "high", "low", "amount"))
        if high is not None and high < max(close, opening or close):
            return False
        if low is not None and (low <= 0 or low > min(close, opening or close)):
            return False
        if opening is not None and opening <= 0 or amount is not None and amount < 0:
            return False
    if _time(observed) < datetime.combine(day, CLOSE, CN):
        return False
    db.execute("""INSERT OR IGNORE INTO md_bars
        (etf,day,source,ref,available_at,open,high,low,close,amount)
        VALUES(?,?,?,?,?,?,?,?,?,?)""",
        (etf, day.isoformat(), name, ref, _time(observed).isoformat(timespec="microseconds"),
         *(str(n) if n is not None else None for n in values.values())))
    return True


def _bar(db, etf, day, at=None):
    rows = db.execute("""SELECT open,high,low,close,amount,source,ref,available_at FROM md_bars
        WHERE etf=? AND day=? ORDER BY (source='NEXT_SESSION_PRE_CLOSE'), available_at DESC,ref DESC""",
        (etf, day)).fetchall()
    if not rows:
        return None
    # Prefer evidence that already existed at the event; if it arrived later,
    # label the reconstruction and do not confuse receipt time with bar date.
    official = [r for r in rows if r[5] != "NEXT_SESSION_PRE_CLOSE"]
    # The next-session reference can change at an ex-date. Once an official
    # close is available, discard a contradictory reference for that session.
    eligible = [r for r in rows if (at is None or _time(r[7]) <= at)
                and (not official or r[5] != "NEXT_SESSION_PRE_CLOSE"
                     or Decimal(r[3]) == Decimal(official[0][3]))]
    row = (eligible or rows)[0]
    return dict(zip(("open", "high", "low", "close", "amount", "source", "ref", "available_at"),
                    row), reconstructed=at is not None and not eligible)


def daily_bar(db, etf, day):
    return _bar(db, etf, _day(day).isoformat())


def metrics(db, etf, at, price, *, period=20):
    """Unadjusted intraday MA and slope versus previous session's completed MA."""
    stamp, price = _time(at), _number(price)
    if period not in (5, 20):
        raise ValueError("supported periods are 5 and 20")
    days, gaps = _window(db, etf, stamp.date(), period)
    session = db.execute("SELECT is_open FROM md_calendar WHERE exchange=? AND day=?",
                         (_exchange(etf), stamp.date().isoformat())).fetchone()
    bars = {day: _bar(db, etf, day, stamp) for day in days}
    missing = [day for day in days if not bars[day]]
    result = dict(status="MISSING", ma=None, previous_ma=None, slope=None, above=None,
                  slope_up=None, slope_nonnegative=None, missing_days=sorted(set(missing + gaps)),
                  reconstructed=any(x and x["reconstructed"] for x in bars.values()),
                  price_basis="UNADJUSTED", pre_close_days=[day for day, item in bars.items()
                      if item and item["source"] == "NEXT_SESSION_PRE_CLOSE"])
    if not session or not session[0] or price is None or price <= 0 or missing or gaps:
        return result
    # The same pure gate as the v221 RANGE_ROTATION entry filter (modules/.../daily_trend.py).
    from modules.strategy_hermes.stage2.daily_trend import daily_trend
    trend = daily_trend([bars[day]["close"] for day in days], price, period=period)
    if trend["status"] != "READY":
        return result
    current, prior = Decimal(trend["ma20_now"]), Decimal(trend["ma20_prev"])
    slope = current - prior
    return dict(result, status="READY", ma=str(current), previous_ma=str(prior), slope=str(slope),
                above=trend["above"], slope_up=slope > 0, slope_nonnegative=trend["slope_nonnegative"])


def tushare_source(path="/app/automation/etf-statistics.json"):
    """Use the installed provider configuration, parser and shared Redis transport limits."""
    from modules.strategy_hermes.stage2.tushare_bootstrap import Tushare

    def fetch(etf, first, last):
        return Tushare(path).fetch("fund_daily", dict(ts_code=etf, start_date=first.strftime("%Y%m%d"),
                                                       end_date=last.strftime("%Y%m%d")))
    return fetch


def _ranges(state, today, cutoff):
    events = defaultdict(list)
    for row in state.get("fills", []):
        if row.get("at") and (day := _time(row["at"]).date()) >= cutoff:
            events[row["etf"]].append(day)
    for etf, pos in state.get("positions", {}).items():
        events[etf].append(today)
        if pos.get("day"):
            events[etf].append(max(cutoff, _day(pos["day"])))
    for row in state.get("orders", []):
        if row.get("state") == "PENDING" and row.get("at"):
            events[row["etf"]].extend((_time(row["at"]).date(), today))
    return {c: (min(ds), min(today, max(ds))) for c, ds in events.items()
            if SYMBOL.fullmatch(c) and min(ds) <= today}


def _store_raw(db, code, days, rows, source, ref, observed):
    saved = set()
    for row in rows:
        if row.get("ts_code") != code or not row.get("trade_date"):
            continue
        day = _day(row["trade_date"])
        if day.isoformat() not in days:
            continue
        amount = _number(row.get("amount"))
        normalized = {k: row.get(k) for k in ("open", "high", "low", "close")}
        normalized["amount"] = amount * 1000 if amount is not None else None
        if _put(db, code, day, source, ref, observed, normalized):
            saved.add(day)
    return len(saved)


def _stored(pg, db, targets, now):
    codes = sorted(targets)
    first = min(min(ds) for ds in targets.values())
    earliest = datetime.combine(_day(first), time.min, CN)
    for code, endpoint, body, observed, ref in pg.execute("""
        SELECT coalesce(scope->>'ts_code',scope->'symbols'->>0), endpoint,body,collected_at,batch_id
        FROM supplier_market_batches WHERE provider IN ('tushare','tickflow')
        AND endpoint IN ('etf_statistics_daily','fund_daily')
        AND coalesce(scope->>'ts_code',scope->'symbols'->>0)=ANY(%s) AND collected_at BETWEEN %s AND %s
        ORDER BY collected_at""", (codes, earliest, now)):
        days = targets[code]
        # Daily history is TickFlow since 2026-12-15; the retired Tushare batches cover earlier sessions.
        name = "TICKFLOW_DAILY" if str(body.get("source_api", "")).startswith("tickflow:") else "TUSHARE_FUND_DAILY"
        if body.get("raw"):
            _store_raw(db, code, days, body["raw"], name, ref, observed)
        else:
            for row in body.get("rows", body.get("bars", [])):
                if row.get("code", row.get("etf")) != code or row.get("trade_date") not in days:
                    continue
                _put(db, code, _day(row["trade_date"]), name, ref, observed,
                     {k: row.get(k + "_cny") for k in ("open", "high", "low", "close", "amount")})

    for code, day, low, high, available in pg.execute("""
        SELECT q.code,(q.observed_at AT TIME ZONE 'Asia/Shanghai')::date,
               min(q.pre_close_cny),max(q.pre_close_cny),min(greatest(b.collected_at,q.observed_at))
        FROM supplier_etf_quote_observations q JOIN supplier_market_batches b USING(batch_id)
        WHERE q.code=ANY(%s) AND q.provider='tickflow' AND q.observed_at>=%s AND q.observed_at<=%s
          AND b.collected_at<=%s AND q.pre_close_cny>0
          AND (b.collected_at AT TIME ZONE 'Asia/Shanghai')::date=(q.observed_at AT TIME ZONE 'Asia/Shanghai')::date
        GROUP BY 1,2""", (codes, earliest, now, now)):
        current = db.execute("SELECT is_open FROM md_calendar WHERE exchange=? AND day=?",
                             (_exchange(code), day.isoformat())).fetchone()
        prior, gaps = _window(db, code, day, 1)
        if not current or not current[0] or gaps or prior[0] not in targets[code]:
            continue
        if low != high:
            db.execute("DELETE FROM md_bars WHERE etf=? AND day=? AND source='NEXT_SESSION_PRE_CLOSE'",
                       (code, prior[0]))
            continue
        _put(db, code, _day(prior[0]), "NEXT_SESSION_PRE_CLOSE", day.isoformat(),
             available, {"close": low})


def collect(pg, db, ns, now, source=None):
    """Run under one collector lock; after-close backfill is limited to missing fund bars.

    The durable attempt reservation commits before transport. The collector should call this
    after it has committed unrelated work. Failures stay visible and can retry next day.
    """
    now = _time(now)
    today = now.date()
    init(db)
    state = pg.execute("SELECT body FROM v22_accounts WHERE ns=%s", (ns,)).fetchone()
    previous_month = (today.replace(day=1) - timedelta(days=1)).replace(day=1)
    last_run = db.execute("SELECT last_day FROM md_collected WHERE ns=?", (ns,)).fetchone()
    # On normal operation retain a bounded rolling scan. Catch up the actual
    # outage interval on restart. Older archived evidence remains queryable.
    cutoff = min(previous_month, _day(last_run[0])) if last_run else date.min
    ranges = _ranges(state[0], today, cutoff) if state else {}
    sector_targets = [(c, _day(d)) for c,d in db.execute("""SELECT etf,trigger_day
        FROM md_turnover_targets WHERE ns=? AND ready=0 AND trigger_day BETWEEN ? AND ?
        ORDER BY trigger_day,etf""", (ns, cutoff.isoformat(), today.isoformat()))]
    summary = dict(account_found=bool(state), etfs=len(ranges), requested=0, missing=0, missing_close=0, failed=0,
                   sector_windows=len(sector_targets), calendar_gaps=[], missing_by_etf={}, provider_errors={})
    if not ranges and not sector_targets:
        return summary
    lower = min([x[0] for x in ranges.values()] + [d for _,d in sector_targets]) - timedelta(days=110)
    calendars = pg.execute("""SELECT exchange,cal_date,is_open FROM supplier_trade_calendar
        WHERE exchange IN ('SSE','SZSE') AND cal_date BETWEEN %s AND %s ORDER BY exchange,cal_date""",
        (lower, today)).fetchall()
    db.executemany("""INSERT INTO md_calendar VALUES(?,?,?) ON CONFLICT(exchange,day)
        DO UPDATE SET is_open=excluded.is_open WHERE is_open<>excluded.is_open""",
        [(ex, d.isoformat(), int(opened)) for ex, d, opened in calendars])
    targets = {}
    for code, (start, stop) in ranges.items():
        past, gaps = _window(db, code, start, 20)
        if gaps:
            summary["calendar_gaps"].append(code)
        first = past[0] if past else start.isoformat()
        last = min(stop, today - timedelta(days=1)) if now.time() < AFTER_CLOSE else stop
        flags = db.execute("SELECT day,is_open FROM md_calendar WHERE exchange=? AND day BETWEEN ? AND ?",
                           (_exchange(code), first, last.isoformat())).fetchall()
        if len(flags) != max(0, (last - _day(first)).days + 1) and code not in summary["calendar_gaps"]:
            summary["calendar_gaps"].append(code)
        days = {d for d, opened in flags if opened}
        if days:
            targets[code] = days
    needed_windows = {}
    for code, trigger in sector_targets:
        sessions, incomplete = _window(db, code, trigger, 5)
        if incomplete:
            if code not in summary["calendar_gaps"]:
                summary["calendar_gaps"].append(code)
            continue
        needed_windows[code,trigger] = set(sessions)
        targets.setdefault(code, set()).update(sessions)
    if not targets:
        return summary
    _stored(pg, db, targets, now)
    # A close-only fallback supports an MA; still obtain full OHLC and amount for the monthly archive.
    def missing(code):
        full = {row[0] for row in db.execute("""SELECT DISTINCT day FROM md_bars WHERE etf=? AND day BETWEEN ? AND ?
            AND source<>'NEXT_SESSION_PRE_CLOSE' AND open IS NOT NULL AND high IS NOT NULL
            AND low IS NOT NULL AND amount IS NOT NULL""", (code, min(targets[code]), max(targets[code])))}
        return sorted(targets[code] - full)

    if source and now.time() >= AFTER_CLOSE:
        used = pg.execute("""SELECT count(*) FROM collection_requests
            WHERE source='tushare:etf_statistics_daily' AND started_at>=%s AND started_at<%s""",
            (datetime.combine(today, time.min, CN), datetime.combine(today + timedelta(days=1), time.min, CN))).fetchone()[0]
        attempted = db.execute("""SELECT (SELECT count(*) FROM md_requests WHERE request_day=?) +
            (SELECT count(*) FROM md_late_requests WHERE request_day=?)""",
                               (today.isoformat(), today.isoformat())).fetchone()[0]
        late = now.time() >= time(18)
        for code in sorted(targets, key=lambda c: (c not in ranges,
                              -ranges.get(c, (today, today))[1].toordinal(), c)):
            gaps = missing(code)
            if used + attempted >= MAX_REQUESTS:
                break
            if not gaps:
                continue
            first = _day(gaps[0])
            last = _day(max(d for d in gaps if _day(d) <= first + timedelta(days=89)))
            original = db.execute("SELECT first_was_late FROM md_requests WHERE request_day=? AND etf=?",
                                  (today.isoformat(), code)).fetchone()
            values = (today.isoformat(), code, first.isoformat(), last.isoformat(), "STARTED")
            if original:
                if original[0] or not late:
                    continue
                table = "md_late_requests"
                inserted = db.execute("INSERT OR IGNORE INTO md_late_requests VALUES(?,?,?,?,?,0)", values).rowcount
            else:
                table = "md_requests"
                inserted = db.execute("INSERT OR IGNORE INTO md_requests VALUES(?,?,?,?,?,0,?)",
                                      (*values, int(late))).rowcount
            if not inserted:
                continue
            db.commit()
            attempted += 1
            summary["requested"] += 1
            try:
                raw = source(code, first, last)
                observed = datetime.now(CN)
                scope = {d for d in gaps if first <= _day(d) <= last}
                ref = sha256(repr((code,first,last,raw)).encode()).hexdigest()
                saved = _store_raw(db, code, scope, raw, "TUSHARE_FUND_DAILY", ref, observed)
                status = "SAVED" if saved == len(scope) else "PARTIAL"
            except Exception as err:
                failure = getattr(err, "kind", None) or type(err).__name__
                failure = failure if re.fullmatch(r"[A-Za-z0-9_]{1,64}", str(failure)) else type(err).__name__
                saved, status = 0, "FAILED_" + failure
                summary["failed"] += 1
                summary["provider_errors"][code] = status
            db.execute(f"UPDATE {table} SET status=?,rows_saved=? WHERE request_day=? AND etf=?",
                       (status, saved, today.isoformat(), code))
            db.commit()
    for code in targets:
        gaps = missing(code)
        for (etf, trigger), sessions in needed_windows.items():
            if etf == code and not sessions.intersection(gaps):
                db.execute("UPDATE md_turnover_targets SET ready=1 WHERE ns=? AND etf=? AND trigger_day=?",
                           (ns, etf, trigger.isoformat()))
        summary["missing"] += len(gaps)
        summary["missing_close"] += sum(_bar(db, code, day) is None for day in gaps)
        if gaps:
            summary["missing_by_etf"][code] = gaps
    db.execute("INSERT INTO md_collected VALUES(?,?) ON CONFLICT(ns) DO UPDATE SET last_day=max(last_day,excluded.last_day)",
               (ns, today.isoformat()))
    return summary
