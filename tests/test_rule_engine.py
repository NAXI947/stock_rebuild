"""News plan P3: the shadow rule engine scores frozen rounds without touching publication."""
from datetime import datetime
import json
import os
import unittest
from uuid import uuid4

from modules.strategy_hermes.simulator import CHINA
from modules.strategy_hermes.stage2 import candidate_outcomes as co
from modules.strategy_hermes.stage2 import rule_engine as re_

ENV = os.environ.get("STAGE2_TEST_ENV_FILE")


def product(code, *, index="I1", pct="0.005", matched="0.006", rising="0.7", exposure="0.8", amount="30000000"):
    return dict(etf=code, index=index, execution_eligibility="READY",
                quote=dict(price_cny="1.000", etf_pct_chg=pct, observed_at="2031-03-03T10:34:00+08:00"),
                matched_weighted_ret=matched, rising_exposure_share=rising,
                representativeness=dict(known_exposure=exposure), observed_turnover=dict(mean_amount_cny=amount),
                rule=dict(price_limit_ratio="0.1"))


def sector(r, c=None, up="0.7", median="0.005", prior=True, products=(), coverage="0.95"):
    facts = dict(board_return_ratio=r, breadth=dict(up_ratio=up, median_return=median, coverage=coverage))
    if c is not None:
        facts["board_return_change_ratio"] = c
    return dict(facts=facts, prior_active=prior, held=False, products=list(products))


SECTORS = {
    "s1": sector("0.020", "0.008", products=[product("A"), product("A2", index="I2", amount="9000000")]),
    "s2": sector("0.030", prior=False, up="0.8", products=[product("B", matched="-0.004", rising="0.3")]),
    "s3": sector("0.010", "-0.007", products=[product("C")]),
    "s4": sector("0.001", "0.001", products=[product("D")]),
    "s5": sector("-0.010", "0.000", up="0.2", median="-0.01", products=[product("E")]),
    "s6": sector(None),
}


class RuleDraft(unittest.TestCase):
    def test_states_follow_the_table(self):
        result = re_.draft(SECTORS, {})
        self.assertEqual(result["states"], dict(s1="STRENGTHEN", s2="NEW", s3="WEAKEN", s4="MAINTAIN",
                                                s5="MAINTAIN", s6="NOT_COVERED"))

    def test_divergent_carrier_goes_to_the_tail_but_stays_in_the_queue(self):
        result = re_.draft(SECTORS, {})
        self.assertEqual(result["order"], ["s1", "s2"])
        self.assertEqual(result["demoted"], {"s2": "CARRIER_DIVERGENT"})
        self.assertIn("A", result["chosen"]["s1"])

    def test_news_heat_adds_to_the_score_and_marks_event_only(self):
        heat = {"s2": dict(pos=8.0, neg=0.0, change=1.0), "s5": dict(pos=1.0, neg=0.0, change=None)}
        plain = {row["etf"]: row["score"] for row in re_.draft(SECTORS, {})["rows"]}
        boosted = {row["etf"]: row for row in re_.draft(SECTORS, heat)["rows"]}
        self.assertGreater(boosted["B"]["score"], plain["B"])
        self.assertEqual(boosted["B"]["components"]["news"], 85.0)
        inactive = dict(SECTORS, s7=sector("-0.002", prior=False, up="0.3", products=[product("F")]))
        states = re_.draft(inactive, {"s7": dict(pos=9.0, neg=0.0)})["states"]
        self.assertEqual(states["s7"], "EVENT_ONLY")

    def test_overextended_etf_is_penalised(self):
        hot = dict(s1=sector("0.020", "0.008", products=[product("A", pct="0.07", matched="0.02")]))
        row = re_.draft(hot, {})["rows"][0]
        self.assertEqual(row["components"]["penalty"], 30.0)


