"""Price rules for frozen and simulated v2.2 positions. All ratios are fractions."""

from datetime import time
from decimal import Decimal as D, InvalidOperation, localcontext
import re

from .simulator import CHINA, PRECISION, decimal, moment

VERSION = "hermes_signal_cycle_v2_2"
FREEZE_REVISION = "v22-freeze-20261127"
# Per regime: stop, arm, target, retracement (ATR multiple, floor, cap),
# peak gain for tighter trailing, stagnant days/return and maximum days.
PARAMETERS = {
    "BEAR_DEFENSE": (
        (".80", ".020", ".038"),
        (".50", ".018", ".028"),
        (".70", ".022", ".035"),
        (".38", ".012", ".020"),
        ".06",
        2,
        ".010",
        3,
    ),
    "RANGE_ROTATION": (
        (".90", ".025", ".045"),
        (".55", ".020", ".032"),
        (".80", ".028", ".042"),
        (".45", ".015", ".024"),
        ".08",
        3,
        ".010",
        5,
    ),
    "BULL_OFFENSE": (
        ("1.00", ".025", ".050"),
        (".65", ".025", ".038"),
        ("1.00", ".035", ".052"),
        (".55", ".018", ".028"),
        ".10",
        4,
        ".015",
        7,
    ),
}


LINE_NAMES = ("stop", "arm", "target", "drawdown")
# Accepted ranges for thresholds edited in the workbench (fractions; days are trading days).
BOUNDS = dict(multiple=("0.20", "2.00"), floor=("0.005", "0.050"), cap=("0.005", "0.10"),
              high=("0.03", "0.20"), stagnant_return=("0", "0.03"), max_days=(1, 20))
_RATIO = re.compile(r"[0-9]{0,2}(?:\.[0-9]{1,6})?")


class ParameterError(ValueError):
    """A submitted threshold is malformed or outside BOUNDS; ``code`` names the field."""

    def __init__(self, code):
        super().__init__(code)
        self.code = code


def _ratio(value, field, bounds):
    if not isinstance(value, str) or not value or value == "." or not _RATIO.fullmatch(value):
        raise ParameterError("PARAMETER_FORMAT:" + field)
    try:
        number = D(value)
    except InvalidOperation:
        raise ParameterError("PARAMETER_FORMAT:" + field) from None
    low, high = map(D, bounds)
    if not low <= number <= high:
        raise ParameterError("PARAMETER_OUT_OF_RANGE:" + field)
    return number


def _text(number):
    text = format(number.normalize(), "f")
    return text if "." in text or text == "0" else text + ".0"


def normalize_parameters(raw):
    """Validate a full three-regime threshold table and return its canonical JSON form."""
    if not isinstance(raw, dict) or set(raw) != set(PARAMETERS):
        raise ParameterError("PARAMETER_REGIMES")
    result = {}
    for regime in PARAMETERS:
        row = raw[regime]
        if not isinstance(row, (list, tuple)) or len(row) != 8:
            raise ParameterError("PARAMETER_SHAPE:" + regime)
        canonical = []
        for name, line in zip(LINE_NAMES, row[:4]):
            field = f"{regime}.{name}"
            if not isinstance(line, (list, tuple)) or len(line) != 3:
                raise ParameterError("PARAMETER_SHAPE:" + field)
            multiple = _ratio(line[0], field + ".multiple", BOUNDS["multiple"])
            floor = _ratio(line[1], field + ".floor", BOUNDS["floor"])
            cap = _ratio(line[2], field + ".cap", BOUNDS["cap"])
            if cap < floor:
                raise ParameterError("PARAMETER_CAP_BELOW_FLOOR:" + field)
            canonical.append([_text(multiple), _text(floor), _text(cap)])
        high = _ratio(row[4], regime + ".high", BOUNDS["high"])
        stagnant, maximum = row[5], row[7]
        low_days, high_days = BOUNDS["max_days"]
        if type(maximum) is not int or not low_days <= maximum <= high_days:
            raise ParameterError("PARAMETER_OUT_OF_RANGE:" + regime + ".max_days")
        if type(stagnant) is not int or not 1 <= stagnant < maximum:
            raise ParameterError("PARAMETER_OUT_OF_RANGE:" + regime + ".stagnant_days")
        minimum = _ratio(row[6], regime + ".stagnant_return", BOUNDS["stagnant_return"])
        canonical += [_text(high), stagnant, _text(minimum), maximum]
        result[regime] = canonical
        levels(regime, None, ".1", result)
        levels(regime, None, ".2", result)
    return result


