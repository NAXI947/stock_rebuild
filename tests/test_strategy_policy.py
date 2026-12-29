from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import timedelta
import json
import os
from unittest import TestCase,skipUnless
from unittest.mock import patch

import test_v22_freeze_rules as freeze
from test_engine_v22 import DAYS,event,quote,Calendar
from test_v225_unified_red import V225,report
from modules.strategy_hermes import strategy_policy as sp, policy_simulations as jobs, policy_events
from modules.strategy_hermes import exit_thresholds, account_v22 as engine, risk_v22
from modules.strategy_hermes.simulator import moment
from modules.strategy_hermes.stage2.v22_replay import apply
from modules.strategy_hermes.stage2.v22_worker import LiveV22Worker
from modules.strategy_hermes.ledger import fingerprint

REG="RANGE_ROTATION"


def change(policy):
    return dict(policy=policy,version=1,sha256=fingerprint(policy))


def pre():
    return event("premarket",0,"09:00:00",regime=REG)


class Engine(TestCase):
    def test_missing_evidence_does_not_turn_into_stock_pnl(self):
        from modules.strategy_hermes.rule_dimensions import pending_reason
        row = dict(asset_type="STOCK", verdict="PENDING", rule_id="STK_QUOTE_STALE_OR_INVALID",
                   mechanism="ENTRY_BLOCK", reason="STOCK_ETF_SKEW_EXCEEDED")
        self.assertEqual(pending_reason(row), "QUOTE_SKEW")
        self.assertEqual(pending_reason(dict(row,reason="STOCK_QUOTE_MISSING")), "QUOTE_MISSING")
        row.update(rule_id="STK_ADV5_LIQUIDITY", ref_price="10", t1_return="0.15")
        self.assertEqual(pending_reason(row), "NO_STOCK_TRADE")
        self.assertEqual(pending_reason(dict(row,asset_type="ETF")), "OBSERVATION")
        self.assertIsNone(pending_reason(dict(row,verdict="NEUTRAL")))

    def test_feature_rollout(self):
        with patch.dict(os.environ,{"APP_ENV":"production"},clear=True):
            self.assertTrue(sp.enabled("RULE_DIMENSIONS"))
            self.assertTrue(sp.enabled("STRATEGY_POLICY"))
            self.assertTrue(sp.enabled("POLICY_SIMULATIONS"))
            os.environ.update(ENABLE_STRATEGY_POLICY="true",ENABLE_POLICY_SIMULATIONS="false",ENABLE_RULE_DIMENSIONS="false")
            self.assertTrue(sp.enabled("STRATEGY_POLICY"))
            self.assertFalse(sp.enabled("RULE_DIMENSIONS"))
            self.assertFalse(sp.enabled("POLICY_SIMULATIONS"))

    def test_independent_rule_intervals_and_shadow_baseline(self):
        from modules.strategy_hermes.rule_dimensions import rule_intervals
        state=engine.account("50000",strategy_revision=V225)
        policy=sp.defaults(V225)
        for i,(field,value) in enumerate([("range_ma20",False),("red_overlay",False),("range_ma20",True)],1):
            policy[field]=value
            sp.apply_policy(state,dict(change(deepcopy(policy)),version=i),event("premarket",i,"09:00:00")["at"])
            if i==2:
                self.assertEqual(policy_events.baseline(state,"range_ma20")[0],0)
        self.assertEqual(policy_events.baseline(state,"range_ma20")[2:],(False,True))
        rows=rule_intervals(state,[],dict.fromkeys(DAYS,REG))
        self.assertEqual([(r["version"],r["sessions"],r["lifecycle_state"]) for r in rows
                          if r["rule_id"]=="RANGE_NON_BULLISH_DAILY"],
                         [(0,1,"ACTIVE"),(1,2,"EXITED_SHADOW"),(3,1,"ACTIVE")])
        self.assertTrue(all(r["daily_cny"] is None for r in rows))

    def test_mismatch_suppresses_portfolio_results(self):
        opening=dict(body=engine.account("50000",strategy_revision=V225),calendar=DAYS)
        spec=dict(policy=sp.defaults(V225),mode="PORTFOLIO",start=DAYS[0],end=DAYS[0])
        result=jobs.replay(opening,[(pre(),"mismatched")],spec)
        self.assertEqual(result["gaps"],["BASELINE_MISMATCH"])
        self.assertEqual(result["failed_event"],pre()["id"])
        self.assertNotIn("candidate",result)
        e=report(regime=REG,slot="09:35")
        e["choices"][0]["daily_trend"]=dict(status="UNAVAILABLE")
        result=jobs.replay(opening,[(pre(),None),(e,None)],spec)
        self.assertIn("MISSING_FACTS",result["gaps"])

    def test_no_quotes_after_report_is_not_complete(self):
        opening=dict(body=engine.account("50000",strategy_revision=V225),calendar=DAYS)
        spec=dict(policy=sp.defaults(V225),mode="PORTFOLIO",start=DAYS[0],end=DAYS[0])
        stream=[pre(),report(regime=REG,slot="09:35"),event("cutoff",0,"14:55:00")]
        result=jobs.replay(opening,[(e,None) for e in stream],spec)
        self.assertEqual(result["coverage"],"PARTIAL")
        self.assertIn("NO_ORDER_QUOTES",result["gaps"])
        self.assertNotIn("delta",result)
        stream.insert(2,quote())
        result=jobs.replay(opening,[(e,None) for e in stream],spec)
        self.assertEqual(result["coverage"],"COMPLETE")
        self.assertEqual(result["delta"]["net_change"],"0.00")
        self.assertGreater(result["baseline"]["period_fills"],0)

    def test_policy_field_types_and_bounds(self):
        original = sp.defaults(V225)
        self.assertEqual(sp.validate(original),original)
        for k,x in [("slots",False),("slots",9),("total","NaN"),("single","Infinity"),("total","0.1")]:
            value=deepcopy(original)
            value["caps"][REG][k]=x
            with self.assertRaises(sp.Error):
                sp.validate(value)
        with self.assertRaises(sp.Error):
            sp.validate(dict(original,red_buy=True))

    def test_default_decisions_and_frozen_entry(self):
        a,b=[engine.account("50000",strategy_revision=V225) for _ in range(2)]
        cal=Calendar(DAYS)
        for state,opening in [(a,pre()),(b,dict(pre(),strategy_policy=change(sp.defaults(V225))))]:
            for e in (opening,report(4,regime=REG,slot="09:35"),quote()):
                apply(state,deepcopy(e),cal)
        self.assertEqual(a["cash"],b["cash"])
        self.assertEqual([(o["state"],o["budget"]) for o in a["orders"]],
                         [(o["state"],o["budget"]) for o in b["orders"]])
        self.assertNotIn("policy_version",a)
        self.assertEqual(b["positions"]["510001.SH"]["policy_version"],1)
        self.assertEqual(b["orders"][0]["strategy_policy"],sp.defaults(V225))

    def test_apply_once(self):
        state=engine.account("50000",strategy_revision=V225)
        state["positions"]={"test":{}}
        opening=dict(pre(),strategy_policy=change(sp.defaults(V225)),exit_parameters=dict(
              version=1,parameters=engine.exits.PARAMETERS,sha256="sha"))
        with patch.object(engine.exits,"reprice") as normal,patch.object(engine.exits,"apply_parameters") as reset:
            risk_v22.premarket(state,opening)
            normal.assert_not_called()
            reset.assert_called_once()
            self.assertEqual((state["regime"],state["policy_version"]),(REG,1))
            risk_v22.premarket(state,pre())
            normal.assert_called_once()
            reset.assert_called_once()

    def test_replay_release_and_tighten(self):
        opening=dict(body=engine.account("50000",strategy_revision=V225),calendar=DAYS)
        for price,limit in [("10.25",None),("10.15","0.010")]:
            e=report(4,regime=REG,slot="09:35")
            e["choices"][-1].update(reference_price=price,day_high=price)
            policy=sp.defaults(V225)
            for col in policy["chase_guard"].values():
                col[REG]=limit
            spec=dict(policy=policy,mode="PORTFOLIO",start=DAYS[0],end=DAYS[0])
            result=jobs.replay(opening,[(x,None) for x in (pre(),e,event("cutoff",0,"14:55:00"))],spec)
            self.assertGreater(result["changed"],0)
            self.assertEqual(result["baseline"]["reserved"],"0")
            self.assertEqual(result["candidate"]["cash"],"50000.00")

    def test_divergent_book_check_ignores_shared_baseline_pending(self):
        from modules.strategy_hermes.policy_simulations import _requires_divergent_book
        ref = engine.account("50000", strategy_revision=V225)
        alt = deepcopy(ref)
        ref["orders"].append(dict(id="o1", etf="510001.SH", action="BUY", state="PENDING", at=pre()["at"]))
        alt["orders"].append(dict(id="o1", etf="510001.SH", action="BUY", state="PENDING", at=pre()["at"]))
        snap = dict(kind="snapshot", at=event("snapshot", 0, "10:40:00")["at"], quotes={}, books={})
        self.assertFalse(_requires_divergent_book(alt, ref, snap))
        alt["orders"].append(dict(id="o2", etf="510002.SH", action="BUY", state="PENDING", at=event("report", 0, "10:35:00")["at"]))
        self.assertTrue(_requires_divergent_book(alt, ref, snap))
        snap["books"]["510002.SH"] = {"ask1_cny": "1.0"}
        self.assertFalse(_requires_divergent_book(alt, ref, snap))


