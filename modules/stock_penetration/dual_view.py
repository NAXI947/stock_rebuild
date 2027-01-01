"""Read-only projections for the two existing stock screens."""
from collections import defaultdict
from datetime import date, datetime, timedelta
from decimal import Decimal as D
from random import Random
from urllib.parse import parse_qs

from modules.strategy_hermes.simulator import CHINA
from .dual_rank import TRACKS, POLICY, number, entry_policy, MAIN_CAP, OBSERVERS, ENTRY_VERSION
from .dual_account import balances, CAPITAL
from .dual_service import config
from .dual_review import paired_replay
from .sampling import _json


def compare(daily, disagreements):
    """Paired daily returns. Resample contiguous 5-session blocks, not market frames."""
    days = sorted(d for d in daily if all(t in daily[d] and daily[d][t].get("closed") and daily[d][t].get("mode")=="paper" for t in TRACKS))
    series, streak = [], []
    metrics = {}
    for track in TRACKS:
        peak = prev = CAPITAL
        worst = utilization = D(0)
        returns = []
        for day in days:
            row = daily[day][track]
            nav = number(row["nav"])
            peak = max(nav, peak)
            utilization += number(row.get("gross"))/nav if nav else D(0)
            worst = min(worst, nav/peak-1)
            returns.append(nav/prev-1 if prev else D(0))
            prev = nav
        fees = number(daily[days[-1]][track]["fees"]) if days else D(0)
        metrics[track] = dict(net=str(prev/CAPITAL-1), drawdown=str(worst),
                              doubled=str((prev-fees)/CAPITAL-1), utilization=str(utilization/max(1,len(days))), worst=str(min(returns,default=D(0))))
        series.append(returns)
    result = dict(days=len(days), disagreements=disagreements, tracks=metrics, verdict="WAIT_SAMPLE")
    if len(days)<60 or disagreements<30:
        return result
    if any(daily[d][t].get("stale") for d in days for t in TRACKS):
        return dict(result,verdict="STALE_NAV")
    if any(daily[days[-1]][t].get("orders") or daily[days[-1]][t].get("positions") for t in TRACKS):
        return dict(result,verdict="OPEN_POSITION")
    diff = [float(f-p) for p,f in zip(*series)]
    rng = Random(113)
    blocks = [diff[i:i+5] for i in range(len(days)-4)]
    for _ in range(1000):
        sample = []
        while len(sample)<len(days):
            sample.extend(rng.choice(blocks))
        streak.append(sum(sample[:len(days)])/len(days))
    lo,hi = sorted(streak)[24],sorted(streak)[974]
    result.update(low=lo,high=hi,verdict="INCONCLUSIVE")
    if lo>0 or hi<0:
        winner,other = ("FUSED","PURE") if lo>0 else ("PURE","FUSED")
        a,b = metrics[winner],metrics[other]
        if (number(a["drawdown"]) >= number(b["drawdown"])-D(".01")
                and number(a["doubled"]) > number(b["doubled"])):
            result["verdict"] = winner+"_REVIEW"
    return result


def trial_totals(daily):
    totals = []
    for cap in (MAIN_CAP, *OBSERVERS):
        for track in TRACKS:
            samples = [d[track]["trials"][cap] for d in daily.values()
                       if d.get(track,{}).get("entry_version")==ENTRY_VERSION
                       and cap in d[track].get("trials",{})]
            if not samples:
                continue
            sums = {key:sum(row[key] for row in samples) for key in ("submitted","filled","sells")}
            totals.append(dict(cap=cap,track=track,**sums,
                fees=str(sum(number(row["fees"]) for row in samples)),
                pnl=str(sum(number(row["pnl"]) for row in samples)) if sums["sells"] else None))
    return totals


