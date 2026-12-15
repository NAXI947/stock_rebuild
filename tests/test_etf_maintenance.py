"""Reference upkeep must never block or rewrite Hermes decisions."""
from copy import deepcopy
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from modules.strategy_hermes.etf_maintenance import MaintenanceQueue,allowed_window,execute_job,feedback,_reference
from modules.strategy_hermes.ledger import encode
from modules.strategy_hermes.simulator import moment
from modules.strategy_hermes.stage2.maintenance_store import live_mapping,publish_mapping
import test_stage2_postgres as fixtures
from test_stage1 import D1,D2,DAYS,stamp


class Windows(unittest.TestCase):
    def test_weight_repair_uses_the_original_failed_keys_and_remaining_budget(self):
        from unittest.mock import MagicMock
        from modules.strategy_hermes.ledger import fingerprint
        from modules.strategy_hermes.stage2.mapping_maintenance import VERSION
        ledger=MagicMock()
        queue=MaintenanceQueue(ledger,[])
        queue.queue=Mock()
        details=dict(weights={index:{} for index in ['931161.CSI','931238.CSI','399006.SZ']})
        queue.queue.get.return_value=dict(task='etf_maintenance',mode='retry',status='PARTIAL',
            business_date='2026-11-25',scheduled_date='2026-11-26',requests_used=117,request_budget=120,
            result=dict(mapping_details=details))
        scope=dict(api='index_weight',params=dict(index_code='931161.CSI',start_date='20260924',end_date='20261125'),
                   period='2026-11-26',version=VERSION)
        db=ledger._connect.return_value.__enter__.return_value
        db.execute.return_value=[(fingerprint(['maintenance:index_weight',scope]),),
            (fingerprint(['maintenance:weight_constituents',dict(index='931238.CSI',period='2026-11-26')]),)]
        queue.repair_failed_weights('parent')
        body,budget=queue.queue.enqueue.call_args.args
        self.assertEqual((body['repair_indexes'],body['business_date'],budget),
                         (['931161.CSI','931238.CSI'],'2026-11-25',3))
        db.execute.return_value=[]
        with self.assertRaisesRegex(ValueError,'no bounded failed index scope'):
            queue.repair_failed_weights('parent')

    def test_maintenance_cannot_run_during_research(self):
        for hour in ('09:00','09:35','13:05','14:30','15:35'):
            for mode in ('market','retry','close','review','preopen'):
                self.assertFalse(allowed_window(mode,moment(stamp(D1,hour))))
        for mode,hour in [('market','10:00'),('retry','14:15')]:
            self.assertTrue(allowed_window(mode,moment(stamp(D1,hour))))

    def test_missing_configuration_is_visible_partial_feedback(self):
        text=feedback(dict(mode='close',business_date=D1,request_id='test'),
                      dict(items=[dict(dataset='history',status='CONFIG_UNAVAILABLE')]))
        self.assertIn('部分完成',text)
        self.assertIn('CONFIG_UNAVAILABLE',text)
        self.assertIn('Hermes照常研判',text)


