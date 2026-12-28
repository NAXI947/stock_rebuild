"""Durable what-if queue. No account writes and no waiting on workspace HTTP threads."""
from copy import deepcopy
from datetime import date, datetime, time, timedelta
from decimal import Decimal as D
import os
import subprocess
import sys
from time import monotonic
from uuid import uuid4

from .ledger import encode, fingerprint
from .strategy_policy import Error, validate, _json, enabled
from .simulator import Calendar, CHINA, money, shares, moment
from .policy_events import digest

ALGORITHM = "v22-portfolio-1"
ACTIVE = ["RUNNING","CANCEL_REQUESTED","QUEUED"]


def submit(ledger,owner,body):
    if not enabled("POLICY_SIMULATIONS"):
        raise Error("SIMULATIONS_DISABLED",409)
    start,end = [date.fromisoformat(body[k]) for k in ("start","end")]
    if not 0 <= (end-start).days <= 400:
        raise Error("INVALID_RANGE")
    mode = body.get("mode","PORTFOLIO")
    if mode not in ("LOCAL","PORTFOLIO"):
        raise Error("INVALID_MODE")
    spec = dict(start=str(start),end=str(end),policy=validate(body["policy"]),algorithm=ALGORITHM,mode=mode)
    ns = ledger.ns
    with ledger._connect() as c, c.transaction():
        c.execute("SET LOCAL lock_timeout='1s'")
        c.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",(ns+":simulations",))
        seq,at = c.execute("""SELECT coalesce((SELECT seq FROM strategy_journal WHERE ns=%s
            ORDER BY seq DESC LIMIT 1),0),clock_timestamp()""",(ns,)).fetchone()
        spec["watermark"]=seq
        key = fingerprint(spec)
        retry = c.execute("""SELECT id,status FROM strategy_simulations WHERE ns=%s AND owner=%s
            AND request_key=%s""",(ns,owner,key)).fetchone()
        if retry and retry[1] not in ("CANCELLED","FAILED"):
            return dict(simulation_id=retry[0],status=retry[1])
        if c.execute("SELECT count(*) FROM strategy_simulations WHERE ns=%s AND status=ANY(%s)",
                     (ns,ACTIVE)).fetchone()[0]>=3:
            raise Error("SIMULATION_QUEUE_FULL",429)
        if retry:
            c.execute("UPDATE strategy_simulations SET request_key=id WHERE ns=%s AND id=%s",(ns,retry[0]))
        spec["as_of"]=at.isoformat()
        job = uuid4().hex
        c.execute("""INSERT INTO strategy_simulations(ns,id,owner,request_key,status,spec)
            VALUES(%s,%s,%s,%s,'QUEUED',%s)""",(ns,job,owner,key,encode(spec)))
        return dict(simulation_id=job,status="QUEUED")


def status(ledger,owner,job,*,cancel=False,page=1):
    if page<1:
        raise Error("INVALID_PAGE")
    with ledger._connect() as c,c.transaction():
        c.execute("SET LOCAL lock_timeout='1s'")
        key = ledger.ns,owner,job
        if cancel:
            c.execute("""UPDATE strategy_simulations SET status='CANCEL_REQUESTED',updated_at=now()
                WHERE ns=%s AND owner=%s AND id=%s AND status IN ('QUEUED','RUNNING')""",key)
        row=c.execute("""SELECT status,spec,result,error,attempts FROM strategy_simulations
                         WHERE ns=%s AND owner=%s AND id=%s""",key).fetchone()
        if not row:
            raise Error("SIMULATION_NOT_FOUND",404)
        state,spec,result,error,attempts=row
        result = _json(result)
        if result and "changes" in result:
            result["changes"] = result["changes"][(page-1)*25:page*25]
        return dict(simulation_id=job,status=state,spec=_json(spec),result=result,error=error,attempts=attempts)


