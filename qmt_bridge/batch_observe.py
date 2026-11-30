"""Continuous, receipt-only end-to-end rehearsal against an explicitly isolated ledger."""
import argparse
import json
import os
import time
from datetime import timedelta
from decimal import Decimal
from pathlib import Path

from .observation import expected, micros
from .observation_account import ObservationAccount
from .protocol import clock, dump, load, require, token
from .rehearse import fixture, ROOT
from .service import pump
from .strategy import Dispatch, identifier
from .transport import LocalFiles


def plan(alias, pairs):
    require(1<=pairs<=50,"pair count out of range")
    rows=[]
    for wave in range(1,pairs+1):
        for side,symbol,version in (("BUY","159805.SZ",0),("SELL","159253.SZ",1)):
            qty=100*(1+(wave-1)%6) if side=="BUY" else 600 if wave%2==0 else 1200
            source=f"{alias}-{wave:02d}-{side}"
            rows.append(dict(wave=wave,side=side,symbol=symbol,shares=qty,source=source,
                             parent=identifier("test/dry_run/"+alias,source,"2026-11-25",version)))
    return rows


def seed(a,pos,day):
    with a.conn.transaction():
        a.lock()
        a.conn.execute("""insert into qmt_position(scope,symbol,cycle,version,shares,basis,bought_on)
            values(%s,%s,%s,%s,%s,%s,%s) on conflict do nothing""",
            (a.key,pos["symbol"],pos["cycle"],pos["version"],pos["total"],Decimal(pos["mark"])*pos["total"],day-timedelta(days=1)))


def issue(a,files,meta,entries,quotes):
    now=business(meta)
    stamp=now.isoformat()
    sender=Dispatch(a)
    with a.conn.transaction():
        a.lock()
        for entry in entries:
            pid=entry["parent"]
            if a.conn.execute("select 1 from qmt_parent where scope=%s and id=%s",(a.key,pid)).fetchone():
                continue
            side=entry["side"]
            qty=entry["shares"]
            sym=entry["symbol"]
            quote=quotes[side]
            require(quote["code"]==sym,"quote mapping")
            item=dict(etf=sym,id=entry["source"],at=stamp,remaining=qty,state="PENDING")
            if side=="BUY":
                item.update(action="BUY",reason="REPORT_ENTRY",budget=str(Decimal(quote["ask1_cny"])*qty+5),
                            candidate=dict(reference_price=quote["ask1_cny"]))
            else:
                item.update(action="REDUCE" if qty==600 else "EXIT",
                            reason="TARGET_PROFIT_REDUCE" if qty==600 else "STOP_LOSS_HIT")
            msg=sender({},dict(at=stamp),item,quote,qty,None)
            require(msg and msg["client_order_id"]==pid and msg["target_shares"]==qty,
                    "dispatch failed: "+str(item.get("last_block")))
    committed=micros()
    a.publish(files)
    for entry in entries:
        pid=entry["parent"]
        name=pid+".json"
        if name in files.list("observation_meta"):
            continue
        published=(files.root/"pending"/name).stat().st_mtime_ns//1000
        files.publish("observation_meta",name,dump(dict(committed_us=committed,published_us=published)))


def business(meta):
    return clock(meta["business_start"])+timedelta(microseconds=micros()-meta["server_start_us"])


def run(a,files,pairs):
    meta=load(files.read("observation_meta","setup.json"))
    require(meta["account_alias"]==a.scope[2] and meta["bridge_mode"]=="dry_run","setup scope")
    seed(a,meta["opening_position"],clock(meta["business_start"]).date())
    entries=plan(a.scope[2],pairs)
    files.publish("observation_meta","plan.json",dump({"entries":entries}))
    files.publish("observation_meta","clock.json",dump(dict(environment="test",bridge_mode="dry_run",
                  account_alias=a.scope[2],session=a.scope[2],business_at=meta["business_start"],wall_us=meta["server_start_us"])))
    buy=load((ROOT/"tests/fixtures/qmt_report_order_20261127.json").read_bytes())
    quotes={"BUY":buy["quote"],"SELL":fixture()["quote"]}
    for wave in range(1,pairs+2):
        until=time.monotonic()+75
        while time.monotonic()<until:
            a.collect_proofs(files)
            now=business(meta)
            pump(a,files,now)
            cash,raw,halted,seq=a.lock()
            hb=load(bytes(raw)) if raw else {}
            prior={e["parent"] for e in entries if e["wave"]<wave}
            if hb.get("request_link_state")=="ACTIVE" and a.healthy(hb,now) and "reconciliation" in hb:
                watermarks=hb["reconciliation"]["receipt_watermarks"]
                if prior.issubset(watermarks):
                    result=a.conn.execute("select passed from qmt_recon_result where scope=%s and seq=%s",(a.key,seq)).fetchone()
                    if result==(True,):
                        if halted:
                            require(wave==1 and not prior and not a.conn.execute(
                                "select 1 from qmt_recon_result where scope=%s and not passed",(a.key,)).fetchone()
                                and a.reconcile(now,acknowledge=True,sample=hb,operator="isolated-batch-opening"),
                                "account halt requires review")
                        break
            time.sleep(.24)
        else:
            raise TimeoutError(f"wave {wave}: fresh snapshot with prior receipts required")
        if wave<=pairs:
            issue(a,files,meta,[e for e in entries if e["wave"]==wave],quotes)
            print("wave",wave,"of",pairs,flush=True)
    verify(a,files,entries)


