#coding:gbk
"""Resident QMT strategy. Install in model trading for a commissioned broker session."""
import datetime
import hashlib
import hmac
import json
import math
import re
import time
import uuid

BASE = ''
TOKEN = ''
SESSION = ''
MODE = ''
ACCOUNT = ''
SYMBOLS = ()
WHITELIST_CONFIG = ''
WHITELIST_MODE = ''
EDITOR_ACCOUNT = 'HERMES_EDITOR_UNROUTED_91A2'
_ETF_RE = re.compile(r'[0-9]{6}\.(SH|SZ)')
_dynamic_symbols = ()
_boot = ''
_sequence = 0
_last_tick = 0
_result = None
_busy = False


def textnum(value):
    value = float(value)
    if not math.isfinite(value) or value < 0 or value >= 1e16:
        raise ValueError('bad broker number')
    return ('%.8f' % value).rstrip('0').rstrip('.') or '0'


def date_iso(value):
    return datetime.datetime.strptime(str(value), '%Y%m%d').date().isoformat()


def symbol(row):
    return row.m_strInstrumentID + '.' + row.m_strExchangeID


def side(row):
    return {48:'BUY', 49:'SELL'}[row.m_nOffsetFlag]


def account_rows(kind):
    rows = get_trade_detail_data(ACCOUNT,'STOCK',kind)
    if rows is None or any(row.m_strAccountID != ACCOUNT for row in rows):
        raise ValueError('incomplete account query')
    return rows


