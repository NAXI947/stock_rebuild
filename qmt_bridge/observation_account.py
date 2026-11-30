"""Causal reconciliation for isolated, receipt-only accounts. No venue or fills."""
from .observation import check_model, expected, micros
from .protocol import clock, dump, integer, load, require
from .server import Account


class PendingProof(Exception):
    """A snapshot arrived before the immutable model proof or terminal receipt."""


class ObservationAccount(Account):
    def __init__(self, conn, scope, opening_cash=None):
        require(tuple(scope[:2]) == ("test","dry_run") and scope[2].startswith("observe-"), "receipt-only scope")
        super().__init__(conn,scope,opening_cash)
        conn.execute("""create table if not exists qmt_observe_proof(
                     scope text, parent text, after_seq bigint not null, raw bytea not null,
                     arrived_us bigint not null, saved_us bigint not null, primary key(scope,parent),
                     foreign key(scope,parent) references qmt_parent)""")

        conn.execute("""create table if not exists qmt_observe_wait(scope text, seq bigint,
                     first_us bigint not null, primary key(scope,seq))""")

    def collect_proofs(self, files):
        for name in files.list("model_receipts"):
            raw = files.read("model_receipts",name)
            arrived = (files.root/"model_receipts"/name).stat().st_ctime_ns//1000
            proof = load(raw)
            parent = proof["model"]["client_order_id"]
            require(name == parent+".json" and proof["kind"]=="QMT_MODEL_OBSERVED","model proof identity")
            with self.conn.transaction():
                self.lock()
                row = self.conn.execute("select raw from qmt_parent where scope=%s and id=%s",(self.key,parent)).fetchone()
                require(row is not None,"unknown observation parent")
                order = bytes(row[0])
                check_model(order,proof["model"],self.scope,self.scope[2])
                require(proof["windows"]==expected(order),"Windows proof mismatch")
                seq = integer(proof["visible_after_seq"])
                self.conn.execute("""insert into qmt_observe_proof values(%s,%s,%s,%s,%s,%s)
                    on conflict do nothing""",(self.key,parent,seq,raw,arrived,micros()))
                saved=self.conn.execute("select raw from qmt_observe_proof where scope=%s and parent=%s",
                                        (self.key,parent)).fetchone()[0]
                require(bytes(saved)==raw,"observation proof conflict")
            files.archive("model_receipts",name,raw)

    def reconciliation_rows(self, now, snap):
        rows=super().reconciliation_rows(now,snap)
        boundaries=dict(self.conn.execute("select parent,after_seq from qmt_observe_proof where scope=%s",(self.key,)))
        comparable=[]
        for parent,revision,terminal,event in rows:
            if event:
                e=load(bytes(event))
                require(not e["children"] and not e["fills"] and e["filled_shares"]==0 and
                        e["fee_cny"] in ("0.00","0"),"economic activity in receipt-only ledger")
            boundary=boundaries.get(parent)
            if boundary is None or terminal is None:
                raise PendingProof(parent)
            if snap["sequence"]>boundary:
                comparable.append((parent,revision,terminal,event))
        return comparable

    def reconcile(self,now,*,acknowledge=False,sample=None,operator=None):
        with self.conn.transaction():
            _,raw,_,latest=self.lock()
            if sample is not None and not acknowledge and latest>sample["sequence"]:
                newest=load(bytes(raw))
                # Only newer authenticated progress can establish that a healthy old sample was delayed in transit.
                if clock(newest["reported_at"])>=clock(sample["reported_at"]) and self.healthy(newest,now,reconciliation=True):
                    now=clock(sample["reported_at"])
            try:
                return super().reconcile(now,acknowledge=acknowledge,sample=sample,operator=operator)
            except PendingProof:
                if sample is None or acknowledge:
                    return False
                key=(self.key,sample["sequence"])
                first=self.conn.execute("""insert into qmt_observe_wait values(%s,%s,%s)
                    on conflict(scope,seq) do update set first_us=qmt_observe_wait.first_us returning first_us""",
                    (*key,micros())).fetchone()[0]
                if micros()-first>=30_000_000:
                    self.conn.execute("""insert into qmt_recon_result(scope,seq,passed,checked_at,differences)
                        values(%s,%s,false,%s,%s::jsonb) on conflict do nothing""",
                        (*key,now,'[{"code":"OBSERVATION_PROOF_TIMEOUT"}]'))
                    self.conn.execute("update qmt_account set halted=true where scope=%s",(self.key,))
                return False
