import sqlite3
import unittest
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from tools import monthly_daily as md


class Rows(list):
    def fetchone(self):
        return self[0] if self else None

    def fetchall(self):
        return self


class Sources:
    def __init__(self, sessions, account, prior_budget=0):
        self.sessions = sessions
        self.account = account
        self.prior_budget = prior_budget
        self.refs = []
        self.batches = []

    def execute(self, query, args):
        if "v22_accounts" in query:
            return Rows([(self.account,)])
        if "supplier_trade_calendar" in query:
            return Rows(("SZSE", day, opened) for day, opened in self.sessions)
        if "FROM supplier_market_batches" in query:
            return Rows(self.batches)
        if "supplier_etf_quote_observations" in query:
            return Rows(self.refs)
        if "collection_requests" in query:
            return Rows([(self.prior_budget,)])
        raise AssertionError(query)


class MonthlyDaily(unittest.TestCase):
    code = "159530.SZ"
    day = date(2026, 11, 27)
    moment = datetime.combine(day, time(10), md.CN)
    close = datetime.combine(day, time(17), md.CN)

    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        md.init(self.db)
        all_dates = [self.day - timedelta(days=i) for i in range(55, -1, -1)]
        self.sessions = [(d, d.weekday() < 5 and d != date(2026, 11, 5)) for d in all_dates]
        self.prior = [d for d, opened in self.sessions if d < self.day and opened][-20:]
        self.pg = Sources(self.sessions, dict(fills=[dict(etf=self.code, at=self.moment.isoformat())]))
        self.calls = []

    def tearDown(self):
        self.db.close()

    def source(self, etf, first, last):
        self.calls.append((etf, first, last))
        return [dict(ts_code=etf, trade_date=d.strftime("%Y%m%d"), close="5.05", open="5",
                     high="5.3", low="4.9", amount="1.875") for d, opened in self.sessions
                if opened and first <= d <= last]

    def test_idempotent_backfill_credits_full_daily_fields_and_skips_holiday(self):
        r = md.collect(self.pg, self.db, "live", self.close, self.source)
        self.assertEqual((r["failed"], r["missing"], r["requested"]), (0, 0, 1))
        bar = md.daily_bar(self.db, self.code, self.day.isoformat())
        self.assertEqual((bar["amount"], bar["high"]), ("1875.000", "5.3"))
        m = md.metrics(self.db, self.code, self.moment, "5.85", period=20)
        self.assertEqual((m["status"], Decimal(m["ma"]), Decimal(m["previous_ma"])),
                         ("READY", Decimal("5.09"), Decimal("5.05")))
        self.assertTrue(m["above"] and m["slope_up"])
        self.assertEqual(md.collect(self.pg, self.db, "live", self.close, self.source)["requested"], 0)
        self.assertEqual(len(self.calls), 1)

    def test_exact_sessions_missing_in_calendar_or_missing_bar_remain_unknown(self):
        md.collect(self.pg, self.db, "live", self.close, self.source)
        lost = self.prior[-2].isoformat()
        self.db.execute("DELETE FROM md_bars WHERE day=?", (lost,))
        m = md.metrics(self.db, self.code, self.moment, "5.85", period=5)
        self.assertEqual((m["status"], m["missing_days"], m["above"]), ("MISSING", [lost], None))
        self.db.execute("DELETE FROM md_calendar WHERE day=?", (lost,))
        self.assertIn(lost, md.metrics(self.db, self.code, self.moment, 5, period=5)["missing_days"])

    def test_previous_close_uses_adjacent_session_and_keeps_amount_and_high_missing(self):
        evidence = datetime.combine(self.day, time(9, 36), md.CN)
        self.pg.refs = [(self.code, self.day, Decimal("5"), Decimal("5"), evidence)]
        r = md.collect(self.pg, self.db, "live", self.moment, self.source)
        self.assertEqual((r["requested"], self.calls), (0, []))
        prior = self.prior[-1]
        q = md.daily_bar(self.db, self.code, prior)
        self.assertEqual((q["close"], q["high"], q["amount"], q["source"]),
                         ("5", None, None, "NEXT_SESSION_PRE_CLOSE"))
        self.pg.refs = [(self.code, self.day, Decimal("5"), Decimal("5.01"), evidence)]
        md.collect(self.pg, self.db, "live", self.moment)
        self.assertIsNone(md.daily_bar(self.db, self.code, prior))

    def test_late_official_close_and_day_bar_do_not_leak_into_event_price(self):
        md.collect(self.pg, self.db, "live", self.moment)
        stamp = self.close + timedelta(days=1)
        for d in self.prior[-5:]:
            row = dict(close="1.0")
            md._put(self.db, self.code, d, "TUSHARE_FUND_DAILY", "late", stamp, row)
        md._put(self.db, self.code, self.prior[-1], "NEXT_SESSION_PRE_CLOSE", "previous",
                self.moment, {"close": "2.0"})
        md._put(self.db, self.code, self.day, "TUSHARE_FUND_DAILY", "later", stamp, {"close": "3.0"})
        m = md.metrics(self.db, self.code, self.moment, "1.5", period=5)
        self.assertEqual((m["status"], Decimal(m["ma"]), Decimal(m["slope"]), m["reconstructed"]),
                         ("READY", Decimal("1.1"), Decimal("0.1"), True))

    def test_spent_shared_budget_and_failed_request_are_not_retried_same_day(self):
        self.pg.prior_budget = 24
        r = md.collect(self.pg, self.db, "live", self.close, self.source)
        self.assertEqual(r["requested"], 0)
        self.assertGreater(r["missing"], 0)
        self.pg.prior_budget = 23

        def fail(*_):
            raise TimeoutError("provider unavailable")

        self.assertEqual(md.collect(self.pg, self.db, "live", self.close, fail)["failed"], 1)
        self.assertEqual(md.collect(self.pg, self.db, "live", self.close, self.source)["requested"], 0)

    def test_confirmed_sector_leader_only_collects_prior_five_sessions_after_traded_etf(self):
        self.pg.prior_budget = 23
        leader = "159253.SZ"
        md.request_turnover(self.db, "live", leader, self.day)
        md.request_turnover(self.db, "live", leader, self.day)
        result = md.collect(self.pg, self.db, "live", self.close, self.source)
        self.assertEqual(self.calls[0][0], self.code)
        self.assertEqual((result["requested"], result["sector_windows"]), (1, 1))
        self.assertEqual(result["missing_by_etf"][leader], [d.isoformat() for d in self.prior[-5:]])
        self.pg.prior_budget = 22
        md.collect(self.pg, self.db, "live", self.close, self.source)
        self.assertEqual(self.calls[1], (leader, self.prior[-5], self.prior[-1]))
        self.assertEqual(self.db.execute("SELECT ready FROM md_turnover_targets").fetchone()[0], 1)
        self.assertEqual(md.collect(self.pg, self.db, "live", self.close, self.source)["sector_windows"], 0)

    def test_delayed_publication_gets_one_evening_retry_within_shared_budget(self):
        result = md.collect(self.pg, self.db, "live", self.close, lambda *_: [])
        self.assertEqual(result["requested"], 1)
        evening = self.close.replace(hour=18)
        self.assertEqual(md.collect(self.pg, self.db, "live", evening, self.source)["requested"], 1)
        self.assertEqual(md.collect(self.pg, self.db, "live", evening, self.source)["requested"], 0)

    def test_metrics_match_the_online_daily_trend_gate(self):
        from modules.strategy_hermes.stage2.daily_trend import bullish, daily_trend

        prices = {d: str(Decimal("5") + Decimal(i % 7) / 10) for i, (d, _) in enumerate(self.sessions)}

        def source(etf, first, last):
            return [dict(ts_code=etf, trade_date=d.strftime("%Y%m%d"), close=prices[d], open="5", high="6",
                         low="4.5", amount="1.875") for d, opened in self.sessions if opened and first <= d <= last]

        md.collect(self.pg, self.db, "live", self.close, source)
        closes = [md.daily_bar(self.db, self.code, d.isoformat())["close"] for d in self.prior]
        for price in ("5.10", "5.31", "5.60", "4.90"):
            with self.subTest(price=price):
                m = md.metrics(self.db, self.code, self.moment, price, period=20)
                gate = daily_trend(closes, price)
                self.assertEqual((m["above"], m["slope_nonnegative"]), (gate["above"], gate["slope_nonnegative"]))
                self.assertEqual((Decimal(m["ma"]), Decimal(m["previous_ma"])),
                                 (Decimal(gate["ma20_now"]), Decimal(gate["ma20_prev"])))
                self.assertEqual(bullish(gate), m["above"] and m["slope_nonnegative"])
        self.assertEqual(daily_trend(closes[1:], "5.1")["status"], "UNKNOWN")
        self.assertEqual(daily_trend(closes, "0")["status"], "UNKNOWN")


if __name__ == "__main__":
    unittest.main()
