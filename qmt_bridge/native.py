"""Durable handoff between the Windows risk ledger and a resident QMT model."""
import hashlib
import sqlite3
import time
from datetime import time as wall_time
from decimal import Decimal
from pathlib import Path

from . import operator_link
from .local import DryLedger
from .protocol import FINAL, SYMBOL, clock, decimal, dump, estimated_order_fee, integer, load, require, scope, token

AUTO_ALIAS = 'hermes-auto'
AUTO_SCOPE = ('prod', 'live', AUTO_ALIAS)
TRIGGER_BOUNDARIES = ('dry_run', 'semi_auto', 'full_auto')


def is_auto(cfg):
    return (cfg.get('environment'), cfg.get('bridge_mode'), cfg.get('account_alias')) == AUTO_SCOPE

SCHEMA = """
create table native_identity(binding blob not null);
create table native_status(id integer primary key check(id=1), boot text, seen real, snapshot blob);
create table native_task(remark text primary key, parent text not null, source blob not null,
    phase text not null, decision_seq integer not null, response blob, report blob,
    want_cancel integer not null default 0, cancel_sent integer not null default 0);
create table native_fault(reason text primary key);
create table native_model_run(boot text primary key,last_seq integer not null);
"""
EDITOR_ACCOUNT = 'HERMES_EDITOR_UNROUTED_91A2'
STATES = {49:'SUBMITTED',50:'SUBMITTED',51:'CANCEL_PENDING',52:'CANCEL_PENDING',
          53:'PARTIAL_CANCELLED',54:'CANCELLED',55:'PARTIAL_FILLED',56:'FILLED',57:'REJECTED'}


def binding_auto(cfg):
    """Independent enrollment binding for prod/live/hermes-auto (never touches first-trial)."""
    key = scope(cfg)
    require(key == AUTO_SCOPE, 'auto scope mismatch')
    require(cfg['native_mode'] == 'broker_live', 'auto native_mode mismatch')
    account = cfg['broker_account']
    require(account.isascii() and account.isdigit(), 'native account binding')
    require(cfg.get('require_operator_panel') is True and cfg.get('require_qmt_model') is True,
            'native execution requires panel and model')
    require('sftp' in cfg and 'editor_quotes' not in cfg and 'windows_start' not in cfg,
            'live transport and clock')
    require('live_trial' not in cfg and 'manifest' not in cfg,
            'auto enrollment cannot bind first-trial terms')
    require(set(cfg['trading_days']) and cfg['allowed_etfs'] and all(SYMBOL.fullmatch(s) for s in cfg['allowed_etfs'])
            and token(cfg['session']) and 0 < float(cfg['max_quote_age_s']) <= 30
            and estimated_order_fee(cfg, Decimal(0)) >= 0
            and decimal(cfg['max_single_buy_cny'], True) <= 5000
            and decimal(cfg['max_daily_buy_cny'], True)
            and 0 < integer(cfg['max_daily_buy_count']) <= 6,
            'auto risk settings')
    decimal(cfg['opening_cash'])
    require(isinstance(cfg['opening_positions'], list), 'invalid opening positions')
    require(cfg.get('trigger_boundary', 'dry_run') in TRIGGER_BOUNDARIES, 'invalid trigger_boundary')
    require(isinstance(cfg['token'], str) and len(cfg['token']) >= 32, 'native session credential')
    return dump(dict(cfg, token=hashlib.sha256(cfg['token'].encode()).hexdigest()))


