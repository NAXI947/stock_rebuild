from contextlib import nullcontext
from datetime import date, datetime, timedelta
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from modules.strategy_hermes import etf_maintenance
from modules.strategy_hermes.simulator import CHINA
from modules.strategy_hermes.stage2 import etf_statistics as stats


class AtrSourceRecovery(TestCase):
    def test_formal_positions_and_pending_orders_precede_other_research(self):
        codes = [f"51200{i}.SH" for i in range(6)]
        mapping = dict(products={c: dict(index_code="test", list_status="L") for c in codes})
        calendar = [(date(2026, 10, 1)+timedelta(days=i)).isoformat() for i in range(25)]
        now = datetime(2026, 10, 27, 10, 1, tzinfo=CHINA)
        def execute(sql, params=()):
            self.assertNotIn("FROM cycles", sql)
            if "to_regclass" in sql:
                return SimpleNamespace(fetchone=lambda: ("v22_accounts",))
            if "body->'positions'" in sql:
                self.assertIn("body->'queue'",sql)
                self.assertIn("body->'orders'",sql)
                return SimpleNamespace(fetchall=lambda: [(codes[4], True), (codes[2], False)])
            values = [(codes[0],)] if "WITH latest_reports" in sql else []
            return SimpleNamespace(fetchall=lambda:values)
        conn=SimpleNamespace(transaction=nullcontext,execute=execute)
        store=SimpleNamespace(origin="LIVE",ns="test",settings=SimpleNamespace(evaluation_rule="hermes_signal_cycle_v2_2"),
                              _connect=lambda:nullcontext(conn))
        with patch.object(stats,"_stored_window",return_value={c:{} for c in codes}):
            targets=stats.select_targets(store,mapping,calendar,now,limit=4)
            self.assertEqual(targets[:3], [codes[4],codes[2],codes[0]])
            self.assertEqual(len(targets),4)

    def test_retry_uses_unfinished_frozen_priority_after_unrelated_failure(self):
        codes = ["512480.SH","159530.SZ","159805.SZ"]
        now = datetime(2026,11,27,14,15,tzinfo=CHINA)
        mapping=dict(products={c:dict(index_code="test",list_status="L") for c in codes})
        old = dict(history_plan={codes[2]:dict(rank=3,status="PENDING"), codes[0]:dict(rank=1,status="FAILED"),
                                 codes[1]:dict(rank=2,status="READY")}, items=[])
        with patch.object(etf_maintenance,"_latest_market_result",return_value=old):
            self.assertEqual(etf_maintenance._history_targets(None,mapping,[],now,"retry"),[codes[0],codes[2]])
        legacy = dict(items=[dict(dataset="maintenance",status="FAILED",message="UnicodeEncodeError")])
        with patch.object(etf_maintenance,"_latest_market_result",return_value=legacy), \
             patch.object(stats,"select_targets",return_value=codes) as selected:
            self.assertEqual(etf_maintenance._history_targets(None,mapping,[],now,"retry"),codes)
            self.assertEqual(selected.call_args.kwargs,{"limit":24})

    def test_after_the_fact_window_keeps_real_acquisition_clock_and_batch(self):
        days = [(date(2026,10,1)+timedelta(days=i)).isoformat() for i in range(23)]
        at=datetime(2026,10,24,10,0,tzinfo=CHINA)
        available=at+timedelta(days=2)
        rows=[dict(code="512480.SH",trade_date=d,low_cny="1.0",high_cny="1.01",pre_close_cny="1",
                   batch="immutable#1",available_at=available.isoformat()) for d in days[:-1]]
        known=stats.atr_evidence("512480.SH",rows,days,at)
        self.assertIsNone(known["atr20"])
        rebuilt=stats.atr_evidence("512480.SH",rows,days,at,known_at=available)
        self.assertEqual((rebuilt["atr20"],rebuilt["atr_as_of"],rebuilt["atr_lag_sessions"]),("0.010000",days[-2],1))
        self.assertEqual((rebuilt["atr_coverage_days"],rebuilt["atr_batches"],rebuilt["atr_available_at"]),
                         (20,["immutable#1"],available.isoformat()))
