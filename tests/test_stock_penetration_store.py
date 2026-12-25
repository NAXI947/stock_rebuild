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
            "stk_pen_exit_events", "stk_pen_sim_exits", "stk_pen_outcomes",
            "stk_pen_reference_returns", "stk_pen_outbox", "stk_pen_fallbacks",
            "stk_pen_picks", "stk_pen_entries", "stk_pen_demands", "stk_pen_gates",
            "stk_pen_memberships", "stk_pen_candidates", "stk_pen_priors",
            "stk_pen_signals", "stk_pen_runs", "stk_pen_reports",
            "stk_pen_observations", "stk_pen_status_observations",
        )
        with self.ledger._connect() as conn, conn.transaction():
            for tbl in tables:
                conn.execute(f"DELETE FROM {tbl} WHERE ns = ANY(%s)", ([self.ns_a, self.ns_b],))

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
