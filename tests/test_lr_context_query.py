"""Real PostgreSQL equivalence for the bounded historical membership query."""
import ast
from contextlib import contextmanager
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
import inspect
import json
import os
from unittest import TestCase, skipUnless
from unittest.mock import patch
from uuid import uuid4

import psycopg

from modules.strategy_hermes.stage2 import left_right_eod as eod
from modules.strategy_hermes.stage2.postgres import PostgresLedger
from modules.strategy_hermes.stage2.settings import Settings


ORIGINAL = """SELECT scope,jsonb_build_object(
    'trade_days',body->'trade_days','reported_total',body->'reported_total',
    'codes',(SELECT jsonb_agg(r->0) FROM jsonb_array_elements(body->'rows') r),
    'matches',(SELECT jsonb_agg(jsonb_build_array(r->>0,r->>1))
        FROM jsonb_array_elements(body->'rows') r WHERE r->>0=ANY(%s))),
    collected_at,batch_id
    FROM supplier_market_batches WHERE provider='kaipanla' AND endpoint='046'
    AND collected_at<=%s AND scope->>'Date'<=%s
    ORDER BY scope->>'Date' DESC,collected_at DESC,batch_id DESC LIMIT 3000"""


def candidate_queries():
    return eod._MEMBERSHIP_METADATA_QUERY, eod._MEMBERSHIP_BATCH_QUERY


ENV = os.environ.get('STAGE2_TEST_ENV_FILE')
DAY = date(2001, 6, 8)
AS_OF = datetime(2001, 6, 9, tzinfo=timezone.utc)


