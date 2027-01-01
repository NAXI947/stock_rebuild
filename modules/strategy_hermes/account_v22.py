"""Transaction-local ETF account transitions for the test-side v2.2 simulator."""

from collections import Counter
from copy import deepcopy
from datetime import date, time, timedelta
from decimal import Decimal as D

from . import entry_guard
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


def active_order(state, code, actions):
    return next(
        (o for o in reversed(state["orders"])
         if o["etf"] == code and o["state"] == "PENDING" and o["action"] in actions),
        None,
    )


def pending_add(state, code):
    return active_order(state, code, ("ADD",))


def pending_exit(state, code):
    return active_order(state, code, ("EXIT", "REDUCE"))


def _entry_guard_cfg(state, order=None):
    pol = (order or {}).get("strategy_policy") or state.get("strategy_policy") or {}
    return pol.get("entry_guard") if isinstance(pol.get("entry_guard"), dict) else None


def _entry_guard_enforce(state, order):
    if order.get("action") != "BUY" or order.get("reason") != "REPORT_ENTRY":
        return None
    cfg = _entry_guard_cfg(state, order)
    if not cfg:
        return None
    cap = cfg.get("anchor_cap") or {}
    if cap.get("mode") != "ENFORCE":
        return None
    if "REPORT_ENTRY" not in (cap.get("paths") or ()):
        return None
    return cfg


def _session_deadline(at_dt):
    t = at_dt.time()
    if t < time(11, 30):
        return at_dt.replace(hour=11, minute=30, second=0, microsecond=0)
    return at_dt.replace(hour=14, minute=55, second=0, microsecond=0)


def _emit_entry_telemetry(state, event, o, rule_id, verdict, *, reason=None, body=None, variant_id="active"):
    tel = event.get("_entry_telemetry")
    if tel is None:
        return
    c = o.get("candidate") or {}
    opp_id = o.get("opportunity_id") or entry_guard.make_opportunity_id(
        tel.get("ns"), c.get("report_id"), c.get("sector"), o.get("etf"), o.get("reason") or "REPORT_ENTRY"
    )
    cfg = _entry_guard_cfg(state, o) or entry_guard.ENTRY_GUARD_DEFAULTS
    baseline = entry_guard.p0_baseline_snapshot(state)
    tel["opportunities"].append(dict(
        opportunity_id=opp_id,
        trade_date=moment(event["at"]).date().isoformat(),
        report_id=c.get("report_id"),
        order_id=o["id"],
        etf=o["etf"],
        sector_id=c.get("sector"),
        entry_path=o.get("reason") or "REPORT_ENTRY",
        slot=c.get("slot"),
        regime=state.get("regime"),
        buy_priority=c.get("entry_rank"),
        anchor_price=o.get("entry_anchor_price") or c.get("reference_price"),
        cap_price=o.get("entry_cap_price"),
        policy_version=o.get("policy_version") or state.get("policy_version") or 0,
        baseline_id=baseline["baseline_id"],
        guard_mode=((cfg.get("anchor_cap") or {}).get("mode") or "OFF"),
        final_state=o.get("state") or "PENDING",
        final_reason=reason or o.get("close_reason") or o.get("last_block"),
        body=dict(opportunity_id=opp_id, entry_wait=deepcopy(o.get("entry_wait")), **(body or {})),
    ))
    tel["checks"].append(dict(
        opportunity_id=opp_id,
        variant_id=variant_id,
        rule_id=rule_id,
        event_id=event["id"],
        checked_at=event["at"],
        verdict=verdict,
        reason=reason,
        body=body or {},
    ))


def expire_entry_waits(state, event):
    """Expire overdue WAIT_ENTRY_PRICE BUY orders independently of quote arrival."""
    now = moment(event["at"])
    expired = 0
    for o in list(state.get("orders", [])):
        if o.get("state") != "PENDING" or o.get("action") != "BUY":
            continue
        wait = o.get("entry_wait")
        if not isinstance(wait, dict) or not wait.get("deadline_at"):
            continue
        deadline = moment(wait["deadline_at"])
        if now >= deadline:
            cancel(
                state, event, o, "ENTRY_WAIT_EXPIRED",
                opportunity_id=o.get("opportunity_id"),
                planned_deadline_at=wait["deadline_at"],
                processed_at=event["at"],
                cap_price=wait.get("cap_price") or o.get("entry_cap_price"),
            )
            _emit_entry_telemetry(
                state, event, o, "ENTRY_WAIT_RECOVERY", "EXPIRED",
                reason="ENTRY_WAIT_EXPIRED",
                body=dict(planned_deadline_at=wait["deadline_at"], processed_at=event["at"]),
            )
            expired += 1
    if expired:
        allocate(state, event)
    return expired


def is_v226_account(state):
    return exits.is_v226(state.get("strategy_revision"))


def _rule(state, key):
    """Version two overrides only managed fields; v1 reads the active revision after every switch."""
    return state.get("strategy_policy", {}).get(key) or state["strategy_revision"][key]


