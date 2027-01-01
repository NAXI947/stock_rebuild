"""Unit tests for D1b equivalence: penetration prescreen, overlay watermark cache, and context cache."""
from copy import deepcopy
from datetime import datetime, timezone
from decimal import Decimal
import unittest
from unittest.mock import MagicMock, patch

from modules.strategy_hermes.ledger import encode
from modules.strategy_hermes.simulator import CHINA, moment
from modules.strategy_hermes.stage2 import etf_statistics, native_rounds, penetration
from modules.strategy_hermes.stage2.inputs import SharedMarket


def _sample_mapping(day="2026-12-31"):
    avail = f"{day}T09:00:00+08:00"
    members = [f"60000{i}.SH" for i in range(6)]
    weights_idx1 = {
        "complete": True,
        "as_of_date": "2026-12-30",
        "available_at": avail,
        "source": "fixture",
        "rows": [{"code": c, "weight": "0.1666", "mainboard": True} for c in members[:5]]
        + [{"code": "600005.SH", "weight": "0.1670", "mainboard": True}],
    }
    weights_idx2 = {
        "complete": True,
        "as_of_date": "2026-12-30",
        "available_at": avail,
        "source": "fixture",
        "rows": [{"code": c, "weight": "0.1000", "mainboard": True} for c in members[:2]]
        + [{"code": f"60100{i}.SH", "weight": "0.1000", "mainboard": True} for i in range(8)],
    }

    def prod(code, idx, adv20="80000000"):
        return {
            "name": f"ETF-{code}",
            "index_code": idx,
            "list_status": "L",
            "trade_unit": 100,
            "observed_turnover": [{"amount_cny": adv20} for _ in range(5)],
            "rule": {
                "verified": True,
                "verified_at": avail,
                "scope": "domestic_passive_sector",
                "index_code": idx,
                "settlement_cycle": "T+1",
                "price_limit_ratio": "0.10",
            },
            "stats": {
                "history_as_of": "2026-12-30",
                "history_available_at": avail,
                "history_days": 20,
                "complete20": True,
                "adv20": adv20,
                "adv5": adv20,
                "aum_verified": True,
                "aum_as_of": "2026-12-30",
                "aum_valid_until": "2027-01-31",
                "aum_available_at": avail,
                "aum_yuan": "500000000",
            },
        }

    return {
        "version": "m-d1b-test",
        "sectors": {
            "kaipanla:801001": {
                "sector_name": "测试板块",
                "members": members,
                "reported_count": 6,
                "unresolved_count": 0,
                "source_batches": ["b1"],
                "as_of_date": "2026-12-30",
                "available_at": avail,
            }
        },
        "weights": {"IDX1": weights_idx1, "IDX2": weights_idx2},
        "products": {
            "512001.SH": prod("512001.SH", "IDX1", "90000000"),
            "512002.SH": prod("512002.SH", "IDX1", "60000000"),
            "512003.SH": prod("512003.SH", "IDX2", "50000000"),
        },
    }


def _sample_market(day="2026-12-31"):
    obs = f"{day}T09:35:00+08:00"
    quotes = {
        code: {
            "observed_at": obs,
            "price_cny": "1.000",
            "pre_close_cny": "0.990",
            "source": "tickflow:quotes",
            "trading_status": "TRADING",
            "tradeable": True,
        }
        for code in ("512001.SH", "512002.SH", "512003.SH")
    }
    stock_quotes = {
        f"60000{i}.SH": {"observed_at": obs, "return_ratio": "0.02", "source": "tickflow:stock_quotes"}
        for i in range(6)
    }
    for i in range(8):
        stock_quotes[f"60100{i}.SH"] = {"observed_at": obs, "return_ratio": "0.01", "source": "tickflow:stock_quotes"}
    body = {"source": "tickflow:quotes", "trade_date": day, "quotes": quotes, "stock_research": {"quotes": stock_quotes}}
    return SharedMarket(body, obs, 1, "snap-d1b")


