"""Transaction-local ETF account transitions for the test-side v2.2 simulator."""

from collections import Counter
from copy import deepcopy
from datetime import date, time, timedelta
from decimal import Decimal as D

from . import ratchet_v22 as exits
from .ledger import fingerprint
from . import policy_events as shadow
from .simulator import (
    ExecutionRules,
    affordable,
    buy,
    decimal,
    eligible_lots,
    floor_lot,
    moment,
    money,
    new_book,
    sell,
    shares,
)

# Default gross execution rules when broker fee config is not supplied.
GROSS = ExecutionRules(version=exits.VERSION)
CAPS = {"BEAR_DEFENSE": (2, D(".4")), "RANGE_ROTATION": (3, D(".7")), "BULL_OFFENSE": (5, D(".9"))}
MAX_BOOK_SPREAD = D(".0025")
MIN_ASK_DEPTH_CNY = 20000


def execution_rules(state, owner=None):
    saved = (owner or {}).get("fee_rules", state.get("execution_rules"))
    if not saved:
        return GROSS
    return ExecutionRules.accounting_from_snapshot(saved)


def fee_binding(rules, unit="FILL"):
    snapshot = rules.snapshot()
    version = "GROSS" if rules.basis == "GROSS" else "fee-" + fingerprint([snapshot, unit])
    return dict(fee_basis=rules.basis, fee_version=version, fee_unit=unit, fee_rules=snapshot)


def _build_rules(costs):
    if costs is None:
        return None
    if isinstance(costs, ExecutionRules):
        return costs
    return ExecutionRules(version=exits.VERSION, **costs)


def account(capital, parameters=None, costs=None, *, strategy_revision=None):
    capital = money(decimal(capital))
    if capital <= 0:
        raise ValueError("positive account capital required")
    parameters = exits.PARAMETERS if parameters is None else parameters
    if set(parameters) != set(CAPS):
        raise ValueError("missing regime exit parameters")
    for regime in CAPS:
        exits.levels(regime, None, ".1", parameters)
    rules = _build_rules(costs)
    state = dict(
        parameters=parameters,
        version=exits.VERSION,
        capital=str(capital),
        cash=str(capital),
        positions={},
        queue=[],
        orders=[],
        fills=[],
        audit=[],
        alerts=[],
        closed={},
        stopped={},
        quotes={},
        morning={},
        latest_direction={},
        failures=0,
        paused=False,
        actions=[],
        closed_cycles=[],
    )
    if rules is not None:
        state["execution_rules"] = rules.snapshot()
    if strategy_revision is not None:
        exits.validate_revision(strategy_revision)
        state["strategy_revision"] = deepcopy(strategy_revision)
    return state


def record(state, event, reason, code=None, **details):
    if state.get("policy_version"):
        details["policy_version"] = state["policy_version"]
    state["audit"].append(
        dict(event=event["id"], data_at=event["data_at"], published_at=event["at"], reason=reason, etf=code, **details)
    )


def order(state, event, code, action, reason, **facts):
    item = dict(
        id=f"{event['id']}:{code}:{action}",
        etf=code,
        action=action,
        reason=reason,
        state="PENDING",
        at=event["at"],
        data_at=event["data_at"],
        **facts,
    )
    if state.get("policy_version"):
        item.update(policy_version=state["policy_version"], strategy_policy=deepcopy(state["strategy_policy"]))
    owner = state["positions"].get(code) if action != "BUY" else None
    if state.get("execution_rules") or state.get("strategy_revision") or (owner or {}).get("fee_version"):
        unit = owner.get("fee_unit", "FILL") if owner else ("ORDER" if state.get("strategy_revision") else "FILL")
        item.update(fee_binding(execution_rules(state, owner), unit))
    state["orders"].append(item)
    return item


def active(state, code):
    return next((o for o in reversed(state["orders"]) if o["etf"] == code and o["state"] == "PENDING"), None)


def v221_account(state):
    return exits.is_v221(state.get("strategy_revision"))


def v221_position(pos):
    return exits.is_v221(pos.get("strategy_revision"))


def v222_position(pos):
    return exits.is_v222(pos.get("strategy_revision"))


def chase_evidence(state, at, limit, gain, *, high=None):
    """Facts kept with a no-chase refusal: the gain, its limit and the market breadth known at that time.

    ``high`` is the day high of a day-high refusal; its gain and limit are stored under their own names.
    """
    if high is None:
        facts = dict(regime=state["regime"], day_gain=exits.stored_decimal(gain), max_day_gain=str(limit))
    else:
        facts = dict(regime=state["regime"], day_high=str(high), day_high_gain=exits.stored_decimal(gain),
                     max_day_high_gain=str(limit))
    risk = state.get("sys_risk") or {}
    if risk.get("trade_date") == moment(at).date().isoformat():
        metrics = risk.get("metrics") or {}
        facts.update(sys_risk_state=risk.get("state"), up_ratio=metrics.get("up_ratio"),
                     board_up_ratio=metrics.get("board_up_ratio"), breadth_at=metrics.get("breadth_at"))
    return facts


def red(state, at):
    """RED only counts on the trading day it was evaluated for."""
    risk = state.get("sys_risk") or {}
    return risk.get("state") == "RED" and risk.get("trade_date") == moment(at).date().isoformat()


def execution_change(event, kind, item, **details):
    changes = event.get("_execution_changes")
    if changes is not None:
        if kind == "PROMOTED" and changes:
            previous = changes[-1]
            released = previous["type"] == "FILL" or (previous["type"] == "CANCELLED" and previous["action"] == "BUY")
            if previous["trigger_event_id"] == event["id"] and released:
                details.update(predecessor_etf=previous["etf"], predecessor_order_id=previous["order_id"],
                               predecessor_type=previous["type"])
        changes.append(dict(type=kind, etf=item["etf"], order_id=item["id"], action=item["action"],
                            report_id=(item.get("candidate") or {}).get("report_id") or item.get("report_id"),
                            budget=item.get("budget"), trigger_event_id=event["id"], **details))


