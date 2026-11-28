"""PostgreSQL authority for one bridge account. All money postings use Decimal."""
from datetime import timedelta
from decimal import Decimal as D

from .protocol import FINAL, clock, digest, dump, load, require, validate

DDL = """
create table if not exists qmt_account(
 scope text primary key,cash numeric(24,2) not null,opening_cash numeric(24,2) not null,
 hb bigint not null default 0,snapshot bytea,halted boolean not null default true);
create table if not exists qmt_position(
 scope text references qmt_account,symbol text,cycle text,version bigint not null default 0,
 shares bigint not null default 0,basis numeric(24,2) not null default 0,primary key(scope,symbol));
create table if not exists qmt_parent(
 scope text references qmt_account,id text,source text not null,day date not null,symbol text not null,
 raw bytea not null,amount_reserved numeric(24,2) not null,shares_reserved bigint not null,
 rev bigint not null default 0,terminal bigint,fee numeric(24,2) not null default 0,
 primary key(scope,id));
create unique index if not exists qmt_active_symbol on qmt_parent(scope,symbol) where terminal is null;
create table if not exists qmt_event(scope text,parent text,rev bigint,raw bytea not null,
 applied boolean not null default false, primary key(scope,parent,rev),
 foreign key(scope,parent) references qmt_parent);
create table if not exists qmt_fill(scope text,day date,market text,trade text,parent text not null,
 raw bytea not null,primary key(scope,day,market,trade));
create table if not exists qmt_fee(scope text,parent text,voucher text,amount numeric(24,2),
 primary key(scope,parent,voucher));
create table if not exists qmt_publish(scope text,queue text,name text,raw bytea not null,
 confirmed boolean not null default false,primary key(scope,queue,name));
create table if not exists qmt_recon(scope text,seq bigint,raw bytea not null,
 primary key(scope,seq));
alter table qmt_position add column if not exists bought_on date;
create table if not exists qmt_fault(scope text,reason text,first_at timestamptz default now(),
 primary key(scope,reason));
create table if not exists qmt_recon_result(scope text,seq bigint,passed boolean not null,checked_at timestamptz not null,
 primary key(scope,seq));
create table if not exists qmt_release_log(scope text,seq bigint,operator text not null,logged_at timestamptz default now());
alter table qmt_parent add column if not exists authorization_seq bigint not null default 1;
create unique index if not exists qmt_authorized_source on qmt_parent(scope,source,day,authorization_seq);
"""

class AdmissionDeferred(ValueError):
    pass


def admit(ok, reason):
    if not ok:
        raise AdmissionDeferred(reason)


