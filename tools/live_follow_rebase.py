# -*- coding: utf-8 -*-
"""Manual opening-check reconciliation for the running hermes-live-follow (12/06 basis logic).

The running service compares the latest close snapshot with the current snapshot once per day and caches the
result as ``basis:<day>``. When a close snapshot is missing, its own fills make the check fail. This tool rebuilds
the expectation explicitly and only writes a new basis after the operator has seen the table:

    expected[symbol] = reference close snapshot + this link's own BUY fills - SELL fills emitted after it
    actual[symbol]   = latest account snapshot

Default is read-only. ``--apply`` writes ``basis:<day>`` (ok=true) and a DAY_BASIS_MANUAL_REBASE event after a
SQLite online backup. It refuses when orders are in flight, the snapshot is stale/invalid, or the account holds
fewer shares than this link owns. Differences outside the link (manual trades) need ``--accept-diff``; an operator
override ``--force`` also accepts a shortfall or a missing close snapshot and only rewrites the day basis (the
ledger's owned shares are never changed). Stale snapshots, a wrong account and in-flight orders are never forced.
`serve` runs the console responder (systemd `hermes-live-follow-rebase`): the console uploads
`rebase_req/req-<id>.json` over its restricted SFTP account, the responder validates scope, age and mode, runs the
same check (and rebuild) and answers in `rebase_result/res-<id>.json`. The running live_follow code is untouched.
Run on the execution server as the service user, e.g.:

    runuser -u hermes_bridge -- /opt/hermes-signal-bridge/.venv/bin/python - [--apply] < live_follow_rebase.py
"""
import argparse
import json
import os
import re
import sqlite3
import sys
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
from pathlib import Path

SH = timezone(timedelta(hours=8))
SYMBOL = re.compile(r"\d{6}\.(SH|SZ)")
DEFAULT_CONFIG = "/opt/hermes-signal-bridge/live_follow.json"


def at(text):
    value = datetime.fromisoformat(str(text))
    return value if value.tzinfo else value.replace(tzinfo=SH)


def shares(doc):
    out = {}
    for p in (doc or {}).get("positions", []):
        sym = str(p.get("symbol", ""))
        qty = int(p.get("total_shares") or 0)
        if SYMBOL.fullmatch(sym) and qty:
            out[sym] = qty
    return out


