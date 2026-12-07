"""Retain ETF market and book observations for the rest of a qualifying sale's session."""
import os
import re
from datetime import datetime, time, timedelta, timezone
from decimal import Decimal, InvalidOperation

CHINA = timezone(timedelta(hours=8))
REASONS = ('TARGET_PROFIT_REDUCE', 'TRAILING_TAKE_PROFIT', 'TIME_EXIT_MAX_DAYS', 'TIME_EXIT_STAGNANT')
BOOK_FRESH_SECONDS = 5
QUOTE_FRESH_SECONDS = 12
LOW_PRIORITY_SECONDS = 15
MAX_BATCH = 100
CODE = re.compile(r'[0-9]{6}\.(?:SH|SZ)\Z')


def stamp(value):
    dt = datetime.fromisoformat(value) if isinstance(value, str) else value
    if not isinstance(dt, datetime) or dt.tzinfo is None or dt.utcoffset() is None:
        raise ValueError('aware observation timestamp required')
    return dt.astimezone(CHINA).isoformat(timespec='microseconds')


def init(db):
    db.executescript("""
    CREATE TABLE IF NOT EXISTS mq_exits(
        ns TEXT NOT NULL, cycle_id TEXT NOT NULL, etf TEXT NOT NULL, order_id TEXT NOT NULL,
        trigger_at TEXT NOT NULL, trigger_quote_at TEXT NOT NULL, filled_at TEXT NOT NULL,
        fill_quote_at TEXT NOT NULL, fill_price TEXT NOT NULL, quantity INTEGER NOT NULL, reason TEXT NOT NULL,
        PRIMARY KEY(ns,order_id,filled_at));
    CREATE TABLE IF NOT EXISTS mq_quotes(
        ns TEXT NOT NULL,etf TEXT NOT NULL,observed_at TEXT NOT NULL,price_cny TEXT NOT NULL,
        amount_cny TEXT,volume_shares TEXT,source TEXT NOT NULL,received_at TEXT,high_cny TEXT,
        PRIMARY KEY(ns,etf,observed_at));
    CREATE TABLE IF NOT EXISTS mq_books(
        ns TEXT NOT NULL,etf TEXT NOT NULL,observed_at TEXT NOT NULL,bid1_cny TEXT,
        ask1_cny TEXT,source TEXT NOT NULL,received_at TEXT,bid1_depth_cny TEXT,
        PRIMARY KEY(ns,etf,observed_at));
    CREATE TABLE IF NOT EXISTS mq_cursor(
        ns TEXT NOT NULL,etf TEXT NOT NULL,day TEXT NOT NULL,event_id TEXT NOT NULL,
        PRIMARY KEY(ns,etf,day));
    CREATE TABLE IF NOT EXISTS mq_requests(
        ns TEXT NOT NULL,endpoint TEXT NOT NULL,slot INTEGER NOT NULL,requested_at TEXT NOT NULL,
        codes TEXT NOT NULL,result TEXT NOT NULL,retry_after INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY(ns,endpoint,slot));
    CREATE INDEX IF NOT EXISTS mq_retry ON mq_requests(ns,retry_after) WHERE retry_after>0;
    CREATE TABLE IF NOT EXISTS mq_trading_priority(ns TEXT PRIMARY KEY, since_at TEXT NOT NULL);
    """)


SALES_SQL = """
WITH a AS (SELECT body FROM v22_accounts WHERE ns=%s),
orders AS (SELECT o->>'id' id,o FROM a,jsonb_array_elements(body->'orders') o
           WHERE o->>'reason'=ANY(%s)),
positions AS (
    SELECT p FROM a,jsonb_each(body->'positions') x(code,p)
    UNION ALL
    SELECT p FROM a,jsonb_array_elements(body->'closed_cycles') p
    WHERE p->>'closed_at'>=%s)
SELECT p->>'day',o,f FROM positions,jsonb_array_elements(p->'book'->'fills') f
JOIN orders ON id=f->>'order_id'
WHERE f->>'at'>=%s AND (f->>'at')::timestamptz<=%s
ORDER BY f->>'at',id
"""


def _number(value, allow_zero=False):
    try:
        n = Decimal(str(value))
        if n.is_finite() and (n > 0 or (allow_zero and n == 0)):
            return str(n)
    except (InvalidOperation, ValueError):
        pass
    return None