class D1bEquivalenceTests(unittest.TestCase):
    def test_prepare_etf_facts_prescreen_matches_full_recommendation(self):
        mapping = _sample_mapping()
        market = _sample_market()
        at = moment("2026-12-31T09:35:10+08:00")
        from modules.strategy_hermes.stage2.etf_representativeness import freeze_policy
        policy = freeze_policy(mapping, at)
        pairs = penetration.freeze_pair_facts(mapping, at, ["kaipanla:801001"], policy)
        facts = penetration.prepare_etf_facts(mapping, market, at, ["kaipanla:801001"], representation=pairs)
        sec = facts["kaipanla:801001"]
        self.assertEqual(sec["associated_products"], 3)
        chosen_codes = [p["etf"] for p in sec["products"]]
        self.assertIn("512001.SH", chosen_codes)
        # Same index IDX1 picks highest-ADV20 READY product 512001.SH
        self.assertNotIn("512002.SH", chosen_codes)
        # Evaluate recommendations reuses shared caches and produces consistent candidate output
        report_event = {
            "kind": "report",
            "published_at": "2026-12-31T09:36:00+08:00",
            "report_json": encode({
                "schema_version": "hermes_sector_rotation_v1",
                "report_id": "r-d1b",
                "trade_date": "2026-12-31",
                "generated_at": "2026-12-31T09:36:00+08:00",
                "data_as_of": "2026-12-31T09:35:00+08:00",
                "status": "READY",
                "summary": "ok",
                "sectors": [{
                    "kaipanla_plate_id": "801001",
                    "sector_name": "测试板块",
                    "signal": "STRENGTHENING",
                    "observation_state": "新增",
                    "sources": ["ref1"],
                }],
            }),
            "judgments": [],
        }
        res = penetration.evaluate_recommendations(
            report_event, mapping, market,
            etf_choices={"kaipanla:801001": ["512001.SH"]},
            representation=pairs,
        )
        self.assertEqual([c["etf"] for c in res["candidates"]], ["512001.SH"])
        self.assertEqual(Decimal(res["sectors"]["kaipanla:801001"]["products"][0]["metrics"]["M"]), Decimal("1.0000"))

    def test_overlay_mapping_watermark_cache_hits_and_invalidates(self):
        etf_statistics.clear_overlay_cache()
        mapping = _sample_mapping()
        cal = ["2026-12-29", "2026-12-30", "2026-12-31"]
        at = moment("2026-12-31T09:35:00+08:00")
        ledger = MagicMock()
        ledger.ns = "test:d1b:overlay"
        wm1 = ((10, "2026-12-30T15:40:00+08:00", "b10"), (5, "2026-12-30T14:30:00+08:00", "q5"))
        wm2 = ((11, "2026-12-31T09:30:00+08:00", "b11"), (5, "2026-12-30T14:30:00+08:00", "q5"))
        with patch.object(etf_statistics, "_overlay_watermarks", side_effect=[wm1, wm1, wm2]), \
             patch.object(etf_statistics, "stored_rows", return_value=({}, {})) as sr, \
             patch.object(etf_statistics, "observed_turnover", return_value={}) as ot:
            r1 = etf_statistics.overlay_mapping(ledger, mapping, cal, at)
            r2 = etf_statistics.overlay_mapping(ledger, mapping, cal, at)
            r3 = etf_statistics.overlay_mapping(ledger, mapping, cal, at)
        self.assertEqual(sr.call_count, 2)
        self.assertEqual(ot.call_count, 2)
        # Returned copies must not share mutable stats dicts
        r1["products"]["512001.SH"]["recommendation_stats"]["history_days"] = 99
        self.assertNotEqual(r2["products"]["512001.SH"]["recommendation_stats"]["history_days"], 99)
        self.assertIn("recommendation_stats", r3["products"]["512001.SH"])
        etf_statistics.clear_overlay_cache()

    def test_context_cache_hits_and_invalidates_on_md5_change(self):
        native_rounds.clear_context_cache()
        ctx = {"marker": 1, "nested": {"x": [1, 2]}}
        native_rounds._cache_put_context("ns1", "run-1", "md5-aaa", ctx)
        hit = native_rounds._cache_get_context("ns1", "run-1", "md5-aaa")
        self.assertEqual(hit, ctx)
        hit["nested"]["x"].append(3)
        # Defensive copy keeps cache immutable
        self.assertEqual(native_rounds._cache_get_context("ns1", "run-1", "md5-aaa")["nested"]["x"], [1, 2])
        # Changed MD5 misses cleanly
        self.assertIsNone(native_rounds._cache_get_context("ns1", "run-1", "md5-bbb"))
        native_rounds.clear_context_cache()


if __name__ == "__main__":
    unittest.main()
