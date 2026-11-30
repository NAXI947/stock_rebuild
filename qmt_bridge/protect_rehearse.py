"""Issue and verify one isolated protective exit, using real panel heartbeats."""
import argparse
from datetime import timedelta
from decimal import Decimal
import json
import os
from pathlib import Path

from .observation import expected,check_model,micros
from .protocol import clock,dump,load,require,token
from .rehearse import fixture
from .server import Account
from .service import intake,pump
from .strategy import Dispatch
from .transport import LocalFiles

def dispatch(a,files,reason):
    from modules.strategy_hermes.account_v22 import request_sale
    allowed={"STOP_LOSS_HIT","TRAILING_TAKE_PROFIT"}
    require(reason in allowed,"protective fixture reason")
    setup=load(files.read("observation_meta","setup.json"))
    now=clock(setup["business_start"])+timedelta(microseconds=micros()-setup["server_start_us"])
    intake(a,files,"heartbeat",lambda m,r: a.heartbeat(m,now) or True)
    snap=a.conn.execute("select snapshot from qmt_account where scope=%s",(a.key,)).fetchone()[0]
    hb=load(bytes(snap))
    require(hb["request_link_state"]=="EXIT_ONLY" and hb["state_source"]=="OPERATOR" and a.healthy(hb,now),
            "fresh EXIT_ONLY operator heartbeat required")
    pos=setup["opening_position"]
    code=pos["symbol"]
    require(hb["positions"]==[dict(symbol=code,total_shares=pos["total"],sellable_shares=pos["sellable"],
            market_value=str(Decimal(pos["mark"])*pos["total"]))] and hb["position_versions"]=={code:pos["version"]},
            "Windows opening position mismatch")
    with a.conn.transaction():
        a.lock()
        a.conn.execute("""insert into qmt_position(scope,symbol,cycle,version,shares,basis,bought_on)
                          values(%s,%s,%s,%s,%s,%s,%s) on conflict do nothing""",
                       (a.key,code,pos["cycle"],pos["version"],pos["total"],Decimal(pos["mark"])*pos["total"],
                        now.date()-timedelta(days=1)))
        exist=a.conn.execute("select cycle,version,shares from qmt_position where scope=%s and symbol=%s",
                             (a.key,code)).fetchone()
        require(exist==(pos["cycle"],pos["version"],pos["total"]),"server opening position mismatch")
    require(a.reconcile(now,acknowledge=True,sample=hb,operator="isolated-opening"),"isolated reconciliation failed")
    state=dict(positions={code:{"book":{"lots":[{"remaining":pos["total"]}]}}},orders=[],audit=[])
    event=dict(kind="quote",id="protect-"+a.scope[2],at=now.isoformat(),data_at=now.isoformat())
    quote=fixture()["quote"]
    require(quote["code"]==code and quote["bid1_cny"]==pos["mark"],"archived quote mismatch")
    buy=dict(action="BUY",etf="159805.SZ",id="entry-"+a.scope[2],candidate={"reference_price":"1.039"},
             reason="ENTRY_SIGNAL",at=now.isoformat(),budget="1000",state="PENDING")
    send=Dispatch(a)
    send(state,event,buy,dict(ask1_cny="1.04"),100,None)
    require(buy.get("last_block")=="LOCAL_PAUSED_NEW_BUY" and not buy.get("bridge_parent"),"buy leaked")
    require(not a.conn.execute("select 1 from qmt_parent where scope=%s and source=%s",(a.key,buy["id"])).fetchone(),
            "unexpected buy parent")
    request_sale(state,event,code,reason,Decimal(quote["bid1_cny"]))
    item=state["orders"][0]
    msg=send(state,event,item,quote,item["remaining"],None)
    require(msg and msg["urgency"]=="FORCE_EXIT" and msg["target_shares"]==pos["sellable"],"sell not admitted")
    files.publish("observation_meta","clock.json",dump(dict(environment="test",bridge_mode="dry_run",
                  account_alias=a.scope[2],session=a.scope[2],business_at=now.isoformat(),wall_us=micros())))
    a.publish(files)
    published_us=(files.root/"pending"/(msg["client_order_id"]+".json")).stat().st_mtime_ns//1000
    require(len(files.list("pending"))==1,"multiple published parents")
    print(json.dumps(dict(intent=expected(dump(msg)),reason=reason,published_us=published_us,rejected_buy=buy["id"],buy_reason=buy["last_block"],
                          heartbeat=hb["sequence"],mode=hb["request_link_state"],position=pos,
                          quote_source_at=quote["book_observed_at"])))