def cancel(state, event, item, reason, **evidence):
    if item.get("bridge_parent"):
        item.setdefault("bridge_cancel", reason)
        return
    item.update(state="CANCELLED", closed_at=event["at"], close_reason=reason)
    record(state, event, reason, item["etf"])
    execution_change(event, "CANCELLED", item, reason=reason, trigger_reason=item.get("reason"),
                     remaining=item.get("remaining"), retries=item.get("retries"), **evidence)


def allocate(state, event):
    if state["paused"] or not state["queue"]:
        return
    cap = decimal(state["capital"])
    limit, ratio = CAPS[state["regime"]]
    single = D(".25")
    if "strategy_policy" in state:
        cap_rule = state["strategy_policy"]["caps"][state["regime"]]
        limit,ratio,single = cap_rule["slots"], D(cap_rule["total"]), D(cap_rule["single"])
    pending = [o for o in state["orders"] if o["action"] == "BUY" and o["state"] == "PENDING"]
    # v225: cycles opened under the red light before the switch are never followed live, so they hold no live slot.
    exclude_red = exits.is_v225(state.get("strategy_revision"))
    counted = [p for p in state["positions"].values() if not (exclude_red and p.get("sys_risk_at_open") is True)]
    occupied = {p["sector"] for p in counted}
    occupied.update(o["candidate"]["sector"] for o in pending)
    reserved = sum(decimal(o["budget"]) for o in pending)
    used = sum(decimal(lot["basis"]) for p in counted for lot in p["book"]["lots"])
    count = len(counted) + len(pending)
    while state["queue"]:
        candidate = state["queue"][0]
        code = candidate["etf"]
        if moment(event["at"]).date() != moment(candidate["at"]).date() or moment(event["at"]).time() >= time(
            14, 55
        ):
            state["queue"].pop(0)
            record(state, event, "SKIP_ENTRY_CUTOFF", code)
            continue
        if candidate["sector"] in occupied:
            state["queue"].pop(0)
            record(state, event, "SECTOR_OCCUPIED", code)
            continue
        room = cap * ratio - used - reserved
        budget = min(cap * ratio / limit, cap * single, room, decimal(state["cash"]) - reserved)
        if "_comparisons" in event:
            def allocation(table):
                c = table[state["regime"]]
                available = cap*D(c["total"])-used-reserved
                amount = min(cap*D(c["total"])/c["slots"],cap*D(c["single"]),available,
                             decimal(state["cash"])-reserved)
                if count>=c["slots"] or available<cap*D(".10") or amount<=0:
                    return "WAIT" if pending else "BLOCK"
                return str(amount.quantize(D(".01"),rounding="ROUND_DOWN"))
            shadow.observe(state,event,code,"LIMIT_"+state["regime"],"caps",
                           dict(used=str(used),reserved=str(reserved),occupied=count),allocation)
        if count >= limit or room < cap * D(".10") or budget <= 0:
            # Only a pending reservation can release quota to the next rank of this round.
            if pending:
                return
            for row in state["queue"]:
                record(state, event, "SKIP_ACCOUNT_LIMIT", row["etf"])
            state["queue"].clear()
            return
        state["queue"].pop(0)
        booked = budget.quantize(D(".01"), rounding="ROUND_DOWN")
        item = order(
            state, event, code, "BUY", "REPORT_ENTRY", candidate=candidate, budget=str(booked), retries=0
        )
        if state.get("strategy_revision"):
            item["strategy_revision"] = deepcopy(state["strategy_revision"])
        if event["kind"] != "report":
            execution_change(event, "PROMOTED", item, reason="CAPACITY_AVAILABLE",
                             buy_priority=candidate.get("entry_rank"))
        pending.append(item)
        occupied.add(candidate["sector"])
        count += 1
        reserved += booked


def request_sale(state, event, code, reason, price, **trigger):
    if moment(event["at"]).time() >= time(14, 56, 30):
        record(state, event, "SKIP_SELL_CUTOFF", code)
        return
    record_admitted_sale(state, event, code, reason, price, **trigger)


def record_admitted_sale(state, event, code, reason, price, *, overlay=None):
    """Persist a strategy intent. A later eligible quote drives execution."""
    pos = state["positions"][code]
    action = "REDUCE" if reason in ("TARGET_PROFIT_REDUCE", "AI_FIRST_WEAK_REDUCE") else "EXIT"
    existing = active(state, code)
    if existing:
        if existing["action"] == "EXIT" or action == "REDUCE":
            return
        cancel(state, event, existing, "SUPERSEDED", replacing_reason=reason)
        if existing.get("bridge_parent"):
            if existing.get("replacement_reason") != reason or "replacement_signal" not in existing:
                existing["replacement_reason"] = reason
                existing["replacement_signal"] = {
                    "event": {key: event[key] for key in ("id", "kind", "at", "data_at")},
                    "price": str(price) if price is not None else None,
                }
            return
    quantity = shares(pos["book"])
    if action == "REDUCE":
        quantity = floor_lot(D(quantity) / 2, 100)
    if quantity == 0:
        record(state, event, "BELOW_TRADING_UNIT", code)
        return
    item = order(
        state,
        event,
        code,
        action,
        reason,
        target=quantity,
        remaining=quantity,
        trigger_price=str(price) if price is not None else None,
    )
    if event["kind"] == "report":
        item["report_id"] = event["id"]
    if v221_position(pos):
        # Which line set triggered the intent; overlay sales also name their RED event.
        item["trigger_lines"] = "OVERLAY" if overlay else "BASE"
        if overlay:
            item["sys_risk_event"] = (state.get("sys_risk") or {}).get("id")
        if reason == "TARGET_PROFIT_REDUCE":
            item["trigger_target"] = (overlay or pos["lines"])["target"]
    if reason == "STOP_LOSS_HIT" and pos.get("strategy_revision"):
        trigger_date = moment(event["at"]).date().isoformat()
        item["stop_triggered_date"] = trigger_date
        state["stopped"][code] = trigger_date
        state.get("stop_settlements", {}).pop(code, None)
    return item


