"""Exercise the cutover with a frozen real account in a new development namespace."""
import argparse
from copy import deepcopy
from dataclasses import replace
import gzip
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from types import SimpleNamespace

from redis import Redis
from modules.strategy_hermes import ratchet_v22 as exits
from modules.strategy_hermes.ledger import encode, fingerprint
from modules.strategy_hermes.simulator import moment
from modules.strategy_hermes.stage2.outbox import dispatch, redis_delivery
from modules.strategy_hermes.stage2.postgres import PostgresLedger
from modules.strategy_hermes.stage2.settings import Settings
from modules.strategy_hermes.stage2.v22_replay import LiveAccount
from modules.strategy_hermes.stage2.v22_worker import LiveV22Worker
from modules.strategy_hermes.v22_views import project_cycles, project_totals
from tools.v22_cutover import business_hash, change


def verify(value, message):
    if not value:
        raise AssertionError(message)


def refuses(action, reason):
    try:
        action()
    except ValueError as exc:
        verify(reason in str(exc), str(exc))
        return str(exc)
    raise AssertionError("expected refusal: " + reason)


def rehearse(args):
    settings = Settings.read(args.env_file)
    if settings.env != "development" or not re.fullmatch(r"[a-zA-Z0-9.-]{1,32}", args.run):
        raise ValueError("a new isolated development namespace is required")
    ledger = PostgresLedger(replace(settings, namespace="stock-v4:dev:cutover:" + args.run), "LIVE")
    pack = json.loads(args.parameters.read_text())
    if args.restart:
        os.environ["MODEL_COSTS_CONFIG"] = encode(pack["costs"])
        os.environ["MODEL_STRATEGY_REVISION_CONFIG"] = encode(pack["strategy_revision"])
        LiveV22Worker(ledger, args.calendar)
        return {"worker": "INITIALIZED"}
    clone = json.loads(args.account.read_text())
    atr = json.loads(args.atr.read_text())
    with (gzip.open(args.receipts, "rt") if args.receipts.suffix == ".gz" else args.receipts.open()) as file:
        evidence = json.load(file)
    ledger.migrate()
    store = LiveAccount(ledger)
    with ledger._connect() as conn:
        existing = conn.execute("SELECT to_regclass('v22_accounts')").fetchone()[0]
        if existing:
            verify(not conn.execute("SELECT 1 FROM v22_accounts WHERE ns=%s",(ledger.ns,)).fetchone(), "namespace in use")
    days = clone["config"]["calendar"]
    store.initialize(clone["config"]["capital"], days)
    with ledger._connect() as conn, conn.transaction():
        conn.execute("UPDATE v22_accounts SET config=%s,body=%s WHERE ns=%s",
                     (encode(clone["config"]),encode(clone["body"]),ledger.ns))
        with conn.cursor() as cur:
            cur.executemany("INSERT INTO v22_receipts(ns,event_id,digest) VALUES (%s,%s,%s)",
                            [(ledger.ns,event_id,digest) for event_id,digest in evidence["receipts"]])
        report = evidence["report"]
        conn.execute("INSERT INTO runs(ns,config,watermark,origin) VALUES (%s,'{}',%s,'LIVE')", (ledger.ns,report["at"]))
        conn.execute("INSERT INTO events(ns,kind,id,at,fingerprint,payload) VALUES (%s,'report',%s,%s,%s,%s)",
                     (ledger.ns,report["id"],report["at"],fingerprint(report),encode(report)))
    cache = Redis.from_url(settings.redis_url, decode_responses=True, socket_timeout=3, socket_connect_timeout=3)
    prefix = ledger.ns + ":snap:hermes:"
    verify(not cache.exists(prefix+"account_revision"), "cache namespace in use")
    redis_delivery(ledger, cache, SimpleNamespace(event_key="v22-account:initial"))
    result = {"namespace":ledger.ns, "source_sha":fingerprint(clone), "business_receipts_imported":len(evidence["receipts"]),
              "batch_receipts":[], "failures_exercised":{}, "redis_revisions":[]}

    def views():
        state = store.read()
        positions, stats = [json.loads(cache.get(prefix+k)) for k in ("cycle_positions","accuracy_stats")]
        rev = state.get("view_revision", 0)
        verify(int(cache.get(prefix+"account_revision")) == rev == positions["metadata"]["account_revision"]
               == stats["metadata"]["account_revision"], "Redis account revision")
        verify(positions["positions"] == project_cycles(state,moment(state["last_event_at"]),days), "Redis holdings")
        verify(stats["evaluation"] == project_totals(state), "Redis evaluation")
        result["redis_revisions"].append(rev)
        return fingerprint([positions["positions"],stats["evaluation"]])

    def flush():
        while True:
            status = dispatch(ledger, "redis", lambda event:redis_delivery(ledger,cache,event), retry_delay=0)
            if status == "EMPTY":
                break
            verify(status == "SENT", status)
        return views()

    def operate(batch, step, mode, payload=None, **kwargs):
        return change(ledger,cache,batch=batch,step=step,mode=mode,pack=payload,**kwargs)

    def apply(batch, step, payload):
        plan = operate(batch,step,"plan",payload)
        actual = operate(batch,step,"apply",payload,expected=fingerprint([plan["before_sha"],plan["input_sha"]]))
        verify(operate(batch,step,"apply",payload)["status"] == "ALREADY_APPLIED", "repeat altered ledger")
        result["batch_receipts"].append({k:v for k,v in actual.items() if k!="changes"})
        return actual

    def reverse(batch, step):
        actual = operate(batch,step,"reverse")
        verify(operate(batch,step,"reverse")["status"] == "ALREADY_REVERSED", "reverse repeated")
        result["batch_receipts"].append({k:v for k,v in actual.items() if k!="changes"})

    initial_views = views()
    result["failures_exercised"]["stale_approval"] = refuses(
        lambda:operate("A","config","apply",pack,expected="bad"),"digest does not match")
    verify(store.read()==clone["body"], "refused apply mutated account")
    apply("A","config",pack)
    missing = deepcopy(atr)
    missing["items"].pop("159805.SZ")
    result["failures_exercised"]["missing_ATR"] = refuses(lambda:operate("A","backfill","plan",missing),"missing reconstruction")
    apply("A","backfill",atr)
    after = store.read()
    for key in ("cash","fills","orders","closed_cycles","queue","closed","stopped","actions","audit"):
        verify(after[key] == clone["body"][key], "unexpected economic change: "+key)
    check = {}
    for code, old in clone["body"]["positions"].items():
        new = after["positions"][code]
        for k in ("peak","last_reprice","reduced","target_filled","weak_days","book","cost","cancelled_stop",
                  "breakeven_price","trailing_price"):
            verify(old[k] == new[k], "changed protected field: "+k)
        verify(new["time_exit_atr"] == old["atr"], "time-exit source changed")
        at = new["day"]+"T14:10:00+08:00"
        # An unprotected backfilled ATR would exempt this gain; the entry ATR was missing.
        old_probe, new_probe = deepcopy(old), deepcopy(new)
        for position in (old_probe,new_probe):
            position.update(breakeven_price=None,trailing_price=None)
        price = str(max(exits.decimal(old["peak"]), exits.decimal(old["cost"]) *
                        (1+exits.decimal(new["atr"])+exits.decimal(".01"))))
        quote = {"price_cny":price,"observed_at":at}
        held = old["lines"]["max_days"]
        verify(exits.on_price(old_probe,quote,held)==exits.on_price(new_probe,quote,held)=="TIME_EXIT_MAX_DAYS",
               "old maximum-day policy changed")
        without_snapshot = deepcopy(new_probe)
        del without_snapshot["time_exit_atr"]
        verify(exits.on_price(without_snapshot,quote,held)!="TIME_EXIT_MAX_DAYS", "time-exit test failed to distinguish versions")
        if code == "159530.SZ":
            verify(new["lines"]["target"] == old["lines"]["target"], "superseded target changed")
        check[code] = {"atr":new["atr"],"stop":new["stop_loss_price"],"trailing":new["trailing_price"],
                       "breakeven":new["breakeven_price"],"target_before":old["lines"]["target"],
                       "target_after":new["lines"]["target"],"fee_basis":new["fee_basis"],
                       "time_exit":"TIME_EXIT_MAX_DAYS", "lot_digest":fingerprint(new["book"]["lots"])}
    result["holdings"] = check
    # Use a disconnected endpoint to force the production dispatcher's actual socket failure.
    bad = Redis(host="127.0.0.1",port=1,socket_connect_timeout=0.3,socket_timeout=0.3)
    failed = dispatch(ledger,"redis",lambda e:redis_delivery(ledger,bad,e),retry_delay=0)
    verify(failed=="PENDING",failed)
    result["failures_exercised"]["redis_unavailable"] = failed
    result["post_migration_views_sha"] = flush()
    result["failures_exercised"]["wrong_reverse_order"] = refuses(lambda:operate("A","config","reverse"),"reverse later")
    for _ in range(2):
        subprocess.run([sys.executable,"-B","-m","tools.rehearse_v22_cutover",*sys.argv[1:],"--restart"],
                       stdout=subprocess.DEVNULL,check=True)
    result["worker_process_starts"] = 2
    reverse("A","backfill")
    reverse("A","config")
    result["failures_exercised"]["spent_batch"] = refuses(lambda:operate("A","config","apply",pack),"fresh batch")
    verify(initial_views == flush(), "rollback views differ from backup")
    verify(business_hash({"body":store.read(),"config":clone["config"]}) == business_hash(clone), "rollback business ledger")
    with ledger._connect() as conn:
        cfg, = conn.execute("SELECT config FROM v22_accounts WHERE ns=%s",(ledger.ns,)).fetchone()
        verify(json.loads(cfg)==clone["config"], "rollback changed configuration")
    apply("B","config",pack)
    apply("B","backfill",atr)
    flush()
    # A real event on the clone must survive a refused rollback.
    business = dict(kind="feed",id="rehearsal:after-cutover",at=clone["body"]["last_event_at"],
                    data_at=clone["body"]["last_event_at"],success=True,threshold=6)
    current = store.process(business)
    result["failures_exercised"]["business_after_cutover"] = refuses(lambda:operate("B","backfill","reverse"),"account advanced")
    verify(store.read()==current, "later business event was lost")
    flush()
    with ledger._connect() as conn:
        result["outbox"] = conn.execute("""SELECT state,attempts,count(*) FROM outbox
            WHERE ns=%s GROUP BY state,attempts ORDER BY 1,2""",(ledger.ns,)).fetchall()
    result.update(status="PASS",restored_view_sha=initial_views,initial_cash=clone["body"]["cash"],
                  final_ledger_sha=fingerprint(current),configuration_sha=fingerprint(pack),atr_pack_sha=fingerprint(atr))
    cache.close()
    return result


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    for arg in ("env-file","parameters","account","atr","receipts","calendar"):
        parser.add_argument("--"+arg,type=Path,required=True)
    parser.add_argument("--run",required=True)
    parser.add_argument("--restart",action="store_true")
    print(encode(rehearse(parser.parse_args())))


if __name__ == "__main__":
    main()
