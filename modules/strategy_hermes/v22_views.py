"""Project LIVE v2.2 account state into QQ brief and workbench read models."""

from collections import Counter, defaultdict
from decimal import Decimal
import json

from .account_v22 import CAPS, sale_locked_today
from .simulator import decimal, moment, money, shares


def read_live_account(conn, ns):
    """Safely read live v2.2 account state if initialized for this namespace."""
    exists = conn.execute("SELECT to_regclass('v22_accounts')").fetchone()
    if not exists or not exists[0]:
        return None
    row = conn.execute("SELECT body FROM v22_accounts WHERE ns=%s", (ns,)).fetchone()
    return json.loads(row[0]) if row else None


def read_etf_names(conn, ns, at):
    """Read ETF display names from the latest available maintained mapping."""
    exists = conn.execute("SELECT to_regclass('maintained_mappings')").fetchone()
    if not exists or not exists[0]:
        return {}
    row = conn.execute(
        """SELECT body->'products' FROM maintained_mappings
           WHERE ns=%s AND available_at<=%s
           ORDER BY available_at DESC, version DESC LIMIT 1""",
        (ns, at),
    ).fetchone()
    if not row or not row[0]:
        return {}
    products = json.loads(row[0]) if isinstance(row[0], str) else row[0]
    return {
        code: item.get("name")
        for code, item in products.items()
        if isinstance(item, dict) and item.get("name")
    }


def _cycle_day(cycle):
    fills = (cycle.get("book") or {}).get("fills") or []
    stamp = (fills[0].get("at") or fills[0].get("filled_at")) if fills else None
    return (stamp or cycle.get("day") or "")[:10]


def _build_pnl_curve(state, cap_dec, equity_str, total_profit_str, total_return_pct_str, total_realized_dec, unrealized_dec):
    """Build daily realized + current mark-to-market equity/PnL curve."""
    closed = state.get("closed_cycles", [])
    positions = state.get("positions", {})
    by_day = defaultdict(lambda: [Decimal("0.00"), 0])
    entry_days = []
    for item in closed:
        entry_day = _cycle_day(item)
        if entry_day:
            entry_days.append(entry_day)
        day = ((item.get("closed_at") or "")[:10]) or entry_day
        if not day:
            continue
        realized = decimal((item.get("book") or {}).get("realized", "0.00"))
        by_day[day][0] += realized
        by_day[day][1] += 1
    for pos in positions.values():
        entry_day = _cycle_day(pos)
        if entry_day:
            entry_days.append(entry_day)
    first_day = min(entry_days) if entry_days else None
    last_day = (state.get("last_event_at") or "")[:10]

    points = []
    cum = Decimal("0.00")
    sorted_days = sorted(by_day)
    if first_day and (not sorted_days or first_day < sorted_days[0]) and (sorted_days or (positions and equity_str is not None)):
        points.append(dict(
            day=first_day,
            day_pnl="0.00",
            cumulative_pnl="0.00",
            equity=str(money(cap_dec)),
            return_pct="0.0000",
            closed_count=0,
            current=False,
            baseline=True,
        ))

    for day in sorted_days:
        day_pnl, count = by_day[day]
        cum += day_pnl
        eq = cap_dec + cum
        ret = ((eq - cap_dec) / cap_dec * Decimal("100")).quantize(Decimal(".0001")) if cap_dec > 0 else Decimal("0.0000")
        points.append(dict(
            day=day,
            day_pnl=str(money(day_pnl)),
            cumulative_pnl=str(money(cum)),
            equity=str(money(eq)),
            return_pct=str(ret),
            closed_count=count,
            current=False,
        ))

    if last_day and equity_str is not None and (positions or closed):
        if points and points[-1]["day"] == last_day and not points[-1].get("baseline"):
            points[-1].update(
                cumulative_pnl=total_profit_str,
                equity=equity_str,
                return_pct=total_return_pct_str,
                unrealized=str(money(unrealized_dec)) if unrealized_dec is not None else None,
                realized=str(money(total_realized_dec)),
                current=True,
            )
        else:
            points.append(dict(
                day=last_day,
                day_pnl=str(money(unrealized_dec)) if unrealized_dec is not None else "0.00",
                cumulative_pnl=total_profit_str,
                equity=equity_str,
                return_pct=total_return_pct_str,
                unrealized=str(money(unrealized_dec)) if unrealized_dec is not None else None,
                realized=str(money(total_realized_dec)),
                closed_count=0,
                current=True,
            ))
    return points