def binding(cfg):
    key = scope(cfg)
    if key == AUTO_SCOPE:
        return binding_auto(cfg)
    mode = cfg['native_mode']
    require((key[:2],mode) in {(('test','dry_run'),'editor'),
                                 (('prod','live'),'broker_live')}, 'native scope/mode mismatch')
    account = cfg['broker_account']
    require((mode == 'editor' and account == EDITOR_ACCOUNT) or
            (mode != 'editor' and account.isascii() and account.isdigit()), 'native account binding')
    require(cfg.get('require_operator_panel') is True and cfg.get('require_qmt_model') is True,
            'native execution requires panel and model')
    require(set(cfg['trading_days']) and cfg['allowed_etfs'] and cfg['session'] and
            0<float(cfg['max_quote_age_s'])<=30 and estimated_order_fee(cfg, Decimal(0))>=0 and
            decimal(cfg['max_daily_buy_cny'],True) and 0<integer(cfg['max_daily_buy_count'])<=6,
            'native risk settings')
    if mode == 'broker_live':
        require('sftp' in cfg and 'editor_quotes' not in cfg and 'windows_start' not in cfg,
                'live transport and clock')
        from .first_trial import approved
        m=cfg['manifest']
        approved(m)
        require(all(cfg[k]==m[k] for k in ('environment','bridge_mode','account_alias','live_trial','allowed_etfs',
            'opening_cash','opening_positions')) and
            all(cfg.get(k)==m.get(k) for k in ('minimum_fee','fee_rate','pending_fee_reserve_cny')) and
            m['account_hash']==hashlib.sha256(account.encode()).hexdigest() and
            cfg['trading_days']==[m['opening_day']], 'live enrollment differs from reviewed manifest')
        approval = cfg['live_trial']
        require(approval['approved'] is True and token(approval['parent']) and
                approval['side'] in ('BUY','SELL') and integer(approval['shares'],1) and
                decimal(approval['limit_price'],True) and decimal(cfg['max_single_buy_cny'],True)<=5000,
                'single authorized live trial required')
    require(isinstance(cfg['token'],str) and len(cfg['token']) >= 32, 'native session credential')
    # All local limits, calendar, brake path, transport identity and trial terms are immutable per enrollment.
    return dump(dict(cfg, token=hashlib.sha256(cfg['token'].encode()).hexdigest()))


class NativeLedger(DryLedger):
    native = True

    def __init__(self,cfg,*,business_clock=None):
        self.cfg = cfg
        path = Path(cfg['ledger'])
        from contextlib import closing
        with closing(sqlite3.connect(path.resolve().as_uri()+'?mode=rw',uri=True)) as db:
            require(db.execute('select binding from native_identity').fetchone()==(binding(cfg),),
                    'native enrollment/config mismatch')
        super().__init__(path,scope(cfg),cfg['opening_cash'],business_clock=business_clock)

    def operator_order(self,order):
        return link_order(self.cfg,order)

    def model_ready(self):
        row=self.db.execute('select seen from native_status where id=1').fetchone()
        return bool(row and 0<=time.time()-row[0]<=5)

    def open_venue(self,path):
        return NativeVenue(self)


class NativeVenue:
    def __init__(self,ledger):
        self.ledger = ledger
        self.db = ledger.db

    def submit(self,child,now,quote):
        remark = child['order_remark']
        parent, = self.db.execute('select parent from children where remark=?',(remark,)).fetchone()
        seq, = self.db.execute('select max(id) from operator_history').fetchone()
        self.db.execute('insert into native_task(remark,parent,source,phase,decision_seq) values(?,?,?,\'READY\',?)',
                        (remark,parent,dump(child),seq))

    def lookup(self,remark):
        row = self.db.execute('select report from native_task where remark=?',(remark,)).fetchone()
        return load(row[0]) if row and row[0] else None

    def cancel(self,remark,now):
        self.db.execute('update native_task set want_cancel=1 where remark=?',(remark,))

    def reconciliation(self,day):
        orders, fills = [], []
        for (raw,) in self.db.execute('select report from native_task where report is not null'):
            record = load(raw)
            if clock(record['submitted_at']).date()==day or record['state'] not in FINAL:
                parts = record.pop('fills')
                record['filled_shares'] = sum(f['shares'] for f in parts)
                orders.append(record)
                fills.extend(f for f in parts if clock(f['traded_at']).date()==day)
        return orders, fills