def allows_reentry(state, event, row, signal, calendar):
    mode = state.get("strategy_policy",{}).get("cooldown")
    if mode == "STRICT_SAME_DAY":
        return False
    if mode == "DISABLED":
        return True
    if mode == "EXEMPT_NEW_STRENGTHEN":
        return (signal.get("phase") in ("NEW","STRENGTHEN") and row.get("explicit_selection") is True
                and not signal.get("duplicate_evidence") and bool(signal.get("evidence_key")))
    settlement = state.get("stop_settlements", {}).get(row["etf"])
    if not state.get("strategy_revision") or not settlement or calendar is None:
        return False
    close = moment(settlement["closed_at"])
    previous = next((d for d in reversed(calendar.days) if d < close.date()), None)
    key = signal.get("evidence_key")
    return bool(previous and settlement["stop_triggered_date"] == previous.isoformat()
                and close.date() == moment(event["at"]).date()
                and settlement["fee_basis"] == "NET" and settlement["fee_version"]
                and decimal(settlement["realized_pnl"]) >= 0 and settlement["sector"] == row["sector"]
                and signal.get("phase") in ("NEW", "STRENGTHEN") and row.get("explicit_selection") is True
                and not signal.get("duplicate_evidence") and isinstance(key, str) and key
                and settlement["evidence_keys"] and key not in settlement["evidence_keys"]
                and signal.get("data_as_of")
                and close < moment(signal["data_as_of"]) <= moment(event["data_at"]) <= moment(event["at"]))


def _report_quote_clock(state, at):
    """Clock for report-time quote checks: market frames committed while the report was being published count."""
    report_at = moment(at)
    last = moment(state["last_event_at"]) if state.get("last_event_at") else None
    if last is not None and last.date() == report_at.date() and last > report_at:
        return state["last_event_at"]
    return at


def weak_v221(state, event, code, pos, day):
    """v221 AI WEAK: T+0 lock and the 09:35 round never count; other rounds need a price check.

    Only a WEAK that would add today to weak_days or admit a sale is checked; a block never
    clears earlier weak days, so a later round of the same day can still confirm.
    """
    if sale_locked_today(pos["book"], moment(event["at"]).date()):
        record(state, event, "SKIP_WEAK_T0_LOCKED", code)
        return
    weak = state.get("strategy_policy",{}).get("weak",{})
    if "_comparisons" in event:
        def confirmation(w):
            if event["slot"]=="09:35" and w["skip_morning"]:
                return "SKIP_WEAK_MORNING_SLOT"
            return exits.weak_confirmation(state["quotes"].get(code),_report_quote_clock(state,event["at"]),
                    polled_at=pos.get("quote_polled_at"),paused=bool(state["paused"]),
                    check_price=w["check_price"]) or "CONFIRMED"
        shadow.observe(state,event,code,"WEAK_CONFIRMATION_HOLD","weak",dict(quote=state["quotes"].get(code),
                       slot=event["slot"]),confirmation,lambda x:x["check_price"] or x["skip_morning"])
    if event["slot"] == "09:35" and weak.get("skip_morning",True):
        record(state, event, "SKIP_WEAK_MORNING_SLOT", code)
        return
    new_day = day not in pos["weak_days"]
    count = len(pos["weak_days"]) + new_day
    reason = "AI_WEAK_CROSS_DAY_2" if count >= 2 else None if pos["reduced"] else "AI_FIRST_WEAK_REDUCE"
    existing = active(state, code)
    if reason and existing and (existing["action"] == "EXIT" or reason == "AI_FIRST_WEAK_REDUCE"):
        reason = None  # record_admitted_sale would keep the active order unchanged
    if not new_day and not reason:
        return
    q = state["quotes"].get(code)
    diagnostics = {}
    blocked = exits.weak_confirmation(q, _report_quote_clock(state, event["at"]),
                                      polled_at=pos.get("quote_polled_at"),
                                      paused=bool(state["paused"]), diagnostics=diagnostics,
                                      check_price=weak.get("check_price",True))
    if blocked:
        record(state, event, blocked, code, **diagnostics)
        return
    if new_day:
        pos["weak_days"].append(day)
    if reason:
        request_sale(state, event, code, reason, q["price_cny"])


def sector_leaders(state, event):
    """One report per event. Keep sector submission order for tied priorities."""
    groups = {}
    for row in event["choices"]:
        groups.setdefault(row["sector"], []).append(row)

    def rank(row):
        # Exposure may carry more digits than the default Decimal context.
        return (D(row.get("exposure") or "0").copy_negate(),
                decimal(row.get("turnover") or "0").copy_negate(), row["etf"])

    for rows in groups.values():
        first, *others = sorted(rows, key=rank)
        for row in others:
            record(state, event, "SECTOR_LOWER_RANK", row["etf"])
        yield first


