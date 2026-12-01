import hashlib
import os
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

from qmt_bridge import operator_link
from qmt_bridge.first_trial import KEY, approved, cancel_order, fingerprint, issue, order, register
from qmt_bridge.native import NativeLedger, poll
from qmt_bridge.native_runner import enroll
from qmt_bridge.protocol import clock, dump, load
from qmt_bridge.runner import heartbeat, SHANGHAI
from qmt_bridge.server import Account
from qmt_bridge.service import pump
from qmt_bridge.transport import LocalFiles, QUEUES
from qmt_bridge.trial_windows import manifest


NOW=clock('2026-12-01T10:12:00+08:00')
SYMBOL='159805.SZ'
ACCOUNT='00000000000'
QUOTE=dict(ask='1.040',bid='1.039',bid2='1.038',ask_depth_cny='75000',upper='1.1',lower='0.9',
           tick_size='0.001',tradeable=True,at=NOW.isoformat())


def fixture(side='BUY'):
    cfg=dict(broker_account=ACCOUNT,symbol=SYMBOL,session='isolated')
    sample=dict(ok=True,available='5000.00',frozen='0',asset='5000.00',positions=[],orders=[],deals=[],
                quotes={SYMBOL:QUOTE},sellable={})
    if side=='SELL':
        sample.update(asset='5208.00',positions=[dict(symbol=SYMBOL,total_shares=200,sellable_shares=200,
                         market_value='208.00',unit_cost='1.04')],sellable={SYMBOL:200})
    opening=dict(snapshot=sample,at=NOW.isoformat(),session='isolated',account_hash=hashlib.sha256(ACCOUNT.encode()).hexdigest())
    args=SimpleNamespace(side=side,shares=100,limit_price=QUOTE['ask' if side=='BUY' else 'bid'],
                         minimum_fee='5',fee_rate='0.0003',confirm_owned_exit=side=='SELL')
    m=manifest(cfg,opening,args,NOW)
    return m,sample


