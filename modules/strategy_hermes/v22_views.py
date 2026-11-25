"""Project LIVE v2.2 account state into QQ brief and workbench read models."""

from decimal import Decimal
import json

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


def account_summary(state):
    """Compact account pool summary for workbench overview."""
    used = sum(
        (decimal(lot["basis"]) for pos in state["positions"].values() for lot in pos["book"]["lots"]),
        Decimal(0),
    )
    pending_buys = [o for o in state["orders"] if o["action"] == "BUY" and o["state"] == "PENDING"]
    reserved = sum((decimal(o["budget"]) for o in pending_buys), Decimal(0))
    pending_orders = [o for o in state["orders"] if o["state"] == "PENDING"]
    return dict(
        version=state["version"],
        capital=state["capital"],
        cash=state["cash"],
        used=str(money(used)),
        reserved=str(money(reserved)),
        regime=state.get("regime"),
        positions_count=len(state["positions"]),
        pending_orders_count=len(pending_orders),
        closed_cycles_count=len(state.get("closed_cycles", [])),
        failures=state.get("failures", 0),
        paused=bool(state.get("paused", False)),
        alerts=list(state.get("alerts", [])),
        last_event_at=state.get("last_event_at"),
    )


def _format_order(item):
    return dict(
        id=item["id"],
        action=item["action"],
        status=item["state"],
        target=item.get("target") or 0,
        remaining=item.get("remaining") or 0,
        eligible_at=item.get("eligible_at"),
        trigger_reason=item.get("reason"),
        trigger_price=item.get("trigger_price"),
        requested_at=item.get("at"),
        closed_at=item.get("closed_at"),
        last_block=item.get("last_block"),
    )


def _elapsed_days(entry_day, at_day, days):
    return sum(1 for d in days if entry_day < d <= at_day)


def _position_view(code, pos, state, at, days, names, *, closed=False):
    book = pos["book"]
    quote = state.get("quotes", {}).get(code)
    qty = shares(book)
    basis = sum((decimal(lot["basis"]) for lot in book["lots"]), Decimal(0))
    price = decimal(quote["price_cny"]) if quote and quote.get("price_cny") else None
    market_value = money(price * qty) if (price is not None and qty > 0) else Decimal(0)
    unrealized = money(market_value - basis) if (price is not None and qty > 0) else None
    cost = decimal(pos["cost"])
    peak = decimal(pos["peak"])
    peak_ratio = (peak - cost) / cost if cost > 0 else None
    cur_ratio = (price - cost) / cost if (price is not None and cost > 0) else None
    related = [_format_order(o) for o in state["orders"] if o["etf"] == code]
    pending = next((o for o in reversed(related) if o["status"] == "PENDING"), None)
    if closed:
        status = "CLOSED"
    elif pending and pending["action"] == "EXIT":
        status = "WAIT_EXIT"
    else:
        status = "OPEN"
    at_day = (moment(pos["closed_at"]).date().isoformat() if closed and pos.get("closed_at") else at.date().isoformat())
    rules_snap = state.get("execution_rules") or {"version": state["version"], "fee_rate": None}
    cycle_id = f"v22:{code}:{pos['day']}" + (f":{pos['closed_at']}" if closed and pos.get("closed_at") else "")
    return dict(
        id=cycle_id,
        etf=code,
        display_name=(names or {}).get(code),
        primary_sector=pos["sector"],
        status=status,
        opened_at=pos["day"] + "T09:30:00+08:00",
        closed_at=pos.get("closed_at") if closed else None,
        rule=rules_snap,
        book=book,
        orders=related,
        pending_reason=pending.get("last_block") if pending else None,
        elapsed_trade_days=_elapsed_days(pos["day"], at_day, days),
        valuation=dict(
            basis=str(money(basis)),
            market_value=str(market_value) if price is not None else None,
            unrealized=str(unrealized) if unrealized is not None else None,
            realized=book.get("realized", "0.00"),
        ),
        exit_view=dict(
            regime=pos.get("regime"),
            stop_loss_price=pos.get("stop_loss_price"),
            breakeven_price=pos.get("breakeven_price"),
            breakeven_armed=pos.get("breakeven_price") is not None,
            trailing_price=pos.get("trailing_price"),
            peak_price=pos.get("peak"),
            peak_return_ratio=str(peak_ratio) if peak_ratio is not None else None,
            return_ratio=str(cur_ratio) if cur_ratio is not None else None,
            max_days=(pos.get("lines") or {}).get("max_days"),
            stagnant_days=(pos.get("lines") or {}).get("stagnant_days"),
            reduced=bool(pos.get("reduced", False)),
            weak_days=list(pos.get("weak_days", [])),
            sampled_at=quote.get("observed_at") if quote else None,
        ),
    )