def settle_snapshot(db, cfg, sample):
    """Persist only independently cross-checked order/deal observations. Empty lookups never reissue."""
    order_rows, deal_rows = sample['orders'], sample['deals']
    require(isinstance(order_rows,list) and isinstance(deal_rows,list), 'incomplete broker query')
    by_remark = {}
    for row in order_rows:
        remark = row['remark']
        if remark in by_remark:
            raise ValueError('ambiguous order remark')
        by_remark[remark] = row
    for remark, raw, old_raw in db.execute('select remark,source,report from native_task where phase in (\'ISSUED\',\'DONE\')').fetchall():
        row = by_remark.get(remark)
        if row is None:
            continue
        child = load(raw)
        day = clock(child['submitted_at']).date().isoformat()
        require(row['day']==day and row['side']==child['side'] and row['symbol']==child['symbol'] and
                integer(row['quantity'],1)==child['submitted_shares'] and decimal(row['price'],True)==decimal(child['price']),
                'broker order identity mismatch')
        if (not row['sysid'] or row['status']==48) and not old_raw:
            continue  # Broker may expose a local reference before assigning an exchange ID.
        sysid = token(row['sysid'])
        state = STATES[row['status']]
        fills = {}
        for d in deal_rows:
            if (d['sysid'],d['symbol']) != (sysid,child['symbol']):
                continue
            require(d['day']==day and d['side']==child['side'] and d['remark'] in ('',remark),
                    'broker fill identity mismatch')
            ident = token(d['id'])
            fill = dict(attempt_id=child['attempt_id'],market=child['symbol'][-2:],traded_id=ident,
                        traded_at=d['at'],shares=integer(d['quantity'],1),price=d['price'],amount_cny=d['amount'])
            require(clock(fill['traded_at']).date().isoformat()==day and
                    abs(decimal(fill['amount_cny'],True)-decimal(fill['price'],True)*fill['shares'])<=Decimal('.005'),
                    'broker execution amount')
            require(ident not in fills or fills[ident]==fill,'conflicting broker deal')
            fills[ident]=fill
        qty=sum(x['shares'] for x in fills.values())
        if qty!=integer(row['filled']):
            continue  # Async ORDER and DEAL caches can advance at different times.
        require(qty<=child['submitted_shares'] and (state!='FILLED' or qty==child['submitted_shares']) and
                (state not in ('REJECTED','CANCELLED') or qty==0) and
                (state not in ('PARTIAL_CANCELLED','PARTIAL_FILLED') or 0<qty<child['submitted_shares']),
                'broker order state/volume mismatch')
        record=dict(child,state=state,order_id=row['ref'] or sysid,order_sysid=sysid,
                    fills=[fills[k] for k in sorted(fills)])
        if old_raw:
            old=load(old_raw)
            require(old['order_sysid']==sysid and all(fills.get(f['traded_id'])==f for f in old['fills']),
                    'broker history changed')
            require(old['state'] not in FINAL or old==record,'late terminal change')
        db.execute('update native_task set report=?,phase=? where remark=?',
                   (dump(record),'DONE' if state in FINAL else 'ISSUED',remark))


def end_unsent(db,remark,child,reason,state='REJECTED'):
    record=dict(child,state=state,fills=[],reason_code=reason)
    db.execute("update native_task set phase='DONE',report=? where remark=?",(dump(record),remark))


def link_order(cfg,msg):
    if cfg['native_mode']!='editor':
        return msg
    translated=dict(msg)
    for key in ('created_at','signal_at'):
        if key in msg:
            wall=cfg['windows_start']+(clock(msg[key])-clock(cfg['business_start'])).total_seconds()
            from datetime import datetime
            translated[key]=datetime.fromtimestamp(wall,clock(msg[key]).tzinfo).isoformat()
    return translated


