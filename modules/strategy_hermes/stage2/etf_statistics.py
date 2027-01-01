"""Bounded ETF history intake and point-in-time recommendation statistics.

Daily history comes from TickFlow (``/v1/klines/batch`` unadjusted daily bars and
``/v1/klines/ex-factors``): two requests cover up to 200 products. Every product still gets its own
stored daily and adjustment batch, so readers stay per product and point in time. Batches of the
retired Tushare intake (``etf-history-v1``) remain stored and are never read.
"""
from copy import deepcopy
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP, localcontext
from pathlib import Path
from threading import Lock
from time import sleep
from urllib.parse import urlencode


from ..ledger import encode, fingerprint
from ..simulator import CHINA, CODE, PRECISION, decimal, moment
from .bulk_collect import RequestLog
from .http_json import get_json
from .inputs import document, mapping_file
from .market_bootstrap import ProbeError, tickflow_config
from .penetration import product_entry_reason, research_products
from .provider_errors import ProviderFailure, error_diagnostic

VERSION = "etf-history-v2"
PROVIDER = "tickflow"
KLINES_URL = "https://api.tickflow.org/v1/klines/batch"
FACTORS_URL = "https://api.tickflow.org/v1/klines/ex-factors"
RAW_KLINES = "etf_statistics_klines"
# TickFlow accepts 200 symbols per daily K-line or ex-factor request (60 requests a minute each).
MAX_PRODUCTS = 200
# Logical requests per endpoint and attempt: 12 batches cover 2,400 products.
MAX_BATCHES = 12
PACE_SECONDS = 1.1
FETCH_DAYS = 25
ATR_LAG_DAYS = 3
DAILY = "etf_statistics_daily"
ADJUSTMENT = "etf_statistics_adj"
START = time(15, 35)
OBSERVED_SESSIONS = 5
OBSERVED_FROM = time(14)
TICK = Decimal("0.001")
# A batch older than this cannot hold a session of the 25-session window; bounds the history scans.
HISTORY_LOOKBACK = timedelta(days=60)
EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
# Stored for a product: complete window, shorter than the window, or nothing from the provider.
STORED_STATES = ("READY", "STORED", "EMPTY")


def maintenance_attempt(calendar, now):
    """Two bounded daytime windows, sharing the maintenance task policy."""
    from ..maintenance_policy import maintenance_attempt as attempt
    now = now.astimezone(CHINA)
    return attempt(now) if now.date().isoformat() in calendar else None


def _stored_window(ledger, codes, days, at):
    """Read exact date coverage, not merely the newest batch's row count."""
    expected = {day.isoformat() for day in days}
    completed = {code: {} for code in codes}
    if not codes or not expected:
        return completed
    with ledger._connect() as conn, conn.transaction():
        conn.execute("SET TRANSACTION READ ONLY")
        rows = conn.execute("""SELECT endpoint,scope->>'ts_code',body,collected_at,batch_id
            FROM (SELECT endpoint,scope,body,collected_at,batch_id,
                row_number() OVER (PARTITION BY endpoint,scope->>'ts_code'
                    ORDER BY collected_at DESC,batch_id DESC) AS recent
                FROM supplier_market_batches WHERE provider=%s
                AND endpoint=ANY(%s) AND scope->>'ts_code'=ANY(%s) AND collected_at<=%s AND collected_at>=%s
            ) AS history WHERE recent<=3 ORDER BY collected_at,batch_id""",
            (PROVIDER, [DAILY, ADJUSTMENT], list(codes), at, at - HISTORY_LOOKBACK)).fetchall()
    coverage = {}
    batches = {}
    for endpoint, code, body, available, batch in rows:
        key = (code, endpoint)
        values = document(body)["rows"]
        valid = {row.get("trade_date") for row in values
                 if row.get("code") == code and row.get("trade_date") in expected
                 and datetime.combine(date.fromisoformat(row["trade_date"]), time(15), CHINA) <= available}
        coverage.setdefault(key, set()).update(valid)
        batches[key] = batch
    for (code, endpoint), dates in coverage.items():
        if dates == expected:
            completed[code][endpoint] = dict(status="ALREADY_STORED", batch=batches[(code, endpoint)],
                                             rows=len(expected), complete=True)
    return completed


