"""Read-only host relay: latest_snapshot.json -> POST http://127.0.0.1:34234/api/v2/workspace/qmt-sync.

Strategy symbols = the configured list plus every symbol the live follower has bought
(read-only from its SQLite ledger), so live fills of any admitted ETF reach the live ledger.
"""
import argparse
import json
import re
import sqlite3
from pathlib import Path
import time
from urllib import request, error

ALLOWED_BODY_FIELDS = {
    "account_alias", "account_tail", "snapshot_at", "at", "reported_at",
    "cash_available", "cash_frozen", "total_asset", "positions", "deals",
    "orders_count", "deals_count", "statuses", "allowed_etfs", "sync_actual_trades",
}


def normalize_deal_times(deals):
    """QMT returns pre-10:00 trade times as 5 digits (HMMSS); pad them to HHMMSS."""
    out = []
    for item in deals:
        if not isinstance(item, dict):
            out.append(item)
            continue
        copy = dict(item)
        if not copy.get("at") and copy.get("time") not in (None, ""):
            digits = re.sub(r"[^0-9]", "", str(copy["time"]))
            if len(digits) == 5:
                digits = "0" + digits
            if digits:
                copy["time"] = digits
        out.append(copy)
    return out


CYCLE_DAY = re.compile(r":([0-9]{4}-[0-9]{2}-[0-9]{2})\Z")
MAX_SKIPPED_CYCLES = 200


def push_once(snap_path: Path, api_url: str, token: str, allowed_etfs: list[str], *, follow_cycles=None,
              skipped_cycles=None) -> tuple[int, str]:
    raw_doc = json.loads(snap_path.read_bytes().decode("utf-8"))
    doc = {k: v for k, v in raw_doc.items() if k in ALLOWED_BODY_FIELDS}
    if isinstance(doc.get("deals"), list):
        doc["deals"] = normalize_deal_times(doc["deals"])
    doc["allowed_etfs"] = allowed_etfs
    doc["sync_actual_trades"] = True
    if follow_cycles is not None:
        doc["follow_cycles"] = follow_cycles
    if skipped_cycles:
        doc["skipped_cycles"] = skipped_cycles
    raw = json.dumps(doc, ensure_ascii=False).encode("utf-8")
    req = request.Request(
        api_url,
        data=raw,
        method="POST",
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        },
    )
    try:
        with request.urlopen(req, timeout=5) as resp:
            return resp.status, resp.read().decode("utf-8")
    except error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", errors="replace")


