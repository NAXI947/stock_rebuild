"""Simulated cycles opened under the intraday RED light, which the live follower never follows.

A read-only comparison for the workbench: what the simulation made of each such cycle, and what the
same entry would have been at the live strategy capital of that day. It never emits orders and never
writes a ledger. The live capital comes from the follower's own ledger through the position relay
(``skipped_cycles`` in the latest QMT snapshot); without it only the simulated side is shown.
"""
from decimal import Decimal
import json

from .simulator import decimal, moment, money
from .v22_views import cycle_index, project_cycle, read_etf_names, read_live_account

LOT = 100
RATIO_QUANT = Decimal("0.000001")


def _snapshot_skips(conn, ns):
    exists = conn.execute("SELECT to_regclass('qmt_live_snapshots')").fetchone()
    if not exists or not exists[0]:
        return {}
    row = conn.execute("SELECT body FROM qmt_live_snapshots WHERE ns=%s ORDER BY snapshot_at DESC LIMIT 1",
                       (ns,)).fetchone()
    skips = json.loads(row[0]).get("skipped_cycles") if row else None
    return skips if isinstance(skips, dict) else {}


def _row(cycle, sim_capital, skip):
    """One cycle: the simulated result and the same entry scaled to the live capital of that day."""
    buys = [fill for fill in cycle["book"]["fills"] if fill["action"] == "BUY"]
    shares = sum(fill["quantity"] for fill in buys)
    price = decimal(buys[0]["raw_price"]) if buys and buys[0].get("raw_price") else None
    valuation = cycle["valuation"]
    profit = decimal(valuation["profit"]) if valuation.get("profit") is not None else None
    live = dict(capital=None, ratio=None, shares=None, amount=None, profit=None)
    capital = decimal(skip["capital"]) if skip and skip.get("capital") else None
    if capital is not None and shares:
        # Same arithmetic as the follower: k = live capital / simulated capital, whole lots, rounded down.
        ratio = capital / sim_capital
        live_shares = int(ratio * shares // LOT) * LOT
        live = dict(capital=str(capital), ratio=str(ratio.quantize(RATIO_QUANT)), shares=live_shares,
                    amount=str(money(price * live_shares)) if price is not None else None,
                    profit=str(money(profit * live_shares / shares)) if profit is not None else None)
    return dict(
        cycle_id=cycle["id"], etf=cycle["etf"], name=cycle.get("display_name"), sector=cycle.get("primary_sector"),
        status=cycle["status"], opened_at=cycle["opened_at"], closed_at=cycle.get("closed_at"),
        sim=dict(shares=shares, price=str(price) if price is not None else None, entry_cost=valuation["entry_cost"],
                 profit=valuation.get("profit"), return_pct=valuation.get("return_pct")),
        live=live,
        skip=dict(reason=skip["reason"], skipped_at=skip["skipped_at"]) if skip else None,
    )


def _total(rows, side, key):
    values = [decimal(row[side][key]) for row in rows if row[side].get(key) is not None]
    return str(money(sum(values, Decimal(0)))) if values else None


def read(ledger, calendar, now):
    with ledger._connect() as conn, conn.transaction():
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        state = read_live_account(conn, ledger.ns)
        skips = _snapshot_skips(conn, ledger.ns) if state else {}
        names = read_etf_names(conn, ledger.ns, now) if state else {}
    rows = []
    if state:
        at = moment(state["last_event_at"]) if state.get("last_event_at") else now
        sim_capital = decimal(state["capital"])
        for key, _, _, position in cycle_index(state):
            if "book" not in position or position.get("sys_risk_at_open") is not True:
                continue
            # A closed cycle is addressed with its closing time, which keeps same-day re-entries apart.
            identifier = f"{key}:{position['closed_at']}" if position.get("closed_at") else key
            rows.append(_row(project_cycle(state, identifier, at, calendar, names), sim_capital, skips.get(key)))
    rows.sort(key=lambda row: row["opened_at"], reverse=True)
    closed = [row for row in rows if row["status"] == "CLOSED"]
    return dict(
        observed_at=now.isoformat(),
        sim_capital=state["capital"] if state else None,
        totals=dict(
            cycles=len(rows), closed=len(closed), open=len(rows) - len(closed),
            closed_wins=sum(decimal(row["sim"]["profit"]) > 0 for row in closed if row["sim"]["profit"] is not None),
            sim_profit=_total(rows, "sim", "profit"),
            live_estimated=sum(row["live"]["shares"] is not None for row in rows),
            live_amount=_total(rows, "live", "amount"),
            live_profit=_total(rows, "live", "profit"),
        ),
        cycles=rows,
    )