def _window_complete(daily, factors, codes, days):
    """The same exact-coverage rule as ``_stored_window``, on rows ``stored_rows`` has already read."""
    expected = {day.isoformat() for day in days}
    completed = {code: {} for code in codes}
    if not expected:
        return completed
    closes = {day: datetime.combine(date.fromisoformat(day), time(15), CHINA) for day in expected}
    stamps = {}                                     # one batch stamps all of its rows alike

    def available(row):
        stamp = row["available_at"]
        return stamps[stamp] if stamp in stamps else stamps.setdefault(stamp, moment(stamp))

    for endpoint, source in ((DAILY, daily), (ADJUSTMENT, factors)):
        for code in codes:
            valid = {row["trade_date"] for row in source.get(code, ())
                     if row.get("code") == code and row.get("trade_date") in expected
                     and closes[row["trade_date"]] <= available(row)}
            if valid == expected:
                completed[code][endpoint] = dict(status="ALREADY_STORED", rows=len(expected), complete=True)
    return completed


def entry_ready(mapping, now):
    """Products the published mapping currently admits for new entries (the opening whitelist)."""
    return {code for code, product in mapping.get("products", {}).items() if product_entry_reason(product, now) is None}


def account_products(ledger):
    """Held products and products with a pending buy or a queued candidate."""
    held, pending = set(), set()
    with ledger._connect() as conn, conn.transaction():
        conn.execute("SET TRANSACTION READ ONLY")
        if getattr(ledger, "origin", None) == "LIVE" and ledger.settings.evaluation_rule == "hermes_signal_cycle_v2_2":
            if conn.execute("SELECT to_regclass('v22_accounts')").fetchone()[0]:
                rows = conn.execute("""SELECT jsonb_object_keys(body->'positions'), true
                    FROM v22_accounts WHERE ns=%s
                    UNION ALL SELECT o->>'etf', false FROM v22_accounts,
                    LATERAL jsonb_array_elements(body->'orders') o
                    WHERE ns=%s AND o->>'state'='PENDING' AND o->>'action'='BUY'
                    UNION ALL SELECT c->>'etf', false FROM v22_accounts,
                    LATERAL jsonb_array_elements(body->'queue') c WHERE ns=%s""", (ledger.ns,)*3).fetchall()
                for code, is_held in rows:
                    (held if is_held else pending).add(code)
        else:
            held = {row[0] for row in conn.execute(
                "SELECT etf FROM cycles WHERE ns=%s AND status=ANY(%s)",
                (ledger.ns, ["OPEN", "WAIT_BUY", "WAIT_EXIT"])).fetchall()}
    return held, pending


def select_targets(ledger, mapping, calendar, now, *, limit=None, stored=None):
    """Every research product whose stored window is incomplete: positions, pending buys, then code order.

    A batch request covers 200 products, so one run reaches the whole catalogue and no product waits
    behind another; the order only decides which batch a product travels in. ``stored`` passes the
    ``stored_rows`` result of the same products and time, so a caller that has read them does not read again.
    """
    if limit is not None and (type(limit) is not int or limit < 1):
        raise ValueError("invalid ETF statistics batch limit")
    eligible = sorted(research_products(mapping, now))
    days = history_window(calendar, now, include_closed_today=True, size=FETCH_DAYS)
    if not eligible or not days:
        return []
    complete = (_stored_window(ledger, eligible, days, now) if stored is None
                else _window_complete(*stored, eligible, days))
    eligible = [code for code in eligible if len(complete[code]) < 2]
    if not eligible:
        return []
    held, pending = account_products(ledger)
    ordered = sorted(eligible, key=lambda code: (code not in held, code not in pending, code))
    return ordered if limit is None else ordered[:limit]


def history_window(calendar, at, *, include_closed_today=False, size=20):
    """Only explicitly supplied trading sessions; no weekday reconstruction."""
    at = at.astimezone(CHINA)
    days = sorted(set(date.fromisoformat(d) if isinstance(d, str) else d for d in calendar))
    last = at.date()
    return [day for day in days if day < last or
            (include_closed_today and day == last and at.time() >= START)][-size:]


def _session(value):
    """TickFlow stamps a daily bar or an ex-date with the Beijing midnight of its session."""
    if type(value) is not int or value <= 0:
        raise ProbeError("invalid TickFlow session timestamp", kind="INVALID_TIMESTAMP")
    stamp = (EPOCH + timedelta(milliseconds=value)).astimezone(CHINA)
    if stamp.time() != time(0):
        raise ProbeError("TickFlow daily timestamp is not a session date", kind="INVALID_TIMESTAMP")
    return stamp.date()


