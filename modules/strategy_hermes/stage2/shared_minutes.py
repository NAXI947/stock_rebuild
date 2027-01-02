"""Durable, report-independent KLINE_1M demand. Only the shared collector makes HTTP calls."""
from datetime import datetime
from time import monotonic
from decimal import Decimal, InvalidOperation
from uuid import uuid4
import logging

from ..ledger import encode
from ..simulator import CHINA
from .inputs import document
from .penetration_collect import BATCH_SIZE, _save_observation, _emit_dataset_outbox


def time_bounds(day):
    return {key: int(datetime.fromisoformat(day+"T"+clock).replace(tzinfo=CHINA).timestamp()*1000)
            for key, clock in (("start_time", "09:15"), ("end_time", "15:01"))}


def etf_units(bars):
    """Retain vendor volume. Infer the multiplier only if traded bars agree."""
    possible = {1, 100}
    try:
        for bar in bars:
            volume, amount = Decimal(bar["volume"]), Decimal(bar["amount"])
            if volume <= 0 or amount <= 0:
                continue
            lo, hi = Decimal(bar["low"]), Decimal(bar["high"])
            possible = {m for m in possible if lo-Decimal(".002") <= amount/volume/m <= hi+Decimal(".002")}
    except (InvalidOperation, KeyError, TypeError):
        possible.clear()
    return {1: ("CNY_ETF_UNIT", 1), 100: ("CNY_ETF_LOT_100", 100)}.get(
        next(iter(possible)) if len(possible) == 1 else None, ("CNY_ETF_RAW", None))


def declare(conn, ns, day, codes, consumer="research", asset="ETF"):
    if codes:
        conn.execute("""INSERT INTO shared_minute_demands(ns,trade_date,symbol,asset,consumer)
            SELECT %s,%s,unnest(%s::text[]),%s,%s ON CONFLICT(ns,trade_date,symbol,consumer)
            DO UPDATE SET state='PENDING', next_attempt=now()
            WHERE shared_minute_demands.state='CANCELLED'""",
                     (ns, day, sorted(set(codes)), asset, consumer))


def suspend_research(ledger):
    """Retain the watermark and all leased or other consumers' work."""
    with ledger._connect() as conn:
        conn.execute("""UPDATE shared_minute_demands SET state='CANCELLED'
            WHERE ns=%s AND consumer='research' AND state='PENDING' AND lease IS NULL""",(ledger.ns,))


def coverage(bars):
    """Recognize either left- or right-labelled one-minute series, excluding auction rows."""
    times = {b["bar_at"][11:16] for b in bars}
    for shift in (0, 1):
        if all(f"{m//60:02}:{m%60:02}" in times for start in (570,780)
               for m in range(start+shift, start+120+shift)):
            return "END" if shift else "START"
    return None