def account_summary(state):
    """Compact account pool summary for workbench overview."""
    positions = state.get("positions", {})
    closed_cycles = state.get("closed_cycles", [])
    orders = state.get("orders", [])
    used = sum(
        (decimal(lot["basis"]) for pos in positions.values() for lot in pos["book"]["lots"]),
        Decimal(0),
    )
    pending_buys = [o for o in orders if o["action"] == "BUY" and o["state"] == "PENDING"]
    reserved = sum((decimal(o["budget"]) + decimal(o.get("staged_add_budget") or "0") for o in pending_buys), Decimal(0))
    for code, pos in positions.items():
        reserved += decimal(pos.get("add_budget") or "0")
    for o in orders:
        if o["action"] == "ADD" and o["state"] == "PENDING":
            pos = positions.get(o["etf"])
            if pos is None or decimal(pos.get("add_budget") or "0") == 0:
                reserved += decimal(o["budget"])
    pending_orders = [o for o in orders if o["state"] == "PENDING"]

    total_realized_dec = sum(
        (decimal((c.get("book") or {}).get("realized", "0.00")) for c in closed_cycles),
        Decimal("0.00"),
    ) + sum(
        (decimal((pos.get("book") or {}).get("realized", "0.00")) for pos in positions.values()),
        Decimal("0.00"),
    )

    all_fills = state.get("fills")
    if all_fills:
        total_fees_dec = sum((decimal(f.get("fee") or "0.00") for f in all_fills), Decimal("0.00"))
    else:
        total_fees_dec = sum(
            (decimal(f.get("fee") or "0.00") for c in closed_cycles for f in (c.get("book") or {}).get("fills", [])),
            Decimal("0.00"),
        ) + sum(
            (decimal(f.get("fee") or "0.00") for pos in positions.values() for f in (pos.get("book") or {}).get("fills", [])),
            Decimal("0.00"),
        )

    quotes = state.get("quotes") or {}
    market_value_dec = Decimal("0.00")
    has_all_quotes = True
    for code, pos in positions.items():
        qty = shares(pos["book"])
        if not qty:
            continue
        q = quotes.get(code)
        if not q or not q.get("price_cny"):
            has_all_quotes = False
            break
        market_value_dec += money(decimal(q["price_cny"]) * qty)

    cap_dec = decimal(state["capital"])
    cash_dec = decimal(state["cash"])
    if has_all_quotes:
        market_value_str = str(money(market_value_dec))
        unrealized_dec = money(market_value_dec - used)
        unrealized_str = str(unrealized_dec)
        equity_dec = money(cash_dec + market_value_dec)
        equity_str = str(equity_dec)
        total_profit_str = str(money(total_realized_dec + unrealized_dec))
        total_return_pct_str = (
            str(((equity_dec - cap_dec) / cap_dec * Decimal("100")).quantize(Decimal(".0001")))
            if cap_dec > 0 else None
        )
    else:
        market_value_str = None
        unrealized_dec = None
        unrealized_str = None
        equity_str = None
        total_profit_str = None
        total_return_pct_str = None

    invested_ratio_pct = (
        str(((used + reserved) / cap_dec * Decimal("100")).quantize(Decimal(".01")))
        if cap_dec > 0 else None
    )
    pnl_curve = _build_pnl_curve(
        state, cap_dec, equity_str, total_profit_str, total_return_pct_str, total_realized_dec, unrealized_dec
    )

    return dict(
        version=state["version"],
        capital=state["capital"],
        cash=state["cash"],
        used=str(money(used)),
        reserved=str(money(reserved)),
        regime=state.get("regime"),
        positions_count=len(positions),
        pending_orders_count=len(pending_orders),
        closed_cycles_count=len(closed_cycles),
        failures=state.get("failures", 0),
        paused=bool(state.get("paused", False)),
        alerts=list(state.get("alerts", [])),
        last_event_at=state.get("last_event_at"),
        total_realized=str(money(total_realized_dec)),
        total_fees=str(money(total_fees_dec)),
        market_value=market_value_str,
        unrealized=unrealized_str,
        equity=equity_str,
        total_profit=total_profit_str,
        total_return_pct=total_return_pct_str,
        invested_ratio_pct=invested_ratio_pct,
        pnl_curve=pnl_curve,
        allocation={key: dict(positions=limit, invested_ratio=str(ratio)) for key,(limit,ratio) in CAPS.items()},
        exit_table={key:dict(stop_loss=row[0], trail_start=row[1], target_reduce=row[2], trail_drawdown=row[3],
                             stagnant_days=row[5], stagnant_return=row[6], max_days=row[7])
                    for key,row in state["parameters"].items()},
    )


