"""Idempotent actual-trade recording, fee rules, fee confirmation, and FIFO views."""
from collections import defaultdict
from datetime import date, datetime, timedelta
from decimal import Decimal, localcontext
import json
import re

from .ledger import encode
from .simulator import CHINA, CODE, PRECISION, Calendar, decimal, integer, moment, money

IDENTIFIER = re.compile(r"[A-Za-z0-9_-]{8,96}\Z")
LIMIT = 5000
ALLOWED_SOURCES = ("MANUAL", "QMT_SYNC")
ALLOWED_FEE_SOURCES = ("MANUAL_CONFIRMED", "BROKER_ACTUAL", "ESTIMATED", "NONE")
DEFAULT_FEE_RULES = {
    "etf_commission_rate": "0.00025",
    "etf_min_fee_cny": "0",
    "transfer_fee_rate": "0",
    "stamp_duty_sell_rate": "0",
}


class FillConflict(ValueError):
    pass


class FillNotFound(Exception):
    pass


def _fmt_dec(value):
    d = Decimal(value) if not isinstance(value, Decimal) else value
    if d == 0:
        return "0"
    s = format(d, "f")
    return s.rstrip("0").rstrip(".") if "." in s else s


def _fee_rules_table_exists(conn):
    row = conn.execute("SELECT to_regclass('actual_fee_rules')").fetchone()
    return bool(row and row[0])


def _normalize_fee_rules(payload):
    if not isinstance(payload, dict):
        raise ValueError("fee rules must be a JSON object")
    out = {}
    for key, default in DEFAULT_FEE_RULES.items():
        raw = payload.get(key, default)
        if raw in (None, ""):
            raw = default
        val = decimal(str(raw))
        if val < 0:
            raise ValueError(f"{key} must be non-negative")
        if key != "etf_min_fee_cny" and val > Decimal("0.1"):
            raise ValueError(f"{key} out of reasonable rate range")
        if key == "etf_min_fee_cny" and val > Decimal("1000"):
            raise ValueError("etf_min_fee_cny out of range")
        out[key] = _fmt_dec(val)
    return out


def read_fee_rules(ledger):
    """Read namespace ETF actual fee rules, falling back to real-account defaults."""
    with ledger._connect() as conn:
        if not _fee_rules_table_exists(conn):
            return dict(DEFAULT_FEE_RULES, updated_at=None, is_default=True)
        row = conn.execute(
            "SELECT updated_at, body FROM actual_fee_rules WHERE ns=%s",
            (ledger.ns,),
        ).fetchone()
    if not row:
        return dict(DEFAULT_FEE_RULES, updated_at=None, is_default=True)
    body = json.loads(row[1]) if isinstance(row[1], str) else dict(row[1])
    normalized = _normalize_fee_rules(body)
    return dict(
        normalized,
        updated_at=row[0].astimezone(CHINA).isoformat() if row[0] else None,
        is_default=False,
    )


def save_fee_rules(ledger, payload):
    """Persist per-namespace actual fee rules without affecting simulation tables."""
    normalized = _normalize_fee_rules(payload)
    with ledger._connect() as conn, conn.transaction():
        conn.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",
            (ledger.ns + ":actual-fee-rules",),
        )
        conn.execute(
            """INSERT INTO actual_fee_rules(ns, updated_at, body)
               VALUES (%s, clock_timestamp(), %s)
               ON CONFLICT (ns) DO UPDATE
                 SET updated_at = clock_timestamp(),
                     body = EXCLUDED.body""",
            (ledger.ns, encode(normalized)),
        )
        row = conn.execute(
            "SELECT updated_at, body FROM actual_fee_rules WHERE ns=%s",
            (ledger.ns,),
        ).fetchone()
    body = json.loads(row[1]) if isinstance(row[1], str) else dict(row[1])
    return dict(
        _normalize_fee_rules(body),
        updated_at=row[0].astimezone(CHINA).isoformat() if row[0] else None,
        is_default=False,
    )