def backfill_close_snapshots(close_dir, api_url, token, allowed_etfs, *, max_days=7) -> bool:
    """Idempotently replay deals of the latest close snapshots (older snapshot_at never overwrites positions)."""
    close_dir = Path(close_dir)
    if max_days <= 0 or not close_dir.is_dir():
        return True
    all_ok = True
    for close_file in sorted(close_dir.glob("*.json"))[-max_days:]:
        try:
            doc = json.loads(close_file.read_bytes().decode("utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(doc.get("deals"), list) or not doc["deals"]:
            continue
        code, body = push_once(close_file, api_url, token, allowed_etfs)
        print(f"SYNC_CLOSE_BACKFILL file={close_file.name} status={code} body={body}", flush=True)
        if code != 200:
            all_ok = False
    return all_ok


def live_context(ledger_path):
    """Read historical admission and active frozen ratios together. Never trust PC-supplied ratios."""
    path = Path(ledger_path)
    if not path.is_file():
        return [], {}
    try:
        conn = sqlite3.connect("file:%s?mode=ro" % path.as_posix(), uri=True, timeout=2)
        try:
            conn.execute("BEGIN")
            symbols = sorted(row[0] for row in conn.execute("SELECT DISTINCT symbol FROM live_cycle"))
            try:
                rows = conn.execute("""
                    SELECT symbol, cycle_key, k FROM live_cycle WHERE owned > 0 OR cycle_key IN (
                        SELECT cycle_key FROM parent WHERE is_final=0
                    )
                """)
                return symbols, {key: dict(etf=symbol, k=k) for symbol, key, k in rows}
            except sqlite3.Error as exc:
                # Older ledger schemas must still admit every historically traded ETF.
                print(f"SYNC_RATIO_ERROR {type(exc).__name__}", flush=True)
                return symbols, {}
        finally:
            conn.close()
    except sqlite3.Error as exc:
        print(f"SYNC_LEDGER_ERROR {type(exc).__name__}", flush=True)
        return [], {}


def skipped_context(ledger_path):
    """Cycles the follower skipped under the RED light, with that day's strategy capital.

    Read-only display metadata for the workbench comparison; an unreadable ledger yields nothing.
    """
    path = Path(ledger_path)
    if not path.is_file():
        return {}
    try:
        conn = sqlite3.connect("file:%s?mode=ro" % path.as_posix(), uri=True, timeout=2)
        try:
            conn.execute("BEGIN")
            result = {}
            rows = conn.execute("SELECT cycle_key, symbol, reason, created_at FROM skipped_cycle"
                                " ORDER BY created_at DESC LIMIT ?", (MAX_SKIPPED_CYCLES,)).fetchall()
            for key, symbol, reason, created_at in rows:
                # The basis of the day the cycle opened is the capital its first live buy would have used.
                day = CYCLE_DAY.search(str(key))
                basis = conn.execute("SELECT v FROM meta WHERE k=?",
                                     ("basis:" + (day.group(1) if day else str(created_at)[:10]),)).fetchone()
                capital = None
                try:
                    doc = json.loads(basis[0]) if basis else None
                    if isinstance(doc, dict) and doc.get("ok") is True and isinstance(doc.get("capital"), str):
                        capital = doc["capital"]
                except (TypeError, ValueError):
                    pass
                result[key] = dict(etf=symbol, reason=reason, skipped_at=created_at, capital=capital)
            return result
        finally:
            conn.close()
    except sqlite3.Error as exc:
        print(f"SYNC_SKIPPED_ERROR {type(exc).__name__}", flush=True)
        return {}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--snapshot", default="/srv/hermes-qmt-bridge/prod/live/auto/snapshot/latest_snapshot.json")
    ap.add_argument("--api-url", default="http://127.0.0.1:34234/api/v2/workspace/qmt-sync")
    ap.add_argument("--token-file", default="/opt/1panel/apps/local/stock-system/data/workspace.token")
    ap.add_argument("--allowed-etfs", default="159253.SZ,515220.SH,512480.SH,512800.SH,515880.SH,159805.SZ")
    ap.add_argument("--live-ledger", default="/var/lib/hermes-signal-bridge/live_follow.sqlite")
    ap.add_argument("--interval", type=float, default=3.0)
    ap.add_argument("--close-dir", default=None)
    ap.add_argument("--backfill-close-days", type=int, default=7)
    ap.add_argument("--once", action="store_true")
    args = ap.parse_args()

    snap_path = Path(args.snapshot)
    token_path = Path(args.token_file)
    allowed = [s.strip().upper() for s in args.allowed_etfs.split(",") if s.strip()]
    last_mtime = None
    close_dir = Path(args.close_dir) if args.close_dir else snap_path.parent / "close"
    close_backfilled = args.backfill_close_days <= 0
    send_skipped = True

    while True:
        try:
            if not close_backfilled:
                token = token_path.read_text(encoding="utf-8").strip()
                symbols = sorted(set(allowed) | set(live_context(args.live_ledger)[0]))
                close_backfilled = backfill_close_snapshots(
                    close_dir, args.api_url, token, symbols, max_days=args.backfill_close_days)
            if snap_path.is_file():
                mtime = snap_path.stat().st_mtime_ns
                if args.once or mtime != last_mtime:
                    token = token_path.read_text(encoding="utf-8").strip()
                    admitted, cycles = live_context(args.live_ledger)
                    symbols = sorted(set(allowed) | set(admitted))
                    skipped = skipped_context(args.live_ledger) if send_skipped else {}
                    code, body = push_once(snap_path, args.api_url, token, symbols, follow_cycles=cycles,
                                           skipped_cycles=skipped)
                    if code == 400 and skipped:
                        # An API that predates this field rejects the whole snapshot. Positions and fills
                        # come first: resend without it, and if that is accepted stop sending the field
                        # until this relay restarts.
                        code, body = push_once(snap_path, args.api_url, token, symbols, follow_cycles=cycles)
                        if code == 200:
                            send_skipped = False
                            print("SYNC_SKIPPED_REJECTED sent without skipped_cycles", flush=True)
                    print(f"SYNC_HTTP status={code} body={body}", flush=True)
                    if code == 200:
                        last_mtime = mtime
        except Exception as exc:
            print(f"SYNC_ERR {type(exc).__name__}: {exc}", flush=True)
        if args.once:
            break
        time.sleep(args.interval)


if __name__ == "__main__":
    main()
