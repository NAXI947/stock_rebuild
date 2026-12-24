"""Read-only QMT live position snapshot persistence, non-strategy isolation,
idempotent actual-trades ingestion, and three-way reconciliation view.

This module is strictly read-only with respect to trading execution: it never
emits orders or mutates simulation ledgers (account_v22). Non-strategy holdings
outside ``allowed_etfs`` are kept read-only, excluded from strategy diffing,
excluded from ``strategy_asset_base``, and never auto-recorded into
``actual_trades``.
"""
import argparse
from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal, ROUND_HALF_UP
import json
from pathlib import Path
import re
import time
from typing import NamedTuple

from . import actual_trades
from .account_v22 import sale_locked_today
from .ledger import encode
from .simulator import CHINA, CODE, Calendar, decimal, integer, moment, money
from .v22_views import read_etf_names

ALIAS_RE = re.compile(r"[A-Za-z0-9_-]{1,64}\Z")
SKIP_REASON_RE = re.compile(r"[A-Z][A-Z0-9_]{0,63}\Z")
CAPITAL_RE = re.compile(r"[0-9]{1,12}(?:[.][0-9]{1,2})?\Z")
MAX_SKIPPED_CYCLES = 500
CLEAN_ID_RE = re.compile(r"[^A-Za-z0-9_-]")
PRICE_QUANT = Decimal("0.0001")


def _nonneg_int(value):
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError("invalid non-negative integer")
    return value


def _fmt_dec(value):
    d = Decimal(value) if not isinstance(value, Decimal) else value
    if d == 0:
        return "0"
    s = format(d, "f")
    return s.rstrip("0").rstrip(".") if "." in s else s


def _opt_dec_str(value):
    if value in (None, ""):
        return None
    d = decimal(str(value))
    if d < 0:
        raise ValueError("negative amount not allowed")
    return _fmt_dec(d)


def _normalize_allowed(allowed_etfs):
    if not allowed_etfs:
        raise ValueError("allowed_etfs must be non-empty")
    cleaned = sorted({str(c).strip().upper() for c in allowed_etfs if str(c).strip()})
    if not cleaned or not all(CODE.fullmatch(c) for c in cleaned):
        raise ValueError("invalid allowed_etfs code")
    return cleaned


def _normalize_alias(raw):
    alias = str(raw or "hermes-auto").strip()
    if not ALIAS_RE.fullmatch(alias):
        raise ValueError("invalid account_alias")
    return alias


def _normalize_deal_time(deal):
    if deal.get("at"):
        return moment(str(deal["at"])).isoformat()
    day_raw = re.sub(r"[^0-9]", "", str(deal.get("day") or ""))
    time_raw = re.sub(r"[^0-9]", "", str(deal.get("time") or ""))
    if len(time_raw) == 5:
        time_raw = "0" + time_raw
    if len(day_raw) != 8 or len(time_raw) != 6:
        raise ValueError("invalid deal timestamp")
    iso = f"{day_raw[:4]}-{day_raw[4:6]}-{day_raw[6:8]}T{time_raw[:2]}:{time_raw[2:4]}:{time_raw[4:6]}+08:00"
    return moment(iso).isoformat()


def _deal_request_id(deal, executed_at_iso):
    raw_id = CLEAN_ID_RE.sub("", str(deal.get("id") or deal.get("traded_id") or ""))
    if not raw_id:
        raise ValueError("missing deal id")
    day = executed_at_iso[:10].replace("-", "")
    req = f"qmt-{day}-{raw_id}"[:96]
    if not actual_trades.IDENTIFIER.fullmatch(req):
        raise ValueError("invalid generated deal request_id")
    return req


def _follow_cycles(raw, allowed):
    """Optional display metadata must never block position or fill ingestion."""
    result = {}
    if isinstance(raw, dict):
        for key, row in raw.items():
            if not isinstance(key, str) or not key or len(key) > 256 or not isinstance(row, dict):
                continue
            sym, k = row.get("etf"), row.get("k")
            if not isinstance(sym, str) or sym not in allowed or not isinstance(k, str):
                continue
            if re.fullmatch(r"[0-9]{1,10}(?:[.][0-9]{1,28})?", k) and Decimal(k) > 0:
                result[key] = dict(etf=sym, k=k)
    return result