def same_parameters(left, right):
    """Compare two threshold tables by value (".80" equals "0.8")."""
    try:
        def flat(table):
            return {(regime, i): (tuple(map(D, cell)) if isinstance(cell, (list, tuple)) else D(str(cell)))
                    for regime, row in table.items() for i, cell in enumerate(row)}
        return flat(left) == flat(right)
    except (InvalidOperation, AttributeError, TypeError):
        return False


def stored_decimal(value):
    """Keep computed prices and ratios readable by the shared ledger parser."""
    if value.as_tuple().exponent < -12:
        value = value.quantize(D(".000000000001")).normalize()
    return str(decimal(value))


V221_PREFIX = "v221-"
_V221_ID = re.compile(r"v221-(20[0-9]{2})(0[1-9]|1[0-2])(0[1-9]|[12][0-9]|3[01])")
V222_PREFIX = "v222-"
_V222_ID = re.compile(r"v222-(20[0-9]{2})(0[1-9]|1[0-2])(0[1-9]|[12][0-9]|3[01])")
# OCTOP v2.2.2: v2.2.1 plus late-slot MAINTAIN repair clearing of weak_days.
WEAK_POLICY_DEFAULTS = {
    "late_repair_slots": ["14:05", "14:30"],
    "repair_requires_vwap_and_prev_close": True,
}
_VALID_SLOTS = ("09:35", "10:35", "13:05", "14:05", "14:30")
V223_PREFIX = "v223-"
_V223_ID = re.compile(r"v223-(20[0-9]{2})(0[1-9]|1[0-2])(0[1-9]|[12][0-9]|3[01])")
# OCTOP v2.2.3: v2.2.2 plus the no-chase entry guard. An ETF whose day gain (price / previous
# close - 1) has reached the regime's limit is not bought; a regime mapped to None has no limit.
CHASE_GUARD_DEFAULTS = {
    "max_day_gain": {"BEAR_DEFENSE": "0.025", "RANGE_ROTATION": "0.020", "BULL_OFFENSE": None},
}
V224_PREFIX = "v224-"
_V224_ID = re.compile(r"v224-(20[0-9]{2})(0[1-9]|1[0-2])(0[1-9]|[12][0-9]|3[01])")
# OCTOP v2.2.4: v2.2.3 plus a limit on the day's high. An ETF whose intraday high (high / previous
# close - 1) has reached the regime's limit is not bought even after it has pulled back below
# max_day_gain; a regime mapped to None has no limit.
CHASE_GUARD_V224_DEFAULTS = {
    "max_day_gain": {"BEAR_DEFENSE": "0.025", "RANGE_ROTATION": "0.020", "BULL_OFFENSE": None},
    "max_day_high_gain": {"BEAR_DEFENSE": None, "RANGE_ROTATION": "0.020", "BULL_OFFENSE": None},
}
# OCTOP v2.2.1 intraday systemic-risk rules (ratios are fractions, clocks Beijing time,
# minutes are trading minutes). Each v221 revision carries its own complete copy.
SYS_RISK_DEFAULTS = {
    "interval_seconds": 60,
    "sample_from": "09:30:05",
    "a_from": "09:31:00",
    "a_samples": 3,
    "a_up_ratio": "0.20",
    "a_board_up_ratio": "0.20",
    "a_panic_limit_down": 25,
    "a_panic_up_ratio": "0.35",
    "b_from": "09:40:00",
    "b_drop": "0.25",
    "b_board_window_minutes": 30,
    "b_board_drop": "0.20",
    "b_board_ceiling": "0.50",
    "lock_minutes": 15,
    "release_a_up_ratio": "0.35",
    "release_b_rebound": "0.10",
    "fresh_seconds": 150,
    "min_breadth_count": 4000,
    "stale_alert_minutes": 15,
    "blocked_slots": ["09:35", "10:35", "13:05"],
    "late_slots": ["14:05", "14:30"],
    "live_ttl_seconds": 180,
}
_SYS_RATIOS = ("a_up_ratio", "a_board_up_ratio", "a_panic_up_ratio", "b_drop", "b_board_drop",
               "b_board_ceiling", "release_a_up_ratio", "release_b_rebound")
_SYS_CLOCKS = ("sample_from", "a_from", "b_from")
V225_PREFIX = "v225-"
_V225_ID = re.compile(r"v225-(20[0-9]{2})(0[1-9]|1[0-2])(0[1-9]|[12][0-9]|3[01])")
# OCTOP v2.2.5: v2.2.4 plus one red-light rule for all five rounds. While the intraday light is RED no
# round opens a position (late_slots is empty), so the account never holds a cycle the live follower skips.
SYS_RISK_V225_DEFAULTS = dict(SYS_RISK_DEFAULTS, blocked_slots=["09:35", "10:35", "13:05", "14:05", "14:30"],
                              late_slots=[])
