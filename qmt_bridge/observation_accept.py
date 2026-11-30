"""Independent execution-host comparison and final accounting of the isolated rehearsal."""
from .observation import check_model, expected, micros
from .protocol import dump, load, require
from .service import pump


def verify(account, files, store, timestamp, settle):
    key=account.scope
    require(tuple(key[:2])==("test","dry_run") and key[2].startswith("observe-"),"scope")
    published=load(files.read("observation_meta","published.json"))
    parent=published["parent"]
    rows=account.conn.execute("select id,raw from qmt_parent where scope=%s",(account.key,)).fetchall()
    require(len(rows)==1 and rows[0][0]==parent,"single persisted parent required")
    raw=bytes(rows[0][1])
    name=parent+".json"
    try:
        proof_raw=files.read("model_receipts",name)
        arrived=(files.root/"model_receipts"/name).stat().st_ctime_ns//1000
    except FileNotFoundError:
        proof_raw=files.read("model_receipts_archive",name)
        arrived=load(files.read("observation_meta","arrived.json"))["server_received_us"]
    files.publish("observation_meta","arrived.json",dump(dict(server_received_us=arrived)))
    proof=load(proof_raw)
    require(proof["kind"]=="QMT_MODEL_OBSERVED" and proof["windows"]==expected(raw),"Windows comparison")
    check_model(raw,proof["model"],tuple(key),key[2])
    pump(account,files,timestamp,settle=settle)
    row=account.conn.execute("select terminal,amount_reserved,shares_reserved from qmt_parent where scope=%s and id=%s",
                             (account.key,parent)).fetchone()
    events=[load(bytes(x[0])) for x in account.conn.execute(
        "select raw from qmt_event where scope=%s and parent=%s and applied order by rev",(account.key,parent))]
    require(row==(2,0,0) and [e["status"] for e in events]==["ACKED","REJECTED"] and
            events[-1]["reason_code"]=="OBSERVE_ONLY","terminal settlement")
    require(all(not e["children"] and not e["fills"] and e["filled_shares"]==0 for e in events),"execution observed")
    state=store.read()
    count=account.conn.execute("select count(*) from qmt_fill where scope=%s",(account.key,)).fetchone()[0]
    cash,opening=account.conn.execute("select cash,opening_cash from qmt_account where scope=%s",(account.key,)).fetchone()
    require(not count and cash==opening and not state["fills"] and not state["positions"],"account changed")
    require(files.read("pending_archive",name)==raw,"archived intent mismatch")
    if name in files.list("model_receipts"):
        files.archive("model_receipts",name,proof_raw)
    require(files.read("model_receipts_archive",name)==proof_raw,"proof archive")
    return dict(intent=expected(raw),proof=proof,report=published["report"],committed_us=published["committed_us"],
                published_us=published["published_us"],server_received_us=arrived,verified_us=micros(),
                terminal_reason=events[-1]["reason_code"],reserved_cash=str(row[1]),reserved_shares=row[2],
                child_orders=0,fills=count,cash=str(cash),source_order_id=load(raw)["source_order_id"])