def estimate_fee(side, price_cny, quantity, rules=None):
    """Estimate actual ETF fee under configured fee rules using half-up fen rounding."""
    if side not in ("BUY", "SELL"):
        raise ValueError("invalid side for fee estimation")
    qty = integer(quantity)
    price = decimal(str(price_cny))
    if price <= 0:
        raise ValueError("invalid price for fee estimation")
    cfg = _normalize_fee_rules(rules or DEFAULT_FEE_RULES)
    gross = price * qty
    comm_rate = decimal(cfg["etf_commission_rate"])
    min_fee = decimal(cfg["etf_min_fee_cny"])
    transfer_rate = decimal(cfg["transfer_fee_rate"])
    stamp_rate = decimal(cfg["stamp_duty_sell_rate"])
    with localcontext(PRECISION):
        commission = money(gross * comm_rate)
        if min_fee > 0 and gross > 0:
            commission = max(commission, money(min_fee))
        transfer = money(gross * transfer_rate)
        stamp = money(gross * stamp_rate) if side == "SELL" else Decimal("0.00")
        total = money(commission + transfer + stamp)
    return str(total.normalize())


def _normalize_fill_row(row):
    request_id, code, side = row["request_id"], row["etf"], row["side"]
    if (
        not isinstance(request_id, str)
        or not IDENTIFIER.fullmatch(request_id)
        or not CODE.fullmatch(code)
        or side not in ("BUY", "SELL")
    ):
        raise ValueError("invalid actual fill identity")
    at = moment(row["executed_at"])
    if at > datetime.now(CHINA) + timedelta(minutes=1):
        raise ValueError("actual fill time is in the future")
    price = decimal(row["price_cny"])
    fees = decimal(row["fees_cny"]) if row.get("fees_cny") not in ("", None) else None
    quantity = integer(row["quantity"]) if row.get("quantity") is not None else None
    if price <= 0 or (fees is not None and fees < 0):
        raise ValueError("invalid actual price or fee")
    body = dict(
        request_id=request_id,
        etf=code,
        side=side,
        executed_at=at.isoformat(),
        price_cny=str(price.normalize()),
        quantity=quantity,
        fees_cny=str(fees.normalize()) if fees is not None else None,
    )
    if "source" in row and row["source"] is not None:
        if row["source"] not in ALLOWED_SOURCES:
            raise ValueError("invalid fill source")
        body["source"] = row["source"]
    if "fee_source" in row and row["fee_source"] is not None:
        if row["fee_source"] not in ALLOWED_FEE_SOURCES:
            raise ValueError("invalid fee_source")
        body["fee_source"] = row["fee_source"]
    if "fee_note" in row and row["fee_note"] not in (None, ""):
        note = str(row["fee_note"]).strip()
        if len(note) > 120:
            raise ValueError("fee_note too long")
        if note:
            body["fee_note"] = note
    return request_id, at, body


def _core_identity(body):
    return (
        body.get("request_id"),
        body.get("etf"),
        body.get("side"),
        body.get("executed_at"),
        body.get("price_cny"),
        body.get("quantity"),
    )


def record(ledger, row):
    request_id, at, body = _normalize_fill_row(row)
    with ledger._connect() as conn, conn.transaction():
        conn.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",
            (ledger.ns + ":actual-trades",),
        )
        previous = conn.execute(
            "SELECT body FROM actual_trades WHERE ns=%s AND request_id=%s",
            (ledger.ns, request_id),
        ).fetchone()
        if previous:
            prev_body = json.loads(previous[0])
            if prev_body != body:
                raise FillConflict("request ID reused for a different fill")
            return body, False
        count, = conn.execute(
            "SELECT count(*) FROM actual_trades WHERE ns=%s", (ledger.ns,)
        ).fetchone()
        if count >= LIMIT:
            raise ValueError("actual ledger exceeds current display bound")
        conn.execute(
            "INSERT INTO actual_trades(ns,request_id,executed_at,body) VALUES (%s,%s,%s,%s)",
            (ledger.ns, request_id, at, encode(body)),
        )
    return body, True