def is_extreme_panic(state, at):
    """True when same-day sys_risk metrics cross the v226 extreme-panic gate."""
    rev = state.get("strategy_revision")
    if not exits.is_v226(rev):
        return False
    risk = state.get("sys_risk") or {}
    if risk.get("trade_date") != moment(at).date().isoformat():
        return False
    metrics = risk.get("metrics") or {}
    cfg = _rule(state, "staged_entry")
    up = metrics.get("up_ratio")
    ld = metrics.get("limit_down_count")
    try:
        if up is not None and decimal(str(up)) < decimal(cfg["extreme_panic_up_ratio"]):
            return True
    except ValueError:
        pass
    if type(ld) is int and ld >= cfg["extreme_panic_limit_down"]:
        return True
    return False


def _reserved_add_budgets(state, counted):
    """Sum reserved tranche-2 budgets without double-counting pending ADD orders."""
    total = D(0)
    counted_codes = set()
    for code, pos in state["positions"].items():
        if pos in counted:
            counted_codes.add(code)
            total += decimal(pos.get("add_budget") or "0")
    for o in state["orders"]:
        if o["action"] == "ADD" and o["state"] == "PENDING":
            pos = state["positions"].get(o["etf"])
            if o["etf"] not in counted_codes or pos is None or decimal(pos.get("add_budget") or "0") == 0:
                total += decimal(o["budget"])
    return total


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
    reserved = sum((decimal(o["budget"]) + decimal(o.get("staged_add_budget") or "0") for o in pending), D(0)) + _reserved_add_budgets(state, counted)
    used = sum((decimal(lot["basis"]) for p in counted for lot in p["book"]["lots"]), D(0))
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
        extra_order = {}
        if is_v226_account(state):
            staged_cfg = _rule(state, "staged_entry")
            if staged_cfg.get("enabled", True) and state["regime"] in staged_cfg["regimes"]:
                first_ratio = decimal(staged_cfg["tranche_ratios"][0])
                first_budget = (booked * first_ratio).quantize(D(".01"), rounding="ROUND_DOWN")
                add_budget = (booked - first_budget).quantize(D(".01"), rounding="ROUND_DOWN")
                if first_budget > 0 and add_budget > 0:
                    extra_order = dict(staged_add_budget=str(add_budget), tranche=1)
                    order_budget = first_budget
                else:
                    order_budget = booked
            else:
                order_budget = booked
        else:
            order_budget = booked
        item = order(
            state, event, code, "BUY", "REPORT_ENTRY", candidate=candidate, budget=str(order_budget), retries=0,
            **extra_order,
        )
        if state.get("strategy_revision"):
            item["strategy_revision"] = deepcopy(state["strategy_revision"])
        cfg = _entry_guard_cfg(state, item)
        if cfg and candidate.get("reference_price"):
            anchor_mode = (cfg.get("anchor_cap") or {}).get("mode", "OFF")
            if anchor_mode in ("SHADOW", "ENFORCE"):
                opp_id = entry_guard.make_opportunity_id(
                    state.get("ns"), candidate.get("report_id"), candidate.get("sector"), code, "REPORT_ENTRY"
                )
                cap_px = entry_guard.compute_anchor_cap(candidate["reference_price"], candidate.get("slot"), cfg)
                if anchor_mode == "ENFORCE":
                    item["opportunity_id"] = opp_id
                    item["entry_anchor_price"] = str(candidate["reference_price"])
                    item["entry_cap_price"] = str(cap_px)
                _emit_entry_telemetry(
                    state, event, item, "ENTRY_ANCHOR_CAP", "REGISTERED",
                    body=dict(anchor_price=str(candidate["reference_price"]), cap_price=str(cap_px), mode=anchor_mode),
                    variant_id="shadow" if anchor_mode == "SHADOW" else "active",
                )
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
    existing = pending_exit(state, code)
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
    existing = pending_exit(state, code)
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
        elif (is_v226_account(state) and pos["day"] == day and pos.get("tranche_count", 1) == 1
              and decimal(pos.get("add_budget") or "0") > 0 and not pending_add(state, code)
              and not state["paused"] and event["slot"] != "09:35"
              and moment(event["at"]).time() < time(14, 55)):
            _maybe_confirm_add(state, event, code, pos, direction)
    for o in state["orders"]:
        if (
            o["state"] == "PENDING"
            and o["action"] in ("BUY", "ADD")
            and signals.get(o["candidate"]["sector"], {}).get("state") in ("WEAK", "EXIT")
        ):
            cancel(state, event, o, "ENTRY_WITHDRAWN", direction=signals[o["candidate"]["sector"]]["state"])
            if o["action"] == "ADD" and o["etf"] in state["positions"]:
                state["positions"][o["etf"]]["add_budget"] = "0.00"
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
        elif is_v226_account(state) and (block_reason := _v226_priority_block(state, event, row, key(row)[0])):
            reason = block_reason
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
            elif reason in ("SKIP_PRIORITY_NOT_GIVEN", "SKIP_RATIONALE_CONTRADICTION",
                            "SKIP_CARRIER_DIVERGENT", "SKIP_PRIORITY_DEMOTED"):
                state["audit"][-1].update(
                    regime=state["regime"],
                    slot=event["slot"],
                    demotion=row.get("demotion"),
                    carrier_note=row.get("carrier_note"),
                    priority_warning=row.get("priority_warning"),
                )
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
    guard_cfg = _entry_guard_enforce(state, o)
    existing_wait = o.get("entry_wait")
    if guard_cfg and isinstance(existing_wait, dict) and existing_wait.get("deadline_at"):
        if moment(event["at"]) >= moment(existing_wait["deadline_at"]):
            cancel(
                state, event, o, "ENTRY_WAIT_EXPIRED",
                opportunity_id=o.get("opportunity_id"),
                planned_deadline_at=existing_wait["deadline_at"],
                processed_at=event["at"],
                cap_price=existing_wait.get("cap_price") or o.get("entry_cap_price"),
            )
            _emit_entry_telemetry(
                state, event, o, "ENTRY_WAIT_RECOVERY", "EXPIRED",
                reason="ENTRY_WAIT_EXPIRED",
                body=dict(planned_deadline_at=existing_wait["deadline_at"], processed_at=event["at"]),
            )
            return
    if state["paused"] or clock < moment(o["at"]):
        return
    if q.get("entry_paused"):
        o["was_paused"] = True
        o["last_block"] = q.get("entry_pause_reason") or "PRODUCT_REVIEW_REQUIRED"
        return
    if not (guard_cfg and o.get("entry_wait")) and o.get("checked") and moment(event["at"]) < moment(o["checked"]) + timedelta(seconds=5):
        return
    if v221_account(state) and red(state, event["at"]):
        # The light may have turned RED after the order was queued: refuse the fill outside the late slots.
        late = (((o.get("strategy_revision") or state.get("strategy_revision") or {}).get("sys_risk")) or {}).get(
            "late_slots", ())
        if c.get("slot") not in late:
            cancel(state, event, o, "SKIP_INTRADAY_SYS_RISK")
            return
    if (is_v226_account(state) and c.get("slot") == "09:35"
            and _rule(state,"priority_guard").get("morning_enabled",True)):
        after = time.fromisoformat(_rule(state,"priority_guard")["morning_fill_after"])
        book_before = bool(guard_cfg and q.get("book_observed_at") and moment(q["book_observed_at"]).time() < after)
        if clock.time() < after or moment(event["at"]).time() < after or book_before:
            o["last_block"] = "WAIT_MORNING_GATE"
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
    # Passive shadow telemetry for anchor cap & high-VWAP when telemetry collector is attached.
    shadow_cfg = _entry_guard_cfg(state, o)
    if shadow_cfg and event.get("_entry_telemetry") is not None and c.get("reference_price"):
        if (shadow_cfg.get("high_vwap") or {}).get("mode") == "SHADOW":
            hv = entry_guard.evaluate_high_vwap(q, shadow_cfg)
            _emit_entry_telemetry(state, event, o, "ENTRY_HIGH_VWAP", hv.get("verdict") or hv["status"],
                                  reason=hv.get("reason"), body=hv, variant_id="shadow")
        if (shadow_cfg.get("anchor_cap") or {}).get("mode") == "SHADOW" and ask > 0:
            s_cap = entry_guard.compute_anchor_cap(c["reference_price"], c.get("slot"), shadow_cfg)
            _emit_entry_telemetry(
                state, event, o, "ENTRY_ANCHOR_CAP", "WOULD_WAIT" if ask > s_cap else "PASS",
                reason="ASK_ABOVE_CAP" if ask > s_cap else None,
                body=dict(ask1_cny=str(ask), cap_price=str(s_cap), anchor_price=str(c["reference_price"])),
                variant_id="shadow",
            )
    if guard_cfg:
        cap_px = decimal(o["entry_cap_price"]) if o.get("entry_cap_price") else entry_guard.compute_anchor_cap(
            c["reference_price"], c.get("slot"), guard_cfg
        )
        o.setdefault("entry_anchor_price", str(c["reference_price"]))
        o.setdefault("entry_cap_price", str(cap_px))
        if not q["tradeable"] or min(ask, bid) <= 0 or bid > ask:
            if isinstance(o.get("entry_wait"), dict):
                o["entry_wait"]["recovery_samples"] = []
                o["last_block"] = "WAIT_ENTRY_PRICE"
                return
        elif ask > cap_px:
            # WAIT_ENTRY_PRICE while ask1 > cap never increments retry_book / SKIP_THIN_BOOK.
            wait_sec = int(guard_cfg["wait_recovery"]["wait_seconds"])
            ev_dt = moment(event["at"])
            if not isinstance(o.get("entry_wait"), dict):
                deadline = min(ev_dt + timedelta(seconds=wait_sec), _session_deadline(ev_dt))
                o["entry_wait"] = dict(
                    started_at=event["at"],
                    deadline_at=deadline.isoformat(),
                    cap_price=str(cap_px),
                    anchor_price=str(c["reference_price"]),
                    recovery_samples=[],
                )
                record(state, event, "WAIT_ENTRY_PRICE_STARTED", code,
                       opportunity_id=o.get("opportunity_id"),
                       anchor_price=str(c["reference_price"]),
                       cap_price=str(cap_px), ask1_cny=str(ask),
                       deadline_at=deadline.isoformat())
                _emit_entry_telemetry(
                    state, event, o, "ENTRY_ANCHOR_CAP", "WAIT", reason="ASK_ABOVE_CAP",
                    body=dict(ask1_cny=str(ask), cap_price=str(cap_px), deadline_at=deadline.isoformat()),
                )
            else:
                o["entry_wait"]["recovery_samples"] = []
            o["last_block"] = "WAIT_ENTRY_PRICE"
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
        if guard_cfg and isinstance(o.get("entry_wait"), dict):
            o["entry_wait"]["recovery_samples"] = []
        retry_book(state, event, o, block)
        return
    rules = execution_rules(state, o)
    quantity = affordable(decimal(o["budget"]), rules, ask, 100)
    if quantity == 0:
        cancel(state, event, o, "BELOW_TRADING_UNIT")
        return
    if guard_cfg:
        req_depth = max(D(MIN_ASK_DEPTH_CNY), D(quantity) * ask)
        if decimal(q.get("ask1_depth_cny") or "0") < req_depth:
            if isinstance(o.get("entry_wait"), dict):
                o["entry_wait"]["recovery_samples"] = []
            retry_book(state, event, o, "ASK_DEPTH_TOO_LOW")
            return
        if isinstance(o.get("entry_wait"), dict):
            need = int(guard_cfg["wait_recovery"]["recheck_samples"])
            book_at = q.get("book_observed_at") or q["observed_at"]
            samples = o["entry_wait"].setdefault("recovery_samples", [])
            if not samples:
                samples.append(dict(ask=str(ask), book_at=book_at, at=event["at"]))
                if need > 1:
                    o["last_block"] = "WAIT_ENTRY_RECOVERY"
                    _emit_entry_telemetry(
                        state, event, o, "ENTRY_WAIT_RECOVERY", "WAIT", reason="RECOVERY_SAMPLE_1",
                        body=dict(ask1_cny=str(ask), book_at=book_at, count=1, required=need),
                    )
                    return
            else:
                if moment(book_at) <= moment(samples[-1]["book_at"]):
                    return
                if ask < decimal(samples[-1]["ask"]):
                    o["entry_wait"]["recovery_samples"] = [dict(ask=str(ask), book_at=book_at, at=event["at"])]
                    o["last_block"] = "WAIT_ENTRY_RECOVERY"
                    return
                samples.append(dict(ask=str(ask), book_at=book_at, at=event["at"]))
                if len(samples) < need:
                    o["last_block"] = "WAIT_ENTRY_RECOVERY"
                    return
            record(state, event, "ENTRY_WAIT_RECOVERED", code,
                   opportunity_id=o.get("opportunity_id"),
                   ask1_cny=str(ask), cap_price=o.get("entry_cap_price"),
                   samples=len(o["entry_wait"]["recovery_samples"]))
            _emit_entry_telemetry(
                state, event, o, "ENTRY_WAIT_RECOVERY", "PASS", reason="RECOVERED",
                body=dict(ask1_cny=str(ask), cap_price=o.get("entry_cap_price"),
                          samples=len(o["entry_wait"]["recovery_samples"])),
            )
        else:
            _emit_entry_telemetry(
                state, event, o, "ENTRY_ANCHOR_CAP", "PASS",
                body=dict(ask1_cny=str(ask), cap_price=o.get("entry_cap_price"), immediate=True),
            )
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
    if exits.is_v226(revision) or o.get("staged_add_budget"):
        high_seen = decimal(result["price"])
        if q.get("high_cny"):
            try:
                high_seen = max(high_seen, decimal(q["high_cny"]))
            except ValueError:
                pass
        p.update(
            tranche_count=1,
            tranches=[dict(tranche=1, price=result["price"], raw_price=result.get("raw_price", str(ask)),
                           quantity=result["quantity"], amount=result["amount"],
                           trade_amount=result.get("trade_amount"), slippage_cny=result.get("slippage_cny"),
                           fee=result["fee"], at=event["at"], reason="REPORT_ENTRY")],
            first_buy_at=event["at"],
            first_cost=result["price"],
            raw_buy_price=result.get("raw_price", str(ask)),
            latest_buy_price=result["price"],
            latest_raw_buy_price=result.get("raw_price", str(ask)),
            post_entry_low=result["price"],
            post_entry_low_at=event["at"],
            t0_high_seen=str(high_seen),
            add_budget=o.get("staged_add_budget") or "0.00",
        )
    if o.get("opportunity_id") or o.get("entry_cap_price"):
        p.update(
            opportunity_id=o.get("opportunity_id"),
            entry_anchor_price=o.get("entry_anchor_price"),
            entry_cap_price=o.get("entry_cap_price"),
            entry_valid_until=(o.get("entry_wait") or {}).get("deadline_at"),
        )
    state["positions"][code] = p
    finish(state, event, o, result, q)


