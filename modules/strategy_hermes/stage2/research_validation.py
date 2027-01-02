"""Read-only projection of recorded research. Trade engines never read these tables."""
from datetime import datetime, time, timedelta
from decimal import Decimal
import json
import logging
import os
from statistics import median

from ..ledger import encode, fingerprint
from ..simulator import CHINA, moment
from .forecast_contract import HORIZONS
from .market_regime import classify, stored_series, FALLBACK
from .reference_runtime import runtime_calendar
from .shared_minutes import collect_due, coverage, declare


def risk_at(ledger, cutoff):
    from .market_snapshots import read_snapshot
    if os.getenv("HERMES_RESEARCH_VALIDATION") not in ("shadow","on"):
        return None
    try:
        with ledger._connect() as conn:
            risk = read_snapshot(conn, ledger.ns, "intraday-risk") or {}
        if risk.get("trade_date")==cutoff.date().isoformat() and moment(risk["evaluated_at"])<=cutoff:
            return risk.get("state")
    except Exception:
        logging.getLogger(__name__).warning("No risk snapshot at research cutoff")
    return None

LOG = logging.getLogger(__name__)
VERSION = "v1"
# Only reviewed, out-of-sample cutoffs belong here. Empty means return-only.
# Keys: (target_kind, horizon). Values: (effective session, Decimal half-width, calibration reference).
FROZEN_BANDS = {}


def applicable_bands(day):
    return {key: width for key, (effective, width, reference) in FROZEN_BANDS.items()
            if reference and day >= effective and width >= 0}

SLOTS = ("09:35","10:05","10:35","11:05","13:05","13:35","14:05","14:30","14:50")


def decode(raw):
    return json.loads(raw) if isinstance(raw, (str, bytes)) else raw


def at(day, hhmm):
    return datetime.fromisoformat(day + "T" + hhmm).replace(tzinfo=CHINA)