def realized_series(conn, ns, exp, start, end):
    rows = conn.execute("""SELECT (occurred_at AT TIME ZONE 'Asia/Shanghai')::date, track,
        count(*), count(*) FILTER (WHERE body->>'side'='SELL'),
        sum((body->>'pnl')::numeric) FILTER (WHERE body->>'side'='SELL')
        FROM stk_dual_events WHERE ns=%s AND experiment=%s AND occurred_at>=%s AND occurred_at<%s
        AND body->>'kind' IN ('FILL','PARTIAL') AND track IN ('PURE','FUSED')
        GROUP BY 1,2 ORDER BY 1,2""",(ns,exp,datetime.combine(start,datetime.min.time(),CHINA),
              datetime.combine(end+timedelta(days=1),datetime.min.time(),CHINA))).fetchall()
    return [dict(day=str(d),track=t,fills=n,sells=s,pnl=str(p) if p is not None else None)
            for d,t,n,s,p in rows]


def read(ledger, query="", *, tracking=False, replay=True):
    q = parse_qs(query, max_num_fields=16)
    from modules.strategy_hermes import module_policies as mp
    mode, exp = mp.dual_settings(mp.read_config(ledger,mp.DUAL)) if mp.managed(ledger) else config()
    result = dict(mode=mode, experiment=exp, policy=POLICY, entry_policy=entry_policy(), frames=[], accounts={}, events=[])
    if q.get("mode")==["REPLAY"]:
        return dict(result, mode="replay")
    ns = ledger.ns
    with ledger._connect() as conn, conn.transaction():
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        if not conn.execute("SELECT to_regclass('stk_dual_frames')").fetchone()[0]:
            return dict(result,mode="unavailable")
        today = datetime.now(CHINA).date()
        day = conn.execute("SELECT max(day) FROM stk_dual_frames WHERE ns=%s AND experiment=%s",
                           (ns,exp)).fetchone()[0] or today
        end = date.fromisoformat(q.get("trade_date",q.get("end",[(today if tracking else day).isoformat()]))[0])
        start = date.fromisoformat(q.get("trade_date",q.get("start",[(end-timedelta(days=30 if tracking else 0)).isoformat()]))[0])
        result.update(start=str(start),end=str(end))
        if start>end or (end-start).days>400:
            raise ValueError("invalid dates")
        for track,body,at in conn.execute("""SELECT track,body,updated_at FROM stk_dual_accounts
            WHERE ns=%s AND experiment=%s""",(ns,exp)):
            body = _json(body)
            if body.get("setup"):
                result["exit_policy"] = body["setup"]
            result["accounts"][track] = dict({k:v for k,v in body.items() if k not in ("setup","tried","released","observers","trial")},
                                              **balances(body),updated_at=at.astimezone(CHINA).isoformat())
        args = (ns,exp,start,end)
        frames = conn.execute("""SELECT frame_key,decision_at,summary FROM stk_dual_frames
            WHERE ns=%s AND experiment=%s AND day BETWEEN %s AND %s AND report_fk IS NOT NULL
            ORDER BY decision_at DESC LIMIT 30""",args).fetchall()
        for key,at,info in frames:
            meta = _json(info)
            meta.pop("variants", None)
            if tracking or key!=q.get("frame",[frames[0][0]])[0]:
                meta.pop("data",None)
            result["frames"].append(dict(key=key,at=at.astimezone(CHINA).isoformat(),**meta))
        if not tracking and frames:
            chosen = q.get("frame",[frames[0][0]])[0]
            if chosen not in {r[0] for r in frames}:
                raise ValueError("invalid frame")
            result["selected"] = chosen
            result["ranks"] = _json(conn.execute("""SELECT ranks FROM stk_dual_frames
                WHERE ns=%s AND experiment=%s AND frame_key=%s""",(ns,exp,chosen)).fetchone()[0])
        if tracking:
            result["frame_count"] = conn.execute("""SELECT count(DISTINCT report_fk) FROM stk_dual_frames
                WHERE ns=%s AND experiment=%s AND day BETWEEN %s AND %s
                  AND summary->'reference' ?& ARRAY['PURE','FUSED']""",args).fetchone()[0]
            if replay:
                result["replay"] = paired_replay(conn,args)
            daily = defaultdict(dict)
            for t,d,body in conn.execute("""SELECT track,day,body FROM stk_dual_daily
                WHERE ns=%s AND experiment=%s AND day<=%s ORDER BY day""",(ns,exp,end)):
                daily[str(d)][t] = _json(body)
            rows = conn.execute("""SELECT track,occurred_at,body FROM stk_dual_events WHERE ns=%s AND experiment=%s
                AND occurred_at >= %s AND occurred_at < %s ORDER BY occurred_at DESC,seq DESC LIMIT 2000""",
                (ns,exp,datetime.combine(start,datetime.min.time(),CHINA),
                 datetime.combine(end+timedelta(days=1),datetime.min.time(),CHINA))).fetchall()
            result["events"] = [dict(track=t,at=at.astimezone(CHINA).isoformat(),**_json(ev)) for t,at,ev in rows]
            paired = conn.execute("""SELECT regime,count(*) FROM (
                SELECT DISTINCT ON (f.report_fk) f.summary->'reference' AS picks,f.regime
                FROM stk_dual_frames f JOIN stk_dual_daily a ON a.ns=f.ns AND a.experiment=f.experiment
                    AND a.day=f.day AND a.track='PURE' AND a.body->>'closed'='true' AND a.body->>'mode'='paper'
                JOIN stk_dual_daily b ON b.ns=a.ns AND b.experiment=a.experiment AND b.day=f.day AND b.track='FUSED'
                    AND b.body->>'closed'='true' AND b.body->>'mode'='paper'
                WHERE f.ns=%s AND f.experiment=%s AND f.day<=%s AND f.report_fk IS NOT NULL
                    AND f.summary->>'mode'='paper' AND f.summary->'reference' ?& ARRAY['PURE','FUSED']
                ORDER BY f.report_fk,f.decision_at
            ) AS paired WHERE picks->>'PURE' <> picks->>'FUSED' GROUP BY regime""",(ns,exp,end)).fetchall()
            paired=dict(paired)
            diffs=sum(paired.values())
            result["regimes"] = []
            for regime in POLICY:
                days=sum(all(t in d and d[t].get("closed") and d[t].get("mode")=="paper"
                             and d[t].get("regime")==regime for t in TRACKS) for d in daily.values())
                count=paired.get(regime,0)
                result["regimes"].append(dict(regime=regime,days=days,diffs=count,ready=days>=20 and count>=10))
            groups = conn.execute("""SELECT track, body->>'regime',
                CASE WHEN (body->>'delay')::int<=300 THEN '≤300s'
                     WHEN (body->>'delay')::int<=480 THEN '301–480s' ELSE '>480s' END,
                count(DISTINCT body->>'order') FILTER (WHERE body->>'side'='BUY'),
                count(DISTINCT body->>'entry_order') FILTER (WHERE body->>'side'='SELL' AND body->>'kind'='FILL'),
                coalesce(sum((body->>'pnl')::numeric),0),sum((body->>'fee')::numeric)
                FROM stk_dual_events WHERE ns=%s AND experiment=%s AND occurred_at>=%s AND occurred_at<%s
                AND body->>'kind' IN ('FILL','PARTIAL') GROUP BY 1,2,3 ORDER BY 2,3,1""",
                (ns,exp,datetime.combine(start,datetime.min.time(),CHINA),
                 datetime.combine(end+timedelta(days=1),datetime.min.time(),CHINA))).fetchall()
            replaced = conn.execute("""SELECT track,sum((body->>'pnl')::numeric)
                FROM stk_dual_events WHERE ns=%s AND experiment=%s AND occurred_at>=%s AND occurred_at<%s
                AND body->>'side'='SELL' AND body->>'replacement' IS NOT NULL
                AND body->>'kind' IN ('PARTIAL','FILL') GROUP BY track""",
                (ns,exp,datetime.combine(start,datetime.min.time(),CHINA),
                 datetime.combine(end+timedelta(days=1),datetime.min.time(),CHINA))).fetchall()
            pnl_by_track=dict(replaced)
            quality = conn.execute("""SELECT track,
                count(*) FILTER (WHERE body->>'kind'='SUBMIT'),
                count(DISTINCT body->>'order') FILTER (WHERE body->>'kind' IN ('FILL','PARTIAL')),
                count(*) FILTER (WHERE body->>'kind'='PARTIAL'),
                count(*) FILTER (WHERE body->>'kind'='CANCEL'),
                sum(((body->>'price')::numeric-(body->>'limit')::numeric)*(body->>'quantity')::int)
                    FILTER (WHERE body->>'kind' IN ('FILL','PARTIAL')),
                count(*) FILTER (WHERE body->>'kind'='SUBMIT' AND body->>'replacement' IS NOT NULL)
                FROM stk_dual_events WHERE ns=%s AND experiment=%s AND occurred_at>=%s AND occurred_at<%s
                AND body->>'side'='BUY' GROUP BY track""",
                (ns,exp,datetime.combine(start,datetime.min.time(),CHINA),
                 datetime.combine(end+timedelta(days=1),datetime.min.time(),CHINA))).fetchall()
            result["execution"] = [dict(track=t,submitted=n,filled=f,partial=p,cancels=c,
                                        slippage=str(slip or 0),replacement=rep,replacement_pnl=str(pnl_by_track.get(t,0))) for t,n,f,p,c,slip,rep in quality]
            result["groups"] = [dict(track=t,regime=r,delay=k,buys=b,exits=e,pnl=str(p),fees=str(f))
                                for t,r,k,b,e,p,f in groups]
            counts = conn.execute("""SELECT account.key, reason.key, sum(reason.value::int),
                       sum(reason.value::int) FILTER (WHERE f.summary->>'mode'='paper')
                FROM stk_dual_frames f, LATERAL jsonb_each(f.summary->'reasons') account,
                     LATERAL jsonb_each_text(account.value) reason
                WHERE ns=%s AND experiment=%s AND day BETWEEN %s AND %s AND report_fk IS NOT NULL
                GROUP BY 1,2 ORDER BY 3 DESC""",args).fetchall()
            result["reasons"] = {}
            result["paper_reasons"] = {}
            for t,k,n,paper in counts:
                if paper:
                    result["paper_reasons"].setdefault(k,{})[t]=int(paper)
                result["reasons"].setdefault(k,{})[t] = int(n)
            result["comparison"] = compare(daily,diffs)
            recent = conn.execute("""SELECT r.report_id,r.slot,r.status,r.first_seen_at,r.job_updated_at,
                       r.ranked_at, min(f.decision_at),min(f.decision_at) FILTER (
                           WHERE f.summary->'leaders'->>'PURE' IS NOT NULL OR f.summary->'leaders'->>'FUSED' IS NOT NULL),
                       CASE WHEN r.first_seen_at>r.job_updated_at+interval '60 seconds'
                              OR r.first_seen_at>r.planned_at+interval '600 seconds'
                              OR r.ranked_at>=r.first_seen_at+interval '30 seconds' THEN true ELSE false END
                FROM stk_pen_reports r LEFT JOIN stk_dual_frames f
                     ON f.ns=r.ns AND f.report_fk=r.id AND f.experiment=%s
                WHERE r.ns=%s AND r.mode='FORWARD' AND r.trade_date BETWEEN %s AND %s AND r.strategy_version='v1.4'
                GROUP BY r.id ORDER BY r.planned_at DESC LIMIT 30""",(exp,ns,start,end)).fetchall()
            result["timings"] = [dict(id=rid,slot=slot,status=status,late=late,
                latency=round((seen-updated).total_seconds(),2) if seen and updated else None,
                ranked=ranked.astimezone(CHINA).isoformat() if ranked else None,
                first=first.astimezone(CHINA).isoformat() if first else None,
                sent=sent.astimezone(CHINA).isoformat() if sent else None)
                for rid,slot,status,seen,updated,ranked,first,sent,late in recent]
            samples=sorted(x["latency"] for x in result["timings"] if x["latency"] is not None)
            if samples:
                result["latency_p95"] = samples[(len(samples)*95-1)//100]
            result["daily"] = {d:v for d,v in daily.items() if str(start)<=d<=str(end)}
            result["trials"] = trial_totals(result["daily"])
            result["realized_series"] = realized_series(conn,ns,exp,start,end)
            if not result.get("exit_policy"):
                from .exit_thresholds import template
                result["exit_policy"] = dict(version="未建账 · 默认模板",parameters=template())
    return result