def normalize_factors(entries, symbol):
    """Ex-right events of one product as ``{session: factor}``; a repeated date is rejected."""
    result = {}
    for entry in entries or ():
        try:
            day, factor = _session(entry["timestamp"]), decimal(entry["ex_factor"])
        except (ValueError, TypeError, ArithmeticError, KeyError):
            raise ProbeError("invalid ETF ex-factor", kind="FIELD_MISMATCH") from None
        if day in result or factor <= 0:
            raise ProbeError("ETF ex-factor identity/date mismatch", kind="FIELD_MISMATCH")
        result[day] = factor
    return result


def normalize_klines(series, symbol, days, factors):
    """Unadjusted daily rows of the completed ``days`` for one product.

    ``pre_close_cny`` is the previous bar's close divided by the session's ex-factor, rounded to the
    0.001 yuan tick: the exchange reference price on an ex-date, the plain previous close otherwise.
    A bar without a predecessor in the response (the listing day) has no previous close and is not
    stored. Bars outside ``days``, including the unfinished session, are ignored.
    """
    fields = ("timestamp", "open", "high", "low", "close", "volume", "amount")
    if not isinstance(series, dict) or any(not isinstance(series.get(key), list) for key in fields):
        raise ProbeError("TickFlow daily bars missing or misaligned", kind="FIELD_MISMATCH")
    columns = [series[key] for key in fields]
    if len({len(column) for column in columns}) != 1:
        raise ProbeError("TickFlow daily bars missing or misaligned", kind="FIELD_MISMATCH")
    allowed = set(days)
    result, previous, last = {}, None, None
    for stamp, opening, high, low, close, volume, amount in zip(*columns):
        try:
            day = _session(stamp)
            values = dict(open=decimal(opening), high=decimal(high), low=decimal(low), close=decimal(close),
                          volume=decimal(volume), amount=decimal(amount))
        except (ValueError, TypeError, ArithmeticError):
            raise ProbeError("invalid ETF statistics daily value", kind="FIELD_MISMATCH") from None
        if last is not None and day <= last:
            raise ProbeError("ETF statistics daily identity/date mismatch", kind="DATE_MISMATCH")
        last = day
        if (min(values[k] for k in ("open", "high", "low", "close")) <= 0
                or values["low"] > min(values["open"], values["close"])
                or values["high"] < max(values["open"], values["close"])
                or values["volume"] < 0 or values["amount"] < 0):
            raise ProbeError("ETF statistics daily price/amount mismatch", kind="FIELD_MISMATCH")
        if day in allowed and previous is not None:
            with localcontext(PRECISION):
                base = (previous / factors.get(day, Decimal(1))).quantize(TICK, rounding=ROUND_HALF_UP)
            if base <= 0:
                raise ProbeError("ETF statistics daily price/amount mismatch", kind="FIELD_MISMATCH")
            result[day] = dict(code=symbol, trade_date=day.isoformat(),
                               open_cny=str(values["open"]), close_cny=str(values["close"]),
                               pre_close_cny=str(base), high_cny=str(values["high"]), low_cny=str(values["low"]),
                               volume_units=str(values["volume"] * 100), amount_cny=str(values["amount"]))
        previous = values["close"]
    return [result[day] for day in sorted(result)]


def adjustment_rows(symbol, days, factors, upcoming=None):
    """Cumulative ex-factor of each completed session, plus the upcoming session when it is known.

    Readers only compare the factor between sessions: an unchanged value means no ex-right event
    between them. The upcoming session's row lets a round see an ex-right dated today.
    """
    sessions = list(days) + ([upcoming] if upcoming and (not days or upcoming > days[-1]) else [])
    rows, factor = [], Decimal(1)
    events = sorted(factors.items())
    for day in sessions:
        with localcontext(PRECISION):
            while events and events[0][0] <= day:
                factor *= events.pop(0)[1]
            value = factor.quantize(Decimal("0.0000000001"))
        rows.append(dict(code=symbol, trade_date=day.isoformat(), adj_factor=format(value.normalize(), "f")))
    return rows