class TrialContract(unittest.TestCase):
    def test_exact_terms_and_closed_session(self):
        for side in ('BUY','SELL'):
            m,sample=fixture(side)
            msg=order(m,NOW)
            self.assertEqual((msg['client_order_id'],msg['target_shares'],msg['limit_price'],msg['side']),
                             ('trial-isolated',100,m['live_trial']['limit_price'],side))
            for t in (NOW-timedelta(days=1),NOW.replace(hour=15),NOW.replace(hour=12)):
                with self.assertRaises(ValueError): order(m,t)
            with self.assertRaises(ValueError):approved(dict(m,bridge_mode='dry_run'))
            with self.assertRaises(ValueError):approved(dict(m,live_trial=dict(m['live_trial'],shares=100000)))

    def test_pending_fee_review_and_price_policy(self):
        m, sample = fixture()
        cfg = dict(broker_account=ACCOUNT, symbol=SYMBOL, session='isolated')
        opening = dict(snapshot=sample, at=NOW.isoformat(), session='isolated', account_hash=m['account_hash'])
        args = SimpleNamespace(side='BUY', shares=100, limit_price='1.072', best_ask_within_limit=True,
                               minimum_fee=None, fee_rate=None, pending_fee_reserve_cny='10.00', confirm_owned_exit=False)
        terms = manifest(cfg, opening, args, NOW)
        self.assertEqual(str(approved(terms)), '117.20')
        self.assertNotIn('fee_rate', terms)
        self.assertNotIn('minimum_fee', terms)
        self.assertEqual(terms['live_trial']['price_policy'], 'BEST_ASK_WITHIN_LIMIT')
        for changed in (dict(minimum_fee='5'), dict(pending_fee_reserve_cny='0'),
                        dict(pending_fee_reserve_cny='0.015'), dict(opening_cash='117.19'),
                        dict(live_trial=dict(terms['live_trial'], side='SELL'))):
            with self.subTest(changed=changed), self.assertRaises(ValueError):
                approved(dict(terms, **changed))

    def test_documented_tick_timestamp_and_missing_book(self):
        from unittest.mock import patch
        from qmt_bridge import embedded_native as model
        ticks={SYMBOL:dict(timetag='20261201 10:12:00',askPrice=[1.04],bidPrice=[1.039],askVol=[2000])}
        quotes=SimpleNamespace(get_full_tick=lambda codes:ticks,get_instrumentdetail=lambda code:dict(
            IsTrading=True,PriceTick=.001,UpStopPrice=1.1,DownStopPrice=.9))
        with patch.object(model,'SYMBOLS',(SYMBOL,)):
            self.assertEqual(model.market(quotes)[SYMBOL]['at'],NOW.isoformat())
            ticks[SYMBOL]['timetag']='invalid'
            self.assertEqual(model.market(quotes),{})

    def test_etf_realtime_phase_when_static_trading_flag_is_null(self):
        from unittest.mock import patch
        from qmt_bridge import embedded_native as model
        tick=dict(timetag='20261201 10:12:00',askPrice=[1.04],bidPrice=[1.039],askVol=[2000])
        detail=dict(PriceTick=.001,UpStopPrice=1.1,DownStopPrice=.9)
        ctx=SimpleNamespace(get_full_tick=lambda codes:{SYMBOL:tick},get_instrumentdetail=lambda code:detail)
        cases=[(None,0,13,True),(None,-1,13,True),(False,0,13,False),(None,1,13,False),
               (None,None,13,False),(None,0,None,False),(True,0,17,False),(True,0,None,True)]
        with patch.object(model,'SYMBOLS',(SYMBOL,)):
            for flag,status,phase,expected in cases:
                with self.subTest(flag=flag,status=status,phase=phase):
                    detail.update(IsTrading=flag,InstrumentStatus=status)
                    tick['openInt']=phase
                    self.assertEqual(model.market(ctx)[SYMBOL]['tradeable'],expected)
            for phase in (0,1,10,11,12,14,15,16,17,18,19,20,21,22,23):
                detail.update(IsTrading=None,InstrumentStatus=0)
                tick['openInt']=phase
                self.assertFalse(model.market(ctx)[SYMBOL]['tradeable'])

    def test_unowned_opening_position(self):
        m,_=fixture('SELL')
        with self.assertRaises(ValueError):approved(dict(m,owned_exit=None))

    def test_readonly_http_cannot_dispatch_and_checks_account(self):
        import hmac
        import time
        import urllib.request
        import urllib.error
        from threading import Event, Thread
        from qmt_bridge.native_runner import serve_http
        m,sample=fixture()
        cfg=dict(port=0,token='x'*48,session='local',broker_account=ACCOUNT,native_mode='broker_live')
        ready,stop=Event(),Event()
        ports=[]
        seen=[]
        def started(port):
            ports.append(port)
            ready.set()
        worker=Thread(target=serve_http,args=(cfg,stop,started),kwargs=dict(capture=seen.append))
        worker.start()
        try:
            self.assertTrue(ready.wait(3))
            def call(account_hash):
                raw=dump(dict(session='local',account_hash=account_hash,mode='broker_live',wall=time.time(),snapshot=sample))
                mac=hmac.new(cfg['token'].encode(),b'poll\0'+raw,'sha256').hexdigest()
                req=urllib.request.Request('http://127.0.0.1:'+str(ports[0])+'/v1/native/poll',
                                           data=raw,headers={'X-Hermes-MAC':mac})
                with urllib.request.urlopen(req,timeout=2) as response:
                    body=response.read()
                    expected=hmac.new(cfg['token'].encode(),b'reply\0'+mac.encode()+body,'sha256').hexdigest()
                    self.assertEqual(response.headers['X-Hermes-MAC'],expected)
                    return load(body)
            with self.assertRaises(urllib.error.HTTPError) as error:
                call('mismatched')
            self.assertEqual(error.exception.code,409)
            self.assertEqual(call(m['account_hash']),{})
            self.assertEqual(seen,[sample])
        finally:
            stop.set()
            worker.join(3)
            self.assertFalse(worker.is_alive())


@unittest.skipUnless(os.environ.get('QMT_FIRST_TRIAL_TEST_DSN') or os.environ.get('STAGE2_TEST_ENV_FILE'),
                     'isolated PostgreSQL required')
