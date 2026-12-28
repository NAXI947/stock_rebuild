"""Single worker module control. No database transaction spans a supplier or QQ call."""
from contextlib import contextmanager
from datetime import datetime, time
import json
import os
from threading import Lock
from uuid import uuid4

from modules.stock_penetration import PenetrationSwitches, dual_service
from modules.stock_penetration.exit_thresholds import apply_due
from . import module_policies as mp
from .module_policies import PEN, DUAL, NEWS, QQ, KEYS
from .ledger import encode, fingerprint
from .simulator import CHINA
from .stage2.discovery import news_discovery_mode


def lane(cfg,ready):
    return "INFRA_UNAVAILABLE" if not ready else "ACTIVE" if mp.active(cfg) else "STOPPED"


def seed(key):
    if key==PEN:
        from dataclasses import asdict
        return asdict(PenetrationSwitches.from_env())
    if key==DUAL:
        mode,exp = dual_service.config()
        return dict(mode=mode,experiment=exp.split(":",1)[1])
    if key==NEWS:
        return dict(mode=news_discovery_mode())
    return dict(enabled=os.getenv("ENABLE_QQ_PUSH","false").lower()=="true")


def clear_qq(c,ns):
    c.execute("""UPDATE outbox SET state='FAILED',error_code=CASE WHEN state='SENDING'
        THEN 'DeliveryUncertain' ELSE 'SKIPPED_BY_POLICY' END,lease_token=NULL,lease_until=NULL
        WHERE ns=%s AND target='octop' AND state IN ('PENDING','SENDING')""",(ns,))


def bootstrap(c,ns,ready,boot):
    mp.lock(c,ns)
    row=c.execute("SELECT strategy_revision FROM module_bootstrap WHERE ns=%s",(ns,)).fetchone()
    if not row:
        acct=None
        if c.execute("SELECT to_regclass('v22_accounts')").fetchone()[0]:
            acct=c.execute("SELECT body->'strategy_revision' FROM v22_accounts WHERE ns=%s",(ns,)).fetchone()
        revision=mp._json(acct[0]) if acct and acct[0] else json.loads(os.environ.get("MODEL_STRATEGY_REVISION_CONFIG") or "null")
        c.execute("INSERT INTO module_bootstrap(ns,strategy_revision) VALUES(%s,%s)",(ns,encode(revision)))
    else:
        revision=mp._json(row[0])
    for k in KEYS:
        if not c.execute("SELECT 1 FROM module_runtime_policies WHERE ns=%s AND module_key=%s",(ns,k)).fetchone():
            cfg=seed(k)
            digest=fingerprint(cfg)
            c.execute("""INSERT INTO module_runtime_policies(ns,module_key,version,status,apply_mode,
                config,digest,preview_id,reason,operator,applied_at) VALUES(%s,%s,0,'APPLIED','IMMEDIATE',
                %s,%s,%s,'initial configuration','worker',clock_timestamp())""",(ns,k,encode(cfg),digest,digest))
            if k==QQ and not cfg["enabled"]:
                clear_qq(c,ns)
        cfg=mp.current(c,ns,k)[1]
        if k==QQ:
            c.execute("UPDATE module_bootstrap SET qq_enabled=%s WHERE ns=%s",(cfg["enabled"],ns))
        c.execute("""INSERT INTO module_lane_state(ns,module_key,worker_boot_id,ready,lane_state)
            VALUES(%s,%s,%s,%s,%s) ON CONFLICT(ns,module_key) DO UPDATE SET worker_boot_id=excluded.worker_boot_id,
            ready=excluded.ready,lane_state=excluded.lane_state,busy_since=NULL,heartbeat=clock_timestamp()""",
            (ns,k,boot,ready[k],lane(cfg,ready[k])))
    return revision