def derive(symbol, daily, factors, calendar, at):
    """Each normalized row retains its original collected_at and batch reference."""
    expected = history_window(calendar, at)
    expected_s = [day.isoformat() for day in expected]
    eligible = {}
    adjustment = {}
    for rows, target in ((daily, eligible), (factors, adjustment)):
        for row in rows:
            if (row.get("code") != symbol or row.get("trade_date") not in expected_s
                    or moment(row["available_at"]) > at):
                continue
            when = date.fromisoformat(row["trade_date"])
            if moment(row["available_at"]) < datetime.combine(when, time(15), CHINA):
                continue
            previous = target.get(row["trade_date"])
            if previous is None or moment(previous["available_at"]) < moment(row["available_at"]):
                target[row["trade_date"]] = row
    covered = [day for day in expected_s if day in eligible]
    result = dict(history_version=VERSION, history_as_of=expected_s[-1] if expected_s else None,
                  history_days=len(covered), complete20=len(expected_s) == 20 and len(covered) == 20,
                  adv20=None, adv5=None, ma5_raw_prev5=None, ma5_basis_status="UNVERIFIED",
                  prior_close_cny=None, adjustment_factor_latest=None, history_available_at=None,
                  history_batches=[])
    used = [eligible[day] for day in covered]
    if used:
        result["history_available_at"] = max((row["available_at"] for row in used), key=moment)
        result["history_batches"] = sorted({row["batch"] for row in used})
    with localcontext(PRECISION):
        if result["complete20"]:
            result["adv20"] = str(sum(decimal(eligible[day]["amount_cny"]) for day in expected_s) / 20)
        last5 = expected_s[-5:]
        if len(last5) == 5 and all(day in eligible for day in last5):
            result["adv5"] = str(sum(decimal(eligible[day]["amount_cny"]) for day in last5) / 5)
            result["ma5_raw_prev5"] = str(sum(decimal(eligible[day]["close_cny"]) for day in last5) / 5)
            result["prior_close_cny"] = eligible[last5[-1]]["close_cny"]
            if all(day in adjustment for day in last5):
                fact = [decimal(adjustment[day]["adj_factor"]) for day in last5]
                result["adjustment_factor_latest"] = str(fact[-1])
                result["ma5_basis_status"] = "VERIFIED" if len(set(fact)) == 1 else "CORP_ACTION_WINDOW"
                used += [adjustment[day] for day in last5]
                result["history_available_at"] = max((row["available_at"] for row in used), key=moment)
                result["history_batches"] = sorted({row["batch"] for row in used})
    return result


def atr_evidence(symbol, daily, calendar, at, *, known_at=None):
    """Select a completed business window independently of when its bars became available."""
    at = at.astimezone(CHINA)
    known_at = known_at or at
    days = sorted({d if isinstance(d, str) else d.isoformat() for d in calendar})
    days = [day for day in days if day < at.date().isoformat()]
    rows = {}
    recent = set(days[-(20 + ATR_LAG_DAYS - 1):])
    for row in daily:
        day = row.get("trade_date")
        if row.get("code") != symbol or day not in recent:
            continue
        try:
            available = moment(row["available_at"])
            high, low, base = (decimal(row[k]) for k in ("high_cny", "low_cny", "pre_close_cny"))
        except (ValueError, TypeError, ArithmeticError, KeyError):
            continue
        if (not datetime.combine(date.fromisoformat(day), time(15), CHINA) <= available <= known_at
                or min(low, base) <= 0 or high < low):
            continue
        if day not in rows or moment(rows[day]["available_at"]) < moment(row["available_at"]):
            rows[day] = row
    coverage = 0
    for lag in range(ATR_LAG_DAYS):
        end = len(days) - lag
        window = days[max(0, end - 20):end] if end > 0 else []
        coverage = max(coverage, sum(day in rows for day in window))
        if len(window) == 20 and all(day in rows for day in window):
            with localcontext(PRECISION):
                total = 0
                for day in window:
                    high, low, base = (decimal(rows[day][key]) for key in ("high_cny", "low_cny", "pre_close_cny"))
                    total += max(high - low, abs(high - base), abs(low - base)) / base
                # Six places keep the frozen value inside the ledger's exact-decimal range.
                return dict(atr20=str((total / 20).quantize(Decimal("0.000001"))), atr_as_of=window[-1],
                            atr_coverage_days=20, atr_lag_sessions=lag, atr_window=window,
                            atr_batches=sorted({rows[d]["batch"] for d in window if rows[d].get("batch")}),
                            atr_available_at=max((rows[d]["available_at"] for d in window), key=moment),
                            atr_reason="LATEST_COMPLETE_WINDOW" if lag == 0 else "LAGGED_COMPLETE_WINDOW")
    return dict(atr20=None, atr_as_of=None, atr_coverage_days=coverage, atr_lag_sessions=None,
                atr_window=[], atr_batches=[], atr_available_at=None,
                atr_reason="INSUFFICIENT_CALENDAR" if len(days) < 20 else "INCOMPLETE_DAILY_WINDOW")


def atr20(symbol, daily, calendar, at):
    value = atr_evidence(symbol, daily, calendar, at)
    return {key: value[key] for key in ("atr20", "atr_as_of")}