def _skipped_cycles(raw):
    """Cycles the live follower skipped, with that day's strategy capital. Display metadata like follow_cycles."""
    result = {}
    if isinstance(raw, dict):
        for key, row in list(raw.items())[:MAX_SKIPPED_CYCLES]:
            if not isinstance(key, str) or not key or len(key) > 256 or not isinstance(row, dict):
                continue
            sym, reason, capital = row.get("etf"), row.get("reason"), row.get("capital")
            if (not isinstance(sym, str) or not CODE.fullmatch(sym)
                    or not isinstance(reason, str) or not SKIP_REASON_RE.fullmatch(reason)):
                continue
            try:
                skipped_at = moment(row.get("skipped_at")).isoformat()
            except (TypeError, ValueError):
                continue
            if not (isinstance(capital, str) and CAPITAL_RE.fullmatch(capital) and Decimal(capital) > 0):
                capital = None
            result[key] = dict(etf=sym, reason=reason, skipped_at=skipped_at, capital=capital)
    return result


def classify_snapshot(doc, allowed_etfs, *, account_alias=None):
    """Validate and normalize a QMT live snapshot, isolating non-strategy holdings."""
    if not isinstance(doc, dict):
        raise ValueError("snapshot must be a JSON object")
    allowed = _normalize_allowed(allowed_etfs)
    allowed_set = set(allowed)

    statuses = doc.get("statuses")
    if isinstance(statuses, dict):
        if statuses.get("ACCOUNT") not in (None, "OK") or statuses.get("POSITION") not in (None, "OK"):
            raise ValueError("incomplete snapshot status")

    snap_at_raw = doc.get("snapshot_at") or doc.get("at")
    if not snap_at_raw:
        raise ValueError("missing snapshot_at")
    snap_at = moment(str(snap_at_raw))
    rep_at = moment(str(doc.get("reported_at") or snap_at_raw))
    now_limit = datetime.now(CHINA) + timedelta(minutes=5)
    if snap_at > now_limit or rep_at > now_limit:
        raise ValueError("snapshot timestamp is in the future")

    alias = _normalize_alias(account_alias or doc.get("account_alias"))
    tail = str(doc.get("account_tail") or "")[-4:]
    cash_available = _opt_dec_str(doc.get("cash_available"))
    cash_frozen = _opt_dec_str(doc.get("cash_frozen"))
    total_asset_str = _opt_dec_str(doc.get("total_asset"))

    raw_positions = doc.get("positions")
    if raw_positions is None:
        raw_positions = []
    if not isinstance(raw_positions, list):
        raise ValueError("positions must be a list")

    strategy_positions = []
    non_strategy_positions = []
    strategy_mv = Decimal("0")
    non_strategy_mv = Decimal("0")

    for item in raw_positions:
        if not isinstance(item, dict):
            raise ValueError("invalid position entry")
        sym = str(item.get("symbol") or "").strip().upper()
        if not CODE.fullmatch(sym):
            raise ValueError(f"invalid symbol: {sym}")
        total_shares = _nonneg_int(item.get("total_shares", 0))
        if total_shares <= 0:
            continue
        sellable_shares = _nonneg_int(item.get("sellable_shares", 0))
        frozen_shares = _nonneg_int(item.get("frozen_shares", 0))
        mv_str = _opt_dec_str(item.get("market_value")) or "0"
        cost_str = _opt_dec_str(item.get("unit_cost"))
        pnl_raw = item.get("float_profit")
        pnl_str = _fmt_dec(decimal(str(pnl_raw))) if pnl_raw not in (None, "") else None
        raw_name = item.get("name")

        norm = dict(
            symbol=sym,
            total_shares=total_shares,
            sellable_shares=sellable_shares,
            frozen_shares=frozen_shares,
            market_value=mv_str,
            unit_cost=cost_str,
            float_profit=pnl_str,
        )
        if raw_name not in (None, ""):
            norm["name"] = str(raw_name).strip()[:64]
        if sym in allowed_set:
            strategy_mv += Decimal(mv_str)
            strategy_positions.append(norm)
        else:
            non_strategy_mv += Decimal(mv_str)
            norm["read_only"] = True
            norm["excluded_from_strategy"] = True
            non_strategy_positions.append(norm)

    strategy_positions.sort(key=lambda r: r["symbol"])
    non_strategy_positions.sort(key=lambda r: r["symbol"])

    if total_asset_str is not None:
        base = max(Decimal("0"), Decimal(total_asset_str) - non_strategy_mv)
        strategy_asset_base = _fmt_dec(base)
    else:
        strategy_asset_base = None

    return dict(
        account_alias=alias,
        account_tail=tail,
        snapshot_at=snap_at.isoformat(),
        reported_at=rep_at.isoformat(),
        cash_available=cash_available,
        cash_frozen=cash_frozen,
        total_asset=total_asset_str,
        strategy_asset_base=strategy_asset_base,
        strategy_market_value=_fmt_dec(strategy_mv),
        non_strategy_market_value=_fmt_dec(non_strategy_mv),
        allowed_etfs=allowed,
        follow_cycles=_follow_cycles(doc.get("follow_cycles"), allowed_set),
        skipped_cycles=_skipped_cycles(doc.get("skipped_cycles")),
        strategy_positions=strategy_positions,
        non_strategy_positions=non_strategy_positions,
        orders_count=_nonneg_int(doc.get("orders_count", 0)) if doc.get("orders_count") is not None else 0,
        deals_count=_nonneg_int(doc.get("deals_count", 0)) if doc.get("deals_count") is not None else 0,
    )