# Regime one step weaker, used by the read-only RED sell overlay.
DOWNGRADE = {"BULL_OFFENSE": "RANGE_ROTATION", "RANGE_ROTATION": "BEAR_DEFENSE", "BEAR_DEFENSE": "BEAR_DEFENSE"}


_OPEN, _AM_CLOSE, _PM_OPEN, _CLOSE = (h * 3600 + m * 60 for h, m in ((9, 30), (11, 30), (13, 0), (15, 0)))
# v221 AI WEAK double confirmation: the last successful quote poll must be this recent (trading seconds).
WEAK_QUOTE_MAX_AGE = 120


def trading_seconds(at):
    """Seconds of continuous trading since 09:30 (lunch excluded, frozen at 11:30-13:00 and after 15:00).

    Pre-open clocks are negative so that freshness still works for 09:25-09:30 warm-up samples.
    """
    at = at.astimezone(CHINA)
    s = at.hour * 3600 + at.minute * 60 + at.second + at.microsecond / 1e6
    if s <= _AM_CLOSE:
        return s - _OPEN
    if s < _PM_OPEN:
        return _AM_CLOSE - _OPEN
    return _AM_CLOSE - _OPEN + min(s, _CLOSE) - _PM_OPEN


def weak_confirmation(quote, at, *, polled_at=None, paused=False, diagnostics=None, check_price=True):
    """Program price check for a v221 AI WEAK: ``None`` confirms, otherwise the skip reason.

    The stored quote must be from the report day, observed no later than the report, tradeable
    and priced, and the account must not be paused. Freshness uses ``polled_at``, the account
    event time of the last successful frame that carried the ETF as tradeable (``observed_at``
    is the last trade and does not move for a quiet ETF): same day, not after the report and at
    most WEAK_QUOTE_MAX_AGE trading seconds before it. Price below the intraday VWAP confirms;
    without a VWAP the previous close is the fallback line.
    """
    at = moment(at)
    try:
        observed = moment(quote["observed_at"]) if quote else None
        price = decimal(quote["price_cny"]) if quote else None
        polled = moment(polled_at) if polled_at else None
    except (KeyError, TypeError, ValueError, InvalidOperation):
        observed = price = polled = None
    def unavailable(detail):
        if diagnostics is not None:
            diagnostics["quote_issue"] = detail
        return "SKIP_WEAK_QUOTE_UNAVAILABLE"

    if paused:
        return unavailable("PAUSED")
    if not quote:
        return unavailable("MISSING")
    if observed is None or price is None or price <= 0:
        return unavailable("INVALID")
    if quote.get("tradeable") is not True:
        return unavailable("NOT_TRADEABLE")
    if observed.date() != at.date() or observed > at:
        return unavailable("OBSERVED_TIME")
    if polled is None or polled.date() != at.date() or polled > at:
        return unavailable("POLL_TIME")
    if trading_seconds(at) - trading_seconds(polled) > WEAK_QUOTE_MAX_AGE:
        return unavailable("STALE")
    if not check_price:
        return None
    avg = vwap(quote)
    if avg is not None:
        return None if price < avg else "SKIP_WEAK_ABOVE_VWAP"
    previous = quote.get("prev_close") or quote.get("pre_close_cny")
    try:
        previous = decimal(previous) if previous is not None else None
    except (TypeError, ValueError, InvalidOperation):
        previous = None
    if previous is None or previous <= 0:
        return unavailable("NO_BASELINE")
    return None if price < previous else "SKIP_WEAK_ABOVE_PREV_CLOSE"