def _save(db, ns, code, row, source, day, now):
    received = row.get('received_at')
    received = stamp(received) if received else None
    # Accept a delayed source clock. Keep its original time and never carry forward its values.
    for key in ('observed_at','book_observed_at'):
        if not row.get(key):
            continue
        at = stamp(row[key])
        if at[:10] != day or at > (received or stamp(now)) or not '09:30' <= at[11:16] <= '15:00':
            continue
        if key == 'observed_at':
            price = _number(row.get('price_cny'))
            if price is None:
                continue
            amount = _number(row.get('amount_cny'), True) if row.get('amount_unit_verified') is True else None
            volume = _number(row.get('volume_shares'), True) if row.get('volume_unit_verified') is True else None
            db.execute("""INSERT INTO mq_quotes VALUES(?,?,?,?,?,?,?,?,?)
                ON CONFLICT(ns,etf,observed_at) DO UPDATE SET
                amount_cny=COALESCE(mq_quotes.amount_cny,excluded.amount_cny),
                volume_shares=COALESCE(mq_quotes.volume_shares,excluded.volume_shares)
                WHERE mq_quotes.price_cny=excluded.price_cny AND
                   ((mq_quotes.amount_cny IS NULL AND excluded.amount_cny IS NOT NULL) OR
                    (mq_quotes.volume_shares IS NULL AND excluded.volume_shares IS NOT NULL))""",
                (ns,code,at,price,amount,volume,source,received,_number(row.get('high_cny'))))
        else:
            bid, ask = _number(row.get('bid1_cny')), _number(row.get('ask1_cny'))
            if bid is None and ask is None:
                continue
            db.execute("""INSERT INTO mq_books VALUES(?,?,?,?,?,?,?,?)
                ON CONFLICT(ns,etf,observed_at) DO UPDATE SET
                  bid1_cny=COALESCE(mq_books.bid1_cny,excluded.bid1_cny),
                  ask1_cny=COALESCE(mq_books.ask1_cny,excluded.ask1_cny),
                  bid1_depth_cny=COALESCE(mq_books.bid1_depth_cny,excluded.bid1_depth_cny)
                WHERE (mq_books.bid1_cny IS NULL AND excluded.bid1_cny IS NOT NULL)
                   OR (mq_books.ask1_cny IS NULL AND excluded.ask1_cny IS NOT NULL)""",
                (ns,code,at,bid,ask,source,received,_number(row.get('bid1_depth_cny'))))


def _capture_saved(pg, db, ns, starts, now):
    day = now.date().isoformat()
    for code, start in starts.items():
        old = db.execute("SELECT event_id FROM mq_cursor WHERE ns=? AND etf=? AND day=?",
                         (ns,code,day)).fetchone()
        # Production emits quotes:<arrival time>. This range uses the existing (ns,event_id,etf) index.
        lower = old[0] if old else 'quotes:' + start[:19]
        upper = 'quotes:' + (now + timedelta(seconds=1)).isoformat()[:19]
        rows = pg.execute("""SELECT event_id,quote FROM v22_quotes
            WHERE ns=%s AND event_id>%s AND event_id<%s AND etf=%s ORDER BY event_id""",
            (ns,lower,upper,code)).fetchall()
        for _, row in rows:
            _save(db,ns,code,row,'v22_quotes',day,now)
        if rows:
            db.execute("""INSERT INTO mq_cursor VALUES(?,?,?,?) ON CONFLICT(ns,etf,day)
                DO UPDATE SET event_id=max(event_id,excluded.event_id)""",(ns,code,day,rows[-1][0]))
        # The older five-round observations help recover sparse real points after a process outage.
        # At most five intraday rows per code/day normally pass this indexed range.
        sparse = pg.execute("""SELECT observed_at,price_cny,amount_cny,volume_shares,collected_at
            FROM supplier_etf_quote_observations o JOIN supplier_market_batches USING(batch_id)
            WHERE o.provider='tickflow' AND code=%s AND observed_at BETWEEN %s AND %s
            AND collected_at<=%s""",
            (code,start,now,now))
        for observed,price,amount,volume,received in sparse:
            _save(db,ns,code,dict(observed_at=observed,price_cny=price,amount_cny=amount,
                volume_shares=volume,received_at=received,amount_unit_verified=amount is not None,
                volume_unit_verified=volume is not None),'supplier_etf_quote_observations',day,now)
    rows = pg.execute("""SELECT k,body->'quotes'->k,body->>'received_at'
        FROM snapshot_state CROSS JOIN unnest(%s::text[]) k
        WHERE ns=%s AND dataset='etf-live' AND body->>'trade_date'=%s""",(list(starts),ns,day))
    for code,row,received in rows:
        if row and (not received or stamp(received) <= stamp(now)):
            _save(db,ns,code,{**row,'received_at':received},'snapshot_state:etf-live',day,now)


