"""Run the Linux file pump against an explicitly selected test ledger."""
import argparse
import json
import os
import logging
import time
from datetime import datetime
from pathlib import Path

from .protocol import digest, load, require, scope, validate
from .runner import SHANGHAI
from .server import Account
from .transport import LocalFiles, QUEUES


def intake(account,files,queue,consumer):
    for name in files.list(queue):
        raw=files.read(queue,name)
        try:
            message=load(raw)
            require(validate(queue,message,account.scope)==name,"message filename mismatch")
            applied=consumer(message,raw)
            if applied:
                files.archive(queue,name,raw)
        except (ValueError,KeyError,TypeError,AttributeError) as exc:
            reason=f"{queue}/{name}/{digest(raw)}"
            with account.conn.transaction():
                account.lock()
                account.conn.execute("insert into qmt_fault(scope,reason) values(%s,%s) on conflict do nothing",
                                     (account.key,reason))
                account.conn.execute("update qmt_account set halted=true where scope=%s",(account.key,))
            files.quarantine(queue,name)
            logging.error("QMT input quarantined scope=%s queue=%s file=%s error=%s",account.key,queue,name,type(exc).__name__)


def pump(account,files,now,*,settle=None):
    def save_heartbeat(msg,raw):
        account.heartbeat(msg,now)
        return True
    intake(account,files,"heartbeat",save_heartbeat)
    account.publish(files)
    def save_receipt(msg,raw):
        with account.conn.transaction():
            if settle:
                settle(raw)
            else:
                account.receive(raw)
            return account.conn.execute("select applied from qmt_event where scope=%s and parent=%s and rev=%s",
                           (account.key,msg["client_order_id"],msg["revision"])).fetchone()[0]
    intake(account,files,"receipts",save_receipt)
    with account.conn.transaction():
        samples=account.conn.execute("""select r.raw from qmt_recon r left join qmt_recon_result v
            on r.scope=v.scope and r.seq=v.seq where r.scope=%s and v.seq is null order by r.seq""",
            (account.key,)).fetchall()
    for (sample,) in samples:
        account.reconcile(now,sample=load(bytes(sample)))
    with account.conn.transaction():
        rows=account.conn.execute("select queue,name,raw from qmt_publish where scope=%s and confirmed",
                                  (account.key,)).fetchall()
    for queue,name,raw in rows:
        try:
            files.archive(queue,name,bytes(raw))
        except FileNotFoundError:
            pass


def main():
    import psycopg
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config",type=Path,required=True)
    parser.add_argument("--once",action="store_true")
    parser.add_argument("--release-by",help="record the operator and unlock entries after a successful reconciliation")
    args=parser.parse_args()
    cfg=json.loads(args.config.read_text("utf8"))
    key=scope(cfg)
    require(key[:2]==("test","dry_run"),"isolated test worker required")
    files=LocalFiles(Path(cfg["queue_root"]).joinpath(*key))
    with psycopg.connect(os.environ["QMT_TEST_DSN"],autocommit=True) as conn:
        observing=cfg.get("continuous_observation") is True
        if observing:
            from .observation_account import ObservationAccount
            account=ObservationAccount(conn,key,cfg["opening_cash"])
        else:
            account=Account(conn,key,cfg["opening_cash"])
        while True:
            from .integration import receive_for_strategy
            now=datetime.now(SHANGHAI)
            if observing:
                account.collect_proofs(files)
                pump(account,files,now)
            else:
                pump(account,files,now,settle=lambda raw:receive_for_strategy(account,raw))
            if args.release_by:
                require(account.reconcile(now,acknowledge=True,operator=args.release_by),"reconciliation failed")
            if args.once or args.release_by:
                break
            time.sleep(2)


if __name__=="__main__":
    main()