def _format_order(item):
    return dict(
        id=item["id"],
        action=item["action"],
        status=item["state"],
        target=item.get("target"),
        remaining=item.get("remaining"),
        budget=item.get("budget"),
        reference_price=(item.get("candidate") or {}).get("reference_price"),
        close_reason=item.get("close_reason"),
        reviewed_day=item.get("reviewed_day"),
        eligible_at=item.get("eligible_at"),
        trigger_reason=item.get("reason"),
        trigger_price=item.get("trigger_price"),
        requested_at=item.get("at"),
        closed_at=item.get("closed_at"),
        last_block=item.get("last_block"),
        **{k: item[k] for k in ("trigger_lines", "trigger_target", "sys_risk_event",
                                "opportunity_id", "entry_anchor_price", "entry_cap_price", "entry_wait") if k in item},
    )


def _belongs_to_report(order, report_id):
    origin = (order.get("candidate") or {}).get("report_id") or order.get("report_id")
    if origin:
        return origin == report_id
    # Older report-triggered exits recorded the originating event in the order ID.
    return order["id"] == f"{report_id}:{order['etf']}:{order['action']}"


def report_order_statistics(state, report_id):
    """Count actual orders attributed to a publication, at the supplied account state."""
    actions, statuses, blocks = Counter(), Counter(), Counter()
    for order in state["orders"]:
        if not _belongs_to_report(order, report_id):
            continue
        actions[order["action"]] += 1
        statuses[order["state"]] += 1
        if order["state"] == "PENDING":
            block = order.get("last_block")
            if not block:
                position = state["positions"].get(order["etf"])
                day = moment(state.get("last_event_at") or order["at"]).date()
                locked = order["action"] not in ("BUY", "ADD") and position and sale_locked_today(position["book"], day)
                block = "WAIT_T1" if locked else "WAIT_PRICE"
            blocks[block] += 1
    return dict(total=sum(actions.values()), by_action=dict(actions), by_status=dict(statuses), by_block=dict(blocks))


def _elapsed_days(entry_day, at_day, days):
    return sum(1 for d in days if entry_day < d <= at_day)


def _fill_time(fill):
    return fill.get("at") or fill.get("filled_at")


def position_opened_at(pos):
    fills = pos["book"]["fills"]
    return (fills and _fill_time(fills[0])) or pos["day"] + "T09:30:00+08:00"


def position_id(code, pos):
    return f"v22:{code}:{pos['day']}"


def buy_attempt_id(order):
    return f"v22:pending:{order['id']}"


def _rules(state, owner=None):
    current = state.get("execution_rules") or {"version": state["version"], "fee_rate": None}
    return (owner or {}).get("fee_rules", state.get("legacy_fee_rules", current)) if owner is not None else current


def _basis(state, owner=None):
    return "NET" if _rules(state, owner).get("fee_rate") is not None else "GROSS"


def _position_orders(pos, orders):
    fills = pos["book"]["fills"]
    fill_ids = {f.get("order_id") for f in fills}
    start = moment(position_opened_at(pos))
    end = moment(pos["closed_at"]) if pos.get("closed_at") else None
    migrated = {o["id"]: dict(o) for o in (pos.get("migration") or {}).get("orders", [])}
    for order in orders:
        at = moment(order["at"])
        if order["id"] in fill_ids or (order["action"] != "BUY" and at >= start and (end is None or at <= end)):
            migrated[order["id"]] = _format_order(order)
    return sorted(migrated.values(), key=lambda o: (moment(o["requested_at"]), o["id"]))