def deny_reason(db,cfg,msg,child,sample,seq,now):
    mode=operator_link.reason(db,link_order(cfg,msg))
    if mode:
        return mode
    if db.execute("select 1 from operator_history where id>? and (mode in ('STOPPED','PAUSED') or (mode='EXIT_ONLY' and ?='BUY'))",
                  (seq,msg['side'])).fetchone() or db.execute('select 1 from controls where parent=?',(msg['client_order_id'],)).fetchone():
        return 'REVOKED'
    if Path(cfg['stop_file']).exists() or db.execute('select 1 from native_fault').fetchone():
        return 'INTERLOCK'
    if is_auto(cfg):
        boundary = cfg.get('trigger_boundary', 'dry_run')
        if boundary == 'dry_run' or msg.get('bridge_emit', {}).get('trigger_boundary') == 'dry_run':
            return 'DRY_RUN'
        if boundary == 'semi_auto' and not cfg.get('operator_approve'):
            return 'SEMI_AUTO_WAITING_APPROVAL'
    cutoff=wall_time(14,55) if msg['side']=='BUY' else wall_time(14,56,30)
    if (now.date().isoformat()!=msg['trade_date'] or msg['trade_date'] not in cfg['trading_days'] or
        not clock(msg['created_at'])<=now<clock(msg['expire_at']) or
        not (wall_time(9,30)<=now.time()<wall_time(11,30) or wall_time(13)<=now.time()<cutoff)):
        return 'OUTSIDE_AUTHORIZATION'
    if cfg['native_mode']=='broker_live' and not is_auto(cfg):
        a=cfg['live_trial']
        if (a['parent'],a['symbol'],a['side'],a['shares'],a['day'])!=(msg['client_order_id'],msg['symbol'],msg['side'],child['submitted_shares'],msg['trade_date']) or child['attempt_id']!='a1':
            return 'OUTSIDE_APPROVED_TRIAL'
        approved_price=decimal(a['limit_price'], True)
        submission_price=decimal(child['price'], True)
        if a.get('price_policy')=='BEST_ASK_WITHIN_LIMIT' and a['side']=='BUY':
            if submission_price>approved_price:
                return 'OUTSIDE_APPROVED_TRIAL'
        elif submission_price!=approved_price:
            return 'OUTSIDE_APPROVED_TRIAL'
    if cfg['native_mode']=='broker_live' and not is_auto(cfg):
        observed = {p['symbol']:p['total_shares'] for p in sample['positions']}
        owned = dict(db.execute('select symbol,total from holdings where total>0'))
        if observed!=owned or sample['orders'] or sample['deals']:
            return 'TRIAL_ACCOUNT_NOT_RECONCILED'
        if abs(decimal(sample['available'])-Decimal(db.execute('select cash from balance').fetchone()[0]))>Decimal('.01'):
            return 'TRIAL_CASH_NOT_RECONCILED'
    q=sample['quotes'].get(msg['symbol'])
    if not q or q.get('tradeable') is not True or not 0<=(now-clock(q['at'])).total_seconds()<=cfg['max_quote_age_s']:
        return 'STALE_QUOTE'
    px=decimal(child['price'],True)
    ask,bid=decimal(q['ask'],True),decimal(q['bid'],True)
    if bid>ask or not decimal(q['lower'],True)<=px<=decimal(q['upper'],True) or px%decimal(q['tick_size'],True):
        return 'INVALID_BOOK'
    if msg['side']=='BUY':
        total=px*child['submitted_shares']
        if (msg['symbol'] not in cfg['allowed_etfs'] or ask!=px or (ask-bid)/((ask+bid)/2)>Decimal('.0025') or
            decimal(q['ask_depth_cny'])<20000 or total+estimated_order_fee(cfg, total)>decimal(sample['available']) or
            (is_auto(cfg) and total+estimated_order_fee(cfg, total)>decimal(cfg['max_single_buy_cny'], True))):
            return 'LOCAL_BUY_RISK'
    else:
        positions=sample['sellable']
        if child['submitted_shares']>integer(positions.get(msg['symbol'],0)) or px>bid:
            return 'LOCAL_SELL_RISK'
    return None


