"""Local first-trial preparation. Account number and HTTP credential stay on this PC."""
import argparse
from datetime import datetime
from decimal import Decimal
import getpass
import hashlib
import json
import os
from pathlib import Path
import secrets
from threading import Event, Timer

from .first_trial import KEY, approved, fingerprint
from .native_runner import serve_http, enroll, transport
from .protocol import SYMBOL, clock, decimal, dump, integer, load, require
from .runner import SHANGHAI, owner


def write_private(path, value):
    with path.open('xb') as f:
        f.write(value)


def render(base, symbol, account, port):
    require(account.isascii() and account.isdigit() and SYMBOL.fullmatch(symbol), 'selected account and ETF required')
    path=base/'model-session.json'
    if path.exists():
        c=load(path.read_bytes())
        require((account,symbol,port)==(c['broker_account'],c['symbol'],c['port']),'existing session differs')
    else:
        c=dict(broker_account=account,symbol=symbol,port=port,native_mode='broker_live',
               session=secrets.token_hex(12),token=secrets.token_hex(32))
        write_private(path,dump(c))
    source=Path(__file__).with_name('embedded_native.py').read_text('ascii')
    for key,empty,value in [('ACCOUNT',"''",account),('SYMBOLS','()',(symbol,)),
                              ('BASE',"''",'http://127.0.0.1:'+str(port)),('TOKEN',"''",c['token']),
                              ('SESSION',"''",c['session']),('MODE',"''",'broker_live')]:
        old=key+' = '+empty+'\n'
        require(source.count(old)==1,'unexpected strategy template')
        source=source.replace(old,key+' = '+repr(value)+'\n')
    target=base/'QMT_FIRST_TRIAL.py'
    target.write_bytes(source.encode('ascii'))
    print('QMT model source (private):',target)


def capture(base, cfg):
    done=Event()
    observed=[]
    def accept(s):
        require(not s['orders'] and not s['deals'] and decimal(s['frozen'])==0,
                'opening account must be free of same-day orders, deals and frozen funds')
        q=s['quotes'].get(cfg['symbol'])
        require(q and q['tradeable'] and 0<=(datetime.now(SHANGHAI)-clock(q['at'])).total_seconds()<=5,
                'waiting for a fresh tradable quote')
        observed.append(dict(snapshot=s,at=datetime.now(SHANGHAI).isoformat(),
                             session=cfg['session'],account_hash=hashlib.sha256(cfg['broker_account'].encode()).hexdigest()))
        done.set()
    timeout=Timer(180,done.set)
    timeout.start()
    try:serve_http(cfg,done,capture=accept)
    finally:timeout.cancel()
    require(observed,'timed out awaiting matching QMT model')
    path=base/'opening.json'
    tmp=base/'opening.new'
    tmp.write_bytes(dump(observed[0]))
    os.replace(tmp,path)
    print('READ_ONLY_OK. Review cash, holdings, available quantity and quote in local opening.json')