def _position_view(code, pos, state, at, days, names, orders):
    book = pos["book"]
    filled = [
        dict(f, filled_at=_fill_time(f), raw_price=f.get("raw_price") or f.get("ask" if f["action"] == "BUY" else "bid"))
        for f in book["fills"]
    ]
    opened_at = position_opened_at(pos)
    closed_at = pos.get("closed_at")
    end = moment(closed_at) if closed_at else at
    quote = None if closed_at else state.get("quotes", {}).get(code)
    qty = shares(book)
    basis = sum((decimal(lot["basis"]) for lot in book["lots"]), Decimal(0))
    initial = sum((decimal(f["amount"]) + decimal(f["fee"]) for f in filled if f["action"] == "BUY"), Decimal(0))
    price = decimal(quote["price_cny"]) if quote and quote.get("price_cny") else None
    market_value = Decimal(0) if not qty else money(price * qty) if price is not None else None
    unrealized = market_value - basis if market_value is not None and qty else None
    realized = decimal(book.get("realized", "0.00"))
    profit = realized if closed_at else realized + unrealized if unrealized is not None else None
    cost = decimal(pos["cost"])
    peak = decimal(pos["peak"])
    peak_ratio = (peak - cost) / cost if cost > 0 else None
    cur_ratio = (price - cost) / cost if (price is not None and cost > 0) else None
    related = _position_orders(pos, orders)
    pending = next((o for o in reversed(related) if o["status"] == "PENDING"), None) if not closed_at else None
    status = "CLOSED" if closed_at else "WAIT_EXIT" if pending and pending["action"] == "EXIT" else "OPEN"
    sampled_at = quote.get("observed_at") if quote else None
    elapsed = _elapsed_days(pos["day"], end.date().isoformat(), days)
    lines = pos.get("lines") or {}
    # v221 positions opened under the intraday RED light; the live follower never follows them.
    risk_flags = {k: pos[k] for k in ("fast_exit", "sys_risk_at_open", "tranche_count", "add_budget",
                                      "first_buy_at", "first_cost", "raw_buy_price", "latest_buy_price",
                                      "latest_raw_buy_price", "tranches", "t0_recovery_unlocked",
                                      "opportunity_id", "entry_anchor_price", "entry_cap_price",
                                      "entry_valid_until") if k in pos}
    if pos.get("entry_cap_price") or pos.get("opportunity_id"):
        risk_flags["entry_auth"] = dict(
            opportunity_id=pos.get("opportunity_id"),
            entry_kind="REPORT_ENTRY",
            anchor_price=pos.get("entry_anchor_price"),
            cap_price=pos.get("entry_cap_price"),
            raw_buy_price=pos.get("raw_buy_price"),
            latest_raw_buy_price=pos.get("latest_raw_buy_price"),
            valid_until=pos.get("entry_valid_until"),
            policy_version=pos.get("policy_version"),
            current_ask1_cny=(quote or {}).get("ask1_cny"),
            current_book_at=(quote or {}).get("book_observed_at") or (quote or {}).get("observed_at"),
        )
    pending_reason = None
    if pending:
        overnight = moment(pending["requested_at"]).date() < end.date()
        awaiting_review = overnight and pending.get("reviewed_day") != end.date().isoformat()
        pending_reason = "WAIT_REVIEW" if awaiting_review else pending.get("last_block") or "PENDING"
    return dict(
        id=position_id(code, pos),
        etf=code,
        display_name=(names or {}).get(code),
        primary_sector=pos["sector"],
        status=status,
        opened_at=opened_at,
        closed_at=closed_at,
        rule=_rules(state, pos),
        book=dict(book, fills=filled),
        orders=related,
        pending_reason=pending_reason,
        elapsed_trade_days=elapsed,
        position_duration_seconds=max(0, int((end - moment(opened_at)).total_seconds())) if filled and filled[0]["filled_at"] else None,
        valuation_price_at=sampled_at,
        valuation=dict(
            basis=_basis(state, pos),
            cost_basis=str(money(basis)),
            entry_cost=str(money(initial)),
            price_cny=str(price) if price is not None else None,
            shares=qty,
            market_value=str(market_value) if market_value is not None else None,
            unrealized=str(unrealized) if unrealized is not None else None,
            realized=str(realized),
            profit=str(profit) if profit is not None else None,
            return_pct=str((profit / initial * 100).quantize(Decimal(".0001"))) if profit is not None and initial else None,
        ),
        exit_view=dict(
            strategy_cost=str(cost),
            quote_tradeable=quote.get("tradeable") if quote else None,
            reduce_pending=bool(pending and pending["action"] == "REDUCE"),
            strategy_revision_id=lines.get("strategy_revision_id") or (pos.get("strategy_revision") or {}).get("id"),
            stop_ratio=lines.get("stop"),
            high_ratio=lines.get("high"),
            target_filled=pos.get("target_filled"),
            regime=pos.get("regime"),
            atr20=pos.get("atr"),
            atr_missing=lines.get("atr_missing"),
            stop_loss_price=pos.get("stop_loss_price"),
            breakeven_price=pos.get("breakeven_price"),
            breakeven_armed=pos.get("breakeven_price") is not None,
            trailing_price=pos.get("trailing_price"),
            target_ratio=lines.get("target"),
            arm_ratio=lines.get("arm"),
            drawdown_ratio=lines.get("drawdown"),
            peak_price=pos.get("peak"),
            peak_return_ratio=str(peak_ratio) if peak_ratio is not None else None,
            return_ratio=str(cur_ratio) if cur_ratio is not None else None,
            max_days=lines.get("max_days"),
            stagnant_days=lines.get("stagnant_days"),
            stagnant_return=lines.get("stagnant_return"),
            last_reprice=pos.get("last_reprice"),
            adjustments=pos.get("daily", []),
            reduced=bool(pos.get("reduced", False)),
            weak_days=list(pos.get("weak_days", [])),
            sampled_at=sampled_at,
        ),
        **risk_flags,
    )