def report(state, event, calendar=None):
    if event["regime"] not in CAPS:
        raise ValueError("unknown market regime")
    state["regime"] = event["regime"]
    day = moment(event["at"]).date().isoformat()
    signals = event["sectors"]
    for code, pos in state["positions"].items():
        signal = signals.get(pos["sector"], {})
        direction = signal.get("state", "UNKNOWN")
        evidence = signal.get("evidence_key")
        if pos.get("strategy_revision") and evidence and evidence not in pos["evidence_keys"]:
            pos["evidence_keys"].append(evidence)
        state["latest_direction"][code] = [day, direction, signal.get("duplicate_evidence", False)]
        if event["slot"] == "09:35":
            state["morning"][code] = [day, direction, event["at"]]
        if v221_position(pos):
            if direction == "WEAK":
                weak_v221(state, event, code, pos, day)
                continue
            if direction == "UP" and event["slot"] == "09:35":
                direction = "HOLD"  # the 09:35 five-minute pulse neither counts nor clears weak days
            if direction == "HOLD" and v222_position(pos):
                policy = state.get("strategy_policy",{}).get("weak",pos["strategy_revision"]["weak_policy"])
                if pos["weak_days"] and not signal.get("duplicate_evidence") and "_comparisons" in event:
                    def repair(w):
                        if event["slot"] not in w["late_repair_slots"]:
                            return "KEEP"
                        ok = exits.late_repair_confirmed(state["quotes"].get(code),
                            _report_quote_clock(state,event["at"]),polled_at=pos.get("quote_polled_at"),
                            paused=bool(state["paused"]),
                            require_vwap_and_prev_close=w["repair_requires_vwap_and_prev_close"])
                        return "CLEAR" if ok else "KEEP"
                    shadow.observe(state,event,code,"WEAK_CONFIRMATION_HOLD","weak",
                        dict(quote=state["quotes"].get(code),slot=event["slot"]),repair,
                        lambda w:bool(w["late_repair_slots"]))
                if (pos["weak_days"] and not signal.get("duplicate_evidence")
                        and event["slot"] in policy["late_repair_slots"]
                        and exits.late_repair_confirmed(
                            state["quotes"].get(code), _report_quote_clock(state, event["at"]),
                            polled_at=pos.get("quote_polled_at"),
                            paused=bool(state["paused"]),
                            require_vwap_and_prev_close=policy["repair_requires_vwap_and_prev_close"])):
                    pos["weak_days"] = []  # v222: a confirmed late repair clears earlier weak days
                    record(state, event, "WEAK_CLEARED_LATE_REPAIR", code)
        if direction == "UP" and not signal.get("duplicate_evidence"):
            pos["weak_days"] = []
        if direction == "WEAK" and day not in pos["weak_days"]:
            pos["weak_days"].append(day)
        reason = None
        if direction == "EXIT":
            reason = "AI_RETREAT"
        elif direction == "WEAK":
            if len(pos["weak_days"]) >= 2:
                reason = "AI_WEAK_CROSS_DAY_2"
            elif not pos["reduced"]:
                reason = "AI_FIRST_WEAK_REDUCE"
        if reason:
            request_sale(state, event, code, reason, (state["quotes"].get(code) or {}).get("price_cny"))
    for o in state["orders"]:
        if (
            o["state"] == "PENDING"
            and o["action"] == "BUY"
            and signals.get(o["candidate"]["sector"], {}).get("state") in ("WEAK", "EXIT")
        ):
            cancel(state, event, o, "ENTRY_WITHDRAWN", direction=signals[o["candidate"]["sector"]]["state"])
    for old in state["queue"]:
        record(state, event, "SUPERSEDED_REPORT", old["etf"])
    state["queue"] = []
    rows = list(sector_leaders(state, event))
    selected = {c["sector"] for c in rows}
    ranks = {sid: s.get("buy_priority") for sid, s in signals.items() if sid in selected}
    counts = Counter(v for v in ranks.values() if type(v) is int and v > 0)
    priority = lambda r: ranks.get(r["sector"])

    def key(row):
        v = priority(row)
        return (0, v) if type(v) is int and v > 0 and counts[v] == 1 else (1, 0)

    seen = set()
    for row in sorted(rows, key=key):
        code = row["etf"]
        if code in seen:
            continue
        reason = None
        signal = signals.get(row["sector"], {})
        policy = state.get("strategy_policy",{})
        revision = state.get("strategy_revision")
        if policy:
            revision = dict(revision,chase_guard=policy["chase_guard"])
        limit, gain = exits.chase_gain(revision, state["regime"],
                                       row.get("reference_price"), row.get("prev_close"))
        high_limit, high_gain, day_high = exits.chase_high(
            revision, state["regime"], row.get("reference_price"), row.get("day_high"),
            row.get("prev_close"))
        shadow.entry(state,event,code,row.get("reference_price"),row.get("prev_close"),
                     row.get("day_high"),row.get("daily_trend") or {})
        if state["stopped"].get(code)==day and "_comparisons" in event:
            def cooldown(mode):
                alt = dict(state,strategy_policy=dict(policy,cooldown=mode))
                return "PASS" if allows_reentry(alt,event,row,signal,calendar) else "BLOCK"
            shadow.observe(state,event,code,"STOP_COOLDOWN_TODAY","cooldown",dict(signal=signal),cooldown,
                           lambda x:x!="DISABLED")
        if signal.get("state") != "UP":
            reason = "SKIP_DIRECTION"
        elif row["verified"] is not True or not row.get("limit_ratio") or decimal(row["limit_ratio"]) <= 0:
            reason = "SKIP_UNVERIFIED"
        elif (state.get("strategy_revision") and row.get("atr") is None
              and decimal(row["limit_ratio"]) not in (D(".10"), D(".20"))):
            reason = "SKIP_UNCONFIGURED_ATR_FALLBACK"
        elif (
            not D(".15") <= D(row.get("exposure") or "0") <= 1
            or decimal(row.get("turnover") or "0") < 5000000
            or decimal(row.get("reference_price") or "0") <= 0
        ):
            reason = "SKIP_ENTRY_FACTS"
        elif (v221_account(state) and policy.get("range_ma20",True) and state["regime"] == "RANGE_ROTATION"
              and (row.get("daily_trend") or {}).get("status") == "READY"
              and not (row["daily_trend"]["above"] is True and row["daily_trend"]["slope_nonnegative"] is True)):
            reason = "SKIP_NON_BULLISH_DAILY_IN_RANGE"
        elif limit is not None and gain is not None and gain >= limit:
            reason = "SKIP_CHASE_DAY_GAIN"
        elif high_limit is not None and high_gain is not None and high_gain >= high_limit:
            reason = "SKIP_CHASE_DAY_HIGH"
        elif code in state["positions"] or active(state, code):
            reason = "SKIP_ACTIVE"
        elif code in state["closed"] and moment(event["data_at"]) < moment(state["closed"][code]):
            reason = "SKIP_STALE_REPORT"
        elif state["stopped"].get(code) == day and not allows_reentry(state, event, row, signal, calendar):
            reason = "SKIP_STOPPED_TODAY"
        elif state["paused"]:
            reason = "SKIP_FEED_PAUSED"
        if reason:
            record(state, event, reason, code)
            if reason == "SKIP_CHASE_DAY_GAIN":
                state["audit"][-1].update(chase_evidence(state, event["at"], limit, gain))
            elif reason == "SKIP_CHASE_DAY_HIGH":
                state["audit"][-1].update(chase_evidence(state, event["at"], high_limit, high_gain, high=day_high))
                if gain is not None:
                    state["audit"][-1]["day_gain"] = exits.stored_decimal(gain)
            continue
        if limit is not None and gain is None:
            record(state, event, "CHASE_GAIN_UNKNOWN", code)
        if high_limit is not None and high_gain is None:
            record(state, event, "CHASE_HIGH_UNKNOWN", code)
        late = False
        if v221_account(state):
            if (policy.get("range_ma20",True) and state["regime"] == "RANGE_ROTATION"
                    and (row.get("daily_trend") or {}).get("status") != "READY"):
                record(state, event, "DAILY_TREND_UNKNOWN", code)
            if red(state, event["at"]):
                if event["slot"] not in state["strategy_revision"]["sys_risk"]["late_slots"]:
                    record(state, event, "SKIP_INTRADAY_SYS_RISK", code)
                    continue
                late = True
        if key(row)[0]:
            record(state, event, "BUY_PRIORITY_FALLBACK", code)
        seen.add(code)
        candidate = dict(row, at=event["at"], report_id=event["id"], data_at=event["data_at"],
                         entry_rank=len(state["queue"]) + 1)
        if v221_account(state):
            candidate["slot"] = event["slot"]
            if late:
                candidate["fast_exit"] = True
        if state.get("strategy_revision"):
            candidate["entry_evidence_key"] = signal.get("evidence_key")
            if state["stopped"].get(code) == day:
                if code in state.get("stop_settlements",{}) and signal.get("evidence_key"):
                    state["stop_settlements"][code]["evidence_keys"].append(signal["evidence_key"])
                record(state, event, "STOP_COOLDOWN_EXEMPT", code)
        state["queue"].append(candidate)
    allocate(state, event)


