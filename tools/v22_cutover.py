"""Plan, apply and reverse a versioned v2.2 account cutover under the normal publication lock."""
import argparse
from copy import deepcopy
import json
from pathlib import Path
import re

from redis import Redis
from modules.strategy_hermes import account_v22 as engine
from modules.strategy_hermes import ratchet_v22 as exits
from modules.strategy_hermes.ledger import encode, fingerprint
from modules.strategy_hermes.simulator import decimal, moment
from modules.strategy_hermes.stage2.postgres import PostgresLedger
from modules.strategy_hermes.stage2.settings import Settings, parse_costs_config


def config_change(account, pack):
    state, config = account["body"], account["config"]
    if not pack.get("strategy_revision") or not pack.get("costs"):
        raise ValueError("an explicit strategy and complete cost schedule are required")
    if set(pack["costs"]) != {"fee_rate", "minimum_fee", "slippage_bps"}:
        raise ValueError("three explicit cost parameters required")
    new = engine.account(config["capital"], config["parameters"], parse_costs_config(pack["costs"]),
                         strategy_revision=pack["strategy_revision"])
    if "strategy_revision" in state or "legacy_fee_rules" in state:
        raise ValueError("account already configured for a cutover")
    old = engine.execution_rules(state)
    if config.get("execution_rules") != state.get("execution_rules"):
        raise ValueError("existing cost snapshots disagree")
    state["legacy_fee_rules"] = old.snapshot()
    binding = engine.fee_binding(old)
    for position in state["positions"].values():
        position.update(binding)
    for order in state["orders"]:
        if order["state"] == "PENDING" and order["action"] == "BUY":
            order.update(binding)
    for key in ("strategy_revision", "execution_rules"):
        config[key] = state[key] = new[key]


def backfill_change(account, pack):
    state = account["body"]
    if not state.get("strategy_revision") or pack.get("schema_version") != "atr-reconstruction-v1":
        raise ValueError("configured account and frozen reconstruction required")
    targets = {code: p for code, p in state["positions"].items() if p.get("atr") is None}
    missed = sorted(set(targets) - set(pack["items"]))
    if missed:
        raise ValueError("missing reconstruction: " + ",".join(missed))
    for code, position in targets.items():
        row = pack["items"][code]
        if (row.get("etf") != code or row.get("mode") != "RECONSTRUCTED" or row.get("atr20") is None
                or not row.get("batches") or not row.get("source") or not row.get("window")
                or row.get("coverage_days") != 20 or not row.get("atr_as_of")
                or row["atr_as_of"] >= position["day"] or not row.get("available_at")):
            raise ValueError("incomplete frozen ATR: " + code)
        opening_fill = next(f for f in position["book"]["fills"] if f["action"] == "BUY")
        opening = next(o for o in state["orders"] if o["id"] == opening_fill["order_id"])
        if moment(row["report_at"]) != moment(opening["candidate"]["at"]):
            raise ValueError("ATR report does not match original order: " + code)
        atr = decimal(row["atr20"])
        calendar = [d for d in account["config"]["calendar"] if d < position["day"]]
        windows = [calendar[len(calendar)-20-lag:len(calendar)-lag] for lag in (0, 1, 2)]
        bars = row.get("bars", [])
        if (row["window"] not in windows or len(row["window"]) != 20 or row["window"][-1] != row["atr_as_of"]
                or [bar["trade_date"] for bar in bars] != row["window"]):
            raise ValueError("invalid ATR calendar window: " + code)
        true_ranges = []
        for bar in bars:
            high, low, close = (decimal(bar[k]) for k in ("high_cny", "low_cny", "pre_close_cny"))
            if (bar["code"] != code or bar["batch"] not in row["batches"] or min(low, close) <= 0
                    or high < low or moment(bar["available_at"]) > moment(row["available_at"])):
                raise ValueError("invalid ATR source row: " + code)
            true_ranges.append(max(high-low, abs(high-close), abs(low-close)) / close)
        if atr != (sum(true_ranges) / 20).quantize(decimal("0.000001")):
            raise ValueError("ATR disagrees with frozen source bars: " + code)
        position["time_exit_atr"] = position["atr"]
        position["atr"] = str(atr)
        position["atr_evidence"] = {k: deepcopy(row[k]) for k in
                                    ("source", "mode", "atr_as_of", "report_at", "coverage_days",
                                     "available_at", "window", "batches")}
        position["atr_evidence"]["input_sha"] = fingerprint(row)
        lines = position["lines"]
        recalculated = exits.levels(state["regime"], atr, position["limit_ratio"], state["parameters"])
        lines["atr_missing"] = False
        opened_at = moment(opening_fill.get("at") or opening_fill["filled_at"])
        triggered = {o["reason"] for o in state["orders"] if o["etf"] == code and o["action"] != "BUY"
                     and moment(o["at"]) >= opened_at}
        peak_gain = decimal(position["peak"]) / decimal(position["cost"]) - 1
        target_touched = peak_gain >= decimal(lines["target"]) or "TARGET_PROFIT_REDUCE" in triggered
        if "STOP_LOSS_HIT" not in triggered:
            new_stop = max(decimal(position["stop_loss_price"]),
                           decimal(position["cost"]) * (1 - decimal(recalculated["stop"])))
            if new_stop > decimal(position["stop_loss_price"]):
                position["stop_loss_price"] = exits.stored_decimal(new_stop)
            lines["stop"] = recalculated["stop"]
        if position.get("breakeven_price") is None and peak_gain < decimal(lines["arm"]):
            lines["arm"] = recalculated["arm"]
        if not position.get("reduced") and not target_touched:
            lines["target"] = recalculated["target"]
        if position.get("trailing_price") is None and not target_touched:
            lines["drawdown"] = recalculated["drawdown"]


