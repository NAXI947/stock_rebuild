"""Local operator and owned-position checks for the receipt-only QMT rehearsal."""
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
import time

from . import operator_link
from .protocol import SYMBOL, VERSION, clock, decimal, dump, integer, require, token, validate

PROTECTION = frozenset(("STOP_LOSS_HIT","TRAILING_TAKE_PROFIT","BREAKEVEN_PROTECT","TARGET_PROFIT_REDUCE","AI_RETREAT"))


def enroll(db, cfg):
    pos=cfg["opening_position"]
    require(SYMBOL.fullmatch(pos["symbol"]) and integer(pos["sellable"],1)<=integer(pos["total"],1),
            "invalid isolated opening position")
    decimal(pos["mark"],True)
    db.executescript(operator_link.SCHEMA + """
        create view children as select '' remark,0 confirmed where 0;
        create view model_binding as select 1 singleton;
        create view model_health as select singleton,strftime('%Y-%m-%dT%H:%M:%fZ',last_get/1000000,'unixepoch') seen_utc from health;
        create table holdings(symbol text primary key, cycle text, version integer,total integer,sellable integer,mark text);
        create table claims(id text primary key,history_id integer,mode text,first_check text,
                            final_mode text,final_reason text,final_us integer);
        create table panel_heartbeat(id integer primary key,seq integer,last_wall real,history_id integer);
        insert into panel_heartbeat values(1,0,0,0);
    """)
    db.execute("insert into holdings values(?,?,?,?,?,?)",(pos["symbol"],token(pos["cycle"]),integer(pos["version"]),
               pos["total"],pos["sellable"],pos["mark"]))
    operator_link.upgrade(db)
    operator_link.enroll(db)


def business(cfg, wall):
    return clock(cfg["business_start"])+timedelta(seconds=wall-cfg["windows_start_us"]/1e6)


def reason(db,cfg,msg,deadline):
    # Operator transition boundaries use the Windows clock, including during frozen replays.
    translated=dict(msg)
    for field in ("created_at","signal_at"):
        if field in msg:
            seconds=(clock(msg[field])-clock(cfg["business_start"])).total_seconds()+cfg["windows_start_us"]/1e6
            translated[field]=datetime.fromtimestamp(seconds,clock(cfg["business_start"]).tzinfo).isoformat()
    blocked=operator_link.reason(db,translated)
    if blocked:
        return blocked
    last=db.execute("select last_get from health where singleton=1").fetchone()
    now_us=time.time_ns()//1000
    if Path(cfg["stop_file"]).exists() or not last or not 0<=now_us-last[0]<=30_000_000:
        return "LOCAL_INTERLOCK"
    if time.time_ns()//1000>=deadline:
        return "EXPIRED"
    if msg["side"]=="SELL":
        pos=db.execute("select cycle,version,total,sellable from holdings where symbol=?",(msg["symbol"],)).fetchone()
        if not pos or pos[:2]!=(msg["cycle_id"],msg["position_version"]) or min(pos[2:])<msg["target_shares"]:
            return "UNOWNED_OR_UNSELLABLE"
        if operator_link.read(db)[0]=="EXIT_ONLY" and msg["reason_code"] not in PROTECTION:
            return "UNAUTHORIZED_EXIT"
    return None


def claim(db,cfg,msg,deadline):
    parent=msg["client_order_id"]
    blocked=reason(db,cfg,msg,deadline)
    mode=operator_link.read(db)[0]
    seq=db.execute("select max(id) from operator_history").fetchone()[0]
    db.execute("insert or ignore into claims(id,history_id,mode,first_check) values(?,?,?,?)",
               (parent,seq,mode,blocked or "ALLOW_READ"))
    return blocked


def final_check(db,cfg,msg,deadline,ledger):
    parent=msg["client_order_id"]
    start,existing=db.execute("select history_id,final_reason from claims where id=?",(parent,)).fetchone()
    if existing:
        return existing
    if cfg.get("hold_submit_check") and not ledger.with_suffix(".release").is_file():
        return "WAIT"
    mode=operator_link.read(db)[0]
    blocked=reason(db,cfg,msg,deadline)
    prior=db.execute("select mode from operator_history where id>? and mode in ('STOPPED','PAUSED') order by id limit 1",
                     (start,)).fetchone()
    if not blocked and db.execute("select 1 from controls where parent=?",(parent,)).fetchone():
        blocked="CANCEL"
    if not blocked and prior:
        blocked="LINK_"+prior[0]
    outcome=blocked or "WOULD_ALLOW"
    db.execute("update claims set final_mode=?, final_reason=?,final_us=? where id=?",
               (mode,outcome,time.time_ns()//1000,parent))
    return outcome


def heartbeat(box,files):
    cfg=box.cfg
    wall=time.time()
    with box.transaction() as db:
        seq,last,hist=db.execute("select seq,last_wall,history_id from panel_heartbeat").fetchone()
        transition,mode,source=db.execute("select id,mode,reason from operator_history order by id desc limit 1").fetchone()
        if wall-last<3 and hist==transition:
            return
        mode=operator_link.read(db)[0]
        at=business(cfg,wall).isoformat()
        code,version,total,sellable,mark=db.execute("select symbol,version,total,sellable,mark from holdings").fetchone()
        mv=Decimal(mark)*total
        hb=dict(schema_version=VERSION,environment=box.key[0],bridge_mode=box.key[1],account_alias=box.key[2],
                sequence=seq+1,reported_at=at,executor_progress_at=at,snapshot_at=at,
                qmt_connected=operator_link.model_available(db),account_query_ok=True,kill_switch_active=mode=="STOPPED",
                request_link_state=mode,state_source=source,cash_available="50000.00",cash_frozen="0.00",
                total_asset=str(Decimal("50000.00")+mv),position_versions={code:version},
                positions=[dict(symbol=code,total_shares=total,sellable_shares=sellable,market_value=str(mv))])
        hb["external_stop_active"]=Path(cfg["stop_file"]).exists()
        settled=dict(db.execute("select id,2 from inbox where uploaded is not null"))
        busy=db.execute("select 1 from inbox where uploaded is null limit 1").fetchone()
        opening_or_active=mode=="EXIT_ONLY" or (cfg.get("continuous_observation") and mode=="ACTIVE")
        if not busy and (opening_or_active or (settled and mode=="STOPPED")):
            hb["reconciliation"]=dict(trade_date=clock(at).date().isoformat(),window="RECOVERY",as_of=at,
                                      orders_query_ok=True,trades_query_ok=True,orders=[],trades=[],receipt_watermarks=settled)
        hb["buy_enabled_after"]=business(cfg,db.execute("select buy_after from operator_link").fetchone()[0]).isoformat()
        db.execute("update panel_heartbeat set seq=?,last_wall=?,history_id=?",(seq+1,wall,transition))
    files.publish("heartbeat",validate("heartbeat",hb,box.key),dump(hb))