def _v226_priority_block(state, event, row, fallback_flag):
    """Hard-block unreliable priority assignments in v226 (strict in BEAR_DEFENSE and 09:35)."""
    cfg = _rule(state,"priority_guard")
    if not cfg.get("enabled",True):
        return None
    hard = set(cfg["hard_block_reasons"])
    demotion = row.get("demotion") or ""
    prefix = demotion.split(":", 1)[0] if demotion else ""
    carrier = row.get("carrier_note") or ""
    warning = row.get("priority_warning") or ""
    for token_val in (prefix, carrier):
        if token_val in hard:
            return "SKIP_" + token_val
    strict = (state["regime"] in cfg["strict_block_regimes"]
              or event["slot"] in cfg["strict_block_slots"])
    if strict and (demotion or warning.startswith("PRIORITY_DEMOTED:") or fallback_flag):
        return "SKIP_PRIORITY_DEMOTED"
    return None


def _maybe_confirm_add(state, event, code, pos, direction):
    """Path ② confirmation add on later rounds when market is NORMAL and trend holds."""
    rev = state["strategy_revision"]
    staged_cfg = _rule(state, "staged_entry")
    if state["regime"] not in staged_cfg["regimes"]:
        return
    if direction not in ("UP", "HOLD"):
        return
    if red(state, event["at"]):
        return
    risk = state.get("sys_risk") or {}
    if risk.get("trade_date") == moment(event["at"]).date().isoformat() and risk.get("state") != "NORMAL":
        return
    q = state["quotes"].get(code)
    if not q or q.get("tradeable") is not True:
        return
    avg = exits.vwap(q)
    price = decimal(q["price_cny"])
    if avg is None or price < avg:
        return
    eff_atr = exits.effective_atr(pos["regime"], pos.get("atr"), pos["limit_ratio"], rev)
    first_cost = decimal(pos["first_cost"])
    if price > first_cost * (1 + decimal(staged_cfg["confirm_max_gain_atr_multiple"]) * eff_atr):
        return
    policy = state.get("strategy_policy") or {}
    guard_rev = dict(rev, chase_guard=policy["chase_guard"]) if policy else rev
    limit, gain = exits.chase_gain(guard_rev, state["regime"], q["price_cny"], q.get("prev_close"))
    if limit is not None and gain is not None and gain >= limit:
        return
    high_limit, high_gain, _ = exits.chase_high(guard_rev, state["regime"], q["price_cny"],
                                                q.get("high_cny"), q.get("prev_close"))
    if high_limit is not None and high_gain is not None and high_gain >= high_limit:
        return
    item = order(
        state, event, code, "ADD", "STAGED_CONFIRM_ADD",
        candidate=dict(etf=code, sector=pos["sector"], at=event["at"], atr=pos.get("atr"),
                       limit_ratio=pos["limit_ratio"], reference_price=q["price_cny"], report_id=event["id"]),
        budget=pos["add_budget"], retries=0, tranche=2,
    )
    item["strategy_revision"] = deepcopy(rev)
    record(state, event, "STAGED_CONFIRM_ADD_QUEUED", code, budget=pos["add_budget"])