def ingest_snapshot(ledger, doc, *, allowed_etfs, account_alias=None, sync_actual_trades=True):
    """Persist a QMT snapshot monotonically and optionally record strategy ETF deals idempotently."""
    body = classify_snapshot(doc, allowed_etfs, account_alias=account_alias)
    snap_at = moment(body["snapshot_at"])
    rep_at = moment(body["reported_at"])
    alias = body["account_alias"]

    with ledger._connect() as conn, conn.transaction():
        row = conn.execute(
            """INSERT INTO qmt_live_snapshots(ns, account_alias, snapshot_at, reported_at, body)
               VALUES (%s, %s, %s, %s, %s)
               ON CONFLICT (ns, account_alias) DO UPDATE
                 SET snapshot_at = EXCLUDED.snapshot_at,
                     reported_at = EXCLUDED.reported_at,
                     updated_at = clock_timestamp(),
                     body = EXCLUDED.body
                 WHERE qmt_live_snapshots.snapshot_at <= EXCLUDED.snapshot_at
               RETURNING snapshot_at""",
            (ledger.ns, alias, snap_at, rep_at, encode(body)),
        ).fetchone()
    stored = row is not None

    deals_recorded = 0
    deals_skipped = 0
    deals_ignored_non_strategy = 0
    deals_conflicts = 0
    deals_invalid = 0
    allowed_set = set(body["allowed_etfs"])

    if sync_actual_trades and isinstance(doc.get("deals"), list):
        fee_rules = actual_trades.read_fee_rules(ledger)
        for deal in doc["deals"]:
            if not isinstance(deal, dict):
                continue
            sym = str(deal.get("symbol") or "").strip().upper()
            if sym not in allowed_set:
                deals_ignored_non_strategy += 1
                continue
            side = str(deal.get("side") or "").strip().upper()
            if side not in ("BUY", "SELL"):
                continue
            try:
                qty = _nonneg_int(deal.get("quantity", 0))
                if qty <= 0:
                    continue
                executed_at = _normalize_deal_time(deal)
                req_id = _deal_request_id(deal, executed_at)
                trade_row = dict(
                    request_id=req_id,
                    etf=sym,
                    side=side,
                    executed_at=executed_at,
                    price_cny=str(deal.get("price")),
                    quantity=qty,
                    fees_cny=deal.get("fees_cny"),
                )
                _, created = actual_trades.record_from_sync(ledger, trade_row, rules=fee_rules)
                if created:
                    deals_recorded += 1
                else:
                    deals_skipped += 1
            except actual_trades.FillConflict:
                deals_conflicts += 1
            except (ValueError, TypeError, ArithmeticError):
                deals_invalid += 1

    return dict(
        stored=stored,
        stale_ignored=not stored,
        account_alias=alias,
        snapshot_at=body["snapshot_at"],
        strategy_asset_base=body["strategy_asset_base"],
        non_strategy_market_value=body["non_strategy_market_value"],
        strategy_count=len(body["strategy_positions"]),
        non_strategy_count=len(body["non_strategy_positions"]),
        deals_recorded=deals_recorded,
        deals_skipped=deals_skipped,
        deals_ignored_non_strategy=deals_ignored_non_strategy,
        deals_conflicts=deals_conflicts,
        deals_invalid=deals_invalid,
    )


