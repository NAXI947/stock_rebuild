"""Focused tests for P0/P1/P2 v2.2 operational optimizations."""
from datetime import datetime
from pathlib import Path
import unittest

from modules.strategy_hermes import account_v22 as engine
from modules.strategy_hermes.simulator import CHINA
from modules.strategy_hermes.stage2.notifications import _visual_card
from modules.strategy_hermes.stage2.octop_analyst import (
    COMPACT_REJECTED_PAIR_KEYS,
    _compact_pair_facts,
)
from modules.strategy_hermes.stage2.provider_errors import ProviderFailure
from modules.strategy_hermes.stage2.v22_monitor import QuoteMonitor


class TestV22Optimizations(unittest.TestCase):
    def test_p0_skill_forbids_raw_numbers_in_rationale(self):
        text = Path("skills/a-share-hotspot-scout/SKILL.md").read_text(encoding="utf-8")
        self.assertIn("严禁手写任何阿拉伯数字", text)
        self.assertIn("fact_refs", text)
        self.assertIn("切勿写", text)

    def test_p0_qq_visual_card_distinguishes_unconfirmed_review_reasons(self):
        sid = "kaipanla:801053"
        raw = {"source_facts": {sid: {"breadth": {"status": "UNKNOWN", "observed_count": 0}}}}
        octop_unbound = {
            "market_evidence": {sid: {"board_return_ratio": "0.01203"}},
            "research_explanations": {
                sid: {
                    "source": "PROGRAM_FACTS",
                    "review_reasons": ["RATIONALE_NUMERIC_FACT_UNBOUND"],
                    "key_unknown": "判断依据待复核",
                    "invalidation_condition": "等待下一轮可比证据",
                }
            },
        }
        card = _visual_card(sid, "零售", {"phase": "UNKNOWN"}, raw, octop_unbound)
        self.assertIn("AI理由含未绑定数字待复核", card)
        self.assertNotIn("本轮未选入详细解释", card)

        octop_other = {
            "market_evidence": {sid: {"board_return_ratio": "0.01203"}},
            "research_explanations": {
                sid: {
                    "source": "PROGRAM_FACTS",
                    "review_reasons": ["FACT_REFERENCES_INVALID"],
                    "key_unknown": "判断依据待复核",
                }
            },
        }
        self.assertIn("AI判断依据待复核", _visual_card(sid, "零售", {"phase": "UNKNOWN"}, raw, octop_other))

        octop_unselected = {
            "market_evidence": {sid: {"board_return_ratio": "0.00787"}},
            "research_explanations": {
                sid: {"source": "PROGRAM_FACTS", "key_unknown": "缺少深度解释"}
            },
        }
        self.assertIn("本轮未选入详细解释", _visual_card(sid, "医药", {"phase": "UNKNOWN"}, raw, octop_unselected))

    def test_p1_compact_pair_facts_trims_only_omitted_rejected_pairs(self):
        sid = "kaipanla:801464"

        def full_pair(code, index, allowed):
            return dict(
                sector_id=sid,
                etf=code,
                index=index,
                entry_allowed=allowed,
                explicit_relation=False,
                matched_count=1,
                known_exposure="0.0420",
                exposure_upper_bound="0.0810",
                upper_bound_status="PROVEN",
                reasons=[] if allowed else ["BELOW_EXPOSURE_FLOOR"],
                representativeness_status="REPRESENTATIVE" if allowed else "WEAK_OVERLAP_REJECTED",
                exposure_tier="CORE_REPRESENTATIVE" if allowed else "BELOW_FLOOR",
                policy_mode="V3_ENFORCE",
                policy_version="etf-representativeness-v3",
                parameter_digest="abc",
                mapping_version="m1",
                fact_refs=["etf_exposure_" + code.replace(".", "_")],
                reason_codes=[] if allowed else ["WEAK_OVERLAP_REJECTED"],
                source_time="2026-11-25T13:05:00+08:00",
            )

        representation = {
            sid: {
                "515880.SH": full_pair("515880.SH", "931160.CSI", True),
                "159999.SZ": full_pair("159999.SZ", "000001.SH", False),
                "158019.SZ": full_pair("158019.SZ", "931719.CSI", False),
                "588100.SH": full_pair("588100.SH", "000682.SH", False),
            }
        }
        options = {
            sid: {
                "products": [{"etf": "515880.SH"}],
                "observation_products": [{"etf": "159999.SZ"}],
            }
        }
        mapping = {
            "etf_taxonomy": {
                "version": "tax-v1",
                "rows": [
                    {"sector_id": sid, "index_code": "000682.SH", "evidence_refs": ["ref1"]}
                ],
            }
        }
        policy = {"taxonomy_version": "tax-v1"}
        compact = _compact_pair_facts(representation, options, mapping, policy)
        self.assertIn("policy_version", compact[sid]["515880.SH"])
        self.assertIn("policy_version", compact[sid]["159999.SZ"])
        self.assertIn("policy_version", compact[sid]["588100.SH"])
        self.assertEqual(set(compact[sid]["158019.SZ"].keys()), set(COMPACT_REJECTED_PAIR_KEYS))
        self.assertEqual(compact[sid]["158019.SZ"]["representativeness_status"], "WEAK_OVERLAP_REJECTED")

    def test_p2_monitor_records_error_code_and_elapsed_ms_on_failed_tick(self):
        class MemoryStore:
            def __init__(self):
                self.state = engine.account("50000.00")
                self.events = []

            def read(self):
                return self.state

            def process(self, event):
                self.events.append(event)
                if event["kind"] == "feed":
                    from modules.strategy_hermes.risk_v22 import health
                    health(self.state, event)
                return self.state

        store = MemoryStore()
        now = datetime(2026, 11, 25, 13, 18, 19, tzinfo=CHINA)

        def failing_market():
            raise ProviderFailure("tickflow 429 rate limited", kind="HTTP_STATUS")

        monitor = QuoteMonitor(
            store,
            ["2026-11-25"],
            failing_market,
            lambda codes: {},
            lambda: now,
            failure_threshold=3,
        )
        monitor.tick()
        self.assertEqual(store.state["failures"], 1)
        self.assertEqual(store.state["last_feed_error"]["error_code"], "HTTP_STATUS")
        self.assertIn("429", store.state["last_feed_error"]["error"])
        self.assertIsInstance(store.state["last_feed_error"]["elapsed_ms"], int)
        self.assertEqual(store.state["audit"][-1]["reason"], "FEED_FAILED")
        self.assertEqual(store.state["audit"][-1]["error_code"], "HTTP_STATUS")

    def test_p2_live_quote_cache_bounds_age_and_preserves_observed_at(self):
        from datetime import timedelta
        from modules.strategy_hermes.stage2.v22_worker import (
            cached_live_etf_quotes,
            clear_live_etf_quote_cache,
            record_live_etf_quotes,
        )

        clear_live_etf_quote_cache()
        t0 = datetime(2026, 11, 25, 13, 5, 0, tzinfo=CHINA)
        sample = [{"code": "515880.SH", "observed_at": "2026-11-25T13:04:58+08:00", "last": "1.234"}]
        record_live_etf_quotes(sample, {"bad": "MISSING"}, t0)
        hit = cached_live_etf_quotes(t0 + timedelta(seconds=5), max_age_seconds=10)
        self.assertIsNotNone(hit)
        rows, issues = hit
        self.assertEqual(rows[0]["observed_at"], "2026-11-25T13:04:58+08:00")
        self.assertEqual(issues, {"bad": "MISSING"})
        # Stale and future reads must miss.
        self.assertIsNone(cached_live_etf_quotes(t0 + timedelta(seconds=11), max_age_seconds=10))
        self.assertIsNone(cached_live_etf_quotes(t0 - timedelta(seconds=1), max_age_seconds=10))
        clear_live_etf_quote_cache()


if __name__ == "__main__":
    unittest.main()