def late_repair_confirmed(quote, at, *, polled_at=None, paused=False, require_vwap_and_prev_close=True):
    """True when a late-slot MAINTAIN is confirmed by a fresh quote at or above VWAP and the previous close.

    Freshness matches weak_confirmation: report-day tradeable priced quote observed no later than the
    report, account not paused, ``polled_at`` on the report day, not after it and within
    WEAK_QUOTE_MAX_AGE trading seconds. A missing VWAP or previous close never confirms when both
    lines are required.
    """
    at = moment(at)
    try:
        observed = moment(quote["observed_at"]) if quote else None
        price = decimal(quote["price_cny"]) if quote else None
        polled = moment(polled_at) if polled_at else None
    except (KeyError, TypeError, ValueError, InvalidOperation):
        observed = price = polled = None
    if (paused or observed is None or price is None or price <= 0 or quote.get("tradeable") is not True
            or observed.date() != at.date() or observed > at
            or polled is None or polled.date() != at.date() or polled > at
            or trading_seconds(at) - trading_seconds(polled) > WEAK_QUOTE_MAX_AGE):
        return False
    avg = vwap(quote)
    previous = quote.get("prev_close") or quote.get("pre_close_cny")
    try:
        previous = decimal(previous) if previous is not None else None
    except (TypeError, ValueError, InvalidOperation):
        previous = None
    if previous is not None and previous <= 0:
        previous = None
    if require_vwap_and_prev_close:
        return avg is not None and previous is not None and price >= avg and price >= previous
    if avg is not None:
        return price >= avg
    return previous is not None and price >= previous


def is_v225(revision):
    """True for an OCTOP v2.2.5 revision snapshot (account- or order-level)."""
    return isinstance(revision, dict) and isinstance(revision.get("id"), str) and revision["id"].startswith(V225_PREFIX)


def is_v224(revision):
    """True for an OCTOP v2.2.4 or later (v2.2.5 inherits every v2.2.4 rule) revision snapshot."""
    return (isinstance(revision, dict) and isinstance(revision.get("id"), str)
            and revision["id"].startswith((V224_PREFIX, V225_PREFIX)))


def is_v223(revision):
    """True for an OCTOP v2.2.3 or later (v2.2.4 inherits every v2.2.3 rule) revision snapshot."""
    return (isinstance(revision, dict) and isinstance(revision.get("id"), str)
            and revision["id"].startswith((V223_PREFIX, V224_PREFIX, V225_PREFIX)))


def is_v222(revision):
    """True for an OCTOP v2.2.2 or later (v2.2.3 and v2.2.4 inherit every v2.2.2 rule) revision snapshot."""
    return (isinstance(revision, dict) and isinstance(revision.get("id"), str)
            and revision["id"].startswith((V222_PREFIX, V223_PREFIX, V224_PREFIX, V225_PREFIX)))


def is_v221(revision):
    """True for an OCTOP v2.2.1 or later (every later family inherits the v2.2.1 rules) revision snapshot."""
    return (isinstance(revision, dict) and isinstance(revision.get("id"), str)
            and revision["id"].startswith((V221_PREFIX, V222_PREFIX, V223_PREFIX, V224_PREFIX, V225_PREFIX)))


def _validate_chase_guard(table, defaults=CHASE_GUARD_DEFAULTS):
    if not isinstance(table, dict) or set(table) != set(defaults):
        raise ValueError("revision requires the complete chase_guard table: " + ", ".join(sorted(defaults)))
    for name in defaults:
        limits = table[name]
        if not isinstance(limits, dict) or set(limits) != set(PARAMETERS):
            raise ValueError("chase_guard " + name + " requires the three regimes")
        for regime, value in limits.items():
            if value is not None and (not isinstance(value, str) or not 0 < decimal(value) < 1):
                raise ValueError("chase_guard limit must be null or an exact fractional string: " + regime)


def chase_gain(revision, regime, price, previous):
    """Inputs of the v223 no-chase guard as ``(limit, gain)``.

    ``limit`` is None when the revision carries no guard or the regime has no limit. ``gain`` is
    ``price / previous - 1`` and None when either value is missing, malformed or not positive.
    An entry is refused when both are known and ``gain >= limit``.
    """
    if not is_v223(revision):
        return None, None
    limit = revision["chase_guard"]["max_day_gain"].get(regime)
    if limit is None:
        return None, None
    limit = decimal(limit)
    try:
        price, previous = decimal(price), decimal(previous)
    except (TypeError, ValueError):
        return limit, None
    if price <= 0 or previous <= 0:
        return limit, None
    with localcontext(PRECISION):
        return limit, price / previous - 1


def chase_high(revision, regime, price, high, previous):
    """Inputs of the v224 day-high guard as ``(limit, gain, high)``.

    ``limit`` is None when the revision carries no day-high guard or the regime has no limit.
    ``high`` is the larger of the reported day high and the price, ``gain`` is
    ``high / previous - 1``; both are None when the day high or the previous close is missing,
    malformed or not positive. An entry is refused when both are known and ``gain >= limit``.
    """
    if not is_v224(revision):
        return None, None, None
    limit = revision["chase_guard"]["max_day_high_gain"].get(regime)
    if limit is None:
        return None, None, None
    limit = decimal(limit)
    try:
        high, previous = decimal(high), decimal(previous)
    except (TypeError, ValueError):
        return limit, None, None
    if high <= 0 or previous <= 0:
        return limit, None, None
    try:
        high = max(high, decimal(price))
    except (TypeError, ValueError):
        pass
    with localcontext(PRECISION):
        return limit, high / previous - 1, high


