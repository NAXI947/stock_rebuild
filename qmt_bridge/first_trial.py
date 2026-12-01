"""Commission exactly one operator-approved native QMT verification order."""
import argparse
import hashlib
import json
import os
import time
from datetime import date, datetime, time as day_time, timedelta
from decimal import Decimal, ROUND_CEILING
from pathlib import Path

from .protocol import SYMBOL, VERSION, decimal, dump, estimated_order_fee, integer, load, require, token, validate
from .runner import SHANGHAI
from .server import Account
from .service import pump
from .transport import LocalFiles

KEY = ('prod','live','first-trial')
SCHEMA = """create table if not exists qmt_first_trial(
    singleton boolean primary key check(singleton), manifest bytea not null)"""


def approved(m):
    a = m['live_trial']
    price = decimal(a['limit_price'], True)
    qty = integer(a['shares'], 1)
    day = date.fromisoformat(a['day'])
    require(a['approved'] is True and token(a['parent']) and a['side'] in ('BUY','SELL')
            and SYMBOL.fullmatch(a['symbol']) and qty % 100 == 0
            and day.isoformat()==a['day'] and day.weekday()<5, 'invalid single-order approval')
    if 'price_policy' in a:
        require(a['price_policy']=='BEST_ASK_WITHIN_LIMIT' and a['side']=='BUY', 'invalid trial price policy')
    require(tuple(m[k] for k in ('environment','bridge_mode','account_alias'))==KEY, 'wrong trial scope')
    require(m['allowed_etfs']==[a['symbol']] and len(m['account_hash'])==64
            and all(c in '0123456789abcdef' for c in m['account_hash']), 'wrong account or instrument scope')
    require(date.fromisoformat(m['opening_day'])==day, 'use same-day opening inventory')
    cash=decimal(m['opening_cash'])
    positions=m['opening_positions']
    require(isinstance(positions,list) and len({p['symbol'] for p in positions})==len(positions),'bad opening inventory')
    for p in positions:
        require(SYMBOL.fullmatch(p['symbol']) and integer(p['total'],1) and integer(p['sellable']) in (0,p['total'])
                and integer(p['version'],1)==1 and token(p['cycle']) and decimal(p['basis'])>=0,
                'opening position needs verified cost and availability')
        decimal(p['market_value'])
    held=next((p for p in positions if p['symbol']==a['symbol']),None)
    fee=estimated_order_fee(m, price*qty)
    budget=(price*qty+fee).quantize(Decimal('.01'),rounding=ROUND_CEILING)
    require(budget<=5000,'first-trial cap including estimated costs')
    if a['side']=='BUY':
        require(held is None and budget<=cash,'trial entry unavailable')
    else:
        require(held and held['sellable']>=qty and m.get('owned_exit')==a['symbol'],'sell ownership not confirmed')
    return budget


def fingerprint(m):
    return hashlib.sha256(dump(m)).hexdigest()


def register(conn,m):
    approved(m)
    with conn.transaction():
        conn.execute('select pg_advisory_xact_lock(87123091)')
        conn.execute(SCHEMA)
        row=conn.execute('select manifest from qmt_first_trial').fetchone()
        if row:
            require(bytes(row[0])==dump(m),'first-trial registration already bound to different terms')
            return
        acc=Account(conn,KEY,m['opening_cash'])
        acc.lock()
        for table in ('qmt_parent','qmt_position','qmt_recon','qmt_publish'):
            require(not conn.execute('select 1 from '+table+' where scope=%s limit 1',(acc.key,)).fetchone(),
                    'dedicated unused account required')
        for p in m['opening_positions']:
            day=date.fromisoformat(m['opening_day'])
            # Reconciliation uses bought_on only for same-day eligibility, not historical lot reporting.
            eligibility_day=day-timedelta(days=1) if p['sellable']==p['total'] else day
            conn.execute('insert into qmt_position(scope,symbol,cycle,version,shares,basis,bought_on) '
                         'values(%s,%s,%s,%s,%s,%s,%s)',(acc.key,p['symbol'],p['cycle'],p['version'],
                          p['total'],p['basis'],eligibility_day))
        conn.execute('insert into qmt_first_trial values(true,%s)',(dump(m),))


def order(m,now):
    budget=approved(m)
    a=m['live_trial']
    buy=a['side']=='BUY'
    cutoff=day_time(14,55) if buy else day_time(14,56,30)
    require(now.date().isoformat()==a['day'] and
            (day_time(9,30)<=now.time()<day_time(11,30) or day_time(13)<=now.time()<cutoff),'outside approved session')
    boundary=day_time(11,30) if now.time()<day_time(11,30) else cutoff
    expires=min(now+timedelta(seconds=30),datetime.combine(now.date(),boundary,tzinfo=now.tzinfo))
    pos=next((p for p in m['opening_positions'] if p['symbol']==a['symbol']),None)
    message=dict(schema_version=VERSION,environment=KEY[0],bridge_mode=KEY[1],account_alias=KEY[2],
        client_order_id=a['parent'],source_order_id=a['parent'],trade_date=a['day'],created_at=now.isoformat(),
        expire_at=expires.isoformat(),side=a['side'],symbol=a['symbol'],target_shares=a['shares'],
        cycle_id=a['parent'] if buy else pos['cycle'],position_version=0 if buy else pos['version'],
        action_type='OPEN_BUY' if buy else 'CLOSE_ALL',urgency='NORMAL',reason_code='OPERATOR_TRIAL',
        target_amount_cny=str(budget) if buy else None,sell_ratio=None if buy else '1.0',
        limit_price=a['limit_price'],ref_price=a['limit_price'],max_buy_price=a['limit_price'] if buy else None,
        min_sell_price=None if buy else a['limit_price'])
    validate('pending',message,KEY)
    return message


