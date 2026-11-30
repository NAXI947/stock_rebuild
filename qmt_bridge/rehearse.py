"""Separate historical replay processes for the Windows-SFTP-PostgreSQL acceptance run."""
import argparse
import json
import os
import sqlite3
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

from .protocol import clock, dump, load, require, scope, validate
from .transport import LocalFiles, SftpFiles

ROOT=Path(__file__).resolve().parents[1]
DAY="2026-11-25"
AT="2026-11-25T14:06:42.397602+08:00"


def fixture():
    return json.loads((ROOT/"tests/fixtures/qmt_report_quote_20261125.json").read_text("utf8"))


def desktop(config):
    from .runner import run
    sample=fixture()["quote"]
    # The fill-time order book is frozen. Session boundaries are derived for this fixture only.
    quote=dict(ask=sample["ask1_cny"],bid=sample["bid1_cny"],tradeable=sample["tradeable"],
               ask_depth_cny=sample["ask1_depth_cny"],at=sample["book_observed_at"],tick_size="0.001",
               lower="0.992",upper="1.212")
    cfg=dict(config,allowed_etfs=[sample["code"]],trading_days=[DAY],max_single_buy_cny="15000",
             max_daily_buy_cny="50000",max_daily_buy_count=6,max_quote_age_s=10,minimum_fee="5.00",
             fee_rate="0.0001",force_exit_reasons=["STOP_LOSS_HIT"],reconciliation_window="RECOVERY")
    Path(cfg["quote_file"]).write_text(json.dumps({sample["code"]:quote}),encoding="utf8")
    run(cfg,once=True,as_of=clock(AT))


def redeliver(config):
    """Resend the durable original receipts for matching reissued commands; never call the venue."""
    from contextlib import closing
    from .runner import owner
    key=scope(config)
    require(key[:2]==("test","dry_run"),"dry-run recovery only")
    uri=Path(config["ledger"]).resolve().as_uri()+"?mode=ro"
    with owner(config["ledger"]), closing(sqlite3.connect(uri,uri=True)) as db, closing(SftpFiles(**config["sftp"])) as files:
        require(db.execute("select scope from identity").fetchone()==(dump(key),),"wrong recovery ledger")
        count=0
        for name in files.list("pending"):
            raw=files.read("pending",name)
            msg=load(raw)
            require(validate("pending",msg,key)==name,"recovery command filename")
            parent=msg["client_order_id"]
            require(db.execute("select raw from parents where id=?",(parent,)).fetchone()==(raw,),
                    "reissued authorization differs from durable original")
            for (receipt,) in db.execute("select raw from events where parent=? order by rev",(parent,)):
                files.publish("receipts",validate("receipts",load(receipt),key),receipt)
                count+=1
        print(json.dumps(dict(phase="redeliver",account_alias=key[2],original_receipts=count)))