def _validate_weak_policy(table):
    if not isinstance(table, dict) or set(table) != set(WEAK_POLICY_DEFAULTS):
        raise ValueError("v222 revision requires the complete weak_policy table")
    slots = table["late_repair_slots"]
    if (not isinstance(slots, list) or not slots or len(set(slots)) != len(slots)
            or any(s not in _VALID_SLOTS for s in slots)):
        raise ValueError("weak_policy late_repair_slots must be distinct valid round slots")
    if type(table["repair_requires_vwap_and_prev_close"]) is not bool:
        raise ValueError("weak_policy repair_requires_vwap_and_prev_close must be bool")


def _validate_sys_risk(table):
    if not isinstance(table, dict) or set(table) != set(SYS_RISK_DEFAULTS):
        raise ValueError("v221 revision requires the complete sys_risk table")
    for key in _SYS_RATIOS:
        value = table[key]
        if not isinstance(value, str) or not 0 < decimal(value) < 1:
            raise ValueError("sys_risk ratio must be an exact fractional string: " + key)
    for key in _SYS_CLOCKS:
        value = table[key]
        if not isinstance(value, str) or not re.fullmatch(r"(09|1[0-4]):[0-5][0-9]:[0-5][0-9]", value):
            raise ValueError("sys_risk clock must be HH:MM:SS: " + key)
    for key in ("interval_seconds", "a_samples", "a_panic_limit_down", "b_board_window_minutes", "lock_minutes",
                "fresh_seconds", "min_breadth_count", "stale_alert_minutes", "live_ttl_seconds"):
        if type(table[key]) is not int or not 1 <= table[key] <= 100000:
            raise ValueError("sys_risk count must be a positive integer: " + key)
    slots = ("09:35", "10:35", "13:05", "14:05", "14:30")
    early, late = table["blocked_slots"], table["late_slots"]
    if (not isinstance(early, list) or not isinstance(late, list) or set(early) & set(late)
            or sorted(early + late) != sorted(slots)):
        raise ValueError("sys_risk slots must split the five rounds")


def validate_revision(revision):
    if not isinstance(revision, dict) or not isinstance(revision.get("id"), str):
        raise ValueError("unsupported v2.2 strategy revision")
    if revision["id"] == FREEZE_REVISION:
        if set(revision) != {"id", "fallback_atr"}:
            raise ValueError("unsupported v2.2 strategy revision")
    elif _V221_ID.fullmatch(revision["id"]):
        if set(revision) != {"id", "fallback_atr", "sys_risk"}:
            raise ValueError("v221 revision requires id, fallback_atr and sys_risk")
        _validate_sys_risk(revision["sys_risk"])
    elif _V222_ID.fullmatch(revision["id"]):
        if set(revision) != {"id", "fallback_atr", "sys_risk", "weak_policy"}:
            raise ValueError("v222 revision requires id, fallback_atr, sys_risk and weak_policy")
        _validate_sys_risk(revision["sys_risk"])
        _validate_weak_policy(revision["weak_policy"])
    elif _V223_ID.fullmatch(revision["id"]):
        if set(revision) != {"id", "fallback_atr", "sys_risk", "weak_policy", "chase_guard"}:
            raise ValueError("v223 revision requires id, fallback_atr, sys_risk, weak_policy and chase_guard")
        _validate_sys_risk(revision["sys_risk"])
        _validate_weak_policy(revision["weak_policy"])
        _validate_chase_guard(revision["chase_guard"])
    elif _V224_ID.fullmatch(revision["id"]):
        if set(revision) != {"id", "fallback_atr", "sys_risk", "weak_policy", "chase_guard"}:
            raise ValueError("v224 revision requires id, fallback_atr, sys_risk, weak_policy and chase_guard")
        _validate_sys_risk(revision["sys_risk"])
        _validate_weak_policy(revision["weak_policy"])
        _validate_chase_guard(revision["chase_guard"], CHASE_GUARD_V224_DEFAULTS)
    elif _V225_ID.fullmatch(revision["id"]):
        if set(revision) != {"id", "fallback_atr", "sys_risk", "weak_policy", "chase_guard"}:
            raise ValueError("v225 revision requires id, fallback_atr, sys_risk, weak_policy and chase_guard")
        _validate_sys_risk(revision["sys_risk"])
        if revision["sys_risk"]["late_slots"] != []:
            raise ValueError("v225 revision forbids red-light late_slots")
        _validate_weak_policy(revision["weak_policy"])
        _validate_chase_guard(revision["chase_guard"], CHASE_GUARD_V224_DEFAULTS)
    else:
        raise ValueError("unsupported v2.2 strategy revision")
    table = revision["fallback_atr"]
    if not isinstance(table, dict) or set(table) != set(PARAMETERS):
        raise ValueError("three regimes required for fallback ATR")
    for cells in table.values():
        if not isinstance(cells, dict) or set(cells) != {"0.10", "0.20"}:
            raise ValueError("10% and 20% fallback ATR inputs required")
        if any(not isinstance(v, str) or not 0 < decimal(v) < 1 for v in cells.values()):
            raise ValueError("fallback ATR must be an exact positive fractional string below one")


