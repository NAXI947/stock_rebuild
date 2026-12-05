"""Read-only host relay: latest_snapshot.json -> POST http://127.0.0.1:34234/api/v2/workspace/qmt-sync.

Strategy symbols = the configured list plus every symbol the live follower has bought
(read-only from its SQLite ledger), so live fills of any admitted ETF reach the live ledger.
"""
import argparse
import json
import sqlite3
from pathlib import Path
import time
from urllib import request, error

ALLOWED_BODY_FIELDS = {
    "account_alias", "account_tail", "snapshot_at", "at", "reported_at",
    "cash_available", "cash_frozen", "total_asset", "positions", "deals",
    "orders_count", "deals_count", "statuses", "allowed_etfs", "sync_actual_trades",
}


def push_once(snap_path: Path, api_url: str, token: str, allowed_etfs: list[str]) -> tuple[int, str]:
    raw_doc = json.loads(snap_path.read_bytes().decode("utf-8"))
    doc = {k: v for k, v in raw_doc.items() if k in ALLOWED_BODY_FIELDS}
    doc["allowed_etfs"] = allowed_etfs
    doc["sync_actual_trades"] = True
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


def live_symbols(ledger_path):
    """Symbols owned by the live follower (read-only; missing ledger -> empty)."""
    path = Path(ledger_path)
    if not path.is_file():
        return []
    try:
        conn = sqlite3.connect("file:%s?mode=ro" % path.as_posix(), uri=True, timeout=2)
        try:
            return sorted({r[0] for r in conn.execute("select distinct symbol from live_cycle")})
        finally:
            conn.close()
    except sqlite3.Error:
        return []


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--snapshot", default="/srv/hermes-qmt-bridge/prod/live/auto/snapshot/latest_snapshot.json")
    ap.add_argument("--api-url", default="http://127.0.0.1:34234/api/v2/workspace/qmt-sync")
    ap.add_argument("--token-file", default="/opt/1panel/apps/local/stock-system/data/workspace.token")
    ap.add_argument("--allowed-etfs", default="159253.SZ,515220.SH,512480.SH,512800.SH,515880.SH,159805.SZ")
    ap.add_argument("--live-ledger", default="/var/lib/hermes-signal-bridge/live_follow.sqlite")
    ap.add_argument("--interval", type=float, default=3.0)
    ap.add_argument("--once", action="store_true")
    args = ap.parse_args()

    snap_path = Path(args.snapshot)
    token_path = Path(args.token_file)
    allowed = [s.strip().upper() for s in args.allowed_etfs.split(",") if s.strip()]
    last_mtime = None

    while True:
        try:
            if snap_path.is_file():
                mtime = snap_path.stat().st_mtime_ns
                if args.once or mtime != last_mtime:
                    token = token_path.read_text(encoding="utf-8").strip()
                    symbols = sorted(set(allowed) | set(live_symbols(args.live_ledger)))
                    code, body = push_once(snap_path, args.api_url, token, symbols)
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