def _tickflow(url, config, query):
    """One physical TickFlow GET; the batch endpoints take literal comma delimiters."""
    return get_json(url + "?" + urlencode(query, safe=","),
                    headers=(("x-api-key", tickflow_config(config)),
                             ("User-Agent", "stock-v4-tickflow-client/1.0")), timeout=15)


def _pause():
    sleep(PACE_SECONDS)


def fetch_factors(config, symbols, days):
    """Ex-right events of one batch since the window start, as a small durable receipt."""
    start = int(datetime.combine(days[0], time(0), CHINA).timestamp() * 1000)
    data = _tickflow(FACTORS_URL, config, dict(symbols=",".join(symbols), start_time=start)).get("data")
    if not isinstance(data, dict) or set(data) - set(symbols):
        raise ProbeError("TickFlow ex-factor response scope mismatch", kind="FIELD_MISMATCH")
    events = {}
    for code in symbols:
        factors = normalize_factors(data.get(code), code)
        if factors:
            events[code] = [[day.isoformat(), str(factor)] for day, factor in sorted(factors.items())]
    return dict(status="FETCHED", events=events, received_at=datetime.now(CHINA).isoformat())


def fetch_klines(config, symbols):
    """Unadjusted daily bars of one batch: the window, one earlier close and the unfinished session."""
    data = _tickflow(KLINES_URL, config, dict(symbols=",".join(symbols), period="1d", count=FETCH_DAYS + 2,
                                              adjust="none")).get("data")
    if not isinstance(data, dict) or set(data) - set(symbols):
        raise ProbeError("TickFlow daily K-line response scope mismatch", kind="FIELD_MISMATCH")
    return data


def listing_date(product):
    """The catalogue listing day of a product, or None when it is not recorded."""
    listed = str((product or {}).get("list_date") or "").replace("-", "")
    try:
        return date(int(listed[:4]), int(listed[4:6]), int(listed[6:8])) if len(listed) == 8 else None
    except ValueError:
        return None


def expected_sessions(product, days):
    """Sessions of the window a product can have a stored row for (the listing day has none)."""
    first = listing_date(product)
    return len(days) if first is None else sum(day > first for day in days)


def _store(ledger, batches, received):
    """Save one request's product batches in a single transaction, with the identity ``save`` uses."""
    with ledger._connect() as conn, conn.transaction():
        for endpoint, scope, body, count in batches:
            conn.execute("""INSERT INTO supplier_market_batches VALUES (%s,%s,%s,%s,%s,%s,%s,%s)
                            ON CONFLICT DO NOTHING""",
                         (fingerprint([PROVIDER, endpoint, scope, body, None]), PROVIDER, endpoint,
                          encode(scope), received, None, count, encode(body)))


def store_batch(ledger, config, mapping, symbols, days, upcoming, events):
    """Fetch one daily K-line batch and store each product's rows; the receipt keeps only states."""
    data = fetch_klines(config, symbols)
    received = datetime.now(CHINA)
    window = dict(start_date=days[0].strftime("%Y%m%d"), end_date=days[-1].strftime("%Y%m%d"),
                  history_version=VERSION)
    raw_scope = dict(window, symbols=fingerprint(sorted(symbols)), count=len(symbols))
    batches = [(RAW_KLINES, raw_scope, dict(data=data, source_api="tickflow:klines/batch"), len(data))]
    codes = {}
    for code in symbols:
        try:
            factors = {date.fromisoformat(day): decimal(value) for day, value in events.get(code, ())}
            rows = normalize_klines(data[code], code, days, factors) if code in data else []
        except (ProviderFailure, ValueError, TypeError, ArithmeticError) as exc:
            codes[code] = dict(status="FAILED", rows=0, **error_diagnostic(exc))
            continue
        if not rows:
            codes[code] = dict(status="EMPTY", rows=0)
            continue
        scope = dict(window, ts_code=code)
        adjustments = adjustment_rows(code, days, factors, upcoming)
        batches.append((DAILY, scope, dict(rows=rows, source_api="tickflow:klines/batch",
                                           units="amount_cny,volume_units", raw_symbols=raw_scope["symbols"]),
                        len(rows)))
        batches.append((ADJUSTMENT, scope, dict(rows=adjustments, source_api="tickflow:klines/ex-factors",
                                                units="cumulative_ratio", events=events.get(code, [])),
                        len(adjustments)))
        complete = len(rows) >= expected_sessions(mapping.get("products", {}).get(code), days)
        codes[code] = dict(status="READY" if complete else "STORED", rows=len(rows))
    if len(symbols) >= 5 and not any(item["status"] in ("READY", "STORED") for item in codes.values()):
        # A whole batch without one usable product is a provider fault, not two hundred quiet products.
        raise ProbeError("TickFlow returned no usable daily bars", kind="NOT_PUBLISHED")
    _store(ledger, batches, received)
    return dict(status="STORED", history_as_of=days[-1].isoformat(), received_at=received.isoformat(), codes=codes)