def book_covered(event, item):
    # Older events omit the plan. New snapshots always carry the frozen order IDs.
    planned = event.get("depth_order_ids")
    return planned is None or item["id"] in planned


def retry_book(state, event, item, block):
    if item.get("checked") and moment(event["at"]) < moment(item["checked"]) + timedelta(seconds=5):
        return
    item["last_block"] = block
    if item["retries"] >= 3:
        q = event.get("quote") or {}
        cancel(state, event, item, "SKIP_THIN_BOOK", block=block, bid=q.get("bid1_cny"),
               ask=q.get("ask1_cny"), ask_depth_cny=q.get("ask1_depth_cny"), data_at=q.get("observed_at"))
        return
    item.update(retries=item["retries"] + 1, checked=event["at"])


def buy_quote(state, event, o, q, calendar, dispatch=None):
    clock = moment(q["observed_at"])
    c = o["candidate"]
    code = o["etf"]
    if moment(event["at"]).time() >= time(14, 55) or clock.date() != moment(c["at"]).date():
        cancel(state, event, o, "SKIP_ENTRY_CUTOFF")
        return
    if state["paused"] or clock < moment(o["at"]):
        return
    if q.get("entry_paused"):
        o["was_paused"] = True
        o["last_block"] = q.get("entry_pause_reason") or "PRODUCT_REVIEW_REQUIRED"
        return
    if o.get("checked") and moment(event["at"]) < moment(o["checked"]) + timedelta(seconds=5):
        return
    if v221_account(state) and red(state, event["at"]):
        # The light may have turned RED after the order was queued: refuse the fill outside the late slots.
        late = (((o.get("strategy_revision") or state.get("strategy_revision") or {}).get("sys_risk")) or {}).get(
            "late_slots", ())
        if c.get("slot") not in late:
            cancel(state, event, o, "SKIP_INTRADAY_SYS_RISK")
            return
    price = decimal(q["price_cny"])
    basis = (
        decimal(c["atr"]) if c.get("atr") is not None else decimal(state["parameters"][state["regime"]][0][1])
    )
    revision = o.get("strategy_revision")
    if revision:
        basis = exits.effective_atr(state["regime"], c.get("atr"), c["limit_ratio"], revision)
        o.update(effective_atr=str(basis), atr_source="MEASURED" if c.get("atr") is not None else "REGIME_DEFAULT")
    ref = decimal(c["reference_price"])
    policy = o.get("strategy_policy",{})
    band = policy.get("band",{})
    low = ref * (1 - D(band.get("lower",".25")) * basis)
    high = ref * (1 + D(band.get("upper",".35")) * basis)
    if policy:
        revision = dict(revision,chase_guard=policy["chase_guard"])
    if "_comparisons" in event:
        shadow.entry(state,event,code,q["price_cny"],q.get("prev_close"),q.get("high_cny"))
        def inside(b):
            return "PASS" if not b["enabled"] or (ref*(1-D(b["lower"])*basis) <= price
                    <= ref*(1+D(b["upper"])*basis)) else "BLOCK"
        shadow.observe(state,event,code,"PRICE_DEVIATION_CANCEL","band",
                       dict(price=str(price),ref=str(ref),basis=str(basis)),inside,lambda x:x["enabled"])
    if band.get("enabled",True) and not low <= price <= high:
        if policy:
            o["band"] = dict(low=str(low),high=str(high),last_price=str(price),ref=str(ref),basis=str(basis))
        cancel(state, event, o, "SKIP_PRICE_DEVIATION", last_price=str(price), low=str(low), high=str(high))
        return
    # v223: the price may have run on since the report; the guard is checked again on the fill quote.
    limit, gain = exits.chase_gain(revision, state["regime"], q["price_cny"], q.get("prev_close"))
    if limit is not None and gain is not None and gain >= limit:
        o["chase_guard"] = dict(chase_evidence(state, event["at"], limit, gain), last_price=str(price),
                                prev_close=str(q["prev_close"]))
        cancel(state, event, o, "SKIP_CHASE_DAY_GAIN", **o["chase_guard"])
        return
    # v224: the same check on the day's high, so a pull-back after a spike does not reopen the entry.
    high_limit, high_gain, day_high = exits.chase_high(revision, state["regime"], q["price_cny"], q.get("high_cny"),
                                                       q.get("prev_close"))
    if high_limit is not None and high_gain is not None and high_gain >= high_limit:
        o["chase_guard"] = dict(chase_evidence(state, event["at"], high_limit, high_gain, high=day_high),
                                last_price=str(price), prev_close=str(q["prev_close"]))
        cancel(state, event, o, "SKIP_CHASE_DAY_HIGH", **o["chase_guard"])
        return
    if not book_covered(event, o):
        return
    ask, bid = (decimal(q.get(k) or "0") for k in ("ask1_cny", "bid1_cny"))
    if q["tradeable"] and ask <= 0 < bid:
        cancel(state, event, o, "SKIP_LIMIT_UP")
        return
    if not q["tradeable"]:
        block = "HALTED"
    elif min(ask, bid) <= 0:
        block = "MISSING_BOOK"
    elif bid > ask:
        block = "CROSSED_BOOK"
    elif (ask - bid) / ((ask + bid) / 2) > MAX_BOOK_SPREAD:
        block = "SPREAD_TOO_WIDE"
    elif decimal(q.get("ask1_depth_cny") or "0") < MIN_ASK_DEPTH_CNY:
        block = "ASK_DEPTH_TOO_LOW"
    else:
        block = None
    if block:
        retry_book(state, event, o, block)
        return
    rules = execution_rules(state, o)
    quantity = affordable(decimal(o["budget"]), rules, ask, 100)
    if quantity == 0:
        cancel(state, event, o, "BELOW_TRADING_UNIT")
        return
    day = clock.date()
    next_day = calendar.next(day)
    if next_day is None:
        cancel(state, event, o, "NEXT_TRADING_DAY_UNKNOWN")
        return
    if dispatch is not None:
        dispatch(state, event, o, q, quantity, next_day)
        return
    book_buy_fill(state, event, o, q, quantity, ask, day, next_day)