class _FollowTarget(NamedTuple):
    remaining: int | None = None
    ratio: str | None = None
    target: int | None = None
    cycle: dict | None = None
    red_light: bool = False


def _exit_indicators(cycle, now, calendar, ttl_seconds):
    """Project the matched cycle's base lines using only its own cost and quote."""
    seen = cycle.get("exit_view") or {}
    try:
        cost = decimal(seen.get("strategy_cost"))
    except ValueError:
        return None
    if cost <= 0 or not any(seen.get(key) for key in ("stop_loss_price", "arm_ratio", "target_ratio",
                                                        "breakeven_price", "trailing_price")):
        return None

    def threshold(key):
        try:
            ratio = decimal(seen.get(key))
        except ValueError:
            return None
        return str(cost * (1 + ratio)) if ratio > 0 else None

    quote = (cycle.get("valuation") or {}).get("price_cny")
    sampled_at = seen.get("sampled_at")
    sampled = None
    try:
        sampled = moment(sampled_at)
        valid = decimal(quote) > 0
    except (TypeError, ValueError):
        valid = False
    fresh = (valid and seen.get("quote_tradeable") is True and sampled.date() == now.date()
             and 0 <= (now - sampled).total_seconds() <= ttl_seconds)
    # Restrict the live proximity badges to trading hours. Historical lines remain readable.
    try:
        live = fresh and bool(calendar) and Calendar(calendar).legal(now)
    except ValueError:
        live = False
    lots = [lot for lot in cycle["book"]["lots"] if lot["remaining"]]
    locked = sale_locked_today(cycle["book"], now.date())
    fields = ("strategy_cost", "strategy_revision_id", "regime", "atr20", "atr_missing",
              "stop_loss_price", "stop_ratio", "breakeven_price", "arm_ratio", "target_ratio",
              "trailing_price", "drawdown_ratio", "high_ratio", "peak_price", "peak_return_ratio",
              "stagnant_days", "stagnant_return", "max_days", "reduced", "target_filled", "sampled_at",
              "quote_tradeable", "reduce_pending")
    return dict(
        {k: seen.get(k) for k in fields},
        cycle_id=cycle["id"], status=cycle["status"], elapsed_trade_days=cycle.get("elapsed_trade_days"),
        weak_days=len(seen.get("weak_days") or []),
        locked_until=min(lot["sellable_from"] for lot in lots) if locked else None,
        arm_price=threshold("arm_ratio"), target_price=threshold("target_ratio"),
        price=quote if valid else None, quote_live=live,
        after_open=valid and (sampled.hour, sampled.minute) >= (9, 35),
    )


