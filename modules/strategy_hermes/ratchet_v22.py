"""Price rules for frozen and simulated v2.2 positions. All ratios are fractions."""

from datetime import time
from decimal import Decimal as D
from .simulator import decimal, moment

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


def stored_decimal(value):
    """Keep computed prices and ratios readable by the shared ledger parser."""
    if value.as_tuple().exponent < -12:
        value = value.quantize(D(".000000000001")).normalize()
    return str(decimal(value))


def validate_revision(revision):
    if not isinstance(revision, dict) or set(revision) != {"id", "fallback_atr"} or revision["id"] != FREEZE_REVISION:
        raise ValueError("unsupported v2.2 strategy revision")
    table = revision["fallback_atr"]
    if not isinstance(table, dict) or set(table) != set(PARAMETERS):
        raise ValueError("three regimes required for fallback ATR")
    for cells in table.values():
        if not isinstance(cells, dict) or set(cells) != {"0.10", "0.20"}:
            raise ValueError("10% and 20% fallback ATR inputs required")
        if any(not isinstance(v, str) or not 0 < decimal(v) < 1 for v in cells.values()):
            raise ValueError("fallback ATR must be an exact positive fractional string below one")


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
        return "FILL" if price / cost - 1 >= D(".6") * decimal(pos["lines"]["target"]) else "CANCEL"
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