def record_from_sync(ledger, row, *, rules=None):
    """Idempotently ingest a QMT synced fill without clobbering manually confirmed fees."""
    incoming = dict(row)
    raw_fee = incoming.get("fees_cny")
    has_positive_broker_fee = False
    if raw_fee not in (None, ""):
        parsed_fee = decimal(str(raw_fee))
        if parsed_fee > 0:
            has_positive_broker_fee = True
    if has_positive_broker_fee:
        incoming["fees_cny"] = str(decimal(str(raw_fee)).normalize())
        incoming["fee_source"] = "BROKER_ACTUAL"
    elif incoming.get("quantity") is not None:
        incoming["fees_cny"] = estimate_fee(
            incoming["side"], incoming["price_cny"], incoming["quantity"], rules=rules
        )
        incoming["fee_source"] = "ESTIMATED"
    else:
        incoming["fees_cny"] = None
        incoming["fee_source"] = "NONE"
    incoming["source"] = "QMT_SYNC"

    request_id, at, body = _normalize_fill_row(incoming)
    with ledger._connect() as conn, conn.transaction():
        conn.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",
            (ledger.ns + ":actual-trades",),
        )
        previous = conn.execute(
            "SELECT body FROM actual_trades WHERE ns=%s AND request_id=%s",
            (ledger.ns, request_id),
        ).fetchone()
        if previous:
            prev_body = json.loads(previous[0])
            if _core_identity(prev_body) != _core_identity(body):
                raise FillConflict("request ID reused for a different fill")
            prev_fee_source = prev_body.get("fee_source")
            if prev_fee_source == "MANUAL_CONFIRMED":
                return prev_body, False
            should_upgrade = (
                prev_body.get("fees_cny") is None
                or (body.get("fee_source") == "BROKER_ACTUAL" and prev_fee_source != "BROKER_ACTUAL")
            )
            if should_upgrade:
                updated = dict(prev_body)
                updated["fees_cny"] = body["fees_cny"]
                updated["source"] = "QMT_SYNC"
                updated["fee_source"] = body["fee_source"]
                conn.execute(
                    "UPDATE actual_trades SET body=%s WHERE ns=%s AND request_id=%s",
                    (encode(updated), ledger.ns, request_id),
                )
                return updated, False
            return prev_body, False
        count, = conn.execute(
            "SELECT count(*) FROM actual_trades WHERE ns=%s", (ledger.ns,)
        ).fetchone()
        if count >= LIMIT:
            raise ValueError("actual ledger exceeds current display bound")
        conn.execute(
            "INSERT INTO actual_trades(ns,request_id,executed_at,body) VALUES (%s,%s,%s,%s)",
            (ledger.ns, request_id, at, encode(body)),
        )
    return body, True


def adjust_fee(ledger, payload):
    """Confirm or correct actual commission/fee on an existing fill."""
    if not isinstance(payload, dict):
        raise ValueError("invalid fee adjustment payload")
    request_id = payload.get("request_id")
    if not isinstance(request_id, str) or not IDENTIFIER.fullmatch(request_id):
        raise ValueError("invalid request_id")
    raw_fee = payload.get("fees_cny")
    if raw_fee in (None, ""):
        raise ValueError("fees_cny is required")
    fees = decimal(str(raw_fee))
    if fees < 0:
        raise ValueError("fees_cny must be non-negative")
    note_raw = payload.get("fee_note")
    note = str(note_raw).strip() if note_raw not in (None, "") else None
    if note and len(note) > 120:
        raise ValueError("fee_note too long")

    with ledger._connect() as conn, conn.transaction():
        conn.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",
            (ledger.ns + ":actual-trades",),
        )
        previous = conn.execute(
            "SELECT body FROM actual_trades WHERE ns=%s AND request_id=%s",
            (ledger.ns, request_id),
        ).fetchone()
        if not previous:
            raise FillNotFound("actual fill not found")
        updated = json.loads(previous[0])
        updated["fees_cny"] = str(fees.normalize())
        updated["source"] = updated.get("source") or (
            "QMT_SYNC" if request_id.startswith("qmt-") else "MANUAL"
        )
        updated["fee_source"] = "MANUAL_CONFIRMED"
        if note:
            updated["fee_note"] = note
        else:
            updated.pop("fee_note", None)
        conn.execute(
            "UPDATE actual_trades SET body=%s WHERE ns=%s AND request_id=%s",
            (encode(updated), ledger.ns, request_id),
        )
    return updated


