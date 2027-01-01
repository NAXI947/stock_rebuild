"""Unit and PostgreSQL integration tests for modules.strategy_hermes.restriction_impacts."""
from datetime import datetime
from decimal import Decimal
import json
import os
import unittest
from uuid import uuid4

from modules.strategy_hermes import restriction_impacts as ri
from modules.strategy_hermes.simulator import CHINA

ENV = os.environ.get("STAGE2_TEST_ENV_FILE")
DAYS = ["2026-12-08", "2026-12-09", "2026-12-10", "2026-12-11", "2026-12-14",
        "2026-12-15", "2026-12-16", "2026-12-17", "2026-12-18", "2026-12-21", "2026-12-22"]


def _bar(o, h, l, c):
    return dict(open=str(o), high=str(h), low=str(l), close=str(c))


class PureHelpers(unittest.TestCase):
    def test_catalog_covers_all_five_categories_and_25_rules(self):
        self.assertEqual(len(ri.CATALOG), 32)
        self.assertEqual(len({r["rule_id"] for r in ri.CATALOG}), 32)
        self.assertEqual({r["category"] for r in ri.CATALOG}, {cid for cid, _ in ri.CATEGORIES})
        self.assertEqual(
            [r["rule_id"] for r in ri.CATALOG if r["diagnostic"]],
            ["PRIORITY_DEMOTION_UNFILLED", "ENTRY_HIGH_VWAP", "ENTRY_PULSE_SUPPORT"],
        )
        for rid in ("PRIORITY_DEMOTION_BLOCK", "SKIP_ADD_EXTREME_PANIC",
                    "T0_CLOSE_RECOVERED_CANCELLED", "SUPERSEDED_BY_STAGED_ADD",
                    "ENTRY_ANCHOR_CAP", "ENTRY_WAIT_RECOVERY",
                    "ENTRY_HIGH_VWAP", "ENTRY_PULSE_SUPPORT",
                    "FOLLOW_BASE_POSITION", "FOLLOW_TRANCHE_LIMIT", "FOLLOW_CANCEL_PENDING"):
            self.assertIn(rid, ri.RULES)

    def test_entry_outcome_follows_half_reduce_exits(self):
        from modules.strategy_hermes import ratchet_v22 as exits
        days = ["2026-12-14", "2026-12-15", "2026-12-16", "2026-12-17"]
        lines = dict(stop="0.020", arm="0.018", target="0.022", drawdown="0.015",
                     high="0.06", stagnant_days=3, stagnant_return="0.010", max_days=3)
        run = lambda bars, **kw: ri._entry_outcome("1.000", "2026-12-14", "A", days, bars,
                                                   budget="10000", lines=kw.pop("lines", lines), **kw)
        stop = run({"2026-12-15": {"A": _bar(0.995, 1.000, 0.975, 0.980)}})
        self.assertEqual((stop["verdict"], stop["touch_first"], stop["eval_return"], stop["impact"]),
                         ("AVOIDED_RISK", "STOP", Decimal("-0.02"), Decimal("200.00")))
        # A gap above the target sells half at the open; the rest is settled on the last closed session.
        gap = run({"2026-12-15": {"A": _bar(1.030, 1.040, 1.020, 1.035)}})
        self.assertEqual((gap["verdict"], gap["touch_first"], gap["impact"]), ("MISSED_PROFIT", "TARGET", Decimal("-325.00")))
        # Touching +2.5% and closing at -1.0%: half at +2.2%, the other half retraces to 1.5% under the peak,
        # so the result is far below a full position sold at +2.2%.
        spike = run({"2026-12-15": {"A": _bar(1.000, 1.025, 0.990, 0.990)}})
        self.assertEqual((spike["touch_first"], spike["impact"]), ("TARGET", Decimal("-158.13")))
        self.assertLess(-spike["impact"], Decimal("220.00") * Decimal("10000") / Decimal("10000"))
        both = run({"2026-12-15": {"A": _bar(1.000, 1.030, 0.970, 1.005)}})
        self.assertEqual((both["verdict"], both["touch_first"], both["eval_return"], both["impact"]),
                         ("NEUTRAL", "BOTH", None, Decimal("0.00")))
        timeout_down = run({
            "2026-12-15": {"A": _bar(1.000, 1.010, 0.990, 0.995)},
            "2026-12-16": {"A": _bar(0.995, 1.005, 0.988, 0.990)},
            "2026-12-17": {"A": _bar(0.990, 1.000, 0.985, 0.988)},
        })
        self.assertEqual((timeout_down["verdict"], timeout_down["touch_first"], timeout_down["eval_return"]),
                         ("AVOIDED_RISK", "TIMEOUT", Decimal("-0.012")))
        partial = run({"2026-12-15": {"A": _bar(1.000, 1.010, 0.990, 0.995)}})
        self.assertEqual((partial["verdict"], partial["status"]), ("PENDING", "PARTIAL"))
        # Armed breakeven exits at +0.5% on pullback; stagnant exits at day 2 close when return < threshold.
        be = run({"2026-12-15": {"A": _bar(1.000, 1.019, 1.002, 1.003)}})
        self.assertEqual((be["touch_first"], be["eval_return"], be["impact"]),
                         ("BREAKEVEN", Decimal("0.005"), Decimal("-50.00")))
        stag_lines = dict(lines, stagnant_days=2, stagnant_return="0.010", max_days=5)
        stag = run({
            "2026-12-15": {"A": _bar(1.000, 1.010, 0.995, 1.004)},
            "2026-12-16": {"A": _bar(1.004, 1.008, 0.998, 1.002)},
        }, lines=stag_lines)
        self.assertEqual((stag["touch_first"], stag["eval_return"], stag["impact"]),
                         ("STAGNANT", Decimal("0.002"), Decimal("-20.00")))
        # Regime thresholds differ: a -2.2% dip stops out BEAR (-2.0%) but not BULL (-2.5%).
        bear = exits.levels("BEAR_DEFENSE", None, "0.10", exits.PARAMETERS)
        bull = exits.levels("BULL_OFFENSE", None, "0.10", exits.PARAMETERS)
        dip = {"2026-12-15": {"A": _bar(0.998, 1.000, 0.978, 0.990)}}
        self.assertEqual(run(dip, lines=bear)["touch_first"], "STOP")
        self.assertEqual(run(dip, lines=bull)["status"], "PARTIAL")

    def test_entry_outcome_charges_account_costs(self):
        from modules.strategy_hermes.simulator import ExecutionRules
        net = ExecutionRules(version="v", fee_rate="0.0001", minimum_fee="5.00", slippage_bps="1")
        days = ["2026-12-14", "2026-12-15"]
        bars = {"2026-12-15": {"A": _bar(0.995, 1.000, 0.975, 0.980)}}
        lines = dict(stop="0.020", arm="0.018", target="0.022", drawdown="0.015",
                     high="0.06", stagnant_days=3, stagnant_return="0.010", max_days=3)
        gross = ri._entry_outcome("1.000", "2026-12-14", "A", days, bars, budget="10000", lines=lines)
        cost = ri._entry_outcome("1.000", "2026-12-14", "A", days, bars, budget="10000", exec_rules=net, lines=lines)
        self.assertGreater(cost["impact"], gross["impact"])
        self.assertLess(cost["eval_return"], gross["eval_return"])


