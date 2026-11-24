"""Native OCTOP handoff: durable inputs, publication and retry boundaries."""
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from modules.strategy_hermes.ledger import encode
from modules.strategy_hermes.simulator import moment
from modules.strategy_hermes.stage2.native_rounds import (
    NativeRounds, _alert_analysis_size, _bounded_native_analysis, _native_model_sector, _validate_decisions,
    native_tick,
)
import test_stage2_postgres as fixtures
from test_stage1 import A, D1, D2, DAYS, ETF, stamp


class SubmissionValidation(unittest.TestCase):
    def test_incomplete_duplicate_or_unexpected_sectors_are_rejected(self):
        row = dict(sector_id=A,phase='UNKNOWN',evidence_refs=['current'])
        for decisions in ([],[row,row],[{**row,'sector_id':'foreign'}],[{**row,'phase':'BUY'}],
                          [{**row,'price':100}],[{**row,'evidence_refs':'current'}]):
            with self.subTest(decisions=decisions), self.assertRaises(ValueError):
                _validate_decisions(decisions,dict(evidence={A:{}}))
        _validate_decisions([row],dict(evidence={A:{}}))

    def test_v3_model_view_keeps_choices_and_fact_references_without_repeated_audit_metadata(self):
        pair = dict(known_exposure='0.16', max_possible_exposure='0.16', upper_bound_status='PROVEN',
                    exposure_tier='CORE_REPRESENTATIVE', representativeness_status='RELEVANCE_NOT_REJECTED',
                    reason_codes=[], fact_refs=['batch-' * 80])
        option = dict(etf=ETF, representativeness=pair, association_evidence=['batch-' * 80],
                      reference_stats={stat: dict(status='MISSING', as_of_date=D1, source_batches=['batch-' * 80])
                                       for stat in ('aum_yuan','adv20','adv5')})
        option['reference_stats']['aum_yuan'].update(status='AVAILABLE', value='15939828391.0000', unit='CNY')
        rejected = {**pair, 'exposure_tier':'BELOW_FLOOR', 'representativeness_status':'WEAK_OVERLAP_REJECTED',
                    'reason_codes':['WEAK_OVERLAP_REJECTED']}
        observation = {**option, 'etf':'159901.SZ', 'name':'观察ETF', 'index':'399001.SZ', 'weight_as_of':D1,
                       'exposure_basis':'COMPLETE', 'held':False, 'representativeness':rejected}
        evidence = dict(sector_id=A, current=[dict(ref='current')], previous=[],
                        fact_catalog={'sector_return':dict(scope='SECTOR',text='unchanged',source_refs=['batch-' * 80])},
                        etf_options=dict(products=[option], observation_products=[observation]))
        before = encode(evidence)
        model = _native_model_sector(evidence)
        self.assertEqual(encode(evidence), before)
        self.assertEqual(model['current'], evidence['current'])
        self.assertEqual(model['fact_catalog'], {'sector_return':{'scope':'SECTOR','text':'unchanged'}})
        self.assertEqual(model['etf_options']['products'][0]['etf'], ETF)
        self.assertEqual(model['etf_options']['observation_products'][0]['etf'], '159901.SZ')
        self.assertEqual(model['etf_options']['products'][0]['representativeness']['known_exposure'], '0.16')
        self.assertEqual(model['etf_options']['products'][0]['reference_stats']['aum_yuan']['value'],
                         '1.59398283910000E+10')
        self.assertLess(len(encode(model)), len(before) // 2)

        analysis = {'sectors':[evidence]}
        watch = {'etf':'159901.SZ', 'representativeness':{'representativeness_status':'WEAK_OVERLAP_REJECTED'}}
        compact = {'etf':'159901.SZ', 'name':'观察ETF', 'representativeness':{
            'known_exposure':'0.16', 'exposure_tier':'BELOW_FLOOR', 'representativeness_status':'WEAK_OVERLAP_REJECTED'}}
        sizes = [len(encode({'sectors':[_native_model_sector(evidence, brief=brief)]}).encode('utf-8')) for brief in (1, 2)]
        for size, expected in ((sizes[0], compact), (sizes[0]-1, watch), (sizes[1], watch)):
            with patch('modules.strategy_hermes.stage2.native_rounds.MAX_NATIVE_ANALYSIS_BYTES', size):
                brief, = _bounded_native_analysis(analysis)['sectors']
            self.assertEqual(brief['fact_catalog'], model['fact_catalog'])
            self.assertEqual(brief['etf_options']['products'], model['etf_options']['products'])
            self.assertEqual(brief['etf_options']['observation_products'], [expected])
        with patch('modules.strategy_hermes.stage2.native_rounds.MAX_NATIVE_ANALYSIS_BYTES', sizes[1]-1):
            with self.assertRaisesRegex(ValueError, 'exceeds transport budget'):
                _bounded_native_analysis(analysis)

    def test_compact_watch_entry_keeps_what_its_status_does_not_already_say(self):
        pair = dict(known_exposure='0.04', max_possible_exposure='0.21', upper_bound_status='UNPROVEN',
                    exposure_tier='BELOW_FLOOR', representativeness_status='WEAK_OVERLAP_REJECTED',
                    reason_codes=['WEAK_OVERLAP_REJECTED', 'WEIGHTS_UNVERIFIED'])
        row = dict(etf=ETF, name='持仓ETF', index='399001.SZ', weight_as_of=D1, exposure_basis='LOWER_BOUND',
                   held=True, representativeness=pair, reference_stats={})
        evidence = dict(fact_catalog={}, etf_options=dict(products=[], observation_products=[row]))
        compact, = _native_model_sector(evidence, brief=1)['etf_options']['observation_products']
        self.assertEqual(compact, dict(etf=ETF, name='持仓ETF', held=True, exposure_basis='LOWER_BOUND',
                                       representativeness=pair))
        minimal, = _native_model_sector(evidence, brief=2)['etf_options']['observation_products']
        self.assertEqual(minimal, dict(etf=ETF, held=True,
                                       representativeness={'representativeness_status':'WEAK_OVERLAP_REJECTED'}))

    def test_analysis_size_alert_starts_at_ninety_percent_of_the_limit(self):
        class Recorder:
            ns, rows = 'fixture', []
            def _connect(self):
                return self
            def __enter__(self):
                return self
            def __exit__(self, *exc):
                return False
            def execute(self, sql, params):
                self.rows.append(params)
        ledger = Recorder()
        job = dict(run_id='11111111-1111-4111-8111-111111111111', claim=SimpleNamespace(slot='10:35'))
        at = moment(stamp(D1,'10:35'))
        analysis = {'sectors': 'x' * 64}
        size = len(encode(analysis).encode('utf-8'))
        with patch('modules.strategy_hermes.stage2.native_rounds.MAX_NATIVE_ANALYSIS_BYTES', size * 10 // 9 + 1):
            self.assertIsNone(_alert_analysis_size(ledger, job, analysis, at))
        self.assertEqual(ledger.rows, [])
        with patch('modules.strategy_hermes.stage2.native_rounds.MAX_NATIVE_ANALYSIS_BYTES', size * 10 // 9):
            self.assertEqual(_alert_analysis_size(ledger, job, analysis, at), size)
        (ns, report_id, key, raw), = ledger.rows
        self.assertEqual((ns, report_id, key), ('fixture', 'input-size:' + job['run_id'],
                                                'task-status:research-input:' + job['run_id']))
        payload = json.loads(raw)
        self.assertEqual((payload['template_kind'], payload['kind']), ('status', 'task_status'))
        self.assertEqual(payload['sections']['status'], '🟡 研判输入接近上限')
        self.assertIn(f'{size:,} 字节', payload['sections']['result'])
        from modules.strategy_hermes.qq_templates import render_message
        self.assertIn('研判输入接近上限', render_message('status', payload['sections'])['text'])


@unittest.skipUnless(os.environ.get('STAGE2_TEST_ENV_FILE'), 'requires isolated PostgreSQL/Redis')
class NativeRoundIntegration(unittest.TestCase):
    def setUp(self):
        fixtures.StageTwo.setUp(self)
        root = os.environ.get('STAGE1_TEST_ROOT')
        if root:
            Path(root).mkdir(parents=True,exist_ok=True)
        self.work = TemporaryDirectory(dir=root)
        self.addCleanup(self.work.cleanup)
        self.calendar = Path(self.work.name,'calendar.json')
        self.calendar.write_text(encode(dict(schema_version='hotspot_trade_calendar_v1',
            source='quant.trade_calendar',exchange='SSE',range_start=DAYS[0],range_end=DAYS[-1],
            days={day:True for day in DAYS})),encoding='utf-8')
        self.mapping = Path(self.work.name,'mapping.json')
        self.mapping.write_text(encode(self.map),encoding='utf-8')
        self.queue = NativeRounds(self.store,self.calendar)
        self.now = moment(stamp(D1,'09:35'))
        self.args = SimpleNamespace(mapping=self.mapping,snapshot_key=self.key,snapshot_file=None,
                                    tickflow_config=None,kaipanla_captures=None,qq=True)
        self.peer = SimpleNamespace(call=lambda *args,**kwargs: self.fail('no model/MX expected in frozen first round'))
        market = dict(schema_version='hotspot_market_snapshot_v1',snapshot_id='native-frozen-market',
                      revision_seq=1,trade_date=D1,observed_at=stamp(D1,'09:35'),source='frozen:feed',
                      mode='PARTIAL_REALTIME',quality={},
                      quotes={ETF:dict(observed_at=stamp(D1,'09:35'),price_cny='10',revision_seq=1)},
                      sectors=[dict(sector_id=A,sector_name='fixture',observed_at=stamp(D1,'09:35'),
                                    return_ratio='.03',source_batch='native-frozen-board')])
        self.cache.set(self.key,encode(market),ex=600)

    def clean(self):
        with self.store._connect() as conn:
            conn.execute('DELETE FROM native_round_jobs WHERE ns=%s',(self.ns,))
        fixtures.StageTwo.clean(self)

    def prepare(self):
        result = self.queue.prepare('09:35',self.now)
        self.assertEqual(result['state'],'QUEUED')
        with patch('modules.strategy_hermes.stage2.etf_statistics.overlay_mapping',side_effect=lambda l,m,d,n:m):
            result = native_tick(self.queue,self.cache,self.args,self.peer,now=self.now)
        self.assertEqual(result['state'],'READY',result)
        return result

    def decisions(self,ready):
        return [dict(sector_id=row['sector_id'],phase='NEW' if row['current'] else 'NOT_COVERED',
                     fact_refs=['sector_return'] if 'sector_return' in row.get('fact_catalog', {}) else [],
                     etf_choices=[],
                     evidence_refs=[item['ref'] for item in row['current']]) for row in ready['analysis']['sectors']]

    def test_offline_archive_replays_current_choices_and_publishes(self):
        import gzip
        import subprocess
        import sys

        ready = self.prepare()
        run_id = ready["run_id"]
        with self.store._connect() as conn:
            context, = conn.execute("SELECT context FROM native_round_jobs WHERE ns=%s AND run_id=%s",
                                    (self.ns, run_id)).fetchone()
        archive = Path(self.work.name, "rounds.jsonl.gz")
        with gzip.open(archive, "wt", encoding="utf-8") as stream:
            stream.write(encode(dict(day=D1, slot="09:35", run_id=run_id, source_report_id="fixture",
                                     published_at=(self.now + timedelta(seconds=5)).isoformat(),
                                     context=context, decisions=self.decisions(ready))) + "\n")
        run = subprocess.run([sys.executable, "-B", "-m", "tools.replay_etf_v32", "--audit", "--archive",
                              str(archive), "--test-env", os.environ["STAGE2_TEST_ENV_FILE"]],
                             text=True, capture_output=True, timeout=45)
        self.assertEqual(run.returncode, 0, run.stderr)
        report = json.loads(run.stdout)
        self.assertEqual(report["replayed_rounds"], 1)
        row, = report["rounds"]
        self.assertEqual((row["method"], row["outbox"]), ("etf-direction-first-v3", ["octop", "redis"]))

    def test_native_prepare_submit_publish_is_idempotent_and_no_provider_receipt_is_invented(self):
        ready = self.prepare()
        run_id = ready['run_id']
        decisions = self.decisions(ready)
        self.assertEqual(self.queue.prepare('09:35',self.now)['run_id'],run_id)
        self.assertEqual(self.queue.submit(run_id,decisions)['state'],'SUBMITTED')
        self.assertEqual(self.queue.submit(run_id,decisions)['state'],'SUBMITTED')
        result = native_tick(self.queue,self.cache,self.args,self.peer,now=self.now+timedelta(seconds=5))
        self.assertEqual(result['state'],'PUBLISHED',result)
        self.assertEqual(result['qq']['state'],'PENDING')
        for part in ('🔥 值得关注','🟢 候选：','💼 正在交易','当前空仓','🤖 节点：','⚠️ 风险预警'):
            self.assertIn(part,result['feedback'])
        for part in ('📈 个股：','穿透统计','IOPV'):
            self.assertNotIn(part,result['feedback'])
        self.assertLessEqual(len(result['feedback']),1500)
        self.assertEqual(self.queue.submit(run_id,decisions)['report_id'],result['report_id'])
        report = self.store.report(result['report_id'])
        receipt = report['input_meta']['octop']['receipt']
        self.assertEqual(receipt['source'],'octop-native-cron')
        self.assertEqual(receipt['native_run_id'],run_id)
        self.assertEqual(receipt['usage_source'],'octop:usage_log')
        self.assertFalse({'http_status','requests','usage','finish_reason'} & receipt.keys())
        with self.store._connect() as conn:
            count = conn.execute("SELECT count(*) FROM events WHERE ns=%s AND kind='report'",(self.ns,)).fetchone()[0]
            outbox = conn.execute('SELECT target FROM outbox WHERE ns=%s ORDER BY target',(self.ns,)).fetchall()
        self.assertEqual(count,1)
        self.assertEqual(outbox,[('octop',),('redis',)])
        self.assertEqual(native_tick(self.queue,self.cache,self.args,self.peer,now=self.now)['state'],'IDLE')

    def test_ready_input_near_the_limit_queues_one_alert_and_leaves_the_input_alone(self):
        with patch('modules.strategy_hermes.stage2.native_rounds.ANALYSIS_ALERT_TENTHS', 0), \
             patch.dict(os.environ, ETF_REPRESENTATIVENESS_MODE='V3_ENFORCE'):
            ready = self.prepare()
        run_id = ready['run_id']
        with self.store._connect() as conn:
            rows = conn.execute('SELECT report_id,event_key,target,state,payload FROM outbox WHERE ns=%s',(self.ns,)).fetchall()
            stored = conn.execute("SELECT context->'analysis' FROM native_round_jobs WHERE ns=%s AND run_id=%s",
                                  (self.ns,run_id)).fetchone()[0]
        (report_id,key,target,state,payload), = rows
        self.assertEqual((report_id,key,target,state),
                         ('input-size:'+run_id,'task-status:research-input:'+run_id,'octop','PENDING'))
        self.assertEqual(json.loads(payload)['template_kind'],'status')
        self.assertEqual(encode(ready['analysis']),encode(json.loads(stored)))
        self.assertEqual(set(ready),{'run_id','state','trade_date','slot','expires_at','error','analysis','instructions'})
        # enqueue_status skips a run that already has a result row under its own id.
        with self.store._connect() as conn:
            taken = conn.execute("SELECT count(*) FROM outbox WHERE ns=%s AND report_id=%s AND target='octop'",
                                 (self.ns,run_id)).fetchone()[0]
        self.assertEqual(taken,0)

    def test_disabled_qq_queues_no_alert(self):
        self.args.qq = False
        self._prepare_without_alert('V3_ENFORCE')

    def test_retired_mode_fails_preparation_without_publishing(self):
        with patch.dict(os.environ, ETF_REPRESENTATIVENESS_MODE="V2"):
            job = self.queue.prepare("09:35", self.now)
            result = native_tick(self.queue, self.cache, self.args, self.peer, now=self.now)
        self.assertEqual((job["state"], result["state"]), ("QUEUED", "FAILED"))

    def _prepare_without_alert(self, mode):
        with patch('modules.strategy_hermes.stage2.native_rounds.ANALYSIS_ALERT_TENTHS', 0), \
             patch.dict(os.environ, ETF_REPRESENTATIVENESS_MODE=mode):
            self.prepare()
        with self.store._connect() as conn:
            self.assertEqual(conn.execute('SELECT count(*) FROM outbox WHERE ns=%s',(self.ns,)).fetchone()[0],0)

    def test_native_feedback_keeps_legacy_queued_report_support(self):
        from modules.strategy_hermes.stage2.notifications import brief_sections
        ready=self.prepare()
        self.queue.submit(ready['run_id'],self.decisions(ready))
        published=native_tick(self.queue,self.cache,self.args,self.peer,now=self.now+timedelta(seconds=5))
        saved=self.store.report(published['report_id'])
        sections=brief_sections('09:35',saved,[])
        with self.store._connect() as conn:
            conn.execute("UPDATE outbox SET payload=%s WHERE ns=%s AND target='octop'",
                         (encode(dict(format='octop-markdown-v1',sections=sections)),self.ns))
        result=self.queue.status(ready['run_id'])
        self.assertEqual(result['state'],'PUBLISHED')
        for part in ('ETF候选','ETF穿透','个股观察','模拟节点'):
            self.assertIn(part,result['feedback'])
        self.assertEqual(result['qq']['state'],'PENDING')

    def test_submission_validation_preserves_ready_inputs_for_correction(self):
        ready = self.prepare()
        with self.assertRaisesRegex(ValueError,'every input sector'):
            self.queue.submit(ready['run_id'],[])
        self.assertEqual(self.queue.status(ready['run_id'])['state'],'READY')
        decisions = self.decisions(ready)
        self.queue.submit(ready['run_id'],decisions)
        with self.assertRaisesRegex(ValueError,'different content'):
            self.queue.submit(ready['run_id'],[{**decisions[0],'phase':'UNKNOWN'}])

    def test_calendar_window_pause_and_concurrent_duplicate_protection(self):
        outside = self.queue.prepare('09:35',self.now+timedelta(minutes=8))
        self.assertEqual(outside['reason'],'OUTSIDE_ROUND_WINDOW')
        closed = self.queue.prepare('09:35',moment('2026-10-17T09:35:00+08:00'))
        self.assertEqual(closed['reason'],'NON_TRADING_DAY')
        paused = NativeRounds(self.store,self.calendar,paused=lambda:True)
        self.assertEqual(paused.prepare('09:35',self.now)['state'],'PAUSED')
        with ThreadPoolExecutor(max_workers=4) as pool:
            ids = list(pool.map(lambda _:self.queue.prepare('09:35',self.now)['run_id'],range(4)))
        self.assertEqual(len(set(ids)),1)
        with self.assertRaises(ValueError):
            self.queue.status('not-a-uuid')

    def test_ready_deadline_fails_without_new_collection_or_model_calls(self):
        ready = self.prepare()
        with self.store._connect() as conn:
            conn.execute("UPDATE native_round_jobs SET expires_at=clock_timestamp()-interval '1 second' WHERE ns=%s",(self.ns,))
        self.assertEqual(self.queue.status(ready['run_id'])['error'],'NATIVE_ROUND_DEADLINE')
        self.assertEqual(self.queue.status(ready['run_id'])['stage'],'ANALYZE')
        self.assertEqual(native_tick(self.queue,self.cache,self.args,self.peer,now=self.now)['state'],'IDLE')
        with self.store._connect() as conn:
            state,error = conn.execute('SELECT state,error_code FROM round_tasks WHERE ns=%s',(self.ns,)).fetchone()
        self.assertEqual((state,error),('FAILED','NATIVE_ROUND_DEADLINE'))

    def test_frozen_inputs_survive_restart_and_changed_live_snapshot(self):
        ready = self.prepare()
        decisions = self.decisions(ready)
        self.queue.submit(ready['run_id'],decisions)
        self.cache.set(self.key,'{}',ex=60)
        restarted = NativeRounds(self.store,self.calendar)
        result = native_tick(restarted,self.cache,self.args,self.peer,now=self.now+timedelta(seconds=5))
        self.assertEqual(result['state'],'PUBLISHED',result)
        report = self.store.report(result['report_id'])
        self.assertEqual(report['input_meta']['octop']['market_snapshot_id'],'native-frozen-market')

    def test_ready_instructions_use_snapshot_or_legacy_version(self):
        with patch.dict(os.environ, ETF_REPRESENTATIVENESS_MODE="V3_ENFORCE"):
            ready = self.prepare()
        self.assertIn("version: scoped-facts-v2", ready["instructions"])
        run_id = ready["run_id"]
        restarted = NativeRounds(self.store, self.calendar)
        with patch.dict("modules.strategy_hermes.stage2.native_rounds._PROMPT_INSTRUCTIONS",
                        {"etf-representativeness-v1": "changed after prepare"}):
            self.assertEqual(restarted.status(run_id)["instructions"], ready["instructions"])
        with self.store._connect() as conn:
            conn.execute("UPDATE native_round_jobs SET context=context-'instructions' WHERE ns=%s AND run_id=%s",
                         (self.ns, run_id))
        with patch("modules.strategy_hermes.stage2.native_rounds.INSTRUCTIONS", "new global prompt", create=True), \
             patch.dict(os.environ, ETF_REPRESENTATIVENESS_MODE="V2"):
            self.assertEqual(restarted.status(run_id)["instructions"], ready["instructions"])

    def test_recovery_after_publication_commit_does_not_publish_twice(self):
        ready = self.prepare()
        self.queue.submit(ready['run_id'],self.decisions(ready))
        result = native_tick(self.queue,self.cache,self.args,self.peer,now=self.now+timedelta(seconds=5))
        with self.store._connect() as conn:
            conn.execute("UPDATE native_round_jobs SET state='PUBLISHING',expires_at=clock_timestamp()-interval '1 second' WHERE ns=%s",(self.ns,))
        self.assertEqual(self.queue.status(ready['run_id'])['state'],'PUBLISHED')
        native_tick(self.queue,self.cache,self.args,self.peer,now=self.now)
        with self.store._connect() as conn:
            state,rid = conn.execute('SELECT state,report_id FROM native_round_jobs WHERE ns=%s',(self.ns,)).fetchone()
            count = conn.execute("SELECT count(*) FROM events WHERE ns=%s AND kind='report'",(self.ns,)).fetchone()[0]
        self.assertEqual((state,rid,count),('PUBLISHED',result['report_id'],1))


if __name__ == '__main__':
    unittest.main()
