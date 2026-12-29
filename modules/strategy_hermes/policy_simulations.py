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


def _requires_divergent_book(alt, ref, e):
    """True only when a candidate order needs a book that baseline did not already wait on."""
    from . import account_v22
    ref_pending_ids = {o["id"] for o in ref["orders"] if o["state"] == "PENDING"}
    books = e.get("books") or {}
    ev_at = moment(e["at"])
    ev_day = ev_at.date()
    ev_time = ev_at.time()
    morning_cfg = (alt.get("strategy_policy") or {}).get("priority_guard") or {}
    morning_on = morning_cfg.get("morning_enabled", True)
    morning_after = time.fromisoformat(morning_cfg.get("morning_fill_after", "09:41:15")) if morning_on else None
    for o in alt["orders"]:
        if o["state"] != "PENDING":
            continue
        if o["id"] in ref_pending_ids:
            continue
        if o["action"] not in ("BUY", "ADD"):
            pos = alt.get("positions", {}).get(o["etf"])
            if pos is not None and account_v22.sale_locked_today(pos["book"], ev_day):
                continue
        else:
            if ev_at < moment(o["at"]):
                continue
            cand = o.get("candidate") or {}
            if (account_v22.is_v226_account(alt) and cand.get("slot") == "09:35"
                    and morning_after is not None and ev_time < morning_after):
                continue
        if o["etf"] not in books:
            return True
    return False


def _backfill_candidate_quotes(conn, ns, events, start, end_dt):
    """Read-only backfill of quotes/books for candidate ETFs absent from legacy journal snapshots."""
    cand_codes = set()
    prev_close = {}
    for e, _ in events:
        if e.get("kind") == "report":
            day = str(e.get("at") or "")[:10]
            for ch in e.get("choices") or ():
                code = ch.get("etf")
                if code:
                    cand_codes.add(code)
                    if ch.get("prev_close") is not None:
                        prev_close[(day, code)] = ch["prev_close"]
    if not cand_codes:
        return {}
    codes = sorted(cand_codes)
    obs = {code: [] for code in codes}
    if conn.execute("SELECT to_regclass('v22_quotes')").fetchone()[0] is not None:
        rows = conn.execute(
            """SELECT etf, observed_at, quote FROM v22_quotes
               WHERE ns=%s AND etf=ANY(%s) AND observed_at>=%s AND observed_at<=%s
               ORDER BY etf, observed_at ASC""",
            (ns, codes, start, end_dt),
        ).fetchall()
        for etf, seen, raw in rows:
            q = _json(raw) or {}
            if q.get("price_cny") is None:
                continue
            q.setdefault("observed_at", seen.astimezone(CHINA).isoformat())
            obs[etf].append((seen.astimezone(CHINA), q, True))
    if conn.execute("SELECT to_regclass('supplier_etf_quote_observations')").fetchone()[0] is not None:
        rows = conn.execute(
            """SELECT code, observed_at, price_cny::text FROM supplier_etf_quote_observations
               WHERE provider='tickflow' AND code=ANY(%s) AND observed_at>=%s AND observed_at<=%s
                 AND price_cny IS NOT NULL AND price_cny>0
               ORDER BY code, observed_at ASC""",
            (codes, start, end_dt),
        ).fetchall()
        for code, seen, px in rows:
            seen_cn = seen.astimezone(CHINA)
            obs[code].append((seen_cn, dict(price_cny=px, observed_at=seen_cn.isoformat(), tradeable=True), False))
    for code in obs:
        obs[code].sort(key=lambda item: (item[0], 0 if item[2] else 1))
    return dict(obs=obs, prev_close=prev_close)