@unittest.skipUnless(ENV, "set STAGE2_TEST_ENV_FILE to run PostgreSQL integration")
class RuleProjection(unittest.TestCase):
    def setUp(self):
        from dataclasses import replace
        from modules.strategy_hermes.stage2.postgres import PostgresLedger
        from modules.strategy_hermes.stage2.settings import Settings
        settings = Settings.read(ENV)
        self.ns = settings.redis_prefix + "rules:" + uuid4().hex
        self.store = PostgresLedger(replace(settings, namespace=self.ns), "FROZEN")
        self.store.migrate()
        self.addCleanup(self.clean)

    def clean(self):
        with self.store._connect() as conn, conn.transaction():
            for table in ("candidate_outcomes", "candidate_scores", "candidate_rounds", "native_round_jobs", "events"):
                conn.execute(f"DELETE FROM {table} WHERE ns=%s", (self.ns,))
            conn.execute("DELETE FROM news_windows WHERE ns=%s", (self.ns,))
            conn.execute("DELETE FROM runs WHERE ns=%s", (self.ns,))

    def test_shadow_rounds_are_projected_once_and_compared_with_the_ai_queue(self):
        report_id, day, slot = "rule-r1", "2031-03-03", "10:35"
        analysis = dict(sectors=[dict(sector_id=sid, **{k: v for k, v in info.items() if k != "products"},
                                      etf_options=dict(products=info["products"])) for sid, info in SECTORS.items()])
        context = dict(request=dict(buy_priority_contract="eligible-entries-v1"), analysis=analysis)
        payload = dict(sectors=dict(s1=dict(phase="STRENGTHEN"), s3=dict(phase="STRENGTHEN")),
                       input_meta=dict(octop=dict(buy_priority_order=["s3", "s1"], buy_priority_etfs=dict(s3=["C"], s1=["A"]),
                                                  buy_priority_warnings={}, etf_choices=dict(s3=["C"], s1=["A"]))))
        with self.store._connect() as conn, conn.transaction():
            conn.execute("INSERT INTO runs VALUES (%s,'{}',NULL,'FROZEN') ON CONFLICT DO NOTHING", (self.ns,))
            conn.execute("INSERT INTO events VALUES (%s,'report',%s,%s,'fp',%s)",
                         (self.ns, report_id, f"{day}T{slot}:30+08:00", json.dumps(payload)))
            conn.execute("""INSERT INTO native_round_jobs (ns,run_id,trade_date,slot,state,context,decisions,report_id)
                            VALUES (%s,%s,%s,%s,'PUBLISHED',%s,'[]',%s)""",
                         (self.ns, uuid4(), day, slot, json.dumps(context), report_id))
        self.assertEqual(co.project(self.store), 1)
        self.assertEqual(re_.project(self.store), 1)
        self.assertEqual(re_.project(self.store), 0)
        rule = {row["etf"]: row for row in co.summary(self.store, "2031-03-01", "2031-03-31", engine="RULE")["rows"]}
        self.assertEqual(rule["A"]["queue_position"], 1)
        self.assertEqual((rule["B"]["queue_position"], rule["B"]["demotion"]), (2, "CARRIER_DIVERGENT"))
        view = co.read_validation(self.store, "start=2031-03-01&end=2031-03-31")
        self.assertEqual(set(view["engines"]), {"AI", "RULE"})
        self.assertEqual(view["agreement"]["rounds"], 1)
        self.assertNotIn("rows", view["engines"]["RULE"])
        exported = co.export_validation(self.store, "start=2031-03-01&end=2031-03-31")
        self.assertEqual({row["engine"] for row in exported["candidates"]}, {"AI", "RULE"})
        self.assertEqual(exported["rounds"][0]["ai_top"], "s3")
        self.assertEqual(exported["rounds"][0]["rule_top"], "s1")
        self.assertEqual({row["news_group"] for row in exported["candidates"]}, {"NO_SNAPSHOT"})
        with self.assertRaises(ValueError):
            co.read_validation(self.store, "engine=RULE")
        days = ["2031-03-03", "2031-03-04"]
        from modules.strategy_hermes.stage2.market_bootstrap import save
        save(self.store, "tushare", co.BAR_ENDPOINT, dict(purpose="candidate-outcomes", trade_date="2031-03-04", page=0),
             dict(bars=co.normalize_bars([dict(ts_code=c, open=1.0, high=1.03, low=0.99, close=1.02)
                                          for c in ("A", "A2", "B", "C")]), raw_rows=4), 4, None, datetime.now(CHINA))
        self.addCleanup(self.clean_bars)
        # The 03-04 session's bars count from 05:00 the next day (Tushare publishes same-day bars late).
        self.assertGreaterEqual(co.refresh_labels(self.store, days, datetime(2031, 3, 5, 5, 0, tzinfo=CHINA)), 4)
        labelled = co.summary(self.store, "2031-03-01", "2031-03-31", engine="RULE")
        self.assertEqual(labelled["by_queue"]["Q1"]["target_first"], "1.0000")
        self.assertEqual(labelled["daily"][0]["trade_date"], "2031-03-03")
        self.assertEqual(labelled["daily"][0]["top_n"], 1)
        with self.store._connect() as conn:
            stored = conn.execute("SELECT discovery FROM candidate_rounds WHERE ns=%s AND engine='AI'", (self.ns,)).fetchone()
        self.assertIsNone(stored[0])  # this seeded report has no discovery record

    def clean_bars(self):
        with self.store._connect() as conn:
            conn.execute("DELETE FROM supplier_market_batches WHERE endpoint=%s AND scope->>'trade_date'='2031-03-04' "
                         "AND scope->>'purpose'='candidate-outcomes'", (co.BAR_ENDPOINT,))


if __name__ == "__main__":
    unittest.main()