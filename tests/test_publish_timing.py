"""Unit tests for D0 PublishTimer inclusive/exclusive accounting."""
import time
import unittest

from modules.strategy_hermes.stage2.publish_timing import PublishTimer


class PublishTimerTests(unittest.TestCase):
    def test_nested_account_apply_is_not_double_counted_in_critical_path(self):
        timer = PublishTimer(ns="test", run_id="r1", trade_date="2026-12-31", slot="14:05")
        timer.record_stage("submit_validate", 0.1)
        timer.record_stage("queue_wait", 0.2)
        timer.record_stage("job_load", 0.05)
        with timer.span("recommendations"):
            time.sleep(0.03)
            timer.add_sub("recommendations", "recommend_sector_calls", 2)
        with timer.span("ledger_transaction"):
            time.sleep(0.02)
            with timer.span("account_apply", parent="ledger_transaction"):
                time.sleep(0.03)
        summary = timer.summary(submit_to_published_seconds=0.6, report_id="octop-x", state="PUBLISHED")
        self.assertEqual(summary["schema"], "publish-seconds-v1")
        ledger = summary["stages"]["ledger_transaction"]
        acct = summary["stages"]["account_apply"]
        self.assertEqual(acct["parent"], "ledger_transaction")
        self.assertGreaterEqual(ledger["total"], acct["total"])
        self.assertLess(ledger["self"], ledger["total"])
        expected_top = sum(summary["stages"][k]["total"] for k in (
            "submit_validate", "queue_wait", "job_load", "recommendations", "ledger_transaction"))
        self.assertAlmostEqual(summary["critical_path_seconds"], expected_top, places=3)
        self.assertGreaterEqual(summary["unclassified_seconds"], 0.0)


if __name__ == "__main__":
    unittest.main()