def book_buy_fill(state, event, o, q, quantity, ask, day, next_day, *, actual=None):
    c, code = o["candidate"], o["etf"]
    revision = o.get("strategy_revision")
    rules = execution_rules(state, o)
    p = exits.open_position(
        str(ask), day.isoformat(), state["regime"], c.get("atr"), c["limit_ratio"], state["parameters"],
        revision=revision,
    )
    if "parameters_version" in state:
        p["parameters_version"] = state["parameters_version"]
    if revision:
        p["evidence_keys"] = [c["entry_evidence_key"]] if c.get("entry_evidence_key") else []
        p["atr_facts"] = c.get("atr_facts", {"atr20": c.get("atr"),
                              "atr_reason": "MEASURED" if c.get("atr") is not None else "NO_MEASURED_ATR"})
    book = new_book(rules)
    book["cash"] = state["cash"]
    result = buy(book, rules, quantity, ask, day, next_day, actual=actual)
    state["cash"] = book.pop("cash")
    p.update(book=book, sector=c["sector"])
    if o.get("policy_version"):
        p.update(policy_version=o["policy_version"],strategy_policy=deepcopy(o["strategy_policy"]))
    if v221_account(state):
        flagged = c.get("fast_exit") is True or red(state, event["at"])
        p.update(fast_exit=flagged, sys_risk_at_open=flagged)
    if "fee_version" in o:
        p.update(fee_binding(rules, o["fee_unit"]))
    state["positions"][code] = p
    finish(state, event, o, result, q)


def finish(state, event, o, result, q):
    fill = dict(
        result,
        order_id=o["id"],
        action=o["action"],
        etf=o["etf"],
        at=event["at"],
        data_at=q["observed_at"],
        bid=q.get("bid1_cny"),
        ask=q.get("ask1_cny"),
        bid_depth_cny=q.get("bid1_depth_cny"),
        ask_depth_cny=q.get("ask1_depth_cny"),
    )
    source = o if "fee_version" in o else state["positions"][o["etf"]]
    if "fee_version" in source:
        fill.update(fee_version=source["fee_version"], fee_basis=source["fee_basis"])
    state["fills"].append(fill)
    state["positions"][o["etf"]]["book"]["fills"].append(fill)
    if o.get("remaining", 0) == 0:
        o.update(state="FILLED", closed_at=event["at"])
    details = {}
    if o["action"] == "BUY" and state["positions"][o["etf"]].get("sys_risk_at_open") is True:
        # Opened under the intraday RED light: the notice says the live follower does not follow it.
        details["sys_risk_at_open"] = True
    execution_change(event, "FILL", o, reason=o["reason"], price=fill["price"], quantity=fill["quantity"],
                     amount=fill["amount"], fee=fill["fee"], data_at=fill["data_at"],
                     remaining=o.get("remaining", 0), trigger_price=o.get("trigger_price"),
                     bid=fill["bid"], ask=fill["ask"], ask_depth_cny=fill["ask_depth_cny"], **details)


