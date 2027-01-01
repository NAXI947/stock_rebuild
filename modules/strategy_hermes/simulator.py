"""Pure quantity, cash and FIFO calculations for frozen A-share ETF replay."""
from dataclasses import asdict, dataclass
from datetime import date, datetime, time
from decimal import Context, Decimal, ROUND_DOWN, ROUND_HALF_UP, localcontext
import re
from zoneinfo import ZoneInfo

CHINA = ZoneInfo("Asia/Shanghai")
CENT = Decimal("0.01")
PRECISION = Context(prec=38, rounding=ROUND_HALF_UP)
CODE = re.compile(r"[0-9]{6}\.(?:SH|SZ)\Z")
SESSIONS = ((time(9, 30), time(11, 30)), (time(13), time(15)))


def decimal(value):
    if isinstance(value, bool) or not isinstance(value, (str, int, Decimal)):
        raise ValueError("expected exact decimal input")
    try:
        result = Decimal(value)
    except ArithmeticError as exc:
        raise ValueError("invalid decimal") from exc
    if not result.is_finite() or len(result.as_tuple().digits) > 18 or abs(result.as_tuple().exponent) > 12:
        raise ValueError("decimal outside supported precision")
    return result


def money(value):
    return value.quantize(CENT, rounding=ROUND_HALF_UP)


def integer(value, *, minimum=1):
    if type(value) is not int or not minimum <= value <= 10**12:
        raise ValueError("invalid share count or trading unit")
    return value


def floor_lot(value, unit):
    return int((value / unit).to_integral_value(rounding=ROUND_DOWN)) * unit


def moment(value):
    dt = datetime.fromisoformat(value)
    if dt.utcoffset() is None:
        raise ValueError("timestamp requires a timezone")
    return dt.astimezone(CHINA)


def session(dt):
    return any(start <= dt.time() <= end for start, end in SESSIONS)


class Calendar:
    def __init__(self, values):
        self.days = tuple(date.fromisoformat(day) for day in values)
        if not self.days or self.days != tuple(sorted(set(self.days))):
            raise ValueError("calendar must contain ordered unique trading days")

    def next(self, day):
        if day not in self.days:
            raise ValueError("date outside frozen trading calendar")
        return next((other for other in self.days if other > day), None)

    def legal(self, dt):
        return dt.date() in self.days and session(dt)


V2_1 = "hermes_signal_cycle_v2_1"
V2_2 = "hermes_signal_cycle_v2_2"
REGIMES = ("BEAR_DEFENSE", "RANGE_ROTATION", "BULL_OFFENSE")
EXIT_TABLE_V2_2 = {
    "BEAR_DEFENSE": dict(stop_loss=["0.80", "0.020", "0.038"], trail_start=["0.50", "0.018", "0.028"],
                         trail_drawdown=["0.38", "0.012", "0.020"], target_reduce=["0.70", "0.022", "0.035"],
                         stagnant_days=2, stagnant_return="0.010", max_days=3),
    "RANGE_ROTATION": dict(stop_loss=["0.90", "0.025", "0.045"], trail_start=["0.55", "0.020", "0.032"],
                           trail_drawdown=["0.45", "0.015", "0.024"], target_reduce=["0.80", "0.028", "0.042"],
                           stagnant_days=3, stagnant_return="0.010", max_days=5),
    "BULL_OFFENSE": dict(stop_loss=["1.00", "0.025", "0.050"], trail_start=["0.65", "0.025", "0.038"],
                         trail_drawdown=["0.55", "0.018", "0.028"], target_reduce=["1.00", "0.035", "0.052"],
                         stagnant_days=4, stagnant_return="0.015", max_days=7),
}
# Triples are (ATR20 multiple, floor, cap); a line is clamp(multiple * ATR20, floor, cap).
EXIT_TABLE = {
    "BEAR_DEFENSE": dict(stop_loss=["0.9", "0.025", "0.040"], trail_start=["0.40", "0.020", "0.030"],
                         trail_drawdown=["0.35", "0.012", "0.020"], target_reduce=["0.70", "0.025", "0.035"],
                         stagnant_days=2, stagnant_return="0.010", max_days=3),
    "RANGE_ROTATION": dict(stop_loss=["1.0", "0.030", "0.050"], trail_start=["0.50", "0.025", "0.035"],
                           trail_drawdown=["0.40", "0.015", "0.025"], target_reduce=["0.80", "0.030", "0.045"],
                           stagnant_days=3, stagnant_return="0.010", max_days=5),
    "BULL_OFFENSE": dict(stop_loss=["1.1", "0.030", "0.055"], trail_start=["0.60", "0.030", "0.045"],
                         trail_drawdown=["0.50", "0.020", "0.030"], target_reduce=["1.00", "0.040", "0.055"],
                         stagnant_days=4, stagnant_return="0.015", max_days=7),
}
LINES = ("stop_loss", "trail_start", "trail_drawdown", "target_reduce")


