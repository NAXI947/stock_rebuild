"""Test-side premarket adjustments, migration and risk events for ETF accounts."""

from copy import deepcopy
from datetime import time
from decimal import Decimal as D
from . import ratchet_v22 as exits
from .account_v22 import active, cancel, record
from .simulator import decimal, money, moment, shares


def migrate(state, event):
    source = event["cycle"]
    code = source["etf"]
    if (
        source["status"] not in ("OPEN", "WAIT_EXIT")
        or source["rule"]["version"] != "hermes_signal_cycle_v2_1"
        or code in state["positions"]
        or code in state["closed"]
    ):
        raise ValueError("expected a previously unimported active v2.1 position")
    prior = source["exit_plan"]
    cost = decimal(prior["cost_price"])
    pos = exits.open_position(
        str(cost),
        prior["buy_fill_trade_date"],
        prior["market_regime"],
        prior["atr20"],
        event["limit_ratio"],
        state["parameters"],
    )
    pos["peak"] = source["peak_price"]
    pos["sector"] = source["primary_sector"]
    pos["weak_days"] = list(source["weak_trade_days"])
    pos["book"] = deepcopy(source["book"])
    pos["book"].pop("cash")
    pos["reduced"] = any(f["action"] == "REDUCE" for f in pos["book"]["fills"])
    reasons = {o["id"]: o.get("trigger_reason") for o in source["orders"]}
    pos["target_filled"] = any(
        reasons.get(f["order_id"]) == "TARGET_PROFIT_REDUCE" for f in pos["book"]["fills"]
    )
    pos["stop_loss_price"] = exits.stored_decimal(
        max(decimal(pos["stop_loss_price"]), cost * (1 - decimal(prior["stop_loss"])))
    )
    if source["breakeven_armed"] or pos["target_filled"]:
        exits.arm(pos, D("1.006") if pos["target_filled"] else D("1.005"))
        pos["breakeven_price"] = exits.stored_decimal(
            max(decimal(pos["breakeven_price"]), cost * decimal(source["rule"]["breakeven_buffer"]))
        )
    peak = decimal(pos["peak"])
    if peak / cost - 1 >= decimal(prior["trail_start"]):
        pos["trailing_price"] = exits.stored_decimal(max(peak * (1 - decimal(prior["trail_drawdown"])), exits.trailing(pos)))
    used = sum(decimal(lot["basis"]) for lot in pos["book"]["lots"])
    if used > decimal(state["cash"]):
        raise ValueError("migration exceeds account cash")
    state["cash"] = str(decimal(state["cash"]) - used)
    state["positions"][code] = pos
    for o in source["orders"]:
        if o["status"] == "PENDING":
            state["orders"].append(
                dict(
                    id=o["id"],
                    etf=code,
                    action=o["action"],
                    reason=o["trigger_reason"],
                    state="PENDING",
                    at=o["requested_at"],
                    data_at=o["signal_at"],
                    target=o["target"],
                    remaining=o["remaining"],
                    trigger_price=o["trigger_price"],
                )
            )
    pos["migration"] = dict(
        rule=source["rule"], exit_plan=prior, orders=source["orders"], occupied_cost=str(used)
    )
    record(state, event, "MIGRATED_ACTIVE_POSITION", code)


def premarket(state, event):
    at = moment(event["at"])
    if at.time() >= time(9, 30):
        raise ValueError("premarket input arrived after open")
    state["regime"] = event["regime"]
    day = at.date().isoformat()
    if event.get("strategy_policy"):
        from .strategy_policy import apply_policy
        apply_policy(state, event["strategy_policy"], event["at"])
    change = event.get("exit_parameters")
    if change:
        # A workbench threshold set takes effect here, before the open, and resets every position
        # (ratchet_v22.apply_parameters) instead of the tighter-of-two daily reprice.
        version = change["version"]
        if type(version) is not int or version <= state.get("parameters_version", 0):
            raise ValueError("exit parameter version must increase")
        parameters = exits.normalize_parameters(change["parameters"])
        state["parameters"] = parameters
        state["parameters_version"] = version
        state.setdefault("parameter_history", []).append(
            dict(version=version, applied_at=event["at"], sha256=change["sha256"])
        )
        for pos in state["positions"].values():
            exits.apply_parameters(pos, day, _regime_for(pos, state["regime"]), parameters, version)
    else:
        for pos in state["positions"].values():
            exits.reprice(pos, day, _regime_for(pos, state["regime"]), state["parameters"])


def _regime_for(pos, regime):
    # v221 FAST_EXIT positions (opened under RED or in a late round while RED) always use
    # the defensive lines from their next premarket onwards (section 5.7).
    return "BEAR_DEFENSE" if pos.get("fast_exit") is True else regime


