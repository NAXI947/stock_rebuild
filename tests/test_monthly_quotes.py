import sqlite3
import unittest
from datetime import datetime, timedelta

from tools import monthly_quotes as mq


CODE = '159253.SZ'
NS = 'test-review'


def at(clock):
    return datetime.fromisoformat('2026-11-27T' + clock + '+08:00')


def sale(order_id, filled, *, day='2026-11-24', reason='TARGET_PROFIT_REDUCE'):
    trigger = filled - timedelta(seconds=15)
    order = dict(id=order_id, at=trigger.isoformat(), data_at=trigger.isoformat(), reason=reason)
    fill = dict(etf=CODE, at=filled.isoformat(), data_at=(filled-timedelta(seconds=3)).isoformat(),
                price='1.01', quantity=300)
    return day, order, fill


class Rows(list):
    def fetchone(self):
        return self[0] if self else None

    def fetchall(self):
        return self


class Saved:
    def __init__(self, sales=()):
        self.sales = sales
        self.quotes = []
        self.snap = []
        self.trading = False

    def execute(self, sql, params):
        if sql == mq.SALES_SQL:
            return Rows(self.sales)
        if 'FROM v22_quotes' in sql:
            return Rows((key,row) for key,row in self.quotes if params[1]<key<params[2])
        if 'FROM snapshot_state' in sql:
            return Rows(self.snap)
        if 'FROM supplier_etf_quote_observations' in sql:
            return Rows()
        if 'SELECT EXISTS' in sql:
            return Rows([(self.trading,)])
        raise AssertionError('unexpected PG query')


class Source:
    def __init__(self):
        self.calls = []
        self.lag = 0
        self.fail = False

    def fetch(self, kind, codes, now):
        self.calls.append((kind,tuple(codes)))
        if self.fail:
            raise OSError('unavailable')
        source_at = now - timedelta(seconds=self.lag)
        if kind=='quotes' and now>at('15:00:00'):
            source_at = at('15:00:00')
        if kind == 'depth':
            return [dict(code=c,book_observed_at=source_at.isoformat(),bid1_cny='1.010',
                         received_at=now.isoformat()) for c in codes]
        return [dict(code=c,observed_at=source_at.isoformat(),price_cny='1.014',received_at=now.isoformat())
                for c in codes]


class MonthlyQuotesTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(':memory:')
        self.addCleanup(self.db.close)
        mq.init(self.db)
        self.feed = Source()
        self.pg = Saved([sale('sale-1',at('10:15:00'))])

    def collect(self, clock):
        return mq.collect(self.pg,self.db,NS,at(clock),self.feed)

    def test_empty_scope_no_network(self):
        self.pg.sales = []
        self.assertEqual(self.collect('14:58:00')['watch'],[])
        self.assertEqual(self.feed.calls,[])

    def test_partial_sales_restarts_and_market_timestamps(self):
        self.pg.sales.extend([sale('sale-1',at('10:17:11')),
                              sale('other-cycle',at('10:21:12'),day='2026-11-26')])
        self.pg.quotes = [('quotes:2026-11-27T10:15:01.888888+08:00',
                          dict(code=CODE,price_cny='1.01',observed_at=at('10:14:57').isoformat(),
                               volume_shares='1200',amount_cny='1230',volume_unit_verified=True,
                               amount_unit_verified=True,book_observed_at=at('10:14:59').isoformat(),
                               bid1_cny='1.01',received_at=at('10:15:01').isoformat()))]
        self.pg.snap = [(CODE,dict(price_cny='1.02',observed_at=at('10:25:05').isoformat(),
                                  volume_shares='500',amount_cny='510'),at('10:25:08'))]
        self.collect('10:25:09')
        self.collect('10:25:09')
        self.assertEqual(len(self.feed.calls),1)
        self.assertEqual(self.db.execute('select count(*),count(distinct cycle_id) from mq_exits').fetchone(),(3,2))
        self.assertEqual(self.db.execute('select amount_cny, volume_shares from mq_quotes order by observed_at').fetchall(),
                         [('1230','1200'),(None,None)])
        self.assertEqual(self.db.execute('select count(*) from mq_books').fetchone()[0],2)

    def test_existing_fresh_book_and_active_trading_yield_priority(self):
        self.pg.snap=[(CODE,dict(observed_at=mq.stamp(at('10:22:00')),price_cny='1.02',
                                 book_observed_at=mq.stamp(at('10:22:00')),bid1_cny='1.01'),at('10:22:01'))]
        self.collect('10:22:03')
        self.pg.trading=True
        result=self.collect('10:22:12')
        self.assertEqual(result['requests']['depth'],'TRADING_PRIORITY')
        self.assertEqual(self.feed.calls,[])

    def test_lunch_and_auction_and_final_close(self):
        self.collect('12:00:00')
        self.assertEqual(self.feed.calls,[])
        self.pg.snap=[(CODE,dict(observed_at=mq.stamp(at('14:56:54')),price_cny='1.02'),at('14:56:54'))]
        self.collect('14:56:55')
        self.collect('14:57:00')
        self.assertEqual([c[0] for c in self.feed.calls],['depth','depth','quotes'])
        self.collect('15:02:00')
        self.collect('15:04:00')
        self.assertEqual([c[0] for c in self.feed.calls],['depth','depth','quotes','quotes'])
        final=self.db.execute('select observed_at,received_at from mq_quotes order by observed_at desc limit 1').fetchone()
        self.assertEqual(final,(mq.stamp(at('15:00:00')),mq.stamp(at('15:02:00'))))

    def test_stale_book_and_api_budget(self):
        self.pg.snap=[(CODE,dict(observed_at=mq.stamp(at('10:19:59')),price_cny='1.02'),at('10:19:59'))]
        self.feed.lag=90
        self.assertEqual(self.collect('10:20:00')['requests']['depth'],'MISSING_OR_STALE')
        self.assertEqual(self.collect('10:20:02')['requests']['depth'],'PACING')
        self.feed.fail=True
        self.assertEqual(self.collect('10:20:05')['requests']['depth'],'SOURCE_ERROR')
        self.assertEqual(self.collect('10:20:10')['requests']['depth'],'PACING')
        self.assertEqual(len(self.feed.calls),2)
        self.assertEqual(self.db.execute('select observed_at from mq_books').fetchone()[0],mq.stamp(at('10:18:30')))

    def test_long_pending_order_yields_then_resumes_at_reduced_rate(self):
        self.pg.trading=True
        for clock in ('10:20:00','10:20:05','10:20:10'):
            self.assertEqual(self.collect(clock)['requests']['depth'],'TRADING_PRIORITY')
        self.assertEqual(self.feed.calls,[])
        for clock in ('10:20:15','10:20:20','10:20:25','10:20:30'):
            self.collect(clock)
        self.assertEqual(self.feed.calls,[('depth',(CODE,)),('quotes',(CODE,))]*2)
        self.pg.trading=False
        self.pg.snap=[(CODE,dict(observed_at=mq.stamp(at('10:20:34')),price_cny='1.03'),at('10:20:34'))]
        for clock in ('10:20:35','10:20:40','10:20:45'):
            self.collect(clock)
        self.assertEqual(self.feed.calls[-3:],[('depth',(CODE,))]*3)

    def test_outage_fills_only_missing_symbol_and_honors_shared_429(self):
        other='512480.SH'
        opened,order,fill=sale('other',at('10:15:00'))
        self.pg.sales.append((opened,order,dict(fill,etf=other)))
        self.pg.snap=[(other,dict(observed_at=mq.stamp(at('10:20:00')),price_cny='1',
                                  book_observed_at=mq.stamp(at('10:20:00')),bid1_cny='1'),at('10:20:00'))]
        self.collect('10:20:01')
        self.assertEqual(self.feed.calls,[('depth',(CODE,)),('quotes',(CODE,))])
        calls=[]
        def limited(kind,codes,now):
            calls.append(kind)
            error=RuntimeError('quota')
            error.details={'http_status':429,'retry_after_seconds':40}
            raise error
        self.feed.fetch=limited
        self.collect('10:21:00')
        self.collect('10:21:30')
        self.assertEqual(calls,['depth'])
        self.collect('10:21:40')
        self.assertEqual(calls,['depth','depth'])


if __name__=='__main__':
    unittest.main()