def _enrich_fill(fill):
    qty = fill.get("quantity")
    price = decimal(fill["price_cny"])
    amount_cny = str(money(price * qty)) if qty is not None else None
    source = fill.get("source") or (
        "QMT_SYNC" if str(fill.get("request_id", "")).startswith("qmt-") else "MANUAL"
    )
    fee_source = fill.get("fee_source") or (
        "MANUAL_CONFIRMED" if fill.get("fees_cny") is not None else "NONE"
    )
    item = dict(fill)
    item["amount_cny"] = amount_cny
    item["source"] = source
    item["fee_source"] = fee_source
    return item


def closed_performance_bucket(cycles):
    """Win rate and payoff ratio of live round trips (position 0 -> open -> 0), net of fees."""
    pnl = [c["_pnl"] for c in cycles]
    wins = [x for x in pnl if x > 0]
    losses = [abs(x) for x in pnl if x < 0]
    avg_win = money(sum(wins, Decimal("0")) / len(wins)) if wins else None
    avg_loss = money(sum(losses, Decimal("0")) / len(losses)) if losses else None
    return dict(
        closed=len(cycles), wins=len(wins), losses=len(losses), flat=len(pnl) - len(wins) - len(losses),
        win_pct=str((Decimal(len(wins)) * 100 / len(cycles)).quantize(Decimal("0.01"))) if cycles else None,
        average_profit_cny=str(avg_win) if avg_win is not None else None,
        average_loss_cny=str(avg_loss) if avg_loss is not None else None,
        payoff_ratio=str((avg_win / avg_loss).quantize(Decimal("0.01"))) if avg_win is not None and avg_loss else None,
        realized_pnl_cny=str(money(sum(pnl, Decimal("0.00")))),
    )


