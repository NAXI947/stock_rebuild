"""Separate historical replay processes for the Windows-SFTP-PostgreSQL acceptance run."""
import argparse
from contextlib import contextmanager
import json
import os
from pathlib import Path
from types import SimpleNamespace

from .protocol import clock, require
from .transport import LocalFiles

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


def linux(phase,alias,root):
    import psycopg
    from psycopg.types.json import set_json_loads
    from .integration import StrategyAccount,receive_for_strategy
    from .server import Account
    from .service import pump

    key=("test","dry_run",alias)
    ns="stock-v4:test:qmt:"+alias
    files=LocalFiles(root)
    sample=fixture()
    timestamp=clock(AT)
    with psycopg.connect(os.environ["QMT_TEST_DSN"],autocommit=True) as conn:
        set_json_loads(lambda raw:raw.decode("utf8"),context=conn)
        @contextmanager
        def connect():
            yield conn
        ledger=SimpleNamespace(ns=ns,origin="LIVE",settings=SimpleNamespace(evaluation_rule="hermes_signal_cycle_v2_2"),
                               _connect=connect)
        class ArchivedAdmission(StrategyAccount):
            def _annotate_admission(self,conn,state,event):
                # The report was projected using the frozen native context. Do not read current product metadata.
                return event
        store=ArchivedAdmission(ledger,config=dict(environment=key[0],bridge_mode=key[1],account_alias=key[2]))
        store.initialize("50000.00",[DAY,"2026-11-26"])
        account=Account(conn,key)
        settle=lambda raw: receive_for_strategy(account,raw)
        pump(account,files,timestamp,settle=settle)
        if phase=="dispatch":
            require(account.reconcile(timestamp,acknowledge=True,operator="fixture-initialization"),"opening reconciliation failed")
            store.process(sample["report"])
            q=sample["quote"]
            state=store.process(dict(kind="quote",id="quote:"+q["code"]+":"+AT,at=AT,data_at=q["observed_at"],
                                     etf=q["code"],quote=q))
            parents=[o["bridge_parent"] for o in state["orders"] if o.get("bridge_parent")]
            require(len(parents)==1 and not state["fills"] and not state["positions"],"dispatch boundary failed")
            account.publish(files)
            print(json.dumps(dict(phase=phase,report=sample["report"]["id"],parents=parents)))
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
    p.add_argument("phase",choices=["desktop","dispatch","verify"])
    p.add_argument("--config",type=Path)
    p.add_argument("--alias")
    p.add_argument("--root",type=Path)
    args=p.parse_args()
    if args.phase=="desktop":
        desktop(json.loads(args.config.read_text("utf8")))
    else:
        linux(args.phase,args.alias,args.root)


if __name__=="__main__":
    main()
