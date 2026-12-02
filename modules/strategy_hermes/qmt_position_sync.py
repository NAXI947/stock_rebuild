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
from decimal import Decimal
import json
from pathlib import Path
import re
import time

from . import actual_trades
from .ledger import encode
from .simulator import CHINA, CODE, decimal, integer, moment

ALIAS_RE = re.compile(r"[A-Za-z0-9_-]{1,64}\Z")
CLEAN_ID_RE = re.compile(r"[^A-Za-z0-9_-]")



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

        norm = dict(
            symbol=sym,
            total_shares=total_shares,
            sellable_shares=sellable_shares,
            frozen_shares=frozen_shares,
            market_value=mv_str,
            unit_cost=cost_str,
            float_profit=pnl_str,
        )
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
    allowed_set = set(body["allowed_etfs"])

    if sync_actual_trades and isinstance(doc.get("deals"), list):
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
            try:
                _, created = actual_trades.record(ledger, trade_row)
                if created:
                    deals_recorded += 1
                else:
                    deals_skipped += 1
            except actual_trades.FillConflict:
                deals_conflicts += 1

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
    )


def _strategy_open_targets(ledger, calendar):
    from .workspace_archive import snapshot as archive_snapshot
    try:
        view = archive_snapshot(ledger, calendar)
    except ValueError as exc:
        if str(exc) != "unknown replay namespace":
            raise
        return {}
    targets = {}
    for cycle in view.get("cycles", []):
        if cycle.get("status") != "OPEN":
            continue
        etf = cycle.get("etf")
        if not etf:
            continue
        lots = cycle.get("book", {}).get("lots", [])
        rem = sum(int(lot.get("remaining", 0)) for lot in lots if isinstance(lot, dict))
        if rem > 0:
            targets[etf] = targets.get(etf, 0) + rem
    return targets


def read_sync_view(ledger, calendar, now, *, account_alias=None, ttl_seconds=60):
    """Pure read-only DB view combining QMT snapshot, strategy targets, and actual_trades."""
    with ledger._connect() as conn:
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

    snap = json.loads(row[4]) if row else None
    age_seconds = None
    fresh = False
    if snap is not None:
        snap_dt = moment(snap["snapshot_at"])
        age_seconds = round(max(0.0, (now - snap_dt).total_seconds()), 1)
        fresh = 0.0 <= (now - snap_dt).total_seconds() <= float(ttl_seconds)

    targets = _strategy_open_targets(ledger, calendar)
    actual_view = actual_trades.read(ledger, calendar, now)
    ledger_map = {p["etf"]: p for p in actual_view.get("positions", [])}
    qmt_map = {p["symbol"]: p for p in (snap or {}).get("strategy_positions", [])}

    symbols = sorted(set(targets) | set(qmt_map) | set(ledger_map))
    reconciliation = []
    for sym in symbols:
        target_shares = targets.get(sym, 0)
        qpos = qmt_map.get(sym)
        lpos = ledger_map.get(sym)
        qmt_shares = qpos["total_shares"] if qpos else 0
        qmt_sellable = qpos["sellable_shares"] if qpos else 0
        ledger_shares = lpos["quantity"] if lpos else 0
        ledger_sellable = lpos["sellable"] if lpos else 0
        qmt_minus_ledger = (qmt_shares - ledger_shares) if ledger_shares is not None else None
        target_minus_qmt = target_shares - qmt_shares

        if snap is None:
            status = "NO_SNAPSHOT"
        elif qmt_minus_ledger not in (0, None):
            status = "LEDGER_DIFF"
        elif qmt_shares > 0 and qmt_sellable == 0:
            status = "T1_LOCKED" if target_minus_qmt == 0 else "TARGET_DIFF"
        elif target_minus_qmt != 0:
            status = "TARGET_DIFF"
        else:
            status = "MATCHED"

        reconciliation.append(dict(
            etf=sym,
            target_shares=target_shares,
            qmt_shares=qmt_shares,
            qmt_sellable=qmt_sellable,
            qmt_market_value=qpos["market_value"] if qpos else "0",
            qmt_unit_cost=qpos["unit_cost"] if qpos else None,
            ledger_shares=ledger_shares,
            ledger_sellable=ledger_sellable,
            qmt_minus_ledger=qmt_minus_ledger,
            target_minus_qmt=target_minus_qmt,
            status=status,
        ))

    return dict(
        observed_at=now.isoformat(),
        snapshot=snap,
        fresh=fresh,
        age_seconds=age_seconds,
        ttl_seconds=ttl_seconds,
        reconciliation=reconciliation,
        non_strategy_positions=(snap or {}).get("non_strategy_positions", []),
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