@dataclass(frozen=True)
class ExecutionRules:
    version: str
    initial_cash: str = "10000.00"
    reduce_ratio: str = "0.50"
    fee_rate: str | None = None
    minimum_fee: str | None = None
    slippage_bps: str | None = None
    cash_rounding: str = "CNY_CENT_HALF_UP"
    matching: str = "FIFO_T1_FIRST_VALID_POST_SIGNAL"
    pending_sell: str = "CARRY_UNTIL_EXIT"

    def __post_init__(self):
        if not self.version or money(decimal(self.initial_cash)) <= 0 or not 0 < decimal(self.reduce_ratio) < 1:
            raise ValueError("invalid rules")
        values = (self.fee_rate, self.minimum_fee, self.slippage_bps)
        if any(v is not None for v in values) and any(v is None for v in values):
            raise ValueError("fee, minimum and slippage must be configured together")
        if self.fee_rate is not None:
            if not 0 <= decimal(self.fee_rate) < 1 or decimal(self.minimum_fee) < 0 or not 0 <= decimal(self.slippage_bps) < 10000:
                raise ValueError("invalid transaction costs")
        if (self.cash_rounding, self.matching, self.pending_sell) != (
            "CNY_CENT_HALF_UP", "FIFO_T1_FIRST_VALID_POST_SIGNAL", "CARRY_UNTIL_EXIT"
        ):
            raise ValueError("unsupported execution policy")

    @property
    def basis(self):
        return "GROSS" if self.fee_rate is None else "NET"

    def execution_price(self, raw, *, sell):
        bps = decimal(self.slippage_bps or "0") / 10000
        return raw * (1 - bps if sell else 1 + bps)

    def fee(self, amount):
        if self.fee_rate is None:
            return Decimal(0)
        return money(max(amount * decimal(self.fee_rate), decimal(self.minimum_fee)))

    @classmethod
    def accounting_from_snapshot(cls, snapshot):
        return cls(**{key: snapshot[key] for key in cls.__dataclass_fields__})

    def snapshot(self):
        return asdict(self)


@dataclass(frozen=True, kw_only=True)
class Rules(ExecutionRules):
    exit_table: dict
    breakeven_arm_return: str
    breakeven_buffer: str
    time_exit_enabled: bool
    bear_early_weak_exit: bool
    weak_exit_trade_days: int
    regime_mode: str
    regime_bull_volume_ratio: str
    regime_bear_volume_ratio: str
    hold_clears_weak_days: bool

    @classmethod
    def v2_1(cls, regime_mode, **changes):
        values = dict(version=V2_1, exit_table=EXIT_TABLE, breakeven_arm_return="0.015",
                      breakeven_buffer="1.003", time_exit_enabled=True, bear_early_weak_exit=False,
                      weak_exit_trade_days=2, regime_mode=regime_mode, regime_bull_volume_ratio="1.10",
                      regime_bear_volume_ratio="0.90", hold_clears_weak_days=False)
        return cls(**(values | changes))

    @classmethod
    def v2_2(cls, regime_mode, **changes):
        values = dict(version=V2_2, exit_table=EXIT_TABLE_V2_2,
                      breakeven_arm_return="0.018", breakeven_buffer="1.003", time_exit_enabled=True,
                      bear_early_weak_exit=False, weak_exit_trade_days=2, regime_mode=regime_mode,
                      regime_bull_volume_ratio="1.10", regime_bear_volume_ratio="0.90", hold_clears_weak_days=False)
        return cls(**(values | changes))

    def _check_exits(self):
        if self.version not in (V2_1, V2_2) or self.hold_clears_weak_days is not False or self.regime_mode != "DUAL" or not self.exit_table or set(self.exit_table) != set(REGIMES):
            raise ValueError("invalid exit rules")
        for row in self.exit_table.values():
            if set(row) != {*LINES, "stagnant_days", "stagnant_return", "max_days"}:
                raise ValueError("invalid exit table")
            for key in LINES:
                multiple, low, high = (decimal(value) for value in row[key])
                if multiple <= 0 or not 0 < low <= high < 1:
                    raise ValueError("invalid exit line")
            days = (row["stagnant_days"], row["max_days"])
            if any(type(day) is not int or day < 1 for day in days) or days[0] >= days[1] \
                    or not 0 < decimal(row["stagnant_return"]) < 1:
                raise ValueError("invalid time exit")
        if (not 0 < decimal(self.breakeven_arm_return) < 1 or not 1 <= decimal(self.breakeven_buffer) < 2
                or type(self.weak_exit_trade_days) is not int or self.weak_exit_trade_days < 2
                or type(self.time_exit_enabled) is not bool or type(self.bear_early_weak_exit) is not bool
                or not 0 < decimal(self.regime_bear_volume_ratio) < decimal(self.regime_bull_volume_ratio)):
            raise ValueError("invalid exit rules")

    def __post_init__(self):
        super().__post_init__()
        self._check_exits()