def sale_locked_today(book, day):
    """Skip a book only if every remaining lot has a confirmed later sell date."""
    dates = [lot.get("sellable_from") for lot in book["lots"] if lot["remaining"] > 0]
    try:
        return bool(dates) and all(date.fromisoformat(value) > day for value in dates)
    except (TypeError, ValueError):
        return False


def sell_quote(state, event, o, q, dispatch=None):
    code = o["etf"]
    pos = state["positions"][code]
    clock = moment(q["observed_at"])
    if moment(event["at"]).time() >= time(14, 57):
        return
    book_at = moment(q.get("book_observed_at", event["at"]))
    if book_at < moment(o["at"]) or (o.get("bridge_terminal_at") and book_at < moment(o["bridge_terminal_at"])):
        return
    day = clock.date()
    review_from = o.get("bridge_review_from") or moment(o["at"]).date().isoformat()
    if review_from < day.isoformat() and o.get("reviewed_day") != day.isoformat():
        morning = state["morning"].get(code)
        decision = exits.overnight(
            o,
            pos,
            q,
            morning[1]
            if morning and morning[0] == day.isoformat() and moment(morning[2]).time() <= time(9, 50)
            and (not pos.get("strategy_revision") or moment(morning[2]) <= moment(event["at"]))
            else None,
            received_at=event["at"],
        )
        if decision == "WAIT":
            return
        if decision == "CANCEL":
            cancel(state, event, o, "OVERNIGHT_REVIEW_CANCELLED")
            if o["reason"] == "STOP_LOSS_HIT":
                pos.update(
                    cancelled_stop=True,
                    stop_loss_price=exits.stored_decimal(
                        max(decimal(pos["stop_loss_price"]), decimal(pos["cost"]) * D(".995"))
                    ),
                )
            elif not v221_position(pos):
                # v221 keeps the trailing line the base lines already armed (section 5.5).
                pos["trailing_price"] = None
            return
        o["reviewed_day"] = day.isoformat()
    book = pos["book"]
    if sale_locked_today(book, day):
        o["last_block"] = "WAIT_T1"
        return
    bid = decimal(q.get("bid1_cny") or "0")
    if not q["tradeable"] or bid <= 0:
        o["last_block"] = "WAIT_BID" if q["tradeable"] else "HALTED"
        return
    if not book_covered(event, o):
        return
    n = min(o["remaining"], sum(lot["remaining"] for lot in eligible_lots(book, day)))
    if not n:
        o["last_block"] = "WAIT_T1"
        return
    if dispatch is not None:
        dispatch(state, event, o, q, n, None)
        return
    book_sell_fill(state, event, o, q, n, bid, day)


def book_sell_fill(state, event, o, q, n, bid, day, *, actual=None):
    code = o["etf"]
    pos = state["positions"][code]
    book = pos["book"]
    rules = execution_rules(state, pos)
    book["cash"] = state["cash"]
    earlier = [f for f in book["fills"] if f.get("order_id") == o["id"]] if pos.get("fee_unit") == "ORDER" else []
    result = sell(book, rules, n, bid, day, previous_amount=sum(decimal(f["amount"]) for f in earlier),
                  previous_fee=sum(decimal(f["fee"]) for f in earlier), actual=actual)
    state["cash"] = book.pop("cash")
    o["remaining"] -= n
    finish(state, event, o, result, q)
    if o["action"] == "REDUCE":
        pos["reduced"] = True
        if o["reason"] == "TARGET_PROFIT_REDUCE":
            pos["target_filled"] = True
            exits.arm(pos, D("1.006"))
            if v221_position(pos):
                pos["trailing_price"] = exits.stored_decimal(
                    max(decimal(pos["trailing_price"] or "0"), exits.trailing(pos)))
    if not shares(book):
        state["closed"][code] = event["at"]
        if o["reason"] == "STOP_LOSS_HIT":
            state["stopped"][code] = day.isoformat()
            if pos.get("strategy_revision"):
                settlement = dict(stop_triggered_date=o["stop_triggered_date"], triggered_at=o["at"],
                                  order_id=o["id"], closed_at=event["at"], sector=pos["sector"],
                                  realized_pnl=book["realized"], fee_basis=pos.get("fee_basis", "GROSS"),
                                  fee_version=pos.get("fee_version"), evidence_keys=list(pos["evidence_keys"]))
                pos["stop_settlement"] = dict(settlement, evidence_keys=list(settlement["evidence_keys"]))
                state.setdefault("stop_settlements", {})[code] = settlement
        state["closed_cycles"].append(dict(pos, etf=code, closed_at=event["at"]))
        del state["positions"][code]