def refresh(ledger, config, mapping, calendar, now, *, symbols=None, attempt=None, request=None, operator=False):
    """One TickFlow batch of at most 200 products: an ex-factor request, then a daily K-line request.

    ``request`` optionally wraps each physical request in the maintenance job's shared budget. The
    inner budget also bounds restarts and repeated jobs. ``operator`` names an attempt outside the
    maintenance windows (a deployment backfill); it uses the same request budgets.
    """
    now = now.astimezone(CHINA)
    if operator:
        if not isinstance(attempt, str) or not attempt.startswith("operator-"):
            raise ValueError("operator ETF statistics attempt needs an operator- name")
    else:
        due = maintenance_attempt(calendar, now)
        if due is None or (attempt is not None and attempt != due):
            return dict(status="OUTSIDE_WINDOW", new_requests=0)
        attempt = due
    days = history_window(calendar, now, include_closed_today=True, size=FETCH_DAYS)
    if len(days) < 20:
        return dict(status="INSUFFICIENT_CALENDAR", new_requests=0)
    if not Path(config).is_file():
        return dict(status="CONFIG_UNAVAILABLE", new_requests=0)
    eligible = sorted(research_products(mapping, now))
    if symbols is None:
        symbols = select_targets(ledger, mapping, calendar, now, limit=MAX_PRODUCTS)
    else:
        symbols = list(symbols)
        if len(symbols) > MAX_PRODUCTS or len(set(symbols)) != len(symbols):
            raise ValueError("ETF statistics scope outside bounded products")
    # A product that left the catalogue after the scope was frozen is never requested.
    outside = {code: dict(status="EMPTY", rows=0, reason="NOT_IN_CATALOG") for code in symbols if code not in eligible}
    symbols = [code for code in symbols if code in eligible]
    if not symbols:
        return (dict(status="READY", new_requests=0, codes=outside, attempt=attempt) if outside
                else dict(status="EMPTY_SCOPE", new_requests=0))
    sessions = sorted(date.fromisoformat(day) if isinstance(day, str) else day for day in calendar)
    upcoming = next((day for day in sessions if day > days[-1]), None)
    run_key = "etf-stats:" + fingerprint([ledger.ns, days[-1].isoformat(), VERSION, attempt])[:48]
    budget = RequestLog(ledger, run_key)
    scope = dict(symbols=fingerprint(sorted(symbols)), count=len(symbols), start_date=days[0].strftime("%Y%m%d"),
                 end_date=days[-1].strftime("%Y%m%d"), history_version=VERSION)

    def counted(endpoint, operation):
        source = "tickflow:" + endpoint

        def call():
            if request is None:
                return operation()
            response = request(source, dict(scope, attempt=attempt), operation)
            if response.get("status") != "SAVED":
                raise ProbeError.from_receipt(response)
            return response["receipt"]
        return budget.call(source, scope, call, limit=MAX_BATCHES)

    try:
        factors = counted(ADJUSTMENT, lambda: fetch_factors(config, symbols, days))
        _pause()
        stored = counted(DAILY, lambda: store_batch(ledger, config, mapping, symbols, days, upcoming,
                                                    factors.get("events") or {}))
        codes = stored.get("codes") or {}
    except (ProviderFailure, OSError, ValueError, TypeError, KeyError) as exc:
        failure = dict(status="UNAVAILABLE", rows=0, error=type(exc).__name__, **error_diagnostic(exc))
        codes = {code: dict(failure) for code in symbols}
    codes = {code: codes.get(code) or dict(status="UNAVAILABLE", rows=0) for code in symbols} | outside
    return dict(status="READY" if all(item["status"] in STORED_STATES for item in codes.values()) else "PARTIAL",
                history_as_of=days[-1].isoformat(), attempt=attempt, new_requests=budget.new_calls, codes=codes,
                evaluated_products=len(symbols), omitted_products=max(0, len(eligible) - len(symbols)))


