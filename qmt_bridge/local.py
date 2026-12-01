"""Durable dry-run execution and receipt outbox. This runner cannot call a broker."""
import sqlite3
from threading import RLock
from . import operator_link
from bisect import bisect_right
from time import monotonic
from datetime import time
from decimal import Decimal as D, ROUND_HALF_UP
from pathlib import Path

from .protocol import FINAL, clock, decimal, digest, dump, estimated_order_fee, load, require, validate
from .paper import PaperVenue

DDL = """
create table if not exists identity(scope blob not null);
create table if not exists model_binding(singleton integer primary key check(singleton=1));
create table if not exists model_health(singleton integer primary key check(singleton=1),seen_utc text not null);
create table if not exists model_inbox(parent text primary key, content_hash text not null, received_utc text not null,
    model_seen_utc text, model_seen_hash text, paper_called_utc text);
create table if not exists parents(id text primary key,raw blob not null);
create table if not exists controls(id text primary key,parent text not null,raw blob not null);
create table if not exists events(parent text,rev integer,raw blob not null,primary key(parent,rev));
create table if not exists delivered(parent text,rev integer,primary key(parent,rev));
create table if not exists children(parent text,n integer,symbol text,remark text unique,raw blob not null,
    confirmed integer not null default 0,primary key(parent,n));
create table if not exists confirmed_versions(symbol text primary key,version integer not null);
create table if not exists quarantine(queue text,name text,digest text,error text,primary key(queue,name,digest));
create table if not exists attempts(parent text primary key,day text not null, budget text not null);
create table if not exists unsettled(parent text primary key,symbol text not null,day text not null,qty integer not null);
create table if not exists holdings(symbol text primary key, version integer not null,
    total integer not null, sellable integer not null, cycle text);
create table if not exists balance(singleton integer primary key check(singleton=1), cash text not null);
"""


def money(value):
    return value.quantize(D(".01"), rounding=ROUND_HALF_UP)


