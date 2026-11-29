"""Windows dry-run entry. Configure approved symbols, scope, calendar and transport locally."""
import argparse
from contextlib import contextmanager, nullcontext
from threading import Event, Thread
from . import operator_link
import json
import os
import sys
import sqlite3
import time
from datetime import datetime, timezone, timedelta, time as wall_time
from decimal import Decimal as D
from pathlib import Path

from .local import DryLedger, money
from .protocol import VERSION, clock, dump, require, scope, validate
from .transport import LocalFiles, SftpFiles

SHANGHAI = timezone(timedelta(hours=8))


def heartbeat(ledger, now, config, quotes, *, window=None):
    db = ledger.db
    with db:
        db.execute("begin immediate")
        db.execute("create table if not exists heartbeat_seq(seq integer primary key check(seq=1), value integer)")
        db.execute("insert or ignore into heartbeat_seq values(1,0)")
        db.execute("update heartbeat_seq set value=value+1")
        seq = db.execute("select value from heartbeat_seq").fetchone()[0]
        cash = D(db.execute("select cash from balance").fetchone()[0])
        rows = db.execute("select symbol,total,sellable,version from holdings").fetchall()
        positions = []
        versions = dict(db.execute("select symbol,version from confirmed_versions"))
        for code,total,sellable,version in rows:
            if total:
                require(code in quotes,"position valuation unavailable")
                positions.append(dict(symbol=code,total_shares=total,sellable_shares=sellable,
                                      market_value=str(money(total*D(quotes[code]["bid"])))))
        env,mode,alias=ledger.scope
        result=dict(schema_version=VERSION,environment=env,bridge_mode=mode,account_alias=alias,
                    sequence=seq,reported_at=now.isoformat(),executor_progress_at=now.isoformat(),
                    snapshot_at=now.isoformat(),qmt_connected=ledger.model_ready(),account_query_ok=True,
                    kill_switch_active=Path(config["stop_file"]).exists(),cash_available=str(cash),
                    cash_frozen="0.00",total_asset=str(cash+sum(D(p["market_value"]) for p in positions)),
                    positions=positions,position_versions=versions)
        link = operator_link.read(db)
        if link:
            if link[0] == "PAUSED" and db.execute("select mode from operator_link").fetchone()[0] in operator_link.ARMED:
                operator_link.change(db,"PAUSED","LEASE_LOST")
            result["request_link_state"] = link[0]
            buy_after = db.execute("select buy_after from operator_link").fetchone()[0]
            result["buy_enabled_after"] = datetime.fromtimestamp(buy_after, SHANGHAI).isoformat()
            result["external_stop_active"] = result["kill_switch_active"]
            result["kill_switch_active"] |= link[0] == "STOPPED"
            result["state_source"] = db.execute("select reason from operator_history order by id desc limit 1").fetchone()[0]
            rows = db.execute("""select id,at,mode,reason from operator_history
                where id>(select published from operator_delivery where id=1) order by id limit 32""")
            result["link_transitions"] = [
                dict(id=i, at=datetime.fromtimestamp(at, SHANGHAI).isoformat(), mode=mode, source=cause)
                for i, at, mode, cause in rows]
        if window:
            day = now.date()
            # Receipt revisions describe the bridge ledger. Orders and fills are
            # a separate observation of the enrolled paper venue.
            watermarks = dict(db.execute("""select parent,max(rev) from events
                where json_extract(cast(raw as text),'$.trade_date')=? group by parent""",
                (day.isoformat(),)))
            try:
                orders, trades = ledger.venue.reconciliation(day)
                queried = True
            except (sqlite3.Error, ValueError, KeyError, TypeError) as exc:
                print("paper venue reconciliation query failed:", type(exc).__name__,
                      file=sys.stderr, flush=True)
                orders, trades, queried = [], [], False
            result["reconciliation"] = dict(trade_date=day.isoformat(), window=window, as_of=now.isoformat(),
                    orders_query_ok=queried, trades_query_ok=queried, orders=orders, trades=trades,
                    receipt_watermarks=watermarks)
        validate("heartbeat",result,ledger.scope)
        return result


@contextmanager
def owner(path):
    with open(str(path)+".lock","a+b") as fp:
        fp.seek(0)
        if os.name=="nt":
            import msvcrt
            msvcrt.locking(fp.fileno(),msvcrt.LK_NBLCK,1)
        else:
            import fcntl
            fcntl.flock(fp.fileno(),fcntl.LOCK_EX|fcntl.LOCK_NB)
        yield


def run(config, once=False, as_of=None):
    with owner(config["ledger"]):
        for path in (config["ledger"],config["ledger"]+".paper.sqlite"):
            require(Path(path).is_file() and Path(path).stat().st_size>0,
                    "existing dry-run ledgers required; reconcile missing state before recovery")
        run_owned(config,once,as_of)


def initialize(config):
    key=scope(config)
    require(key[:2]==("test","dry_run"),"dry-run enrollment only")
    with owner(config["ledger"]):
        require(not any(Path(config["ledger"]+ext).exists() for ext in ("",".paper.sqlite",".enrolled")),
                "existing enrollment; recover original ledgers")
        with open(config["ledger"]+".enrolled","x",encoding="utf8") as fp:
            json.dump(key,fp)
        ledger=DryLedger(config["ledger"],key,config["opening_cash"])
        if config.get("require_qmt_model") is True:
            with ledger.db:
                ledger.db.execute("insert into model_binding values(1)")
        if config.get("require_operator_panel") is True:
            with ledger.db:
                operator_link.enroll(ledger.db)
        ledger.close()


POLL_SECONDS = 1.25


def poll_delay(started, finished):
    return max(0.0, POLL_SECONDS - (finished - started))


