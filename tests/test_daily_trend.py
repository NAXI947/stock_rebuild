"""P0-B daily trend inputs: stored closes and the frozen pre_close stand-in for a missing T-1 (section 6)."""
from datetime import date, datetime, time, timedelta
from decimal import Decimal as D
import os
import unittest
from uuid import uuid4

from modules.strategy_hermes.simulator import CHINA
from modules.strategy_hermes.stage2.daily_trend import daily_trend, stored_closes

CODE = "159999.SZ"
DAYS = [(date(2026, 11, 2) + timedelta(days=i)).isoformat() for i in range(40)
        if (date(2026, 11, 2) + timedelta(days=i)).weekday() < 5]
TODAY = DAYS[25]
AT = datetime.fromisoformat(TODAY + "T09:35:00+08:00")
WINDOW = [d for d in DAYS if d < TODAY][-20:]


def rows(days, *, collected=None):
    out = []
    for i, day in enumerate(days):
        known = collected or (day + "T15:40:00+08:00")
        out.append(dict(code=CODE, trade_date=day, close_cny=str(D("1.000") + D(i) / 1000), available_at=known))
    return out


class StoredCloses(unittest.TestCase):
    def test_complete_window_is_stored_basis(self):
        result = stored_closes(CODE, rows(WINDOW), DAYS, AT, pre_close="1.5", limit_ratio="0.10")
        self.assertEqual((result["basis"], result["coverage"], len(result["closes"])), ("STORED", 20, 20))

    def test_missing_previous_session_uses_frozen_pre_close(self):
        stored = rows(WINDOW[:-1])
        result = stored_closes(CODE, stored, DAYS, AT, pre_close="1.021", limit_ratio="0.10")
        self.assertEqual((result["basis"], result["coverage"], result["closes"][-1]), ("PRE_CLOSE", 19, "1.021"))
        full = [r["close_cny"] for r in stored] + ["1.021"]
        self.assertEqual(daily_trend(result["closes"], "1.05"), daily_trend(full, "1.05"))

    def test_refusals_stay_unknown(self):
        stored = rows(WINDOW[:-1])
        for name, kwargs, reason in (
                ("no quote", dict(pre_close=None, limit_ratio="0.10"), "MISSING_DAILY"),
                ("ex rights", dict(pre_close="1.02", limit_ratio="0.10", ex_rights=True), "EX_RIGHTS_TODAY"),
                ("zero", dict(pre_close="0", limit_ratio="0.10"), "PRE_CLOSE_INVALID"),
                ("beyond limit", dict(pre_close="1.20", limit_ratio="0.10"), "PRE_CLOSE_INVALID"),
                ("no limit", dict(pre_close="1.02", limit_ratio=None), "PRE_CLOSE_INVALID")):
            with self.subTest(name):
                result = stored_closes(CODE, stored, DAYS, AT, **kwargs)
                self.assertEqual((result["closes"], result["reason"]), (None, reason))
                self.assertEqual(daily_trend(result["closes"], "1.05")["status"], "UNKNOWN")

    def test_only_the_previous_session_may_be_replaced(self):
        gap = rows([d for d in WINDOW if d != WINDOW[5]])
        self.assertEqual(stored_closes(CODE, gap, DAYS, AT, pre_close="1.02", limit_ratio="0.1")["reason"], "MISSING_DAILY")
        two = rows([d for d in WINDOW[:-1] if d != WINDOW[3]])
        self.assertIsNone(stored_closes(CODE, two, DAYS, AT, pre_close="1.02", limit_ratio="0.1")["closes"])

    def test_close_known_only_after_the_report_does_not_count(self):
        late = rows(WINDOW[:-1]) + rows(WINDOW[-1:], collected=TODAY + "T10:05:00+08:00")
        result = stored_closes(CODE, late, DAYS, AT, pre_close="1.02", limit_ratio="0.1")
        self.assertEqual((result["coverage"], result["basis"]), (19, "PRE_CLOSE"))


@unittest.skipUnless(os.environ.get("STAGE2_TEST_ENV_FILE"), "requires isolated PostgreSQL")
class WorkerInputs(unittest.TestCase):
    def setUp(self):
        from dataclasses import replace
        from modules.strategy_hermes.stage2.postgres import PostgresLedger
        from modules.strategy_hermes.stage2.settings import Settings

        settings = Settings.read(os.environ["STAGE2_TEST_ENV_FILE"])
        self.store = PostgresLedger(replace(settings, namespace=settings.redis_prefix + "daily:" + uuid4().hex), "FROZEN")
        self.store.migrate()
        self.addCleanup(self.clean)

    def clean(self):
        with self.store._connect() as conn, conn.transaction():
            conn.execute("DELETE FROM supplier_etf_quote_observations WHERE code=%s", (CODE,))
            conn.execute("""DELETE FROM supplier_market_batches WHERE scope->>'ts_code'=%s
                OR (provider='tickflow' AND scope->>'fixture'=%s)""", (CODE, CODE))

    def save_daily(self, days, factors=None):
        from modules.strategy_hermes.stage2.market_bootstrap import save
        received = datetime.fromisoformat(WINDOW[-2] + "T16:00:00+08:00")
        body = dict(rows=[{k: v for k, v in r.items() if k != "available_at"} for r in rows(days)])
        save(self.store, "tickflow", "etf_statistics_daily", dict(ts_code=CODE), body, len(days), None, received)
        if factors:
            save(self.store, "tickflow", "etf_statistics_adj", dict(ts_code=CODE),
                 dict(rows=[dict(code=CODE, trade_date=d, adj_factor=f) for d, f in factors]), len(factors), None,
                 AT - timedelta(minutes=5))

    def save_quote(self, clock, pre_close):
        from modules.strategy_hermes.stage2.market_bootstrap import save
        observed = datetime.fromisoformat(TODAY + "T" + clock + "+08:00")
        row = dict(code=CODE, observed_at=observed.isoformat(), price_cny="1.03", pre_close_cny=pre_close,
                   volume_shares="100", amount_cny="103")
        save(self.store, "tickflow", "quotes", dict(fixture=CODE, at=clock), dict(quotes=[row]), 1, observed.isoformat(),
             observed, quotes=[row])

    def inputs(self):
        from modules.strategy_hermes.stage2.v22_worker import stored_daily_closes
        with self.store._connect() as conn:
            return stored_daily_closes(conn, [CODE], DAYS, AT, cutoff=AT.isoformat(), limits={CODE: "0.10"})[CODE]

    def test_frozen_round_pre_close_fills_t1(self):
        self.save_daily(WINDOW[:-1])
        self.save_quote("09:30:03", "1.0200")
        self.save_quote("09:35:00", "1.0200")
        self.save_quote("09:40:00", "1.0300")                      # after the cutoff: ignored
        result = self.inputs()
        self.assertEqual((result["basis"], D(result["closes"][-1])), ("PRE_CLOSE", D("1.02")))

    def test_disagreeing_pre_close_or_known_adjustment_is_unknown(self):
        self.save_daily(WINDOW[:-1])
        self.save_quote("09:30:03", "1.0200")
        self.save_quote("09:34:00", "1.0100")
        self.assertEqual(self.inputs()["reason"], "MISSING_DAILY")
        self.clean()
        self.save_daily(WINDOW[:-1], factors=[(WINDOW[-2], "1.0"), (TODAY, "1.02")])
        self.save_quote("09:30:03", "1.0200")
        self.assertEqual(self.inputs()["reason"], "EX_RIGHTS_TODAY")