def _trading_needs_book(pg,ns,now):
    return pg.execute("""SELECT EXISTS(SELECT 1 FROM v22_accounts,
        jsonb_array_elements(body->'orders') o WHERE ns=%s AND o->>'state'='PENDING'
        AND (o->>'action'='BUY' OR EXISTS(SELECT 1 FROM
             jsonb_array_elements(body->'positions'->(o->>'etf')->'book'->'lots') l
             WHERE (l->>'remaining')::int>0 AND l->>'sellable_from'<=%s)))""",
        (ns,now.date().isoformat())).fetchone()[0]


class TickFlowSource:
    """Request one bounded batch. Credentials and full provider error payloads remain private."""
    def __init__(self, config_path):
        self.config = config_path

    def fetch(self, endpoint, codes, now):
        from modules.strategy_hermes.stage2.market_bootstrap import (
            TICKFLOW_URL, fetch, normalize_tickflow, normalize_tickflow_depth, tickflow_config)
        from urllib.parse import urlencode
        from urllib.request import Request
        import json
        if not 0 < len(codes) <= MAX_BATCH or not all(CODE.fullmatch(code) for code in codes):
            raise ValueError('invalid watchlist scope')
        if now.date() != datetime.now(CHINA).date():
            raise ValueError('historical date outside live quote scope')
        headers = {'Accept':'application/json','Content-Type':'application/json',
                   'x-api-key':tickflow_config(self.config),'User-Agent':'stock-v4-monthly-review/1.0'}
        if endpoint == 'depth':
            url = TICKFLOW_URL.removesuffix('/quotes') + '/depth/batch?' + urlencode({'symbols':','.join(codes)},safe=',')
            req = Request(url,headers=headers)
            normalize = normalize_tickflow_depth
        elif endpoint == 'quotes':
            req = Request(TICKFLOW_URL,data=json.dumps({'symbols':codes}).encode(),headers=headers)
            normalize = normalize_tickflow
        else:
            raise ValueError('unknown endpoint')
        result = fetch(req,timeout=4)
        received = datetime.now(CHINA)
        rows,_ = normalize(result,codes,received)
        return [dict(row,received_at=stamp(received)) for row in rows]


def build_source(config_path=None):
    return TickFlowSource(config_path or os.environ['APP_TICKFLOW_CONFIG'])


def _probe(db,ns,endpoint,codes,now,source,spacing=5):
    if not codes:
        return None
    # Persist the reservation before HTTP so retries, duplicate timers and process kills share one budget.
    seconds = int(now.timestamp())
    slot = seconds // 5
    if db.execute("SELECT 1 FROM mq_requests WHERE ns=? AND retry_after>0 AND retry_after>? LIMIT 1",
                  (ns,seconds)).fetchone():
        return 'PACING'
    last = db.execute("""SELECT requested_at FROM mq_requests WHERE ns=? AND endpoint=?
                         ORDER BY slot DESC LIMIT 1""", (ns,endpoint)).fetchone()
    if last and (now-datetime.fromisoformat(last[0])).total_seconds() < spacing:
        return 'PACING'
    codes = sorted(codes)[:MAX_BATCH]
    with db:
        reservation = db.execute("""INSERT OR IGNORE INTO mq_requests
          (ns,endpoint,slot,requested_at,codes,result) VALUES(?,?,?,?,?,?)""",
          (ns,endpoint,slot,stamp(now),','.join(codes),'STARTED'))
    if not reservation.rowcount:
        return 'PACING'
    result, retry = 'OK', 0
    try:
        rows = source.fetch(endpoint,codes,now)
        with db:
            for row in rows:
                if row.get('code') in codes:
                    _save(db,ns,row['code'],row,'tickflow:'+endpoint,now.date().isoformat(),now)
        fresh = set()
        for row in rows:
            key = 'book_observed_at' if endpoint == 'depth' else 'observed_at'
            if row.get('code') not in codes or not row.get(key):
                continue
            source_at = datetime.fromisoformat(stamp(row[key]))
            age = (now - source_at).total_seconds()
            on_close = endpoint == 'quotes' and source_at.date()==now.date() and source_at.time()==time(15)
            if ((-4 <= age <= BOOK_FRESH_SECONDS or on_close)
                and _number(row.get('bid1_cny' if endpoint=='depth' else 'price_cny'))):
                fresh.add(row['code'])
        result = 'OK' if len(fresh)==len(codes) else 'PARTIAL' if fresh else 'MISSING_OR_STALE'
    except (OSError, ValueError, RuntimeError, KeyError) as exc:
        result = 'SOURCE_ERROR'
        details = getattr(exc,'details',{}) or {}
        retry = seconds + (max(5,min(86400,int(details.get('retry_after_seconds',60))))
                           if details.get('http_status') == 429 else 15)
    with db:
        db.execute("UPDATE mq_requests SET result=?,retry_after=? WHERE ns=? AND endpoint=? AND slot=?",
                   (result,retry,ns,endpoint,slot))
    return result