def _maybe_dip_add(state, event, code, pos, q, clock):
    """Path ① dip-stabilization add (exempt from normal RED, blocked by extreme panic)."""
    rev = state["strategy_revision"]
    staged_cfg = _rule(state, "staged_entry")
    if pos["regime"] not in staged_cfg["regimes"] and state["regime"] not in staged_cfg["regimes"]:
        return
    if clock.time() >= time(14, 55) or state["paused"]:
        return
    day = clock.date().isoformat()
    latest = (state.get("latest_direction") or {}).get(code)
    if latest and latest[0] == day and latest[1] in ("WEAK", "EXIT"):
        return
    if is_extreme_panic(state, event["at"]):
        if pos.get("dip_panic_logged_day") != day:
            pos["dip_panic_logged_day"] = day
            record(state, event, "SKIP_ADD_EXTREME_PANIC", code)
        return
    if red(state, event["at"]) and not staged_cfg["dip_exempt_normal_red"]:
        return
    elapsed = exits.trading_seconds(clock) - exits.trading_seconds(moment(pos["first_buy_at"]))
    if elapsed < staged_cfg["min_trading_seconds"]:
        return
    eff_atr = exits.effective_atr(pos["regime"], pos.get("atr"), pos["limit_ratio"], rev)
    dip_line = exits.dip_threshold(rev, eff_atr)
    first_cost = decimal(pos["first_cost"])
    low = decimal(pos["post_entry_low"])
    price = decimal(q["price_cny"])
    if (first_cost - low) / first_cost < dip_line:
        return
    if (price - low) / low < decimal(staged_cfg["rebound_ratio"]):
        return
    stab = exits.trading_seconds(clock) - exits.trading_seconds(moment(pos["post_entry_low_at"]))
    if stab < staged_cfg["stabilize_seconds"]:
        return
    item = order(
        state, event, code, "ADD", "STAGED_DIP_ADD",
        candidate=dict(etf=code, sector=pos["sector"], at=event["at"], atr=pos.get("atr"),
                       limit_ratio=pos["limit_ratio"], reference_price=q["price_cny"], report_id=None),
        budget=pos["add_budget"], retries=0, tranche=2,
    )
    item["strategy_revision"] = deepcopy(rev)
    record(state, event, "STAGED_DIP_ADD_QUEUED", code, budget=pos["add_budget"],
           low=str(low), dip_threshold=exits.stored_decimal(dip_line))