def verify(a,files,decision):
    rows=a.conn.execute("select id,raw from qmt_parent where scope=%s",(a.key,)).fetchall()
    require(len(rows)==1,"only one sell expected")
    parent,raw=rows[0][0],bytes(rows[0][1])
    name=parent+".json"
    try:
        proof_raw=files.read("model_receipts",name)
    except FileNotFoundError:
        proof_raw=files.read("model_receipts_archive",name)
    proof=load(proof_raw)
    require(proof["windows"]==expected(raw),"Windows comparison")
    check_model(raw,proof["model"],a.scope,a.scope[2])
    require(proof["model"]["op_type"]==24 and proof["panel"]["claim_mode"]=="EXIT_ONLY" and
            proof["panel"]["claim"]=="ALLOW_READ" and proof["panel"]["decision"]==decision and
            proof["panel"]["final_mode"]==("STOPPED" if decision=="LINK_STOPPED" else "EXIT_ONLY"),"gate mismatch")
    meta=load(files.read("observation_meta","setup.json"))
    now=clock(meta["business_start"])+timedelta(microseconds=micros()-meta["server_start_us"])
    pump(a,files,now)
    events=[load(bytes(r[0])) for r in a.conn.execute("select raw from qmt_event where scope=%s and applied order by rev",(a.key,))]
    final=("OBSERVE_ONLY" if decision=="WOULD_ALLOW" else decision)
    require([e["status"] for e in events]==["ACKED","REJECTED"] and events[-1]["reason_code"]==final and
            all(not e["children"] and not e["fills"] and e["filled_shares"]==0 for e in events),"unexpected submission")
    pos=load(files.read("observation_meta","setup.json"))["opening_position"]
    end=a.conn.execute("select terminal,shares_reserved,amount_reserved from qmt_parent where scope=%s",(a.key,)).fetchone()
    shares,version=a.conn.execute("select shares,version from qmt_position where scope=%s and symbol=%s",
                                  (a.key,pos["symbol"])).fetchone()
    fills=a.conn.execute("select count(*) from qmt_fill where scope=%s",(a.key,)).fetchone()[0]
    require(end==(2,0,0) and shares==pos["total"] and version==pos["version"] and fills==0,"settlement mismatch")
    require(files.read("pending_archive",name)==raw,"archived intent mismatch")
    if name in files.list("model_receipts"):
        files.archive("model_receipts",name,proof_raw)
    print(json.dumps(dict(intent=expected(raw),model=proof["model"],windows=proof["windows"],panel=proof["panel"],
                          read_us=proof["first_read_us"],post_us=proof["posted_us"],terminal_reason=final,
                          reason=load(raw)["reason_code"],ending_shares=shares,shares_reserved=end[1],
                          child_orders=0,fills=fills,archive=name)))

def verify_closing(a,files):
    """Check the fresh, stopped desktop snapshot without releasing the account halt."""
    meta=load(files.read("observation_meta","setup.json"))
    now=clock(meta["business_start"])+timedelta(microseconds=micros()-meta["server_start_us"])
    intake(a,files,"heartbeat",lambda m,r: a.heartbeat(m,now) or True)
    row=a.conn.execute("select snapshot from qmt_account where scope=%s",(a.key,)).fetchone()
    hb=load(bytes(row[0]))
    parents=a.conn.execute("select id,terminal from qmt_parent where scope=%s",(a.key,)).fetchall()
    require(len(parents)==1 and parents[0][1]==2,"expected one terminal parent")
    require(hb["request_link_state"]=="STOPPED" and not hb["external_stop_active"] and
            hb["reconciliation"]["receipt_watermarks"]==dict(parents),"closing snapshot watermark")
    require(a.reconcile(now,sample=hb),"fresh closing reconciliation failed")
    result=a.conn.execute("select passed,differences from qmt_recon_result where scope=%s and seq=%s",
                          (a.key,hb["sequence"])).fetchone()
    require(result==(True,[]),"closing reconciliation differences")
    print(json.dumps(dict(sequence=hb["sequence"],reported_at=hb["reported_at"],mode=hb["request_link_state"],
                          watermarks=dict(parents),cash=hb["cash_available"],positions=hb["positions"],
                          differences=[],passed=True,model_online=hb["qmt_connected"])))

def main():
    import psycopg
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("phase",choices=("dispatch","verify","closing"))
    p.add_argument("--alias",required=True)
    p.add_argument("--root",required=True,type=Path)
    p.add_argument("--expect")
    args=p.parse_args()
    alias=token(args.alias)
    require(alias.startswith("observe-"),"isolated alias")
    with psycopg.connect(os.environ["QMT_TEST_DSN"],autocommit=True) as conn:
        require(conn.execute("select current_database()").fetchone()==("qmt_bridge_observe",),"isolated database")
        a=Account(conn,("test","dry_run",alias),"50000.00")
        files=LocalFiles(args.root)
        if args.phase=="dispatch":
            dispatch(a,files,args.expect)
        elif args.phase=="verify":
            verify(a,files,args.expect)
        else:
            verify_closing(a,files)

if __name__=="__main__":
    main()