def _strategy_open_targets(ledger, calendar, follow, *, snapshot_view=None):
    if snapshot_view is not None:
        view = snapshot_view
    else:
        from .workspace_archive import snapshot as archive_snapshot
        try:
            view = archive_snapshot(ledger, calendar)
        except ValueError as exc:
            if str(exc) != "unknown replay namespace":
                raise
            return {}
    # Keep only current simulations or still-held cycles awaiting liquidation.
    # Never borrow another cycle's ratio, including a prior cycle of the same ETF.
    targets = {}
    for cycle in view.get("cycles", []):
        sym, state = cycle.get("etf"), cycle.get("status")
        ref = follow.get(cycle.get("id"))
        ratio = ref["k"] if ref and ref["etf"] == sym else None
        if not sym or not (state in ("OPEN", "WAIT_EXIT") or (state == "CLOSED" and ratio)):
            continue
        lots = (cycle.get("book") or {}).get("lots")
        valid = isinstance(lots, list) and all(
            isinstance(x, dict) and type(x.get("remaining")) is int and x["remaining"] >= 0 for x in lots)
        remaining = sum(x["remaining"] for x in lots) if valid else None
        target = None
        if ratio and state == "OPEN" and remaining:
            target = int(Decimal(ratio) * remaining // 100) * 100
        elif ratio and state == "CLOSED" and remaining == 0:
            target = 0
        if sym in targets:
            targets[sym] = _FollowTarget()
        else:
            matched = cycle if ratio and remaining and state in ("OPEN", "WAIT_EXIT") else None
            # Opened under the RED light: the follower never buys it, so it has no frozen ratio.
            red_light = cycle.get("sys_risk_at_open") is True and not ratio and state in ("OPEN", "WAIT_EXIT")
            targets[sym] = _FollowTarget(remaining, ratio, target, matched, red_light)
    return targets


def _classify_sync_state(snap, calendar, now, ttl_seconds):
    if snap is None:
        return "NO_SNAPSHOT", False, None
    snap_dt = moment(snap["snapshot_at"])
    age_sec = max(0.0, (now - snap_dt).total_seconds())
    age_rounded = round(age_sec, 1)
    fresh = 0.0 <= age_sec <= float(ttl_seconds)
    if fresh:
        return "LIVE_ONLINE", True, age_rounded
    in_session = False
    if calendar:
        try:
            in_session = Calendar(calendar).legal(now)
        except ValueError:
            in_session = False
    if in_session:
        return "LIVE_STALE", False, age_rounded
    return "MARKET_CLOSED", False, age_rounded


def _pct_str(part, whole):
    if whole is None or part is None:
        return None
    if whole <= 0:
        return "0.00" if part == 0 else None
    return str(money(part * Decimal("100") / whole))


def _load_snapshot_and_names(ledger, now, account_alias=None):
    with ledger._connect() as conn:
        exists = conn.execute("SELECT to_regclass('qmt_live_snapshots')").fetchone()
        if not exists or not exists[0]:
            return None, {}
        if account_alias:
            row = conn.execute(
                """SELECT account_alias, snapshot_at, reported_at, updated_at, body
                   FROM qmt_live_snapshots
                   WHERE ns=%s AND account_alias=%s""",
                (ledger.ns, account_alias),
            ).fetchone()
        else:
            row = conn.execute(
                """SELECT account_alias, snapshot_at, reported_at, updated_at, body
                   FROM qmt_live_snapshots
                   WHERE ns=%s ORDER BY snapshot_at DESC LIMIT 1""",
                (ledger.ns,),
            ).fetchone()
        names = read_etf_names(conn, ledger.ns, now)
    snap = json.loads(row[4]) if row else None
    return snap, names


def read_sync_view(ledger, calendar, now, *, account_alias=None, ttl_seconds=60, snapshot_view=None):
    """Pure read-only DB view combining QMT snapshot, strategy targets, and actual_trades."""
    snap, names = _load_snapshot_and_names(ledger, now, account_alias=account_alias)
    sync_state, fresh, age_seconds = _classify_sync_state(snap, calendar, now, ttl_seconds)

    follow = (snap or {}).get("follow_cycles", {})
    targets = _strategy_open_targets(ledger, calendar, follow, snapshot_view=snapshot_view)
    actual_view = actual_trades.read(ledger, calendar, now)
    ledger_map = {p["etf"]: p for p in actual_view.get("positions", [])}
    closed_map = {c["etf"]: c for c in actual_view.get("closed_summary", [])}
    qmt_map = {p["symbol"]: p for p in (snap or {}).get("strategy_positions", [])}

    base_dec = decimal(snap["strategy_asset_base"]) if snap and snap.get("strategy_asset_base") is not None else None
    total_asset_dec = decimal(snap["total_asset"]) if snap and snap.get("total_asset") is not None else None
    strategy_mv_dec = decimal(snap.get("strategy_market_value") or "0") if snap else Decimal("0")
    cash_avail_dec = decimal(snap["cash_available"]) if snap and snap.get("cash_available") is not None else None

    symbols = sorted(set(targets) | set(qmt_map) | set(ledger_map))
    reconciliation = []
    qmt_float_total = Decimal("0.00")
    for sym in symbols:
        sim_shares, follow_ratio, target_shares, cycle, red_light = targets.get(sym, _FollowTarget())
        qpos = qmt_map.get(sym)
        lpos = ledger_map.get(sym)
        qmt_shares = qpos["total_shares"] if qpos else 0
        qmt_sellable = qpos["sellable_shares"] if qpos else 0
        ledger_shares = lpos["quantity"] if lpos else 0
        ledger_sellable = lpos["sellable"] if lpos else 0
        qmt_minus_ledger = (qmt_shares - ledger_shares) if ledger_shares is not None else None
        target_minus_qmt = target_shares - qmt_shares if target_shares is not None else None

        if snap is None:
            status = "NO_SNAPSHOT"
        elif qmt_minus_ledger not in (0, None):
            status = "LEDGER_DIFF"
        elif target_shares is None:
            # A RED-light cycle that the account holds none of needs no check; anything held still does.
            status = "RED_LIGHT_SKIPPED" if red_light and qmt_shares == 0 and ledger_shares == 0 else "TARGET_UNKNOWN"
        elif qmt_shares > 0 and qmt_sellable == 0:
            status = "T1_LOCKED" if target_minus_qmt == 0 else "TARGET_DIFF"
        elif target_minus_qmt != 0:
            status = "TARGET_DIFF"
        else:
            status = "MATCHED"

        mv_dec = decimal(qpos["market_value"]) if qpos else Decimal("0")
        weight_pct = _pct_str(mv_dec, base_dec)
        current_price = None
        if qpos and qpos["total_shares"] > 0:
            current_price = _fmt_dec((mv_dec / qpos["total_shares"]).quantize(PRICE_QUANT, rounding=ROUND_HALF_UP))
        float_profit = qpos.get("float_profit") if qpos else None
        if float_profit is not None:
            qmt_float_total += decimal(float_profit)
        return_pct = None
        if qpos and qpos.get("unit_cost") and float_profit is not None:
            cost_total = decimal(qpos["unit_cost"]) * qpos["total_shares"]
            if cost_total > 0:
                return_pct = str(money(decimal(float_profit) * Decimal("100") / cost_total))

        cinfo = closed_map.get(sym)
        reconciliation.append(dict(
            etf=sym,
            name=(qpos or {}).get("name") or names.get(sym),
            exit_indicators=_exit_indicators(cycle, now, calendar, ttl_seconds) if cycle and qmt_shares else None,
            sim_shares=sim_shares,
            follow_ratio=follow_ratio,
            target_shares=target_shares,
            qmt_shares=qmt_shares,
            qmt_sellable=qmt_sellable,
            qmt_market_value=qpos["market_value"] if qpos else "0",
            qmt_unit_cost=qpos["unit_cost"] if qpos else None,
            qmt_current_price=current_price,
            qmt_float_profit=float_profit,
            qmt_return_pct=return_pct,
            weight_pct=weight_pct,
            ledger_shares=ledger_shares,
            ledger_sellable=ledger_sellable,
            ledger_basis_cny=lpos.get("basis_cny") if lpos else None,
            ledger_issue=lpos.get("issue") if lpos else None,
            ledger_issue_detail=lpos.get("issue_detail") if lpos else None,
            suggested_backfill=lpos.get("suggested_backfill") if lpos else None,
            ledger_realized_pnl_cny=lpos.get("realized_pnl_cny") if lpos else (cinfo["realized_pnl_cny"] if cinfo else None),
            ledger_fees_cny=lpos.get("total_fees_cny") if lpos else (cinfo["total_fees_cny"] if cinfo else None),
            qmt_minus_ledger=qmt_minus_ledger,
            target_minus_qmt=target_minus_qmt,
            status=status,
        ))

    non_strategy_positions = []
    non_strategy_float_total = Decimal("0.00")
    has_non_strategy_float = False
    for item in (snap or {}).get("non_strategy_positions", []):
        copy_item = dict(item)
        copy_item["name"] = copy_item.get("name") or names.get(copy_item["symbol"])
        copy_item["total_asset_weight_pct"] = _pct_str(decimal(copy_item["market_value"]), total_asset_dec)
        if copy_item.get("float_profit") not in (None, ""):
            non_strategy_float_total += decimal(copy_item["float_profit"])
            has_non_strategy_float = True
        non_strategy_positions.append(copy_item)

    closed_summary = [dict(c, name=names.get(c["etf"])) for c in actual_view.get("closed_summary", [])]
    actual_summary = actual_view.get("summary", {})
    realized_pnl_str = actual_summary.get("realized_pnl_cny")
    total_pnl_str = (
        str(money(qmt_float_total + decimal(realized_pnl_str)))
        if snap and realized_pnl_str is not None else None
    )
    non_strategy_float_str = (
        "0.00" if not non_strategy_positions
        else str(money(non_strategy_float_total)) if has_non_strategy_float else None
    )
    portfolio_summary = dict(
        total_asset=snap.get("total_asset") if snap else None,
        strategy_asset_base=snap.get("strategy_asset_base") if snap else None,
        strategy_market_value=snap.get("strategy_market_value") if snap else None,
        non_strategy_market_value=snap.get("non_strategy_market_value") if snap else None,
        cash_available=snap.get("cash_available") if snap else None,
        cash_frozen=snap.get("cash_frozen") if snap else None,
        strategy_position_ratio_pct=_pct_str(strategy_mv_dec, base_dec) if snap else None,
        cash_ratio_pct=_pct_str(cash_avail_dec, base_dec) if snap else None,
        qmt_float_profit_cny=str(money(qmt_float_total)) if snap else None,
        ledger_realized_pnl_cny=realized_pnl_str,
        total_pnl_cny=total_pnl_str,
        non_strategy_float_profit_cny=non_strategy_float_str,
        total_fees_cny=actual_summary.get("total_fees_cny"),
        incomplete_count=actual_summary.get("incomplete_count", 0),
        unconfirmed_fee_count=actual_summary.get("unconfirmed_fee_count", 0),
        closed_etfs_count=actual_summary.get("closed_etfs_count", 0),
        closed_performance=actual_summary.get("closed_performance"),
        target_diff_count=sum(1 for r in reconciliation if r["status"] == "TARGET_DIFF"),
        ledger_diff_count=sum(1 for r in reconciliation if r["status"] == "LEDGER_DIFF"),
    )

    return dict(
        observed_at=now.isoformat(),
        snapshot=snap,
        sync_state=sync_state,
        fresh=fresh,
        age_seconds=age_seconds,
        ttl_seconds=ttl_seconds,
        portfolio_summary=portfolio_summary,
        reconciliation=reconciliation,
        non_strategy_positions=non_strategy_positions,
        closed_summary=closed_summary,
    )


def read_sync_summary(ledger, calendar, now, *, account_alias=None, ttl_seconds=60, snapshot_view=None):
    """Lightweight read-only live position summary for the Overview page."""
    view = read_sync_view(
        ledger,
        calendar,
        now,
        account_alias=account_alias,
        ttl_seconds=ttl_seconds,
        snapshot_view=snapshot_view,
    )
    snap = view.get("snapshot")
    ps = view.get("portfolio_summary", {})
    top_positions = [
        dict(
            etf=r["etf"],
            name=r.get("name"),
            qmt_shares=r["qmt_shares"],
            qmt_market_value=r["qmt_market_value"],
            weight_pct=r.get("weight_pct"),
            qmt_float_profit=r.get("qmt_float_profit"),
            status=r["status"],
        )
        for r in view.get("reconciliation", [])
        if r["qmt_shares"] > 0 or r.get("ledger_issue")
    ][:4]
    return dict(
        sync_state=view["sync_state"],
        fresh=view["fresh"],
        age_seconds=view["age_seconds"],
        snapshot_at=snap.get("snapshot_at") if snap else None,
        account_alias=snap.get("account_alias") if snap else None,
        account_tail=snap.get("account_tail") if snap else None,
        total_asset=ps.get("total_asset"),
        strategy_asset_base=ps.get("strategy_asset_base"),
        strategy_market_value=ps.get("strategy_market_value"),
        non_strategy_market_value=ps.get("non_strategy_market_value"),
        cash_available=ps.get("cash_available"),
        strategy_position_ratio_pct=ps.get("strategy_position_ratio_pct"),
        cash_ratio_pct=ps.get("cash_ratio_pct"),
        qmt_float_profit_cny=ps.get("qmt_float_profit_cny"),
        ledger_realized_pnl_cny=ps.get("ledger_realized_pnl_cny"),
        total_fees_cny=ps.get("total_fees_cny"),
        strategy_positions_count=len((snap or {}).get("strategy_positions", [])),
        non_strategy_positions_count=len(view.get("non_strategy_positions", [])),
        incomplete_count=ps.get("incomplete_count", 0),
        unconfirmed_fee_count=ps.get("unconfirmed_fee_count", 0),
        top_positions=top_positions,
    )


def sync_snapshot_file(ledger, path, *, allowed_etfs, account_alias=None, sync_actual_trades=True):
    """Read a JSON snapshot file from disk and ingest it into PostgreSQL."""
    raw = Path(path).read_bytes()
    doc = json.loads(raw.decode("utf-8"))
    return ingest_snapshot(
        ledger, doc, allowed_etfs=allowed_etfs,
        account_alias=account_alias, sync_actual_trades=sync_actual_trades,
    )


def main():
    from .stage2.postgres import PostgresLedger
    from .stage2.settings import Settings

    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--env-file", required=True)
    ap.add_argument("--snapshot-file", required=True)
    ap.add_argument("--allowed-etfs", required=True, help="Comma-separated strategy ETF codes")
    ap.add_argument("--account-alias", default=None)
    ap.add_argument("--namespace", default=None, help="Override AUTO_RUN_NAMESPACE")
    ap.add_argument("--no-sync-trades", action="store_true")
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--interval", type=float, default=5.0)
    args = ap.parse_args()

    settings = Settings.read(args.env_file)
    if args.namespace:
        settings = replace(settings, namespace=args.namespace)
    ledger = PostgresLedger(settings, "FROZEN" if settings.env == "test" else "LIVE")
    allowed = [s.strip() for s in args.allowed_etfs.split(",") if s.strip()]
    snap_path = Path(args.snapshot_file)
    last_mtime = None

    while True:
        if snap_path.is_file():
            mtime = snap_path.stat().st_mtime_ns
            if args.once or mtime != last_mtime:
                res = sync_snapshot_file(
                    ledger, snap_path, allowed_etfs=allowed,
                    account_alias=args.account_alias,
                    sync_actual_trades=not args.no_sync_trades,
                )
                print(json.dumps(res, ensure_ascii=False), flush=True)
                last_mtime = mtime
        if args.once:
            break
        time.sleep(args.interval)


if __name__ == "__main__":
    main()