def revision_upgrade_allowed(current, target):
    """Only forward switches: the v2.2 freeze to any v221/v222/v223/v224, or one of those to a later one.

    Revision ids compare as text, so a later family or a later date within a family is newer.
    """
    validate_revision(target)
    validate_revision(current)
    if current["id"] == FREEZE_REVISION:
        return is_v221(target)
    return is_v221(current) and is_v221(target) and target["id"] > current["id"]


def effective_atr(regime, atr, limit_ratio, revision):
    if atr is not None:
        return decimal(atr)
    ratio = decimal(limit_ratio)
    if ratio not in (D(".10"), D(".20")):
        raise ValueError("no fallback ATR configured for product limit")
    return decimal(revision["fallback_atr"][regime][format(ratio, ".2f")])


def levels(regime, atr, limit_ratio, parameters=PARAMETERS, *, revision=None):
    wide = decimal(limit_ratio) == D(".20")
    if decimal(limit_ratio) <= 0 or (atr is not None and decimal(atr) < 0):
        raise ValueError("invalid price limit or ATR")
    stop, arm, target, drawdown, high, stagnant, minimum, maximum = parameters[regime]
    basis = effective_atr(regime, atr, limit_ratio, revision) if revision else atr
    result = {}
    for key, line in zip(("stop", "arm", "target", "drawdown"), (stop, arm, target, drawdown)):
        multiple, low, cap = map(decimal, line)
        cap *= D("1.4") if wide else 1
        if not 0 < low <= cap < 1 or multiple <= 0:
            raise ValueError("invalid ratchet parameters")
        result[key] = stored_decimal(low if basis is None else min(cap, max(low, multiple * decimal(basis))))
    if revision:
        result.update(effective_atr=str(basis), atr_source="MEASURED" if atr is not None else "REGIME_DEFAULT",
                      strategy_revision_id=revision["id"])
    return dict(
        result,
        high=high,
        stagnant_days=stagnant,
        stagnant_return=minimum,
        max_days=maximum,
        atr_missing=atr is None,
    )


def open_position(cost, day, regime, atr, limit_ratio, parameters=PARAMETERS, *, revision=None):
    cost = decimal(cost)
    if cost <= 0:
        raise ValueError("invalid cost")
    lines = levels(regime, atr, limit_ratio, parameters, revision=revision)
    pos = dict(
        cost=str(cost),
        day=day,
        regime=regime,
        atr=atr,
        limit_ratio=limit_ratio,
        lines=lines,
        peak=str(cost),
        stop_loss_price=stored_decimal(cost * (1 - decimal(lines["stop"]))),
        breakeven_price=None,
        trailing_price=None,
        reduced=False,
        target_filled=False,
        weak_days=[],
        cancelled_stop=False,
        daily=[],
        last_reprice=day,
    )
    if revision:
        pos["strategy_revision"] = revision
    return pos


def trailing(pos):
    line = decimal(pos["lines"]["drawdown"])
    if decimal(pos["peak"]) >= decimal(pos["cost"]) * (1 + decimal(pos["lines"]["high"])):
        line *= D(".75")
    return decimal(pos["peak"]) * (1 - line)


