"""Deterministic tests for §5.3 fixture, §3.1-3.4 universe, scoring, priors, and buckets (A04, A05, A08, A11, A12)."""
from datetime import datetime
from decimal import Decimal
import unittest
from unittest.mock import MagicMock

from modules.stock_penetration.scoring import percentile_rank, score_and_rank
from modules.stock_penetration.universe import (
    evaluate_candidate,
    gain_bucket,
    load_priors,
    right_cutoff_at,
    validate_frozen_etf_quote,
)
from modules.strategy_hermes.simulator import CHINA


def _cand(code, weight, last, pre_close, low, high, amount, vol, *, board="MAINBOARD", g_etf=Decimal("0.01"), eligible=True, adv5=Decimal("1000000000")):
    g = Decimal(str(last)) / Decimal(str(pre_close)) - Decimal(1)
    return {
        "stock_code": code,
        "board_type": board,
        "weight_rank": 1,
        "weight": Decimal(str(weight)),
        "eligible": eligible,
        "filter_reasons": [],
        "g": g,
        "relative_gain": g - g_etf,
        "adv5": adv5,
        "bucket": gain_bucket(g),
        "tags": [],
        "_parsed_quote": {
            "last": Decimal(str(last)),
            "prev_close": Decimal(str(pre_close)),
            "low": Decimal(str(low)),
            "high": Decimal(str(high)),
            "amount_cny": Decimal(str(amount)),
            "volume_shares": Decimal(str(vol)),
        },
    }