def _trade_priority(db, ns, now, pending):
    """Yield the first interval, then honor the lower review budget for a long-lived order."""
    with db:
        if not pending:
            db.execute("DELETE FROM mq_trading_priority WHERE ns=?", (ns,))
            return False
        saved = db.execute("SELECT since_at FROM mq_trading_priority WHERE ns=?", (ns,)).fetchone()
        if not saved or datetime.fromisoformat(saved[0]).date() != now.date():
            db.execute("""INSERT INTO mq_trading_priority VALUES(?,?) ON CONFLICT(ns)
                          DO UPDATE SET since_at=excluded.since_at""", (ns,stamp(now)))
            return True
    return (now-datetime.fromisoformat(saved[0])).total_seconds() < LOW_PRIORITY_SECONDS


def collect(pg, db, ns, now, source=None):
    """SQLite is dedicated to this job. PG uses autocommit or a caller-managed read-only connection."""
    now = datetime.fromisoformat(stamp(now))
    day = now.date().isoformat()
    sales = pg.execute(SALES_SQL,(ns,list(REASONS),day,day,now)).fetchall()
    starts = {}
    with db:
        for opened,order,fill in sales:
            code = fill['etf']
            if not CODE.fullmatch(code):
                continue
            actual,quote_at = stamp(fill['at']),stamp(fill['data_at'])
            trigger,trigger_quote = stamp(order['at']),stamp(order['data_at'])
            db.execute("INSERT OR IGNORE INTO mq_exits VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                       (ns,f'v22:{code}:{opened}',code,order['id'],trigger,trigger_quote,actual,
                        quote_at,str(fill['price']),int(fill['quantity']),order['reason']))
            start = min(quote_at,trigger_quote) if trigger_quote[:10] == day else quote_at
            starts[code] = min(starts.get(code,start),start)
        if starts:
            _capture_saved(pg,db,ns,starts,now)
    result = {'watch':sorted(starts),'fills':len(sales),'requests':{}}
    if not starts or source is None:
        return result
    wall = now.time()
    if not (time(9,30) <= wall <= time(11,30) or wall >= time(13)):
        return result
    fresh = stamp(now-timedelta(seconds=BOOK_FRESH_SECONDS))
    missing_books, missing_quotes, missing_close = [], [], []
    oldest_price = stamp(now-timedelta(seconds=QUOTE_FRESH_SECONDS))
    close_at = stamp(datetime.combine(now.date(),time(15),CHINA))
    for code in starts:
        if not db.execute("""SELECT 1 FROM mq_books WHERE ns=? AND etf=? AND observed_at>? AND observed_at<=?
                AND bid1_cny IS NOT NULL LIMIT 1""",(ns,code,fresh,stamp(now))).fetchone():
            missing_books.append(code)
        if not db.execute("""SELECT 1 FROM mq_quotes WHERE ns=? AND etf=?
                AND observed_at BETWEEN ? AND ? LIMIT 1""",(ns,code,oldest_price,stamp(now))).fetchone():
            missing_quotes.append(code)
        if not db.execute("SELECT 1 FROM mq_quotes WHERE ns=? AND etf=? AND observed_at>=? AND observed_at<?",
                          (ns,code,close_at,day+'T15:01')).fetchone():
            missing_close.append(code)
    if wall < time(14,57):
        # Read the live account only if a physical review request is actually due.
        if not (missing_books or missing_quotes):
            return result
        pending = _trading_needs_book(pg,ns,now)
        if _trade_priority(db,ns,now,pending):
            for endpoint, needed in [('depth',missing_books),('quotes',missing_quotes)]:
                if needed:
                    result['requests'][endpoint] = 'TRADING_PRIORITY'
            return result
        result['requests']['depth'] = _probe(db,ns,'depth',missing_books,now,source,
                                             LOW_PRIORITY_SECONDS if pending else 5)
        if missing_quotes:
            result['requests']['quotes'] = _probe(db,ns,'quotes',missing_quotes,now,source,
                                                  LOW_PRIORITY_SECONDS)
        return result
    if wall <= time(15,0,5):
        result['requests']['depth'] = _probe(db,ns,'depth',missing_books,now,source)
    if wall >= time(14,57) and missing_close:
        # One close recovery attempt per minute after the auction, for at most ten late polls.
        after_close = wall > time(15,0,5)
        count = db.execute("SELECT count(*),max(requested_at) FROM mq_requests WHERE ns=? AND endpoint='quotes' AND requested_at>=?",
                           (ns,close_at)).fetchone()
        if not after_close or (count[0]<10 and (not count[1] or now-datetime.fromisoformat(count[1])>=timedelta(minutes=1))):
            result['requests']['quotes'] = _probe(db,ns,'quotes',missing_close,now,source)
    return result