def scheduled_window(db,now,trading_days):
    day=now.date().isoformat()
    if day not in trading_days:
        return None
    for cutoff,name in ((wall_time(9,15),"PRE_OPEN"),(wall_time(15,5),"POST_CLOSE")):
        if now.time()>=cutoff and not db.execute("select 1 from windows_sent where day=? and window=?",(day,name)).fetchone():
            return name


@contextmanager
def follow_orders(ledger, config, business_clock):
    """Continue local order supervision even if SFTP is blocked or reconnecting."""
    stopped = Event()
    errors = []

    def supervise():
        peer = None
        try:
            peer = DryLedger(config["ledger"],ledger.scope,config["opening_cash"],business_clock=business_clock)
            peer.execution_lock = ledger.execution_lock
            while not stopped.is_set():
                parents = peer.db.execute("select distinct parent from children where confirmed=0").fetchall()
                for (parent,) in parents:
                    peer.execute(parent,business_clock(),config,{},follow_only=True)
                stopped.wait(0.25)
        except Exception as exc:
            errors.append(exc)
            if peer is not None:
                operator_link.worker_event(peer.db,"FAULT")
        finally:
            if peer is not None:
                peer.close()

    thread = Thread(target=supervise,name="qmt-order-supervision")
    thread.start()
    try:
        yield errors
    finally:
        stopped.set()
        thread.join()


def run_owned(config, once, as_of):
    key=scope(config)
    require(key[:2]==("test","dry_run"),"this entry is for test/dry_run execution")
    quote_file=Path(config["quote_file"])
    business_clock = (lambda: as_of) if as_of is not None else (lambda: datetime.now(SHANGHAI))
    ledger=DryLedger(config["ledger"],key,config["opening_cash"],business_clock=business_clock)
    files=None
    try:
        require(type(config.get("require_qmt_model",False)) is bool and
                ledger.uses_model() == config.get("require_qmt_model",False),
                "model binding differs from enrolled ledger")
        ledger.db.execute("create table if not exists windows_sent(day text,window text,primary key(day,window))")
        next_heartbeat=0
        retry=1
        recovering=True
        require(not config.get("require_operator_panel") or operator_link.managed(ledger.db),
                "local operator panel enrollment required")
        supervised = operator_link.managed(ledger.db) and not once
        if supervised:
            operator_link.worker_event(ledger.db,"STARTING")
        last_link_mode = None
        with (follow_orders(ledger,config,business_clock) if supervised else nullcontext([])) as errors:
            while True:
                if errors:
                    raise RuntimeError("local order supervision failed") from errors[0]
                started = time.monotonic()
                try:
                    if files is None:
                        files=SftpFiles(**config["sftp"]) if "sftp" in config else LocalFiles(config["queue_root"])
                    now=business_clock()
                    quotes=json.loads(quote_file.read_text("utf8"))
                    ledger.run_once(files,now,config,quotes,bounded=not once)
                    if supervised:
                        if errors:
                            raise RuntimeError("local order supervision failed") from errors[0]
                        operator_link.worker_event(ledger.db,"ONLINE")
                    current_link = operator_link.read(ledger.db)
                    unsent = current_link and ledger.db.execute("""select exists(select 1 from operator_history
                        where id>(select published from operator_delivery where id=1))""").fetchone()[0]
                    link_mode = current_link[0] if current_link else None
                    if time.monotonic()>=next_heartbeat or last_link_mode != link_mode or unsent:
                        now=business_clock()
                        window=config.get("reconciliation_window") or scheduled_window(ledger.db,now,config["trading_days"])
                        hb=heartbeat(ledger,now,config,quotes,window=window or ("RECOVERY" if recovering else None))
                        files.publish("heartbeat",validate("heartbeat",hb,key),dump(hb))
                        if hb.get("link_transitions"):
                            with ledger.db:
                                ledger.db.execute("update operator_delivery set published=max(published,?) where id=1",
                                                  (hb["link_transitions"][-1]["id"],))
                        if window:
                            with ledger.db:
                                ledger.db.execute("insert or ignore into windows_sent values(?,?)",(now.date().isoformat(),window))
                        recovering=False
                        next_heartbeat=time.monotonic()+10
                        last_link_mode=link_mode
                    retry=1
                except (EOFError,OSError) as exc:
                    if supervised:
                        operator_link.worker_event(ledger.db,"RECONNECTING")
                    if once:
                        raise
                    print("bridge transport unavailable:",type(exc).__name__,file=sys.stderr,flush=True)
                    if isinstance(files,SftpFiles):
                        files.close()
                    files=None
                    recovering=True
                    next_heartbeat=0
                    time.sleep(retry)
                    retry=min(30,2*retry)
                    continue
                if once:
                    break
                elapsed = time.monotonic() - started
                if elapsed > 2.0:
                    print("bridge poll over 2s: %.3fs" % elapsed,file=sys.stderr,flush=True)
                time.sleep(poll_delay(started, started + elapsed))
    finally:
        if operator_link.managed(ledger.db) and not once:
            operator_link.worker_event(ledger.db,"OFFLINE")
        ledger.close()
        if isinstance(files,SftpFiles):
            files.close()


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config",required=True,type=Path)
    parser.add_argument("--once",action="store_true")
    parser.add_argument("--initialize",action="store_true",help="enroll a new, empty isolated paper account")
    parser.add_argument("--replay-at",help="frozen dry-run clock for a one-shot test")
    args=parser.parse_args()
    cfg=json.loads(args.config.read_text("utf8"))
    cfg.setdefault("bridge_mode","dry_run")
    require(not args.replay_at or args.once,"replay requires --once")
    if args.initialize:
        initialize(cfg)
    else:
        run(cfg,args.once,clock(args.replay_at) if args.replay_at else None)


if __name__=="__main__":
    main()
