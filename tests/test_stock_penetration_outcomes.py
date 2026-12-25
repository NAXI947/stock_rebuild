"""P3-A fixed T+1 outcomes, fee deduction, paired comparisons, and minute anchor checks (A15, A16)."""
from datetime import datetime
from decimal import Decimal
import unittest

from modules.stock_penetration.metrics import compute_bucket_metrics, compute_paired_comparisons
from modules.stock_penetration.outcomes import compute_outcome_payload, extract_minute_anchors, net_return


class StockPenetrationOutcomesTest(unittest.TestCase):
    def test_A15_net_return_fees_and_six_paired_comparisons(self):
        # Stock: ask1 10.00, T+1 close 10.20, 15bp -> 1.85%; ETF: ask1 1.000, close 1.010, 4bp -> 0.96%.
        stock_net = net_return("10.20", "10.00", "15")
        etf_net = net_return("1.010", "1.000", "4")
        self.assertEqual(stock_net, Decimal("0.01850000000000"))
        self.assertEqual(etf_net, Decimal("0.00960000000000"))
        self.assertEqual(stock_net - etf_net, Decimal("0.00890000000000"))

        ts_ok = datetime.fromisoformat("2026-12-25T10:35:12+08:00")
        def _pick(sym, status, net=None, ts=ts_ok):
            return {
                "symbol": sym,
                "entry": {"status": status, "quote_source_at": ts, "book_source_at": ts},
                "outcome": {"net_close": str(net)} if net is not None else None,
            }

        runs = [
            {
                "run_id": 1, "trade_date": "2026-12-25", "sample_quality": "COMPLETE",
                "picks": {
                    "ETF": _pick("512800.SH", "FILLABLE", etf_net),
                    "TOP_WEIGHT": _pick("600036.SH", "FILLABLE", stock_net),
                    "PURE": _pick("600036.SH", "FILLABLE", stock_net),
                    "FUSED": _pick("601166.SH", "FILLABLE", Decimal("0.0200")),
                },
            },
            {
                "run_id": 2, "trade_date": "2026-12-25", "sample_quality": "COMPLETE",
                "picks": {
                    "ETF": _pick("512480.SH", "FILLABLE", Decimal("0.0050")),
                    "TOP_WEIGHT": _pick("688981.SH", "REJECTED"),
                    "PURE": _pick("688981.SH", "REJECTED"),
                    "FUSED": _pick("688981.SH", "REJECTED"),
                },
            },
        ]
        comp = compute_paired_comparisons(runs)
        self.assertEqual(comp["four_way_common_count"], 1)
        self.assertEqual(comp["pairs"]["TOP_WEIGHT-ETF"]["all_paired"]["mean"], "0.00890000")
        self.assertEqual(comp["pairs"]["PURE-TOP_WEIGHT"]["all_paired"]["mean"], "0.00000000")
        self.assertEqual(comp["pairs"]["PURE-TOP_WEIGHT"]["counts"]["same_symbol"], 1)
        self.assertEqual(comp["pairs"]["TOP_WEIGHT-ETF"]["counts"]["only_b"], 1)

        # Two-level bucket aggregation.
        bkt = compute_bucket_metrics([
            {"run_id": 1, "asset_type": "STOCK", "bucket": "LOW", "eligible": True, "ret_close": "0.02", "ret_low": "-0.01", "etf_ret_close": "0.01"},
            {"run_id": 1, "asset_type": "STOCK", "bucket": "LOW", "eligible": True, "ret_close": "0.04", "ret_low": "-0.02", "etf_ret_close": "0.01"},
            {"run_id": 2, "asset_type": "STOCK", "bucket": "LOW", "eligible": True, "ret_close": "0.00", "ret_low": "-0.01", "etf_ret_close": "0.01"},
        ])
        # run1 mean=0.03, run2 mean=0.00 -> two-level mean=0.015.
        self.assertEqual(bkt["ELIGIBLE_ONLY"]["LOW"]["run_equal_mean"], "0.01500000")
        self.assertEqual(bkt["ELIGIBLE_ONLY"]["LOW"]["stock_rows"], 3)

    def test_A16_minute_anchors_exclude_0930_missing_0935_halted_and_corp_action(self):
        bars = [
            {"bar_at": "2026-12-28T09:30:00+08:00", "open": "10.00", "high": "10.00", "low": "10.00", "close": "10.00"},
            {"bar_at": "2026-12-28T09:36:00+08:00", "open": "10.10", "high": "10.15", "low": "10.05", "close": "10.12"},
            {"bar_at": "2026-12-28T10:00:00+08:00", "open": "10.20", "high": "10.25", "low": "10.18", "close": "10.22"},
        ]
        info = extract_minute_anchors(bars, "2026-12-28")
        # 09:30 excluded; missing 09:35 must stay None (never substitute 09:36).
        self.assertIsNone(info["p0935"])
        self.assertEqual(info["p1000"], Decimal("10.22"))

        res = compute_outcome_payload(
            entry_price="10.00", roundtrip_bps="15",
            daily={"open": Decimal("10.00"), "high": Decimal("10.40"), "low": Decimal("9.90"), "close": Decimal("10.20")},
            minute_info=info,
        )
        self.assertEqual(res["status"], "PARTIAL")
        self.assertIsNone(res["net_0935"])
        self.assertEqual(res["mfe"], Decimal("0.03850000000000"))
        self.assertEqual(res["mae"], Decimal("-0.01150000000000"))
        self.assertTrue(res["touch_3pct"])

        self.assertEqual(
            compute_outcome_payload(entry_price="10.00", roundtrip_bps="15", daily=None, minute_info=info, halted=True)["status"],
            "HALTED_T1",
        )
        self.assertEqual(
            compute_outcome_payload(entry_price="10.00", roundtrip_bps="15", daily=None, minute_info=info, corp_action=True)["status"],
            "CORP_ACTION_REVIEW",
        )


if __name__ == "__main__":
    unittest.main()