def verify(a,files,entries):
    planned={e["parent"]:e for e in entries}
    rows=a.conn.execute("""select p.id,p.raw,p.terminal,p.amount_reserved,p.shares_reserved,
        v.raw,v.arrived_us,v.saved_us from qmt_parent p left join qmt_observe_proof v
        on v.scope=p.scope and v.parent=p.id where p.scope=%s""",(a.key,)).fetchall()
    require({r[0] for r in rows}==set(planned),"plan/parent mismatch")
    results=[]
    for pid,raw,terminal,amount,shares,pr,arrived,saved in rows:
        require(terminal==2 and amount==shares==0 and pr is not None,"missing terminal/proof")
        proof=load(bytes(pr)); original=bytes(raw); intent=expected(original); name=pid+".json"
        require(files.read("pending_archive",name)==original and files.read("model_receipts_archive",name)==bytes(pr),"archive bytes")
        e=planned[pid]
        require(proof["windows"]==intent and intent["side"]==e["side"] and intent["symbol"]==e["symbol"]
            and intent["volume"]==e["shares"] and proof["panel"]["decision"]=="WOULD_ALLOW","field or panel mismatch")
        events=[load(bytes(x[0])) for x in a.conn.execute(
            "select raw from qmt_event where scope=%s and parent=%s and applied order by rev",(a.key,pid))]
        require([x["status"] for x in events]==["ACKED","REJECTED"] and events[-1]["reason_code"]=="OBSERVE_ONLY" and
                all(not x["children"] and not x["fills"] and not x["filled_shares"] for x in events),"economic activity")
        results.append(dict(plan=e,intent=intent,proof=proof,arrived_server_us=arrived,saved_server_us=saved,
                            **load(files.read("observation_meta",name))))
    cash,raw,halted,seq=a.lock()
    hb=load(bytes(raw))
    checks=a.conn.execute("select seq,passed,differences from qmt_recon_result where scope=%s order by seq",(a.key,)).fetchall()
    pending=a.conn.execute("select count(*) from qmt_recon where scope=%s",(a.key,)).fetchone()[0]-len(checks)
    count=a.conn.execute("select count(*) from qmt_fill where scope=%s",(a.key,)).fetchone()[0]
    faults=a.conn.execute("select count(*) from qmt_fault where scope=%s",(a.key,)).fetchone()[0]
    require(count==faults==pending==0 and cash==Decimal("50000.00") and not halted and checks and all(row[1] for row in checks),"closing audit")
    require(hb["reconciliation"]["receipt_watermarks"]==dict.fromkeys(planned,2),"closing watermarks")
    for queue in ("pending","receipts","model_receipts","quarantine"):
        require(not files.list(queue),"nonempty "+queue)
    output=dict(alias=a.scope[2],verified_us=micros(),rows=sorted(results,key=lambda x:(x["plan"]["wave"],x["intent"]["side"])),
                audit=dict(cash=str(cash),positions=hb["positions"],fills=count,faults=faults,pending_windows=pending,
                           checked=checks,latest=seq))
    files.publish("observation_meta","verified.json",dump(output))
    print("verified",len(rows),"windows",len(checks),flush=True)


def main():
    import psycopg
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root",type=Path,required=True)
    parser.add_argument("--alias",required=True)
    parser.add_argument("--pairs",type=int,default=20)
    args=parser.parse_args()
    alias=token(args.alias)
    require(alias.startswith("observe-") and "-batch-" in alias,"dedicated batch alias required")
    with psycopg.connect(os.environ["QMT_TEST_DSN"],autocommit=True) as conn:
        require(conn.execute("select current_database()").fetchone()==("qmt_bridge_observe",),"isolated db required")
        a=ObservationAccount(conn,("test","dry_run",alias),"50000.00")
        require(conn.execute("select pg_try_advisory_lock(hashtext(%s))",(a.key,)).fetchone()==(True,),"batch already running")
        files=LocalFiles(args.root)
        if "verified.json" in files.list("observation_meta"):
            require(load(files.read("observation_meta","plan.json"))["entries"]==plan(alias,args.pairs),"plan changed")
            print("already verified")
            return
        run(a,files,args.pairs)


if __name__=="__main__":
    main()