def _pending_buy_view(order, state, names):
    code = order["etf"]
    cancelled = order["state"] == "CANCELLED"
    return dict(
        id=buy_attempt_id(order),
        etf=code,
        display_name=(names or {}).get(code),
        primary_sector=(order.get("candidate") or {}).get("sector"),
        status="CANCELLED" if cancelled else "WAIT_BUY",
        opened_at=order["at"],
        closed_at=order.get("closed_at"),
        rule=_rules(state, order),
        book={"lots": [], "fills": [], "realized": "0.00"},
        orders=[_format_order(order)],
        pending_reason=order.get("close_reason") if cancelled else order.get("last_block") or "WAIT_BOOK",
        elapsed_trade_days=0,
        valuation=dict(basis=_basis(state, order), shares=0, market_value=None, unrealized=None, realized="0.00", profit=None),
        exit_view={},
    )


def project_cycles(state, at, days, names=None, *, recent_closed=50, recent_cancelled=20):
    """Project current cycles and bounded recent history."""
    days_iso = [d.isoformat() if hasattr(d, "isoformat") else str(d) for d in days]
    orders_by_etf = defaultdict(list)
    pending, cancelled = [], []
    for order in state.get("orders", []):
        orders_by_etf[order["etf"]].append(order)
        if order["action"] == "BUY":
            if order["state"] == "PENDING":
                pending.append(order)
            elif order["state"] == "CANCELLED":
                cancelled.append(order)
    cycles = [
        _position_view(code, pos, state, at, days_iso, names, orders_by_etf[code])
        for code, pos in sorted(state.get("positions", {}).items())
    ]
    cycles.extend(_pending_buy_view(o, state, names) for o in pending)
    if recent_closed:
        cycles.extend(
            _position_view(pos["etf"], pos, state, at, days_iso, names, orders_by_etf[pos["etf"]])
            for pos in state.get("closed_cycles", [])[-recent_closed:]
        )
    if recent_cancelled:
        cycles.extend(_pending_buy_view(o, state, names) for o in cancelled[-recent_cancelled:])
    return cycles


def cycle_index(state):
    """Yield current and archived identifiers with their original entry timestamps."""
    for code, pos in state.get("positions", {}).items():
        yield position_id(code, pos), code, position_opened_at(pos), pos
    for pos in state.get("closed_cycles", []):
        yield position_id(pos["etf"], pos), pos["etf"], position_opened_at(pos), pos
    for order in state.get("orders", []):
        if order["action"] == "BUY" and order["state"] in ("PENDING", "CANCELLED"):
            yield buy_attempt_id(order), order["etf"], order["at"], order


def project_cycle(state, identifier, at, days, names=None):
    for key, code, _, row in cycle_index(state):
        old_closed_id = row.get("closed_at") and f"{key}:{row['closed_at']}"
        if identifier == key or identifier == old_closed_id:
            if "book" not in row:
                return _pending_buy_view(row, state, names)
            orders = [o for o in state.get("orders", []) if o["etf"] == code]
            return _position_view(code, row, state, at, days, names, orders)
    raise ValueError("cycle not found")

