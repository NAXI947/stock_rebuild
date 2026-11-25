"""Persist and copy isolated manual backtest revisions."""
import json
from pathlib import Path
import re

from shared_kernel.temp_manager import store_file
from .ledger import encode, fingerprint
from .manual_portfolio import SCHEMA, execution_version, replay
from .simulator import decimal, moment
from .workspace_archive import live_cycle

REVISION = re.compile(r"manual-[a-f0-9]{32}\Z")


class ManualCases:
    def __init__(self, directory):
        self.directory = Path(directory)
        project = Path(__file__).resolve().parents[2]
        if (not self.directory.is_absolute() or self.directory.resolve() != self.directory
                or not self.directory.is_dir() or self.directory.stat().st_mode & 0o077
                or self.directory.is_relative_to(project)):
            raise ValueError("manual case store requires a private directory outside the project")

    def get(self, revision):
        if not REVISION.fullmatch(revision):
            raise ValueError("invalid manual revision")
        file = self.directory / (revision + ".json")
        if file.is_symlink():
            raise ValueError("invalid manual revision path")
        with file.open(encoding="utf-8") as stream:
            return json.load(stream)

    def save(self, manager, bundle, *, parent=None):
        if parent is not None:
            self.get(parent)
        result = replay(bundle)
        identity = "manual-" + fingerprint([execution_version(bundle), parent, bundle])[:32]
        record = {"schema_version": "stock-v4-manual-revision-v1", "revision": identity,
                  "parent_revision": parent, "input": bundle, "result": result}
        store_file(manager, self.directory, identity + ".json", encode(record).encode())
        return record


def copy_auto(ledger, cycle_id, *, cutoff=None):
    """Read a Stage 2 automatic cycle and quote evidence from one database snapshot."""
    with ledger._connect() as conn, conn.transaction():
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        if cycle_id.startswith("v22:"):
            return _copy_v22(conn, ledger.ns, cycle_id, cutoff)
        row = conn.execute(
            """SELECT c.body,c.opened_at,r.config,r.watermark,r.origin
               FROM cycles c JOIN runs r ON c.ns=r.ns WHERE c.ns=%s AND c.id=%s""",
            (ledger.ns, cycle_id),
        ).fetchone()
        if not row or row[4] != ledger.origin:
            raise ValueError("automatic cycle unavailable in the selected run")
        raw, opened, raw_config, watermark, origin = row
        cycle, config = json.loads(raw), json.loads(raw_config)
        end = moment(cutoff or watermark)
        if end > moment(watermark) or end < moment(opened):
            raise ValueError("manual copy cutoff outside the recorded automatic run")
        quotes = conn.execute(
            """SELECT payload FROM events WHERE ns=%s AND kind='quote' AND payload->>'etf'=%s
               AND at >= %s AND at <= %s ORDER BY at,id LIMIT 100001""",
            (ledger.ns, cycle["etf"], moment(opened).isoformat(), end.isoformat()),
        ).fetchall()
    rule = cycle["rule"]
    actions = {"BUY": ("BUY", "CASH_RATIO", "1"),
               "REDUCE": ("REDUCE", "POSITION_RATIO", rule["reduce_ratio"]),
               "EXIT": ("SELL", "ALL", None)}
    nodes, original_ids = [], []
    for order in cycle["orders"]:
        at = moment(order["requested_at"])
        if at > end:
            continue
        action, mode, size = actions[order["action"]]
        nodes.append(dict(id="auto-node-" + str(len(nodes) + 1), etf=cycle["etf"], at=at.isoformat(),
                          action=action, size_mode=mode, size=size))
        original_ids.append(order["id"])
    history = [json.loads(row[0]) for row in quotes]
    if origin == "FROZEN":
        for quote in history:
            quote["price_kind"] = "ASSUMED"
    return dict(schema_version=SCHEMA, calendar=config["calendar"], cutoff=end.isoformat(),
                instruments={cycle["etf"]:cycle["unit"]}, initial_cash=rule["initial_cash"],
                costs={key:rule[key] for key in ("fee_rate","minimum_fee","slippage_bps")},
                price_mode="HISTORICAL" if origin == "LIVE" else "ASSUMPTION", nodes=nodes, quotes=history,
                source=dict(kind="STAGE2_AUTOMATIC_CYCLE", origin=origin, namespace=ledger.ns,
                            cycle_id=cycle_id, automatic_order_ids=original_ids))