def action(state, event):
    """Apply an explicit, sourced record/ex/pay/split event from action_schedule."""
    step = event["step"]
    row = event["action"]
    code = row["etf"]
    pos = state["positions"].get(code)
    entries = state.setdefault("entitlements", {})
    key = row["id"]
    if step == "RECORD":
        n = shares(pos["book"]) if pos else 0
        entries[key] = dict(quantity=n, amount=str(money(n * decimal(row["cash_per_share_cny"]))), paid=False)
    elif step == "PAY":
        ent = entries[key]
        if ent["paid"]:
            raise ValueError("duplicate dividend payment")
        state["cash"] = str(decimal(state["cash"]) + decimal(ent["amount"]))
        ent["paid"] = True
    elif pos:
        if step == "EX" and entries[key]["quantity"] == 0:
            return
        if step == "SPLIT":
            ratio = D(row["numerator"]) / row["denominator"]

            def adjust(value):
                return value / ratio

            for lot in pos["book"]["lots"]:
                n = lot["remaining"] * ratio
                if n != int(n):
                    raise ValueError("fractional share conversion needs a sourced settlement")
                lot["remaining"] = int(n)
            o = active(state, code)
            if o:
                for field in ("remaining", "target"):
                    n = o[field] * ratio
                    if n != int(n):
                        raise ValueError("fractional pending quantity")
                    o[field] = int(n)
        elif step == "EX":

            def adjust(value):
                return value - decimal(row["cash_per_share_cny"])
        else:
            raise ValueError("unknown corporate action")
        old_cost = decimal(pos["cost"])
        if pos["atr"] is not None:
            # ATR is stored as a ratio. A split rescales both price and absolute ATR.
            absolute_atr = old_cost * decimal(pos["atr"])
            if step == "SPLIT":
                absolute_atr /= ratio
            pos["atr"] = str((absolute_atr / adjust(old_cost)).quantize(D(".0000000001")))
        for field in ("cost", "peak", "stop_loss_price", "breakeven_price", "trailing_price"):
            if pos[field] is not None:
                value = exits.stored_decimal(adjust(decimal(pos[field])))
                if decimal(value) <= 0:
                    raise ValueError("invalid adjusted price")
                pos[field] = value
        o = active(state, code)
        if o and o.get("trigger_price"):
            o["trigger_price"] = exits.stored_decimal(adjust(decimal(o["trigger_price"])))
        state["quotes"].pop(code, None)
    receipt = dict(id=key, step=step, at=event["at"], source=row["source"])
    if step == "SPLIT":
        receipt.update(etf=code, position_shares_after=shares(pos["book"]) if pos else 0)
    state["actions"].append(receipt)


def alert(state, event, reason, code=None):
    key = [moment(event["at"]).date().isoformat(), reason, code]
    if not any(a["key"] == key for a in state["alerts"]):
        state["alerts"].append(
            dict(key=key, at=event["at"], data_at=event["data_at"], delivery="TEST_OUTBOX")
        )


def health(state, event):
    if event["success"]:
        state.update(failures=0, paused=False)
        return
    state["failures"] += 1
    if event.get("error_code") or event.get("elapsed_ms") is not None:
        detail = dict(
            at=event["at"],
            error_code=event.get("error_code"),
            error=event.get("error"),
            elapsed_ms=event.get("elapsed_ms"),
        )
        state["last_feed_error"] = detail
        state["audit"].append(
            dict(
                event=event["id"],
                data_at=event["data_at"],
                published_at=event["at"],
                reason="FEED_FAILED",
                etf=None,
                error_code=detail["error_code"],
                error=detail["error"],
                elapsed_ms=detail["elapsed_ms"],
            )
        )
    if state["failures"] >= event["threshold"]:
        state["paused"] = True
        alert(state, event, "MARKET_FEED_UNAVAILABLE")
        for item in state["orders"]:
            if item["action"] in ("BUY", "ADD") and item["state"] == "PENDING":
                cancel(state, event, item, "SKIP_FEED_PAUSED")
                if item["action"] == "ADD" and item["etf"] in state["positions"]:
                    state["positions"][item["etf"]]["add_budget"] = "0.00"
        for c in state["queue"]:
            record(state, event, "SKIP_FEED_PAUSED", c["etf"])
        state["queue"] = []


def failed_round(state, event):
    at = moment(event["at"])
    if at.time() < time(14, 45) or event["slot"] != "14:30" or event["status"] != "FAILED":
        return
    state["review_day"] = at.date().isoformat()
    for code, pos in state["positions"].items():
        q = state["quotes"].get(code)
        if (
            q
            and moment(q["observed_at"]).date() == at.date()
            and len(pos["weak_days"]) == 1
            and decimal(q["price_cny"]) < decimal(pos["cost"])
        ):
            alert(state, event, "REVIEW_FAILED_1430_ROUND", code)
