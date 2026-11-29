"""Bridge account projection, separate from v22_accounts and the manual fill ledger."""
import json
import os
from datetime import date, time
from decimal import Decimal as D

from modules.strategy_hermes import account_v22 as engine
from modules.strategy_hermes.ledger import encode
from modules.strategy_hermes.stage2.v22_replay import FrozenAccount, LiveAccount, _BaseAccount, apply
from .protocol import FINAL, clock, require, scope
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
        with self.ledger._connect() as conn, conn.transaction():
            self._acquire_locks(conn)
            account = Account(conn,self.key,capital)
            state = self.read_locked(conn)
            if recover_exit_replacements(state, account):
                conn.execute("UPDATE qmt_strategy_accounts SET body=%s WHERE ns=%s", (encode(state), self.ledger.ns))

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


def resume_exit(state, item, account):
    # Legacy projections kept the reason. Their durable cancellation can still date the upgrade.
    signal = item.get("replacement_signal")
    legacy_review_from = None
    if signal:
        event, price = signal["event"], signal["price"]
    else:
        at = None
        if account is not None and item.get("bridge_control"):
            row = account.conn.execute(
                """SELECT convert_from(raw,'UTF8')::jsonb->>'created_at' FROM qmt_publish
                   WHERE scope=%s AND queue='control' AND name=%s
                     AND convert_from(raw,'UTF8')::jsonb->>'reason_code'='SUPERSEDED'""",
                (account.key, item["bridge_control"] + ".json"),
            ).fetchone()
            at = row[0] if row else None
        if not at:
            legacy_review_from = item.get("bridge_day")
        event = dict(id=item["bridge_parent"] + ":terminal", kind="broker",
                     at=at or item["closed_at"], data_at=item["bridge_quote"]["observed_at"])
        price = None  # A reduction trigger is not evidence of the price that triggered the exit.
    replacement = engine.record_admitted_sale(state, event, item["etf"], item["replacement_reason"], price)
    if replacement is not None:
        terminal = clock(item["closed_at"])
        replacement["bridge_terminal_at"] = item["closed_at"]
        if legacy_review_from:
            replacement["bridge_review_from"] = legacy_review_from
        if terminal.time() >= time(14, 56, 30):
            replacement["bridge_wait_after"] = terminal.date().isoformat()
    item["replacement_resumed"] = True


def recover_exit_replacements(state, account=None):
    """Repair previously settled reductions once, only for a still-owned cycle."""
    changed = False
    later_exits = set()
    for item in reversed(tuple(state["orders"])):
        code = item["etf"]
        if item["action"] == "EXIT":
            later_exits.add(code)
        elif (item["action"] == "REDUCE" and item.get("replacement_reason")
              and item.get("bridge_parent") and item.get("bridge_status") in FINAL
              and not item.get("replacement_resumed") and code not in later_exits):
            position = state["positions"].get(code)
            if position and item.get("bridge_cycle") and position.get("bridge_cycle") == item["bridge_cycle"]:
                resume_exit(state, item, account)
                later_exits.add(code)
                changed = True
    return changed


def project(state,command,e, *, account=None):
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
    if command["side"]=="SELL" and code in state["positions"]:
        if item["remaining"]:
            state.setdefault("bridge_residuals",[]).append(dict(parent=command["client_order_id"],
                remaining=item["remaining"],reason=item["reason"],trade_date=command["trade_date"]))
        if item.get("replacement_reason"):
            resume_exit(state, item, account)
        elif item["remaining"] and not item.get("bridge_cancel"):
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
        account.receive(raw,lambda command,e:project(state,command,e,account=account))
        conn.execute("update qmt_strategy_accounts set body=%s where ns=%s",(encode(state),ns))