@unittest.skipUnless(os.environ.get('STAGE2_TEST_ENV_FILE'),'requires isolated PostgreSQL/Redis')
class MaintenanceIntegration(unittest.TestCase):
    def setUp(self):
        fixtures.StageTwo.setUp(self)
        self.work=TemporaryDirectory(dir=os.environ.get('STAGE1_TEST_ROOT'))
        self.addCleanup(self.work.cleanup)
        self.calendar=Path(self.work.name,'calendar.json')
        self.calendar.write_text(encode(dict(schema_version='hotspot_trade_calendar_v1',source='quant.trade_calendar',
            exchange='SSE',range_start=DAYS[0],range_end=DAYS[-1],days={d:True for d in DAYS})),encoding='utf-8')
        self.mapping=Path(self.work.name,'mapping.json')
        self.mapping.write_text(encode(self.map),encoding='utf-8')
        self.queue=MaintenanceQueue(self.store,self.calendar)
        self.now=moment(stamp(D2,'10:00'))

    def clean(self):
        with self.store._connect() as conn:
            conn.execute('DELETE FROM maintained_mappings WHERE ns=%s',(self.ns,))
            conn.execute('DELETE FROM left_right_backfill_requests WHERE ns=%s',(self.ns,))
            conn.execute('DELETE FROM left_right_backfill_jobs WHERE ns=%s',(self.ns,))
        fixtures.StageTwo.clean(self)

    def test_manual_weight_repair_counts_each_transient_retry_and_reuses_receipts(self):
        index='399330.SZ'
        body=dict(task='etf_maintenance',mode='weight_repair',request_id='weight-retry-test',
                  repair_indexes=[index],parent_job_id='parent',scheduled_date=D2,business_date=D1)
        job=self.queue.queue.enqueue(body,2)
        operation=Mock(side_effect=[TimeoutError(),{'rows':100}])
        def maintain(ledger,mapping,market,calendar,config,captures,now,request,checkpoint,**options):
            for _ in range(2):
                receipt=request('maintenance:weight_constituents',dict(index=index,period=D2),operation)
                self.assertEqual(receipt['status'],'SAVED')
            return mapping,dict(weights={index:dict(status='CURRENT',complete=True)})
        executor=SimpleNamespace(queue=self.queue.queue,stop=Event(),paused=lambda:False,
            external_enabled=lambda:True,config=None,captures=None)
        with patch.dict(os.environ,APP_MAPPING_FILE=str(self.mapping),ENABLE_QQ_PUSH='false'), \
                patch('modules.strategy_hermes.stage2.mapping_maintenance.maintain',side_effect=maintain):
            self.assertEqual(execute_job(executor,self.queue.queue.claim()),'SUCCEEDED')
        self.assertEqual((operation.call_count,self.queue.queue.get(job['job_id'])['requests_used']),(2,2))

    def test_etf_display_name_backfill_reuses_catalog_and_corrects_only_after_weekly_check(self):
        from modules.strategy_hermes.sector_etf_info import read_info
        from modules.strategy_hermes.stage2 import mapping_maintenance as maintenance
        from modules.strategy_hermes.stage2.reference_policy import ReferencePolicy
        from modules.strategy_hermes.stage2.tushare_bootstrap import SourceFailure, save

        known, missing, cached, new, unavailable, out_of_scope = (
            '599010.SH', '599011.SH', '599012.SH', '599013.SH', '599014.SH', '599015.SH')
        codes = (known, missing, cached, new, unavailable, out_of_scope)
        start = moment('2038-01-04T10:00:00+08:00')
        api_calls = []

        def row(code, name, index=None):
            return dict(ts_code=code, index_code=index, list_status='L', etf_type='纯境内', csname=name)

        def clean_catalog():
            with self.store._connect() as conn, conn.transaction():
                conn.execute('DELETE FROM supplier_etf_catalog WHERE code=ANY(%s)', (list(codes),))
                conn.execute("""DELETE FROM supplier_batches WHERE api='etf_basic' AND EXISTS
                    (SELECT FROM jsonb_array_elements(normalized) item WHERE item->>'ts_code'=ANY(%s))""", (list(codes),))
                conn.execute("""DELETE FROM supplier_market_batches WHERE provider='maintenance'
                    AND endpoint='etf_basic' AND collected_at=ANY(%s)""",
                    ([start + timedelta(days=d) for d in (0, 1, 2, 7)]
                     + [start + timedelta(days=7, hours=4, minutes=15)],))

        self.addCleanup(clean_catalog)
        existing = [row(known, '原简称', '000300.SH')]
        save(self.store, 'etf_basic', {'fixture': self.ns}, existing, existing)
        mapping = dict(products={known: dict(index_code='000300.SH', name='原简称',
                       source_classification='纯境内', rule=dict(verified=True))})

        def run(offset, quotes, rows, *, mode='market'):
            now = start + timedelta(days=offset, minutes=255 if mode == 'retry' else 0)
            market = {'quotes': {code: {'price_cny': '1'} for code in quotes}}
            with self.store._connect() as conn:
                conn.execute("""INSERT INTO snapshot_state(ns,dataset,body,observed_at,revision)
                    VALUES (%s,'market',%s,%s,0) ON CONFLICT(ns,dataset) DO UPDATE SET
                    body=excluded.body,observed_at=excluded.observed_at""", (self.ns, encode(market), now))

            def fetch(api, params, **kwargs):
                api_calls.append(params['list_status'])
                self.assertEqual(api, 'etf_basic')
                if params['list_status'] != 'L':
                    return []
                if rows is None:
                    raise SourceFailure('test supplier unavailable', kind='NOT_PUBLISHED')
                return rows

            def request(source, scope, operation):
                self.assertEqual(source, 'maintenance:etf_basic')
                try:
                    return dict(status='SAVED', receipt=operation())
                except SourceFailure:
                    return dict(status='FAILED', error_kind='NOT_PUBLISHED')

            summary = {}
            policy = ReferencePolicy(mapping, now, mode)
            with patch.object(maintenance, 'Tushare', return_value=SimpleNamespace(config={}, fetch=fetch)), \
                 patch.object(maintenance, 'datetime', SimpleNamespace(now=lambda *args: now)):
                maintenance._catalog_maintenance(self.store, mapping, 'isolated', now, now.date(),
                    request, lambda: None, summary, policy, market=market)
            return summary

        def page_names():
            return {item['code']: item['name'] for item in read_info(self.store, 'kind=etfs')['items']}

        quotes = [known, missing]
        base = [row(known, '新简称', '000300.SH'), row(missing, '初次补录'), row(cached, '目录中已存')]
        run(0, quotes, base + [row(out_of_scope, '不在行情中')])
        self.assertEqual(page_names(), {known: '原简称', missing: '初次补录'})
        self.assertEqual(api_calls, ['L', 'D', 'P'])
        with self.store._connect() as conn:
            self.assertEqual(conn.execute('SELECT index_code FROM supplier_etf_catalog WHERE code=%s', (missing,)).fetchone(), (None,))
            self.assertIsNone(conn.execute('SELECT code FROM supplier_etf_catalog WHERE code=%s', (out_of_scope,)).fetchone())
        self.assertNotIn(missing, mapping['products'])
        self.assertTrue(mapping['products'][known]['rule']['verified'])

        quotes.append(cached)
        run(1, quotes, None)
        self.assertEqual(page_names()[cached], '目录中已存')
        self.assertEqual(api_calls.count('L'), 1)
        quotes.append(new)
        run(1, quotes, base + [row(new, '新增行情 ETF', 'INDEX.UNKNOWN')])
        self.assertEqual(page_names()[new], '新增行情 ETF')
        self.assertEqual(page_names()[known], '原简称')
        quotes.append(unavailable)
        run(1, quotes, None)
        self.assertEqual(api_calls.count('L'), 2)
        self.assertIsNone(page_names()[unavailable])

        result = run(2, quotes, None)
        self.assertEqual(result['catalog_names']['L']['status'], 'RETAINED')
        run(2, quotes, None)
        self.assertEqual(api_calls.count('L'), 3)
        self.assertEqual(page_names()[known], '原简称')

        run(7, quotes, None)
        self.assertEqual(page_names()[known], '原简称')
        run(7, quotes, [row(known, '新简称', '000300.SH'), row(missing, '  '), row(new, '新增行情更名')], mode='retry')
        names = page_names()
        self.assertEqual(names[known], '新简称')
        self.assertEqual(names[missing], '初次补录')
        self.assertEqual(names[new], '新增行情更名')
        self.assertTrue(mapping['products'][known]['rule']['verified'])
        self.assertNotIn(new, mapping['products'])

    def eod_run(self, day, status):
        from modules.strategy_hermes import etf_maintenance as maintenance
        frozen=moment(stamp(day,'05:01'))
        prepared=self.queue.prepare('eod_history',now=frozen)
        claim=self.queue.queue.claim()
        executor=SimpleNamespace(queue=self.queue.queue,stop=Event(),paused=lambda:False,external_enabled=lambda:True,
                                 config='unused',captures='unused')
        class Clock(datetime):
            @classmethod
            def now(cls,tz=None):return frozen
        forbidden=AssertionError('history-only maintenance must not touch references or mapping')
        refresh=Mock(return_value=dict(status=status))
        with patch.object(maintenance,'datetime',Clock), \
             patch.object(maintenance,'_reference',side_effect=forbidden), \
             patch('modules.strategy_hermes.stage2.mapping_maintenance.maintain',side_effect=forbidden), \
             patch('modules.strategy_hermes.stage2.etf_statistics.select_targets',return_value=['512480.SH','512800.SH']) as select, \
             patch('modules.strategy_hermes.stage2.etf_statistics.refresh',refresh), \
             patch.dict(os.environ,APP_MAPPING_FILE=str(self.mapping),ENABLE_QQ_PUSH='true'):
            state=execute_job(executor,claim)
        return prepared,state,select,refresh

    def test_next_morning_history_runs_alone_inside_its_own_budget(self):
        from modules.strategy_hermes.etf_maintenance import EOD_MAX_REQUESTS, HISTORY_BATCH
        from modules.strategy_hermes.stage2.etf_statistics import MAX_BATCHES, MAX_PRODUCTS
        self.assertEqual(HISTORY_BATCH,MAX_PRODUCTS)                    # one job batch is one provider batch
        self.assertGreaterEqual(EOD_MAX_REQUESTS,2*MAX_BATCHES)         # two requests for each batch
        for hour in ('04:59','05:45','14:40','15:41','16:00'):   # never on the session's own afternoon
            self.assertEqual(self.queue.prepare('eod_history',now=moment(stamp(D2,hour)))['state'],'SKIPPED')
        prepared,state,select,refresh=self.eod_run(D2,'READY')
        self.assertEqual((prepared['state'],prepared['request_budget']),('QUEUED',96))
        self.assertEqual(prepared['business_date'],D1)                 # previous session, scheduled on D2
        self.assertEqual(state,'SUCCEEDED')
        self.assertEqual(select.call_args.kwargs,{})                    # every incomplete product, no cap
        # Both products travel in one batch.
        self.assertEqual([(c.kwargs['attempt'],c.kwargs['symbols']) for c in refresh.call_args_list],
                         [('eod_history',['512480.SH','512800.SH'])])
        items=self.queue.status(prepared['run_id'])['result']['items']
        self.assertEqual([(item['status'],item['message']) for item in items],[('READY','日线就绪2只')])
        self.assertEqual(self.queue.prepare('eod_history',now=moment(stamp(D2,'05:30')))['run_id'],prepared['run_id'])
        with self.store._connect() as conn:
            self.assertEqual(conn.execute('SELECT count(*) FROM outbox WHERE ns=%s',(self.ns,)).fetchone()[0],0)
            self.assertEqual(conn.execute('SELECT count(*) FROM maintained_mappings WHERE ns=%s',(self.ns,)).fetchone()[0],0)

    def test_next_morning_history_notifies_only_when_incomplete(self):
        prepared,state,_,_=self.eod_run(D2,'PARTIAL')
        self.assertEqual(state,'PARTIAL')
        items=self.queue.status(prepared['run_id'])['result']['items']
        # One summary line, then the products that still need a retry.
        self.assertEqual((items[0]['status'],items[0]['message']),('PARTIAL','日线就绪0只，待补2只'))
        self.assertEqual([item.get('etf_code') for item in items[1:]],['512480.SH','512800.SH'])
        with self.store._connect() as conn:
            self.assertEqual(conn.execute('SELECT count(*) FROM outbox WHERE ns=%s',(self.ns,)).fetchone()[0],1)

    def test_operator_history_runs_outside_the_windows_under_an_attempt_of_its_own(self):
        from datetime import date
        from modules.strategy_hermes import etf_maintenance as maintenance
        days,day=[],date.fromisoformat(D2)
        while len(days)<30:
            if day.weekday()<5:days.append(day.isoformat())
            day-=timedelta(days=1)
        self.calendar.write_text(encode(dict(schema_version='hotspot_trade_calendar_v1',source='quant.trade_calendar',
            exchange='SSE',range_start=days[-1],range_end=days[0],days={d:True for d in days})),encoding='utf-8')
        frozen=moment(stamp(D2,'16:00'))                                  # after the close, outside every window
        with self.assertRaises(maintenance.BackfillRefused) as refused:
            self.queue.history_backfill('op-1',now=moment(stamp(D2,'10:05')))
        self.assertEqual(refused.exception.code,'MAINTENANCE_WINDOW')
        prepared=self.queue.history_backfill('op-1',now=frozen)
        self.assertEqual((prepared['state'],prepared['mode'],prepared['request_budget'],prepared['business_date']),
                         ('QUEUED','operator_history',maintenance.EOD_MAX_REQUESTS,D2))
        claim=self.queue.queue.claim()
        self.assertRegex(claim.body['attempt_name'],r'^web-[0-9a-f]{16}$')
        executor=SimpleNamespace(queue=self.queue.queue,stop=Event(),paused=lambda:False,external_enabled=lambda:True,
                                 config='unused',captures='unused')
        class Clock(datetime):
            @classmethod
            def now(cls,tz=None):return frozen
        forbidden=AssertionError('an operator history run only stores history rows')
        refresh=Mock(return_value=dict(status='PARTIAL'))
        with patch.object(maintenance,'datetime',Clock), \
             patch.object(maintenance,'_reference',side_effect=forbidden), \
             patch('modules.strategy_hermes.stage2.mapping_maintenance.maintain',side_effect=forbidden), \
             patch('modules.strategy_hermes.stage2.product_admission.republish_admission',side_effect=forbidden), \
             patch('modules.strategy_hermes.stage2.etf_statistics.select_targets',return_value=['512480.SH','512800.SH']), \
             patch('modules.strategy_hermes.stage2.etf_statistics.refresh',refresh), \
             patch.dict(os.environ,APP_MAPPING_FILE=str(self.mapping),ENABLE_QQ_PUSH='true'):
            state=execute_job(executor,claim)
        self.assertEqual(state,'PARTIAL')
        call,=refresh.call_args_list
        self.assertEqual((call.kwargs['attempt'],call.kwargs['operator'],call.kwargs['symbols']),
                         ('operator-'+claim.body['attempt_name'],True,['512480.SH','512800.SH']))
        status=self.queue.status(prepared['run_id'])
        self.assertEqual([(item['status'],item['message']) for item in status['result']['items']][0],
                         ('PARTIAL','日线就绪0只，待补2只'))
        self.assertIn('【ETF资料维护｜手动补采】',status['feedback'])
        with self.store._connect() as conn:
            # Read on the page that queued it: no QQ notice even when products are left over, and no new mapping.
            self.assertEqual(conn.execute('SELECT count(*) FROM outbox WHERE ns=%s',(self.ns,)).fetchone()[0],0)
            self.assertEqual(conn.execute('SELECT count(*) FROM maintained_mappings WHERE ns=%s',(self.ns,)).fetchone()[0],0)
        self.assertEqual(self.queue.history_backfill('op-1',now=frozen)['run_id'],prepared['run_id'])
        second=self.queue.history_backfill('op-2',now=frozen)
        self.assertNotEqual(second['run_id'],prepared['run_id'])
        gate=self.queue.backfill_gate(now=frozen)
        self.assertEqual((gate['allowed'],gate['reason'],gate['used_today'],gate['active']['job_id']),
                         (False,'MAINTENANCE_ACTIVE',2,second['run_id']))

    def test_worker_submits_previous_session_history_once_per_trading_day(self):
        from modules.strategy_hermes.etf_maintenance import EodHistoryTrigger
        clock={'now':moment(stamp(D2,'04:59'))}
        trigger=EodHistoryTrigger(self.queue,enabled=lambda:True,clock=lambda:clock['now'])
        self.assertIsNone(trigger.tick())                                 # before 05:00: nothing submitted
        clock['now']=moment(stamp(D2,'05:01'))
        first=trigger.tick()
        self.assertEqual((first['state'],first['mode']),('QUEUED','eod_history'))
        clock['now']=moment(stamp(D2,'05:20'))
        self.assertEqual(trigger.tick(),first)
        clock['now']=moment(stamp(D2,'15:41'))                            # the session's own afternoon never submits
        self.assertEqual(trigger.tick(),first)
        with self.store._connect() as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM left_right_backfill_jobs WHERE ns=%s",(self.ns,)).fetchone()[0],1)
        disabled=EodHistoryTrigger(self.queue,enabled=lambda:False,clock=lambda:moment(stamp(D1,'05:05')))
        self.assertIsNone(disabled.tick())

    def test_native_trigger_is_idempotent_and_intraday_is_skipped(self):
        first=self.queue.prepare('market',now=self.now)
        second=self.queue.prepare('market',now=self.now)
        self.assertEqual(first['run_id'],second['run_id'])
        self.assertEqual(first['state'],'QUEUED')
        self.assertEqual(self.queue.prepare('market',now=moment(stamp(D1,'13:05')))['state'],'SKIPPED')
        with self.store._connect() as conn:
            self.assertEqual(conn.execute('SELECT count(*) FROM events WHERE ns=%s',(self.ns,)).fetchone()[0],0)

    def test_local_versions_are_immutable_and_cutoff_aware(self):
        changed=deepcopy(self.map);changed['version']='maintained-fixture'
        changed['sectors']['new:partial']=dict(members=[],unresolved_count=20)
        self.assertTrue(publish_mapping(self.store,changed,{'status':'PARTIAL'},self.now))
        self.assertEqual(live_mapping(self.store,self.mapping,moment(stamp(D1,'13:05')))['version'],self.map['version'])
        self.assertEqual(live_mapping(self.store,self.mapping,self.now),changed)
        self.assertFalse(publish_mapping(self.store,changed,{'status':'PARTIAL'},self.now))
        modified=deepcopy(changed);modified['products']={}
        with self.assertRaises(ValueError):publish_mapping(self.store,modified,{},self.now)

    def test_stale_parent_cannot_replace_a_newer_published_mapping(self):
        first=deepcopy(self.map);first['version']='maintained-first'
        publish_mapping(self.store,first,{},self.now,expected_parent=self.map['version'])
        second=deepcopy(first);second['version']='maintained-second'
        publish_mapping(self.store,second,{},self.now,expected_parent=first['version'])
        stale=deepcopy(first);stale['version']='maintained-stale'
        with self.assertRaisesRegex(ValueError,'MAPPING_PARENT_CONFLICT'):
            publish_mapping(self.store,stale,{},self.now,expected_parent=first['version'])
        self.assertEqual(live_mapping(self.store,self.mapping,self.now)['version'],second['version'])

    def test_cancelled_maintenance_cannot_activate_completed_partial_mapping(self):
        prepared=self.queue.prepare('market',now=self.now)
        claim=self.queue.queue.claim()
        executor=SimpleNamespace(queue=self.queue.queue,stop=Event(),paused=lambda:False,external_enabled=lambda:True,
                                 config='unused',captures='unused')
        changed=deepcopy(self.map);changed['version']='cancelled-partial'
        def maintain(*args,**kwargs):
            self.queue.queue.cancel(prepared['run_id'])
            return changed,dict(status='PARTIAL',interrupted='LEASE_LOST_OR_CANCELLED')
        frozen=self.now
        class Clock(datetime):
            @classmethod
            def now(cls,tz=None):return frozen
        with patch('modules.strategy_hermes.etf_maintenance.datetime',Clock), \
             patch('modules.strategy_hermes.etf_maintenance._reference'), \
             patch('modules.strategy_hermes.stage2.mapping_maintenance.maintain',side_effect=maintain), \
             patch.dict(os.environ,APP_MAPPING_FILE=str(self.mapping),ENABLE_QQ_PUSH='true'):
            self.assertEqual(execute_job(executor,claim),'CANCELLED')
        with self.store._connect() as conn:
            self.assertEqual(conn.execute('SELECT count(*) FROM maintained_mappings WHERE ns=%s',(self.ns,)).fetchone()[0],0)
            self.assertEqual(conn.execute('SELECT count(*) FROM outbox WHERE ns=%s',(self.ns,)).fetchone()[0],0)

    def test_source_failure_still_saves_successful_mapping_and_feedback(self):
        prepared=self.queue.prepare('market',now=self.now)
        claim=self.queue.queue.claim()
        executor=SimpleNamespace(queue=self.queue.queue,stop=Event(),paused=lambda:False,external_enabled=lambda:True,
                                 config='unused',captures='unused')
        changed=deepcopy(self.map);changed['version']='maintenance-partial'
        def partial_reference(executor,claim,request,checkpoint,now,result):
            result['items'].append(dict(dataset='stock_basic',status='FAILED',message='SourceFailure'))
        frozen=self.now
        class Clock(datetime):
            @classmethod
            def now(cls,tz=None):return frozen
        with patch('modules.strategy_hermes.etf_maintenance.datetime',Clock), \
             patch('modules.strategy_hermes.etf_maintenance._reference',partial_reference), \
             patch('modules.strategy_hermes.stage2.mapping_maintenance.maintain',return_value=(changed,{'status':'PARTIAL'})), \
             patch('modules.strategy_hermes.stage2.etf_statistics.select_targets',return_value=[]), \
             patch.dict(os.environ,APP_MAPPING_FILE=str(self.mapping),ENABLE_QQ_PUSH='true'):
            self.assertEqual(execute_job(executor,claim),'PARTIAL')
        saved=self.queue.status(prepared['run_id'])
        self.assertEqual(saved['state'],'PARTIAL')
        self.assertEqual(saved['qq']['state'],'PENDING')
        self.assertEqual(saved['result']['mapping']['version'],changed['version'])
        with self.store._connect() as conn:
            for table in ('events','cycles','simulation_orders','simulation_fills','native_round_jobs'):
                self.assertEqual(conn.execute(f'SELECT count(*) FROM {table} WHERE ns=%s',(self.ns,)).fetchone()[0],0)


if __name__=='__main__':unittest.main()