def stored_rows(ledger, codes, at):
    """Stored daily and adjustment rows of each product known at ``at``, from its latest three batches.

    Every row carries the collection time and batch of its own batch. The rounds and the workspace
    collection page both read history through this function.
    """
    with ledger._connect() as conn, conn.transaction():
        conn.execute("SET TRANSACTION READ ONLY")
        rows = conn.execute("""
            SELECT endpoint,body,collected_at,batch_id FROM (
                SELECT endpoint,body,collected_at,batch_id,
                       row_number() OVER (PARTITION BY endpoint,scope->>'ts_code'
                                          ORDER BY collected_at DESC,batch_id DESC) AS recent
                FROM supplier_market_batches
                WHERE provider=%s AND endpoint=ANY(%s)
                    AND scope->>'ts_code'=ANY(%s) AND collected_at<=%s AND collected_at>=%s
            ) AS history WHERE recent<=3 ORDER BY collected_at,batch_id
        """, (PROVIDER, [DAILY,ADJUSTMENT], list(codes), at, at - HISTORY_LOOKBACK)).fetchall()
    # Grouped by product: every product is stored now, so one flat list would be scanned per product.
    daily, factors = {}, {}
    for endpoint, body, available, batch in rows:
        target = daily if endpoint == DAILY else factors
        stamp = available.astimezone(CHINA).isoformat()
        for row in document(body)["rows"]:
            target.setdefault(row.get("code"), []).append(row | dict(available_at=stamp, batch=batch))
    return daily, factors


_OVERLAY_CACHE_LOCK = Lock()
_OVERLAY_CACHE = {}
_OVERLAY_CACHE_LIMIT = 4


def clear_overlay_cache():
    with _OVERLAY_CACHE_LOCK:
        _OVERLAY_CACHE.clear()


def _overlay_watermarks(ledger, at, calendar):
    obs_days = history_window(calendar, at, size=OBSERVED_SESSIONS)
    obs_start = datetime.combine(obs_days[0], time(0), CHINA) if obs_days else at
    with ledger._connect() as conn, conn.transaction():
        conn.execute("SET TRANSACTION READ ONLY")
        wm_daily = conn.execute(
            """SELECT count(*), max(collected_at), max(batch_id) FROM supplier_market_batches
               WHERE provider=%s AND endpoint=ANY(%s) AND collected_at<=%s AND collected_at>=%s""",
            (PROVIDER, [DAILY, ADJUSTMENT], at, at - HISTORY_LOOKBACK),
        ).fetchone()
        wm_quotes = conn.execute(
            """SELECT count(*), max(collected_at), max(batch_id) FROM supplier_market_batches
               WHERE provider=%s AND endpoint='quotes' AND collected_at<=%s AND collected_at>=%s""",
            (PROVIDER, at, obs_start),
        ).fetchone()
    return (
        (wm_daily[0], wm_daily[1].isoformat() if wm_daily[1] else None, wm_daily[2]),
        (wm_quotes[0], wm_quotes[1].isoformat() if wm_quotes[1] else None, wm_quotes[2]),
    )


def overlay_mapping(ledger, mapping, calendar, at):
    """Read stored history only with point-in-time watermark caching; shallow-copy unchanged weights/sectors."""
    codes = sorted(mapping["products"])
    if not codes:
        return mapping
    cache_key = None
    if hasattr(ledger, "_connect"):
        try:
            wms = _overlay_watermarks(ledger, at, calendar)
            win = tuple(d.isoformat() for d in history_window(calendar, at))
            obs_win = tuple(d.isoformat() for d in history_window(calendar, at, size=OBSERVED_SESSIONS))
            cache_key = (getattr(ledger, "ns", ""), tuple(codes), at.astimezone(CHINA).date().isoformat(), win, obs_win, wms)
        except Exception:
            cache_key = None
    cached = None
    if cache_key is not None:
        with _OVERLAY_CACHE_LOCK:
            cached = _OVERLAY_CACHE.get(cache_key)
    if cached is not None:
        derived_by_code, turnover_by_code = cached
    else:
        daily, factors = stored_rows(ledger, codes, at)
        turnover_by_code = observed_turnover(ledger, codes, calendar, at)
        derived_by_code = {
            code: derive(code, daily.get(code, ()), factors.get(code, ()), calendar, at)
            for code in codes if CODE.fullmatch(code)
        }
        if cache_key is not None:
            with _OVERLAY_CACHE_LOCK:
                while len(_OVERLAY_CACHE) >= _OVERLAY_CACHE_LIMIT:
                    _OVERLAY_CACHE.pop(next(iter(_OVERLAY_CACHE)))
                _OVERLAY_CACHE[cache_key] = (derived_by_code, turnover_by_code)
    result = dict(mapping)
    products = {}
    for code, product in mapping["products"].items():
        if CODE.fullmatch(code):
            copy_p = dict(product)
            copy_p["recommendation_stats"] = deepcopy(derived_by_code[code])
            copy_p["observed_turnover"] = deepcopy(turnover_by_code.get(code, []))
            products[code] = copy_p
        else:
            products[code] = product
    result["products"] = products
    return result