def read(ledger, days, now):
    fee_rules = read_fee_rules(ledger)
    with ledger._connect() as conn:
        rows = conn.execute(
            "SELECT body FROM actual_trades WHERE ns=%s AND executed_at<=%s ORDER BY executed_at,created_at,request_id",
            (ledger.ns, now),
        ).fetchall()
    raw_fills = [json.loads(row[0]) for row in rows]
    fills = [_enrich_fill(f) for f in raw_fills]
    calendar = Calendar(days) if days else None
    lots, incomplete = defaultdict(list), set()
    issues = {}
    backfills = {}
    realized_by_etf = defaultdict(Decimal)
    realized_known = defaultdict(lambda: True)
    fees_by_etf = defaultdict(Decimal)
    fees_known = defaultdict(lambda: True)
    buy_stats = defaultdict(lambda: [0, Decimal("0.00")])
    sell_stats = defaultdict(lambda: [0, Decimal("0.00")])
    all_codes = set()
    active_cycle, closed_cycles = {}, []

    with localcontext(PRECISION):
        for fill in fills:
            code, quantity = fill["etf"], fill["quantity"]
            all_codes.add(code)
            if fill.get("fees_cny") is not None:
                fees_by_etf[code] += decimal(fill["fees_cny"])
            else:
                fees_known[code] = False
            if quantity is not None:
                gross = money(decimal(fill["price_cny"]) * quantity)
                if fill["side"] == "BUY":
                    buy_stats[code][0] += quantity
                    buy_stats[code][1] += gross
                else:
                    sell_stats[code][0] += quantity
                    sell_stats[code][1] += gross

            if code in incomplete:
                continue
            day = moment(fill["executed_at"]).date()
            if quantity is None:
                incomplete.add(code)
                active_cycle.pop(code, None)
                issues[code] = ("MISSING_QUANTITY", "存在未填份额的成交记录，无法计算持仓")
                continue
            if not calendar or day not in calendar.days:
                incomplete.add(code)
                active_cycle.pop(code, None)
                issues[code] = ("NON_TRADING_DAY", f"成交日期 {day.isoformat()} 不在当前日历内")
                continue
            if fill["side"] == "BUY":
                unlock = calendar.next(day)
                if unlock is None:
                    incomplete.add(code)
                    active_cycle.pop(code, None)
                    issues[code] = ("CALENDAR_END", f"买入日期 {day.isoformat()} 后缺少下一交易日历")
                    continue
                fees = fill["fees_cny"]
                basis = (
                    money(decimal(fill["price_cny"]) * quantity + decimal(fees))
                    if fees is not None
                    else None
                )
                lots[code].append([unlock, quantity, basis])
                cyc = active_cycle.setdefault(code, dict(opened_at=fill["executed_at"], entry_cost=Decimal("0.00"),
                                                         fees=Decimal("0.00"), realized=Decimal("0.00"), known=True))
                if basis is None or fees is None:
                    cyc["known"] = False
                else:
                    cyc["entry_cost"] += basis
                    cyc["fees"] += decimal(fees)
            else:
                orig_qty = quantity
                eligible = [lot for lot in lots[code] if lot[0] <= day and lot[1]]
                elig_qty = sum(lot[1] for lot in eligible)
                if elig_qty < orig_qty:
                    total_qty = sum(lot[1] for lot in lots[code] if lot[1])
                    incomplete.add(code)
                    active_cycle.pop(code, None)
                    if total_qty < orig_qty:
                        missing_qty = orig_qty - total_qty
                        issues[code] = (
                            "MISSING_PRIOR_BUY",
                            f"卖出 {orig_qty} 份时账本仅记录了 {total_qty} 份买入，缺 {missing_qty} 份历史买入成本与日期",
                        )
                        backfills[code] = dict(
                            etf=code,
                            side="BUY",
                            quantity=missing_qty,
                            suggested_before=fill["executed_at"],
                        )
                    else:
                        issues[code] = (
                            "INSUFFICIENT_SELLABLE",
                            f"当日卖出 {orig_qty} 份时可卖余额仅 {elig_qty} 份（T+1 未解锁或时间顺序冲突）",
                        )
                    continue
                sold_basis = Decimal("0.00")
                sold_basis_known = True
                for lot in eligible:
                    take = min(lot[1], quantity)
                    if lot[2] is not None:
                        deduct = lot[2] if take == lot[1] else money(lot[2] * take / lot[1])
                        sold_basis += deduct
                        lot[2] -= deduct
                    else:
                        sold_basis_known = False
                    lot[1] -= take
                    quantity -= take
                    if not quantity:
                        break
                if sold_basis_known and fill["fees_cny"] is not None:
                    sell_proceeds = money(decimal(fill["price_cny"]) * orig_qty) - decimal(fill["fees_cny"])
                    realized_by_etf[code] += money(sell_proceeds - sold_basis)
                else:
                    realized_known[code] = False
                cyc = active_cycle.get(code)
                if cyc is not None:
                    if sold_basis_known and fill["fees_cny"] is not None:
                        cyc["realized"] += money(sell_proceeds - sold_basis)
                        cyc["fees"] += decimal(fill["fees_cny"])
                    else:
                        cyc["known"] = False
                    if not sum(lot[1] for lot in lots[code]):
                        active_cycle.pop(code)
                        if cyc["known"]:
                            closed_cycles.append(dict(
                                etf=code, opened_at=cyc["opened_at"], closed_at=fill["executed_at"],
                                close_date=day.isoformat(), entry_cost_cny=str(money(cyc["entry_cost"])),
                                total_fees_cny=str(money(cyc["fees"])), realized_pnl_cny=str(money(cyc["realized"])),
                                _pnl=money(cyc["realized"])))

        positions = []
        closed_summary = []
        open_cost_total = Decimal("0.00")
        open_cost_known = True
        realized_total = Decimal("0.00")
        realized_total_known = True
        total_fees_all = Decimal("0.00")

        for f in fills:
            if f.get("fees_cny") is not None:
                total_fees_all += decimal(f["fees_cny"])

        for code in sorted(set(lots) | incomplete):
            rows = [lot for lot in lots[code] if lot[1]]
            known = code not in incomplete
            total = sum(lot[1] for lot in rows) if known else None
            sellable = sum(lot[1] for lot in rows if lot[0] <= now.date()) if known else None
            basis = (
                str(sum((lot[2] for lot in rows), Decimal("0.00")))
                if known and all(lot[2] is not None for lot in rows)
                else None
            )
            rpnl = (
                str(money(realized_by_etf[code]))
                if known and realized_known[code]
                else None
            )
            tfee = str(money(fees_by_etf[code])) if fees_known[code] else None
            if total or not known:
                if known and basis is not None:
                    open_cost_total += decimal(basis)
                else:
                    open_cost_known = False
                if rpnl is not None:
                    realized_total += decimal(rpnl)
                elif sell_stats[code][0] > 0:
                    realized_total_known = False
                issue_code, issue_detail = issues.get(code, (None, None))
                positions.append(dict(
                    etf=code,
                    quantity=total,
                    sellable=sellable,
                    locked=total - sellable if known else None,
                    basis_cny=basis,
                    realized_pnl_cny=rpnl,
                    total_fees_cny=tfee,
                    issue=issue_code,
                    issue_detail=issue_detail,
                    suggested_backfill=backfills.get(code),
                ))
            elif known and sell_stats[code][0] > 0:
                if rpnl is not None:
                    realized_total += decimal(rpnl)
                else:
                    realized_total_known = False
                closed_summary.append(dict(
                    etf=code,
                    buy_quantity=buy_stats[code][0],
                    sell_quantity=sell_stats[code][0],
                    buy_amount_cny=str(money(buy_stats[code][1])),
                    sell_amount_cny=str(money(sell_stats[code][1])),
                    total_fees_cny=tfee,
                    realized_pnl_cny=rpnl,
                ))

        unconfirmed_fee_count = sum(
            1 for f in fills if f["fee_source"] in ("ESTIMATED", "NONE")
        )
        summary = dict(
            open_cost_cny=str(money(open_cost_total)) if open_cost_known else None,
            realized_pnl_cny=str(money(realized_total)) if realized_total_known else None,
            total_fees_cny=str(money(total_fees_all)),
            incomplete_count=len(incomplete),
            unconfirmed_fee_count=unconfirmed_fee_count,
            closed_etfs_count=len(closed_summary),
        )
        if calendar:
            recent_days = {d.isoformat() for d in [d for d in calendar.days if d <= now.date()][-20:]}
        else:
            recent_days = {c["close_date"] for c in closed_cycles
                           if (now.date() - date.fromisoformat(c["close_date"])).days <= 28}
        summary["closed_performance"] = dict(
            basis="NET",
            open_cycles=sum(1 for p in positions if p.get("quantity")),
            incomplete_count=len(incomplete),
            all=closed_performance_bucket(closed_cycles),
            recent_20d=closed_performance_bucket([c for c in closed_cycles if c["close_date"] in recent_days]),
        )
    return dict(
        fills=list(reversed(fills)),
        positions=positions,
        closed_summary=closed_summary,
        summary=summary,
        fee_rules=fee_rules,
        observed_at=now.isoformat(),
    )
