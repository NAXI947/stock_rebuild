# -*- coding: utf-8 -*-
"""Local Windows reader for QMT FormulaOutput read-only position snapshots.

Reads D:\\XTQMT\\userdata\\log\\XtClient_FormulaOutput_YYYYMMDD.log, extracts
CRC32-verified HERMES_POS_SNAP_BEGIN ... HERMES_POS_SNAP_END frames, and prints
a structured summary splitting strategy ETFs vs non-strategy read-only holdings.

Local-only tool; no network, no shared memory, no trading calls.
"""
import argparse
from datetime import datetime
from decimal import Decimal
import json
import os
import re
import sys
import tempfile
import time
import zlib

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

DEFAULT_LOG_DIR = r"D:\XTQMT\userdata\log"
DEFAULT_ALLOWED_ETFS = "159253.SZ,515220.SH,512480.SH,512800.SH,515880.SH"

FRAME_RE = re.compile(
    r"HERMES_POS_SNAP_BEGIN ([0-9a-f]{8}) (\{.*?\}) HERMES_POS_SNAP_END"
)


def default_log_path(log_dir=None):
    day = datetime.now().strftime("%Y%m%d")
    return os.path.join(log_dir or DEFAULT_LOG_DIR, f"XtClient_FormulaOutput_{day}.log")


def parse_frames(text):
    """Extract all CRC32-verified snapshot dicts from log text."""
    frames = []
    for m in FRAME_RE.finditer(text):
        crc_hex, body = m.group(1), m.group(2)
        actual = "%08x" % (zlib.crc32(body.encode("utf-8")) & 0xFFFFFFFF)
        if actual != crc_hex:
            continue
        try:
            obj = json.loads(body)
        except ValueError:
            continue
        if isinstance(obj, dict):
            frames.append(obj)
    return frames


def read_log_frames(path):
    if not os.path.isfile(path):
        return []
    with open(path, "rb") as fp:
        raw = fp.read()
    text = raw.decode("gb18030", errors="replace")
    return parse_frames(text)


def is_complete_ok(snap):
    st = snap.get("statuses") or {}
    return st.get("ACCOUNT") == "OK" and st.get("POSITION") == "OK"


def _fmt_dec(d):
    s = format(d, "f")
    return s.rstrip("0").rstrip(".") if "." in s else s


def split_positions(snap, allowed_etfs):
    """Split positions into strategy vs non-strategy read-only and compute strategy_asset_base."""
    strategy = []
    non_strategy = []
    non_strategy_mv = Decimal("0")
    for pos in snap.get("positions", []):
        sym = pos.get("symbol", "")
        if sym in allowed_etfs:
            strategy.append(pos)
        else:
            non_strategy.append(pos)
            mv = pos.get("market_value")
            if mv is not None:
                non_strategy_mv += Decimal(str(mv))
    total_raw = snap.get("total_asset")
    if total_raw is not None:
        base = max(Decimal("0"), Decimal(str(total_raw)) - non_strategy_mv)
        strategy_asset_base = _fmt_dec(base)
    else:
        strategy_asset_base = None
    return strategy, non_strategy, _fmt_dec(non_strategy_mv), strategy_asset_base


def print_summary(snap, allowed_etfs):
    strategy, non_strategy, non_mv, base = split_positions(snap, allowed_etfs)
    print(
        f"SNAP seq={snap.get('seq')} at={snap.get('at')} "
        f"account_tail={snap.get('account_tail')} statuses={snap.get('statuses')}"
    )
    print(
        f"  cash_available={snap.get('cash_available')} "
        f"cash_frozen={snap.get('cash_frozen')} "
        f"total_asset={snap.get('total_asset')}"
    )
    print(
        f"  strategy_asset_base={base} "
        f"(excluded non_strategy_mv={non_mv})"
    )
    print("  [STRATEGY]")
    if not strategy:
        print("    (none)")
    for p in strategy:
        print(
            f"    {p['symbol']} total={p['total_shares']} "
            f"sellable={p['sellable_shares']} frozen={p.get('frozen_shares', 0)} "
            f"mv={p['market_value']} cost={p['unit_cost']} pnl={p.get('float_profit')}"
        )
    print("  [NON-STRATEGY READ-ONLY] (excluded from diff & strategy_asset_base)")
    if not non_strategy:
        print("    (none)")
    for p in non_strategy:
        print(
            f"    {p['symbol']} total={p['total_shares']} "
            f"sellable={p['sellable_shares']} mv={p['market_value']} cost={p['unit_cost']}"
        )
    deals = snap.get("deals", [])
    print(f"  orders_count={snap.get('orders_count')} deals_count={snap.get('deals_count')}")
    for d in deals:
        print(
            f"    DEAL id={d['id']} remark={d['remark']} {d['side']} {d['symbol']} "
            f"qty={d['quantity']} px={d['price']} amt={d['amount']} {d['day']} {d['time']}"
        )