@skipUnless(ENV, 'requires isolated PostgreSQL STAGE2_TEST_ENV_FILE')
class MembershipQueryTests(TestCase):
    def setUp(self):
        settings = Settings.read(ENV)
        self.assertEqual(settings.env, 'test')
        store = PostgresLedger(replace(settings, namespace=settings.redis_prefix + 'lr-context:' + uuid4().hex), 'FROZEN')
        self.connection = store._connect()
        self.conn = self.connection.__enter__()
        self.addCleanup(self.connection.__exit__, None, None, None)
        # Temporary tables shadow shared tables only on this test connection.
        self.conn.execute('''CREATE TEMP TABLE supplier_market_batches (
            scope jsonb,body jsonb,collected_at timestamptz,batch_id text PRIMARY KEY,
            provider text,endpoint text,source_clock timestamptz)''')
        self.conn.execute('CREATE TEMP TABLE supplier_batches (batch_id text,collected_at timestamptz)')
        self.conn.execute('''CREATE TEMP TABLE supplier_trade_calendar
            (cal_date date,is_open boolean,batch_id text,exchange text)''')
        self.conn.execute('''CREATE TEMP TABLE supplier_reference_rows
            (entity_key text,body jsonb,batch_id text,observed_at timestamptz,business_date date,dataset text)''')
        self.conn.execute('''CREATE TEMP TABLE supplier_daily_bars
            (code text,trade_date date,close numeric,batch_id text)''')
        self.conn.execute('''CREATE TEMP TABLE supplier_lr_features
            (api text,code text,trade_date date,body jsonb,batch_id text)''')
        self.metadata_query, self.query = candidate_queries()

    def save(self, identifier, rows=None, *, body=None, day=DAY, observed=AS_OF,
             plate='123456', offset=0, total=None, provider='kaipanla', endpoint='046'):
        if body is None:
            body = dict(trade_days=[str(day)], reported_total=len(rows or []) if total is None else total, rows=rows or [])
        scope = dict(Date=str(day), PlateID=plate, Index=str(offset))
        self.conn.execute('''INSERT INTO supplier_market_batches
            VALUES(%s::jsonb,%s::jsonb,%s,%s,%s,%s,NULL)''',
            (json.dumps(scope), json.dumps(body), observed, identifier, provider, endpoint))

    def response(self, query, codes):
        # Savepoints preserve the fixture after an expected malformed-input error.
        try:
            with self.conn.transaction():
                if query is ORIGINAL:
                    result = self.conn.execute(query, (codes, AS_OF, str(DAY))).fetchall()
                else:
                    meta = self.conn.execute(self.metadata_query, (AS_OF, str(DAY))).fetchall()
                    batch_ids = [row[0] for row in meta]
                    result = self.conn.execute(query, (codes, batch_ids)).fetchall() if batch_ids else []
                return 'OK', [(json.loads(scope), json.loads(body), at, batch) for scope, body, at, batch in result]
        except psycopg.Error as exc:
            return 'ERROR', exc.sqlstate

    def equal(self, codes):
        old, new = self.response(ORIGINAL, codes), self.response(self.query, codes)
        self.assertEqual(new, old)
        return new

    def test_repeated_requested_codes_preserve_duplicate_source_rows_and_order(self):
        rows = [['000002', '乙'], ['000001', '甲'], ['000002', '重复乙'],
                [None, '空'], [1, {'mixed': True}], ['000001', None], ['absent', False]]
        self.save('ordered', rows)
        status, result = self.equal(['000002', '000001', '000002', None, '1'])
        self.assertEqual(status, 'OK')
        body = result[0][1]
        self.assertEqual(body['codes'], [row[0] for row in rows])
        self.assertEqual([row[0] for row in body['matches']], ['000002', '000001', '000002', '1', '000001'])
        self.assertEqual(body['matches'][2], ['000002', '重复乙'])

    def test_empty_null_and_unmatched_request_arrays_keep_all_codes(self):
        self.save('members', [['000001', '甲'], ['000002', '乙']])
        for codes in ([], None, [None], ['absent'], ['absent', None]):
            with self.subTest(codes=codes):
                status, result = self.equal(codes)
                self.assertEqual(status, 'OK')
                self.assertEqual(result[0][1]['codes'], ['000001', '000002'])
                self.assertIsNone(result[0][1]['matches'])

    def test_json_types_missing_fields_and_nonobject_bodies_keep_old_semantics(self):
        bodies = [{}, {'rows': []}, {'trade_days': {'x': 1}, 'reported_total': '2', 'rows': [['000001', {'a': 2}]]},
                  [], [1, 2], ['rows'], [{'rows': [['000001', 'must not unwrap']]}], 'text', 1, True, None,
                  {'rows': [None, True, 7, 'scalar', {}, [], ['000001'], ['000001', ['nested']]]}]
        for index, body in enumerate(bodies):
            with self.subTest(body=body):
                self.conn.execute('TRUNCATE supplier_market_batches')
                self.conn.execute('INSERT INTO supplier_market_batches VALUES(%s::jsonb,%s::jsonb,%s,%s,%s,%s,NULL)',
                    (json.dumps(dict(Date=str(DAY))), json.dumps(body), AS_OF, str(index), 'kaipanla', '046'))
                self.assertEqual(self.equal(['000001', '7', 'scalar'])[0], 'OK')

    def test_nonarray_rows_keep_error_sqlstate(self):
        for rows in (None, {}, 'text', 2, False):
            with self.subTest(rows=rows):
                self.conn.execute('TRUNCATE supplier_market_batches')
                self.save('malformed', body={'rows': rows})
                self.assertEqual(self.equal(['000001']), ('ERROR', '22023'))

    def test_cutoff_date_provider_and_tie_order_are_unchanged(self):
        self.save('a', [['000001', 'old']], observed=AS_OF-timedelta(seconds=1))
        self.save('b', [['000001', 'b']])
        self.save('c', [['000001', 'c']])
        self.save('future-publication', [['000001', 'hidden']], observed=AS_OF+timedelta(microseconds=1))
        self.save('future-day', [['000001', 'hidden']], day=DAY+timedelta(days=1))
        self.save('wrong-provider', [['000001', 'hidden']], provider='other')
        self.save('wrong-endpoint', [['000001', 'hidden']], endpoint='042')
        self.save('previous', [['000001', 'previous']], day=DAY-timedelta(days=1))
        self.assertEqual([row[3] for row in self.equal(['000001'])[1]], ['c', 'b', 'a', 'previous'])

    def test_page_limit_precedes_expansion_and_keeps_exact_3000_batches(self):
        self.save('00000', body={'rows': None})  # The 3001st page must never be expanded.
        with self.conn.cursor() as cursor:
            cursor.executemany('INSERT INTO supplier_market_batches VALUES(%s::jsonb,%s::jsonb,%s,%s,%s,%s,NULL)',
                [(json.dumps(dict(Date=str(DAY))), json.dumps(dict(rows=[['000001', str(index)]])),
                  AS_OF, f'{index:05}', 'kaipanla', '046') for index in range(1, 3001)])
        status, result = self.equal(['000001', '000001'])
        self.assertEqual(status, 'OK')
        self.assertEqual(len(result), 3000)
        self.assertEqual((result[0][3], result[-1][3]), ('03000', '00001'))

    def test_complete_context_preserves_latest_complete_pages_and_ambiguous_codes(self):
        self.conn.execute('INSERT INTO supplier_batches VALUES(%s,%s)', ('calendar', AS_OF))
        with self.conn.cursor() as cursor:
            cursor.executemany('INSERT INTO supplier_trade_calendar VALUES(%s,TRUE,%s,%s)',
                [(DAY-timedelta(days=delta), 'calendar', 'SSE') for delta in range(8)])
        prior = DAY-timedelta(days=1)
        self.save('part-zero', [['000001', '甲'], ['000002', '乙']], day=prior, total=3)
        self.save('part-two', [['000003', '丙']], day=prior, offset=2, total=3)
        self.save('latest-incomplete', [['000001', '不完整新名']], total=3)
        self.save('duplicate-page', [['000001', '重名'], ['000001', '重复']], plate='654321', total=2)
        for delta in range(5):
            when = DAY-timedelta(days=delta)
            scope = dict(Date=str(when), RStart='0925', REnd='1500')
            body = dict(trade_days=[str(when)], rows=[['123456', '板块', '80', '2']])
            self.conn.execute('INSERT INTO supplier_market_batches VALUES(%s::jsonb,%s::jsonb,%s,%s,%s,%s,NULL)',
                (json.dumps(scope), json.dumps(body), AS_OF, 'board-'+str(delta), 'kaipanla', '042'))
        codes = ['000001.SZ', '000002.SZ', '000003.SZ', '000003.SH']
        real = self.conn
        class LegacyLedger:
            @contextmanager
            def _connect(self): yield self
            def execute(self, statement, args=()):
                return real.execute(statement, args)
        class NewLedger:
            @contextmanager
            def _connect(self): yield real
        with patch.object(eod, '_load_membership_rows',
                          side_effect=lambda conn, raw_codes, day, prior_day, as_of, checkpoint=None:
                          conn.execute(ORIGINAL, (raw_codes, as_of, day.isoformat())).fetchall()):
            self._seed_tushare_shenwan(['000001.SZ', '000002.SZ'])
        old = eod._database_context(LegacyLedger(), DAY, codes, AS_OF)
        new = eod._database_context(NewLedger(), DAY, codes, AS_OF)
        self.assertEqual(new, old)
        self.assertEqual(new['names']['000001.SZ'], '甲')
        self.assertNotIn('000003.SZ', new['names'])
        self.assertEqual(new['links']['000001.SZ'][0]['membership_date'], str(prior))
        self.assertIn('000001.SZ', new['sector_values'])
        self.assertEqual(new['sector_values']['000001.SZ']['sector_id'], 'sw_l2:股份制银行Ⅱ')

    def _seed_calendar_and_boards(self, *, with_kaipanla=True):
        self.conn.execute('INSERT INTO supplier_batches VALUES(%s,%s)', ('calendar', AS_OF))
        with self.conn.cursor() as cursor:
            cursor.executemany('INSERT INTO supplier_trade_calendar VALUES(%s,TRUE,%s,%s)',
                [(DAY - timedelta(days=delta), 'calendar', 'SSE') for delta in range(10)])
        if with_kaipanla:
            for delta in range(6):
                when = DAY - timedelta(days=delta)
                scope = dict(Date=str(when), RStart='0925', REnd='1500')
                body = dict(trade_days=[str(when)], rows=[['123456', '板块', '80', '2']])
                self.conn.execute('INSERT INTO supplier_market_batches VALUES(%s::jsonb,%s::jsonb,%s,%s,%s,%s,NULL)',
                    (json.dumps(scope), json.dumps(body), AS_OF, 'board-' + str(delta), 'kaipanla', '042'))

    def _seed_tushare_shenwan(self, codes):
        base_day = DAY - timedelta(days=5)
        self.conn.execute('INSERT INTO supplier_batches VALUES(%s,%s) ON CONFLICT DO NOTHING', ('ts-bar', AS_OF))
        self.conn.execute('INSERT INTO supplier_market_batches VALUES(%s,%s,%s,%s,%s,%s,NULL) ON CONFLICT DO NOTHING',
            ('{}', '{}', AS_OF, 'ts-adj', 'tushare', 'adj_factor'))
        for code in codes:
            self.conn.execute('''INSERT INTO supplier_reference_rows VALUES(%s,%s,%s,%s,%s,%s)''',
                (code, json.dumps({'ts_code': code, 'l1_name': '银行', 'l2_name': '股份制银行Ⅱ', 'in_date': '2000-01-01', 'out_date': None}),
                 'ts-sw', AS_OF, DAY, 'index_member_all'))
            self.conn.execute('INSERT INTO supplier_daily_bars VALUES(%s,%s,10,%s)', (code, base_day, 'ts-bar'))
            self.conn.execute('INSERT INTO supplier_daily_bars VALUES(%s,%s,11,%s)', (code, DAY, 'ts-bar'))
            self.conn.execute('INSERT INTO supplier_lr_features VALUES(%s,%s,%s,%s,%s)',
                ('adj_factor', code, base_day, json.dumps({'adj_factor': '1.0'}), 'ts-adj'))
            self.conn.execute('INSERT INTO supplier_lr_features VALUES(%s,%s,%s,%s,%s)',
                ('adj_factor', code, DAY, json.dumps({'adj_factor': '1.0'}), 'ts-adj'))

    def _compare_with_original(self, codes, *, checkpoint=None):
        real = self.conn
        class Ledger:
            @contextmanager
            def _connect(self): yield real
        with patch.object(eod, '_load_membership_rows',
                          side_effect=lambda conn, raw_codes, day, as_of, checkpoint=None:
                          conn.execute(ORIGINAL, (raw_codes, as_of, day.isoformat())).fetchall()):
            old = eod._database_context(Ledger(), DAY, codes, AS_OF)
        new = eod._database_context(Ledger(), DAY, codes, AS_OF, checkpoint=checkpoint)
        self.assertEqual(new, old)
        return new

    def test_context_only_expands_latest_date_per_plate_when_complete(self):
        self._seed_calendar_and_boards()
        for delta in range(5):
            when = DAY - timedelta(days=delta)
            self.save(f'p-{delta}', [['000001', f'日{delta}']], day=when, total=1)
        expanded_batches = []
        real_execute = self.conn.execute
        class TrackingConn:
            def execute(self, statement, args=()):
                if statement == eod._MEMBERSHIP_BATCH_QUERY:
                    expanded_batches.extend(args[1])
                return real_execute(statement, args)
        class TrackingLedger:
            @contextmanager
            def _connect(self): yield TrackingConn()
        new = eod._database_context(TrackingLedger(), DAY, ['000001.SZ'], AS_OF)
        self.assertEqual(expanded_batches, ['p-0'])
        self._compare_with_original(['000001.SZ'])
        self.assertEqual(new['names']['000001.SZ'], '日0')

    def test_context_falls_back_to_older_dates_when_latest_date_is_incomplete(self):
        self._seed_calendar_and_boards()
        # Most recent date is incomplete; 2nd date is complete.
        self.save('d0-incomplete', [['000001', '残0']], day=DAY, total=2)
        self.save('d1-complete', [['000001', '完1']], day=DAY - timedelta(days=1), total=1)
        self.save('d2-older', [['000001', '旧2']], day=DAY - timedelta(days=2), total=1)
        expanded_batches = []
        real_execute = self.conn.execute
        class TrackingConn:
            def execute(self, statement, args=()):
                if statement == eod._MEMBERSHIP_BATCH_QUERY:
                    expanded_batches.extend(args[1])
                return real_execute(statement, args)
        class TrackingLedger:
            @contextmanager
            def _connect(self): yield TrackingConn()
        new = eod._database_context(TrackingLedger(), DAY, ['000001.SZ'], AS_OF)
        self.assertEqual(sorted(expanded_batches), ['d0-incomplete', 'd1-complete', 'd2-older'])
        self._compare_with_original(['000001.SZ'])
        self.assertEqual(new['names']['000001.SZ'], '完1')

    def test_context_chunks_batch_expansion_and_calls_checkpoint(self):
        self._seed_calendar_and_boards()
        for idx in range(5):
            self.save(f'plate-{idx}', [['000001', f'名{idx}']], plate=f'12345{idx}', total=1)
        batch_sizes = []
        real_execute = self.conn.execute
        class TrackingConn:
            def execute(self, statement, args=()):
                if statement == eod._MEMBERSHIP_BATCH_QUERY:
                    batch_sizes.append(len(args[1]))
                return real_execute(statement, args)
        class TrackingLedger:
            @contextmanager
            def _connect(self): yield TrackingConn()
        checkpoints = 0
        def tick():
            nonlocal checkpoints
            checkpoints += 1
        with patch.object(eod, 'MEMBERSHIP_BATCH_SIZE', 2):
            new = eod._database_context(TrackingLedger(), DAY, ['000001.SZ'], AS_OF, checkpoint=tick)
            self._compare_with_original(['000001.SZ'])
        self.assertEqual(batch_sizes, [2, 2, 1])
        self.assertGreaterEqual(checkpoints, 3)
        self.assertEqual(len(new['links']['000001.SZ']), 5)

    def test_scoring_succeeds_without_any_kaipanla_data(self):
        self._seed_calendar_and_boards(with_kaipanla=False)
        self._seed_tushare_shenwan(['000001.SZ'])
        real = self.conn
        class Ledger:
            @contextmanager
            def _connect(self): yield real
        ctx = eod._database_context(Ledger(), DAY, ['000001.SZ'], AS_OF)
        self.assertEqual(ctx['links'], {})
        self.assertEqual(ctx['sector_names'], {})
        self.assertEqual(ctx['sector_values']['000001.SZ']['sector_id'], 'sw_l2:股份制银行Ⅱ')
        self.assertEqual(ctx['sector_values']['000001.SZ']['value'], '0.100000000000')