class DryLedger:
    native = False

    def __init__(self, path, scope, opening_cash, *, business_clock=None):
        self.business_clock = business_clock
        self.execution_lock = RLock()
        self.scan_after = {}
        self.receipt_after = 0
        if not self.native:
            require(scope[1]=="dry_run","dry-run executor requires dry_run scope")
        self.scope = tuple(scope)
        self.db = sqlite3.connect(path, timeout=5, isolation_level="IMMEDIATE")
        if not self.native and self.db.execute("select 1 from sqlite_master where name='native_identity'").fetchone():
            self.db.close()
            raise ValueError("native ledger requires native runner")
        self.db.executescript(DDL + operator_link.SCHEMA)
        self.db.execute("pragma synchronous=FULL")
        with self.db:
            self.db.execute("begin immediate")
            row = self.db.execute("select scope from identity").fetchone()
            if row:
                require(row[0] == dump(scope),"wrong ledger")
            else:
                self.db.execute("insert into identity values(?)",(dump(scope),))
                self.db.execute("insert into balance values(1,?)",(str(decimal(opening_cash)),))
            operator_link.upgrade(self.db)
        self.venue = self.open_venue(path)

    def open_venue(self, path):
        return PaperVenue(str(path)+".paper.sqlite")

    def decision_time(self, fallback):
        return self.business_clock() if self.business_clock else fallback

    def operator_order(self,order):
        return order

    def uses_model(self):
        return bool(self.db.execute("select 1 from model_binding where singleton=1").fetchone())

    def model_ready(self):
        return operator_link.model_available(self.db)

    def close(self):
        if not self.native:
            self.venue.db.close()
        self.db.close()

    def ingest(self, kind, name, raw, now):
        m = load(raw)
        require(validate(kind,m,self.scope)==name,"message filename mismatch")
        parent = m["client_order_id"]
        with self.db:
            self.db.execute("begin immediate")
            if kind == "control":
                self.db.execute("insert or ignore into controls values(?,?,?)",(m["control_id"],parent,raw))
                saved = self.db.execute("select raw from controls where id=?",(m["control_id"],)).fetchone()
                require(saved[0]==raw,"control conflict")
                return
            require(kind=="pending","input queue required")
            inserted = self.db.execute("insert or ignore into parents values(?,?)",(parent,raw)).rowcount
            saved = self.db.execute("select raw from parents where id=?",(parent,)).fetchone()
            require(saved[0]==raw,"order conflict")
            if inserted:
                if self.uses_model() and not self.native:
                    self.db.execute("""insert into model_inbox(parent,content_hash,received_utc)
                        values(?,?,strftime('%Y-%m-%dT%H:%M:%fZ','now'))""",(parent,digest(raw)))
                self.emit(m,now,"ACKED")

    def emit(self, m, now, status, reason=None, *, qty=0, fills=(), children=(), fee=D(0)):
        key = m["client_order_id"]
        rev = self.db.execute("select coalesce(max(rev),0)+1 from events where parent=?",(key,)).fetchone()[0]
        amount = sum((D(f["amount_cny"]) for f in fills), D(0))
        filled = sum(f["shares"] for f in fills)
        report = {k:m[k] for k in ("schema_version","environment","bridge_mode","account_alias",
                  "client_order_id","trade_date","symbol","side")}
        report.update(event_type="ORDER_STATE",revision=rev,is_final=status in FINAL,status=status,
                      reason_code=reason,requested_shares=qty,filled_shares=filled,
                      filled_amount_cny=str(money(amount)),filled_avg_price=str((amount/filled).quantize(D(".000000001"))) if filled else None,
                      fee_cny=str(money(fee)),fee_source="ESTIMATED",children=list(children),fills=list(fills),
                      reported_at=now.isoformat())
        validate("receipts",report,self.scope)
        self.db.execute("insert into events values(?,?,?)",(key,rev,dump(report)))

    def execute(self, parent, now, config, quotes, *, follow_only=False):
        with self.execution_lock:
            self._execute(parent,now,config,quotes,follow_only)

    def _execute(self, parent, now, config, quotes, follow_only):
        with self.db:
            self.db.execute("begin immediate")
            m = load(self.db.execute("select raw from parents where id=?",(parent,)).fetchone()[0])
            latest = load(self.db.execute("select raw from events where parent=? order by rev desc limit 1",
                                          (parent,)).fetchone()[0])
            if latest["is_final"]:
                return
            now = self.decision_time(now)
            sell = m["side"] == "SELL"
            prior=self.db.execute("select raw,confirmed from children where parent=? order by n",(parent,)).fetchall()
            if prior and not prior[-1][1]:
                return self.poll(m,now,config,latest,prior)
            if follow_only:
                return
            target = latest["requested_shares"] if prior else m["target_shares"] if sell else 0
            def stop(reason, status="REJECTED"):
                if prior:
                    return self.finalize(m,now,latest,reason)
                self.emit(m,now,status,reason,qty=target)
            if self.db.execute("select 1 from controls where parent=?",(parent,)).fetchone():
                return stop("SUPERSEDED","CANCELLED")
            if now >= clock(m["expire_at"]) or now.date().isoformat()!=m["trade_date"]:
                return stop("STALE_AUTHORIZATION","EXPIRED")
            blocked = operator_link.reason(self.db,self.operator_order(m))
            if blocked:
                return stop(blocked)
            if now < clock(m["created_at"]) or m["trade_date"] not in config["trading_days"]:
                return stop("CALENDAR")
            cutoff = time(14,56,30) if sell else time(14,55)
            if not (time(9,30)<=now.time()<time(11,30) or time(13)<=now.time()<cutoff):
                return stop("CLOSED")
            if Path(config["stop_file"]).exists() and not (sell and m["urgency"]=="FORCE_EXIT"
                    and config.get("allow_protective_exit") is True):
                return stop("STOP_TRADING")
            if m["urgency"]=="FORCE_EXIT" and m["reason_code"] not in config["force_exit_reasons"]:
                return stop("UNAUTHORIZED_EXIT")
            if self.uses_model() and not self.native:
                seen = self.db.execute("""select 1 from model_inbox where parent=?
                    and model_seen_hash=content_hash and model_seen_utc is not null""",(parent,)).fetchone()
                if not seen or not self.model_ready():
                    return
            code = m["symbol"]
            other=self.db.execute("""select 1 from children where symbol=? and parent<>?
              and not exists(select 1 from events e where e.parent=children.parent
                and json_extract(cast(e.raw as text),'$.is_final')=1) limit 1""",(code,parent)).fetchone()
            if other:
                return stop("SYMBOL_BUSY")
            self.unlock(now,config)
            row = self.db.execute("select version,total,sellable,cycle from holdings where symbol=?",(code,)).fetchone()
            version, total, sellable, cycle = row or (0,0,0,None)
            if version != m["position_version"] or (total and cycle != m["cycle_id"]):
                return stop("POSITION_VERSION")
            if not sell and (code not in config["allowed_etfs"] or total):
                return stop("ADMISSION")
            q = quotes.get(code)
            if not q or not q["tradeable"] or not 0 <= (now-clock(q["at"])).total_seconds() <= config["max_quote_age_s"]:
                return stop("STALE_QUOTE")
            ask,bid = decimal(q["ask"]),decimal(q["bid"])
            if min(ask,bid)<=0 or bid>ask:
                return stop("INVALID_BOOK")
            px = bid if sell else ask
            if prior:
                px=decimal(q.get("bid2") or q["bid"],True)
                first=D(load(prior[0][0])["price"])
                if px<first*D(".98"):
                    return stop("SLIPPAGE_FLOOR")
            tick = decimal(q["tick_size"],True)
            if px % tick or not decimal(q["lower"],True)<=px<=decimal(q["upper"],True):
                return stop("INVALID_PRICE")
            cash = D(self.db.execute("select cash from balance").fetchone()[0])
            def commission(n):
                return money(estimated_order_fee(config, n*px))
            if sell:
                if not total or cycle != m["cycle_id"]:
                    return stop("NOT_OWNED")
                if px < max(D(m["min_sell_price"]),D(m["limit_price"])):
                    return stop("PRICE_FLOOR")
                # ``owned`` is the max sellable quantity for THIS order. CLOSE_ALL
                # and REDUCE_TO both carry an explicit target_shares and may sell
                # down to it; only the legacy REDUCE_HALF implies a 50% haircut of
                # the whole position. This keeps native_runner strictly executing
                # the explicit quantity and never a hidden percentage.
                owned = total if m["action_type"] in ("CLOSE_ALL", "REDUCE_TO") else (total//200)*100
                if target>owned:
                    return stop("EXCEEDS_OWNERSHIP")
                previous=latest["filled_shares"]
                qty = min(target-previous,sellable-previous)
                if qty%100 and not (m["action_type"]=="CLOSE_ALL" and qty==total-previous):
                    qty = qty//100*100
                if qty==0:
                    if prior:
                        return stop("NO_SELLABLE_REMAINDER")
                    if latest["reason_code"]!="WAIT_T1":
                        self.emit(m,now,"ACKED","WAIT_T1",qty=target)
                    return
            else:
                if (ask-bid)/((ask+bid)/2)>D(".0025") or decimal(q["ask_depth_cny"])<20000:
                    return stop("THIN_BOOK")
                if px>min(D(m["max_buy_price"]),D(m["limit_price"])):
                    return stop("PRICE_CAP")
                budget = D(m["target_amount_cny"])
                rows = self.db.execute("select budget from attempts where day=?",(m["trade_date"],)).fetchall()
                if budget>D(config["max_single_buy_cny"]) or len(rows)>=config["max_daily_buy_count"]:
                    return stop("BUY_LIMIT")
                spent = sum((D(r[0]) for r in rows),D(0))
                if spent+budget>D(config["max_daily_buy_cny"]):
                    return stop("DAILY_AMOUNT")
                outstanding=self.db.execute("""select budget from attempts where not exists
                    (select 1 from events e where e.parent=attempts.parent
                     and json_extract(cast(e.raw as text),'$.is_final')=1)""").fetchall()
                available = min(budget,cash-sum((D(r[0]) for r in outstanding),D(0)))
                if available<=0:
                    return stop("NO_CASH")
                qty = min(m["target_shares"],int(available/px))//100*100
                while qty and money(qty*px)+commission(qty)>available:
                    qty -= 100
                if qty<=0:
                    return stop("BELOW_TRADING_UNIT")
                target = qty
                self.db.execute("insert into attempts values(?,?,?)",(parent,m["trade_date"],str(budget)))
            n=len(prior)+1
            remark=digest(dump([self.scope,parent,n]))[:24]
            child=dict(attempt_id=f"a{n}",order_remark=remark,order_id=None if self.native else "dry-"+remark,
                       order_sysid=None if self.native else "dry-"+remark,
                       symbol=code,side=m["side"],order_record_version=2,
                       price=str(px),submitted_shares=qty,submitted_at=now.isoformat(),
                       target=target,state="PENDING_SEND")
            self.db.execute("insert into children(parent,n,symbol,remark,raw) values(?,?,?,?,?)",
                            (parent,n,code,remark,dump(child)))
        # The local intent is durable at the broker boundary. A restart always looks it up.
        # Order the final check and venue call against the panel's write transaction.
        # The intent above is already committed for recovery if the call loses its result.
        with self.db:
            self.db.execute("begin immediate")
            send_time = self.decision_time(now)
            deadline_reason = None
            if send_time >= clock(m["expire_at"]) or send_time.date() != now.date():
                deadline_reason = ("STALE_AUTHORIZATION", "EXPIRED")
            elif send_time < clock(m["created_at"]) or not (
                    time(9,30) <= send_time.time() < time(11,30) or time(13) <= send_time.time() < cutoff):
                deadline_reason = ("CLOSED", "REJECTED")
            elif not 0 <= (send_time-clock(q["at"])).total_seconds() <= config["max_quote_age_s"]:
                deadline_reason = ("STALE_QUOTE", "REJECTED")
            elif Path(config["stop_file"]).exists() and not (
                    sell and m["urgency"] == "FORCE_EXIT" and config.get("allow_protective_exit") is True):
                deadline_reason = ("STOP_TRADING", "REJECTED")
            elif not self.model_ready():
                deadline_reason = ("MODEL_UNAVAILABLE", "REJECTED")
            else:
                blocked = operator_link.reason(self.db,self.operator_order(m))
                if blocked:
                    deadline_reason = (blocked,"REJECTED")
            if deadline_reason:
                # The venue has not been called. Only this unsubmitted intent can be released.
                now = send_time
                with self.db:
                    self.db.execute("delete from children where parent=? and n=?",(parent,n))
                    if not sell:
                        self.db.execute("delete from attempts where parent=?",(parent,))
                    stop(*deadline_reason)
                return
            self.venue.submit(child,send_time,q)
        if self.uses_model() and not self.native:
            with self.db:
                self.db.execute("""update model_inbox set paper_called_utc=coalesce(paper_called_utc,
                    strftime('%Y-%m-%dT%H:%M:%fZ','now')) where parent=?""",(parent,))
        self.execute(parent,send_time,config,quotes)

    def poll(self,m,now,config,latest,prior):
        parent=m["client_order_id"]
        attempts=[load(row[0]) for row in prior]
        last=attempts[-1]
        records=[self.venue.lookup(a["order_remark"]) for a in attempts]
        if any(rec is None for rec in records):
            if latest["status"]!="UNKNOWN":
                self.emit(m,now,"UNKNOWN","LOOKUP_REQUIRED",qty=last["target"],children=latest["children"],
                          fills=latest["fills"],fee=D(latest["fee_cny"]))
            return
        current=records[-1]
        if ((latest["status"] in {"ACKED","UNKNOWN"} or len(latest["children"])<len(records)) and
                (not self.native or (current.get("order_sysid") and current["state"]!="REJECTED"))):
            submitted=dict(current if self.native else last,state="SUBMITTED")
            submitted.pop("fills",None)
            self.emit(m,now,"SUBMITTED",qty=last["target"],children=latest["children"][:len(records)-1]+[submitted],
                      fills=latest["fills"],fee=D(latest["fee_cny"]))
        is_buy=m["side"]=="BUY"
        stop=Path(config["stop_file"]).exists() and (m["urgency"]!="FORCE_EXIT" or not config.get("allow_protective_exit"))
        control=self.db.execute("select 1 from controls where parent=?",(parent,)).fetchone()
        operator_cancel = self.db.execute("select 1 from operator_cancel where remark=?",(last["order_remark"],)).fetchone()
        stop = stop or operator_cancel
        timeout=(now-clock(last["submitted_at"])).total_seconds()>=(10 if is_buy else 8)
        boundary=now.time()>=time(14,56,30) or time(11,29,50)<=now.time()<time(13)
        if current["state"] not in FINAL and (control or stop or timeout or boundary or now>=clock(m["expire_at"])):
            self.venue.cancel(last["order_remark"],now)
            current=records[-1]=self.venue.lookup(last["order_remark"])
        children=[{k:v for k,v in row.items() if k not in {"fills","cancel_extra"}} for row in records]
        fills=[f for row in records for f in row["fills"]]
        qty=sum(f["shares"] for f in fills)
        fee=sum((money(estimated_order_fee(config, sum(D(f["amount_cny"]) for f in row["fills"])))
                 for row in records if row["fills"]), D(0))
        update=dict(requested_shares=last["target"],children=children,fills=fills,fee_cny=str(fee))
        if current["state"] not in FINAL:
            if qty and (qty!=latest["filled_shares"] or latest["status"]!="PARTIAL_FILLED"):
                self.emit(m,now,"PARTIAL_FILLED",qty=last["target"],children=children,fills=fills,fee=fee)
            return
        self.db.execute("update children set confirmed=1 where parent=? and n=?",(parent,len(prior)))
        if (current["state"] not in {"REJECTED","EXPIRED"} and qty<last["target"] and m["urgency"]=="FORCE_EXIT" and len(prior)<6 and not
                (control or stop or boundary or now>=clock(m["expire_at"]) or operator_link.reason(self.db,self.operator_order(m)))):
            self.emit(m,now,"PARTIAL_FILLED" if qty else "SUBMITTED","REPRICE",qty=last["target"],
                      children=children,fills=fills,fee=fee)
        else:
            self.finalize(m,now,update,current.get("reason_code") or "VENUE_CONFIRMED")

    def finalize(self,m,now,summary,reason):
        fills=summary["fills"]
        qty=sum(f["shares"] for f in fills)
        amount=sum((D(f["amount_cny"]) for f in fills),D(0))
        fee=D(summary["fee_cny"])
        buy=m["side"]=="BUY"
        if qty:
            row=self.db.execute("select version,total,sellable from holdings where symbol=?",(m["symbol"],)).fetchone()
            ver,total,can_sell=row or (0,0,0)
            self.db.execute("insert or replace into holdings values(?,?,?,?,?)",(m["symbol"],ver+1,
                total+(qty if buy else -qty),can_sell if buy else can_sell-qty,m["cycle_id"]))
            cash=D(self.db.execute("select cash from balance").fetchone()[0])
            self.db.execute("update balance set cash=?",(str(cash+( -amount if buy else amount)-fee),))
            if buy:
                self.db.execute("insert into unsettled values(?,?,?,?)",(m["client_order_id"],m["symbol"],m["trade_date"],qty))
        if buy:
            self.db.execute("update attempts set budget=? where parent=?",(str(amount+fee),m["client_order_id"]))
        target=summary["requested_shares"]
        empty_state = summary["children"][-1]["state"] if summary["children"] else "CANCELLED"
        if empty_state not in {"REJECTED","EXPIRED","CANCELLED"}:
            empty_state="CANCELLED"
        self.emit(m,now,"FILLED" if qty==target and qty else "PARTIAL_CANCELLED" if qty else empty_state,
                  reason,qty=target,children=summary["children"],fills=fills,fee=fee)

    def unlock(self,now,config):
        today = now.date().isoformat()
        if today in config["trading_days"]:
            for parent,code,qty in self.db.execute("select parent,symbol,qty from unsettled where day<?",(today,)).fetchall():
                self.db.execute("update holdings set sellable=sellable+? where symbol=?",(qty,code))
                self.db.execute("delete from unsettled where parent=?",(parent,))

    def run_once(self, files, now, config, quotes, *, bounded=False):
        with self.db:
            self.db.execute("begin immediate")
            self.unlock(now,config)
        controls_pending = False
        for queue in ("control","pending"):
            names = files.list(queue)
            start = bisect_right(names,self.scan_after.get(queue,"")) if bounded else 0
            if start == len(names):
                start = 0
            limit = min(start + 8,len(names)) if bounded else len(names)
            deadline = monotonic() + 0.45
            for i in range(start,limit):
                name = names[i]
                raw=files.read(queue,name)
                try:
                    self.ingest(queue,name,raw,self.decision_time(now))
                except (ValueError,KeyError,TypeError) as exc:
                    with self.db:
                        self.db.execute("insert or ignore into quarantine values(?,?,?,?)",
                                       (queue,name,digest(raw),type(exc).__name__))
                self.scan_after[queue] = name if i + 1 < len(names) else ""
                if bounded and (i + 1 == limit or monotonic() >= deadline):
                    controls_pending = controls_pending or (queue == "control" and i + 1 < len(names))
                    break
            if controls_pending:
                break
        for (parent,) in self.db.execute("""select id from parents where not exists(
                select 1 from events where parent=parents.id and json_extract(cast(raw as text),'$.is_final')=1)
                and not exists(select 1 from quarantine where queue='pending' and name=parents.id||'.json')
                order by rowid""").fetchall():
            if controls_pending and not self.db.execute(
                    "select 1 from children where parent=? and confirmed=0",(parent,)).fetchone():
                continue
            self.execute(parent,now,config,quotes)
        rows=self.db.execute("""select e.rowid,e.parent,e.rev,e.raw from events e left join delivered d
            on e.parent=d.parent and e.rev=d.rev where d.rev is null and e.rowid>?
            order by e.rowid limit ?""",(self.receipt_after if bounded else 0,4 if bounded else -1)).fetchall()
        if not rows:
            self.receipt_after = 0
        deadline = monotonic() + 0.45
        for rowid,parent,rev,raw in rows:
            name = f"{parent}__r{rev}.json"
            try:
                require(files.read("receipts_archive",name)==raw,"archived receipt conflict")
                event=load(raw)
                with self.db:
                    if event.get("is_final") and event["filled_shares"]:
                        order=load(self.db.execute("select raw from parents where id=?",(parent,)).fetchone()[0])
                        self.db.execute("""insert into confirmed_versions values(?,?)
                            on conflict(symbol) do update set version=max(version,excluded.version)""",
                            (order["symbol"],order["position_version"]+1))
                    self.db.execute("insert or ignore into delivered values(?,?)",(parent,rev))
            except FileNotFoundError:
                files.publish("receipts",name,raw)
            self.receipt_after = rowid
            if bounded and monotonic() >= deadline:
                break