def close_reference(queue_root, day):
    """Same choice as LiveFollower.close_snapshot: newest valid close snapshot strictly before ``day``."""
    close_dir = Path(queue_root) / "snapshot" / "close"
    if not close_dir.is_dir():
        return None, None
    for name in sorted((n for n in close_dir.iterdir() if n.suffix == ".json" and n.stem < day), reverse=True):
        try:
            doc = json.loads(name.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(doc, dict) and D(str(doc.get("total_asset") or "0")) > 0:
            return name.stem, doc
    return None, None


def check_snapshot(doc, cfg, now, max_age):
    problems = []
    if not isinstance(doc, dict):
        return ["没有最新持仓快照"]
    try:
        age = (now - at(doc.get("snapshot_at") or doc.get("reported_at"))).total_seconds()
        if not 0 <= age <= max_age:
            problems.append("快照已过期 %.0f 秒（上限 %s 秒），请确认 QMT 和持仓同步在运行" % (age, max_age))
    except (TypeError, ValueError):
        problems.append("快照时间无效")
    st = doc.get("statuses") or {}
    if st.get("ACCOUNT") != "OK" or st.get("POSITION") != "OK":
        problems.append("快照状态不是 OK：%s" % st)
    if D(str(doc.get("total_asset") or "0")) <= 0:
        problems.append("快照总资产为 0")
    if str(doc.get("account_tail") or "") != str(cfg.get("account_tail") or ""):
        problems.append("账户尾号不符：快照 %s，配置 %s" % (doc.get("account_tail"), cfg.get("account_tail")))
    return problems


def _has_table(db, name):
    return db.execute("select 1 from sqlite_master where type='table' and name=?", (name,)).fetchone() is not None


def reconcile(db, ref_doc, actual_doc):
    ref_at = at(ref_doc.get("snapshot_at") or ref_doc.get("reported_at"))
    deltas, fills = {}, []
    for r in db.execute("select id, symbol, side, filled, emitted_at from parent where filled > 0 order by emitted_at"):
        if at(r[4]) <= ref_at:
            continue
        sign = 1 if r[2] == "BUY" else -1
        deltas[r[1]] = deltas.get(r[1], 0) + sign * int(r[3])
        fills.append(dict(id=r[0], symbol=r[1], side=r[2], filled=int(r[3]), at=r[4]))
    if _has_table(db, "external_fill"):
        for deal_id, sym, qty, traded_at in db.execute(
            "select deal_id, symbol, shares, traded_at from external_fill order by traded_at"
        ):
            if at(traded_at) <= ref_at:
                continue
            deltas[sym] = deltas.get(sym, 0) - int(qty)
            fills.append(dict(id="ext-" + str(deal_id), symbol=sym, side="SELL(外部)", filled=int(qty), at=traded_at))
    base, actual = shares(ref_doc), shares(actual_doc)
    owned = {r[0]: int(r[1] or 0) for r in db.execute("select symbol, sum(owned) from live_cycle group by symbol")}
    rows = []
    for sym in sorted(set(base) | set(actual) | set(deltas) | {s for s, q in owned.items() if q}):
        exp = base.get(sym, 0) + deltas.get(sym, 0)
        act = actual.get(sym, 0)
        rows.append(dict(symbol=sym, base=base.get(sym, 0), own_delta=deltas.get(sym, 0), expected=exp,
                         actual=act, owned=owned.get(sym, 0), match=exp == act, shortfall=act < owned.get(sym, 0)))
    return rows, fills, owned


def strategy_capital(doc, owned, ratio):
    base = D(str(doc["total_asset"]))
    for p in doc.get("positions", []):
        total = int(p.get("total_shares") or 0)
        if total > 0 and SYMBOL.fullmatch(str(p.get("symbol", ""))):
            foreign = max(0, total - owned.get(p["symbol"], 0))
            base -= D(str(p.get("market_value") or "0")) * foreign / total
    return (max(D(0), base) * D(str(ratio))).quantize(D(".01"))


NO_REF_DOC = dict(positions=[], snapshot_at="1970-01-01T00:00:00+08:00")


def evaluate(cfg, *, day, now, apply=False, accept_diff=False, force=False, max_age=60, note="", source="cli"):
    """Check (and with ``apply`` rebuild) today's basis. Returns a JSON-safe result with a verdict:
    PASS / ALREADY_OK / DIFF / SHORTFALL / NO_REFERENCE / INFLIGHT / BLOCKED / APPLIED / FORCED.

    ``force`` (operator override) also accepts DIFF, SHORTFALL and NO_REFERENCE. It only rewrites ``basis:<day>``;
    this link's owned shares in the ledger are never changed, sells stay capped by the account's sellable shares.
    A stale/invalid snapshot, a wrong account and in-flight orders can never be forced."""
    lines = []
    res = dict(day=day, at=now.isoformat(), mode="apply" if apply else "check", accept_diff=bool(accept_diff),
               force=bool(force), lines=lines, rows=[], problems=[], shortfalls=[], inflight=0, capital=None,
               basis_before=None, basis_after=None, backup=None)

    def done(verdict, code):
        res.update(verdict=verdict, code=code)
        return res

    db = sqlite3.connect(cfg["live_ledger"], timeout=15)
    try:
        saved = db.execute("select v from meta where k=?", ("basis:" + day,)).fetchone()
        saved = json.loads(saved[0]) if saved else None
        res["basis_before"] = saved
        lines.append("交易日 %s  当前开盘核对：%s" % (day, (
            "通过" if saved.get("ok") else "未通过（%s）" % ",".join(saved.get("reasons") or [])) if saved else "尚未生成"))
        try:
            actual = json.loads(Path(cfg["actual_snapshot_path"]).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            actual = None
        problems = check_snapshot(actual, cfg, now, max_age)
        if problems:
            res["problems"] = problems
            lines.extend("✘ " + p for p in problems)
            return done("BLOCKED", 3)
        open_n = db.execute("select count(*) from parent where is_final=0").fetchone()[0]
        if open_n:
            res["inflight"] = open_n
            lines.append("… 有 %d 笔在途委托，等其终结后再对账" % open_n)
            return done("INFLIGHT", 3)
        ref_day, ref = close_reference(cfg["queue_root"], day)
        rows, fills, owned = reconcile(db, ref or NO_REF_DOC, actual)
        res["rows"] = rows
        if ref is None:
            lines.append("参照：无收盘快照（期望 = 本链路全部成交）  实际：最新快照 %s" % actual.get("snapshot_at"))
        else:
            lines.append("参照：收盘快照 %s（%s）  实际：最新快照 %s" % (ref_day, ref.get("snapshot_at"),
                                                               actual.get("snapshot_at")))
        lines.append("参照之后本链路成交：" + ("; ".join("%s %s %s %d" % (f["at"][:19], f["symbol"], f["side"], f["filled"])
                                                for f in fills) or "无"))
        lines.append("%-10s %7s %9s %7s %7s %9s  结果" % ("标的", "参照", "本链路成交", "期望", "实际", "本链路持有"))
        for r in rows:
            flag = "✔" if r["match"] else "✘ 差 %+d" % (r["actual"] - r["expected"])
            if r["shortfall"]:
                flag += "（实际少于本链路持有）"
            lines.append("%-10s %9d %+12d %9d %9d %12d  %s" % (r["symbol"], r["base"], r["own_delta"], r["expected"],
                                                              r["actual"], r["owned"], flag))
        capital = strategy_capital(actual, owned, cfg.get("capital_ratio", "1.0"))
        res["capital"] = str(capital)
        lines.append("按最新快照计算的实盘策略本金：%s 元（总资产 %s）" % (capital, actual.get("total_asset")))
        manual_locks = []
        if _has_table(db, "manual_lock"):
            manual_locks = [
                dict(cycle_key=r[0], symbol=r[1], reason=r[2], locked_at=r[3])
                for r in db.execute(
                    "select cycle_key, symbol, reason, locked_at from manual_lock where trade_date=? order by symbol",
                    (day,),
                )
            ]
        res["manual_locks"] = manual_locks
        if manual_locks:
            lines.append("▲ 今日人工撤单暂停跟单：" + "，".join(
                "%s（%s）" % (m["symbol"], str(m["locked_at"])[11:19]) for m in manual_locks))
        mismatched = [r for r in rows if not r["match"]]
        shortfalls = [dict(symbol=r["symbol"], owned=r["owned"], actual=r["actual"]) for r in rows if r["shortfall"]]
        res["shortfalls"] = shortfalls
        if saved and saved.get("ok") and not manual_locks:
            lines.append("✔ 今日开盘核对本来就是通过状态，无需重建")
            return done("ALREADY_OK", 0)
        if shortfalls and not force:
            lines.append("✘ 账户持股少于本链路持有，可能有人工卖出或回报缺失。可强制恢复买入，账本持股不改")
            return done("SHORTFALL", 2)
        if ref is None and not force:
            lines.append("✘ 没有收盘快照作参照。可强制恢复买入")
            return done("NO_REFERENCE", 2)
        if mismatched and not (accept_diff or force):
            lines.append("✘ 有本链路成交解释不了的差异（多为人工买卖）。确认后可强制恢复买入")
            return done("DIFF", 2)
        if not apply:
            lines.append("✔ 对账通过，可以重建今日基准并恢复买入")
            return done("PASS", 0)
        forced = bool(force and (shortfalls or ref is None or mismatched))
        bak = "%s.bak-%s-rebase" % (cfg["live_ledger"], now.strftime("%Y%m%d-%H%M%S"))
        target = sqlite3.connect(bak)
        db.backup(target)
        target.close()
        basis = dict(day=day, ok=True, reasons=[],
                     source="MANUAL_%s:%s+OWN_FILLS" % ("FORCE" if forced else "REBASE",
                                                        "CLOSE:" + ref_day if ref else "NO_CLOSE"),
                     capital=str(capital),
                     manual=dict(at=now.isoformat(), via=source, note=note, forced=forced, prev=saved,
                                 snapshot_at=actual.get("snapshot_at"), shortfalls=shortfalls,
                                 accepted_diff=[dict(symbol=r["symbol"], expected=r["expected"], actual=r["actual"])
                                                for r in mismatched],
                                 fills=[f["id"] for f in fills], backup=bak))
        kind = "DAY_BASIS_MANUAL_FORCE" if forced else "DAY_BASIS_MANUAL_REBASE"
        db.execute("insert or replace into meta values(?,?)", ("basis:" + day, json.dumps(basis, ensure_ascii=False)))
        db.execute("insert into event(at,kind,detail) values(?,?,?)",
                   (now.isoformat(), kind, json.dumps(basis, ensure_ascii=False, sort_keys=True)))
        if manual_locks:
            db.execute("delete from manual_lock where trade_date=?", (day,))
            db.execute("insert into event(at,kind,detail) values(?,?,?)",
                       (now.isoformat(), "MANUAL_LOCK_CLEARED",
                        json.dumps(dict(day=day, via=source, note=note, cleared=manual_locks),
                                   ensure_ascii=False, sort_keys=True)))
            lines.append("✔ 已解除今日人工撤单暂停：%s" % "、".join(sorted({m["symbol"] for m in manual_locks})))
        db.commit()
        res.update(basis_after=basis, backup=bak)
        if forced:
            lines.append("▲ 已强制恢复买入，本金 %s 元。账本持股未改，差异已记入审计。备份：%s" % (capital, bak))
            for s in shortfalls:
                lines.append("  请核查 %s：本链路持有 %d 股，账户只有 %d 股，卖出按账户可卖数执行"
                             % (s["symbol"], s["owned"], s["actual"]))
            return done("FORCED", 0)
        lines.append("✔ 已重建今日基准，本金 %s 元，服务器下一秒恢复买入。备份：%s" % (capital, bak))
        return done("APPLIED", 0)
    finally:
        db.close()


def run(cfg, *, day, now, apply=False, accept_diff=False, force=False, max_age=60, note="", out=print):
    res = evaluate(cfg, day=day, now=now, apply=apply, accept_diff=accept_diff, force=force, max_age=max_age,
                   note=note)
    for line in res["lines"]:
        out(line)
    return res["code"]


# ---------- console requests over the restricted SFTP queue ----------
REQ_NAME = re.compile(r"req-([0-9a-f]{16,32})\.json")
REQ_MAX_BYTES = 4096
REQ_MAX_AGE = 120
APPLY_GAP_SECONDS = 10


def atomic_write(path, doc):
    path = Path(path)
    tmp = path.parent / (".tmp." + path.name)
    raw = json.dumps(doc, ensure_ascii=False, default=str).encode("utf-8")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o640)
    try:
        os.write(fd, raw)
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(tmp, path)


def parse_request(raw, name, cfg, now):
    """Validate a console request. Returns (request, None) or (None, reason)."""
    m = REQ_NAME.fullmatch(name)
    if not m:
        return None, "BAD_NAME"
    if len(raw) > REQ_MAX_BYTES:
        return None, "TOO_LARGE"
    try:
        req = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None, "BAD_JSON"
    if not isinstance(req, dict) or req.get("schema") != "rebase_req_v1" or req.get("id") != m.group(1):
        return None, "BAD_SCHEMA"
    for key in ("environment", "bridge_mode", "account_alias"):
        if req.get(key) != cfg.get(key):
            return None, "SCOPE_MISMATCH:" + key
    if req.get("mode") not in ("check", "apply") or not isinstance(req.get("accept_diff", False), bool) or \
            not isinstance(req.get("force", False), bool) or (req.get("force") and req.get("mode") != "apply"):
        return None, "BAD_MODE"
    try:
        age = (now - at(req.get("created_at"))).total_seconds()
    except (TypeError, ValueError):
        return None, "BAD_TIME"
    if not -30 <= age <= REQ_MAX_AGE:
        return None, "EXPIRED"
    if req.get("day") != now.date().isoformat():
        return None, "NOT_TODAY"
    return req, None


def serve_once(cfg, now, state, max_age=60):
    root = Path(cfg["queue_root"])
    req_dir, res_dir = root / "rebase_req", root / "rebase_result"
    handled = 0
    for path in sorted(req_dir.iterdir()) if req_dir.is_dir() else []:
        if path.name.startswith("."):
            continue
        try:
            raw = path.read_bytes()
        except OSError:
            continue
        req, reason = parse_request(raw, path.name, cfg, now)
        rid = REQ_NAME.fullmatch(path.name).group(1) if REQ_NAME.fullmatch(path.name) else None
        if req is None:
            res = dict(verdict="REJECTED", code=4, at=now.isoformat(), lines=["✘ 请求无效：" + reason])
        elif req["mode"] == "apply" and time.monotonic() - state.get("last_apply", -1e9) < APPLY_GAP_SECONDS:
            res = dict(verdict="REJECTED", code=4, at=now.isoformat(), lines=["✘ 重建过于频繁，请稍后再试"])
        else:
            res = evaluate(cfg, day=req["day"], now=now, apply=req["mode"] == "apply",
                           accept_diff=req.get("accept_diff", False), force=req.get("force", False),
                           max_age=max_age, note=str(req.get("note") or "")[:200], source="console")
            if res["verdict"] in ("APPLIED", "FORCED"):
                state["last_apply"] = time.monotonic()
        if rid:
            res["id"] = rid
            atomic_write(res_dir / ("res-%s.json" % rid), res)
        try:
            path.unlink()
        except OSError:
            pass
        handled += 1
    cutoff = time.time() - 86400
    for path in res_dir.glob("res-*.json") if res_dir.is_dir() else []:
        try:
            if path.stat().st_mtime < cutoff:
                path.unlink()
        except OSError:
            pass
    return handled


def serve(cfg, interval=1.0, max_age=60):
    state = {}
    print("REBASE_RESPONDER_READY", cfg["queue_root"], flush=True)
    while True:
        try:
            serve_once(cfg, datetime.now(SH), state, max_age=max_age)
        except Exception as exc:  # keep serving; the console shows a timeout
            print("REBASE_RESPONDER_ERROR %s: %s" % (type(exc).__name__, exc), flush=True)
        time.sleep(interval)


def main(argv=None):
    ap = argparse.ArgumentParser(description="人工对账并重建 hermes-live-follow 今日开盘基准（默认只读）")
    ap.add_argument("command", nargs="?", choices=("check", "serve"), default="check")
    ap.add_argument("--config", default=DEFAULT_CONFIG)
    ap.add_argument("--day", default=None, help="交易日 YYYY-MM-DD，默认今天")
    ap.add_argument("--max-age", type=float, default=60, help="最新快照允许的最大秒数")
    ap.add_argument("--apply", action="store_true", help="写入今日基准")
    ap.add_argument("--accept-diff", action="store_true", help="确认差异为人工交易并接受")
    ap.add_argument("--force", action="store_true", help="强制恢复买入：接受差异、份额短缺或无收盘快照（账本持股不改）")
    ap.add_argument("--note", default="", help="写入审计记录的说明")
    args = ap.parse_args(argv)
    cfg = json.loads(Path(args.config).read_text(encoding="utf-8"))
    if args.command == "serve":
        return serve(cfg, max_age=args.max_age)
    now = datetime.now(SH)
    if args.force and not args.apply:
        ap.error("--force 需要同时加 --apply")
    return run(cfg, day=args.day or now.date().isoformat(), now=now, apply=args.apply,
               accept_diff=args.accept_diff, force=args.force, max_age=args.max_age, note=args.note)


if __name__ == "__main__":
    sys.exit(main())