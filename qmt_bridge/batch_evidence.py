"""Join execution, receiver and QMT evidence and compute nearest-rank latency percentiles."""
import argparse
from collections import Counter
import json
import math
from pathlib import Path
import sqlite3

from .observation import expected
from .protocol import require


def read_json(path):
    return json.loads(path.read_bytes())


def stats(rows):
    out={}
    for name in rows[0]["ms"]:
        vals=sorted(x["ms"][name] for x in rows)
        out[name]={key:vals[math.ceil(len(vals)*q)-1] for key,q in (("p50",.50),("p95",.95),("max",1))}
    return out


def join(server,closing,session,log):
    config=read_json(session/"config.json")
    alias=config["account_alias"]
    require(alias==server["alias"] and config["environment"]=="test" and config["bridge_mode"]=="dry_run","scope mismatch")
    lines=log.read_bytes().splitlines()
    marker=("HOBS_READY "+alias).encode()
    starts=[i for i,ln in enumerate(lines) if marker in ln]
    require(len(starts)==1,"expected one QMT session")
    reads={}
    gates=Counter()
    stored=Counter()
    errors=[]
    for ln in lines[starts[0]+1:]:
        if b"HOBS_READY " in ln or b"HOBS_DISABLED" in ln:
            break
        if b"HOBS_READ " in ln:
            m=json.loads(ln.split(b"HOBS_READ ",1)[1])
            require(m["account_alias"]==alias,"foreign model read")
            reads.setdefault(m["client_order_id"],[]).append(m)
        if b"HOBS_GATE " in ln:
            decision,pid=ln.split(b"HOBS_GATE ",1)[1].decode("ascii").strip().split()
            gates[pid,decision]+=1
        if b"HOBS_STORED " in ln:
            stored[ln.split(b"HOBS_STORED ",1)[1].decode("ascii").strip()]+=1
        if b"HOBS_ERROR" in ln or b"HOBS_POST_STATUS" in ln:
            errors.append(ln.split(b"HOBS_",1)[-1].decode("ascii",errors="replace"))
    windows_start=config["windows_start_us"]
    pre=read_json(session/"clock-pre.json")
    cal=[(windows_start,min(pre,key=lambda x:x["rtt"]))]
    for name in ("mid","post"):
        sample=read_json(session/("clock-"+name+".json"))
        cal.append((sample["windows_us"],sample["best"]))
    def offset(win):
        for (t0,a),(t1,b) in zip(cal,cal[1:]):
            if win<=t1:
                fraction=max(0,(win-t0)/(t1-t0))
                return round(a["offset"]+fraction*(b["offset"]-a["offset"]))
        return cal[-1][1]["offset"]
    rows=server["rows"]
    ids={x["plan"]["parent"] for x in rows}
    require(len(rows)==len(ids)==len(reads) and ids==set(reads)==set(stored),"execution/QMT id set mismatch")
    ledger=Path(config["ledger"]).resolve()
    with sqlite3.connect(ledger.as_uri()+"?mode=ro",uri=True) as db:
        all_rows={p:(raw,body,rx,get,post,uploaded,deadline,blocked) for p,raw,body,rx,get,post,uploaded,deadline,blocked in
                  db.execute("select id,raw,receipt,received,first_read,posted,uploaded,deadline,blocked from inbox")}
        deliveries=dict(db.execute("select id,gets from delivery_count"))
        require(ids==set(all_rows)==set(deliveries) and all(n==1 for n in deliveries.values()),"Windows delivery count mismatch")
        require(db.execute("select count(*) from faults").fetchone()==(0,),"Windows faults")
    require(gates==Counter({(pid,"WOULD_ALLOW"):1 for pid in ids}),"unexpected gate")
    samples=[]
    for record in rows:
        p=record["plan"]["parent"]
        intent=record["intent"]
        raw,body,rx,get,post,uploaded,deadline,blocked=all_rows[p]
        proof=record["proof"]
        require(not blocked and get<=post<=uploaded and reads[p]==[json.loads(body)]==[proof["model"]],"QMT receipts")
        require(stored[p]==1 and proof["windows"]==intent==expected(raw),"bytes/fields mismatch")
        model=reads[p][0]
        require(all(model[k]==v for k,v in intent.items()) and rx==proof["received_us"] and
                get==proof["first_read_us"] and post==proof["posted_us"],"three-way fields or times")
        parsed=model["read_us"]
        final=proof["panel"]["final_us"]
        require(parsed<deadline and final<deadline,"deadline exceeded")
        pub=record["published_us"]; arrived=record["arrived_server_us"]; terminal=closing["terminal_archive_us"][p]
        ms=lambda us:round(us/1000,3)
        latency=dict(commit_observed_to_file_mtime=ms(pub-record["committed_us"]),publish_to_windows=ms(rx+offset(rx)-pub),
                     windows_to_get=ms(get-rx),get_to_qmt_parse=ms(parsed-get),qmt_parse_to_post=ms(post-parsed),
                     post_to_gate=ms(final-post),gate_to_windows_upload_ack=ms(uploaded-final),gate_to_sftp_receipt=ms(arrived-final-offset(final)),
                     receipt_to_server_proof_write=ms(record["saved_server_us"]-arrived),
                     publish_to_qmt=ms(parsed+offset(parsed)-pub),publish_to_receipt=ms(arrived-pub),
                     publish_to_terminal_archive=ms(terminal-pub))
        samples.append(dict(wave=record["plan"]["wave"],side=intent["side"],server_intent=intent,
            windows_intent=expected(raw),qmt_read=model,decision=proof["panel"]["decision"],
            counts=dict(http_get=deliveries[p],qmt_read=len(reads[p]),qmt_stored=stored[p]),visible_after_seq=proof["visible_after_seq"],
            times_us=dict(commit_observed_server=record["committed_us"],file_mtime_server=pub,windows_rx=rx,http_get=get,
                          qmt_parse=parsed,windows_post=post,windows_gate=final,windows_upload_ack=uploaded,deadline_windows=deadline,
                          model_receipt_arrived_server=arrived,proof_write_server=record["saved_server_us"],terminal_archive_server=terminal),
            ms=latency))
    groups={"all":samples,"BUY":[x for x in samples if x["side"]=="BUY"],"SELL":[x for x in samples if x["side"]=="SELL"]}
    require(not errors,"QMT session errors")
    return dict(scope=alias,clock_samples=cal,percentile_method="nearest rank",client_log=log.name,
            counts={k:len(v) for k,v in groups.items()},latency_ms={k:stats(v) for k,v in groups.items()},
            server_audit=server["audit"],closing={k:v for k,v in closing.items() if k!="terminal_archive_us"},
            qmt_errors=errors,orders=samples)


def main():
    p=argparse.ArgumentParser(description=__doc__)
    for name in ("server","closing","session","log","out"):
        p.add_argument("--"+name,type=Path,required=True)
    args=p.parse_args()
    result=join(read_json(args.server),read_json(args.closing),args.session,args.log)
    args.out.write_text(json.dumps(result,ensure_ascii=False,indent=2)+"\n",encoding="utf8")
    print(json.dumps(result["latency_ms"]))


if __name__=="__main__":
    main()