def quote(state, event, calendar, dispatch=None):
    code = event["etf"]
    if code not in state["positions"] and active(state, code) is None:
        return
    q = event["quote"]
    clock = moment(q["observed_at"])
    if (
        not calendar.legal(clock)
        or clock.date() != moment(event["at"]).date()
        or clock > moment(event["at"])
        or decimal(q["price_cny"]) <= 0
    ):
        record(state, event, "SKIP_INVALID_QUOTE", code)
        return
    held = state["positions"].get(code)
    if held is not None and v221_position(held):
        # Poll clock for the v221 WEAK freshness check (section 6.5): every successful frame that
        # carries this ETF as tradeable refreshes it, even when no new trade advanced observed_at.
        held["quote_polled_at"] = event["at"] if q.get("tradeable") is True else None
    previous = state["quotes"].get(code)
    if previous:
        prior = moment(previous["observed_at"])
        if clock < prior or (
            clock == prior
            and (
                not q.get("book_observed_at")
                or moment(q["book_observed_at"])
                <= moment(previous.get("book_observed_at") or previous["observed_at"])
            )
        ):
            o = active(state, code)
            if event["kind"] == "snapshot" and o and o["action"] == "BUY":
                if q.get("entry_paused"):
                    o["was_paused"] = True
                    o["last_block"] = q.get("entry_pause_reason") or "PRODUCT_REVIEW_REQUIRED"
                    return
                # A repeated source timestamp is still a scheduled book check.
                # Only an identical confirmed book may be reused for execution.
                fields = ("observed_at", "book_observed_at", "price_cny", "tradeable",
                          "bid1_cny", "ask1_cny", "ask1_depth_cny")
                if (
                    clock >= moment(o["at"])
                    and q.get("book_observed_at")
                    and all(q.get(k) == previous.get(k) for k in fields)
                ):
                    buy_quote(state, event, o, q, calendar, dispatch)
                elif book_covered(event, o):
                    retry_book(state, event, o, "STALE_BOOK")
                allocate(state, event)
            elif (event["kind"] == "snapshot" and o and o["action"] != "BUY" and code in state["positions"]
                  and clock == prior and q["tradeable"] and sale_locked_today(state["positions"][code]["book"], clock.date())):
                # A skipped book cannot advance the source clock or clear an old WAIT_BID.
                o["last_block"] = "WAIT_T1"
            return
    state["quotes"][code] = q
    o = active(state, code)
    if o and o["action"] == "BUY":
        buy_quote(state, event, o, q, calendar, dispatch)
        allocate(state, event)
        return
    if code not in state["positions"]:
        return
    if not q["tradeable"]:
        if o:
            o["last_block"] = "HALTED"
        return
    if o and o["action"] == "EXIT":
        sell_quote(state, event, o, q, dispatch)
        allocate(state, event)
        return
    pos = state["positions"][code]
    if (
        o
        and o["reason"] == "TARGET_PROFIT_REDUCE"
        and moment(o["at"]).date() < clock.date()
        and clock.time() >= time(9, 40)
        and o.get("reviewed_day") != clock.date().isoformat()
    ):
        if exits.overnight(o, pos, q, None) == "CANCEL":
            cancel(state, event, o, "OVERNIGHT_REVIEW_CANCELLED")
            if not v221_position(pos):
                pos["trailing_price"] = None
    held = sum(moment(pos["day"] + "T00:00:00+08:00").date() < d <= clock.date() for d in calendar.days)
    fresh = state["latest_direction"].get(code) == [clock.date().isoformat(), "UP", False]
    reason = exits.on_price(pos, q, held, fresh_up=fresh)
    if reason:
        request_sale(state, event, code, reason, q["price_cny"])
    elif (v221_position(pos) and red(state, event["at"])
          and not sale_locked_today(pos["book"], clock.date())):
        lines = exits.overlay_lines(pos, state["parameters"])
        reason = exits.overlay_reason(pos, q, lines)
        if reason:
            shadow.observe(state,event,code,"RED_OVERLAY_SELL","red_overlay",
                           dict(price=q["price_cny"],lines=lines),lambda x:reason if x else "HOLD")
        if reason and state.get("strategy_policy",{}).get("red_overlay",True):
            request_sale(state, event, code, reason, q["price_cny"], overlay=lines)
    o = active(state, code)
    if o:
        sell_quote(state, event, o, q, dispatch)
    allocate(state, event)


SYS_RISK_STATES = ("NORMAL", "RED", "DATA_STALE_SILENT")


def sys_risk(state, event):
    """Apply one intraday systemic-risk state change (section 5.3/5.6). v221 accounts only."""
    if not v221_account(state):
        raise ValueError("sys_risk events require a v221 strategy revision")
    if event.get("state") not in SYS_RISK_STATES or event.get("trigger") not in (None, "A", "B", "AB"):
        raise ValueError("invalid sys_risk state")
    if event["trade_date"] != moment(event["at"]).date().isoformat():
        raise ValueError("sys_risk event belongs to another trading day")
    if (event["state"] == "RED") != (event["trigger"] is not None and event.get("lit_at") is not None):
        raise ValueError("RED requires a trigger and lit_at")
    lit = event["state"] == "RED" and not red(state, event["at"])
    state["sys_risk"] = {k: event.get(k) for k in ("id", "at", "data_at", "trade_date", "state", "trigger",
                                                    "lit_at", "metrics")}
    record(state, event, "SYS_RISK_" + event["state"])
    if not lit:
        return
    params = state["strategy_revision"]["sys_risk"]
    late_clock = moment(event["at"]).time() >= time(14, 5)
    late_slots = params["late_slots"]
    for item in state["orders"]:
        if item["action"] != "BUY" or item["state"] != "PENDING":
            continue
        if late_clock and (item.get("candidate") or {}).get("slot") in late_slots:
            item["candidate"]["fast_exit"] = True
            continue
        cancel(state, event, item, "SKIP_INTRADAY_SYS_RISK")
    kept = []
    for row in state["queue"]:
        if late_clock and row.get("slot") in late_slots:
            row["fast_exit"] = True
            kept.append(row)
        else:
            record(state, event, "SKIP_INTRADAY_SYS_RISK", row["etf"])
    state["queue"] = kept


def switch_revision(state, event):
    """Switch the account to a newer validated revision before the day's premarket (section 4.1)."""
    target = event["revision"]
    current = state.get("strategy_revision")
    if not current or not exits.revision_upgrade_allowed(current, target):
        raise ValueError("strategy revision switch is not an allowed upgrade")
    if moment(event["at"]).time() >= time(9, 30):
        raise ValueError("strategy revision switches before the open")
    if state["queue"] or any(o["action"] == "BUY" and o["state"] == "PENDING" for o in state["orders"]):
        raise ValueError("strategy revision switch requires no pending buys")
    state["strategy_revision"] = deepcopy(target)
    state.setdefault("revision_history", []).append(
        dict(id=target["id"], previous=current["id"], effective_at=event["at"], sha256=fingerprint(target)))
    record(state, event, "STRATEGY_REVISION_SWITCHED")