def advance(start, minutes, days):
    """Session close is a valid end point. Continue from the next open only for remaining minutes."""
    cursor = start
    for day in days:
        if day < start.date().isoformat():
            continue
        for opening, closing in (("09:30","11:30"), ("13:00","15:00")):
            t = max(cursor, at(day, opening))
            available = int((at(day, closing) - t).total_seconds() // 60)
            if available <= 0:
                continue
            if minutes <= available:
                return t + timedelta(minutes=minutes)
            minutes -= available
    return None


def trading_minutes(start,end,days):
    return sum(max(0, int((min(end,at(day,b))-max(start,at(day,a))).total_seconds()//60))
               for day in days if start.date().isoformat()<=day<=end.date().isoformat()
               for a,b in (("09:30","11:30"),("13:00","15:00")))


def windows(submitted, days):
    day = submitted.date().isoformat()
    future = [d for d in days if d > day]
    first = advance(submitted.replace(second=0, microsecond=0) + timedelta(minutes=1), 0, days)
    ends = {k: advance(first, int(k[1:]), days) if first else None for k in HORIZONS if k.startswith("M")}
    ends["CLOSE"] = at(day, "15:00")
    for k, n, clock in (("NEXT_OPEN",1,"09:30"), ("NEXT_0935",1,"09:35"),
                        ("NEXT_CLOSE",1,"15:00"), ("D3_CLOSE",3,"15:00")):
        ends[k] = at(future[n-1], clock) if len(future) >= n else None
    return first, ends


def project(ledger, days, kind):
    light = kind == "light"
    table, state, field = (("native_light_round_jobs","RECORDED","observations") if light
                           else ("native_round_jobs","PUBLISHED","decisions"))
    ns = ledger.ns
    with ledger._connect() as conn, conn.transaction():
        row = conn.execute(f"""SELECT j.run_id,j.trade_date,j.slot,j.created_at,j.updated_at,
            j.context,j.{field} FROM {table} j WHERE ns=%s AND state=%s AND context IS NOT NULL
            AND NOT EXISTS (SELECT 1 FROM research_round_metrics m WHERE m.ns=j.ns AND m.kind=%s
                            AND m.run_id=j.run_id) ORDER BY j.trade_date DESC,j.slot LIMIT 1""",
            (ns,state,kind)).fetchone()
        if not row:
            return
        run, day, slot, created, updated, raw, output = row
        ctx = decode(raw)
        timing = None if light else conn.execute("""SELECT submitted_at,published_at,publish_seconds
            FROM native_round_publish_metrics WHERE ns=%s AND run_id=%s""",(ns,run)).fetchone()
        submitted = (timing[0] if timing and timing[0] else updated).astimezone(CHINA)
        published = (timing[1] if timing and timing[1] else updated).astimezone(CHINA)
        cutoff = moment(ctx.get("input_cutoff") or ctx.get("cutoff") or created.isoformat())
        day = day.isoformat()
        prior = max((d for d in days if d < day),default=None)
        regime = classify(stored_series(conn, cutoff),prior,"DUAL") if prior else {"flags":[FALLBACK]}
        group = "UNKNOWN" if FALLBACK in regime["flags"] else regime["market_regime"]
        inputs = ctx if light else ctx.get("analysis", {})
        boards = inputs.get("focus_sectors" if light else "sectors", [])
        items = {i["sector_id"]:i for i in decode(output) or []}
        version = ctx.get("schema_version","light-v1") if light else inputs.get("forecast_version","legacy")
        audit = ctx.get("_audit") or {}
        watch = inputs.get("inter_round_watch") or {}
        metrics = dict(input_bytes=len(encode({k:v for k,v in inputs.items() if not k.startswith("_")}).encode()),
                       output_bytes=len(encode(decode(output)).encode()), seconds=(updated-created).total_seconds(),
                       sectors=len(boards), returned=len(items), omitted=len(audit.get("omitted",[])),
                       watch_omitted=watch.get("omitted_count",0), review=ctx.get("review"),
                       capacity_alert=audit.get("capacity_alert"), risk=ctx.get("risk_state") or audit.get("risk_state"),
                       time_proxy=not light and not (timing and timing[0]), regime=regime,
                       publish_seconds=decode(timing[2]) if timing else None,
                       submit_to_publish_seconds=None if light else (published-submitted).total_seconds(),
                       prepare_started_at=audit.get("prepare_started_at"), submitted_at=submitted.isoformat(),
                       model=None, token_usage=None, usage_state="NOT_LINKED",
                       prompt_version=((ctx.get("request") or {}).get("etf_policy") or {}).get("prompt_version") or version,
                       input_digest=audit.get("digest") or fingerprint(inputs), cutoff=cutoff.isoformat(), version=version)
        if not conn.execute("""INSERT INTO research_round_metrics VALUES (%s,%s,%s,%s,%s,%s)
                             ON CONFLICT DO NOTHING RETURNING 1""",(ns,kind,run,day,slot,encode(metrics))).fetchone():
            return
        normalized, report_id = {}, None
        if not light:
            report = conn.execute("""SELECT e.payload->'sectors',e.id FROM native_round_jobs j JOIN events e
                ON e.ns=j.ns AND e.kind='report' AND e.id=j.report_id WHERE j.ns=%s AND j.run_id=%s""",
                (ns,run)).fetchone()
            if report:
                normalized, report_id = decode(report[0]) or {}, report[1]
        for board in boards:
            sid = board["sector_id"]
            item = items.get(sid, {})
            f = item if light else item.get("forecast", {})
            products = board.get("pairs", []) if light else (board.get("etf_options") or {}).get("products", [])
            pool = sorted({p["etf"] for p in products if p.get("ready", True)})
            choices = [item.get("watch_etf")] if light else (item.get("etf_choices") or [])
            actual = normalized.get(sid) or {}
            confirmed = (actual.get("phase") in ("NEW","STRENGTHEN") and actual.get("state") == "UP"
                         and not actual.get("judgment_review"))
            delta = (board.get("deltas") or {}).get("3m")
            baseline = ("WEAKENING" if board.get("data_state")=="WEAKENING" else
                        "TRACKED" if delta is not None and Decimal(delta)>=0 else "UNVERIFIED")
            common = dict(report_id=report_id, cutoff=cutoff.isoformat(), published_at=None if light else published.isoformat(),
                          snapshot_id=ctx.get("snapshot_id") or (ctx.get("market") or {}).get("snapshot_id"),
                          risk_baseline=baseline, scan_id=ctx.get("scan_id"), schema=version, horizon=f.get("expected_horizon"), confidence=f.get("confidence"), pool=pool,
                          risk_tier=audit.get("tiers", {}).get(sid), data_state=board.get("data_state"),
                          risk_flag=item.get("risk_flag"), note=item.get("signal_note"),
                          confirmed=confirmed, phase=actual.get("phase"), returned=bool(item),
                          refs=item.get("evidence_refs",[]), name=board.get("sector_name"),
                          risk_state=metrics["risk"], time_proxy=metrics["time_proxy"],
                          policy_version=ctx.get("policy_version") or ((ctx.get("request") or {}).get("etf_policy") or {}).get("policy_version"),
                          mapping_version=ctx.get("mapping_version") or (ctx.get("mapping") or {}).get("version"))
            targets = [("sector",sid,f.get("direction","UNMAPPED"))]
            for code in pool:
                targets.append(("etf" if code in choices else "control",code,
                                f.get("etf_direction","UNMAPPED") if code in choices else "UNMAPPED"))
            for target, key, direction in targets:
                conn.execute("""INSERT INTO research_forecasts(ns,kind,run_id,trade_date,slot,sector_id,
                    target_kind,target_key,schema_version,submitted_at,regime,body)
                    VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING""",
                    (ns,kind,run,day,slot,sid,target,key,version,submitted,group,encode(dict(common,direction=direction,
                        evidence=board.get("ref") if target=="sector" else next(
                            (p for p in products if p.get("etf")==key),None)))))
        review = ctx.get("review") or {}
        for index, obs in enumerate(watch.get("observations") or []):
            sid = obs["sector_id"]
            if watch.get("light_run_id"):
                actual = normalized.get(sid) or {}
                bullish = actual.get("phase") in ("NEW","STRENGTHEN") and actual.get("state")=="UP" and not actual.get("judgment_review")
                bearish = actual.get("phase") in ("WEAKEN","RETREAT")
                conn.execute("""INSERT INTO research_review_links VALUES (%s,%s,%s,%s,%s)
                    ON CONFLICT DO NOTHING""",(ns,run,watch["light_run_id"],sid,encode(dict(
                        rank=index+1,mode=review.get("mode","off"),reason=review.get("reasons",{}).get(sid),
                        phase=actual.get("phase"), confirmed=bullish, weakening=bearish,
                        original=sid in review.get("original",[]), retained=sid in review.get("baseline",[]),
                        trial=sid in review.get("trial",[]), admitted=sid in items,
                        light_direction=obs.get("direction"), light_scan_id=watch.get("light_scan_id"),
                        current_scan_id=watch.get("current_scan_id"), formal_report=report_id,
                        replaced=sorted(set(review.get("baseline",()))-set(review.get("trial",())))))))


def board_frames(conn, days, minutes):
    """Read only the requested time slices. 041/042 values are percentage points."""
    result, confirmed = {}, set()
    for endpoint, scope, raw in conn.execute("""SELECT endpoint,scope,body FROM supplier_market_batches
        WHERE provider='kaipanla' AND collected_at>=%s AND ((endpoint='041'
          AND scope->>'trade_date'=ANY(%s) AND scope->>'minute'=ANY(%s)
          AND scope->>'purpose'='intraday-boards') OR (endpoint='042' AND scope->>'Date'=ANY(%s)
          AND scope->>'RStart'='0925' AND scope->>'REnd'='1500')) ORDER BY endpoint,collected_at""",
        (at(days[0],"00:00"),days,sorted(minutes),days)):
        scope, body = decode(scope), decode(raw)
        closing = endpoint=="042"
        day = scope["Date" if closing else "trade_date"]
        if ((body.get("raw") or {}).get("Day") if closing else body.get("trade_days")) != [day]:
            continue
        when = at(day,"15:00" if closing else scope["minute"])
        frame = result.setdefault(when,{})
        for row in body.get("rows",[]):
            if len(row) >= 4 and row[3] not in ("",None,"--"):
                code = "kaipanla:"+str(row[0])
                try:
                    value = Decimal(str(row[3])) / 100
                    if value.is_finite() and value > -1:
                        frame[code] = value
                        if closing:
                            confirmed.add((day,code))
                except ArithmeticError:
                    continue
    return result,confirmed


def board_returns(frames, confirmed, start, end, days):
    closes = [at(d,"15:00") for d in days if start.date().isoformat()<=d<end.date().isoformat()]
    times = closes+[end]
    changes, provisional = {}, set()
    for sid, value in frames.get(start,{}).items():
        factor = Decimal(1)/(1+value)
        for stamp in times:
            change = frames.get(stamp,{}).get(sid)
            if change is None:
                break
            factor *= 1+change
            if stamp.time()==time(15) and (stamp.date().isoformat(),sid) not in confirmed:
                provisional.add(sid)
        else:
            changes[sid] = factor-1
    return changes,median(changes.values()) if changes else None,provisional.intersection(changes)


def save_outcome(conn, fid, window, state, due, body):
    conn.execute("""INSERT INTO research_outcomes AS old(forecast_id,window_code,evaluation_version,state,due_at,body)
        VALUES(%s,%s,%s,%s,%s,%s) ON CONFLICT(forecast_id,window_code,evaluation_version)
        DO UPDATE SET revision=old.revision+1,state=excluded.state,body=excluded.body,
        due_at=excluded.due_at,updated_at=clock_timestamp()
        WHERE (old.state,old.body,old.due_at) IS DISTINCT FROM (excluded.state,excluded.body,excluded.due_at)""",
        (fid,window,VERSION,state,due,encode(body)))


def adjusted_prices(conn, ledger, codes, dates, now):
    from .etf_statistics import stored_rows
    if not codes:
        return {}, {}
    daily, factors = stored_rows(ledger, codes, now)
    multipliers = {(s,r["trade_date"]):Decimal(r["adj_factor"]) for s,rows in factors.items() for r in rows}
    prices, refs = {}, {}
    for code, day, raw, batch in conn.execute("""SELECT symbol,trade_date,payload,batch_id FROM stk_pen_observations
             WHERE ns=%s AND dataset='KLINE_1M' AND quality='VALID' AND symbol=ANY(%s)
             AND trade_date=ANY(%s::date[]) AND payload->>'adjust'='none' AND available_at<=%s
             ORDER BY available_at""",(ledger.ns,sorted(codes),dates,now)):
        day = day.isoformat()
        bars = decode(raw)["bars"]
        label = coverage(bars)
        factor = multipliers.get((code,day))
        if not label or not factor:
            continue
        refs[code,day] = dict(day=day,batch=batch,factor=str(factor),label=label)
        for bar in bars:
            start = moment(bar["bar_at"]) - timedelta(minutes=int(label=="END"))
            if time(9,30)<=start.time()<time(11,30) or time(13)<=start.time()<time(15):
                prices[code,start,"low"] = Decimal(bar["low"])*factor
                prices[code,start,"high"] = Decimal(bar["high"])*factor
                prices[code,start,"open"] = Decimal(bar["open"])*factor
                prices[code,start+timedelta(minutes=1),"close"] = Decimal(bar["close"])*factor
    for code, rows in daily.items():
        for r in rows:
            day = r["trade_date"]
            factor = multipliers.get((code,day))
            if day in dates and factor:
                prices[code,at(day,"09:30"),"daily_open"] = Decimal(r["open_cny"])*factor
                prices[code,at(day,"15:00"),"daily_close"] = Decimal(r["close_cny"])*factor
                refs.setdefault((code,day), dict(day=day,factor=str(factor)))["daily"] = r["batch"]
    for code, rows in factors.items():
        for r in rows:
            if (code,r["trade_date"]) in refs:
                refs[code,r["trade_date"]]["factor_batch"] = r["batch"]
    return prices, refs


def score(change, prediction, band, risk=False):
    if band is None or prediction not in ("STRENGTHENING","WEAKENING","RANGE"):
        return {}
    direction = "WEAKENING" if change < -band else "STRENGTHENING" if change > band else "RANGE"
    if risk:
        predicted, actual = prediction=="WEAKENING", direction=="WEAKENING"
        return dict(actual=direction, hit=predicted==actual,
                    classification=("T" if predicted==actual else "F")+("P" if predicted else "N"))
    return dict(actual=direction,hit=direction==prediction)


def evaluate_run(ledger, run, days, now, bands=None):
    ns = ledger.ns
    with ledger._connect() as conn:
        rows = conn.execute("""SELECT id,submitted_at,slot,sector_id,target_kind,target_key,body
            FROM research_forecasts WHERE ns=%s AND run_id=%s""",(ns,run)).fetchall()
        if not rows:
            return
        submitted = rows[0][1].astimezone(CHINA)
        if bands is None:
            bands = applicable_bands(submitted.date().isoformat())
        first, ends = windows(submitted, days)
        if not first:
            with conn.transaction():
                for fid,*_ in rows:
                    for window, end in ends.items():
                        if end and end<=submitted:
                            save_outcome(conn,fid,window,"NO_VALID_WINDOW",end,dict(t0=None))
            return
        codes = {r[5] for r in rows if r[4]!="sector"}
        dates = [d for d in days if first.date().isoformat() <= d <= max(
            t for t in ends.values() if t).date().isoformat()]
        for d in dates:
            declare(conn,ns,d,codes)
        available = [d for d in dates if d <= now.date().isoformat()]
        prices, refs = adjusted_prices(conn,ledger,codes,available,now) if available else ({},{})
        minutes = {first.strftime("%H:%M"),"15:00"} | {v.strftime("%H:%M") for v in ends.values() if v}
        frames, confirmed = board_frames(conn,available,minutes) if available else ({},set())
        paths = {}
        for (code, stamp, field), price in prices.items():
            if stamp>=first and field=="high":
                paths.setdefault(code,[]).append((stamp,price,prices[code,stamp,"low"]))
        for window, end in ends.items():
            if not end:
                continue
            changes, benchmark, provisional = board_returns(frames,confirmed,first,end,days)
            field = ("daily_open" if window=="NEXT_OPEN" else "daily_close" if window.endswith("CLOSE") else "close")
            gains, movements, endings, interim = {}, {}, {}, set()
            duration = trading_minutes(first,end,dates)
            for code in codes:
                p0, p1 = prices.get((code,first,"open")),prices.get((code,end,field))
                if p1 is None and field in ("daily_open","daily_close"):
                    p1 = prices.get((code,end,"open" if field=="daily_open" else "close"))
                    if p1 is not None:
                        interim.add(code)
                if p0 and p1:
                    endings[code] = p1
                    gains[code] = p1/p0-1
                    path = [(hi,lo) for t,hi,lo in paths.get(code,[]) if t<end]
                    if duration and len(path)==duration:
                        movements[code] = dict(path_gap=False,mfe=str(max(h for h,_ in path)/p0-1),
                                               mae=str(min(l for _,l in path)/p0-1))
            with conn.transaction():
                for fid, _, slot, sid, target, key, raw in rows:
                    sample = decode(raw)
                    body = dict(t0=first.isoformat(),crosses_session_day=submitted.date()!=end.date(),
                                primary=sample["horizon"]==window)
                    value = changes.get(key) if target=="sector" else gains.get(key)
                    if end<=first:
                        status = "NO_VALID_WINDOW"
                    elif now<end:
                        status = "PENDING"
                    elif value is None:
                        status = "MISSING" if now>end+timedelta(days=7) else "PENDING_SOURCE"
                        body["missing_reason"] = ("BOARD_ENDPOINT_OR_CHAIN" if target=="sector" else
                             "MINUTE_OR_FACTOR" if not prices.get((key,first,"open")) or field=="close" else "DAILY_OR_FACTOR")
                    else:
                        temporary = bool(provisional) if target=="sector" else key in interim
                        status = "PROVISIONAL" if temporary else "FINAL"
                        if temporary:
                            body["awaiting"] = "042" if target=="sector" else "ETF_DAILY"
                        body.update(gain=str(value),benchmark=str(benchmark) if benchmark is not None else None,
                                    coverage=len(changes), universe_size=len(frames.get(first,{})))
                        if target!="sector":
                            pool = [gains[c] for c in sample["pool"] if c in gains and c not in interim]
                            if temporary:
                                pool = []
                            body.update(movements.get(key,dict(path_gap=True)))
                            body.update(sources=[refs[key,d] for d in dates if (key,d) in refs and d<=end.date().isoformat()],
                                        raw_start=str(prices[key,first,"open"]/Decimal(refs[key,first.date().isoformat()]["factor"])),
                                        raw_end=str(endings[key]/Decimal(refs[key,end.date().isoformat()]["factor"])),
                                        start_price=str(prices[key,first,"open"]),end_price=str(endings[key]),
                                        rank=1+sum(v>value for v in pool) if len(pool)>1 else None,
                                        pool_size=len(pool), pool_count=len(sample["pool"]),
                                        best=value==max(pool) if len(pool)>1 else None,
                                        beat_market=value>benchmark if benchmark is not None and not provisional else None,
                                        pool_excess=str(value-median(pool)) if len(pool)>1 else None,
                                        tracking_gap=str(value-changes[sid]) if sid in changes and sid not in provisional else None)
                        else:
                            value -= benchmark
                            body["relative"] = str(value)
                        if body["primary"] and status=="FINAL":
                            band = bands.get((target,window))
                            if slot!="14:50":
                                body.update(score(value,sample["direction"],band))
                            elif target=="sector" and sample.get("risk_baseline")=="TRACKED":
                                body.update(score(value,sample["direction"],band,True))
                            elif target=="sector" and sample.get("risk_baseline")=="WEAKENING" and band is not None:
                                body["continued"] = value < -band
                    save_outcome(conn,fid,window,status,end,body)


class ValidationRefresh:
    """One small projection per turn. Only run after close or before the trading day."""
    def __init__(self, ledger, calendar, collector, paused):
        self.ledger, self.calendar = ledger, calendar
        self.collector, self.paused = collector, paused
        self.next_tick = 0
        self.last = None

    def tick(self, tick):
        if tick < self.next_tick or self.paused():
            return
        self.next_tick = tick + 30
        now = datetime.now(CHINA)
        if time(9)<=now.time()<time(15,10) or now.time()>=time(23,30):
            return
        try:
            days = sorted(runtime_calendar(self.ledger,self.calendar,now))
            closed = [d for d in days if at(d,"15:00")<=now]
            if not closed:
                return
            for kind in ("light","formal"):
                project(self.ledger,days,kind)
            with self.ledger._connect() as conn:
                run = conn.execute("""SELECT run_id::text FROM research_forecasts WHERE ns=%s
                  AND trade_date >= %s ORDER BY (run_id::text > %s) DESC,run_id::text LIMIT 1""",
                  (self.ledger.ns,closed[-10:][0],self.last or "")).fetchone()
            if run and not self.paused():
                self.last = run[0]
                evaluate_run(self.ledger,self.last,days,now)
            if self.collector:
                def stop_collection():
                    wall = datetime.now(CHINA).time()
                    return self.paused() or time(9)<=wall<time(15,10) or wall>=time(23,30)
                collect_due(self.collector,closed[-1],stop_collection)
        except Exception:
            LOG.exception("Independent research validation failed")