def v22_quote_history(conn, ns, code, first, cutoff, limit):
    """Adapt captured LIVE quotes while preserving both recorded time axes."""
    rows = conn.execute(
        """SELECT event_id, quote FROM v22_quotes WHERE ns=%s AND etf=%s
           AND observed_at BETWEEN %s AND %s ORDER BY observed_at, event_id LIMIT %s""",
        (ns, code, first, cutoff, limit + 1),
    ).fetchall()
    if len(rows) > limit:
        return None
    quotes = []
    for event_id, body in rows:
        raw = json.loads(body)
        observed = raw["observed_at"]
        received = raw.get("received_at")
        if received is None and event_id.startswith("quotes:"):
            received = event_id.removeprefix("quotes:")
        if received is None:
            continue
        observed_at, received_at = moment(observed), moment(received)
        if not observed_at <= received_at <= cutoff:
            continue
        lag = received_at - observed_at
        quotes.append(dict(
            id=f"v22:{event_id}:{code}", kind="quote", etf=code,
            source=raw.get("source") or "v22_quotes", observed_at=observed, received_at=received,
            price_cny=raw["price_cny"], tradeable=raw.get("tradeable") is True,
            revision=(lag.days * 86400 + lag.seconds) * 1000000 + lag.microseconds,
        ))
    return quotes


def _copy_v22(conn, ns, cycle_id, cutoff):
    cycle, state, calendar = live_cycle(conn, ns, cycle_id)
    fills = cycle["book"]["fills"]
    if not fills:
        raise ValueError("automatic cycle has no buy fill to copy")
    watermark = moment(state["last_event_at"])
    end = moment(cutoff or cycle["closed_at"] or state["last_event_at"])
    if end > watermark or end < moment(cycle["opened_at"]):
        raise ValueError("manual copy cutoff outside the recorded automatic run")
    buy_fill = next(f for f in fills if f["action"] == "BUY")
    buy_order = next((o for o in cycle["orders"] if o["id"] == buy_fill.get("order_id")), None)
    entry_at = buy_order["requested_at"] if buy_order else buy_fill["filled_at"]
    spent = decimal(buy_fill["amount"]) + decimal(buy_fill["fee"])
    budget = decimal(buy_order["budget"]) if buy_order and buy_order.get("budget") is not None else spent
    code = cycle["etf"]
    nodes = [dict(id="auto-node-1", etf=code, at=entry_at, action="BUY",
                  size_mode="AMOUNT", size=str(max(spent, budget)))]
    order_ids = [buy_fill["order_id"]]
    for order in cycle["orders"]:
        if order["action"] not in ("REDUCE", "EXIT") or moment(order["requested_at"]) > end:
            continue
        target = order["target"]
        if order["status"] in ("CANCELLED", "SUPERSEDED"):
            target = sum(f["quantity"] for f in fills if f.get("order_id") == order["id"] and moment(f["filled_at"]) <= end)
            if not target:
                continue
        if order["action"] == "EXIT" and order["status"] not in ("CANCELLED", "SUPERSEDED"):
            action, mode, size = "SELL", "ALL", None
        else:
            action, mode, size = ("REDUCE" if order["action"] == "REDUCE" else "SELL"), "SHARES", target
        nodes.append(dict(id=f"auto-node-{len(nodes) + 1}", etf=code, at=order["requested_at"],
                          action=action, size_mode=mode, size=size))
        order_ids.append(order["id"])
    quotes = v22_quote_history(conn, ns, code, moment(entry_at), end, 100000)
    if not quotes:
        if quotes is None:
            raise ValueError("automatic cycle quote range exceeds replay limit")
        raise ValueError("automatic cycle has no saved quotes in its replay window")
    costs = {key: cycle["rule"].get(key) for key in ("fee_rate", "minimum_fee", "slippage_bps")}
    return dict(
        schema_version=SCHEMA, calendar=calendar, cutoff=end.isoformat(), instruments={code: 100},
        initial_cash=str(max(spent, budget)), costs=costs, price_mode="HISTORICAL", nodes=nodes, quotes=quotes,
        source=dict(kind="V22_AUTOMATIC_CYCLE", origin="LIVE", namespace=ns, cycle_id=cycle["id"],
                    automatic_order_ids=order_ids,
                    automatic_fills=[f for f in fills if moment(f["filled_at"]) <= end]),
    )