class StockPenetrationScoringTest(unittest.TestCase):
    def test_A04_spec_5_3_deterministic_fixture_and_special_pools(self):
        # Exact §5.3 fixture: A (weight 0.12, 10->10.20, low 10, high 10.40, amt 1e8, vol 1e7, RIGHT 95)
        # B (weight 0.08, 20->20.80, low 20, high 21, amt 2e8, vol 1e7, RIGHT 40)
        a = _cand("600001.SH", "0.12", "10.20", "10.00", "10.00", "10.40", "100000000", "10000000")
        b = _cand("600002.SH", "0.08", "20.80", "20.00", "20.00", "21.00", "200000000", "10000000")
        priors = {
            ("600001.SH", "RIGHT"): {"status": "READY", "raw_score": Decimal("95")},
            ("600002.SH", "RIGHT"): {"status": "READY", "raw_score": Decimal("40")},
        }
        rows, picks, meta = score_and_rank([a, b], "510300.SH", priors_by_code=priors)
        by_code = {r["stock_code"]: r for r in rows}
        self.assertEqual(by_code["600001.SH"]["e_score"], Decimal("45.5"))
        self.assertEqual(by_code["600001.SH"]["f_score"], Decimal("60.35"))
        self.assertEqual(by_code["600002.SH"]["e_score"], Decimal("63.2"))
        self.assertEqual(by_code["600002.SH"]["f_score"], Decimal("59.24"))

        pick_map = {p["track"]: p for p in picks}
        self.assertEqual(pick_map["ETF"]["symbol"], "510300.SH")
        self.assertEqual(pick_map["TOP_WEIGHT"]["symbol"], "600001.SH")
        self.assertEqual(pick_map["PURE"]["symbol"], "600002.SH")
        self.assertEqual(pick_map["PURE"]["r2_symbol"], "600001.SH")
        self.assertEqual(pick_map["FUSED"]["symbol"], "600001.SH")
        self.assertEqual(pick_map["FUSED"]["r2_symbol"], "600002.SH")

        # Weight rank 1 excluded (e.g. ST) -> TOP_WEIGHT selects eligible #2.
        st = _cand("600000.SH", "0.20", "10", "10", "10", "10", "100", "10", eligible=False)
        st["primary_filter_reason"] = "EXCLUDED_ST"
        _, picks2, meta2 = score_and_rank([st, a, b], "510300.SH", priors_by_code=priors)
        self.assertEqual({p["track"]: p["symbol"] for p in picks2}["TOP_WEIGHT"], "600001.SH")
        self.assertEqual(meta2["expected_count"], 3)
        self.assertEqual(meta2["eligible_count"], 2)

        # Single eligible -> sample_quality == SINGLE.
        _, picks_single, meta_single = score_and_rank([a], "510300.SH", priors_by_code=priors)
        self.assertEqual(meta_single["sample_quality"], "SINGLE")
        self.assertIsNone({p["track"]: p for p in picks_single}["PURE"]["r2_symbol"])

        # Empty eligible -> NO_CANDIDATE, ETF track still populated.
        _, picks_empty, meta_empty = score_and_rank([st], "510300.SH")
        self.assertEqual(meta_empty["sample_quality"], "NO_CANDIDATE")
        pm = {p["track"]: p for p in picks_empty}
        self.assertEqual(pm["ETF"]["symbol"], "510300.SH")
        self.assertIsNone(pm["PURE"]["symbol"])
        self.assertEqual(pm["PURE"]["empty_reason"], "NO_CANDIDATE")

    def test_A05_gain_buckets_exact_boundaries(self):
        self.assertEqual(gain_bucket(Decimal("-0.03")), "LOW")
        self.assertEqual(gain_bucket(Decimal("0.00999")), "LOW")
        self.assertEqual(gain_bucket(Decimal("0.01")), "MID")
        self.assertEqual(gain_bucket(Decimal("0.03")), "MID")
        self.assertEqual(gain_bucket(Decimal("0.03001")), "HIGH")
        self.assertEqual(gain_bucket(None), "UNKNOWN")

    def test_A08_right_prior_cutoff_T_0925_exact_second(self):
        cutoff = right_cutoff_at("2026-12-25")
        self.assertEqual(cutoff.isoformat(), "2026-12-25T09:25:00+08:00")

        conn = MagicMock()
        conn.execute.return_value.fetchall.return_value = [
            ("600001.SH", "RIGHT", "READY", Decimal("82.0"), "v1", "sha1", datetime.fromisoformat("2026-12-25T06:04:00+08:00")),
            ("600002.SH", "RIGHT", "READY", Decimal("90.0"), "v1", "sha2", datetime.fromisoformat("2026-12-25T09:25:00+08:00")),
            ("600003.SH", "RIGHT", "READY", Decimal("95.0"), "v1", "sha3", datetime.fromisoformat("2026-12-25T09:25:00.001000+08:00")),
            ("600004.SH", "RIGHT", "MISSING", None, "v1", "sha4", datetime.fromisoformat("2026-12-25T06:04:00+08:00")),
        ]
        snap1, recs = load_priors(conn, "ns", "2026-12-25", ["2026-12-24", "2026-12-25"],
                                  ["600001.SH", "600002.SH", "600003.SH", "600004.SH"])
        snap2, _ = load_priors(conn, "ns", "2026-12-25", ["2026-12-24", "2026-12-25"],
                               ["600001.SH", "600002.SH", "600003.SH", "600004.SH"])
        self.assertEqual(snap1, snap2)  # Deterministic snapshot_version (no UUID).
        by_cf = {(r["stock_code"], r["family"]): r for r in recs}
        self.assertEqual(by_cf[("600001.SH", "RIGHT")]["status"], "READY")
        self.assertEqual(by_cf[("600002.SH", "RIGHT")]["status"], "READY")
        self.assertEqual(by_cf[("600003.SH", "RIGHT")]["missing_reason"], "LATE_PUBLISHED")
        self.assertEqual(by_cf[("600004.SH", "RIGHT")]["missing_reason"], "NOT_READY")

        # When all RIGHT missing -> F ranking strictly matches E ranking.
        a = _cand("600001.SH", "0.12", "10.20", "10.00", "10.00", "10.40", "100000000", "10000000")
        b = _cand("600002.SH", "0.08", "20.80", "20.00", "20.00", "21.00", "200000000", "10000000")
        rows, _, meta = score_and_rank([a, b], "510300.SH", priors_by_code={})
        self.assertTrue(meta["right_coverage"]["all_right_missing"])
        self.assertEqual(
            [r["stock_code"] for r in sorted(rows, key=lambda x: x["pure_rank"])],
            [r["stock_code"] for r in sorted(rows, key=lambda x: x["fused_rank"])],
        )

    def test_A11_frozen_quote_age_120_121_and_skew_60_61_boundaries(self):
        cutoff = datetime.fromisoformat("2026-12-25T10:35:00+08:00")
        ok_etf, err_ok = validate_frozen_etf_quote(
            {"price_cny": "1.00", "prev_close": "0.99", "observed_at": "2026-12-25T10:33:00+08:00"},
            "2026-12-25", cutoff,
        )
        self.assertIsNone(err_ok)
        self.assertIsNotNone(ok_etf)

        _, err_121 = validate_frozen_etf_quote(
            {"price_cny": "1.00", "prev_close": "0.99", "observed_at": "2026-12-25T10:32:59+08:00"},
            "2026-12-25", cutoff,
        )
        self.assertEqual(err_121, "ETF_QUOTE_AGE_EXCEEDED")

        etf_ref = {"last": Decimal("1.00"), "prev_close": Decimal("0.99"), "g_etf": Decimal("0.01"),
                   "observed_at": datetime.fromisoformat("2026-12-25T10:34:00+08:00")}
        common_kw = dict(
            trade_date_str="2026-12-25", cutoff_at=cutoff, catalog_row={"market": "主板"},
            adv5_info={"adv5": Decimal("500000000"), "reason": None, "days": [], "batches": []},
            status_info={"status_known": True, "known_st": False, "known_halted": False, "refs": {}},
            rule_info={"limit_up": "11.00", "limit_down": "9.00", "normal_price_limit": True},
            sr_batch="sr-1", weight_as_of="2026-11-30",
        )
        # Exactly 60s skew -> eligible.
        c60 = evaluate_candidate(
            {"code": "600036.SH", "weight": Decimal("0.1"), "weight_rank": 1},
            stock_quote={"price_cny": "10.10", "pre_close_cny": "10.00", "low_cny": "10.00",
                         "high_cny": "10.20", "volume_shares": "1000000", "amount_cny": "10000000",
                         "observed_at": "2026-12-25T10:33:00+08:00"},
            etf_info=etf_ref, **common_kw,
        )
        self.assertTrue(c60["eligible"])

        # 61s skew -> rejected.
        c61 = evaluate_candidate(
            {"code": "600036.SH", "weight": Decimal("0.1"), "weight_rank": 1},
            stock_quote={"price_cny": "10.10", "pre_close_cny": "10.00", "low_cny": "10.00",
                         "high_cny": "10.20", "volume_shares": "1000000", "amount_cny": "10000000",
                         "observed_at": "2026-12-25T10:32:59+08:00"},
            etf_info=etf_ref, **common_kw,
        )
        self.assertIn("STOCK_ETF_SKEW_EXCEEDED", c61["filter_reasons"])

    def test_A12_volume_rank_ties_single_and_mainboard_chase_penalty_bounds(self):
        self.assertEqual(percentile_rank([Decimal("0.09"), Decimal("0.18")]), [Decimal("0"), Decimal("100")])
        self.assertEqual(percentile_rank([Decimal("0.10"), Decimal("0.10")]), [Decimal("50"), Decimal("50")])
        self.assertEqual(percentile_rank([Decimal("0.10")]), [Decimal("50")])

        # Mainboard 5.5% no penalty, 7.0% retained with 15-pt penalty, 7.01% filtered out.
        c_55 = _cand("600001.SH", "0.10", "10.55", "10.00", "10.00", "10.60", "90000000", "9000000")
        c_70 = _cand("600002.SH", "0.10", "10.70", "10.00", "10.00", "10.75", "180000000", "18000000")
        rows, _, _ = score_and_rank([c_55, c_70], "510300.SH")
        by_c = {r["stock_code"]: r for r in rows}
        self.assertEqual(by_c["600001.SH"]["v_score"], Decimal("0"))
        self.assertEqual(by_c["600002.SH"]["v_score"], Decimal("100"))
        self.assertEqual(by_c["600001.SH"]["pen"], Decimal("0"))
        self.assertEqual(by_c["600002.SH"]["pen"], Decimal("15"))

        cutoff = datetime.fromisoformat("2026-12-25T10:35:00+08:00")
        etf_ref = {"last": Decimal("1.00"), "prev_close": Decimal("1.00"), "g_etf": Decimal("0"), "observed_at": cutoff}
        c_701 = evaluate_candidate(
            {"code": "600003.SH", "weight": Decimal("0.1"), "weight_rank": 1},
            stock_quote={"price_cny": "10.71", "pre_close_cny": "10.00", "low_cny": "10.00",
                         "high_cny": "10.75", "volume_shares": "1000000", "amount_cny": "10000000",
                         "observed_at": "2026-12-25T10:34:50+08:00"},
            etf_info=etf_ref, trade_date_str="2026-12-25", cutoff_at=cutoff,
            catalog_row={"market": "主板"},
            adv5_info={"adv5": Decimal("500000000"), "reason": None, "days": [], "batches": []},
            status_info={"status_known": True, "known_st": False, "known_halted": False, "refs": {}},
            rule_info={"limit_up": "11.00", "limit_down": "9.00", "normal_price_limit": True},
            sr_batch="sr-1", weight_as_of="2026-11-30",
        )
        self.assertFalse(c_701["eligible"])
        self.assertIn("CHASE_GAIN_EXCEEDED", c_701["filter_reasons"])


if __name__ == "__main__":
    unittest.main()