@skipUnless(os.environ.get("STAGE2_TEST_ENV_FILE"),"requires isolated PostgreSQL")
class Store(TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ,ENABLE_STRATEGY_POLICY="true",ENABLE_POLICY_SIMULATIONS="true"))
        freeze.V221Switch.setUp(self)
        self.store=freeze.V221Switch.account(self,V225)
        self.worker=object.__new__(LiveV22Worker)
        self.worker.store,self.worker.source=self.store,self.ledger
        self.now=moment(pre()["at"])-timedelta(minutes=6)
        self.policy=sp.defaults(V225)
        self.policy["range_ma20"]=False
        self.policy["chase_guard"]["max_day_high_gain"][REG]=None
        self.body=dict(policy=self.policy)

    def clean(self):
        with self.ledger._connect() as c:
            for table in ("strategy_policies","strategy_journal","strategy_shadows",
                          "strategy_simulations","exit_parameter_sets"):
                c.execute(f"DELETE FROM {table} WHERE ns=%s",(self.ns,))
        freeze.V221Switch.clean(self)

    def handle(self,action,body=None,now=None):
        return sp.handle(self.ledger,action,body or self.body,now or self.now)

    def schedule(self):
        preview=self.handle("preview")
        args=dict(self.body,reason="test",preview_id=preview["preview_id"])
        return self.handle("schedule",args)

    def test_concurrency_cutoff_expiry_cancel(self):
        args=dict(self.body,reason="test",preview_id=self.handle("preview")["preview_id"])
        with ThreadPoolExecutor(2) as pool:
            same=list(pool.map(lambda _:self.handle("schedule",args),range(2)))
        self.assertEqual(same,[dict(version=1,status="SCHEDULED")]*2)
        with self.assertRaises(sp.Error):
            self.handle("cancel",dict(version=1),self.now+timedelta(minutes=1))
        other=self.handle("preview")
        self.handle("cancel",dict(version=1))
        with self.assertRaises(sp.Error):
            self.handle("schedule",dict(args,preview_id=other["preview_id"]))
        self.assertEqual(self.handle("preview",now=self.now+timedelta(minutes=1))["effective_date"],DAYS[1])

    def test_premarket_atomic_retry(self):
        self.schedule()
        from test_exit_thresholds import table
        exit_thresholds.schedule(self.ledger,table({("BEAR_DEFENSE",0,1):"0.021"}),"test",now=self.now)
        with patch.object(sp,"mark_applied",side_effect=RuntimeError):
            with self.assertRaises(RuntimeError):
                self.worker._premarket(pre())
        self.assertNotIn("policy_version",self.store.read())
        state=self.worker._premarket(pre())
        self.assertEqual((state["policy_version"],state["parameters_version"]),(1,1))
        self.assertEqual(self.worker._premarket(pre()),state)
        self.assertIsNone(self.handle("read")["scheduled"])

    def test_same_morning_switch_then_recover_both_versions(self):
        from test_exit_thresholds import table
        from modules.strategy_hermes.stage2.v22_replay import LiveAccount
        self.schedule()
        exit_thresholds.schedule(self.ledger,table({("BEAR_DEFENSE",0,1):"0.021"}),"test",now=self.now)
        revision = dict(deepcopy(V225),id="v225-20261228")
        self.store.pending_revision = revision
        self.worker._switch_revision(DAYS[0])
        # Replace the in-memory worker store between the two commits.
        self.worker.store = LiveAccount(self.ledger)
        self.worker._switch_revision(DAYS[0])
        self.assertNotIn("policy_version",self.worker.store.read())
        state = self.worker._premarket(pre())
        self.assertEqual((state["strategy_revision"]["id"],state["policy_version"],state["parameters_version"]),
                         ("v225-20261228",1,1))
        with self.ledger._connect() as c:
            rows=c.execute("SELECT kind FROM strategy_journal WHERE ns=%s ORDER BY seq",(self.ns,)).fetchall()
        self.assertEqual(rows,[("strategy_revision",),("premarket",)])

    def test_defer_if_pending_buys_and_never_apply_twice(self):
        self.schedule()
        state=self.store.read()
        state["queue"]=[{"etf":"510001.SH"}]
        with self.ledger._connect() as c,c.transaction():
            self.assertIsNone(sp.due(c,self.ns,DAYS[0],state))
        self.assertEqual(self.handle("read")["scheduled"]["deferred"],"PENDING_BUY")
        self.worker._premarket(pre())
        self.assertEqual(len(self.worker._premarket(pre())["policy_history"]),1)

    def test_shadow_failure_and_journal_replay(self):
        self.schedule()
        self.worker._premarket(pre())
        e=report(regime=REG,slot="09:35")
        e["choices"][0].update(day_high="10.40",daily_trend=dict(status="READY",above=False,slope_nonnegative=False))
        with patch.object(self.store,"_refresh_views",side_effect=RuntimeError):
            with self.assertRaises(RuntimeError):
                self.store.process(e)
        with self.ledger._connect() as c:
            self.assertEqual(c.execute("SELECT count(*) FROM strategy_shadows WHERE ns=%s",(self.ns,)).fetchone()[0],0)
        self.assertEqual(self.store.process(e),self.store.process(e))
        with self.ledger._connect() as c:
            rows=c.execute("SELECT body FROM strategy_shadows WHERE ns=%s",(self.ns,)).fetchall()
            self.assertEqual(len(rows),2)
            item=json.loads(rows[0][0])
            policy_events.save(c,self.ns,e,item)
            with self.assertRaises(ValueError):
                policy_events.save(c,self.ns,e,dict(item,new_decision="X"))
        self.store.process(quote())
        self.store.process(event("cutoff",0,"14:55:00"))
        body=dict(start=DAYS[0],end=DAYS[0],policy=sp.defaults(V225))
        enqueued=jobs.submit(self.ledger,"a",body)
        self.assertEqual(enqueued,jobs.submit(self.ledger,"a",body))
        job,lease=jobs.claim(self.ledger)
        jobs.execute(self.ledger,job,lease)
        result=jobs.status(self.ledger,"a",job)
        self.assertEqual(result["status"],"SUCCEEDED")
        self.assertEqual(result["result"]["gaps"],[])
        self.assertGreater(result["result"]["changed"],0)

    def test_queue_limit_lease_cancel(self):
        for i in range(3):
            body=dict(start=DAYS[0],end=DAYS[i],policy=self.policy)
            jobs.submit(self.ledger,"a",body)
        with self.assertRaises(sp.Error):
            jobs.submit(self.ledger,"b",body)
        job,lease=jobs.claim(self.ledger)
        with self.assertRaises(sp.Error):
            jobs.status(self.ledger,"b",job)
        with self.ledger._connect() as c:
            c.execute("UPDATE strategy_simulations SET lease_until=now() WHERE ns=%s AND id=%s",(self.ns,job))
        self.assertEqual(jobs.claim(self.ledger)[0],job)
        jobs.finish(self.ledger,job,lease,dict(stale=True))
        self.assertEqual(jobs.status(self.ledger,"a",job,cancel=True)["status"],"CANCEL_REQUESTED")
        with self.ledger._connect() as c:
            c.execute("UPDATE strategy_simulations SET lease_until=now() WHERE ns=%s AND id=%s",(self.ns,job))
        jobs.claim(self.ledger)
        self.assertEqual(jobs.status(self.ledger,"a",job)["status"],"CANCELLED")