def complete(c,ns,k,row,boot,state,error=None):
    """Called under the namespace lock. A late result never replaces the original receipt."""
    v,attempt=row["version"],row["attempt_id"]
    match=c.execute("""SELECT 1 FROM module_runtime_policies p JOIN module_lane_state s USING(ns,module_key)
        WHERE p.ns=%s AND p.module_key=%s AND p.version=%s AND p.attempt_id=%s AND p.status='PENDING_ACK'
        AND p.claimed_by=s.worker_boot_id AND s.worker_boot_id=%s AND p.lease_until>clock_timestamp() FOR UPDATE OF p""",(ns,k,v,attempt,boot)).fetchone()
    if not match:
        c.execute("""INSERT INTO module_late_results(ns,module_key,version,attempt_id,worker_boot_id)
            VALUES(%s,%s,%s,%s,%s)""",(ns,k,v,attempt,boot))
        return False
    outcome="ACK_FAILED" if error else "APPLIED"
    if not error:
        if k==QQ:
            c.execute("""UPDATE module_bootstrap SET qq_enabled=%s,qq_changed=clock_timestamp() WHERE ns=%s""",
                      (row["config"]["enabled"],ns))
            if not row["config"]["enabled"]:
                clear_qq(c,ns)
        c.execute("""UPDATE module_runtime_policies SET status='SUPERSEDED'
            WHERE ns=%s AND module_key=%s AND status='APPLIED'""",(ns,k))
    c.execute("""UPDATE module_runtime_policies SET status=%s,lease_until=NULL,
        applied_at=CASE WHEN %s::text='APPLIED' THEN clock_timestamp() END,deferred=NULL
        WHERE ns=%s AND module_key=%s AND version=%s""",(outcome,outcome,ns,k,v))
    c.execute("""INSERT INTO module_runtime_receipts(ns,module_key,version,attempt_id,worker_boot_id,lane_state,outcome,detail)
        VALUES(%s,%s,%s,%s,%s,%s,%s,%s)""",(ns,k,v,attempt,boot,state,outcome,encode(dict(error=error))))
    return True


class PremarketPolicyApplier:
    def __init__(self, supervisor, calendar):
        self.control=supervisor
        self.calendar=calendar
        self.day=None
        self.mutex=Lock()

    def ensure(self,now):
        day=now.date().isoformat()
        if now.time()<time(9) or self.day==day:
            return
        with self.mutex:
            if self.day==day:
                return
            days=self.calendar(now)
            if day not in days:
                return
            apply_due(self.control.ledger,days,now)
            if self.control.poll(now,days):
                self.day=day

    def tick(self,stop):
        if stop.is_set() or self.control.paused():
            return {}
        now=datetime.now(CHINA)
        try:
            self.ensure(now)
            self.control.poll(now)
            self.control.degraded=False
        except Exception:
            self.control.degraded=True
            raise
        return dict(premarket=self.day)