def project_totals(state, first=None, last=None):
    """Project win/loss evaluation statistics from v2.2 account state."""
    result = {b: dict(closed=0, wins=0, win_pct=None) for b in ("GROSS", "NET")}
    result.update(open_or_pending=0, cancelled_before_entry=0, entered=0, closed=0,
                  profit_statistics={b: dict(average_profit=None, average_loss=None, payoff_ratio=None)
                                     for b in ("GROSS", "NET")})
    in_range = lambda day: first is None or first <= day <= last
    grouped = defaultdict(list)
    for pos in state.get("closed_cycles", []):
        if not in_range(position_opened_at(pos)[:10]):
            continue
        grouped[_basis(state, pos)].append(decimal(pos["book"]["realized"]))
    for basis, closed_rows in grouped.items():
        wins = [r for r in closed_rows if r > 0]
        losses = [r for r in closed_rows if r < 0]
        count = len(closed_rows)
        result[basis] = dict(
            closed=count,
            wins=len(wins),
            win_pct=str((Decimal(len(wins)) * 100 / count).quantize(Decimal(".0001"))),
        )
        result["closed"] += count
        avg_gain = sum(wins) / len(wins) if wins else None
        avg_loss = sum(losses) / len(losses) if losses else None
        result["profit_statistics"][basis] = dict(
            average_profit=str(avg_gain) if avg_gain is not None else None,
            average_loss=str(avg_loss) if avg_loss is not None else None,
            payoff_ratio=str(avg_gain / abs(avg_loss)) if (avg_gain is not None and avg_loss) else None,
        )
    buy_orders = [o for o in state.get("orders", []) if o["action"] == "BUY" and in_range(o["at"][:10])]
    active_pos = sum(in_range(position_opened_at(p)[:10]) for p in state.get("positions", {}).values())
    result["open_or_pending"] = active_pos + sum(o["state"] == "PENDING" for o in buy_orders)
    result["cancelled_before_entry"] = sum(o["state"] == "CANCELLED" for o in buy_orders)
    bases = set(grouped) | {_basis(state)} | {_basis(state, pos) for pos in state.get("positions", {}).values()}
    result["basis"] = next(iter(bases)) if len(bases) == 1 else None
    result["entered"] = active_pos + result["closed"]
    return result


def qq_buy_plan(state, report_id):
    """Read the allocator's admitted prefix and queued suffix in their actual order."""
    ranked = [
        (o["candidate"], o["state"]) for o in state["orders"]
        if o["action"] == "BUY" and (o.get("candidate") or {}).get("report_id") == report_id
    ]
    ranked.extend((c, "QUEUED") for c in state["queue"] if c["report_id"] == report_id)
    admitted_codes = {c["etf"] for c, _ in ranked}
    skipped = {}
    for row in state["audit"]:
        code, reason = row.get("etf"), row["reason"]
        if row["event"] == report_id and code and code not in admitted_codes and reason.startswith("SKIP_"):
            if reason == "SKIP_ACTIVE" and code in state["positions"]:
                reason = "ALREADY_HELD"
            if reason == "SKIP_WEAK_QUOTE_UNAVAILABLE" and row.get("quote_issue"):
                reason += ":" + row["quote_issue"]
            skipped.setdefault(code, {})[reason] = None
    skipped = {code: next(iter(keys)) if len(keys) == 1 else tuple(keys) for code, keys in skipped.items()}
    return ranked, skipped


def qq_orders_and_holdings(state, report_id, prev_report_at, at, days, names=None):
    """Build (orders, holdings) inputs for notifications.visual_brief_sections."""
    days_iso = [d.isoformat() if hasattr(d, "isoformat") else str(d) for d in days]
    orders = []
    bought = defaultdict(int)
    for fill in state.get("fills", []):
        if fill["action"] == "BUY" and fill.get("order_id"):
            bought[fill["order_id"]] += fill["quantity"]
    for o in reversed(state.get("orders", [])):
        is_new = _belongs_to_report(o, report_id)
        is_pending = o["state"] == "PENDING"
        by_quote = o["id"].startswith("quotes:")
        recent_quote_order = (
            by_quote
            and o["state"] != "CANCELLED"
            and (prev_report_at is None or moment(o["at"]) > prev_report_at)
        )
        if not (is_pending or is_new or recent_quote_order):
            continue
        orders.append((
            o["etf"],
            o["action"],
            o.get("remaining"),
            o["state"],
            o.get("eligible_at"),
            is_new,
            o.get("last_block"),
            o.get("reason"),
            o.get("trigger_price"),
            bought.get(o["id"]) if o["action"] in ("BUY", "ADD") else o.get("target"),
            o.get("budget"),
        ))
    holdings = project_cycles(state, at, days_iso, names, recent_closed=0, recent_cancelled=0)
    return orders, holdings