def shares(book):
    return sum(x["remaining"] for x in book["lots"])


def eligible_lots(book, day):
    return [x for x in book["lots"] if x["remaining"] and x["sellable_from"] and x["sellable_from"] <= day.isoformat()]


def new_book(rules):
    return dict(cash=str(money(decimal(rules.initial_cash))), realized="0.00", lots=[], fills=[])


def buy(book, rules, quantity, price, day, next_day, *, previous_amount=0, previous_fee=0, actual=None):
    """Apply only executable shares; all stored amounts are exact decimal strings."""
    with localcontext(PRECISION):
        quantity = integer(quantity)
        if actual is None:
            raw_px = decimal(price)
            p = rules.execution_price(raw_px, sell=False)
            trade_amount = money(quantity * raw_px)
            amount = money(quantity * p)
            slippage_cny = abs(amount - trade_amount)
            fee = rules.fee(previous_amount + amount) - previous_fee
        else:
            raw_px = decimal(price)
            p = raw_px
            amount, fee = actual
            trade_amount = amount
            slippage_cny = Decimal("0.00")
        if fee < 0:
            raise ValueError("inconsistent cumulative order fee")
        cash = decimal(book["cash"]) - amount - fee
        if cash < 0:
            raise ValueError("INSUFFICIENT_CASH")
        book["lots"].append(dict(bought_on=day.isoformat(),
            sellable_from=next_day.isoformat() if next_day else None, remaining=quantity,
            basis=str(amount + fee)))
        book["cash"] = str(cash)
        return dict(
            quantity=quantity,
            price=str(p),
            amount=str(amount),
            fee=str(fee),
            raw_price=str(raw_px),
            trade_amount=str(trade_amount),
            slippage_cny=str(slippage_cny),
            cost_model_version="slippage-separated-v1",
        )


def affordable(cash, rules, raw, unit, *, previous_amount=0, previous_fee=0):
    with localcontext(PRECISION):
        p = rules.execution_price(raw, sell=False)
        # Binary search pays the same rounding/fees as the actual buy.
        hi = floor_lot((cash + CENT / 2) / p, unit) // unit
        lo = 0
        while lo < hi:
            n = (lo + hi + 1) // 2
            amount = money(n * unit * p)
            if amount + max(Decimal(0), rules.fee(previous_amount + amount) - previous_fee) <= cash:
                lo = n
            else:
                hi = n - 1
        return lo * unit


def sell(book, rules, quantity, price, day, *, previous_amount=0, previous_fee=0, actual=None):
    with localcontext(PRECISION):
        quantity = integer(quantity)
        lots = eligible_lots(book, day)
        if quantity > sum(lot["remaining"] for lot in lots):
            raise ValueError("INSUFFICIENT_T1_SHARES")
        if actual is None:
            p = rules.execution_price(price, sell=True)
            amount = money(quantity * p)
            fee = rules.fee(previous_amount + amount) - previous_fee
        else:
            p = decimal(price)
            amount, fee = actual
        if fee < 0:
            raise ValueError("inconsistent cumulative order fee")
        cash = decimal(book["cash"]) + amount - fee
        if cash < 0:
            raise ValueError("INSUFFICIENT_CASH_FOR_SELL_FEE")
        basis, left = Decimal(0), quantity
        for lot in lots:
            if not left:
                break
            take = min(left, lot["remaining"])
            previous = decimal(lot["basis"])
            used = previous if take == lot["remaining"] else money(previous * take / lot["remaining"])
            lot["remaining"] -= take
            lot["basis"] = str(previous - used)
            basis += used
            left -= take
        book["cash"] = str(cash)
        book["realized"] = str(decimal(book["realized"]) + amount - fee - basis)
        return dict(quantity=quantity, price=str(p), amount=str(amount), fee=str(fee), basis=str(basis))


def valuation(book, rules, price=None):
    with localcontext(PRECISION):
        cash = decimal(book["cash"])
        realized = decimal(book["realized"])
        initial = money(decimal(rules.initial_cash))
        n = shares(book)
        market = Decimal(0) if not n else None if price is None else money(n * price)
        equity = None if market is None else cash + market
        profit = None if equity is None else equity - initial
        ratio = None if profit is None else (profit / initial * 100).quantize(Decimal("0.0001"))
        unrealized = None if market is None else market - sum((decimal(l["basis"]) for l in book["lots"]), Decimal(0))
        return dict(shares=n, cash=str(cash), realized=str(realized), basis=rules.basis,
                    unrealized=None if unrealized is None else str(unrealized),
                    equity=None if equity is None else str(equity),
                    profit=None if profit is None else str(profit),
                    return_pct=None if ratio is None else str(ratio))