class Account:
    def __init__(self, conn, scope, opening_cash=None):
        self.conn = conn
        self.scope = tuple(scope)
        self.key = "/".join(scope)
        if opening_cash is None:
            return
        with conn.transaction():
            conn.execute(DDL)
            conn.execute("insert into qmt_account(scope,cash,opening_cash) values(%s,%s,%s) on conflict do nothing",
                         (self.key,opening_cash,opening_cash))
            require(conn.execute("select opening_cash from qmt_account where scope=%s",(self.key,)).fetchone()[0]
                    ==D(opening_cash),"opening configuration changed")

    def lock(self):
        return self.conn.execute("select cash,snapshot,halted,hb from qmt_account where scope=%s for update",
                                 (self.key,)).fetchone()

    def heartbeat(self,m,now):
        validate("heartbeat",m,self.scope)
        with self.conn.transaction():
            _,old,halted,seq = self.lock()
            if "reconciliation" in m:
                self.conn.execute("insert into qmt_recon values(%s,%s,%s) on conflict do nothing",
                                  (self.key,m["sequence"],dump(m)))
            if m["sequence"] == seq and old:
                require(bytes(old)==dump(m),"conflicting heartbeat")
            if m["sequence"]>seq:
                self.conn.execute("update qmt_account set hb=%s,snapshot=%s where scope=%s",
                                  (m["sequence"],dump(m),self.key))
        return self.healthy(m,now)

    @staticmethod
    def healthy(m,now):
        return m["account_query_ok"] and m["qmt_connected"] and not m["kill_switch_active"] and all(
            0<=(now-clock(m[k])).total_seconds()<=30 for k in ("reported_at","executor_progress_at","snapshot_at"))

    def reconcile(self, now, *, acknowledge=False, sample=None, operator=None):
        """Dedicated account comparison at a quiet, fully drained ledger watermark."""
        with self.conn.transaction():
            cash,raw,halted,_ = self.lock()
            snap = sample or (load(bytes(raw)) if raw else None)
            good = bool(snap and self.healthy(snap,now))
            active = self.conn.execute("select count(*) from qmt_parent where scope=%s and terminal is null",
                                       (self.key,)).fetchone()[0]
            if snap and good:
                rows = self.conn.execute("select symbol,shares,bought_on from qmt_position where scope=%s and shares>0",
                                         (self.key,)).fetchall()
                proof=snap.get("reconciliation",{})
                caught_up=all(self.conn.execute("select 1 from qmt_parent where scope=%s and id=%s and rev>=%s",
                              (self.key,k,v)).fetchone() for k,v in proof.get("receipt_watermarks",{}).items())
                stored=self.conn.execute("select raw from qmt_fill where scope=%s and day=%s",
                                         (self.key,now.date())).fetchall()
                trades=sorted(dump(load(bytes(r[0]))) for r in stored)
                good = (not active and proof.get("orders_query_ok") is True and proof.get("trades_query_ok") is True
                        and caught_up and proof.get("trade_date")==now.date().isoformat()
                        and trades==sorted(dump(f) for f in proof.get("trades",[]))
                        and D(snap["total_asset"])==cash+sum(D(p["market_value"]) for p in snap["positions"])
                        and {code:(qty,qty if day and day<now.date() else 0) for code,qty,day in rows}
                        =={p["symbol"]:(p["total_shares"],p["sellable_shares"]) for p in snap["positions"]}
                        and cash==D(snap["cash_available"]) and D(snap["cash_frozen"])==0)
            if snap and "reconciliation" in snap:
                self.conn.execute("""insert into qmt_recon_result values(%s,%s,%s,%s) on conflict(scope,seq)
                    do update set passed=excluded.passed,checked_at=excluded.checked_at""",
                    (self.key,snap["sequence"],good,now))
            if good and acknowledge:
                require(isinstance(operator,str) and operator.strip(),"operator required for reconciliation release")
                self.conn.execute("insert into qmt_release_log(scope,seq,operator) values(%s,%s,%s)",
                                  (self.key,snap["sequence"],operator))
            if not good or acknowledge:
                self.conn.execute("update qmt_account set halted=%s where scope=%s",(not good,self.key))
            return good

    def authorize(self,m,now):
        name = validate("pending",m,self.scope)
        raw = dump(m)
        parent,code = m["client_order_id"],m["symbol"]
        with self.conn.transaction():
            cash,snapshot,halted,_ = self.lock()
            existing = self.conn.execute("select raw from qmt_parent where scope=%s and id=%s",
                                         (self.key,parent)).fetchone()
            if existing:
                require(bytes(existing[0])==raw,"parent id conflict")
                return
            require(clock(m["created_at"])<=now<clock(m["expire_at"]),"out-of-window authorization")
            hb = load(bytes(snapshot)) if snapshot else None
            admit(hb and self.healthy(hb,now),"stale bridge")
            admit(hb.get("request_link_state",None if self.scope[1]=="live" else "ACTIVE")=="ACTIVE","local request link disabled")
            admit(not self.conn.execute("select 1 from qmt_parent where scope=%s and symbol=%s and terminal is null",
                  (self.key,code)).fetchone(),"symbol has outstanding authorization")
            self.conn.execute("insert into qmt_position(scope,symbol,cycle) values(%s,%s,%s) on conflict do nothing",
                              (self.key,code,m["cycle_id"]))
            cycle,version,qty = self.conn.execute(
                "select cycle,version,shares from qmt_position where scope=%s and symbol=%s",
                (self.key,code)).fetchone()
            admit(m["position_version"]==version==hb["position_versions"].get(code,0),"stale position authorization")
            buy = m["side"]=="BUY"
            amount = D(m["target_amount_cny"]) if buy else D(0)
            if buy:
                held = self.conn.execute("select coalesce(sum(amount_reserved),0) from qmt_parent where scope=%s",
                                         (self.key,)).fetchone()[0]
                admit(not halted and qty==0 and amount<=cash-held,"entry unavailable")
            else:
                admit(cycle==m["cycle_id"] and m["target_shares"]<=qty,"unauthorized sell quantity")
            batch=self.conn.execute("""select coalesce(max(authorization_seq),0)+1 from qmt_parent
                where scope=%s and source=%s and day=%s""",(self.key,m["source_order_id"],m["trade_date"])).fetchone()[0]
            self.conn.execute("""insert into qmt_parent(scope,id,source,day,symbol,raw,amount_reserved,shares_reserved,authorization_seq)
                values(%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                (self.key,parent,m["source_order_id"],m["trade_date"],code,raw,amount,0 if buy else m["target_shares"],batch))
            self.conn.execute("insert into qmt_publish values(%s,'pending',%s,%s,false)",(self.key,name,raw))

    def cancel(self,m):
        name = validate("control",m,self.scope)
        with self.conn.transaction():
            self.lock()
            require(self.conn.execute("select 1 from qmt_parent where scope=%s and id=%s",
                    (self.key,m["client_order_id"])).fetchone(),"unknown cancellation")
            self.conn.execute("insert into qmt_publish values(%s,'control',%s,%s,false) on conflict do nothing",
                              (self.key,name,dump(m)))
            existing=self.conn.execute("select raw from qmt_publish where scope=%s and queue='control' and name=%s",
                                       (self.key,name)).fetchone()
            require(bytes(existing[0])==dump(m),"control conflict")

    def publish(self, files):
        with self.conn.transaction():
            rows=self.conn.execute("select queue,name,raw from qmt_publish where scope=%s and not confirmed",
                                   (self.key,)).fetchall()
        for queue,name,raw in rows:
            files.publish(queue,name,bytes(raw))

    def receive(self,raw,project=None):
        e = load(raw)
        name = validate("receipts",e,self.scope)
        parent,rev = e["client_order_id"],e["revision"]
        with self.conn.transaction():
            self.lock()
            record = self.conn.execute("select raw,rev from qmt_parent where scope=%s and id=%s",
                                       (self.key,parent)).fetchone()
            require(record is not None,"unknown parent")
            order,last = load(bytes(record[0])),record[1]
            self.conn.execute("insert into qmt_event(scope,parent,rev,raw) values(%s,%s,%s,%s) on conflict do nothing",
                              (self.key,parent,rev,raw))
            saved = self.conn.execute("select raw from qmt_event where scope=%s and parent=%s and rev=%s",
                                      (self.key,parent,rev)).fetchone()
            require(bytes(saved[0])==raw,"conflicting receipt")
            rows = self.conn.execute("select rev,raw from qmt_event where scope=%s and parent=%s and rev>%s order by rev",
                                     (self.key,parent,last)).fetchall()
            for n,body in rows:
                if n!=last+1:
                    break
                event = load(bytes(body))
                changed = self.apply(order,event)
                if project is not None and changed is not False:
                    project(order,event)
                self.conn.execute("update qmt_event set applied=true where scope=%s and parent=%s and rev=%s",
                                  (self.key,parent,n))
                self.conn.execute("update qmt_parent set rev=%s where scope=%s and id=%s",(n,self.key,parent))
                last=n
        return rev<=last

    def apply(self,order,e):
        parent,code = order["client_order_id"],order["symbol"]
        pk=(self.key,parent)
        terminal,fee=self.conn.execute("select terminal,fee from qmt_parent where scope=%s and id=%s",pk).fetchone()
        require(e["trade_date"]==order["trade_date"],"trade date mismatch")
        if e["event_type"]=="FEE_ADJUSTMENT":
            require(terminal==e["settled_revision"],"unknown settlement")
            actual=D(e["fee_cny"])
            inserted=self.conn.execute("insert into qmt_fee values(%s,%s,%s,%s) on conflict do nothing",
                                       (*pk,e["voucher_id"],actual)).rowcount
            if not inserted:
                same=self.conn.execute("select amount from qmt_fee where scope=%s and parent=%s and voucher=%s",
                                       (*pk,e["voucher_id"])).fetchone()[0]
                require(same==actual,"conflicting fee voucher")
                return False
            self.conn.execute("update qmt_account set cash=cash-%s where scope=%s",(actual-fee,self.key))
            if order["side"]=="BUY":
                shares,cycle=self.conn.execute("select shares,cycle from qmt_position where scope=%s and symbol=%s",
                                               (self.key,code)).fetchone()
                final=self.conn.execute("select raw from qmt_event where scope=%s and parent=%s and rev=%s",
                                        (*pk,terminal)).fetchone()
                filled=load(bytes(final[0]))["filled_shares"]
                if shares and cycle==order["cycle_id"] and filled:
                    part=((actual-fee)*shares/filled).quantize(D(".01"))
                    self.conn.execute("update qmt_position set basis=basis+%s where scope=%s and symbol=%s",
                                      (part,self.key,code))
            self.conn.execute("update qmt_parent set fee=%s where scope=%s and id=%s",(actual,*pk))
            return
        require(terminal is None and (e["symbol"],e["side"])==(code,order["side"]),"receipt mismatch")
        require(e["requested_shares"]<=order["target_shares"],"authorization exceeded")
        if e["revision"]==1:
            require(e["status"]=="ACKED","missing initial acknowledgement")
        for f in e["fills"]:
            fk=(self.key,e["trade_date"],f["market"],f["traded_id"])
            self.conn.execute("insert into qmt_fill values(%s,%s,%s,%s,%s,%s) on conflict do nothing",
                              (*fk,parent,dump(f)))
            actual=self.conn.execute("select parent,raw from qmt_fill where scope=%s and day=%s and market=%s and trade=%s",
                                     fk).fetchone()
            require(actual[0]==parent and bytes(actual[1])==dump(f),"conflicting broker fill")
        count=self.conn.execute("select count(*) from qmt_fill where scope=%s and parent=%s",pk).fetchone()[0]
        require(count==len(e["fills"]),"cumulative fills regressed")
        self.conn.execute("update qmt_publish set confirmed=true where scope=%s and queue='pending' and name=%s",
                          (self.key,parent+".json"))
        if not e["is_final"]:
            return
        self.conn.execute("""update qmt_publish set confirmed=true where scope=%s and queue='control'
            and convert_from(raw,'UTF8')::jsonb->>'client_order_id'=%s""",pk)
        qty,amount,fee=e["filled_shares"],D(e["filled_amount_cny"]),D(e["fee_cny"])
        buy=order["side"]=="BUY"
        if qty:
            delta=-amount-fee if buy else amount-fee
            self.conn.execute("update qmt_account set cash=cash+%s where scope=%s",(delta,self.key))
            shares,basis=self.conn.execute("select shares,basis from qmt_position where scope=%s and symbol=%s",
                                           (self.key,code)).fetchone()
            require(buy or qty<=shares,"sell exceeds strategy holdings")
            cost=basis+amount+fee if buy else (basis*(shares-qty)/shares).quantize(D(".01"))
            self.conn.execute("update qmt_position set cycle=%s,version=version+1,shares=%s,basis=%s where scope=%s and symbol=%s",
                              (order["cycle_id"],shares+(qty if buy else -qty),cost,self.key,code))
            if buy:
                self.conn.execute("update qmt_position set bought_on=%s where scope=%s and symbol=%s",
                                  (order["trade_date"],self.key,code))
            if buy and amount+fee>D(order["target_amount_cny"]):
                self.conn.execute("update qmt_account set halted=true where scope=%s",(self.key,))
        self.conn.execute("update qmt_parent set terminal=%s,fee=%s,amount_reserved=0,shares_reserved=0 where scope=%s and id=%s",
                          (e["revision"],fee,*pk))