class ManagedLaneSupervisor:
    def __init__(self,ledger,ready,calendar,paused):
        self.ledger,self.ns,self.ready,self.paused=ledger,ledger.ns,ready,paused
        self.boot=uuid4().hex
        self.applier=PremarketPolicyApplier(self,calendar)
        self.degraded=False
        self.last_known_applied={}

    @contextmanager
    def own(self):
        from .background import periodic
        with self.ledger._connect() as owner:
            # A changed boot id or expired lease alone is never permission to start another task.
            for key in ("owner",PEN,QQ):
                name=self.ns+":module_work:"+key
                if not owner.execute("SELECT pg_try_advisory_lock(hashtextextended(%s,0))",(name,)).fetchone()[0]:
                    raise RuntimeError("module worker still active")
            with owner.transaction():
                self.revision=bootstrap(owner,self.ns,self.ready,self.boot)
            for key in (PEN,QQ):
                owner.execute("SELECT pg_advisory_unlock(hashtextextended(%s,0))",(self.ns+":module_work:"+key,))
            self.owner=owner
            self.ledger.modules=self
            self.applier.ensure(datetime.now(CHINA))
            self.poll(datetime.now(CHINA))
            from .stage2 import feed_reuse
            with feed_reuse.bind(self), periodic("module-policies",self.applier.tick,interval=2,drain_seconds=30):
                try:
                    yield self
                finally:
                    del self.ledger.modules

    def check(self,c):
        self.owner.execute("SELECT 1")
        mp.lock(c,self.ns)
        mods=mp.snapshot(c,self.ns)
        if any(d["worker_boot_id"]!=self.boot for d in mods.values()):
            raise RuntimeError("module ownership lost")
        return mods

    def poll(self,now,calendar=None):
        day=now.date().isoformat()
        ns=self.ns
        done=True
        with self.ledger._connect() as c,c.transaction():
            mods=self.check(c)
            for k,m in mods.items():
                scheduled=m["scheduled"]
                if calendar and scheduled and scheduled["effective_date"]<=day:
                    if k==NEWS and c.execute("""SELECT 1 FROM round_tasks WHERE ns=%s AND trade_date=%s
                            UNION ALL SELECT 1 FROM round_news_policy WHERE ns=%s AND trade_date=%s""",
                            (ns,day,ns,day)).fetchone():
                        c.execute("""UPDATE module_runtime_policies SET effective_date=%s,
                            deferred='MISSED_FIRST_ROUND_CUTOFF' WHERE ns=%s AND module_key=%s AND version=%s""",
                            (mp.effective_date(calendar,now),ns,k,scheduled["version"]))
                    elif not m["pending"]:
                        c.execute("""UPDATE module_runtime_policies SET status='PENDING_ACK'
                            WHERE ns=%s AND module_key=%s AND version=%s""",(ns,k,scheduled["version"]))
                        m.update(pending=scheduled,scheduled=None)
                    else:
                        done=False
                state=lane(m["current"],m["ready"])
                row=m["pending"]
                if row:
                    state=self.advance(c,now,mods,k,row)
                    if calendar and m["pending"] and row["apply_mode"]=="PREMARKET":
                        done=False
                elif m["lane_state"]=="DRAINING_STUCK":
                    state="DRAINING_STUCK"
                c.execute("""UPDATE module_lane_state SET lane_state=%s,heartbeat=clock_timestamp()
                    WHERE ns=%s AND module_key=%s AND worker_boot_id=%s""",(state,ns,k,self.boot))
                m["lane_state"]=state
        self.last_known_applied=mods
        return done

    def advance(self,c,now,mods,k,row):
        ns=self.ns
        m=mods[k]
        cfg=row["config"]
        state=lane(cfg,m["ready"])
        error=None
        if (row.get("claimed_by")!=self.boot or not row["attempt_id"] or not row.get("lease_until")
                or datetime.fromisoformat(row["lease_until"])<=now):
            row["attempt_id"]=uuid4().hex
            c.execute("""UPDATE module_runtime_policies SET claimed_by=%s,attempt_id=%s,lease_until=clock_timestamp()+interval '120 seconds'
                WHERE ns=%s AND module_key=%s AND version=%s""",(self.boot,row["attempt_id"],ns,k,row["version"]))
        if m["busy_since"]:
            waiting=(now-datetime.fromisoformat(row["submitted_at"])).total_seconds()
            if row["apply_mode"]=="PREMARKET":
                waiting=(now-datetime.fromisoformat(m["busy_since"])).total_seconds()
            if waiting<90:
                return "DRAINING"
            import logging
            logging.getLogger(__name__).error("Module %s drain exceeded 90s",k)
            state,error="DRAINING_STUCK","DRAIN_TIMEOUT"
        else:
            try:
                mp.guards(c,ns,mods,k,cfg,applying=True)
            except mp.Error as exc:
                state,error=lane(m["current"],m["ready"]),exc.code
        if complete(c,ns,k,row,self.boot,state,error):
            m["pending"]=None
            if not error:
                m.update(current=cfg,version=row["version"])
        return state

    @contextmanager
    def work(self,key):
        """An in-flight claim survives until the whole iteration has left its external call."""
        if self.degraded or self.last_known_applied.get(key,{}).get("lane_state","ACTIVE")!="ACTIVE":
            yield None
            return
        names=[PEN,DUAL] if key==PEN else [QQ]
        ns=self.ns
        with self.ledger._connect() as c:
            if not c.execute("SELECT pg_try_advisory_lock(hashtextextended(%s,0))",(ns+":module_work:"+key,)).fetchone()[0]:
                yield None
                return
            with c.transaction():
                mods=self.check(c)
                permitted=mods[key]["lane_state"]=="ACTIVE" and not any(
                    mods[k]["pending"] or mods[k]["lane_state"]=="DRAINING_STUCK" for k in names)
                if permitted:
                    if key==PEN and mods[DUAL]["lane_state"]!="ACTIVE":
                        names=[PEN]
                    c.execute("""UPDATE module_lane_state SET busy_since=clock_timestamp()
                        WHERE ns=%s AND module_key=ANY(%s)""",(ns,names))
            if not permitted:
                yield None
                return
            try:
                yield mods
            finally:
                with c.transaction():
                    mp.lock(c,ns)
                    c.execute("""UPDATE module_lane_state SET busy_since=NULL WHERE ns=%s
                        AND module_key=ANY(%s) AND worker_boot_id=%s""",(ns,names,self.boot))