@unittest.skipUnless(ENV, "set STAGE2_TEST_ENV_FILE to run PostgreSQL integration")
class RestrictionImpactsIntegration(unittest.TestCase):
    def setUp(self):
        from dataclasses import replace
        from modules.strategy_hermes.stage2.postgres import PostgresLedger
        from modules.strategy_hermes.stage2.settings import Settings
        from daily_bar_fixtures import ProductBars
        settings = Settings.read(ENV)
        self.ns = settings.redis_prefix + "ri:" + uuid4().hex
        self.ledger = PostgresLedger(replace(settings, namespace=self.ns), "FROZEN")
        self.ledger.migrate()
        self.bars = ProductBars(self.ledger, self.ns)
        # The test cutoff is fixed. Make fixture availability independent of the CI wall clock.
        from unittest.mock import patch
        fixture_clock = patch("daily_bar_fixtures.datetime")
        clock = fixture_clock.start()
        self.addCleanup(fixture_clock.stop)
        from datetime import timedelta
        clock.now.side_effect = [datetime(2026,12,22,19,tzinfo=CHINA)+timedelta(seconds=i) for i in range(100)]
        self.token = "tok-" + uuid4().hex
        self.batch_id = "ri-obs-" + uuid4().hex
        self.addCleanup(self.clean)

    def clean(self):
        with self.ledger._connect() as conn, conn.transaction():
            for table in ("candidate_outcomes", "candidate_scores", "candidate_rounds",
                          "v22_accounts", "v22_quotes", "qmt_live_snapshots", "actual_trades", "round_tasks",
                          "runs"):
                if conn.execute("SELECT to_regclass(%s)", (table,)).fetchone()[0] is not None:
                    conn.execute(f"DELETE FROM {table} WHERE ns=%s", (self.ns,))
            conn.execute("DELETE FROM supplier_etf_quote_observations WHERE batch_id=%s", (self.batch_id,))
            conn.execute("DELETE FROM supplier_market_batches WHERE batch_id=%s", (self.batch_id,))
        self.bars.clean()

    def _seed(self):
        state = dict(
            version="hermes_signal_cycle_v2_2", capital="50000.00", cash="30000.00",
            regime="RANGE_ROTATION", parameters={}, last_event_at="2026-12-22T15:00:00+08:00",
            quotes={"159992.SZ": dict(price_cny="1.050", observed_at="2026-12-22T14:59:00+08:00")},
            audit=[
                # Duplicate of the cancelled buy below -> must NOT be double counted.
                dict(event="quotes:2026-12-16T10:42:02+08:00:512170.SH", etf="512170.SH",
                     reason="SKIP_THIN_BOOK", published_at="2026-12-16T10:42:02+08:00"),
                # Same ETF hit twice on the same day by CHASE_DAY_HIGH -> dedup_primary once.
                dict(event="octop-r1", etf="159819.SZ", reason="SKIP_CHASE_DAY_HIGH", regime="RANGE_ROTATION",
                     day_high_gain="0.025", max_day_high_gain="0.020", day_gain="0.015",
                     published_at="2026-12-16T10:38:00+08:00"),
                dict(event="octop-r2", etf="159819.SZ", reason="SKIP_CHASE_DAY_HIGH", regime="RANGE_ROTATION",
                     day_high_gain="0.026", max_day_high_gain="0.020", day_gain="0.016",
                     published_at="2026-12-16T13:08:00+08:00"),
                # Capacity limits in two different regimes.
                dict(event="octop-r3", etf="159530.SZ", reason="SKIP_ACCOUNT_LIMIT", regime="BEAR_DEFENSE",
                     published_at="2026-12-08T10:38:00+08:00"),
                dict(event="octop-r4", etf="159530.SZ", reason="SKIP_ACCOUNT_LIMIT", regime="RANGE_ROTATION",
                     published_at="2026-12-16T14:08:00+08:00"),
                # Weak-confirmation hold & T+1 lock during 159992.SZ cycle.
                dict(event="octop-r5", etf="159992.SZ", reason="SKIP_WEAK_T0_LOCKED",
                     published_at="2026-12-16T10:38:00+08:00"),
                dict(event="octop-r6", etf="159992.SZ", reason="SKIP_WEAK_MORNING_SLOT",
                     published_at="2026-12-17T09:38:00+08:00"),
                # The same report refused one ETF through two sectors: one decision, two audit rows.
                dict(event="octop-r2", etf="515400.SH", reason="SKIP_CHASE_DAY_GAIN", regime="RANGE_ROTATION",
                     day_gain="0.030", max_day_gain="0.020", published_at="2026-12-16T13:08:00+08:00"),
                dict(event="octop-r2", etf="515400.SH", reason="SKIP_CHASE_DAY_GAIN", regime="RANGE_ROTATION",
                     day_gain="0.030", max_day_gain="0.020", published_at="2026-12-16T13:08:00+08:00"),
                # Refused at 10:50, bought by the account at 14:10 the same day.
                dict(event="octop-r7", etf="159980.SZ", reason="SKIP_ACCOUNT_LIMIT", regime="RANGE_ROTATION",
                     published_at="2026-12-16T10:50:00+08:00"),
            ],
            orders=[
                dict(id="octop-b1:512170.SH:BUY", etf="512170.SH", action="BUY", state="CANCELLED",
                     at="2026-12-16T10:40:00+08:00", closed_at="2026-12-16T10:42:02+08:00",
                     close_reason="SKIP_THIN_BOOK", last_block="ASK_DEPTH_TOO_LOW", budget="10000.00",
                     candidate=dict(report_id="octop-b1", sector="kaipanla:801001", slot="10:35",
                                    reference_price="1.000")),
                dict(id="octop-lu:512480.SH:BUY", etf="512480.SH", action="BUY", state="CANCELLED",
                     at="2026-12-16T14:35:00+08:00", closed_at="2026-12-16T14:36:52+08:00",
                     close_reason="SKIP_LIMIT_UP", budget="10000.00",
                     candidate=dict(report_id="octop-lu", sector="kaipanla:801006", slot="14:30",
                                    reference_price="0.843")),
                dict(id="quotes:2026-12-16T11:01:30+08:00:515880.SH:REDUCE", etf="515880.SH", action="REDUCE",
                     reason="TARGET_PROFIT_REDUCE", state="FILLED", trigger_lines="OVERLAY",
                     at="2026-12-16T11:01:31+08:00", closed_at="2026-12-16T11:01:37+08:00"),
                dict(id="quotes:2026-12-16T11:28:00+08:00:515880.SH:EXIT", etf="515880.SH", action="EXIT",
                     reason="TRAILING_TAKE_PROFIT", state="FILLED", trigger_lines="BASE",
                     at="2026-12-16T11:28:01+08:00", closed_at="2026-12-16T11:28:08+08:00"),
                dict(id="quotes:2026-12-16T13:10:00+08:00:159207.SZ:EXIT", etf="159207.SZ",
                     action="EXIT", reason="TRAILING_TAKE_PROFIT", state="FILLED",
                     trigger_lines="OVERLAY", at="2026-12-16T13:10:00+08:00",
                     closed_at="2026-12-16T13:10:05+08:00", trigger_price="1.200"),
            ],
            fills=[
                dict(order_id="quotes:2026-12-16T13:10:00+08:00:159207.SZ:EXIT", action="EXIT",
                     etf="159207.SZ", quantity=5000, amount="6000.00", fee="5.00",
                     at="2026-12-16T13:10:05+08:00"),
            ],
            positions={
                "159992.SZ": dict(
                    day="2026-12-16", regime="RANGE_ROTATION", sector="kaipanla:801002",
                    cost="1.000", peak="1.050", stop_loss_price="0.975", lines={},
                    book=dict(realized="0.00", lots=[dict(remaining=4000, basis="4005.00")], fills=[
                        dict(order_id="octop-hold:159992.SZ:BUY", action="BUY", quantity=4000,
                             amount="4000.00", fee="5.00", raw_price="1.000",
                             at="2026-12-16T09:40:00+08:00"),
                    ]),
                ),
            },
            closed_cycles=[
                # Overlay sale of half, then the cycle's own base lines sold the rest 27 minutes later.
                dict(etf="515880.SH", day="2026-12-14", regime="RANGE_ROTATION", sector="kaipanla:801007",
                     cost="0.404", peak="0.428", stop_loss_price="0.386", lines={}, sys_risk_at_open=False,
                     closed_at="2026-12-16T11:28:08+08:00",
                     book=dict(realized="400.00", lots=[], fills=[
                         dict(order_id="octop-ov:515880.SH:BUY", action="BUY", quantity=28800, amount="11636.36",
                              fee="5.00", raw_price="0.404", at="2026-12-14T09:41:09+08:00"),
                         dict(order_id="quotes:2026-12-16T11:01:30+08:00:515880.SH:REDUCE", action="REDUCE",
                              etf="515880.SH", quantity=14400, amount="5990.40", fee="5.00",
                              at="2026-12-16T11:01:37+08:00"),
                         dict(order_id="quotes:2026-12-16T11:28:00+08:00:515880.SH:EXIT", action="EXIT",
                              etf="515880.SH", quantity=14400, amount="6062.40", fee="5.00",
                              at="2026-12-16T11:28:08+08:00"),
                     ])),
                dict(etf="159980.SZ", day="2026-12-16", regime="RANGE_ROTATION", sector="kaipanla:801008",
                     cost="1.005", peak="1.010", stop_loss_price="0.975", lines={}, sys_risk_at_open=False,
                     closed_at="2026-12-17T10:00:00+08:00",
                     book=dict(realized="30.00", lots=[], fills=[
                         dict(order_id="octop-late:159980.SZ:BUY", action="BUY", quantity=10000, amount="10050.00",
                              fee="5.00", raw_price="1.005", at="2026-12-16T14:10:00+08:00"),
                         dict(order_id="octop-late:159980.SZ:EXIT", action="EXIT", quantity=10000, amount="10080.00",
                              fee="5.00", raw_price="1.008", at="2026-12-17T10:00:00+08:00"),
                     ])),
                # Red-light late entry cycle skipped by live follower.
                dict(etf="159613.SZ", day="2026-12-16", regime="RANGE_ROTATION", sector="kaipanla:801003",
                     cost="1.000", peak="1.020", stop_loss_price="0.975", lines={},
                     sys_risk_at_open=True, closed_at="2026-12-17T11:00:00+08:00",
                     book=dict(realized="200.00", lots=[], fills=[
                         dict(order_id="octop-red:159613.SZ:BUY", action="BUY", quantity=10000,
                              amount="10000.00", fee="5.00", raw_price="1.000", at="2026-12-16T14:35:00+08:00"),
                         dict(order_id="octop-red:159613.SZ:EXIT", action="EXIT", quantity=10000,
                              amount="10210.00", fee="5.00", raw_price="1.021", at="2026-12-17T11:00:00+08:00"),
                     ])),
                # Non-red cycle post 2026-12-07 with no follow_cycles / actual_trades match.
                dict(etf="515220.SH", day="2026-12-09", regime="RANGE_ROTATION", sector="kaipanla:801004",
                     cost="1.000", peak="1.010", stop_loss_price="0.975", lines={},
                     sys_risk_at_open=False, closed_at="2026-12-10T10:00:00+08:00",
                     book=dict(realized="-150.00", lots=[], fills=[
                         dict(order_id="octop-nf:515220.SH:BUY", action="BUY", quantity=10000,
                              amount="10000.00", fee="5.00", raw_price="1.000", at="2026-12-09T10:40:00+08:00"),
                         dict(order_id="octop-nf:515220.SH:EXIT", action="EXIT", quantity=10000,
                              amount="9860.00", fee="5.00", raw_price="0.986", at="2026-12-10T10:00:00+08:00"),
                     ])),
            ],
        )
        with self.ledger._connect() as conn, conn.transaction():
            conn.execute("""CREATE TABLE IF NOT EXISTS v22_accounts
                (ns text PRIMARY KEY, config jsonb NOT NULL, body jsonb NOT NULL)""")
            conn.execute("INSERT INTO v22_accounts(ns,config,body) VALUES(%s,'{}',%s)",
                         (self.ns, json.dumps(state)))
            conn.execute("""CREATE TABLE IF NOT EXISTS qmt_live_snapshots
                (ns text NOT NULL, account_alias text NOT NULL, snapshot_at timestamptz NOT NULL,
                 reported_at timestamptz NOT NULL, updated_at timestamptz NOT NULL DEFAULT clock_timestamp(),
                 body jsonb NOT NULL, PRIMARY KEY(ns, account_alias))""")
            conn.execute("""INSERT INTO qmt_live_snapshots(ns,account_alias,snapshot_at,reported_at,body)
                VALUES(%s,'hermes-auto','2026-12-22T15:00:00+08:00','2026-12-22T15:00:00+08:00',%s)""",
                         (self.ns, json.dumps(dict(
                             skipped_cycles={"v22:159613.SZ:2026-12-16": dict(
                                 etf="159613.SZ", reason="SKIP_INTRADAY_SYS_RISK",
                                 skipped_at="2026-12-16T14:35:01+08:00", capital="75000.00")},
                             follow_cycles={"v22:515880.SH:2026-12-14": {}, "v22:159980.SZ:2026-12-16": {}},
                             strategy_positions=[]))))
            conn.execute("INSERT INTO runs VALUES (%s,'{}',NULL,'FROZEN') ON CONFLICT DO NOTHING", (self.ns,))
            conn.execute("""INSERT INTO candidate_rounds(ns,report_id,engine,trade_date,slot,published_at,version,candidates)
                VALUES
                  (%s,'octop-r1','AI','2026-12-16','10:35','2026-12-16T10:38:00+08:00','v1',1),
                  (%s,'octop-r2','AI','2026-12-16','13:05','2026-12-16T13:08:00+08:00','v1',1),
                  (%s,'octop-u1','AI','2026-12-16','10:35','2026-12-16T10:38:00+08:00','v1',1)""",
                         (self.ns, self.ns, self.ns))
            # Candidate rows: one pre-admission unready, one diagnostic demotion.
            conn.execute("""INSERT INTO candidate_scores(ns,report_id,engine,sector_id,etf,trade_date,slot,
                    published_at,phase,selected,queued,demotion,reference_price,features)
                VALUES
                  (%s,'octop-r1','AI','kaipanla:801001','159819.SZ','2026-12-16','10:35',
                   '2026-12-16T10:38:00+08:00','NEW',true,true,'PRIORITY_NOT_GIVEN',1.000,'{}'),
                  (%s,'octop-r2','AI','kaipanla:801001','159819.SZ','2026-12-16','13:05',
                   '2026-12-16T13:08:00+08:00','NEW',true,true,NULL,1.000,'{}'),
                  (%s,'octop-u1','AI','kaipanla:801005','516150.SH','2026-12-16','10:35',
                   '2026-12-16T10:38:00+08:00','NEW',true,false,NULL,1.000,
                   '{"known_exposure":"0.12","mean_amount_cny":"3000000","execution_eligibility":"BLOCKED"}')""",
                         (self.ns, self.ns, self.ns))
            # Indexed TickFlow quote observations for weak-hold block-time lookup.
            conn.execute("""INSERT INTO supplier_market_batches(batch_id,provider,endpoint,scope,collected_at,row_count,body)
                VALUES(%s,'tickflow','quotes','{}','2026-12-17T09:37:00+08:00',2,'{}')""", (self.batch_id,))
            conn.execute("""INSERT INTO supplier_etf_quote_observations(provider,code,observed_at,price_cny,batch_id)
                VALUES
                  ('tickflow','159992.SZ','2026-12-16T10:37:00+08:00',1.000,%s),
                  ('tickflow','159992.SZ','2026-12-17T09:37:00+08:00',1.020,%s),
                  ('tickflow','159980.SZ','2026-12-16T10:37:00+08:00',0.990,%s)
                ON CONFLICT DO NOTHING""", (self.batch_id, self.batch_id, self.batch_id))
            conn.execute("""CREATE TABLE IF NOT EXISTS v22_quotes (
                ns text NOT NULL REFERENCES v22_accounts ON DELETE CASCADE, etf text NOT NULL,
                event_id text NOT NULL, observed_at timestamptz NOT NULL, quote jsonb NOT NULL,
                PRIMARY KEY(ns,event_id,etf))""")
            # The account's own quote at 10:49:55 is fresher than the 10:37 TickFlow observation and carries the book.
            conn.execute("""INSERT INTO v22_quotes(ns,etf,event_id,observed_at,quote)
                VALUES (%s,'159980.SZ','quotes:2026-12-16T10:49:55+08:00:159980.SZ','2026-12-16T10:49:55+08:00',%s)""",
                         (self.ns, json.dumps(dict(price_cny="1.000", ask1_cny="1.001", bid1_cny="0.999",
                                                   observed_at="2026-12-16T10:49:55+08:00"))))
        # Daily bars: 159819 & 516150 hit STOP (-2.5% range floor); 512170 hits TARGET (+3% open); 159207 falls post-exit.
        self.bars.add("2026-12-09", [dict(ts_code="159530.SZ", open=1.02, high=1.03, low=1.01, close=1.025)])
        self.bars.add("2026-12-17", [
            dict(ts_code="159819.SZ", open=0.99, high=1.00, low=0.970, close=0.975),
            dict(ts_code="516150.SH", open=0.99, high=1.00, low=0.970, close=0.975),
            dict(ts_code="512170.SH", open=1.03, high=1.04, low=1.02, close=1.035),
            dict(ts_code="159207.SZ", open=1.19, high=1.20, low=1.16, close=1.17),
            dict(ts_code="159530.SZ", open=1.00, high=1.01, low=0.97, close=0.98),
        ])

    def test_full_read_model_and_http_routes(self):
        self._seed()
        now = datetime(2026, 12, 23, 15, 30, tzinfo=CHINA)
        res = ri.read(self.ledger, DAYS, "start=2026-12-01&end=2026-12-23", now=now)
        by_id = {r["rule_id"]: r for r in res["rules"]}
        self.assertEqual(res["totals"]["catalog_rules"], 32)
        self.assertIn("thresholds", res)
        self.assertEqual(set(res["thresholds"]["regimes"]), {"BEAR_DEFENSE", "RANGE_ROTATION", "BULL_OFFENSE"})

        # Cancelled buy order is NOT double-counted with audit row.
        self.assertEqual(by_id["THIN_BOOK_CANCEL"]["triggers"], 1)
        self.assertEqual(by_id["THIN_BOOK_CANCEL"]["verdict"], "MISSED_PROFIT")
        self.assertEqual(by_id["THIN_BOOK_CANCEL"]["net_impact_cny"], "-325.00")

        # Same-day repeated CHASE_DAY_HIGH triggers 2 times, counts once in net_impact_cny (RANGE floor stop = -2.5%).
        self.assertEqual((by_id["CHASE_DAY_HIGH"]["triggers"], by_id["CHASE_DAY_HIGH"]["unique_targets"]), (2, 1))
        self.assertEqual(by_id["CHASE_DAY_HIGH"]["net_impact_cny"], "290.00")
        self.assertEqual((by_id["CHASE_DAY_HIGH"]["positive_count"], by_id["CHASE_DAY_HIGH"]["decided"]), (1, 1))
        chase_events = [e for e in res["events"] if e["rule_id"] == "CHASE_DAY_HIGH"]
        self.assertEqual(sum(1 for e in chase_events if e["dedup_primary"]), 1)
        self.assertEqual(chase_events[0]["threshold_lines"]["stop"], "0.025")

        # Pre-admission unready + diagnostic demotion excluded from totals.
        self.assertEqual(by_id["PRE_ADMISSION_UNREADY"]["triggers"], 1)
        self.assertEqual(by_id["PRE_ADMISSION_UNREADY"]["verdict"], "AVOIDED_RISK")
        self.assertEqual(by_id["PRIORITY_DEMOTION_UNFILLED"]["triggers"], 1)
        self.assertTrue(by_id["PRIORITY_DEMOTION_UNFILLED"]["diagnostic"])
        non_diag = [e for e in res["events"] if e["rule_id"] != "PRIORITY_DEMOTION_UNFILLED"]
        self.assertEqual(res["totals"]["triggers"], len(non_diag))

        # Overlay early exit: sold at 1.200, T+1 close 1.170 -> avoided 150.00 loss. The 515880.SH half sold at
        # 0.416 is compared with the 0.421 its own base lines got 27 minutes later, not with a later close.
        overlay = {e["etf"]: e for e in res["events"] if e["rule_id"] == "RED_OVERLAY_SELL"}
        self.assertEqual(overlay["159207.SZ"]["rule_impact_cny"], "150.00")
        self.assertEqual((overlay["515880.SH"]["compare_price"], overlay["515880.SH"]["rule_impact_cny"]),
                         ("0.421", "-72.00"))

        # One refused ETF written twice by the same report is a single decision.
        self.assertEqual(by_id["CHASE_DAY_GAIN"]["triggers"], 1)

        # A limit-up cancel could not have been filled; a refusal the account made up for later the same day only
        # costs the price gap (ask 1.001 from the fresher account quote against the 1.005 fill).
        unfilled = next(e for e in res["events"] if e["etf"] == "512480.SH")
        self.assertEqual((unfilled["touch_first"], unfilled["verdict"], unfilled["rule_impact_cny"]),
                         ("UNFILLABLE", "NEUTRAL", "0.00"))
        late = next(e for e in res["events"] if e["etf"] == "159980.SZ")
        self.assertEqual((late["touch_first"], late["ref_price"], late["rule_impact_cny"], late["verdict"]),
                         ("SAME_DAY_BOUGHT", "1.001", "-40.00", "MISSED_PROFIT"))
        # Counts, means and the net amount of a rule all describe the same de-duplicated decisions.
        for rule in res["rules"]:
            self.assertEqual(rule["decided"] + rule["pending_count"], rule["unique_targets"])
        self.assertEqual(res["totals"]["unique_triggers"], res["totals"]["decided"] + res["totals"]["pending_count"])
        self.assertEqual(res["label_version"], ri.EVAL_VERSION)
        self.assertEqual(len(res["categories"]), 5)
        self.assertEqual(
            sum(Decimal(c["attributed_net_impact_cny"]) for c in res["categories"]),
            Decimal(res["totals"]["total_net_impact_cny"]),
        )
        for cat in res["categories"]:
            self.assertIn("net_impact_cny", cat)
            self.assertIn("verdict", cat)
        self.assertEqual(len(res["mechanisms"]), 4)
        self.assertEqual(
            sum(Decimal(m["net_impact_cny"]) for m in res["mechanisms"]),
            Decimal(res["totals"]["total_net_impact_cny"]),
        )
        self.assertEqual(
            Decimal(res["totals"]["early_exit_net_impact_cny"]) + Decimal(res["totals"]["exit_hold_net_impact_cny"]),
            Decimal(res["totals"]["exit_net_impact_cny"]),
        )

        # Weak hold & T+1 lock: block prices 1.000 / 1.020 vs current 1.050 -> kept profit on 2000 shares.
        # Per-rule values stay 100.00 and 60.00, while global exit_hold deduplicates the same (cycle_id, hold_batch).
        self.assertEqual(by_id["T0_LOCK_WEAK_HOLD"]["net_impact_cny"], "100.00")
        self.assertEqual(by_id["WEAK_CONFIRMATION_HOLD"]["net_impact_cny"], "60.00")
        self.assertEqual(res["totals"]["exit_hold_net_impact_cny"], "100.00")
        # Dual-sided gross sums: avoided >= 0, missed <= 0, avoided + missed == net.
        for rule in res["rules"]:
            self.assertEqual(Decimal(rule["avoided_risk_cny"]) + Decimal(rule["missed_profit_cny"]),
                             Decimal(rule["net_impact_cny"]))
            self.assertGreaterEqual(Decimal(rule["avoided_risk_cny"]), Decimal(0))
            self.assertLessEqual(Decimal(rule["missed_profit_cny"]), Decimal(0))
        self.assertEqual(Decimal(res["totals"]["avoided_risk_cny"]) + Decimal(res["totals"]["missed_profit_cny"]),
                         Decimal(res["totals"]["total_net_impact_cny"]))

        # Live skips: red-light scaled 75000/50000 -> profit 300.00 -> missed -300.00;
        # non-red unfollowed includes closed 515220.SH (-150 -> +150) and open 159992.SZ (+195 -> -195).
        self.assertEqual(by_id["RED_LATE_LIVE_SKIP"]["net_impact_cny"], "-300.00")
        red_event = next(e for e in res["events"] if e["rule_id"] == "RED_LATE_LIVE_SKIP")
        self.assertIn("模拟", red_event["detail"])
        self.assertIn("份", red_event["detail"])
        self.assertIn("实盘本金", red_event["detail"])
        self.assertEqual((by_id["LIVE_LINK_AND_FUSE_SKIP"]["triggers"],
                          by_id["LIVE_LINK_AND_FUSE_SKIP"]["net_impact_cny"]), (2, "-45.00"))

        # HTTP route checks via WSGI application.
        from io import BytesIO
        from modules.strategy_hermes.workspace_web import API, application
        app = application(self.ledger, self.token, calendar=tuple(DAYS))

        def call(method, path, query="", auth=True):
            status_box = []
            env = dict(REQUEST_METHOD=method, PATH_INFO=path, QUERY_STRING=query,
                       CONTENT_LENGTH="0", **{"wsgi.input": BytesIO(b"")})
            if auth:
                env["HTTP_AUTHORIZATION"] = "Bearer " + self.token
            body = b"".join(app(env, lambda s, h: status_box.append(int(s.split()[0]))))
            return status_box[0], body

        code, raw = call("GET", API + "/restriction-impacts", "start=2026-12-01&end=2026-12-23")
        self.assertEqual(code, 200, raw)
        self.assertEqual(json.loads(raw)["totals"]["catalog_rules"], 32)
        self.assertEqual(call("GET", API + "/restriction-impacts", "bad=1")[0], 400)
        self.assertEqual(call("GET", API + "/restriction-impacts", auth=False)[0], 401)
        self.assertEqual(call("POST", API + "/restriction-impacts")[0], 404)

    def test_capacity_shadow_pool_caps_budget_and_benchmarks_overflow_against_holdings(self):
        # 50,000 capital in RANGE_ROTATION holding 3 positions of 11,600 each (34,800 used -> 10,200 room
        # below the 45,000 ceiling). The first skipped sector gets 9,000; remaining room is 1,200 (< 5,000),
        # so the second skipped sector becomes a CAPACITY_FULL swap comparison against the 3 holdings.
        def held_pos(etf, sector):
            return dict(day="2026-12-14", regime="RANGE_ROTATION", sector=sector, cost="1.000", peak="1.010",
                        stop_loss_price="0.970", lines={}, book=dict(realized="0.00", lots=[
                            dict(remaining=11600, basis="11600.00")], fills=[
                            dict(order_id=f"octop-h:{etf}:BUY", action="BUY", quantity=11600, amount="11600.00",
                                 fee="0.00", raw_price="1.000", at="2026-12-14T09:40:00+08:00")]))

        state = dict(
            version="hermes_signal_cycle_v2_2", capital="50000.00", cash="15200.00", regime="RANGE_ROTATION",
            parameters={}, last_event_at="2026-12-22T15:00:00+08:00", quotes={}, orders=[], fills=[],
            closed_cycles=[],
            positions={
                "510001.SH": held_pos("510001.SH", "kaipanla:801011"),
                "510002.SH": held_pos("510002.SH", "kaipanla:801012"),
                "510003.SH": held_pos("510003.SH", "kaipanla:801013"),
            },
            audit=[
                dict(event="octop-cap1", etf="510010.SH", reason="SKIP_ACCOUNT_LIMIT", regime="RANGE_ROTATION",
                     published_at="2026-12-15T10:38:00+08:00"),
                dict(event="octop-cap1", etf="510020.SH", reason="SKIP_ACCOUNT_LIMIT", regime="RANGE_ROTATION",
                     published_at="2026-12-15T10:38:00+08:00"),
            ],
        )
        with self.ledger._connect() as conn, conn.transaction():
            conn.execute("""CREATE TABLE IF NOT EXISTS v22_accounts
                (ns text PRIMARY KEY, config jsonb NOT NULL, body jsonb NOT NULL)""")
            conn.execute("INSERT INTO v22_accounts(ns,config,body) VALUES(%s,'{}',%s)",
                         (self.ns, json.dumps(state)))
            conn.execute("INSERT INTO runs VALUES (%s,'{}',NULL,'FROZEN') ON CONFLICT DO NOTHING", (self.ns,))
            conn.execute("""INSERT INTO candidate_rounds(ns,report_id,engine,trade_date,slot,published_at,version,candidates)
                VALUES(%s,'octop-cap1','AI','2026-12-15','10:35','2026-12-15T10:38:00+08:00','v1',2)""", (self.ns,))
            conn.execute("""INSERT INTO candidate_scores(ns,report_id,engine,sector_id,etf,trade_date,slot,
                    published_at,phase,selected,queued,reference_price,features)
                VALUES
                  (%s,'octop-cap1','AI','kaipanla:801021','510010.SH','2026-12-15','10:35',
                   '2026-12-15T10:38:00+08:00','NEW',true,true,1.000,'{}'),
                  (%s,'octop-cap1','AI','kaipanla:801022','510020.SH','2026-12-15','10:35',
                   '2026-12-15T10:38:00+08:00','NEW',true,true,1.000,'{}')""", (self.ns, self.ns))
            conn.execute("""INSERT INTO supplier_market_batches(batch_id,provider,endpoint,scope,collected_at,row_count,body)
                VALUES(%s,'tickflow','quotes','{}','2026-12-15T10:37:00+08:00',3,'{}')""", (self.batch_id,))
            conn.execute("""INSERT INTO supplier_etf_quote_observations(provider,code,observed_at,price_cny,batch_id)
                VALUES
                  ('tickflow','510001.SH','2026-12-15T10:37:00+08:00',1.000,%s),
                  ('tickflow','510002.SH','2026-12-15T10:37:00+08:00',1.000,%s),
                  ('tickflow','510003.SH','2026-12-15T10:37:00+08:00',1.000,%s)
                ON CONFLICT DO NOTHING""", (self.batch_id, self.batch_id, self.batch_id))
        # On 2026-12-16: all 3 holdings rise +1.0%; C1 and C2 both hit STOP (-2.5% range floor).
        self.bars.add("2026-12-16", [
            dict(ts_code="510001.SH", open=1.00, high=1.01, low=1.00, close=1.01),
            dict(ts_code="510002.SH", open=1.00, high=1.01, low=1.00, close=1.01),
            dict(ts_code="510003.SH", open=1.00, high=1.01, low=1.00, close=1.01),
            dict(ts_code="510010.SH", open=0.99, high=1.00, low=0.970, close=0.975),
            dict(ts_code="510020.SH", open=0.99, high=1.00, low=0.970, close=0.975),
        ])
        now = datetime(2026, 12, 23, 15, 30, tzinfo=CHINA)
        res = ri.read(self.ledger, DAYS, "start=2026-12-01&end=2026-12-23", now=now)
        by_etf = {e["etf"]: e for e in res["events"] if e["rule_id"] == "LIMIT_RANGE_ROTATION"}
        c1, c2 = by_etf["510010.SH"], by_etf["510020.SH"]
        # C1 takes 9,000 shadow slot (avoids 2.5% loss = +225.00).
        self.assertEqual((c1["dedup_primary"], c1["budget_or_amount_cny"], c1["rule_impact_cny"]),
                         (True, "9000.00", "225.00"))
        # C2 overflows ceiling -> excess return is -2.5% - (+1%) = -3.5%, swap impact +315.00, not summed.
        self.assertEqual((c2["dedup_primary"], c2["touch_first"], c2["eval_return"], c2["rule_impact_cny"]),
                         (False, "CAPACITY_FULL", "-0.035000", "315.00"))
        rule = next(r for r in res["rules"] if r["rule_id"] == "LIMIT_RANGE_ROTATION")
        self.assertEqual((rule["triggers"], rule["unique_targets"], rule["net_impact_cny"]), (2, 1, "225.00"))
        self.assertEqual(res["totals"]["entry_net_impact_cny"], "225.00")
        # The first candidate occupies the earlier day's slot until the 15:00 close.
        state["audit"].append(dict(event="octop-cap2",etf="510030.SH",reason="SKIP_ACCOUNT_LIMIT",
                                   regime="RANGE_ROTATION",last_price="1.000",
                                   published_at="2026-12-16T10:00:00+08:00"))
        with self.ledger._connect() as conn:
            conn.execute("UPDATE v22_accounts SET body=%s WHERE ns=%s",(json.dumps(state),self.ns))
        full = ri.read(self.ledger,DAYS,"start=2026-12-15&end=2026-12-16",now=now)
        part = ri.read(self.ledger,DAYS,"start=2026-12-16&end=2026-12-16",now=now)
        self.assertEqual(part["events"],[r for r in full["events"] if r["trade_date"]=="2026-12-16"])
        self.assertEqual(len(part["events"]),1)
        self.assertFalse(part["events"][0]["global_primary"])

    def test_causal_thresholds_and_live_connected_badges(self):
        from copy import deepcopy
        from modules.strategy_hermes import ratchet_v22 as exits
        from test_v224_chase_high import V224
        from test_v225_unified_red import V225
        # Future threshold version v2 applied on 2026-12-18 must NOT leak backward to a 2026-12-16 event.
        v1 = deepcopy(exits.PARAMETERS)
        v2 = deepcopy(exits.PARAMETERS)
        v2["RANGE_ROTATION"] = (("0.9", "0.050", "0.080"), *v2["RANGE_ROTATION"][1:])
        param_sets = [
            dict(version=1, status="SUPERSEDED", parameters=v1, effective_date="2026-12-09",
                 applied_at=datetime(2026, 12, 9, 9, 0, tzinfo=CHINA)),
            dict(version=2, status="APPLIED", parameters=v2, effective_date="2026-12-18",
                 applied_at=datetime(2026, 12, 18, 9, 0, tzinfo=CHINA)),
        ]
        state = dict(parameters=v2, parameters_version=2, parameter_history=[
            dict(version=1, applied_at="2026-12-09T09:00:00+08:00"),
            dict(version=2, applied_at="2026-12-18T09:00:00+08:00"),
        ], strategy_revision=deepcopy(V225), revision_history=[
            dict(id=V225["id"], previous=V224["id"], effective_at="2026-12-25T09:00:00+08:00"),
        ], orders=[dict(strategy_revision=deepcopy(V224))])
        ver_16, _, _ = ri._parameters_at(state, param_sets, datetime(2026, 12, 16, 10, 35, tzinfo=CHINA))
        ver_18, _, _ = ri._parameters_at(state, param_sets, datetime(2026, 12, 18, 9, 5, tzinfo=CHINA))
        self.assertEqual((ver_16, ver_18), (1, 2))
        self.assertEqual(ri._revision_at(state, datetime(2026, 12, 24, 14, 5, tzinfo=CHINA))["id"], V224["id"])
        self.assertEqual(ri._revision_at(state, datetime(2026, 12, 25, 9, 5, tzinfo=CHINA))["id"], V225["id"])
        # Under v225, RED_LATE_LIVE_SKIP and PRIORITY_DEMOTION_UNFILLED are NOT_CONNECTED; RED_EARLY_BLOCK is live.
        self.assertFalse(ri._rule_live_status("RED_LATE_LIVE_SKIP", V225)["live_connected"])
        self.assertTrue(ri._rule_live_status("RED_LATE_LIVE_SKIP", V224)["live_connected"])
        self.assertFalse(ri._rule_live_status("PRIORITY_DEMOTION_UNFILLED", V225)["live_connected"])
        self.assertTrue(ri._rule_live_status("RED_EARLY_BLOCK", V225)["live_connected"])
        self.assertIn("v225", ri._rule_live_status("RED_EARLY_BLOCK", V225)["live_status_note"])
        # Holding-day schedule applies v2 causally on 2026-12-18 without touching 2026-12-17.
        days = ["2026-12-16", "2026-12-17", "2026-12-18"]
        sched = ri._holding_day_schedule("2026-12-16", "RANGE_ROTATION", None, "0.10", 1, v1, V224,
                                         state, param_sets, days, lambda _: "RANGE_ROTATION", 3)
        expected_v1 = exits.levels("RANGE_ROTATION", None, "0.10", v1, revision=V224)["stop"]
        expected_v2 = exits.levels("RANGE_ROTATION", None, "0.10", v2, revision=V224)["stop"]
        self.assertEqual((Decimal(sched["2026-12-17"]["lines"]["stop"]), sched["2026-12-17"]["reset_stop"]),
                         (Decimal(expected_v1), False))
        self.assertEqual((Decimal(sched["2026-12-18"]["lines"]["stop"]), sched["2026-12-18"]["reset_stop"]),
                         (Decimal(expected_v2), True))
        # Empty parameter history must not leak latest state.parameters backward when history exists.
        self.assertEqual(ri._parameters_at(dict(parameters=v2, parameters_version=2,
                                                parameter_history=[dict(version=2, applied_at="2026-12-18T09:00:00+08:00")]),
                                           [], datetime(2026, 12, 16, 10, 0, tzinfo=CHINA))[0], 0)

    def test_v7_pdu_filters_secondary_and_caps_global_entry_and_masks_no_cooldown(self):
        # Verify: (1) SECTOR_LOWER_RANK excludes candidate from PRIORITY_DEMOTION_UNFILLED;
        # (2) PRIORITY_DEMOTION_UNFILLED respects regime slot cap per day;
        # (3) STOP_COOLDOWN_TODAY is NOT masked by an earlier SKIP_ACTIVE on the same day.
        state = dict(
            version="hermes_signal_cycle_v2_2", capital="50000.00", cash="50000.00",
            regime="BEAR_DEFENSE", parameters={}, last_event_at="2026-12-22T15:00:00+08:00",
            quotes={}, orders=[], fills=[], positions={}, closed_cycles=[],
            audit=[
                dict(event="octop-d1", etf="510100.SH", reason="SECTOR_LOWER_RANK",
                     published_at="2026-12-16T09:38:00+08:00", last_price="1.000"),
                dict(event="octop-d1", etf="510700.SH", reason="SECTOR_LOWER_RANK",
                     published_at="2026-12-16T09:38:00+08:00", last_price="1.000"),
                dict(event="octop-d1", etf="510800.SH", reason="SECTOR_LOWER_RANK",
                     published_at="2026-12-16T09:38:00+08:00", last_price="1.000"),
                dict(event="octop-d1", etf="510900.SH", reason="SECTOR_LOWER_RANK",
                     published_at="2026-12-16T09:38:00+08:00", last_price="1.000"),
                dict(event="octop-d1", etf="510200.SH", reason="SKIP_ACTIVE",
                     published_at="2026-12-16T09:38:00+08:00", last_price="1.000"),
                dict(event="octop-d2", etf="510200.SH", reason="SKIP_STOPPED_TODAY",
                     published_at="2026-12-16T10:38:00+08:00", last_price="1.000"),
            ],
        )
        with self.ledger._connect() as conn, conn.transaction():
            conn.execute("""CREATE TABLE IF NOT EXISTS v22_accounts
                (ns text PRIMARY KEY, config jsonb NOT NULL, body jsonb NOT NULL)""")
            conn.execute("INSERT INTO v22_accounts(ns,config,body) VALUES(%s,'{}',%s)",
                         (self.ns, json.dumps(state)))
            conn.execute("INSERT INTO runs VALUES (%s,'{}',NULL,'FROZEN') ON CONFLICT DO NOTHING", (self.ns,))
            conn.execute("""INSERT INTO candidate_rounds(ns,report_id,engine,trade_date,slot,published_at,version,candidates)
                VALUES(%s,'octop-d1','AI','2026-12-16','09:35','2026-12-16T09:38:00+08:00','v1',4)""", (self.ns,))
            conn.execute("""INSERT INTO candidate_scores(ns,report_id,engine,sector_id,etf,trade_date,slot,
                    published_at,phase,selected,queued,demotion,reference_price,features)
                VALUES
                  (%s,'octop-d1','AI','kaipanla:801001','510100.SH','2026-12-16','09:35',
                   '2026-12-16T09:38:00+08:00','NEW',true,true,'PRIORITY_NOT_GIVEN',1.000,'{}'),
                  (%s,'octop-d1','AI','kaipanla:801002','510300.SH','2026-12-16','09:35',
                   '2026-12-16T09:38:00+08:00','NEW',true,true,'PRIORITY_NOT_GIVEN',1.000,'{}'),
                  (%s,'octop-d1','AI','kaipanla:801003','510400.SH','2026-12-16','09:35',
                   '2026-12-16T09:38:00+08:00','NEW',true,true,'PRIORITY_NOT_GIVEN',1.000,'{}'),
                  (%s,'octop-d1','AI','kaipanla:801004','510500.SH','2026-12-16','09:35',
                   '2026-12-16T09:38:00+08:00','NEW',true,true,'PRIORITY_NOT_GIVEN',1.000,'{}'),
                  (%s,'octop-d1','AI','kaipanla:801005','510600.SH','2026-12-16','09:35',
                   '2026-12-16T09:38:00+08:00','NEW',true,true,'PRIORITY_NOT_GIVEN',1.000,'{}')""",
                         (self.ns, self.ns, self.ns, self.ns, self.ns))
        # All ETFs rally +3% -> STOP_COOLDOWN_TODAY misses profit and MUST be global_primary.
        self.bars.add("2026-12-17", [
            dict(ts_code=c, open=1.03, high=1.04, low=1.02, close=1.035)
            for c in ("510100.SH", "510200.SH", "510300.SH", "510400.SH", "510500.SH", "510600.SH",
                      "510700.SH", "510800.SH", "510900.SH")
        ])
        now = datetime(2026, 12, 23, 15, 30, tzinfo=CHINA)
        res = ri.read(self.ledger, DAYS, "start=2026-12-16&end=2026-12-16", now=now)
        self.assertEqual(res["label_version"], "restriction-impact-v8")
        pdu = [e for e in res["events"] if e["rule_id"] == "PRIORITY_DEMOTION_UNFILLED"]
        self.assertNotIn("510100.SH", {e["etf"] for e in pdu})
        # RANGE_ROTATION default slot cap is 3 (when no market series is seeded); applies to every ENTRY_BLOCK rule.
        self.assertEqual(sum(1 for e in pdu if e["dedup_primary"]), 3)
        slr = next(r for r in res["rules"] if r["rule_id"] == "SECTOR_LOWER_RANK")
        self.assertEqual((slr["triggers"], slr["unique_targets"]), (4, 3))
        cd = next(e for e in res["events"] if e["rule_id"] == "STOP_COOLDOWN_TODAY")
        sa = next(e for e in res["events"] if e["rule_id"] == "SKIP_ACTIVE_OR_SECTOR")
        self.assertTrue(cd["global_primary"])
        self.assertFalse(sa["global_primary"])
        self.assertLess(Decimal(res["totals"]["missed_profit_cny"]), Decimal(0))
