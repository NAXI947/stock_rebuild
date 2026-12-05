# -*- coding: utf-8 -*-
"""Windows 侧：常驻共享内存发布器 + 分步手动发单（实盘 100 股小额测试用）。

设计要点：
  * 进程常驻，段（hermes_signal）在两次手动发单之间保持存活，epoch 不变，
    保证 QMT reader 游标连续、不会因段销毁触发防重放对齐而漏掉第二笔。
  * 交互式命令，方便你「分两步手动发单」：
        卖 159805.SZ 100     -> 发卖出单，校验持仓匹配 + T+1 可卖（QMT 侧终极校验）
        buy 515880.SH 100    -> 发买入单，校验可用资金（QMT 侧终极校验）
        list                 -> 列出已发布信号
        quit / exit          -> 退出（销毁段）
  * 也可以直接命令行注入单条：--signal '{"side":"SELL","symbol":"159805.SZ",...}'

这是演示/联调工具，不是生产发单入口。生产发布应复用 SignalPublisher，
在 local.py 接管信号后调用 publish()。
"""
import argparse
import json
import sys
import time

from .shm_publisher import SignalPublisher
from .shm_protocol import SEG_NAME, SEG_SIZE


def _make_order(side, symbol, shares, limit_price, signal_id):
    """构造一条与 reader on_signal 字段对齐的下单信号（限价单，必须给价）。"""
    now = time.time()
    return {
        "signal_id": signal_id,
        "client_order_id": signal_id,
        "side": side.upper(),
        "target_shares": int(shares),
        "symbol": symbol,
        "limit_price": limit_price,
        "expire_ts": now + 30,
    }


def _parse_cmd(line):
    parts = line.strip().split()
    if not parts:
        return None
    verb = parts[0].lower()
    if verb in ("quit", "exit", "q"):
        return ("quit",)
    if verb == "list":
        return ("list",)
    if verb in ("sell", "buy", "s", "b"):
        if len(parts) < 4:
            return None
        side = "SELL" if verb in ("sell", "s") else "BUY"
        symbol = parts[1].upper()
        try:
            shares = int(parts[2])
            limit_price = float(parts[3])
        except ValueError:
            return None
        if shares <= 0 or limit_price <= 0:
            return None
        return ("order", side, symbol, shares, limit_price)
    return None


def _interactive(pub):
    print("输入命令（示例，最后一个参数是限价）：")
    print("   sell 159805.SZ 100 1.070   # 卖 100 股 @ 1.070")
    print("   buy  515880.SH 100 1.060   # 买 100 股 @ 1.060")
    print("   list                        # 查看已发信号")
    print("   quit                        # 退出")
    seq = 0
    while True:
        try:
            line = input("SHM> ").strip()
        except (EOFError, KeyboardInterrupt):
            print("")
            break
        if not line:
            continue
        parsed = _parse_cmd(line)
        if parsed is None:
            print("  无法识别，格式：sell/buy <代码> <股数> <限价>")
            continue
        if parsed[0] == "quit":
            break
        if parsed[0] == "list":
            print("  已发信号数：%d（seq 到 %d）" % (seq, seq))
            continue
        _, side, symbol, shares, limit_price = parsed
        seq += 1
        sig_id = "live-%s-%d" % (side.lower(), seq)
        order = _make_order(side, symbol, shares, limit_price, sig_id)
        pub.publish(order)
        print("  已发布 seq=%d signal_id=%s side=%s symbol=%s shares=%d price=%s" % (
            seq, sig_id, side, symbol, shares, limit_price), flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--signal", help="JSON 信号，写入后进入交互（不退出）")
    parser.add_argument("--keep", type=float, default=0, help="保持存活秒数（0=无限，默认）")
    args = parser.parse_args()

    with SignalPublisher(SEG_NAME, SEG_SIZE) as pub:
        print("SHM_PUB ready: segment=%s epoch=%d" % (SEG_NAME, pub._epoch), flush=True)

        if args.signal:
            order = json.loads(args.signal)
            if "expire_ts" not in order:
                order["expire_ts"] = time.time() + 30
            if "signal_id" not in order:
                order["signal_id"] = order.get("client_order_id", "auto")
            seq = pub.publish(order)
            print("SHM_PUB published seq=%d signal_id=%s" % (seq, order["signal_id"]), flush=True)

        if args.keep > 0:
            end = time.time() + args.keep
            try:
                while time.time() < end:
                    print("SHM_PUB alive", flush=True)
                    time.sleep(2)
            except KeyboardInterrupt:
                print("SHM_PUB stopped", flush=True)
        else:
            _interactive(pub)


if __name__ == "__main__":
    main()