def claim(ledger):
    ns = ledger.ns
    with ledger._connect() as c,c.transaction():
        c.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",(ns+":simulations",))
        c.execute("""UPDATE strategy_simulations SET status=CASE WHEN status='CANCEL_REQUESTED' THEN 'CANCELLED'
                     WHEN attempts>=2 THEN 'FAILED' ELSE 'QUEUED' END,
                     error=CASE WHEN status='RUNNING' AND attempts>=2 THEN 'LEASE_EXPIRED' END,
                     lease=NULL,lease_until=NULL,updated_at=now() WHERE ns=%s AND
                     status IN ('RUNNING','CANCEL_REQUESTED') AND (lease_until IS NULL OR lease_until<now())""",(ns,))
        if c.execute("""SELECT 1 FROM strategy_simulations WHERE ns=%s AND
            status IN ('RUNNING','CANCEL_REQUESTED')""",(ns,)).fetchone():
            return None
        return c.execute("""UPDATE strategy_simulations SET status='RUNNING',lease=%s,
            lease_until=now()+interval '140 seconds',updated_at=now(),attempts=attempts+1
            WHERE ns=%s AND id=(SELECT id FROM strategy_simulations WHERE ns=%s AND status='QUEUED'
                ORDER BY created_at LIMIT 1 FOR UPDATE SKIP LOCKED) RETURNING id,lease""",
            (uuid4().hex,ns,ns)).fetchone()


def finish(ledger,job,lease,result=None,error=None):
    raw = encode(result)
    if len(raw.encode())>512*1024:
        error,raw="RESULT_TOO_LARGE",None
    with ledger._connect() as c:
        c.execute("""UPDATE strategy_simulations SET status=CASE WHEN status='CANCEL_REQUESTED'
            THEN 'CANCELLED' ELSE %s END, result=CASE WHEN status='RUNNING' THEN %s::jsonb END,
            error=CASE WHEN status='RUNNING' THEN %s::text END,lease=NULL,lease_until=NULL,updated_at=now()
            WHERE ns=%s AND id=%s AND lease=%s""",
            ("FAILED" if error else "SUCCEEDED",raw,error,ledger.ns,job,lease))


def supervise(ledger,stop):
    task = claim(ledger)
    if not task:
        return {}
    job,lease = task
    start = monotonic()
    child = subprocess.Popen([sys.executable,"-B","-m",__name__,job,lease],stdin=subprocess.DEVNULL)
    error = "PROCESS_EXIT"
    try:
        while child.poll() is None:
            if stop.wait(0.5) or monotonic()-start>120:
                error = "STOPPED" if stop.is_set() else "TIMEOUT"
                break
            with ledger._connect() as c:
                row = c.execute("""SELECT status FROM strategy_simulations WHERE ns=%s AND id=%s AND lease=%s""",
                                (ledger.ns,job,lease)).fetchone()
            if not row or row[0]!="RUNNING":
                break
    finally:
        if child.poll() is None:
            child.kill()
        child.wait()
        finish(ledger,job,lease,error=error)
    return dict(last=job)


def mark(state,gaps):
    cash = D(state["cash"])
    reserved = sum((D(o["budget"]) + D(o.get("staged_add_budget") or "0") for o in state["orders"]
                    if o["state"]=="PENDING" and o["action"]=="BUY"),D(0))
    for code,p in state["positions"].items():
        reserved += D(p.get("add_budget") or "0")
    for o in state["orders"]:
        if o["state"]=="PENDING" and o["action"]=="ADD":
            pos = state["positions"].get(o["etf"])
            if pos is None or D(pos.get("add_budget") or "0")==0:
                reserved += D(o["budget"])
    total = cash
    for code,p in state["positions"].items():
        price = state["quotes"].get(code,{}).get("price_cny")
        if not price:
            gaps.add("MISSING_MARK")
            total = None
        elif total is not None:
            total += money(D(price)*shares(p["book"]))
    fills = [f for p in [*state["positions"].values(),*state.get("closed_cycles",[])] for f in p["book"]["fills"]]
    return dict(cash=str(cash),reserved=str(reserved),open_positions=sorted(state["positions"]),
                equity=str(total) if total is not None else None,orders=len(state["orders"]),fills=len(fills),
                fees=str(sum((D(f.get("fee") or "0") for f in fills),D(0))))


