"""Bridge account projection, separate from v22_accounts and the manual fill ledger."""
import json
import os
from datetime import date
from decimal import Decimal as D

from modules.strategy_hermes import account_v22 as engine
from modules.strategy_hermes.ledger import encode
from modules.strategy_hermes.stage2.v22_replay import FrozenAccount, LiveAccount, _BaseAccount, apply
from .protocol import clock, require, scope
from .server import Account
from .strategy import Dispatch


class StrategyAccount(_BaseAccount):
    accounts_table="qmt_strategy_accounts"
    receipts_table="qmt_strategy_events"
    quotes_table="qmt_strategy_quotes"
    lock_id=224108

    def __init__(self,ledger,*,config):
        super().__init__(ledger,qq_enabled=False)
        self.key=scope(config)
        require(self.key[:2]==("test","dry_run"),"only isolated dry-run is commissioned")
        require(ledger.settings.env=="test" and ledger.origin=="FROZEN","isolated frozen test worker required")
        require(ledger.ns=="stock-v4:test:qmt:"+self.key[2],"dedicated bridge namespace required")
        self.config=config

    def _acquire_locks(self,conn):
        conn.execute("select pg_advisory_xact_lock(hashtextextended(%s,0))",(self.ledger.ns,))

    def initialize(self,capital,calendar,parameters=None,costs=None,*,strategy_revision=None):
        super().initialize(capital,calendar,parameters,costs,strategy_revision=strategy_revision)
        with self.ledger._connect() as conn:
            Account(conn,self.key,capital)

    def _refresh_views(self,conn,state,event):
        state["view_revision"]=state.get("view_revision",0)+1

    def _apply_event(self,conn,state,event,calendar):
        backend=Dispatch(Account(conn,self.key))
        apply(state,event,calendar,backend)
        backend.controls(state,event)


def select_store(ledger,qq_enabled):
    backend=os.environ.get("HERMES_EXECUTION_BACKEND","sim")
    if backend=="sim":
        return FrozenAccount(ledger) if ledger.origin=="FROZEN" else LiveAccount(ledger,qq_enabled=qq_enabled)
    require(backend=="qmt_sftp","unknown execution backend")
    with open(os.environ["HERMES_QMT_CONFIG"],encoding="utf8") as fp:
        return StrategyAccount(ledger,config=json.load(fp))


def project(state,command,e):
    item=next(o for o in state["orders"] if o["id"]==command["source_order_id"])
    parent=command["client_order_id"]
    record=item if item.get("bridge_parent")==parent else item.get("bridge_history",{}).get(parent)
    require(record is not None,"strategy parent mapping missing")
    if e["event_type"]=="FEE_ADJUSTMENT":
        new=D(e["fee_cny"])
        diff=new-D(record["bridge_fee"])
        state["cash"]=str(D(state["cash"])-diff)
        pos=next((p for p in list(state["positions"].values())+state["closed_cycles"]
                  if p.get("bridge_cycle")==command["cycle_id"]),None)
        if pos:
            book=pos["book"]
            spare=D(0)
            if command["side"]=="BUY" and record["bridge_filled"]:
                lots=[lot for lot in book["lots"] if lot["remaining"]]
                if lots:
                    require(len(lots)==1,"ambiguous strategy lot")
                    spare=(diff*lots[0]["remaining"]/record["bridge_filled"]).quantize(D(".01"))
                    lots[0]["basis"]=str(D(lots[0]["basis"])+spare)
            book["realized"]=str(D(book["realized"])-(diff-spare))
        record["bridge_fee"]=str(new)
        state.setdefault("fee_adjustments",[]).append(dict(parent=command["client_order_id"],
            voucher=e["voucher_id"],delta=str(diff),reported_at=e["reported_at"]))
        return
    if not e["is_final"]:
        item["bridge_status"]=e["status"]
        return
    qty=e["filled_shares"]
    code=command["symbol"]
    q=dict(item["bridge_quote"])
    event=dict(id=command["client_order_id"]+":terminal",kind="broker",at=e["reported_at"],data_at=q["observed_at"])
    if qty:
        day=date.fromisoformat(command["trade_date"])
        px=D(e["filled_avg_price"])
        terms=(D(e["filled_amount_cny"]),D(e["fee_cny"]))
        q["observed_at"]=max(f["traded_at"] for f in e["fills"])
        if command["side"]=="BUY":
            engine.book_buy_fill(state,event,item,q,qty,px,day,date.fromisoformat(item["bridge_sellable_from"]),
                                 actual=terms)
            state["positions"][code]["bridge_cycle"]=command["cycle_id"]
        else:
            engine.book_sell_fill(state,event,item,q,qty,px,day,actual=terms)
    item.update(state=e["status"],bridge_status=e["status"],closed_at=e["reported_at"],
                bridge_filled=qty,bridge_fee=e["fee_cny"])
    if command["side"]=="SELL" and item["remaining"] and code in state["positions"]:
        state.setdefault("bridge_residuals",[]).append(dict(parent=command["client_order_id"],
            remaining=item["remaining"],reason=item["reason"],trade_date=command["trade_date"]))
        replacement=item.get("replacement_reason")
        if replacement:
            engine.request_sale(state,event,code,replacement,item.get("trigger_price"))
        elif not item.get("bridge_cancel"):
            item.setdefault("bridge_history",{})[parent]=dict(bridge_fee=item["bridge_fee"],bridge_filled=qty,
                                                             status=e["status"])
            for key in ("bridge_parent","bridge_cancel","bridge_control","closed_at"):
                item.pop(key,None)
            item.update(state="PENDING",bridge_wait_after=command["trade_date"])


def receive_for_strategy(account,raw):
    ns="stock-v4:test:qmt:"+account.scope[2]
    conn=account.conn
    with conn.transaction():
        conn.execute("select pg_advisory_xact_lock(hashtextextended(%s,0))",(ns,))
        row=conn.execute("select body from qmt_strategy_accounts where ns=%s for update",(ns,)).fetchone()
        require(row is not None,"bridge account projection missing")
        state=row[0] if isinstance(row[0],dict) else json.loads(row[0])
        account.receive(raw,lambda command,e:project(state,command,e))
        conn.execute("update qmt_strategy_accounts set body=%s where ns=%s",(encode(state),ns))