def linux(phase,alias,root):
    import psycopg
    from psycopg.types.json import set_json_loads
    from modules.strategy_hermes.stage2.postgres import PostgresLedger
    from modules.strategy_hermes.stage2.settings import Settings
    from modules.strategy_hermes.stage2.v22_worker import FrozenWorker
    from .integration import receive_for_strategy
    from .server import Account
    from .service import pump

    key=("test","dry_run",alias)
    ns="stock-v4:test:qmt:"+alias
    files=LocalFiles(root)
    sample=fixture()
    timestamp=clock(AT)
    if phase == "verify-expired":
        timestamp += timedelta(seconds=30)
    dsn=os.environ["QMT_TEST_DSN"]
    with psycopg.connect(dsn,autocommit=True) as conn, TemporaryDirectory() as settings_dir:
        require(conn.execute("select current_database()").fetchone()[0].startswith("qmt_bridge_"),
                "dedicated qmt_bridge_ rehearsal database required")
        conn.execute("create schema if not exists stock_v4_stage2")
        conn.execute("set search_path to stock_v4_stage2, pg_catalog")
        set_json_loads(lambda raw:raw.decode("utf8"),context=conn)
        cfg=Path(settings_dir)/"scope.json"
        cfg.write_text(json.dumps(dict(environment=key[0],bridge_mode=key[1],account_alias=key[2])),encoding="utf8")
        os.environ.update(HERMES_EXECUTION_BACKEND="qmt_sftp",HERMES_QMT_CONFIG=str(cfg))
        settings=Settings("test",dsn,"","stock-v4:test:",ns,"hermes_signal_cycle_v2_2","DUAL")
        worker=FrozenWorker(PostgresLedger(settings,"FROZEN"),dict(namespace=ns,calendar=[DAY,"2026-11-26"],
                           sessions={},capital="50000.00",failure_threshold=6))
        store=worker.store
        account=Account(conn,key)
        settle=lambda raw: receive_for_strategy(account,raw)
        if phase=="verify-observed":
            from .observation_accept import verify
            print(json.dumps(verify(account,files,store,timestamp,settle)))
            return
        pump(account,files,timestamp,settle=settle)
        if phase in {"dispatch","dispatch-observed","replay"}:
            if phase=="replay":
                before=store.read()
            else:
                require(not store.read()["orders"],"use replay for an existing account")
            require(account.reconcile(timestamp,acknowledge=phase in {"dispatch","dispatch-observed"},operator="fixture-initialization"),
                    "opening reconciliation failed")
            store.process(sample["report"])
            q=sample["quote"]
            if phase=="dispatch-observed":
                from .observation import micros
                require(alias.startswith("observe-"),"observation namespace")
                anchor=dict(environment=key[0],bridge_mode=key[1],account_alias=alias,session=alias,
                            business_at=AT,wall_us=micros())
                files.publish("observation_meta","clock.json",dump(anchor))
            state=store.process(dict(kind="quote",id="quote:"+q["code"]+":"+AT,at=AT,data_at=q["observed_at"],
                                     etf=q["code"],quote=q))
            if phase=="dispatch-observed":
                committed=micros()
            parents=[o["bridge_parent"] for o in state["orders"] if o.get("bridge_parent")]
            require(len(parents)==1,"unexpected parent count")
            if phase=="replay":
                require(before==state,"strategy replay changed account")
            else:
                require(not state["fills"] and not state["positions"],"dispatch boundary failed")
            account.publish(files)
            if phase=="dispatch-observed":
                files.publish("observation_meta","published.json",dump(dict(committed_us=committed,
                              published_us=micros(),parent=parents[0],report=sample["report"]["id"])))
            print(json.dumps(dict(phase=phase,report=sample["report"]["id"],parents=parents)))
        elif phase in {"verify-expired","verify-stopped"}:
            state = store.read()
            rows = conn.execute("""select e.raw,p.amount_reserved,p.shares_reserved from qmt_parent p
                join qmt_event e on (e.scope,e.parent,e.rev)=(p.scope,p.id,p.terminal)
                where p.scope=%s and e.applied""",(account.key,)).fetchall()
            require(len(rows)==1,"expected one final parent")
            event = load(bytes(rows[0][0]))
            cash, opening, snapshot = conn.execute(
                "select cash,opening_cash,snapshot from qmt_account where scope=%s",(account.key,)).fetchone()
            expected = ("REJECTED","LINK_STOPPED") if phase=="verify-stopped" else ("EXPIRED","STALE_AUTHORIZATION")
            require((event["status"],event["reason_code"])==expected and event["filled_shares"]==0 and not event["children"],
                    "unexpected terminal parent or submission")
            require(rows[0][1:]==(0,0) and cash==opening and not state["fills"] and not state["positions"],
                    "expiry changed strategy cash, position or reservation")
            health = load(bytes(snapshot))
            if phase=="verify-stopped":
                require(health.get("request_link_state")=="STOPPED","operator stop heartbeat missing")
            else:
                require(not health["qmt_connected"],"model is unexpectedly ready")
            archives=files.list("receipts_archive")
            require(len(archives)==2 and not files.list("pending") and not files.list("receipts"),"incomplete archive")
            print(json.dumps(dict(phase=phase,parent=event["client_order_id"],status=event["status"],cash=str(cash),
                strategy_fills=len(state["fills"]),children=len(event["children"]),reserved=str(rows[0][1]),
                account_alias=alias,model_ready=health["qmt_connected"],reason=event["reason_code"],
                link_state=health.get("request_link_state"),receipt_archives=archives)))
        else:
            state=store.read()
            pos=state["positions"][sample["quote"]["code"]]
            cash,=conn.execute("select cash from qmt_account where scope=%s",(account.key,)).fetchone()
            shares,version=conn.execute("select shares,version from qmt_position where scope=%s and symbol=%s",
                                         (account.key,sample["quote"]["code"])).fetchone()
            require(shares==9000 and version==1 and cash==40104 and len(state["fills"])==1,"settlement mismatch")
            require(sum(lot["remaining"] for lot in pos["book"]["lots"])==shares and state["cash"]=="40104.00",
                    "strategy projection mismatch")
            require(account.reconcile(timestamp),"closing reconciliation failed")
            print(json.dumps(dict(phase=phase,report=sample["report"]["id"],symbol=sample["quote"]["code"],
                                  filled_shares=shares,cash=str(cash),version=version,reconciled=True,
                                  strategy_fill_count=len(state["fills"]),receipt_archive=files.list("receipts_archive"))))


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("phase",choices=["desktop","dispatch","dispatch-observed","verify-observed","verify","verify-expired","verify-stopped","replay","redeliver"])
    p.add_argument("--config",type=Path)
    p.add_argument("--alias")
    p.add_argument("--root",type=Path)
    args=p.parse_args()
    if args.phase in {"desktop","redeliver"}:
        config=json.loads(args.config.read_text("utf8"))
        (desktop if args.phase=="desktop" else redeliver)(config)
    else:
        linux(args.phase,args.alias,args.root)


if __name__=="__main__":
    main()