def replay(opening,events,spec):
    from .stage2.v22_replay import apply
    from .stage2.v22_monitor import scope
    from .ratchet_v22 import is_v225, is_v226
    cal = Calendar(opening["calendar"])
    ref = deepcopy(opening["body"])
    alt = deepcopy(ref)
    gaps,changes,days = set(),[],{}
    if not is_v225(ref.get("strategy_revision")):
        return dict(coverage="PARTIAL",gaps=["REVISION_UNAVAILABLE"],events=0)
    initial = mark(ref,gaps)
    # A report can create an order even if the archive contains no later market frames.
    # A cutoff cancellation alone is not evidence that the order could never have filled.
    portfolio = spec["mode"]=="PORTFOLIO"
    unseen = {(side,o["id"]):o for side,state in enumerate((ref,alt)) for o in state["orders"]
              if portfolio and o["state"]=="PENDING"}
    for index,(e,expected) in enumerate(events):
        kind,day = e["kind"],e["at"][:10]
        if spec["mode"]=="LOCAL":
            alt=deepcopy(ref)
        if unseen and kind in ("quote","snapshot"):
            quotes = e["quotes"] if kind=="snapshot" else {e["etf"]:e.get("quote")}
            for key,order in list(unseen.items()):
                q = quotes.get(order["etf"])
                if q and q.get("price_cny") is not None:
                    unseen.pop(key)
        if kind=="snapshot" and scope(alt)-set(e.get("account_scope",e["quotes"])):
            gaps.add("MISSING_CANDIDATE_QUOTES")
        if kind=="report" and any(any(r.get(key) is None for key in ("daily_trend","prev_close","day_high"))
                                  or (e.get("regime")=="RANGE_ROTATION" and
                                      (r.get("daily_trend") or {}).get("status")!="READY")
                                  for r in e["choices"]):
            gaps.add("MISSING_FACTS")
        a,b=len(ref["audit"]),len(alt["audit"])
        oi,oj=len(ref["orders"]),len(alt["orders"])
        apply(ref,deepcopy(e),cal)
        if expected and digest(ref)!=expected:
            return dict(coverage="PARTIAL",gaps=sorted(gaps|{"BASELINE_MISMATCH"}),
                        events=index+1,failed_event=e["id"],changes=[],changed=0)
        candidate=deepcopy(e)
        candidate.pop("strategy_policy",None)
        # The active revision advances in apply(strategy_revision). Never give a pre-v226
        # account v226 capabilities just because a simulation crosses that boundary.
        policy = spec["policy"]
        if "stop_recovery" in policy and not is_v226(alt.get("strategy_revision")):
            gaps.add("REQUIRES_V226")
            policy = {k:v for k,v in policy.items() if k not in ("priority_guard","staged_entry","stop_recovery")}
        alt.update(strategy_policy=policy,policy_version=ref.get("policy_version",0)+1)
        if kind=="snapshot" and any(o["state"]=="PENDING" and o["etf"] not in e.get("books",{})
                                    for o in alt["orders"]):
            gaps.add("BOOK_COVERAGE")
        apply(alt,candidate,cal)
        if portfolio:
            for key,order in list(unseen.items()):
                if order["state"]!="PENDING":
                    gaps.add("NO_ORDER_QUOTES")
                    unseen.pop(key)
            for side,(state,offset) in enumerate(((ref,oi),(alt,oj))):
                for order in state["orders"][offset:]:
                    if order["state"]=="PENDING":
                        unseen[side,order["id"]]=order
        if kind=="sys_risk" and not e.get("metrics"):
            gaps.add("NO_RISK_OBSERVATIONS")
        def decisions(state,start,index):
            return ([(r.get("etf"),r["reason"]) for r in state["audit"][start:]]+
                    [(o["etf"],o["action"],o.get("budget")) for o in state["orders"][index:]])
        before,after=decisions(ref,a,oi),decisions(alt,b,oj)
        if before!=after:
            changes.append(dict(event=e["id"],at=e["at"],baseline=before,candidate=after))
        if kind=="premarket":
            days.setdefault(day,{})["opening"]=True
        if kind=="cutoff":
            days.setdefault(day,{})["cutoff"]=True
        if index==len(events)-1 or events[index+1][0]["at"][:10]!=day:
            days.setdefault(day,{}).update(baseline=mark(ref,gaps),candidate=mark(alt,gaps))
    for d in cal.days:
        if spec["start"]<=str(d)<=spec["end"]:
            if not days.get(str(d),{}).get("opening"):
                gaps.add("MISSING_PREMARKET")
            if not days.get(str(d),{}).get("cutoff"):
                gaps.add("MISSING_CUTOFF")
    def metrics(k):
        curve=[initial["equity"]]+[v[k]["equity"] for v in days.values() if k in v]
        if None in curve or not curve or D(curve[0])<=0:
            return None
        peak=D(curve[0])
        dd=D(0)
        for x in map(D,curve):
            peak=max(peak,x)
            dd=max(dd,1-x/peak)
        last=mark(ref if k=="baseline" else alt,gaps)
        return dict(last,net_change=str(money(D(curve[-1])-D(curve[0]))),
                    return_ratio=str(round(D(curve[-1])/D(curve[0])-1,6)),drawdown=str(round(dd,6)),
                    period_fees=str(D(last["fees"])-D(initial["fees"])),period_fills=last["fills"]-initial["fills"])
    data=dict(changes=changes[:250],changed=len(changes),truncated=len(changes)>250,events=len(events))
    if portfolio:
        if unseen:
            gaps.add("NO_ORDER_QUOTES")
        data.update(initial=initial,daily=days,baseline=metrics("baseline"),candidate=metrics("candidate"))
        if not gaps and data["baseline"] and data["candidate"]:
            data["delta"]=dict(net_change=str(D(data["candidate"]["net_change"])-D(data["baseline"]["net_change"])),
                               drawdown=str(D(data["candidate"]["drawdown"])-D(data["baseline"]["drawdown"])))
    return dict(data,coverage="PARTIAL" if gaps else "COMPLETE",gaps=sorted(gaps))