def _pending_buy_view(order, state, names):
    code = order["etf"]
    rules_snap = state.get("execution_rules") or {"version": state["version"], "fee_rate": None}
    return dict(
        id=f"v22:pending:{order['id']}",
        etf=code,
        display_name=(names or {}).get(code),
        primary_sector=(order.get("candidate") or {}).get("sector"),
        status="WAIT_BUY",
        opened_at=order["at"],
        closed_at=None,
        rule=rules_snap,
        book={"lots": [], "fills": [], "realized": "0.00"},
        orders=[_format_order(order)],
        pending_reason=order.get("last_block") or "WAIT_BOOK",
        elapsed_trade_days=0,
        valuation=dict(basis="0.00", market_value=None, unrealized=None, realized="0.00"),
        exit_view={},
    )


def project_cycles(state, at, days, names=None):
    """Project active positions, pending buys, and recent closed cycles."""
    days_iso = [d.isoformat() if hasattr(d, "isoformat") else str(d) for d in days]
    cycles = []
    for code, pos in sorted(state.get("positions", {}).items()):
        cycles.append(_position_view(code, pos, state, at, days_iso, names, closed=False))
    for order in state.get("orders", []):
        if order["action"] == "BUY" and order["state"] == "PENDING":
            cycles.append(_pending_buy_view(order, state, names))
    for pos in state.get("closed_cycles", [])[-50:]:
        cycles.append(_position_view(pos["etf"], pos, state, at, days_iso, names, closed=True))
    return cycles


def project_totals(state, first=None, last=None):
    """Project win/loss evaluation statistics from v2.2 account state."""
    basis = "NET" if (state.get("execution_rules") or {}).get("fee_rate") is not None else "GROSS"
    result = {b: dict(closed=0, wins=0, win_pct=None) for b in ("GROSS", "NET")}
    result.update(open_or_pending=0, cancelled_before_entry=0, entered=0, closed=0, profit_statistics={})
    closed_rows = []
    for pos in state.get("closed_cycles", []):
        fills = (pos.get("book") or {}).get("fills") or []
        entry_day = (fills[0].get("at") or fills[0].get("filled_at") or pos["day"])[:10] if fills else pos["day"]
        if first is not None and not (first <= entry_day <= last):
            continue
        closed_rows.append(decimal((pos.get("book") or {}).get("realized") or "0"))
    if closed_rows:
        wins = [r for r in closed_rows if r > 0]
        losses = [r for r in closed_rows if r < 0]
        count = len(closed_rows)
        result[basis] = dict(
            closed=count,
            wins=len(wins),
            win_pct=str((Decimal(len(wins)) * 100 / count).quantize(Decimal(".0001"))),
        )
        result["closed"] = count
        avg_gain = sum(wins) / len(wins) if wins else None
        avg_loss = sum(losses) / len(losses) if losses else None
        result["profit_statistics"][basis] = dict(
            average_profit=str(avg_gain) if avg_gain is not None else None,
            average_loss=str(avg_loss) if avg_loss is not None else None,
            payoff_ratio=str(avg_gain / abs(avg_loss)) if (avg_gain is not None and avg_loss) else None,
        )
    pending_buys = [o for o in state.get("orders", []) if o["action"] == "BUY" and o["state"] == "PENDING"]
    cancelled_buys = [o for o in state.get("orders", []) if o["action"] == "BUY" and o["state"] == "CANCELLED"]
    active_pos = len(state.get("positions", {}))
    result["open_or_pending"] = active_pos + len(pending_buys)
    result["cancelled_before_entry"] = len(cancelled_buys)
    result["entered"] = active_pos + result["closed"]
    return result


def qq_orders_and_holdings(state, report_id, prev_report_at, at, days, names=None):
    """Build (orders, holdings) inputs for notifications.visual_brief_sections."""
    days_iso = [d.isoformat() if hasattr(d, "isoformat") else str(d) for d in days]
    orders = []
    for o in reversed(state.get("orders", [])):
        is_new = o["id"].startswith(report_id + ":")
        is_pending = o["state"] == "PENDING"
        by_quote = o["id"].startswith("quotes:")
        recent_quote_exit = (
            by_quote
            and o["state"] != "CANCELLED"
            and (prev_report_at is None or moment(o["at"]) > prev_report_at)
        )
        if not (is_pending or is_new or recent_quote_exit):
            continue
        orders.append((
            o["etf"],
            o["action"],
            o.get("remaining") or 0,
            o["state"],
            o.get("eligible_at"),
            is_new,
            o.get("last_block"),
            o.get("reason"),
            o.get("trigger_price"),
            o.get("target") or 0,
        ))
    holdings = []
    for code, pos in sorted(state.get("positions", {}).items()):
        holdings.append(_position_view(code, pos, state, at, days_iso, names, closed=False))
    for o in state.get("orders", []):
        if o["action"] == "BUY" and o["state"] == "PENDING":
            holdings.append(_pending_buy_view(o, state, names))
    return orders, holdings