def collect_due(collector, latest_day, paused):
    """One bounded request per maintenance tick. Atomic lease, then network without DB locks."""
    if paused():
        return
    ledger = collector.ledger
    ns = ledger.ns
    lease = str(uuid4())
    with ledger._connect() as conn, conn.transaction():
        if not conn.execute("SELECT pg_try_advisory_xact_lock(hashtextextended(%s,0))",
                            (ns+":shared-minutes",)).fetchone()[0]:
            return
        row = conn.execute("""SELECT trade_date,asset FROM shared_minute_demands d
          WHERE ns=%s AND state='PENDING' AND next_attempt<=now() AND trade_date<=%s
            AND NOT EXISTS (SELECT 1 FROM shared_minute_demands w WHERE w.ns=d.ns
              AND w.trade_date=d.trade_date AND w.lease IS NOT NULL AND w.next_attempt>now())
          ORDER BY trade_date DESC,asset LIMIT 1""", (ns, latest_day)).fetchone()
        if not row:
            return
        day, asset = row
        wanted = {r[0] for r in conn.execute("""SELECT symbol FROM shared_minute_demands
            WHERE ns=%s AND trade_date=%s AND asset=%s AND state='PENDING' AND next_attempt<=now()""",
            (ns, day, asset))}
        present = {r[0] for r in conn.execute("""SELECT symbol,payload FROM stk_pen_observations
            WHERE ns=%s AND trade_date=%s AND dataset='KLINE_1M' AND quality='VALID'
            AND symbol=ANY(%s) AND available_at<=now() AND source_at<=received_at AND received_at<=available_at
            AND payload->>'period'='1m' AND payload->>'adjust'='none'""",
            (ns, day, sorted(wanted))) if coverage(document(r[1])["bars"])}
        if present:
            conn.execute("""UPDATE shared_minute_demands SET state='DONE',lease=NULL,last_error=NULL
                WHERE ns=%s AND trade_date=%s AND asset=%s AND symbol=ANY(%s)""",
                (ns,day,asset,sorted(present)))
        missing = sorted(wanted-present)
        if not missing:
            return
        universe = (asset == "ETF" and day.isoformat() == latest_day and len(missing) > 1 and
                    conn.execute("""INSERT INTO shared_minute_batches(ns,trade_date,request_key,body)
                       VALUES (%s,%s,'CN_ETF','{}') ON CONFLICT DO NOTHING RETURNING 1""",
                       (ns,day)).fetchone() is not None)
        if not universe:
            missing = missing[:BATCH_SIZE["KLINE_1M"]]
        conn.execute("""UPDATE shared_minute_demands SET lease=%s,next_attempt=now()+interval '3 minutes'
            WHERE ns=%s AND trade_date=%s AND asset=%s AND symbol=ANY(%s) AND state='PENDING'""",
            (lease,ns,day,asset,missing))
    error = None
    started = monotonic()
    requests = collector.stats["physical_requests"]
    try:
        batch, items = collector._fetch_klines_1m(missing, day.isoformat(), etf=asset=="ETF", universe=universe)
    except Exception as exc:
        collector.stats["failures"] += 1
        status = (getattr(exc, "details", None) or {}).get("http_status")
        error, batch, items = "HTTP_"+str(status) if status else getattr(exc,"kind",type(exc).__name__), None, []
        logging.getLogger(__name__).warning("Shared minute request failed: %s", error)
    valid = [r for r in items if coverage(r["payload"]["bars"])]
    with ledger._connect() as conn, conn.transaction():
        if not conn.execute("""SELECT 1 FROM shared_minute_demands WHERE ns=%s AND lease=%s
                 AND next_attempt>now() LIMIT 1 FOR UPDATE""", (ns,lease)).fetchone():
            return
        for obs in valid:
            _save_observation(conn, ns, obs)
        covered = {r["symbol"] for r in valid}
        manifest = dict(batch=batch, dataset="KLINE_1M", version=1, bounds=time_bounds(day.isoformat()),
                        missing=sorted(set(missing)-covered), elapsed_ms=round((monotonic()-started)*1000),
                        physical_requests=collector.stats["physical_requests"]-requests, reused=len(present),
                        valid_requested=len(set(missing)&covered), adjust="none", requested=len(missing), returned=len(items), valid=len(valid),
                        error=error, universe=universe, asset=asset, day=day.isoformat())
        conn.execute("""INSERT INTO shared_minute_batches(ns,trade_date,request_key,body)
            VALUES (%s,%s,%s,%s) ON CONFLICT(ns,trade_date,request_key) DO UPDATE SET body=excluded.body""",
            (ns,day,"CN_ETF" if universe else lease,encode(manifest)))
        if valid:
            _emit_dataset_outbox(conn,ns,"minutes:"+batch,batch,datetime.now(CHINA),manifest)
            conn.execute("""UPDATE shared_minute_demands SET state='DONE',lease=NULL,last_error=NULL
                WHERE ns=%s AND lease=%s AND symbol=ANY(%s)""",(ns,lease,[r["symbol"] for r in valid]))
        conn.execute("""UPDATE shared_minute_demands SET attempts=attempts+1,lease=NULL,
            state=CASE WHEN attempts>=2 THEN 'MISSING' ELSE 'PENDING' END,
            next_attempt=now()+interval '5 minutes',last_error=%s WHERE ns=%s AND lease=%s""",
            (error or "INCOMPLETE_SESSION",ns,lease))
        if universe and error in ("HTTP_403", "HTTP_401"):
            # Permission failures do not consume the historical repair budget.
            conn.execute("""UPDATE shared_minute_demands SET next_attempt=now(),attempts=attempts-1
                WHERE ns=%s AND trade_date=%s AND asset=%s AND state='PENDING'
                AND symbol=ANY(%s) AND last_error=%s AND attempts>0""", (ns,day,asset,missing,error))