def reprice(pos, day, regime, parameters=PARAMETERS):
    if day < pos["last_reprice"]:
        raise ValueError("out-of-order regime")
    if day == pos["last_reprice"]:
        return
    old = pos["lines"]
    new = levels(regime, pos["atr"], pos["limit_ratio"], parameters, revision=pos.get("strategy_revision"))
    for key in ("stop", "arm", "target", "drawdown", "high"):
        new[key] = str(min(decimal(old[key]), decimal(new[key])))
    new["stagnant_days"] = min(old["stagnant_days"], new["stagnant_days"])
    new["stagnant_return"] = str(max(decimal(old["stagnant_return"]), decimal(new["stagnant_return"])))
    prior = [pos[k] for k in ("stop_loss_price", "breakeven_price", "trailing_price")]
    previous_regime = pos["regime"]
    pos.update(lines=new, regime=regime, last_reprice=day)
    pos["stop_loss_price"] = stored_decimal(max(decimal(prior[0]), decimal(pos["cost"]) * (1 - decimal(new["stop"]))))
    if pos["trailing_price"] is not None:
        pos["trailing_price"] = stored_decimal(max(decimal(pos["trailing_price"]), trailing(pos)))
    pos["daily"].append(
        dict(
            day=day,
            previous_regime=previous_regime,
            regime=regime,
            before=old,
            after=new,
            prices_before=prior,
            prices_after=[pos[k] for k in ("stop_loss_price", "breakeven_price", "trailing_price")],
        )
    )


def apply_parameters(pos, day, regime, parameters, version):
    """Reset one position to a newly activated threshold table (workbench change, D7).

    Unlike the daily regime reprice, lines are not limited to the tighter of old and new: the hard
    stop is cost x (1 - new stop) whether it widens or narrows, an armed trailing line is rebuilt
    from the peak with the new drawdown, and an armed breakeven stays armed at its fixed factor.
    A stop that overnight review already raised to cost x 0.995 keeps that floor. A completed
    half reduction is not repeated.
    """
    old = pos["lines"]
    new = levels(regime, pos["atr"], pos["limit_ratio"], parameters, revision=pos.get("strategy_revision"))
    prior = [pos[k] for k in ("stop_loss_price", "breakeven_price", "trailing_price")]
    previous_regime = pos["regime"]
    pos.update(lines=new, regime=regime, last_reprice=day, parameters_version=version)
    cost = decimal(pos["cost"])
    stop = cost * (1 - decimal(new["stop"]))
    if pos.get("cancelled_stop"):
        stop = max(stop, cost * D(".995"))
    pos["stop_loss_price"] = stored_decimal(stop)
    if pos["trailing_price"] is not None:
        pos["trailing_price"] = stored_decimal(trailing(pos))
    pos["daily"].append(
        dict(
            day=day,
            kind="EXIT_PARAMETERS",
            parameters_version=version,
            previous_regime=previous_regime,
            regime=regime,
            before=old,
            after=new,
            prices_before=prior,
            prices_after=[pos[k] for k in ("stop_loss_price", "breakeven_price", "trailing_price")],
        )
    )


def arm(pos, factor):
    if decimal(pos["limit_ratio"]) == D(".20"):
        factor = D("1.010")
    pos["breakeven_price"] = stored_decimal(max(decimal(pos["breakeven_price"] or "0"), decimal(pos["cost"]) * factor))


def on_price(pos, quote, held_days, *, fresh_up=False):
    at = moment(quote["observed_at"]).time()
    price = decimal(quote["price_cny"])
    cost = decimal(pos["cost"])
    if at >= time(9, 35):
        pos["peak"] = str(max(decimal(pos["peak"]), price))
        gain = price / cost - 1
        if gain >= decimal(pos["lines"]["arm"]):
            arm(pos, D("1.005"))
        if gain >= decimal(pos["lines"]["target"]):
            pos["trailing_price"] = stored_decimal(max(decimal(pos["trailing_price"] or "0"), trailing(pos)))
        if pos["trailing_price"] is not None:
            pos["trailing_price"] = stored_decimal(max(decimal(pos["trailing_price"]), trailing(pos)))
        if pos["breakeven_price"] is not None and price <= decimal(pos["breakeven_price"]):
            return "BREAKEVEN_PROTECT"
    if price <= decimal(pos["stop_loss_price"]):
        return "STOP_LOSS_HIT"
    if at < time(9, 35):
        return None
    if pos["trailing_price"] and price <= decimal(pos["trailing_price"]):
        return "TRAILING_TAKE_PROFIT"
    if at >= time(14, 5):
        time_atr = pos.get("time_exit_atr", pos["atr"])
        exempt = fresh_up or (time_atr is not None and gain >= decimal(time_atr))
        if held_days >= pos["lines"]["max_days"]:
            if not exempt:
                return "TIME_EXIT_MAX_DAYS"
        elif held_days >= pos["lines"]["stagnant_days"] and gain < decimal(pos["lines"]["stagnant_return"]):
            return "TIME_EXIT_STAGNANT"
    if not pos["reduced"] and gain >= decimal(pos["lines"]["target"]):
        return "TARGET_PROFIT_REDUCE"
    return None