def observed_turnover(ledger, codes, calendar, at):
    """Each completed session's last stored cumulative amount, from the quotes the rounds saved.

    A quote carries the ETF's own last trade time, so a quiet ETF can be stamped in the
    morning. A session therefore counts once any of these quotes is from 14:00 or later;
    the amount still stops at the last round and understates the full session.
    Only quotes received by ``at`` are read, so a replay sees what the round saw.
    """
    days = history_window(calendar, at, size=OBSERVED_SESSIONS)
    if not codes or not days:
        return {}
    with ledger._connect() as conn, conn.transaction():
        conn.execute("SET TRANSACTION READ ONLY")
        rows = conn.execute("""
            SELECT DISTINCT ON (code,day) code,day,amount_cny,observed_at FROM (
                SELECT code,(observed_at AT TIME ZONE 'Asia/Shanghai')::date AS day,amount_cny,observed_at
                FROM supplier_etf_quote_observations JOIN supplier_market_batches USING (batch_id)
                WHERE code=ANY(%s) AND observed_at>=%s AND observed_at<%s AND amount_cny IS NOT NULL
                      AND collected_at<=%s
            ) AS seen WHERE day=ANY(%s) ORDER BY code,day,observed_at DESC
        """, (list(codes), datetime.combine(days[0], time(0), CHINA),
              datetime.combine(at.astimezone(CHINA).date(), time(0), CHINA), at, days)).fetchall()
    covered = {day for _, day, _, observed in rows if observed.astimezone(CHINA).time() >= OBSERVED_FROM}
    result = {}
    for code, day, amount, observed in rows:
        if day in covered:
            result.setdefault(code, []).append(dict(trade_date=day.isoformat(), amount_cny=str(amount),
                                                    observed_at=observed.astimezone(CHINA).isoformat()))
    return result


class StatisticsRefresh:
    """Retired compatibility entry: all history intake uses the maintenance queue."""
    def __init__(self, ledger, config, calendar_file, mapping_file_path):
        raise ValueError("ETF_STATISTICS_POLLING_RETIRED_USE_MAINTENANCE_QUEUE")


def backfill(ledger, config, mapping, calendar, now, *, name):
    """Operator run outside the maintenance windows: every incomplete product, batch by batch.

    For a deployment or a missed morning run. It reads nothing but the provider and writes nothing
    but the stored history batches; the request budgets of ``refresh`` apply to the named attempt.
    """
    attempt = "operator-" + name
    targets = select_targets(ledger, mapping, calendar, now)
    states, requests = {}, 0
    for start in range(0, len(targets), MAX_PRODUCTS):
        if start:
            _pause()
        result = refresh(ledger, config, mapping, calendar, now, symbols=targets[start:start + MAX_PRODUCTS],
                         attempt=attempt, operator=True)
        requests += result.get("new_requests", 0)
        receipts = result.get("codes") or {code: dict(status=result["status"])
                                           for code in targets[start:start + MAX_PRODUCTS]}
        for receipt in receipts.values():
            states[receipt["status"]] = states.get(receipt["status"], 0) + 1
    return dict(attempt=attempt, products=len(targets), states=states, new_requests=requests)


if __name__ == "__main__":
    import argparse
    import json
    import os
    import re

    from ..runtime import _ledger
    from .maintenance_store import live_mapping
    from .reference_runtime import runtime_calendar

    parser = argparse.ArgumentParser(description="Store the ETF daily history outside the maintenance windows.")
    parser.add_argument("name", help="attempt label, for example cutover-20261215")
    args = parser.parse_args()
    if not re.fullmatch(r"[a-z0-9-]{3,40}", args.name):
        parser.error("name takes 3-40 lower-case letters, digits or hyphens")
    store, moment_now = _ledger(), datetime.now(CHINA)
    print(json.dumps(backfill(
        store, Path(os.environ.get("APP_TICKFLOW_CONFIG", "/app/automation/tickflow.json")),
        live_mapping(store, Path(os.environ.get("APP_MAPPING_FILE", "/app/data/etf-mapping.json")), moment_now),
        runtime_calendar(store, Path(os.environ["APP_CALENDAR_FILE"]), moment_now), moment_now, name=args.name)))