def compute(ledger,spec):
    ns = ledger.ns
    start=datetime.combine(date.fromisoformat(spec["start"]),time.min,CHINA)
    end=datetime.combine(date.fromisoformat(spec["end"])+timedelta(days=1),time.min,CHINA)
    cutoff=moment(spec["as_of"])
    params=(ns,start,min(end,cutoff),spec["watermark"])
    base=""" FROM strategy_journal WHERE ns=%s AND at>=%s AND at<%s AND seq<=%s """
    with ledger._connect() as c,c.transaction():
        c.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        first=c.execute("SELECT seq,opening"+base+" AND kind='premarket' ORDER BY seq LIMIT 1",params).fetchone()
        if not first:
            return dict(coverage="PARTIAL",gaps=["NO_OPENING_OR_EVENT_PACKAGE"],events=0)
        total,size=c.execute("SELECT count(*),sum(pg_column_size(event))"+base,params).fetchone()
        if total>80000 or size>48*1024*1024:
            raise Error("REDUCE_SIMULATION_WINDOW")
        rows=c.execute("SELECT event,state_digest"+base+" AND seq>=%s ORDER BY seq",(*params,first[0])).fetchall()
    # No open transaction or account lock across the computational phase.
    opening = _json(first[1])
    events=[(_json(row),expected) for row,expected in rows]
    result = replay(opening,events,spec)
    result.update(snapshot=fingerprint([ns,first[0],spec["watermark"],opening]),
                  algorithm=spec["algorithm"],as_of=spec["as_of"])
    return result


def execute(ledger,job,lease):
    with ledger._connect() as c:
        row=c.execute("""SELECT spec FROM strategy_simulations WHERE ns=%s AND id=%s AND lease=%s
            AND status='RUNNING'""",(ledger.ns,job,lease)).fetchone()
    if not row:
        return
    try:
        result=compute(ledger,_json(row[0]))
    except Exception as e:
        finish(ledger,job,lease,error=e.code if isinstance(e,Error) else type(e).__name__)
        raise
    finish(ledger,job,lease,result)


if __name__=="__main__":
    import resource
    from .runtime import _ledger
    resource.setrlimit(resource.RLIMIT_CPU,(90,95))
    resource.setrlimit(resource.RLIMIT_AS,(768*1024**2,768*1024**2))
    os.nice(8)
    execute(_ledger(),*sys.argv[1:])