def overlay_lines(pos, parameters):
    """RED overlay: profit-protection lines one regime weaker, never looser than the position's own."""
    weaker = levels(DOWNGRADE[pos["regime"]], pos["atr"], pos["limit_ratio"], parameters,
                    revision=pos.get("strategy_revision"))
    return {key: str(min(decimal(pos["lines"][key]), decimal(weaker[key])))
            for key in ("arm", "target", "drawdown", "high")}


def overlay_reason(pos, quote, lines):
    """Read-only second pass of on_price() under RED; never arms or writes the position.

    Stop loss and time exits stay on the position's base lines and are not evaluated here.
    """
    at = moment(quote["observed_at"]).time()
    if at < time(9, 35):
        return None
    price, cost, peak = decimal(quote["price_cny"]), decimal(pos["cost"]), decimal(pos["peak"])
    peak = max(peak, price)
    if peak / cost - 1 >= decimal(lines["arm"]):
        factor = D("1.010") if decimal(pos["limit_ratio"]) == D(".20") else D("1.005")
        if price <= cost * factor:
            return "BREAKEVEN_PROTECT"
    if peak / cost - 1 >= decimal(lines["target"]):
        k = D(".75") if peak >= cost * (1 + decimal(lines["high"])) else D("1")
        if price <= peak * (1 - decimal(lines["drawdown"]) * k):
            return "TRAILING_TAKE_PROFIT"
    if not pos["reduced"] and price / cost - 1 >= decimal(lines["target"]):
        return "TARGET_PROFIT_REDUCE"
    return None


def vwap(quote):
    keys = ("amount_cny", "volume_shares", "prev_close", "low_cny", "high_cny")
    if any(quote.get(k) is None for k in keys):
        return None
    amount, volume, previous, low, high = (decimal(quote[k]) for k in keys)
    if min(amount, volume, previous, low, high) <= 0:
        return None
    avg = amount / volume
    return avg if previous * D(".5") <= avg <= previous * D("1.5") and low <= avg <= high else None


def overnight(order, pos, quote, morning_state, *, received_at=None):
    price, cost = decimal(quote["price_cny"]), decimal(pos["cost"])
    clock = moment(quote["observed_at"]).time()
    reason = order["reason"]
    if reason == "TARGET_PROFIT_REDUCE":
        if clock < time(9, 40):
            return "WAIT"
        # v221 orders freeze the line that triggered them; older orders use the position target.
        target = order.get("trigger_target") or pos["lines"]["target"]
        return "FILL" if price / cost - 1 >= D(".6") * decimal(target) else "CANCEL"
    if reason == "AI_FIRST_WEAK_REDUCE" and is_v221(pos.get("strategy_revision")):
        # v221 never sells a carried first-weak reduce blind at the open; later rounds re-judge.
        return "CANCEL"
    if order["action"] != "EXIT":
        return "FILL"
    trigger = decimal(order["trigger_price"]) if order.get("trigger_price") else None
    if (
        (quote.get("prev_close") and price < decimal(quote["prev_close"]) * D(".985"))
        or trigger is not None
        and price < trigger * D(".990")
    ):
        return "FILL"
    if pos.get("strategy_revision") and reason == "STOP_LOSS_HIT":
        received_clock = moment(received_at or quote["observed_at"]).time()
        if pos["cancelled_stop"] or received_clock > time(9, 40):
            return "FILL"
        avg = vwap(quote)
        if (clock >= time(9, 35) and trigger is not None and avg is not None
                and morning_state in ("UP", "HOLD") and price >= cost
                and price >= trigger * D("1.02") and price > avg):
            return "CANCEL"
        return "WAIT" if received_clock < time(9, 40) else "FILL"
    if clock < time(9, 35):
        return "WAIT"
    if reason != "STOP_LOSS_HIT" or pos["cancelled_stop"]:
        return "FILL"
    if morning_state is None:
        return "WAIT" if clock < time(9, 50) else "FILL"
    if trigger is None:
        return "FILL"
    avg = vwap(quote)
    if (
        price >= cost * D("1.005")
        and price >= trigger * D("1.02")
        and avg is not None
        and price > avg
        and morning_state in ("UP", "HOLD")
    ):
        return "CANCEL"
    return "FILL"