def add_quote(state, event, o, q, calendar, dispatch=None):
    code = o["etf"]
    pos = state["positions"].get(code)
    if pos is None:
        cancel(state, event, o, "SKIP_ENTRY_CUTOFF")
        return
    clock = moment(q["observed_at"])
    day = clock.date().isoformat()
    if moment(event["at"]).time() >= time(14, 55) or day != pos["day"]:
        cancel(state, event, o, "SKIP_ENTRY_CUTOFF")
        pos["add_budget"] = "0.00"
        return
    if state["paused"] or clock < moment(o["at"]):
        return
    if is_extreme_panic(state, event["at"]):
        cancel(state, event, o, "SKIP_ADD_EXTREME_PANIC")
        pos["add_budget"] = "0.00"
        return
    latest = (state.get("latest_direction") or {}).get(code)
    if latest and latest[0] == day and latest[1] in ("WEAK", "EXIT"):
        cancel(state, event, o, "ENTRY_WITHDRAWN", direction=latest[1])
        pos["add_budget"] = "0.00"
        return
    if red(state, event["at"]):
        rev = o.get("strategy_revision") or state.get("strategy_revision") or {}
        exempt = (o["reason"] == "STAGED_DIP_ADD"
                  and (o.get("strategy_policy",{}).get("staged_entry") or rev.get("staged_entry") or {}).get("dip_exempt_normal_red", False))
        if not exempt:
            cancel(state, event, o, "SKIP_INTRADAY_SYS_RISK")
            pos["add_budget"] = "0.00"
            return
    if o.get("checked") and moment(event["at"]) < moment(o["checked"]) + timedelta(seconds=5):
        return
    if not book_covered(event, o):
        return
    ask, bid = (decimal(q.get(k) or "0") for k in ("ask1_cny", "bid1_cny"))
    if q["tradeable"] and ask <= 0 < bid:
        cancel(state, event, o, "SKIP_LIMIT_UP")
        pos["add_budget"] = "0.00"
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
        if o["state"] == "CANCELLED":
            pos["add_budget"] = "0.00"
        return
    rules = execution_rules(state, pos)
    earlier = [f for f in pos["book"]["fills"] if f.get("action") == "BUY"]
    prev_amt = sum((decimal(f["amount"]) for f in earlier), D(0))
    prev_fee = sum((decimal(f["fee"]) for f in earlier), D(0))
    quantity = affordable(decimal(o["budget"]), rules, ask, 100, previous_amount=prev_amt, previous_fee=prev_fee)
    if quantity == 0:
        cancel(state, event, o, "BELOW_TRADING_UNIT")
        pos["add_budget"] = "0.00"
        return
    next_day = calendar.next(clock.date())
    if next_day is None:
        cancel(state, event, o, "NEXT_TRADING_DAY_UNKNOWN")
        pos["add_budget"] = "0.00"
        return
    if dispatch is not None:
        dispatch(state, event, o, q, quantity, next_day)
        return
    book_add_fill(state, event, o, q, quantity, ask, clock.date(), next_day)