def difference(before, after, path=()):
    if before == after:
        return []
    result = []
    if isinstance(before, dict) and isinstance(after, dict):
        for k in sorted(before.keys() | after.keys()):
            if k not in before or k not in after:
                item = {"path": [*path, k]}
                if k in before:
                    item["before"] = before[k]
                if k in after:
                    item["after"] = after[k]
                result.append(item)
            else:
                result.extend(difference(before[k], after[k], (*path, k)))
        return result
    if isinstance(before, list) and isinstance(after, list) and len(before) == len(after):
        for i, (left, right) in enumerate(zip(before, after)):
            result.extend(difference(left, right, (*path, i)))
        return result
    return [{"path": list(path), "before": before, "after": after}]


def undo(account, changes):
    for item in reversed(changes):
        parent = account
        for part in item["path"][:-1]:
            parent = parent[part]
        key = item["path"][-1]
        if "before" in item:
            parent[key] = item["before"]
        else:
            del parent[key]


def business_hash(account):
    return fingerprint({**account, "body": {k:v for k,v in account["body"].items() if k != "view_revision"}})


def change(ledger, cache, *, batch, step, mode, pack=None, expected=None):
    if not re.fullmatch(r"[a-zA-Z0-9_.-]{1,64}", batch) or step not in ("config", "backfill"):
        raise ValueError("invalid batch/step")
    if mode not in ("plan", "apply", "reverse"):
        raise ValueError("invalid mode")
    ns = ledger.ns
    target = step
    receipt = f"cutover:{batch}:{target}"
    with ledger._connect() as conn, conn.transaction():
        if mode == "plan":
            conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        else:
            conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))", (ns,))
        sql = "SELECT config,body FROM v22_accounts WHERE ns=%s"
        row = conn.execute(sql + ("" if mode == "plan" else " FOR UPDATE"), (ns,)).fetchone()
        if not row:
            raise ValueError("formal account is missing")
        account = dict(config=json.loads(row[0]), body=json.loads(row[1]))
        revision = int(account["body"].get("view_revision", 0))
        current = business_hash(account)
        before = fingerprint(account)
        business_count, = conn.execute("""SELECT count(*) FROM v22_receipts
            WHERE ns=%s AND NOT starts_with(event_id,'cutover:')""", (ns,)).fetchone()
        history = {r[0]:r[1:] for r in conn.execute("""SELECT step,input_sha,before_sha,after_sha,
            business_receipts,changes,applied_revision,reversed_revision FROM v22_cutover_steps
            WHERE ns=%s AND batch=%s""", (ns, batch)).fetchall()}
        prior = history.get(step)
        digest = fingerprint(pack) if pack is not None else None
        if mode == "reverse":
            if not prior:
                raise ValueError("step has no forward receipt")
            _, old_hash, new_hash, recorded_count, changes_json, _, reversed_revision = prior
            if reversed_revision is not None:
                if current != old_hash or business_count != recorded_count:
                    raise ValueError("state changed after reverse")
                return dict(status="ALREADY_REVERSED", revision=reversed_revision)
            if current != new_hash or business_count != recorded_count:
                raise ValueError("account advanced: reconcile forward or reverse later step first")
            if step == "config" and "backfill" in history and history["backfill"][-1] is None:
                raise ValueError("reverse backfill first")
            changes = json.loads(changes_json)
            undo(account, changes)
            if business_hash(account) != old_hash:
                raise ValueError("reverse patch did not reproduce prior business state")
            if cache is None:
                raise ValueError("Redis high-water mark required for reversal")
            prefix = ledger.settings.redis_prefix
            if ns != prefix+"baseline":
                prefix += ns.removeprefix(prefix) + ":"
            highwater = int(cache.get(prefix+"snap:hermes:account_revision") or 0)
            revision = max(revision, highwater) + 1
            conn.execute("UPDATE v22_cutover_steps SET reversed_revision=%s WHERE ns=%s AND batch=%s AND step=%s",
                         (revision, ns, batch, step))
            receipt += ":reverse"
        else:
            if prior:
                if prior[0] != digest or prior[-1] is not None:
                    raise ValueError("changed input or reversed batch; a fresh batch is required")
                active = history.get("backfill") if history.get("backfill") and history["backfill"][-1] is None else prior
                if current != active[2] or business_count != active[3]:
                    raise ValueError("account advanced after migration")
                return dict(status="ALREADY_APPLIED", revision=prior[-2], before_sha=before, input_sha=digest)
            if step == "backfill" and ("config" not in history or history["config"][-1] is not None):
                raise ValueError("apply this batch configuration first")
            if step == "backfill" and (current != history["config"][2] or business_count != history["config"][3]):
                raise ValueError("account advanced after configuration")
            candidate = deepcopy(account)
            (config_change if step == "config" else backfill_change)(candidate, pack)
            changes = difference(account, candidate)
            result = dict(status="PLANNED", before_sha=before, input_sha=digest,
                          after_business_sha=business_hash(candidate), changes=changes)
            if mode == "plan":
                return result
            if not expected or expected != fingerprint([before, digest]):
                raise ValueError("approved before-state / frozen-input digest does not match")
            revision += 1
            conn.execute("""INSERT INTO v22_cutover_steps
                (ns,batch,step,input_sha,before_sha,after_sha,business_receipts,changes,applied_revision)
                VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                         (ns,batch,step,digest,current,result["after_business_sha"],business_count,encode(changes),revision))
            account = candidate
        account["body"]["view_revision"] = revision
        conn.execute("UPDATE v22_accounts SET config=%s,body=%s WHERE ns=%s",
                     (encode(account["config"]), encode(account["body"]), ns))
        conn.execute("INSERT INTO v22_receipts(ns,event_id,digest) VALUES(%s,%s,%s)",
                     (ns, receipt, fingerprint([receipt,business_hash(account),revision])))
        conn.execute("""INSERT INTO outbox(ns,report_id,event_key,target,payload)
            VALUES(%s,%s,%s,'redis',%s)""", (ns,receipt,"v22-account:"+receipt,encode({"dataset":"v22-account"})))
        return dict(status="REVERSED" if mode == "reverse" else "APPLIED", step=step, receipt=receipt,
                    revision=revision, after_business_sha=business_hash(account), changes=changes)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--env-file", type=Path, required=True)
    parser.add_argument("--batch", required=True)
    parser.add_argument("--step", required=True, choices=("config","backfill"))
    parser.add_argument("--mode", required=True, choices=("plan","apply","reverse"))
    parser.add_argument("--pack", type=Path)
    parser.add_argument("--expected", help="approval digest printed by plan")
    args = parser.parse_args()
    settings = Settings.read(args.env_file)
    ledger = PostgresLedger(settings, "LIVE")
    pack = json.loads(args.pack.read_text()) if args.pack else None
    if args.mode != "reverse" and pack is None:
        parser.error("--pack is required for plan and apply")
    with Redis.from_url(settings.redis_url, socket_timeout=4, socket_connect_timeout=4) as cache:
        result = change(ledger, cache, batch=args.batch, step=args.step, mode=args.mode, pack=pack, expected=args.expected)
    if result["status"] == "PLANNED":
        result["approval_sha"] = fingerprint([result["before_sha"], result["input_sha"]])
    print(encode(result))


if __name__ == "__main__":
    main()
