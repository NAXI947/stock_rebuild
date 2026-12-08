"""Daily-trend gate shared by the v221 entry filter and the monthly review (section 6.1).

Unadjusted closes C1..C20 of the 20 completed sessions before the report day (C20 newest) and
the frozen reference price P of the candidate:

    MA20_prev = (C1 + ... + C20) / 20
    MA20_now  = (C2 + ... + C20 + P) / 20
    bullish   = P > MA20_now and MA20_now - MA20_prev >= 0

A missing close, a calendar gap or an invalid price gives status UNKNOWN.
"""
from datetime import date, datetime, time
from decimal import Decimal, InvalidOperation

from ..simulator import CHINA, moment

PERIOD = 20


def _number(value):
    try:
        number = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return None
    return number if number.is_finite() and number > 0 else None


def daily_trend(closes, price, *, as_of=None, period=PERIOD):
    """Pure gate on ``period`` closes (oldest first) and the current price."""
    price = _number(price)
    values = [_number(value) for value in closes or ()]
    unknown = dict(status="UNKNOWN", above=None, slope_nonnegative=None, ma20_now=None, ma20_prev=None,
                   price=str(price) if price is not None else None, as_of=as_of)
    if price is None or len(values) != period or any(value is None for value in values):
        return unknown
    prior = sum(values) / period
    current = (sum(values[1:]) + price) / period
    return dict(status="READY", above=price > current, slope_nonnegative=current - prior >= 0,
                ma20_now=str(current), ma20_prev=str(prior), price=str(price), as_of=as_of)


def bullish(trend):
    return bool(trend) and trend.get("status") == "READY" and trend["above"] is True \
        and trend["slope_nonnegative"] is True


def stored_closes(code, rows, calendar, at, *, period=PERIOD, pre_close=None, limit_ratio=None, ex_rights=False):
    """Closes for the ``period`` sessions before ``at`` from saved etf_statistics_daily rows.

    Only rows known at ``at`` (collected after that session's 15:00 close) count. When exactly the
    previous session (T-1) is missing and T-20..T-2 are stored, the same-day frozen TickFlow
    ``pre_close`` stands in for C20 (the monthly review's NEXT_SESSION_PRE_CLOSE basis). It is
    refused when ``ex_rights`` is known for T, when it is not a positive number, or when it is more
    than one price limit (``limit_ratio``) away from C19.

    Returns ``dict(closes, as_of, coverage, basis, reason)``; ``closes`` is None unless complete.
    """
    at = at.astimezone(CHINA)
    days = sorted({d if isinstance(d, str) else d.isoformat() for d in calendar})
    window = [day for day in days if day < at.date().isoformat()][-period:]
    best = {}
    for row in rows:
        day = row.get("trade_date")
        if row.get("code") != code or day not in window:
            continue
        try:
            available = moment(row["available_at"])
        except (KeyError, TypeError, ValueError):
            continue
        close = _number(row.get("close_cny"))
        if close is None or not datetime.combine(date.fromisoformat(day), time(15), CHINA) <= available <= at:
            continue
        if day not in best or moment(best[day]["available_at"]) < available:
            best[day] = row
    coverage = sum(day in best for day in window)
    result = dict(closes=None, as_of=window[-1] if window else None, coverage=coverage, basis=None,
                  reason="MISSING_DAILY")
    if len(window) != period:
        return dict(result, reason="CALENDAR_SHORT")
    if coverage == period:
        return dict(result, closes=[best[day]["close_cny"] for day in window], basis="STORED", reason=None)
    if coverage != period - 1 or window[-1] in best or pre_close is None:
        return result
    previous = _number(best[window[-2]]["close_cny"])
    value = _number(pre_close)
    if ex_rights:
        return dict(result, reason="EX_RIGHTS_TODAY")
    limit = _number(limit_ratio)
    if value is None or limit is None or abs(value / previous - 1) > limit:
        return dict(result, reason="PRE_CLOSE_INVALID")
    closes = [best[day]["close_cny"] for day in window[:-1]] + [str(value)]
    return dict(result, closes=closes, basis="PRE_CLOSE", reason=None)
