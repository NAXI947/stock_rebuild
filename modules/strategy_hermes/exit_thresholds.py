"""Versioned exit thresholds (止盈止损门限) for one simulated v2.2 account.

The workbench submits a full three-regime table. It is stored as SCHEDULED in
``exit_parameter_sets`` keyed by the account namespace, and the worker applies it inside that
account's 09:00 premarket event on or after ``effective_date`` (risk_v22.premarket). Live orders
follow the simulated account, so a change reaches the live chain through its exits only.
Each account owns its own versions, so a second strategy account can carry its own thresholds.
"""
from collections import defaultdict
from copy import deepcopy
from datetime import datetime, time
from decimal import Decimal as D
import hashlib
import json

from . import ratchet_v22 as exits
from .ledger import encode
from .simulator import CHINA, decimal

# Submissions after this clock on a trading day wait for the next trading day's premarket.
CUTOFF = time(8, 55)
HISTORY_LIMIT = 50


class ThresholdError(ValueError):
    def __init__(self, code, status=400):
        super().__init__(code)
        self.code, self.status = code, status


def _json(raw):
    return json.loads(raw) if isinstance(raw, (str, bytes, bytearray)) else raw


def _account(conn, ns, *, lock=False):
    if conn.execute("SELECT to_regclass('v22_accounts')").fetchone()[0] is None:
        return None, None
    row = conn.execute("SELECT body, config FROM v22_accounts WHERE ns=%s" + (" FOR UPDATE" if lock else ""),
                       (ns,)).fetchone()
    if row is None:
        return None, None
    return _json(row[0]), _json(row[1]).get("calendar", [])


def sha256(parameters):
    return hashlib.sha256(encode(parameters).encode()).hexdigest()


def effective_date(calendar, now):
    days = sorted(str(day) for day in calendar)
    today = now.date().isoformat()
    if today in days and now.time() < CUTOFF:
        return today
    later = [day for day in days if day > today]
    if not later:
        raise ThresholdError("TRADING_CALENDAR_EXHAUSTED", 409)
    return later[0]


def _row(row):
    version, status, parameters, digest, reason, operator, submitted, effective, applied, cancelled = row
    stamp = lambda value: value.astimezone(CHINA).isoformat(timespec="seconds") if value else None
    return dict(version=version, status=status, parameters=_json(parameters), sha256=digest, reason=reason,
                operator=operator, submitted_at=stamp(submitted), effective_date=effective.isoformat(),
                applied_at=stamp(applied), cancelled_at=stamp(cancelled))


COLUMNS = ("version,status,parameters,sha256,reason,operator,submitted_at,effective_date,applied_at,"
           "cancelled_at")


def _stats(state):
    groups = defaultdict(list)
    for pos in state.get("closed_cycles", []):
        groups[pos.get("parameters_version", 0)].append(decimal(pos["book"]["realized"]))
    result = []
    for version in sorted(groups):
        rows = groups[version]
        wins = [value for value in rows if value > 0]
        result.append(dict(version=version, closed=len(rows), wins=len(wins),
                           win_pct=str((D(len(wins)) * 100 / len(rows)).quantize(D(".01"))),
                           realized_cny=str(sum(rows, D(0)).quantize(D(".01")))))
    return result


def read(ledger, now=None):
    now = now or datetime.now(CHINA)
    with ledger._connect() as conn:
        state, calendar = _account(conn, ledger.ns)
        if state is None:
            return dict(available=False, account=ledger.ns)
        rows = conn.execute(f"SELECT {COLUMNS} FROM exit_parameter_sets WHERE ns=%s ORDER BY version DESC LIMIT %s",
                            (ledger.ns, HISTORY_LIMIT)).fetchall()
    history = [_row(row) for row in rows]
    applied = next((row for row in history if row["version"] == state.get("parameters_version", 0)), None)
    try:
        upcoming = effective_date(calendar, now)
    except ThresholdError:
        upcoming = None
    return dict(
        available=True,
        account=ledger.ns,
        regime=state.get("regime"),
        active=dict(version=state.get("parameters_version", 0), parameters=state["parameters"],
                    applied_at=applied["applied_at"] if applied else None),
        scheduled=next((row for row in history if row["status"] == "SCHEDULED"), None),
        history=history,
        defaults=exits.normalize_parameters(exits.PARAMETERS),
        bounds=exits.BOUNDS,
        cutoff=CUTOFF.strftime("%H:%M"),
        next_effective_date=upcoming,
        stats=_stats(state),
        positions=len(state.get("positions", {})),
    )


def _normalize(raw):
    try:
        return exits.normalize_parameters(raw)
    except exits.ParameterError as exc:
        raise ThresholdError(exc.code) from None