def poll(ledger,request,now):
    db,cfg=ledger.db,ledger.cfg
    require(request['session']==cfg['session'] and request['mode']==cfg['native_mode'] and
            request['account_hash']==hashlib.sha256(cfg['broker_account'].encode()).hexdigest(),
            'native model binding mismatch')
    boot=token(request['boot'])
    sequence=integer(request['seq'],1)
    if abs(time.time()-request['wall'])>3:
        raise ValueError('stale model request')
    sample=request['snapshot']
    require(sample.get('ok') is True,'incomplete model snapshot')
    with db:
        db.execute('begin immediate')
        old=db.execute('select boot,seen from native_status where id=1').fetchone()
        prior_run=db.execute('select last_seq from native_model_run where boot=?',(boot,)).fetchone()
        require(not prior_run or (old and old[0]==boot and sequence>prior_run[0]), 'stale model run')
        db.execute('insert or replace into native_model_run values(?,?)',(boot,sequence))
        if old and (old[0]!=boot or time.time()-old[1]>5):
            operator_link.change(db,'PAUSED','MODEL_RESTART')
        db.execute('insert or replace into native_status values(1,?,?,?)',(boot,time.time(),dump(sample)))
        db.execute("insert or replace into model_health values(1,strftime('%Y-%m-%dT%H:%M:%fZ','now'))")
        db.execute('savepoint broker_snapshot')
        try:
            settle_snapshot(db,cfg,sample)
            db.execute('release broker_snapshot')
        except (ValueError,KeyError,TypeError,ArithmeticError):
            db.execute('rollback to broker_snapshot')
            db.execute('release broker_snapshot')
            db.execute("insert or ignore into native_fault values('BROKER_QUERY_CONFLICT')")
            operator_link.change(db,'STOPPED','BROKER_QUERY_CONFLICT')
            return {}
        unknown=db.execute("select source from native_task where phase='ISSUED' and report is null").fetchall()
        if cfg['native_mode']!='editor' and any((now-clock(load(r[0])['submitted_at'])).total_seconds()>5 for r in unknown):
            db.execute("insert or ignore into native_fault values('UNKNOWN_BROKER_SUBMISSION')")
            operator_link.change(db,'STOPPED','UNKNOWN_BROKER_SUBMISSION')
        # A returned code never settles a real order. Only this isolated editor has a synthetic terminal.
        ack=request.get('return')
        if ack:
            row=db.execute('select phase,source,response from native_task where remark=?',(ack['remark'],)).fetchone()
            require(row and row[0] in ('ISSUED','DONE') and ack['action'] in ('SUBMIT','CANCEL'),'unknown API return')
            if ack['action']=='CANCEL' and (not ack.get('ok') or ack.get('api_return') is False):
                # Cancellation may have reached the broker even when the client raised.
                # Keep querying this order and require an operator to resolve an unresolved cancel.
                db.execute("insert or ignore into native_fault values('CANCEL_REQUIRES_REVIEW')")
                operator_link.change(db,'STOPPED','CANCEL_REQUIRES_REVIEW')
            if ack['action']=='SUBMIT':
                db.execute('update native_task set response=coalesce(response,?) where remark=?',(dump(ack),ack['remark']))
                if cfg['native_mode']=='editor' and row[0]=='ISSUED':
                    end_unsent(db,ack['remark'],load(row[1]),'EDITOR_CALL_RETURN' if ack.get('ok') else 'EDITOR_CALL_ERROR')
        rows=db.execute("""select t.remark,t.phase,t.source,t.report,t.want_cancel,t.cancel_sent,t.decision_seq,p.raw
            from native_task t join parents p on p.id=t.parent where phase!='DONE' order by t.rowid""").fetchall()
        for remark,phase,raw,report,want,sent,seq,parent_raw in rows:
            child,msg=load(raw),load(parent_raw)
            age=(now-clock(child['submitted_at'])).total_seconds()
            forced=(want or db.execute('select 1 from operator_cancel where remark=?',(remark,)).fetchone() or
                    db.execute('select 1 from controls where parent=?',(msg['client_order_id'],)).fetchone() or
                    Path(cfg['stop_file']).exists() or now>=clock(msg['expire_at']) or age>=(10 if msg['side']=='BUY' else 8))
            if phase=='READY':
                denied='CANCEL_BEFORE_SEND' if forced else deny_reason(db,cfg,msg,child,sample,seq,now)
                if denied:
                    end_unsent(db,remark,child,denied)
                    continue
                # Commit before the response leaves HTTP. A lost response leaves ISSUED for lookup.
                db.execute("update native_task set phase='ISSUED' where remark=?",(remark,))
                return dict(action='SUBMIT',remark=remark,symbol=child['symbol'],side=child['side'],
                            quantity=child['submitted_shares'],price=child['price'],parent=msg['client_order_id'],
                            valid_until=min(time.time()+0.75,time.time()+(clock(msg['expire_at'])-now).total_seconds()))
            if forced and report and not sent:
                known=load(report)
                db.execute('update native_task set cancel_sent=1 where remark=?',(remark,))
                return dict(action='CANCEL',remark=remark,sysid=known['order_sysid'],symbol=child['symbol'],
                            valid_until=time.time()+0.75)
        return {}
