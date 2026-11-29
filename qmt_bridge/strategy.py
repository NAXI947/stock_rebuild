"""Map an admitted Hermes order into one durable qmt_bridge_v2 authorization."""
from datetime import datetime, time, timedelta
from decimal import Decimal as D, ROUND_CEILING

from .protocol import VERSION, clock, digest, dump, require
from .server import AdmissionDeferred


def identifier(*parts):
    return digest(dump(parts))[:32]


class Dispatch:
    def __init__(self, account):
        self.account=account

    def __call__(self,state,event,item,quote,quantity,next_day):
        account=self.account
        if item.get("bridge_parent"):
            return
        now=clock(event["at"])
        buy=item["action"]=="BUY"
        if not buy and now.time()>=time(14,56,30):
            item["last_block"]="SKIP_SELL_CUTOFF"
            return
        data=account.conn.execute("select version,cycle from qmt_position where scope=%s and symbol=%s",
                                  (account.key,item["etf"])).fetchone()
        version=data[0] if data else 0
        action={"BUY":"OPEN_BUY","REDUCE":"REDUCE_HALF","EXIT":"CLOSE_ALL"}[item["action"]]
        day=now.date().isoformat()
        if day==item.get("bridge_wait_after"):
            return
        parent=identifier(account.key,item["id"],day,version)
        cycle=identifier(account.key,item["id"]) if buy else data[1] if data else None
        require(cycle,"strategy ownership unavailable")
        price=D(quote["ask1_cny" if buy else "bid1_cny"])
        urgent=not buy and item["action"]=="EXIT" and item["reason"] in {
            "STOP_LOSS_HIT","TRAILING_TAKE_PROFIT","BREAKEVEN_PROTECT","AI_RETREAT"}
        limit=(price*D(".98")).quantize(D(".001"),rounding=ROUND_CEILING) if urgent else price
        deadline=now.replace(hour=14,minute=55 if buy else 57,second=0,microsecond=0)
        env,mode,alias=account.scope
        m=dict(schema_version=VERSION,environment=env,bridge_mode=mode,account_alias=alias,
               client_order_id=parent,source_order_id=item["id"],cycle_id=cycle,position_version=version,
               trade_date=day,created_at=now.isoformat(),expire_at=(min(now+timedelta(seconds=30),deadline)
               if buy else deadline).isoformat(),symbol=item["etf"],side="BUY" if buy else "SELL",
               action_type=action,urgency="FORCE_EXIT" if urgent else "NORMAL",reason_code=item["reason"],
               target_amount_cny=item["budget"] if buy else None,target_shares=quantity if buy else item["remaining"],
               sell_ratio=None if buy else "0.5" if action=="REDUCE_HALF" else "1.0",
               ref_price=item["candidate"]["reference_price"] if buy else str(price),
               limit_price=str(limit),max_buy_price=str(limit) if buy else None,
               min_sell_price=None if buy else str(limit))
        if buy:
            m["signal_at"] = item["at"]
        try:
            account.authorize(m,now)
        except AdmissionDeferred as exc:
            item["last_block"]=str(exc)
            if buy and str(exc) in ("LOCAL_PAUSED_NEW_BUY","BEFORE_LINK_OPEN"):
                item.update(state="REJECTED",closed_at=event["at"])
            return
        item.update(bridge_parent=parent,bridge_cycle=cycle,bridge_quote=quote,bridge_day=day,
                    bridge_sellable_from=next_day.isoformat() if next_day else None)
        return m

    def controls(self,state,event):
        for item in state["orders"]:
            parent=item.get("bridge_parent")
            if not parent or not item.get("bridge_cancel") or item.get("bridge_control"):
                continue
            env,mode,alias=self.account.scope
            control=dict(schema_version=VERSION,environment=env,bridge_mode=mode,account_alias=alias,
                         control_id=identifier(parent,"CANCEL"),control_type="CANCEL",client_order_id=parent,
                         trade_date=item.get("bridge_day") or clock(item["at"]).date().isoformat(),created_at=event["at"],
                         reason_code=item["bridge_cancel"])
            self.account.cancel(control)
            item["bridge_control"]=control["control_id"]