class TrialFlow(unittest.TestCase):
    def setUp(self):
        import psycopg
        self.dsn=os.environ.get('QMT_FIRST_TRIAL_TEST_DSN')
        database='qmt_first_trial_test'
        if not self.dsn:
            from modules.strategy_hermes.stage2.settings import Settings
            settings=Settings.read(os.environ['STAGE2_TEST_ENV_FILE'])
            self.assertEqual(settings.env,'test')
            self.dsn=settings.dsn
            database='stock_v4_test'
        self.conn=psycopg.connect(self.dsn,autocommit=True)
        self.addCleanup(self.conn.close)
        self.assertEqual(self.conn.execute('select current_database()').fetchone(),(database,))
        import uuid
        self.schema='trial_'+uuid.uuid4().hex
        self.conn.execute('create schema '+self.schema)
        self.addCleanup(self.conn.execute,'drop schema '+self.schema+' cascade')
        self.conn.execute('set search_path to '+self.schema)
        temp=tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root=Path(temp.name)
        self.files=LocalFiles(root)
        for q in QUEUES:(root/q).mkdir()
        self.root=root

    def run_flow(self,side,*,provisional_fill=False):
        import psycopg, time
        m,sample=fixture(side)
        if provisional_fill:
            del m['minimum_fee'],m['fee_rate']
            m['pending_fee_reserve_cny']='10.00'
            m['live_trial'].update(price_policy='BEST_ASK_WITHIN_LIMIT',limit_price='1.072')
        register(self.conn,m)
        register(self.conn,m)
        with self.assertRaises(ValueError):
            register(self.conn,dict(m,fee_rate='0.0009'))
        a=Account(self.conn,KEY)
        cfg=dict(m,manifest=m,broker_account=ACCOUNT,native_mode='broker_live',sftp={},token='x'*48,
                 require_operator_panel=True,require_qmt_model=True,trading_days=[m['opening_day']],
                 session='isolated',max_quote_age_s=5,max_daily_buy_count=1,max_daily_buy_cny='5000',
                 max_single_buy_cny='5000',stop_file=str(self.root/'STOP'),ledger=str(self.root/'win.sqlite'),
                 force_exit_reasons=[])
        enroll(cfg,self.files)
        with closing(NativeLedger(cfg,business_clock=lambda:NOW)) as w:
            op=operator_link.Operator(cfg)
            seq=0
            def model():
                nonlocal seq
                seq+=1
                return poll(w,dict(session='isolated',mode=cfg['native_mode'],account_hash=m['account_hash'],
                           boot='one',seq=seq,wall=time.time(),snapshot=sample),NOW)
            self.assertFalse(model())
            operator_link.worker_event(w.db,'ONLINE')
            op.set('ACTIVE')
            # The fixture records operator activation just before its frozen business clock.
            w.db.execute('update operator_link set buy_after=?,armed_after=?',
                         (NOW.timestamp()-10,NOW.timestamp()-10));w.db.commit()
            def hb():
                h=heartbeat(w,NOW,cfg,sample['quotes'],window='RECOVERY')
                h.update(trial_digest=fingerprint(m),cash_available=sample['available'],cash_frozen='0',
                         total_asset=sample['asset'],positions=sample['positions'])
                a.heartbeat(h,NOW)
                return h
            hb()
            self.assertTrue(a.reconcile(NOW,acknowledge=True,operator='unit-fixture'))
            adm=dict(symbol=SYMBOL,status='READY',trade_unit=100,checked_at=NOW.astimezone(timezone.utc).isoformat(),mapping_version='fixture')
            with self.assertRaises(ValueError):issue(a,m,NOW,'wrong',adm)
            if side=='BUY':
                with self.assertRaises(ValueError):issue(a,m,NOW,fingerprint(m),dict(adm,status='PAUSED'))
            def dispatch(i):
                with psycopg.connect(self.dsn,autocommit=True) as other:
                    other.execute('set search_path to '+self.schema)
                    return issue(Account(other,KEY),m,NOW,fingerprint(m),adm)
            with ThreadPoolExecutor(2) as pool:
                self.assertCountEqual(list(pool.map(dispatch,range(2))),['RECORDED','ALREADY_RECORDED'])
            pump(a,self.files,NOW)
            w.run_once(self.files,NOW,cfg,sample['quotes'])
            if provisional_fill:
                from qmt_bridge.native import deny_reason
                source,seq=w.db.execute('select source,decision_seq from native_task').fetchone()
                child=load(source)
                msg=order(m,NOW)
                def denial(price,book=None,terms=None):
                    test_cfg=dict(cfg,live_trial=terms or cfg['live_trial'])
                    test_sample=dict(sample,quotes={SYMBOL:dict(QUOTE,**(book or {}))})
                    return deny_reason(w.db,test_cfg,msg,dict(child,price=price),test_sample,seq,NOW)
                self.assertEqual(denial('1.073'), 'OUTSIDE_APPROVED_TRIAL')
                self.assertEqual(denial('1.039'), 'LOCAL_BUY_RISK')
                self.assertEqual(denial('1.040',dict(at=(NOW-timedelta(seconds=10)).isoformat())), 'STALE_QUOTE')
                exact=dict(cfg['live_trial']);del exact['price_policy']
                self.assertEqual(denial('1.040',terms=exact), 'OUTSIDE_APPROVED_TRIAL')
            cmd=model()
            self.assertEqual((cmd['action'],cmd['side'],cmd['quantity']),('SUBMIT',side,100))
            self.assertFalse(model())
            sample['orders']=[dict(remark=cmd['remark'],sysid='TEST-123',ref='R1',symbol=SYMBOL,side=side,
                day=m['opening_day'],price=cmd['price'],quantity=100,filled=0,status=50)]
            self.assertFalse(model())
            w.run_once(self.files,NOW,cfg,sample['quotes'])
            pump(a,self.files,NOW)
            if provisional_fill:
                self.assertEqual(cmd['price'], QUOTE['ask'])
                sample['orders'][0].update(filled=100,status=56)
                sample['deals']=[dict(remark=cmd['remark'], sysid='TEST-123', symbol=SYMBOL, side=side,
                                      day=m['opening_day'], id='FILL-1', quantity=100, price=cmd['price'],
                                      amount='104.00', at=NOW.isoformat())]
                self.assertFalse(model())
                w.run_once(self.files,NOW,cfg,sample['quotes'])
                pump(a,self.files,NOW)
                row=self.conn.execute('select e.raw from qmt_event e join qmt_parent p '
                                      'on e.scope=p.scope and e.parent=p.id and e.rev=p.terminal').fetchone()
                receipt=load(bytes(row[0]))
                self.assertEqual((receipt['status'],receipt['fee_cny'],receipt['fee_source']),
                                 ('FILLED','10.00','ESTIMATED'))
                self.assertEqual(cancel_order(a,m,NOW),'TERMINAL')
                self.assertEqual(len(self.files.list('pending_archive')),1)
                return
            self.assertEqual(cancel_order(a,m,NOW),'CANCEL_REQUESTED')
            self.assertEqual(cancel_order(a,m,NOW),'ALREADY_REQUESTED')
            pump(a,self.files,NOW)
            w.run_once(self.files,NOW,cfg,sample['quotes'])
            self.assertEqual(model()['action'],'CANCEL')
            self.assertFalse(model())
            sample['orders'][0]['status']=54
            self.assertFalse(model())
            w.run_once(self.files,NOW,cfg,sample['quotes'])
            pump(a,self.files,NOW)
            terminal=self.conn.execute('select e.raw from qmt_event e join qmt_parent p '
                        'on e.scope=p.scope and e.parent=p.id and e.rev=p.terminal').fetchone()
            self.assertEqual(load(bytes(terminal[0]))['status'],'CANCELLED')
            self.assertEqual(cancel_order(a,m,NOW),'TERMINAL')
            self.assertEqual(len(self.files.list('pending_archive')),1)
            self.assertFalse((self.root/'win.sqlite.paper.sqlite').exists())

    def test_buy_issue_to_cancel_through_real_ledgers(self):
        self.run_flow('BUY')

    def test_best_ask_buy_provisional_fee_to_fill(self):
        self.run_flow('BUY',provisional_fill=True)

    def test_sell_issue_to_cancel_through_real_ledgers(self):
        self.run_flow('SELL')