def book_add_fill(state, event, o, q, quantity, ask, day, next_day, *, actual=None):
    code = o["etf"]
    pos = state["positions"][code]
    rules = execution_rules(state, pos)
    book = pos["book"]
    earlier = [f for f in book["fills"] if f.get("action") == "BUY"]
    prev_amt = sum((decimal(f["amount"]) for f in earlier), D(0))
    prev_fee = sum((decimal(f["fee"]) for f in earlier), D(0))
    book["cash"] = state["cash"]
    result = buy(book, rules, quantity, ask, day, next_day,
                 previous_amount=prev_amt, previous_fee=prev_fee, actual=actual)
    state["cash"] = book.pop("cash")
    total_qty = shares(book)
    new_avg = (prev_amt + decimal(result["amount"])) / total_qty
    exits.reaverage_position(
        pos, new_avg, day=day.isoformat(), regime=pos["regime"],
        parameters=state["parameters"], revision=o.get("strategy_revision") or state.get("strategy_revision"),
    )
    pos["tranche_count"] = int(pos.get("tranche_count", 1)) + 1
    pos["latest_buy_price"] = result["price"]
    pos["latest_raw_buy_price"] = result.get("raw_price", str(ask))
    pos["add_budget"] = "0.00"
    pos.setdefault("tranches", []).append(
        dict(tranche=pos["tranche_count"], price=result["price"], raw_price=result.get("raw_price", str(ask)),
             quantity=result["quantity"], amount=result["amount"],
             trade_amount=result.get("trade_amount"), slippage_cny=result.get("slippage_cny"),
             fee=result["fee"], at=event["at"], reason=o["reason"])
    )
    finish(state, event, o, result, q, action_override="BUY", order_action="ADD", tranche=pos["tranche_count"])
    # Supersede a pending T+0 WAIT_T1 hard stop if the current price sits above the re-averaged stop floor.
    stop_order = pending_exit(state, code)
    if (stop_order and stop_order["reason"] == "STOP_LOSS_HIT"
            and stop_order.get("stop_triggered_date") == day.isoformat()
            and decimal(q["price_cny"]) > decimal(pos["stop_loss_price"])):
        cancel(state, event, stop_order, "SUPERSEDED_BY_STAGED_ADD",
               new_stop_loss_price=pos["stop_loss_price"], price=q["price_cny"])