def issue(acc,m,now,confirmation,admission=None):
    require(confirmation==fingerprint(m), 'approval fingerprint mismatch')
    with acc.conn.transaction():
        _,raw,halted,_=acc.lock()
        rows=acc.conn.execute('select id from qmt_parent where scope=%s',(acc.key,)).fetchall()
        if rows:
            require(rows==[(m['live_trial']['parent'],)],'unexpected order in first-trial ledger')
            return 'ALREADY_RECORDED'
        msg=order(m,now)
        if msg['side']=='BUY':
            stamp=datetime.fromisoformat(admission['checked_at']) if admission else None
            require(admission and stamp.tzinfo is not None and admission.get('symbol')==msg['symbol'] and admission.get('status')=='READY'
                    and admission.get('mapping_version') and integer(admission['trade_unit'],1)==100
                    and 0<=(now-stamp).total_seconds()<=30,
                    'fresh published product eligibility required')
        require(not halted and raw, 'first-trial account awaits reconciliation release')
        hb=load(bytes(raw))
        require(hb.get('trial_digest')==confirmation and hb.get('request_link_state')=='ACTIVE'
                and acc.healthy(hb,now) and hb.get('reconciliation',{}).get('orders_query_ok') is True
                and hb['reconciliation'].get('trades_query_ok') is True, 'fresh active approved model required')
        require(acc.reconcile(now,sample=hb),'current snapshot failed reconciliation')
        acc.authorize(msg,now)
    return 'RECORDED'


def cancel_order(acc,m,now):
    a=m['live_trial']
    ident='cancel-'+a['parent']
    with acc.conn.transaction():
        acc.lock()
        row=acc.conn.execute('select terminal from qmt_parent where scope=%s and id=%s',(acc.key,a['parent'])).fetchone()
        require(row,'no trial order')
        if row[0]: return 'TERMINAL'
        if acc.conn.execute("select 1 from qmt_publish where scope=%s and queue='control' and name=%s",
                            (acc.key,ident+'.json')).fetchone():return 'ALREADY_REQUESTED'
        acc.cancel(dict(schema_version=VERSION,environment=KEY[0],bridge_mode=KEY[1],account_alias=KEY[2],
                        client_order_id=a['parent'],control_type='CANCEL',control_id=ident,
                        trade_date=a['day'],created_at=now.isoformat(),reason_code='OPERATOR_CANCEL'))
    return 'CANCEL_REQUESTED'


def main():
    import psycopg
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('action',choices=('status','register','watch','release','issue','cancel'))
    p.add_argument('--manifest',type=Path)
    p.add_argument('--confirm',help='full SHA-256 of the reviewed enrollment')
    p.add_argument('--admission-stdin',action='store_true')
    p.add_argument('--operator',help='reconciliation reviewer')
    p.add_argument('--root',type=Path,default=Path('/queue'))
    args=p.parse_args()
    with psycopg.connect(os.environ['QMT_TRIAL_DSN'],autocommit=True) as conn:
        require(conn.execute('select current_database()').fetchone()==('qmt_live_trial',),'dedicated first-trial DB required')
        if args.action=='register':
            m=load(args.manifest.read_bytes())
            register(conn,m)
            print('REGISTERED',fingerprint(m))
            return
        exists=conn.execute("select to_regclass('qmt_first_trial')").fetchone()[0]
        row=conn.execute('select manifest from qmt_first_trial').fetchone() if exists else None
        if args.action=='status' and not row:
            print('UNREGISTERED: no order authorized')
            return
        require(row,'no registered trial')
        m=load(bytes(row[0]))
        acc=Account(conn,KEY)
        now=datetime.now(SHANGHAI)
        if args.action=='watch':
            # A single SFTP pump owns archive operations. DB sessions release the lock on exit.
            require(conn.execute('select pg_try_advisory_lock(87123092)').fetchone()[0],'another first-trial pump is active')
            while True:
                pump(acc,LocalFiles(args.root),datetime.now(SHANGHAI))
                time.sleep(.5)
        elif args.action=='issue':
            import sys
            admission=load(sys.stdin.buffer.read(16385)) if args.admission_stdin else None
            print(issue(acc,m,datetime.now(SHANGHAI),args.confirm,admission))
        elif args.action=='cancel':
            print(cancel_order(acc,m,now))
        elif args.action=='release':
            require(args.operator and args.confirm==fingerprint(m),'reviewer and terms required')
            with conn.transaction():
                _,raw,_,_=acc.lock()
                require(raw and load(bytes(raw)).get('trial_digest')==args.confirm,'Windows enrollment does not match')
                require(acc.reconcile(now,acknowledge=True,operator=args.operator),'current reconciliation failed')
            print('RECONCILED')
        else:
            _,raw,halted,seq=acc.lock()
            hb=load(bytes(raw)) if raw else {}
            result=conn.execute('select raw from qmt_event where scope=%s and applied order by rev desc limit 1',(acc.key,)).fetchone()
            print(json.dumps(dict(approval=fingerprint(m),intent=m['live_trial'],halted=halted,heartbeat=seq,
                      heartbeat_at=hb.get('reported_at'),link=hb.get('request_link_state'),
                      parent_count=conn.execute('select count(*) from qmt_parent where scope=%s',(acc.key,)).fetchone()[0],
                      last_receipt=load(bytes(result[0])) if result else None),ensure_ascii=False))


if __name__=='__main__':
    main()
