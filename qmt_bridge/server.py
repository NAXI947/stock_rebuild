"""PostgreSQL authority for one bridge account. All money postings use Decimal."""
from datetime import timedelta
from decimal import Decimal as D

from .protocol import ACTIVE, FINAL, SYMBOL, clock, dump, load, require, validate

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
alter table qmt_recon_result add column if not exists differences jsonb;
create table if not exists qmt_release_log(scope text,seq bigint,operator text not null,logged_at timestamptz default now());
alter table qmt_parent add column if not exists authorization_seq bigint not null default 1;
create unique index if not exists qmt_authorized_source on qmt_parent(scope,source,day,authorization_seq);
"""

class AdmissionDeferred(ValueError):
    pass


def admit(ok, reason):
    if not ok:
        raise AdmissionDeferred(reason)


def order_differences(receipts, reported, *, legacy_paper=False):
    """Match one account's broker orders to the latest applied child states."""
    differences = []
    expected = []
    for receipt in receipts:
        filled = {}
        for fill in receipt["fills"]:
            attempt = fill["attempt_id"]
            filled[attempt] = filled.get(attempt, 0) + fill["shares"]
        for child in receipt["children"]:
            expected.append(dict(child, symbol=receipt["symbol"], side=receipt["side"],
                                 side_recorded="side" in child, filled_shares=filled.get(child["attempt_id"], 0)))
            if child.get("side", receipt["side"]) != receipt["side"]:
                differences.append(dict(code="RECEIPT_SIDE_CONFLICT", parent=receipt["client_order_id"],
                                        attempt=child["attempt_id"]))
            if child.get("symbol", receipt["symbol"]) != receipt["symbol"]:
                differences.append(dict(code="RECEIPT_SYMBOL_CONFLICT", parent=receipt["client_order_id"],
                                        attempt=child["attempt_id"]))

    def index(rows, source):
        aliases = {}
        seen = set()
        for n, row in enumerate(rows):
            ref = row.get("order_remark") or row.get("order_id") or row.get("order_sysid")
            symbol = row.get("symbol")
            if symbol is not None and (not isinstance(symbol, str) or not SYMBOL.fullmatch(symbol)):
                differences.append(dict(code="INVALID_ORDER_SYMBOL", source=source, ref=ref))
            for field in ("order_remark", "order_id", "order_sysid"):
                value = row.get(field)
                if value is None or value == "":
                    continue
                if (not isinstance(value, (str, int)) or isinstance(value, bool)
                        or not str(value).strip() or (type(value) is int and field == "order_remark")):
                    differences.append(dict(code="INVALID_ORDER_ID", source=source, ref=ref, field=field))
                    continue
                key = field, str(value)
                aliases.setdefault(key, set()).add(n)
                market = symbol[-2:] if field == "order_sysid" and isinstance(symbol, str) else None
                if (key, market) in seen:
                    code = "DUPLICATE_ORDER_REMARK" if field == "order_remark" else "DUPLICATE_ORDER_ID"
                    differences.append(dict(code=code, source=source, ref=ref, field=field))
                seen.add((key, market))
            version = row.get("order_record_version")
            if version is not None and (type(version) is not int or version != 2):
                differences.append(dict(code="UNSUPPORTED_ORDER_RECORD_VERSION", source=source, ref=ref))
            if version == 2 and (row.get("side") not in ("BUY", "SELL") or not row.get("side_recorded", True)):
                differences.append(dict(code="MISSING_ORDER_SIDE", source=source, ref=ref))
            if version == 2 and source == "venue" and "filled_shares" not in row:
                differences.append(dict(code="MISSING_ORDER_FILL_QUANTITY", source=source, ref=ref))
            state = row.get("state")
            if not isinstance(state, str) or state not in ACTIVE | FINAL | {"PENDING_SEND", "CANCEL_PENDING"}:
                differences.append(dict(code="INVALID_ORDER_STATE", source=source, ref=ref))
            qty = row.get("submitted_shares")
            if type(qty) is not int or qty <= 0:
                differences.append(dict(code="INVALID_ORDER_QUANTITY", source=source, ref=ref))
            elif "filled_shares" in row:
                filled = row["filled_shares"]
                if (type(filled) is not int or not 0 <= filled <= qty or (state == "FILLED" and filled != qty)
                        or (state in ("REJECTED", "CANCELLED", "EXPIRED") and filled != 0)
                        or (state in ("PARTIAL_FILLED", "PARTIAL_CANCELLED") and not 0 < filled < qty)):
                    differences.append(dict(code="INVALID_ORDER_FILL_QUANTITY", source=source, ref=ref))
        return aliases

    aliases = index(expected, "ledger")
    index(reported, "venue")
    matched = set()
    for row in reported:
        remark = row.get("order_remark")
        ref = remark or row.get("order_id") or row.get("order_sysid")
        matches = []
        broker_matches = set()
        for field in ("order_remark", "order_id", "order_sysid"):
            value = row.get(field)
            if value is None or value == "":
                continue
            hits = aliases.get((field, str(value)), set())
            if field == "order_sysid" and isinstance(row.get("symbol"), str):
                hits = {n for n in hits if expected[n]["symbol"][-2:] == row["symbol"][-2:]}
            if hits:
                matches.append(hits)
                if field != "order_remark":
                    broker_matches.update(hits)
        if not matches:
            detail = dict(code="UNMATCHED_VENUE_ORDER", state=row.get("state"))
            if remark:
                detail["remark"] = remark
            else:
                detail.update(order_id=row.get("order_id"), order_sysid=row.get("order_sysid"))
            differences.append(detail)
            continue
        candidates = set.intersection(*matches)
        if len(candidates) != 1:
            differences.append(dict(code="AMBIGUOUS_ORDER_IDENTITY", ref=ref))
            continue
        n = next(iter(candidates))
        if n in matched:
            differences.append(dict(code="REPEATED_VENUE_ORDER", ref=ref))
        matched.add(n)
        if n not in broker_matches:
            differences.append(dict(code="NO_MATCHING_BROKER_ID", ref=ref))
        wanted = expected[n]
        # Older children may lack symbol or side. A single unambiguous
        # broker-ID match still establishes ownership; never use attempt_id
        # (local to a parent) or a missing field to infer a second match.
        fields = ["state", "submitted_shares"]
        if not legacy_paper or wanted["side_recorded"] or wanted.get("order_record_version") or "side" in row:
            fields.append("side")
        fields.extend(k for k in ("symbol", "attempt_id", "filled_shares") if k in row)
        for field in fields:
            a, b = wanted.get(field), row.get(field)
            if a != b or type(a) is not type(b):
                differences.append(dict(code="ORDER_FIELD_MISMATCH", ref=ref, field=field,
                                        expected=a, observed=b))
        for field in ("order_id", "order_sysid", "order_remark"):
            a, b = wanted.get(field), row.get(field)
            if a not in (None, "") and b not in (None, "") and str(a) != str(b):
                differences.append(dict(code="ORDER_FIELD_MISMATCH", ref=ref, field=field,
                                        expected=a, observed=b))
    for n, row in enumerate(expected):
        if n not in matched:
            differences.append(dict(code="MISSING_VENUE_ORDER", remark=row.get("order_remark"),
                                    order_id=row.get("order_id"), state=row["state"]))
    return differences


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
                proof = dump(m)
                inserted = self.conn.execute("insert into qmt_recon values(%s,%s,%s) on conflict do nothing",
                                             (self.key,m["sequence"],proof))
                if not inserted.rowcount:
                    saved = self.conn.execute("select raw from qmt_recon where scope=%s and seq=%s",
                                              (self.key,m["sequence"])).fetchone()[0]
                    require(bytes(saved) == proof, "conflicting reconciliation heartbeat")
            if m["sequence"] == seq and old:
                require(bytes(old)==dump(m),"conflicting heartbeat")
            if m["sequence"]>seq:
                self.conn.execute("update qmt_account set hb=%s,snapshot=%s where scope=%s",
                                  (m["sequence"],dump(m),self.key))
        return self.healthy(m,now)

    @staticmethod
    def healthy(m,now,*,reconciliation=False):
        return m["account_query_ok"] and m["qmt_connected"] and (not m["kill_switch_active"] or
            (reconciliation and m.get("request_link_state") == "STOPPED" and m.get("external_stop_active") is False)) and all(
            0<=(now-clock(m[k])).total_seconds()<=30 for k in ("reported_at","executor_progress_at","snapshot_at"))

    def reconciliation_rows(self,now,snap):
        return self.conn.execute("""select p.id,p.rev,p.terminal,e.raw
                    from qmt_parent p left join qmt_event e on e.scope=p.scope and e.parent=p.id
                    and e.rev=coalesce(p.terminal,p.rev) and e.applied
                    where p.scope=%s and (p.day=%s or p.terminal is null)""",
                    (self.key,now.date())).fetchall()

    def reconcile(self, now, *, acknowledge=False, sample=None, operator=None):
        """Dedicated account comparison at a quiet, fully drained ledger watermark."""
        with self.conn.transaction():
            cash,raw,halted,_ = self.lock()
            snap = sample or (load(bytes(raw)) if raw else None)
            if acknowledge and sample is not None and (raw is None or bytes(raw) != dump(sample)):
                # An old clean window cannot release a later halt.
                return False
            differences = []
            if not snap or not self.healthy(snap, now, reconciliation=True):
                differences.append(dict(code="SNAPSHOT_UNHEALTHY"))
            else:
                proof = snap.get("reconciliation", {})
                if proof.get("trade_date") != now.date().isoformat():
                    differences.append(dict(code="RECONCILIATION_DATE"))
                if proof.get("orders_query_ok") is not True:
                    differences.append(dict(code="ORDERS_QUERY_UNAVAILABLE"))
                if proof.get("trades_query_ok") is not True:
                    differences.append(dict(code="TRADES_QUERY_UNAVAILABLE"))
                rows = self.reconciliation_rows(now,snap)
                revisions = {parent: rev for parent, rev, _, _ in rows}
                for parent, watermark in proof.get("receipt_watermarks", {}).items():
                    if revisions.get(parent, -1) < watermark:
                        differences.append(dict(code="RECEIPT_WATERMARK", parent=parent, revision=watermark))
                receipts = []
                for parent, rev, terminal, raw_event in rows:
                    if terminal is None:
                        differences.append(dict(code="UNSETTLED_PARENT", parent=parent))
                    if raw_event is not None:
                        receipt = load(bytes(raw_event))
                        receipts.append(receipt)
                        if (receipt["trade_date"] == now.date().isoformat()
                                and proof.get("receipt_watermarks", {}).get(parent, 0) < receipt["revision"]):
                            differences.append(dict(code="RECEIPT_WATERMARK_BEHIND", parent=parent,
                                                    revision=receipt["revision"]))
                    elif rev:
                        differences.append(dict(code="MISSING_ORDER_STATE", parent=parent, revision=rev))
                if proof.get("orders_query_ok") is True:
                    differences.extend(order_differences(receipts, proof["orders"], legacy_paper=self.scope[1] == "dry_run"))
                if proof.get("trades_query_ok") is True:
                    stored = self.conn.execute("select raw from qmt_fill where scope=%s and day=%s",
                                              (self.key,now.date())).fetchall()
                    if sorted(dump(load(bytes(r[0]))) for r in stored) != sorted(dump(f) for f in proof["trades"]):
                        differences.append(dict(code="TRADE_MISMATCH"))
                if abs(D(snap["total_asset"]) - (cash + sum(D(p["market_value"]) for p in snap["positions"]))) > D("5.00"):
                    differences.append(dict(code="TOTAL_ASSET_MISMATCH"))
                positions = self.conn.execute("select symbol,shares,bought_on from qmt_position where scope=%s and shares>0",
                                              (self.key,)).fetchall()
                expected = {code:(qty, qty if day and day < now.date() else 0) for code,qty,day in positions}
                observed = {p["symbol"]:(p["total_shares"],p["sellable_shares"]) for p in snap["positions"]}
                if observed != expected:
                    differences.append(dict(code="POSITION_MISMATCH"))
                if cash != D(snap["cash_available"]) or D(snap["cash_frozen"]) != 0:
                    differences.append(dict(code="CASH_MISMATCH"))
            good = not differences
            if snap and "reconciliation" in snap:
                # Keep the original failure for this immutable sample. A new
                # successful sample and an operator are needed to clear the halt.
                good = self.conn.execute("""insert into qmt_recon_result
                    (scope,seq,passed,checked_at,differences) values(%s,%s,%s,%s,%s::jsonb)
                    on conflict(scope,seq) do update set passed=qmt_recon_result.passed and excluded.passed,
                    checked_at=case when qmt_recon_result.passed then excluded.checked_at else qmt_recon_result.checked_at end,
                    differences=case when qmt_recon_result.passed then excluded.differences else qmt_recon_result.differences end
                    returning passed""", (self.key,snap["sequence"],good,now,dump(differences).decode())).fetchone()[0]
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
            mode = hb.get("request_link_state", None if self.scope[1]=="live" else "ACTIVE")
            if mode == "EXIT_ONLY":
                admit(m["side"] == "SELL", "LOCAL_PAUSED_NEW_BUY")
            else:
                admit(mode == "ACTIVE", "local request link disabled")
            if m["side"] == "BUY" and "buy_enabled_after" in hb:
                admit(clock(m.get("signal_at",m["created_at"])) > clock(hb["buy_enabled_after"]),"BEFORE_LINK_OPEN")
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
