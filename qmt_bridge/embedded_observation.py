#coding:gbk
"""QMT embedded observation model. No broker or paper order functions."""
import datetime
import hashlib
import json
import re
import time

BASE = ''
TOKEN = ''
ALIAS = ''
SESSION = ''
_last_poll = 0.0
_pending = None


def interpret(raw):
    m = json.loads(raw.decode('utf-8'))
    if (m['environment'], m['bridge_mode'], m['account_alias']) != ('test', 'dry_run', ALIAS):
        raise ValueError('scope')
    stock, market = m['symbol'].split('.')
    if not re.fullmatch('[0-9]{6}', stock) or market not in ('SH','SZ'):
        raise ValueError('security')
    symbol = stock + '.' + market
    side = m['side']
    op = {'BUY':23, 'SELL':24}[side]
    qty = m['target_shares']
    if type(qty) is not int or qty <= 0:
        raise ValueError('quantity')
    return dict(environment='test',bridge_mode='dry_run',account_alias=ALIAS,session=SESSION,
                client_order_id=m['client_order_id'],symbol=symbol,side=side,op_type=op,
                target_shares=qty,volume=qty,sha256=hashlib.sha256(raw).hexdigest(),
                read_us=int(time.time()*1000000))


def hermes_poll(C):
    global _last_poll, _pending
    if not TOKEN or not re.fullmatch(r'http://127[.]0[.]0[.]1:[0-9]+',BASE):
        return
    if time.monotonic()-_last_poll < 0.8:
        return
    _last_poll = time.monotonic()
    import requests
    headers = {'Authorization':'Bearer '+TOKEN}
    try:
        if _pending is None:
            r = requests.get(BASE+'/v1/instructions/next',headers=headers,timeout=1,allow_redirects=False)
            if r.status_code == 204:
                return
            if r.status_code != 200:
                raise ValueError('read status '+str(r.status_code))
            _pending = interpret(r.content)
            print('HOBS_READ '+json.dumps(_pending,sort_keys=True))
        r = requests.post(BASE+'/v1/model-receipts',json=_pending,headers=headers,timeout=1,allow_redirects=False)
        if r.status_code == 200 and r.json().get('stored') is True:
            decision=r.json().get('submit_check')
            if decision == 'WAIT':
                return
            if decision:
                print('HOBS_GATE '+decision+' '+_pending['client_order_id'])
            print('HOBS_STORED '+_pending['client_order_id'])
            _pending = None
        else:
            print('HOBS_POST_STATUS '+str(r.status_code))
    except Exception as exc:
        print('HOBS_ERROR '+type(exc).__name__)


def init(C):
    if not BASE or not TOKEN or C.do_back_test:
        print('HOBS_DISABLED')
        return
    print('HOBS_READY '+SESSION)
    hermes_poll(C)
    try:
        C.schedule_run(hermes_poll,datetime.datetime.now(),-1,datetime.timedelta(seconds=1),'hermes_observe')
    except Exception as exc:
        print('HOBS_TICK_FALLBACK '+type(exc).__name__)


def handlebar(C):
    if BASE and not C.do_back_test and C.is_last_bar():
        hermes_poll(C)