def finish(state, event, o, result, q, *, action_override=None, order_action=None, tranche=None):
    modern = (
        exits.is_v226(o.get("strategy_revision") or state.get("strategy_revision"))
        or bool(_entry_guard_cfg(state, o))
    )
    clean_result = result if modern else {
        k: v for k, v in result.items()
        if k not in ("raw_price", "trade_amount", "slippage_cny", "cost_model_version")
    }
    fill = dict(
        clean_result,
        order_id=o["id"],
        action=action_override or o["action"],
        etf=o["etf"],
        at=event["at"],
        data_at=q["observed_at"],
        bid=q.get("bid1_cny"),
        ask=q.get("ask1_cny"),
        bid_depth_cny=q.get("bid1_depth_cny"),
        ask_depth_cny=q.get("ask1_depth_cny"),
    )
    if order_action is not None:
        fill["order_action"] = order_action
    if tranche is not None:
        fill["tranche"] = tranche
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
        revision = state.get("strategy_revision")
        stop = state.get("strategy_policy",{}).get("stop_recovery")
        if stop and exits.is_v226(revision):
            revision = dict(revision,stop_recovery=stop)
        decision = exits.overnight(
            o,
            pos,
            q,
            morning[1]
            if morning and morning[0] == day.isoformat() and moment(morning[2]).time() <= time(9, 50)
            and (not pos.get("strategy_revision") or moment(morning[2]) <= moment(event["at"]))
            else None,
            received_at=event["at"],
            account_revision=revision,
        )
        if decision == "WAIT":
            return
        if decision == "CANCEL":
            cancel(state, event, o, "OVERNIGHT_REVIEW_CANCELLED")
            if o["reason"] == "STOP_LOSS_HIT":
                new_floor = exits.locked_overnight_stop(
                    pos, revision, cancel_price=q["price_cny"]
                )
                pos.update(
                    cancelled_stop=True,
                    stop_loss_price=exits.stored_decimal(new_floor),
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
            o = active_order(state, code, ("BUY", "ADD"))
            if event["kind"] == "snapshot" and o:
                if o["action"] == "BUY" and q.get("entry_paused"):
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
                    if o["action"] == "BUY":
                        buy_quote(state, event, o, q, calendar, dispatch)
                    else:
                        add_quote(state, event, o, q, calendar, dispatch)
                elif book_covered(event, o):
                    retry_book(state, event, o, "STALE_BOOK")
                allocate(state, event)
            elif (event["kind"] == "snapshot" and (o_exit := pending_exit(state, code)) and code in state["positions"]
                  and clock == prior and q["tradeable"] and sale_locked_today(state["positions"][code]["book"], clock.date())):
                # A skipped book cannot advance the source clock or clear an old WAIT_BID.
                o_exit["last_block"] = "WAIT_T1"
            return
    state["quotes"][code] = q
    o_buy = active_order(state, code, ("BUY",))
    if o_buy:
        buy_quote(state, event, o_buy, q, calendar, dispatch)
        allocate(state, event)
        return
    if code not in state["positions"]:
        return
    pos = state["positions"][code]
    if is_v226_account(state) and pos["day"] == clock.date().isoformat() and q.get("tradeable"):
        px = decimal(q["price_cny"])
        high_seen = decimal(pos.get("t0_high_seen") or q["price_cny"])
        if q.get("high_cny"):
            try:
                high_seen = max(high_seen, decimal(q["high_cny"]))
            except ValueError:
                pass
        pos["t0_high_seen"] = str(max(high_seen, px))
        if pos.get("tranche_count", 1) == 1 and decimal(pos.get("add_budget") or "0") > 0:
            prev_low = decimal(pos.get("post_entry_low") or q["price_cny"])
            if px < prev_low:
                pos["post_entry_low"] = str(px)
                pos["post_entry_low_at"] = event["at"]
            elif "post_entry_low" not in pos:
                pos["post_entry_low"] = str(px)
                pos["post_entry_low_at"] = event["at"]
    o_add = pending_add(state, code)
    if o_add:
        add_quote(state, event, o_add, q, calendar, dispatch)
        allocate(state, event)
    elif (is_v226_account(state) and pos["day"] == clock.date().isoformat() and q.get("tradeable")
          and pos.get("tranche_count", 1) == 1 and decimal(pos.get("add_budget") or "0") > 0):
        _maybe_dip_add(state, event, code, pos, q, clock)
        o_add = pending_add(state, code)
        if o_add:
            add_quote(state, event, o_add, q, calendar, dispatch)
            allocate(state, event)
    o = pending_exit(state, code)
    if not q["tradeable"]:
        if o:
            o["last_block"] = "HALTED"
        return
    if o and o["action"] == "EXIT":
        sell_quote(state, event, o, q, dispatch)
        allocate(state, event)
        return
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
    o = pending_exit(state, code)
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
        if item["state"] != "PENDING" or item["action"] not in ("BUY", "ADD"):
            continue
        if item["action"] == "ADD":
            rev = item.get("strategy_revision") or state.get("strategy_revision") or {}
            exempt = (item["reason"] == "STAGED_DIP_ADD"
                      and (item.get("strategy_policy",{}).get("staged_entry") or rev.get("staged_entry") or {}).get("dip_exempt_normal_red", False)
                      and not is_extreme_panic(state, event["at"]))
            if not exempt:
                reason = "SKIP_ADD_EXTREME_PANIC" if is_extreme_panic(state, event["at"]) else "SKIP_INTRADAY_SYS_RISK"
                cancel(state, event, item, reason)
                if item["etf"] in state["positions"]:
                    state["positions"][item["etf"]]["add_budget"] = "0.00"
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


def cutoff(state, event):
    """Apply the 14:55 entry cutoff: cancel pending BUY/ADD, release add_budget, unlock recovered T+0 stops."""
    day = moment(event["at"]).date().isoformat()
    for o in state["orders"]:
        if o["action"] in ("BUY", "ADD") and o["state"] == "PENDING":
            cancel(state, event, o, "SKIP_ENTRY_CUTOFF")
    for row in state["queue"]:
        record(state, event, "SKIP_ENTRY_CUTOFF", row["etf"])
    state["queue"].clear()
    for code, pos in state["positions"].items():
        if "add_budget" in pos and decimal(pos.get("add_budget") or "0") > 0:
            pos["add_budget"] = "0.00"
        if not is_v226_account(state) or pos["day"] != day or pos.get("cancelled_stop"):
            continue
        stop_order = pending_exit(state, code)
        if not (stop_order and stop_order["reason"] == "STOP_LOSS_HIT"
                and stop_order.get("stop_triggered_date") == day):
            continue
        q = state["quotes"].get(code)
        if not q or q.get("tradeable") is not True:
            continue
        cfg = _rule(state,"stop_recovery")
        if not cfg.get("t0_close_unlock",True):
            continue
        buf = decimal(cfg["close_unlock_buffer"])
        avg = exits.vwap(q)
        price = decimal(q["price_cny"])
        vwap_ok = (not cfg["close_unlock_require_vwap"]) or (avg is not None and price >= avg)
        if price > decimal(pos["stop_loss_price"]) * (1 + buf) and vwap_ok:
            cancel(state, event, stop_order, "T0_CLOSE_RECOVERED_CANCELLED",
                   price=str(price), stop_loss_price=pos["stop_loss_price"],
                   vwap=str(avg) if avg is not None else None)
            pos["t0_recovery_unlocked"] = True
            pos["peak"] = str(max(
                decimal(pos["peak"]),
                decimal(pos.get("t0_high_seen") or pos["cost"]),
                price,
            ))


def switch_revision(state, event):
    """Switch the account to a newer validated revision before the day's premarket (section 4.1)."""
    target = event["revision"]
    current = state.get("strategy_revision")
    if not current or not exits.revision_upgrade_allowed(current, target):
        raise ValueError("strategy revision switch is not an allowed upgrade")
    if moment(event["at"]).time() >= time(9, 30):
        raise ValueError("strategy revision switches before the open")
    if state["queue"] or any(o["action"] in ("BUY", "ADD") and o["state"] == "PENDING" for o in state["orders"]):
        raise ValueError("strategy revision switch requires no pending buys")
    state["strategy_revision"] = deepcopy(target)
    state.setdefault("revision_history", []).append(
        dict(id=target["id"], previous=current["id"], effective_at=event["at"], sha256=fingerprint(target)))
    record(state, event, "STRATEGY_REVISION_SWITCHED")