def self_test():
    from qmt_bridge.qmt_position_readonly_model import format_frame

    mock_snap = dict(
        schema="qmt_pos_snap_v1",
        seq=1,
        at="2026-12-02T15:01:05+08:00",
        account_bound=True,
        account_tail="9072",
        statuses=dict(ACCOUNT="OK", POSITION="OK", ORDER="OK", DEAL="OK"),
        cash_available="76734.19",
        cash_frozen="0",
        total_asset="78278.99",
        positions=[
            dict(
                symbol="515880.SH", total_shares=100, sellable_shares=0,
                frozen_shares=0, market_value="44.8", unit_cost="0.448", float_profit="0",
            ),
            dict(
                symbol="000833.SZ", total_shares=100, sellable_shares=100,
                frozen_shares=0, market_value="1500", unit_cost="38.925", float_profit="-2392.5",
            ),
        ],
        orders_count=2,
        deals_count=2,
        deals=[
            dict(
                id="0106000034929599", sysid="320472", remark="0263a870ace1c0260d1a8418",
                symbol="159805.SZ", side="SELL", quantity=100, price="1.053",
                amount="105.3", day="20261202", time="11:14:46",
            ),
            dict(
                id="0000060004825245", sysid="320995", remark="a93715bb7af17c8ca6e28048",
                symbol="515880.SH", side="BUY", quantity=100, price="0.448",
                amount="44.8", day="20261202", time="11:15:17",
            ),
        ],
    )
    valid_line = format_frame(mock_snap)
    bad_line = valid_line.replace("HERMES_POS_SNAP_BEGIN ", "HERMES_POS_SNAP_BEGIN 00000000 ", 1)
    # Remove the original 8-hex crc right after the fake one so it's a single malformed crc frame
    bad_line = re.sub(r"HERMES_POS_SNAP_BEGIN 00000000 [0-9a-f]{8} ", "HERMES_POS_SNAP_BEGIN 00000000 ", bad_line, count=1)

    log_content = (
        "2026-12-02 15:01:00,100 [INFO] [0x000023f0] reqid = 0D:\\XTQMT\\python\\POS.py_01, output = [trade]start trading mode\n"
        "2026-12-02 15:01:00,123 [INFO] [0x00009cc0] reqid = 0D:\\XTQMT\\python\\POS.py_01, output = HERMES_POS_INIT bound=True tail=9072\n"
        + bad_line + "\n"
        + valid_line + "\n"
    )

    fd, tmp_path = tempfile.mkstemp(prefix="hermes_pos_log_test_", suffix=".log")
    os.close(fd)
    try:
        with open(tmp_path, "wb") as fp:
            fp.write(log_content.encode("gb18030"))
        frames = read_log_frames(tmp_path)
        assert len(frames) == 1, f"expected 1 valid frame (skipping corrupted), got {len(frames)}"
        got = frames[0]
        assert got == mock_snap, "parsed frame mismatch"
        allowed = set(DEFAULT_ALLOWED_ETFS.split(","))
        strat, non_strat, non_mv, base = split_positions(got, allowed)
        assert [p["symbol"] for p in strat] == ["515880.SH"]
        assert [p["symbol"] for p in non_strat] == ["000833.SZ"]
        assert Decimal(non_mv) == Decimal("1500")
        assert Decimal(base) == Decimal("76778.99"), f"unexpected strategy_asset_base={base}"
        print_summary(got, allowed)
        print("SELF-TEST PASSED: corrupted frame rejected, CRC32 valid frame parsed, strategy_asset_base verified")
    finally:
        if os.path.exists(tmp_path):
            os.unlink(tmp_path)


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--log", default=None, help="FormulaOutput log path (default today)")
    ap.add_argument("--allowed-etfs", default=DEFAULT_ALLOWED_ETFS)
    ap.add_argument("--latest", action="store_true", help="print latest valid frame already in log")
    ap.add_argument("--wait", action="store_true", help="wait for new frame appended after start")
    ap.add_argument("--once", action="store_true", help="exit after first new frame in --wait mode")
    ap.add_argument("--timeout", type=float, default=60.0)
    ap.add_argument("--self-test", action="store_true")
    args = ap.parse_args()

    if args.self_test:
        self_test()
        return

    log_path = args.log or default_log_path()
    allowed = {s.strip() for s in args.allowed_etfs.split(",") if s.strip()}

    if args.latest or not args.wait:
        frames = read_log_frames(log_path)
        if not frames:
            print(f"No valid HERMES_POS_SNAP frame found in {log_path}")
            sys.exit(1)
        ok_frames = [f for f in frames if is_complete_ok(f)]
        print(f"log_frames total={len(frames)} complete_ok={len(ok_frames)}")
        if ok_frames:
            print_summary(ok_frames[-1], allowed)
        else:
            print("WARNING: no complete OK frame found; showing latest raw frame:")
            print_summary(frames[-1], allowed)
        return

    # --wait mode: record existing frame count and poll for new frames
    seen = len(read_log_frames(log_path))
    print(f"Watching {log_path} (existing frames={seen}, timeout={args.timeout}s)...")
    deadline = time.time() + args.timeout
    got = 0
    while time.time() < deadline:
        frames = read_log_frames(log_path)
        if len(frames) > seen:
            for snap in frames[seen:]:
                print_summary(snap, allowed)
                got += 1
            seen = len(frames)
            if args.once:
                break
        time.sleep(0.5)
    if got == 0:
        print("Timeout waiting for new frame.")
        sys.exit(1)


if __name__ == "__main__":
    main()
