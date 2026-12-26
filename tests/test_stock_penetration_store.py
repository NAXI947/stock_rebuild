"""Database migration 0031.sql constraints, idempotency, and cross-ns/run/window FK checks (A03)."""
from dataclasses import replace
import os
import unittest
from uuid import uuid4

import psycopg

from modules.strategy_hermes.runtime import _schema_ready
from modules.strategy_hermes.stage2.postgres import PostgresLedger
from modules.strategy_hermes.stage2.settings import Settings

ENV = os.environ.get("STAGE2_TEST_ENV_FILE")


@unittest.skipUnless(ENV, "set STAGE2_TEST_ENV_FILE to verify 0031 migration constraints")
class StockPenetrationStoreTest(unittest.TestCase):
    def setUp(self):
        settings = Settings.read(ENV)
        self.ns_a = settings.redis_prefix + "sp-store-a:" + uuid4().hex[:12]
        self.ns_b = settings.redis_prefix + "sp-store-b:" + uuid4().hex[:12]
        self.ledger = PostgresLedger(replace(settings, namespace=self.ns_a), "FROZEN")
        self.ledger.migrate()
        self.ledger.migrate()  # Idempotent second migrate.
        _schema_ready(self.ledger)
        self.addCleanup(self.cleanup)

    def cleanup(self):
        tables = (
            "stk_pen_exit_parameter_sets", "stk_pen_exit_events", "stk_pen_sim_exits", "stk_pen_outcomes",
            "stk_pen_reference_returns", "stk_pen_outbox", "stk_pen_fallbacks",
            "stk_pen_picks", "stk_pen_entries", "stk_pen_demands", "stk_pen_gates",
            "stk_pen_memberships", "stk_pen_candidates", "stk_pen_priors",
            "stk_pen_signals", "stk_pen_runs", "stk_pen_reports",
            "stk_pen_observations", "stk_pen_status_observations",
        )
        with self.ledger._connect() as conn, conn.transaction():
            for tbl in tables:
                conn.execute(f"DELETE FROM {tbl} WHERE ns = ANY(%s)", ([self.ns_a, self.ns_b],))

    def test_replay_has_no_provider_or_parameter_side_effects(self):
        from datetime import datetime
        from unittest.mock import Mock
        from modules.stock_penetration import PenetrationSwitches, exit_thresholds as t
        from modules.stock_penetration.consumer import StockPenetrationConsumer
        days = ["2026-12-24","2026-12-25"]
        now = datetime.fromisoformat("2026-12-24T08:00:00+08:00")
        body = dict(parameters=t.template())
        preview = t.handle(self.ledger, days, "preview", body, now=now)
        t.handle(self.ledger, days, "schedule", dict(body, reason="test", preview_id=preview["preview_id"]), now=now)
        collector = Mock()
        worker = StockPenetrationConsumer(self.ledger, days, collector=collector,
            switches=PenetrationSwitches(enabled=True, sampling=True, fixed=True, exit_replay=True))
        worker.tick(now=now.replace(hour=16),mode="REPLAY")
        self.assertEqual(collector.mock_calls, [])
        self.assertIsNone(t.handle(self.ledger,days,"read",{})["current"])

    def test_stock_parameter_lifecycle(self):
        from datetime import datetime
        from modules.stock_penetration import exit_thresholds as t
        at = datetime.fromisoformat("2026-12-24T08:54:00+08:00")
        days = ["2026-12-24", "2026-12-25"]
        def call(action, **body):
            return t.handle(self.ledger, days, action, body, now=at)
        draft = t.template()
        with self.assertRaises(t.ThresholdError):
            call("preview", parameters={"RANGE_ROTATION": {}})
        bad = t.template()
        bad["STAR"]["BULL_OFFENSE"]["gain2"] = "0.001"
        with self.assertRaises(t.ThresholdError):
            call("preview", parameters=bad)
        with self.assertRaises(t.ThresholdError):
            t.handle(self.ledger, [], "preview", dict(parameters=draft), now=at)
        def proposal():
            p = call("preview", parameters=draft)
            return dict(parameters=draft, reason="testing", preview_id=p["preview_id"])
        arg = proposal()
        self.assertEqual(call("schedule", **arg), call("schedule", **arg))
        with self.assertRaises(t.ThresholdError):
            call("schedule", **dict(arg, reason="stale"))
        call("schedule", **proposal())
        call("cancel", version=2)
        call("schedule", **proposal())
        t.apply_due(self.ledger, days, at)
        self.assertIsNone(call("read")["current"])
        t.apply_due(self.ledger, days, at.replace(hour=9, minute=1))
        self.assertEqual(call("read")["current"]["version"], 3)
        self.assertEqual(t.effective_date(days, at.replace(minute=55)), days[1])
        with self.ledger._connect() as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM stk_pen_outbox WHERE ns=%s",
                                          (self.ns_a,)).fetchone()[0], 6)

    def test_minute_union_and_partial_retry(self):
        from unittest.mock import patch
        from datetime import datetime, timezone
        from modules.strategy_hermes.stage2.penetration_collect import SharedPenetrationCollector
        collector = SharedPenetrationCollector(self.ledger, None)
        with self.ledger._connect() as conn:
            rep = conn.execute("""INSERT INTO stk_pen_reports
                (ns,report_id,strategy_version,mode,trade_date,slot,first_seen_at,input_hash,status)
                VALUES (%s,'batch','v1.4','FORWARD','2026-12-25','10:35',now(),'h','LOCKED')
                RETURNING id""", (self.ns_a,)).fetchone()[0]
            ids = [conn.execute("""INSERT INTO stk_pen_demands
                (ns,report_fk,purpose,window_id,trade_date,symbols,fields,not_before,deadline_at,requested_at,status)
                VALUES (%s,%s,'KLINE_T1',%s,'2026-12-25',%s::jsonb,'["KLINE_1M"]',
                  now()-interval '1 hour',now(),now(),'PENDING') RETURNING id""",
                (self.ns_a, rep, str(i), syms)).fetchone()[0]
                for i, syms in enumerate(['["A","B"]','["B","C"]'])]
        now = datetime.now(timezone.utc)
        items = [dict(batch_id="test",dataset="KLINE_1M",symbol=s,trade_date="2026-12-25",
                      source_at=now,received_at=now,available_at=now,provider="tickflow",unit="CNY_SHARES",
                      quality="VALID",payload_hash="t",payload=dict(period="1m",adjust="none",bars=[{}]))
                 for s in "AB"]
        with patch.object(collector, "_fetch_klines_1m", side_effect=[("test",items),("empty",[])]) as fetch:
            collector.fulfill_klines(ids, paused=lambda:False)
            collector._demand_retry_after.clear()
            collector.fulfill_klines(ids, paused=lambda:False)
            self.assertEqual([c.args[0] for c in fetch.call_args_list], [["A","B","C"],["C"]])

    def test_intraday_union_and_cached_pair(self):
        from unittest.mock import patch
        from datetime import datetime
        from modules.strategy_hermes.stage2.penetration_collect import SharedPenetrationCollector, CHINA
        collector = SharedPenetrationCollector(self.ledger, None)
        day = datetime.now(CHINA).date()
        with self.ledger._connect() as conn:
            rep = conn.execute("""INSERT INTO stk_pen_reports
                (ns,report_id,strategy_version,mode,trade_date,slot,first_seen_at,input_hash,status)
                VALUES (%s,'shared','v1.4','FORWARD',%s,'10:35',now(),'h','LOCKED')
                RETURNING id""", (self.ns_a,day)).fetchone()[0]
            ids = [conn.execute("""INSERT INTO stk_pen_demands
                (ns,report_fk,purpose,window_id,trade_date,symbols,fields,not_before,deadline_at,requested_at,status)
                VALUES (%s,%s,%s,%s,%s,%s::jsonb,%s::jsonb,
                  now()-interval '10 seconds',now()+interval '20 seconds',now(),'PENDING') RETURNING id""",
                (self.ns_a,rep,kind,kind,day,syms,fields)).fetchone()[0]
                for kind,syms,fields in [('MAIN','["A","B"]','["QUOTE","DEPTH","INSTRUMENT"]'),
                                         ('R2','["B","C"]','["QUOTE","DEPTH"]')]]
            for dataset in ("QUOTE","DEPTH"):
                conn.execute("""INSERT INTO stk_pen_observations
                    (ns,batch_id,dataset,symbol,trade_date,source_at,received_at,available_at,
                     provider,unit,quality,payload_hash,payload)
                    VALUES (%s,'cached',%s,'A',%s,now(),now(),now(),'tickflow','CNY',
                            'VALID','t','{}')""", (self.ns_a,dataset,day))
        with (patch.object(collector,"_fetch_instruments",return_value=("i",[])) as inst,
              patch.object(collector,"_fetch_quotes",return_value=("q",[])) as quote,
              patch.object(collector,"_fetch_depth",return_value=("d",[])) as depth):
            collector.fulfill_intraday(ids,paused=lambda:False)
            inst.assert_called_once_with(["A","B"],day.isoformat())
            quote.assert_called_once_with(["B","C"],day.isoformat())
            depth.assert_called_once_with(["B","C"],day.isoformat())

    def test_large_quotes_one_pool_request(self):
        import json
        from unittest.mock import patch
        from modules.strategy_hermes.stage2 import penetration_collect as pc
        collector = pc.SharedPenetrationCollector(self.ledger, None)
        symbols = [f"{600000+i}.SH" for i in range(101)]
        with (patch.object(collector,"_headers",return_value=[]),
              patch.object(pc,"fetch",return_value={"data":[{"symbol":"510300.SH"},{"symbol":symbols[0]}]}) as fetch,
              patch.object(pc,"normalize_tickflow",return_value=([],{})) as normalize):
            collector._fetch_quotes(symbols,"2026-12-25")
            self.assertEqual(fetch.call_count,1)
            self.assertEqual(json.loads(fetch.call_args.args[0].data),{"universes":["CN_Equity_A","CN_ETF"]})
            self.assertEqual(normalize.call_args.args[0]["data"],[{"symbol":symbols[0]}])

    def test_A03_migration_0031_tables_and_cross_ns_or_cross_run_constraints(self):
        with self.ledger._connect() as conn:
            rev = conn.execute("SELECT revision FROM schema_revisions WHERE revision='0031'").fetchone()
            self.assertIsNotNone(rev)

            rep_a = conn.execute(
                """INSERT INTO stk_pen_reports (ns, report_id, strategy_version, mode, trade_date, slot, first_seen_at, input_hash, status)
                   VALUES (%s, 'r1', 'v1.4', 'REPLAY', '2026-12-25', '10:35', clock_timestamp(), 'h1', 'LOCKED')
                   RETURNING id""",
                (self.ns_a,),
            ).fetchone()[0]
            # Duplicate report PK rejected.
            with self.assertRaises(psycopg.errors.UniqueViolation):
                with conn.transaction():
                    conn.execute(
                        """INSERT INTO stk_pen_reports (ns, report_id, strategy_version, mode, trade_date, slot, first_seen_at, input_hash, status)
                           VALUES (%s, 'r1', 'v1.4', 'REPLAY', '2026-12-25', '10:35', clock_timestamp(), 'h1', 'LOCKED')""",
                        (self.ns_a,),
                    )

            # Cross-ns FK rejected.
            with self.assertRaises(psycopg.errors.ForeignKeyViolation):
                with conn.transaction():
                    conn.execute(
                        """INSERT INTO stk_pen_runs (ns, report_fk, report_id, etf, strategy_version, mode, trade_date, slot, account_revision, parameters, input_hash, is_primary, sample_quality, status)
                           VALUES (%s, %s, 'r1', '512800.SH', 'v1.4', 'REPLAY', '2026-12-25', '10:35', 'v225-20261225', '{}'::jsonb, 'h1', true, 'COMPLETE', 'RANKED')""",
                        (self.ns_b, rep_a),
                    )

            run1 = conn.execute(
                """INSERT INTO stk_pen_runs (ns, report_fk, report_id, etf, strategy_version, mode, trade_date, slot, account_revision, parameters, input_hash, is_primary, sample_quality, status)
                   VALUES (%s, %s, 'r1', '512800.SH', 'v1.4', 'REPLAY', '2026-12-25', '10:35', 'v225-20261225', '{}'::jsonb, 'h1', true, 'COMPLETE', 'RANKED')
                   RETURNING id""",
                (self.ns_a, rep_a),
            ).fetchone()[0]
            run2 = conn.execute(
                """INSERT INTO stk_pen_runs (ns, report_fk, report_id, etf, strategy_version, mode, trade_date, slot, account_revision, parameters, input_hash, is_primary, sample_quality, status)
                   VALUES (%s, %s, 'r1', '512480.SH', 'v1.4', 'REPLAY', '2026-12-25', '10:35', 'v225-20261225', '{}'::jsonb, 'h2', true, 'COMPLETE', 'RANKED')
                   RETURNING id""",
                (self.ns_a, rep_a),
            ).fetchone()[0]

            # Cross-run membership FK rejected.
            sig1 = conn.execute(
                """INSERT INTO stk_pen_signals (ns, run_id, sector_id, selected, is_primary)
                   VALUES (%s, %s, 'kaipanla:801027', true, true) RETURNING id""",
                (self.ns_a, run1),
            ).fetchone()[0]
            conn.execute(
                """INSERT INTO stk_pen_candidates (ns, run_id, stock_code, weight_rank, weight, eligible, pure_rank, fused_rank)
                   VALUES (%s, %s, '600036.SH', 1, 0.15, true, 1, 1)""",
                (self.ns_a, run2),
            )
            with self.assertRaises(psycopg.errors.ForeignKeyViolation):
                with conn.transaction():
                    conn.execute(
                        """INSERT INTO stk_pen_memberships (ns, signal_id, run_id, stock_code, membership)
                           VALUES (%s, %s, %s, '600036.SH', 'IN')""",
                        (self.ns_a, sig1, run2),
                    )

            # Non-FILLABLE entry with non-null entry_price rejected by CHECK constraint.
            with self.assertRaises(psycopg.errors.CheckViolation):
                with conn.transaction():
                    conn.execute(
                        """INSERT INTO stk_pen_entries (ns, run_id, window_id, symbol, purpose, asset_type, decision_at, status, reason, entry_price)
                           VALUES (%s, %s, 'MAIN', '600036.SH', 'MAIN', 'STOCK', clock_timestamp(), 'REJECTED', 'NO_ASK', 10.00)""",
                        (self.ns_a, run1),
                    )

            # Filtered candidate with non-null pure_rank rejected by CHECK constraint.
            with self.assertRaises(psycopg.errors.CheckViolation):
                with conn.transaction():
                    conn.execute(
                        """INSERT INTO stk_pen_candidates (ns, run_id, stock_code, weight_rank, weight, eligible, pure_rank, fused_rank)
                           VALUES (%s, %s, '600000.SH', 2, 0.05, false, 1, 1)""",
                        (self.ns_a, run1),
                    )


if __name__ == "__main__":
    unittest.main()