def manifest(cfg, opening, args, now):
    day=now.date().isoformat()
    age=now.timestamp()-datetime.fromisoformat(opening['at']).timestamp()
    require(0<=age<=300 and opening['at'][:10]==day and opening['session']==cfg['session'] and
            opening['account_hash']==hashlib.sha256(cfg['broker_account'].encode()).hexdigest(),
            'refresh the current account snapshot')
    s=opening['snapshot']
    require(s['ok'] is True and not s['orders'] and not s['deals'] and decimal(s['frozen'])==0,'opening activity')
    # Real broker assets can differ from cash+positions by settlement/fee rounding and
    # in-transit/settlement items not captured in the snapshot; allow a 5 CNY tolerance.
    require(abs(decimal(s['asset'])-decimal(s['available'])
                -sum(decimal(p['market_value']) for p in s['positions']))<=Decimal('5.00'),
            'opening asset total differs from cash plus positions')
    positions=[]
    for p in s['positions']:
        qty=integer(p['total_shares'],1)
        basis=(Decimal(p['unit_cost'])*qty).quantize(Decimal('.01'))
        require(basis.is_finite() and basis>=0,'verify opening inventory cost')
        positions.append(dict(symbol=p['symbol'],total=qty,sellable=p['sellable_shares'],version=1,
                              cycle='opening-'+p['symbol'].replace('.','-'),basis=str(basis),market_value=p['market_value']))
    a=dict(approved=True,day=day,parent='trial-'+cfg['session'],side=args.side,symbol=cfg['symbol'],
           shares=args.shares,limit_price=args.limit_price)
    if getattr(args, 'best_ask_within_limit', False):
        a['price_policy']='BEST_ASK_WITHIN_LIMIT'
    m=dict(environment=KEY[0],bridge_mode=KEY[1],account_alias=KEY[2],live_trial=a,
           opening_day=day,account_hash=opening['account_hash'],opening_cash=s['available'],
           opening_positions=positions,allowed_etfs=[a['symbol']],
           owned_exit=a['symbol'] if args.confirm_owned_exit else None)
    reserve=getattr(args,'pending_fee_reserve_cny',None)
    if reserve is None:
        require(args.minimum_fee is not None and args.fee_rate is not None, 'fee schedule or pending reserve required')
        m.update(minimum_fee=args.minimum_fee, fee_rate=args.fee_rate)
    else:
        require(args.minimum_fee is None and args.fee_rate is None, 'choose fee schedule or pending reserve')
        m['pending_fee_reserve_cny']=reserve
    approved(m)
    return m


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--base',type=Path,default=Path(os.environ.get('LOCALAPPDATA','.'))/'HermesQmtBridge/live-trial')
    sub=p.add_subparsers(dest='action',required=True)
    render_p=sub.add_parser('model')
    render_p.add_argument('--symbol',required=True)
    render_p.add_argument('--port',type=int,default=51791)
    sub.add_parser('capture')
    terms=sub.add_parser('review')
    terms.add_argument('--side',choices=('BUY','SELL'),required=True)
    terms.add_argument('--shares',type=int,required=True)
    terms.add_argument('--limit-price',required=True)
    terms.add_argument('--best-ask-within-limit',action='store_true',help='buy once at the best ask up to the approved limit')
    terms.add_argument('--minimum-fee')
    terms.add_argument('--fee-rate')
    terms.add_argument('--pending-fee-reserve-cny',help='fixed provisional CNY estimate pending a broker voucher')
    terms.add_argument('--confirm-owned-exit',action='store_true')
    en=sub.add_parser('enroll')
    en.add_argument('--confirm',required=True)
    args=p.parse_args()
    base=args.base.resolve()
    require((base/'transport.json').is_file(),'dedicated private SFTP profile required')
    if args.action=='model':
        return render(base,args.symbol,getpass.getpass('QMT account (local only): ').strip(),args.port)
    session=load((base/'model-session.json').read_bytes())
    if args.action=='capture':return capture(base,session)
    if args.action=='review':
        require(not (base/'native.sqlite').exists(),'account already enrolled')
        m=manifest(session,load((base/'opening.json').read_bytes()),args,datetime.now(SHANGHAI))
        (base/'enrollment.json').write_bytes(dump(m))
        print(json.dumps(m['live_trial']),fingerprint(m))
        return
    m=load((base/'enrollment.json').read_bytes())
    require(fingerprint(m)==args.confirm and m['opening_day']==datetime.now(SHANGHAI).date().isoformat(),
            'wrong terms or trade day')
    cfg=dict(m)
    cfg.update(session,manifest=m,sftp=load((base/'transport.json').read_bytes()),ledger=str(base/'native.sqlite'),
               stop_file=str(base/'STOP'),trading_days=[m['opening_day']],max_single_buy_cny='5000',
               max_daily_buy_cny='5000',max_daily_buy_count=1,max_quote_age_s=5,
               require_operator_panel=True,require_qmt_model=True,force_exit_reasons=[])
    config=base/'panel.json'
    if config.exists():require(config.read_bytes()==dump(cfg),'existing panel binding differs')
    else:write_private(config,dump(cfg))
    from contextlib import closing
    from .native import NativeLedger
    with owner(cfg['ledger']):
        if Path(cfg['ledger']).exists():
            with closing(NativeLedger(cfg)): pass
        else:
            with closing(transport(cfg)) as files:enroll(cfg,files)
    print('ENROLLED. Start the control panel with --config',config)


if __name__=='__main__':
    main()