def _augment_snapshot(e, backfill, alt_codes):
    """Build a candidate-only snapshot copy with backfilled quotes/books; baseline event stays untouched."""
    if not backfill or not alt_codes:
        return e
    ev_at = moment(e["at"])
    ev_day = ev_at.date().isoformat()
    missing = [code for code in alt_codes if code not in (e.get("quotes") or {})]
    if not missing:
        return e
    obs_map = backfill.get("obs") or {}
    pc_map = backfill.get("prev_close") or {}
    added_q, added_b = {}, {}
    for code in missing:
        series = obs_map.get(code)
        if not series:
            continue
        best = None
        for seen, q, has_full in series:
            if seen.date() != ev_at.date() or seen > ev_at:
                if seen > ev_at:
                    break
                continue
            if (ev_at - seen).total_seconds() <= 120:
                if best is None or seen > best[0] or (seen == best[0] and has_full and not best[2]):
                    best = (seen, q, has_full)
        if best is None:
            continue
        _, q, has_full = best
        q_copy = dict(q)
        if q_copy.get("prev_close") is None and q_copy.get("pre_close_cny") is None and (ev_day, code) in pc_map:
            q_copy["prev_close"] = pc_map[(ev_day, code)]
        q_copy.setdefault("tradeable", True)
        added_q[code] = q_copy
        if has_full and q_copy.get("ask1_cny") is not None and q_copy.get("bid1_cny") is not None:
            added_b[code] = dict(
                book_observed_at=q_copy.get("book_observed_at") or q_copy["observed_at"],
                ask1_cny=q_copy.get("ask1_cny"),
                bid1_cny=q_copy.get("bid1_cny"),
                ask1_depth_cny=q_copy.get("ask1_depth_cny"),
                bid1_depth_cny=q_copy.get("bid1_depth_cny"),
            )
    if not added_q:
        return e
    cand = deepcopy(e)
    cand["quotes"] = dict(cand.get("quotes") or {}, **added_q)
    if added_b:
        cand["books"] = dict(cand.get("books") or {}, **added_b)
    if "account_scope" in cand:
        cand["account_scope"] = sorted(set(cand["account_scope"]) | set(added_q))
    return cand


def replay(opening,events,spec,*,backfill=None):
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
        a,b=len(ref["audit"]),len(alt["audit"])
        oi,oj=len(ref["orders"]),len(alt["orders"])
        apply(ref,deepcopy(e),cal)
        if expected and digest(ref)!=expected:
            return dict(coverage="PARTIAL",gaps=sorted(gaps|{"BASELINE_MISMATCH"}),
                        events=index+1,failed_event=e["id"],changes=[],changed=0)
        candidate=deepcopy(e)
        candidate.pop("strategy_policy",None)
        if kind=="snapshot" and backfill:
            divergent = scope(alt) - scope(ref)
            candidate = _augment_snapshot(candidate, backfill, divergent)
        if kind=="snapshot" and (scope(alt)-scope(ref))-set(candidate.get("account_scope",candidate["quotes"])):
            gaps.add("MISSING_CANDIDATE_QUOTES")
        # The active revision advances in apply(strategy_revision). Never give a pre-v226
        # account v226 capabilities just because a simulation crosses that boundary.
        policy = spec["policy"]
        if "stop_recovery" in policy and not is_v226(alt.get("strategy_revision")):
            gaps.add("REQUIRES_V226")
            policy = {k:v for k,v in policy.items() if k not in ("priority_guard","staged_entry","stop_recovery")}
        alt.update(strategy_policy=policy,policy_version=ref.get("policy_version",0)+1)
        if kind=="snapshot" and _requires_divergent_book(alt, ref, candidate):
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
        if kind=="report" and any(any(r.get(key) is None for key in ("daily_trend","prev_close","day_high"))
                                  or (e.get("regime")=="RANGE_ROTATION" and
                                      (r.get("daily_trend") or {}).get("status")!="READY")
                                  for r in e["choices"]):
            gaps.add("MISSING_FACTS")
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
        events=[(_json(row),expected) for row,expected in rows]
        backfill = _backfill_candidate_quotes(c, ns, events, start, min(end, cutoff))
    # No open transaction or account lock across the computational phase.
    opening = _json(first[1])
    result = replay(opening,events,spec,backfill=backfill)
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
