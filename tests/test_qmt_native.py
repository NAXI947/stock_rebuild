from contextlib import closing
from datetime import timedelta
from pathlib import Path
import hashlib
import json
import sqlite3
import tempfile
import time
import unittest
from unittest.mock import patch

from qmt_bridge import embedded_native as model
from qmt_bridge import operator_link
from qmt_bridge.native import NativeLedger, EDITOR_ACCOUNT, poll, settle_snapshot
from qmt_bridge.native_runner import enroll, business, editor_sample, verify_broker_snapshot
from qmt_bridge.protocol import dump,load
from qmt_bridge.transport import LocalFiles, QUEUES


class ResidentModel(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root=Path(temp.name)
        for q in QUEUES:
            (root/q).mkdir()
        self.files=LocalFiles(root)
        self.cfg=dict(environment='test',bridge_mode='dry_run',account_alias='native-test',native_mode='editor',
                      token='X'*48,session='run',broker_account=EDITOR_ACCOUNT,
                      ledger=str(root/'bridge.sqlite'),stop_file=str(root/'stop'),opening_cash='50000',
                      opening_positions=[],require_operator_panel=True,require_qmt_model=True,
                      business_start='2026-11-25T13:05:00+08:00',windows_start=time.time(),
                      trading_days=['2026-11-25'],allowed_etfs=['159805.SZ'],minimum_fee='5',fee_rate='0.0003',
                      max_quote_age_s=5,max_single_buy_cny='5000',max_daily_buy_cny='5000',max_daily_buy_count=2,
                      queue_root=str(root),force_exit_reasons=[],editor_quotes={'159805.SZ':dict(
                          bid='1.039',ask='1.040',ask_depth_cny='50000',tick_size='0.001',
                          upper='1.100',lower='0.900',tradeable=True)})
        enroll(self.cfg,self.files)
        self.ledger=NativeLedger(self.cfg,business_clock=lambda:business(self.cfg))
        self.addCleanup(self.ledger.close)
        self.seq=0
        self.operator=operator_link.Operator(self.cfg)
        self.request()
        operator_link.worker_event(self.ledger.db,'ONLINE')
        self.operator.set('ACTIVE')
        now=business(self.cfg)
        self.msg=dict(schema_version='qmt_bridge_v2',environment='test',bridge_mode='dry_run',
                      account_alias='native-test',client_order_id='one',symbol='159805.SZ',side='BUY',
                      cycle_id='cycle1',position_version=0,reason_code='ENTRY',source_order_id='report',
                      action_type='OPEN_BUY',target_shares=100,target_amount_cny='110',urgency='NORMAL',
                      ref_price='1.040',limit_price='1.040',max_buy_price='1.040',min_sell_price=None,
                      sell_ratio=None,trade_date=now.date().isoformat(),created_at=now.isoformat(),
                      expire_at=(now+timedelta(seconds=30)).isoformat())

    def stage(self):
        now=business(self.cfg)
        self.ledger.ingest('pending','one.json',dump(self.msg),now)
        self.ledger.execute('one',now,self.cfg,editor_sample(self.cfg)['quotes'])

    def request(self,ack=None,boot='boot'):
        self.seq+=1
        msg=dict(seq=self.seq,session='run',boot=boot,wall=time.time(),mode='editor',
                 account_hash=hashlib.sha256(EDITOR_ACCOUNT.encode()).hexdigest(),
                 snapshot=editor_sample(self.cfg))
        msg['return']=ack
        return poll(self.ledger,msg,business(self.cfg))

    def test_automatic_submit_once_across_lost_response_and_restart(self):
        self.stage()
        cmd=self.request()
        self.assertEqual((cmd['action'],cmd['parent'],cmd['quantity']),('SUBMIT','one',100))
        self.assertFalse(self.request())
        self.assertFalse(self.request(boot='restart'))
        self.assertEqual(self.operator.snapshot()['mode'],'PAUSED')
        self.assertFalse(self.request(dict(remark=cmd['remark'],action='SUBMIT',ok=True,api_return=0),boot='restart'))
        self.stage()
        with self.ledger.db as db:
            self.assertEqual(db.execute('select count(*) from native_task').fetchone(),(1,))
            last=load(db.execute('select raw from events order by rev desc limit 1').fetchone()[0])
            self.assertEqual((last['status'],last['reason_code'],last['filled_shares']),('REJECTED','EDITOR_CALL_RETURN',0))
        self.assertFalse(Path(self.cfg['ledger']+'.paper.sqlite').exists())

    def test_stop_or_pause_after_staging(self):
        self.stage()
        self.operator.set('STOPPED')
        self.operator.set('ACTIVE')
        self.assertFalse(self.request())
        self.assertEqual(self.ledger.db.execute('select phase from native_task').fetchone(),('DONE',))

    def test_model_restart_before_send_requires_rearm(self):
        self.stage()
        self.assertFalse(self.request(boot='another'))
        self.assertEqual(self.operator.snapshot()['mode'],'PAUSED')
        with self.assertRaises(ValueError):
            self.request(boot='boot')

    def test_broker_query_cancel_and_partial_terminal_wait_for_fills(self):
        self.stage()
        cmd=self.request()
        remark=cmd['remark']
        row=dict(remark=remark,sysid='ABC123',ref='12',symbol=self.msg['symbol'],side='BUY',day=self.msg['trade_date'],
                 quantity=100,filled=0,status=50,price='1.040')
        sample=dict(orders=[row],deals=[])
        db=self.ledger.db
        with db:
            settle_snapshot(db,self.cfg,sample)
        self.operator.set('STOPPED')
        cancel=self.request()
        self.assertEqual((cancel['action'],cancel['sysid']),('CANCEL','ABC123'))
        self.assertFalse(self.request())
        row.update(filled=40,status=53)
        with db:
            settle_snapshot(db,self.cfg,sample)
        self.assertEqual(self.ledger.venue.lookup(remark)['state'],'SUBMITTED')
        fill=dict(remark=remark,sysid='ABC123',id='D1',day=row['day'],symbol=row['symbol'],side='BUY',
                  at=self.msg['created_at'],quantity=40,price='1.040',amount='41.60')
        sample['deals']=[fill,dict(fill)]
        with db:
            settle_snapshot(db,self.cfg,sample)
        self.stage()
        last=load(db.execute('select raw from events order by rev desc limit 1').fetchone()[0])
        self.assertEqual((last['status'],last['filled_shares'],len(last['fills'])),('PARTIAL_CANCELLED',40,1))
        with self.assertRaises(ValueError),db:
            settle_snapshot(db,self.cfg,dict(sample,orders=[dict(row,symbol='600000.SH')]))

    def test_editor_identity_and_mode_never_select_broker(self):
        with self.assertRaises(ValueError):
            NativeLedger(dict(self.cfg,broker_account='123456'))
        with self.assertRaises(ValueError):
            NativeLedger(dict(self.cfg,native_mode='broker_live'))
        with patch.multiple(model,create=True,MODE='editor',ACCOUNT='123456',account='123456',SYMBOLS=('159805.SZ',)):
            with self.assertRaises(ValueError):
                model.invoke(None,dict(action='SUBMIT',remark='a'*24,valid_until=time.time()+.6))


    def test_reconciliation_detects_broker_omission_and_extra_rows(self):
        day = self.msg['trade_date']
        proof = dict(trade_date=day, orders_query_ok=True, trades_query_ok=True, trades=[], orders=[dict(
            order_remark='r', order_sysid='S', symbol='159805.SZ', side='BUY', submitted_shares=100,
            filled_shares=0, price='1.040', state='SUBMITTED')])
        order = dict(day=day, remark='r', sysid='S', symbol='159805.SZ', side='BUY', quantity=100,
                     filled=0, price='1.04', status=50)
        sample = dict(orders=[order], deals=[])
        verify_broker_snapshot(proof, sample)
        self.assertTrue(proof['orders_query_ok'] and proof['trades_query_ok'])
        sample['orders'] = []
        sample['deals'] = [dict(day=day, symbol='159805.SZ', id='external', quantity=50,
                                price='1.04', amount='52.00', at=self.msg['created_at'])]
        verify_broker_snapshot(proof, sample)
        self.assertFalse(proof['orders_query_ok'])
        self.assertFalse(proof['trades_query_ok'])

    def test_rejection_never_publishes_an_accepted_order(self):
        self.stage()
        cmd = self.request()
        order = dict(remark=cmd['remark'], sysid='', ref='12', symbol=self.msg['symbol'], side='BUY',
                     day=self.msg['trade_date'], quantity=100, filled=0, status=49, price='1.040')
        db = self.ledger.db
        with db:
            settle_snapshot(db,self.cfg,dict(orders=[order],deals=[]))
        self.assertIsNone(self.ledger.venue.lookup(cmd['remark']))
        order.update(sysid='S1', status=57)
        with db:
            settle_snapshot(db,self.cfg,dict(orders=[order],deals=[]))
        self.stage()
        states = [load(r[0])['status'] for r in db.execute('select raw from events order by rev')]
        self.assertEqual(states[-1], 'REJECTED')
        self.assertNotIn('SUBMITTED', states)