def _preview_position(code, pos, regime, parameters):
    trial = deepcopy(pos)
    exits.apply_parameters(trial, pos["last_reprice"], regime, parameters, None)
    names = ("stop_loss_price", "breakeven_price", "trailing_price")
    quote = pos.get("_quote") or {}
    price = quote.get("price_cny")
    triggers = []
    if price is not None:
        price = decimal(price)
        gain = price / decimal(trial["cost"]) - 1
        if price <= decimal(trial["stop_loss_price"]):
            triggers.append("STOP_LOSS_HIT")
        if trial["breakeven_price"] is not None and price <= decimal(trial["breakeven_price"]):
            triggers.append("BREAKEVEN_PROTECT")
        if trial["trailing_price"] is not None and price <= decimal(trial["trailing_price"]):
            triggers.append("TRAILING_TAKE_PROFIT")
        if not trial["reduced"] and gain >= decimal(trial["lines"]["target"]):
            triggers.append("TARGET_PROFIT_REDUCE")
    return dict(
        etf=code, cost=pos["cost"], peak=pos["peak"], price=str(price) if price is not None else None,
        price_at=quote.get("observed_at"), regime=regime,
        before=dict(lines={k: pos["lines"][k] for k in exits.LINE_NAMES},
                    stagnant_days=pos["lines"]["stagnant_days"], max_days=pos["lines"]["max_days"],
                    **{name: pos[name] for name in names}),
        after=dict(lines={k: trial["lines"][k] for k in exits.LINE_NAMES},
                   stagnant_days=trial["lines"]["stagnant_days"], max_days=trial["lines"]["max_days"],
                   **{name: trial[name] for name in names}),
        triggers=triggers,
    )


def preview(ledger, raw, now=None):
    """Recalculate every open position on a copy, at the current regime and latest saved quote."""
    now = now or datetime.now(CHINA)
    parameters = _normalize(raw)
    with ledger._connect() as conn:
        state, calendar = _account(conn, ledger.ns)
    if state is None:
        raise ThresholdError("ACCOUNT_NOT_INITIALIZED", 409)
    regime = state.get("regime") or "RANGE_ROTATION"
    rows = []
    for code, pos in sorted(state.get("positions", {}).items()):
        rows.append(_preview_position(code, dict(pos, _quote=state.get("quotes", {}).get(code)), regime, parameters))
    try:
        upcoming = effective_date(calendar, now)
    except ThresholdError:
        upcoming = None
    return dict(regime=regime, parameters=parameters, changed=not exits.same_parameters(parameters, state["parameters"]),
                effective_date=upcoming, positions=rows)


def schedule(ledger, raw, reason, now=None, operator="workspace"):
    now = now or datetime.now(CHINA)
    parameters = _normalize(raw)
    if not isinstance(reason, str) or not 1 <= len(reason.strip()) <= 200:
        raise ThresholdError("REASON_REQUIRED")
    with ledger._connect() as conn, conn.transaction():
        conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))", (ledger.ns,))
        conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))", (ledger.ns + ":exit-parameters",))
        state, calendar = _account(conn, ledger.ns)
        if state is None:
            raise ThresholdError("ACCOUNT_NOT_INITIALIZED", 409)
        if exits.same_parameters(parameters, state["parameters"]):
            raise ThresholdError("NO_CHANGE", 409)
        effective = effective_date(calendar, now)
        conn.execute("""UPDATE exit_parameter_sets SET status='CANCELLED', cancelled_at=%s
                        WHERE ns=%s AND status='SCHEDULED'""", (now, ledger.ns))
        top = conn.execute("SELECT coalesce(max(version),0) FROM exit_parameter_sets WHERE ns=%s",
                           (ledger.ns,)).fetchone()[0]
        version = max(top, state.get("parameters_version", 0)) + 1
        row = conn.execute(
            f"""INSERT INTO exit_parameter_sets(ns,version,status,parameters,sha256,reason,operator,submitted_at,
                    effective_date) VALUES (%s,%s,'SCHEDULED',%s,%s,%s,%s,%s,%s) RETURNING {COLUMNS}""",
            (ledger.ns, version, encode(parameters), sha256(parameters), reason.strip(), operator, now, effective),
        ).fetchone()
    return _row(row)


def cancel(ledger, version, now=None):
    now = now or datetime.now(CHINA)
    if type(version) is not int:
        raise ThresholdError("INVALID_VERSION")
    with ledger._connect() as conn, conn.transaction():
        conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))", (ledger.ns,))
        conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))", (ledger.ns + ":exit-parameters",))
        row = conn.execute(
            f"""UPDATE exit_parameter_sets SET status='CANCELLED', cancelled_at=%s
                WHERE ns=%s AND version=%s AND status='SCHEDULED' RETURNING {COLUMNS}""",
            (now, ledger.ns, version),
        ).fetchone()
    if row is None:
        raise ThresholdError("NOT_SCHEDULED", 409)
    return _row(row)


def due(conn, ns, day):
    """The scheduled set to apply in this premarket, locked until the account event commits."""
    if conn.execute("SELECT to_regclass('exit_parameter_sets')").fetchone()[0] is None:
        return None
    row = conn.execute(
        """SELECT version, parameters, sha256 FROM exit_parameter_sets
           WHERE ns=%s AND status='SCHEDULED' AND effective_date<=%s
           ORDER BY version DESC LIMIT 1 FOR UPDATE""",
        (ns, day),
    ).fetchone()
    if row is None:
        return None
    return dict(version=row[0], parameters=_json(row[1]), sha256=row[2])


def mark_applied(conn, ns, version, at):
    conn.execute("UPDATE exit_parameter_sets SET status='SUPERSEDED' WHERE ns=%s AND status='APPLIED'", (ns,))
    conn.execute("UPDATE exit_parameter_sets SET status='APPLIED', applied_at=%s WHERE ns=%s AND version=%s",
                 (at, ns, version))