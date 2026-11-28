"""Read-only MiniQMT session verification. Report availability without account identifiers."""
import argparse
import json
import os
import secrets
import subprocess
import sys
from pathlib import Path


def inspect(root, session):
    sdk = root / "bin.x64" / "Lib" / "site-packages"
    sys.path.append(str(sdk))
    with os.add_dll_directory(str(sdk / "xtquant")):
        from xtquant.xttrader import XtQuantTrader
        from xtquant.xttype import StockAccount

        trader = XtQuantTrader(str(session), secrets.randbelow(2_000_000_000) + 1)
        trader.start()
        try:
            status = trader.connect()
            report = {"session": session.name, "connect": status, "accounts": []}
            if status == 0:
                infos = trader.query_account_infos()
                if infos is None:
                    raise RuntimeError("account list unavailable")
                for row in infos:
                    if row.account_type != 2:  # xtconstant.SECURITY_ACCOUNT
                        continue
                    account = StockAccount(row.account_id)
                    subscribed = trader.subscribe(account)
                    asset = trader.query_stock_asset(account)
                    positions = trader.query_stock_positions(account)
                    orders = trader.query_stock_orders(account)
                    fills = trader.query_stock_trades(account)
                    report["accounts"].append(dict(subscribe=subscribed, asset=asset is not None,
                        positions=positions is not None, orders=orders is not None, trades=fills is not None))
            print(json.dumps(report), flush=True)
            return 0 if status == 0 and any(
                x["subscribe"] == 0 and all(x[k] for k in ("asset","positions","orders","trades"))
                for x in report["accounts"]) else 2
        finally:
            trader.stop()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--session", type=Path, required=True)
    parser.add_argument("--child", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.child:
        return inspect(args.root, args.session)
    try:
        return subprocess.run([sys.executable, "-B", "-m", "qmt_bridge.probe", *sys.argv[1:], "--child"],
                              timeout=20, check=False).returncode
    except subprocess.TimeoutExpired:
        print(json.dumps({"session": args.session.name, "error": "probe timeout"}))
        return 3


if __name__ == "__main__":
    raise SystemExit(main())