def fetch_whitelist():
    global _dynamic_symbols
    try:
        import requests
        msg = dict(
            session=SESSION,
            mode=MODE,
            account_hash=hashlib.sha256(ACCOUNT.encode()).hexdigest(),
            wall=time.time(),
        )
        body = json.dumps(msg, separators=(',', ':'), allow_nan=False).encode('utf8')
        secret = TOKEN.encode()
        mac = hmac.new(secret, b'config\0' + body, hashlib.sha256).hexdigest()
        reply = requests.post(
            BASE + '/v1/native/config',
            headers={'X-Hermes-MAC': mac},
            data=body,
            timeout=0.8,
            allow_redirects=False,
        )
        if reply.status_code != 200:
            raise ValueError('native config http ' + str(reply.status_code))
        signed = hmac.new(secret, b'reply\0' + mac.encode() + reply.content, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(signed, reply.headers.get('X-Hermes-MAC', '')):
            raise ValueError('native config authentication')
        data = reply.json()
        codes = data.get('allowed_etfs')
        if not isinstance(codes, list) or not codes:
            return ()
        if not all(isinstance(c, str) and _ETF_RE.fullmatch(c) for c in codes):
            return ()
        _dynamic_symbols = tuple(sorted(set(codes)))
        return _dynamic_symbols
    except Exception as exc:
        print('HNATIVE_WHITELIST_ERROR', type(exc).__name__)
        return ()


def allowed_symbols():
    if WHITELIST_MODE == 'http':
        return _dynamic_symbols or fetch_whitelist()
    if WHITELIST_CONFIG:
        try:
            with open(WHITELIST_CONFIG, 'r', encoding='utf8') as fp:
                data = json.load(fp)
            codes = data.get('allowed_etfs')
            if not isinstance(codes, list) or not codes:
                return ()
            if not all(isinstance(c, str) and _ETF_RE.fullmatch(c) for c in codes):
                return ()
            return tuple(sorted(set(codes)))
        except (OSError, ValueError, TypeError, KeyError):
            return ()
    return tuple(SYMBOLS)


def market(C):
    codes = allowed_symbols()
    if not codes:
        return {}
    try:
        ticks = C.get_full_tick(list(codes)) or {}
    except (RuntimeError,ValueError):
        return {}
    result = {}
    for code in codes:
        tick = ticks.get(code)
        if not tick:
            continue
        try:
            get_detail=getattr(C,'get_instrument_detail',None) or C.get_instrumentdetail
            detail=get_detail(code)
            if tick.get('time'):
                zone=datetime.timezone(datetime.timedelta(hours=8))
                stamp=datetime.datetime.fromtimestamp(tick['time']/1000.,zone).replace(tzinfo=None)
            else:
                tag=tick['timetag']
                fmt='%Y%m%d %H:%M:%S.%f' if '.' in tag else '%Y%m%d %H:%M:%S'
                stamp=datetime.datetime.strptime(tag,fmt)
            ask,bid=tick['askPrice'][0],tick['bidPrice'][0]
            # For domestic ETFs QMT can leave IsTrading unset. openInt=13 is continuous trading.
            flag = detail['IsTrading']
            phase = tick.get('openInt')
            status = detail.get('InstrumentStatus')
            if flag is None:
                active = code.endswith(('.SZ', '.SH')) and type(status) is int and status in (-1, 0) and phase == 13
            else:
                active = flag in (True, 1) and phase in (None, 13) and (status is None or status in (-1, 0))
            result[code]=dict(at=stamp.isoformat()+'+08:00',ask=textnum(ask),bid=textnum(bid),
                              bid2=textnum(tick['bidPrice'][1]) if len(tick['bidPrice'])>1 and tick['bidPrice'][1]>0 else None,
                              ask_depth_cny=textnum(ask*tick['askVol'][0]*100),
                              tick_size=textnum(detail['PriceTick']),upper=textnum(detail['UpStopPrice']),
                              lower=textnum(detail['DownStopPrice']),
                              tradeable=bool(active and ask>0 and bid>0 and bid<=ask))
        except (KeyError,ValueError,TypeError,IndexError,OverflowError,AttributeError,RuntimeError):
            continue  # Keep observing broker orders even if this instrument has no usable book.
    return result


def snapshot(C):
    if MODE=='editor':
        return dict(ok=True, editor=True,orders=[],deals=[])
    if str(account)!=ACCOUNT:
        raise ValueError('strategy account changed')
    funds=account_rows('ACCOUNT')
    if len(funds)!=1:
        raise ValueError('account unavailable')
    positions = account_rows('POSITION')
    orders = [dict(remark=o.m_strRemark,sysid=str(o.m_strOrderSysID),ref=str(o.m_strOrderRef),
                   symbol=symbol(o),side=side(o),price=textnum(o.m_dLimitPrice),
                   day=date_iso(o.m_strInsertDate),quantity=o.m_nVolumeTotalOriginal,
                   status=o.m_nOrderStatus,filled=o.m_nVolumeTraded)
              for o in account_rows('ORDER')]
    deals=[]
    for d in account_rows('DEAL'):
        day=date_iso(d.m_strTradeDate)
        stamp=datetime.datetime.strptime(d.m_strTradeTime.replace(':',''),'%H%M%S').time().isoformat()
        deals.append(dict(remark=d.m_strRemark,sysid=str(d.m_strOrderSysID),symbol=symbol(d),side=side(d),
                          day=day,id=d.m_strTradeID,quantity=d.m_nVolume,price=textnum(d.m_dPrice),
                          amount=textnum(d.m_dTradeAmount),at=day+'T'+stamp+'+08:00'))
    return dict(ok=True,orders=orders,deals=deals,available=textnum(funds[0].m_dAvailable),
                frozen=textnum(funds[0].m_dFrozenCash),asset=textnum(funds[0].m_dBalance),
                positions=[dict(symbol=symbol(p),total_shares=p.m_nVolume,sellable_shares=p.m_nCanUseVolume,
                                market_value=textnum(p.m_dMarketValue),unit_cost=str(p.m_dOpenPrice)) for p in positions if p.m_nVolume],
                sellable={symbol(p):p.m_nCanUseVolume for p in positions},quotes=market(C))


def invoke(C,cmd,quotes=None):
    remark=cmd['remark']
    if not re.fullmatch('[0-9a-f]{24}',remark) or not (0 < cmd['valid_until']-time.time() <= 1):
        raise ValueError('invalid or expired dispatch')
    if MODE=='editor':
        try:
            selected=account
        except NameError:
            selected=''
        if selected or ACCOUNT!=EDITOR_ACCOUNT:
            raise ValueError('editor account guard')
    elif MODE!='broker_live' or not ACCOUNT.isdigit() or str(account)!=ACCOUNT:
        raise ValueError('broker account changed')
    if cmd['action']=='CANCEL':
        if MODE=='editor' or not can_cancel_order(cmd['sysid'],ACCOUNT,'STOCK'):
            raise ValueError('order not cancellable')
        return cancel(cmd['sysid'],ACCOUNT,'STOCK',C)
    codes = allowed_symbols()
    if cmd['action']!='SUBMIT' or cmd['symbol'] not in codes:
        raise ValueError('unsupported dispatch')
    if MODE=='broker_live':
        book=(quotes if quotes is not None else market(C)).get(cmd['symbol'])
        if not book or not book.get('tradeable'):
            raise ValueError('symbol has no tradeable book')
    op={'BUY':23,'SELL':24}[cmd['side']]
    quantity=cmd['quantity']
    price=float(cmd['price'])
    if type(quantity) is not int or quantity<=0 or not math.isfinite(price) or price<=0:
        raise ValueError('invalid order terms')
    return passorder(op,1101,ACCOUNT,cmd['symbol'],11,price,quantity,'HermesQmt',2,remark,C)


def poll_native(C):
    global _busy,_last_tick,_result,_sequence
    if _busy or not _boot or time.monotonic()-_last_tick<0.4:
        return
    _busy=True
    _last_tick=time.monotonic()
    try:
        import requests
        _sequence+=1
        snap=snapshot(C)
        msg=dict(seq=_sequence,session=SESSION,mode=MODE,account_hash=hashlib.sha256(ACCOUNT.encode()).hexdigest(),
                 boot=_boot,snapshot=snap,wall=time.time())
        msg['return']=_result
        body=json.dumps(msg,separators=(',',':'),allow_nan=False).encode('utf8')
        secret=TOKEN.encode()
        mac=hmac.new(secret,b'poll\0'+body,hashlib.sha256).hexdigest()
        reply=requests.post(BASE+'/v1/native/poll',headers={'X-Hermes-MAC':mac},data=body,
                            timeout=0.8,allow_redirects=False)
        if reply.status_code!=200:
            raise ValueError('native http '+str(reply.status_code))
        signed=hmac.new(secret,b'reply\0'+mac.encode()+reply.content,hashlib.sha256).hexdigest()
        if not hmac.compare_digest(signed,reply.headers.get('X-Hermes-MAC','')):
            raise ValueError('native reply authentication')
        cmd=reply.json()
        _result=None
        if cmd:
            remark=cmd['remark']
            _result=dict(remark=remark,action=cmd['action'],ok=False)
            try:
                rc=invoke(C,cmd,snap.get('quotes'))
                _result.update(ok=True,api_return=rc if type(rc) in (bool,int) else None)
            finally:
                print('HNATIVE_CALL',cmd['action'],remark,cmd.get('symbol'),cmd.get('quantity'),_result)
    except Exception as exc:
        print('HNATIVE_ERROR',type(exc).__name__)
    finally:
        _busy=False


def init(C):
    global _boot
    if (C.do_back_test or not re.fullmatch(r'http://127[.]0[.]0[.]1:[0-9]+',BASE)
            or len(TOKEN)<32 or not SESSION):
        print('HNATIVE_DISABLED')
        return
    if WHITELIST_MODE == 'http':
        fetch_whitelist()
    if not allowed_symbols():
        print('HNATIVE_DISABLED')
        return
    if MODE=='editor':
        try:
            selected=account
        except NameError:
            selected=''
        if ACCOUNT!=EDITOR_ACCOUNT or selected:
            print('HNATIVE_BIND_DENIED')
            return
    else:
        if MODE != 'broker_live' or str(account)!=ACCOUNT or not ACCOUNT.isdigit():
            print('HNATIVE_BIND_DENIED')
            return
        C.set_account(ACCOUNT)
    _boot=uuid.uuid4().hex
    C.schedule_run(poll_native,datetime.datetime.now(),-1,datetime.timedelta(seconds=1),'hermes_native')
    print('HNATIVE_READY',SESSION)
    poll_native(C)


def handlebar(C):
    if _boot and not C.do_back_test and C.is_last_bar():
        poll_native(C)
