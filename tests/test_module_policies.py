from copy import deepcopy
from datetime import datetime, timedelta
import os
from unittest import TestCase, skipUnless
from unittest.mock import patch

import test_v22_freeze_rules as freeze
from test_v226_staged_and_stop_recovery import V225,V226
from test_engine_v22 import DAYS
from modules.strategy_hermes import module_policies as mp, strategy_policy as sp, module_supervisor as sup
from modules.strategy_hermes import ratchet_v22 as rules, account_v22 as engine
from modules.strategy_hermes.simulator import CHINA
from modules.strategy_hermes.ledger import fingerprint
from modules.strategy_hermes.stage2.v22_worker import LiveV22Worker


class PolicyMatrix(TestCase):
    def test_matrix(self):
        for rev,mode in [(V225,"LEGACY"),(V226,"V226")]:
            src=sp.defaults(rev)
            frozen=deepcopy(src)
            self.assertEqual(mode,sp.normalize_policy(src,sp.VALIDATOR,rev)["stop_recovery"]["overnight_review_mode"])
            self.assertEqual(src,frozen)
        v2=sp.normalize_policy(None,"P0",V226)
        v2["staged_entry"]["tranche_ratios"]=["0.30","0.70"]
        self.assertEqual(sp.validate(v2),v2)
        for ratios in (["0.29","0.71"],["0.4","0.3","0.3"],["0.5","0.49"]):
            v2["staged_entry"]["tranche_ratios"]=ratios
            self.assertRaises(sp.Error,sp.validate,v2)
        self.assertTrue(sp.pending_buy(dict(positions={"x":{"add_budget":"1000"}})))
        self.assertFalse(sp.pending_buy(dict(positions={"x":{"add_budget":"0.00"}})))

    def test_legacy_disabled_and_delayed_review(self):
        pos=dict(cost="10",strategy_revision=V225,stop_loss_price="9.90",cancelled_stop=False)
        order=dict(action="EXIT",reason="STOP_LOSS_HIT",trigger_price="9.90")
        for mode,clock,expected in [("V226","09:41","WAIT"),("LEGACY","09:41","FILL"),
                                    ("LEGACY","09:31","WAIT"),("DISABLED","09:31","FILL")]:
            cfg=dict(V226["stop_recovery"],overnight_review_mode=mode)
            rev=dict(V226,stop_recovery=cfg)
            q=dict(price_cny="9.95",prev_close="10",observed_at="2026-12-29T"+clock+":00+08:00")
            self.assertEqual(expected,rules.overnight(order,pos,q,None,account_revision=rev))

    def test_switches_override_revision_without_mutating_it(self):
        p=sp.normalize_policy(None,"P0",V226)
        p["priority_guard"]["enabled"]=False
        p["staged_entry"]["enabled"]=False
        a=engine.account("50000",strategy_revision=V226)
        sp.apply_policy(a,dict(policy=p,version=1,sha256=fingerprint(p)),DAYS[0]+"T09:00:00+08:00")
        self.assertIsNone(engine._v226_priority_block(a,{},dict(demotion="CARRIER_DIVERGENT"),True))
        self.assertFalse(engine._rule(a,"staged_entry")["enabled"])
        self.assertEqual(a["strategy_revision"],V226)


@skipUnless(os.environ.get("STAGE2_TEST_ENV_FILE"),"requires isolated PostgreSQL")
class Modules(TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ,STK_PEN_ENABLED="false",STK_PEN_SAMPLING="false",
            STK_DUAL_MODE="off",STK_DUAL_EXPERIMENT="baseline",ENABLE_QQ_PUSH="false",HERMES_NEWS_DISCOVERY="shadow"))
        freeze.V221Switch.setUp(self)
        self.store=freeze.V221Switch.account(self,V226)
        self.ledger.module_managed=True
        self.ready={k:True for k in mp.KEYS}
        self.now=datetime.now(CHINA)
        self.days=[(self.now+timedelta(days=i)).date().isoformat() for i in range(4)]
        self.worker=sup.ManagedLaneSupervisor(self.ledger,self.ready,lambda now:self.days,lambda:False)
        self.worker.owner=self.enterContext(self.ledger._connect())
        self.restart()

    def restart(self):
        with self.ledger._connect() as c,c.transaction():
            sup.bootstrap(c,self.ns,self.ready,self.worker.boot)

    def clean(self):
        with self.ledger._connect() as c:
            for t in ("module_late_results","module_runtime_receipts","module_runtime_policies","module_lane_state",
                      "module_bootstrap","round_news_policy","round_tasks","stk_dual_accounts","strategy_policies",
                      "strategy_journal","strategy_shadows"):
                c.execute(f"DELETE FROM {t} WHERE ns=%s",(self.ns,))
        freeze.V221Switch.clean(self)

    def call(self,action="read",body=None,now=None):
        return mp.handle(self.ledger,self.days,action,body or {},now or self.now)

    def change(self,key,cfg,now=None):
        body=dict(module_key=key,config=cfg)
        preview=self.call("preview",body,now)
        body.update(preview_id=preview["preview_id"],reason="test")
        result=self.call("schedule",body,now)
        self.assertEqual(result,self.call("schedule",body,now))
        return result

    def test_pen_frame_drain_and_off(self):
        on=dict(enabled=True,sampling=True,fixed=True,exit_replay=False)
        off=dict(on,enabled=False,sampling=False,fixed=False)
        dual=dict(mode="paper",experiment="baseline")
        self.assertRaisesRegex(mp.Error,"DUAL_REQUIRES",self.change,mp.DUAL,dual)
        self.change(mp.PEN,on)
        self.worker.poll(self.now)
        at=self.now.replace(hour=8,minute=40)
        self.change(mp.DUAL,dual,at)
        self.worker.poll(self.now.replace(hour=9),self.days)
        self.assertRaisesRegex(mp.Error,"DUAL_REQUIRES",self.change,mp.PEN,off)
        with self.worker.work(mp.PEN) as frozen:
            self.assertTrue(frozen)
            self.change(mp.DUAL,dict(dual,mode="drain"))
            with self.ledger._connect() as c,c.transaction():
                self.assertEqual(mp.frame_mode(c,self.ns,frozen),"drain")
            self.worker.poll(self.now)
            self.assertEqual(self.call()["modules"][mp.DUAL]["lane_state"],"DRAINING")
        self.worker.poll(self.now)
        self.change(mp.DUAL,dict(dual,mode="off"))
        self.worker.poll(self.now)
        self.change(mp.PEN,off)
        self.worker.poll(self.now)
        self.assertEqual(self.call()["modules"][mp.PEN]["lane_state"],"STOPPED")

    def test_failed_delivery_restart_and_stale_ack(self):
        self.change(mp.QQ,dict(enabled=True))
        self.worker.boot="next"
        self.restart()
        self.worker.poll(self.now)
        with self.ledger._connect() as c:
            for target in ("octop","redis"):
                c.execute("""INSERT INTO outbox(ns,report_id,event_key,target,payload) VALUES(%s,'job','k',%s,'{}')""",
                          (self.ns,target))
        with self.worker.work(mp.QQ) as claim:
            self.assertTrue(claim)
            self.change(mp.QQ,dict(enabled=False))
            self.worker.poll(self.now+timedelta(seconds=91))
            current=self.call()["modules"][mp.QQ]
            self.assertEqual(current["lane_state"],"DRAINING_STUCK")
            row=current["history"][0]
            self.assertEqual(row["status"],"ACK_FAILED")
            with self.ledger._connect() as c,c.transaction():
                mp.lock(c,self.ns)
                self.assertFalse(sup.complete(c,self.ns,mp.QQ,row,self.worker.boot,"STOPPED"))
            self.assertRaisesRegex(mp.Error,"IN_PROGRESS",self.change,mp.QQ,dict(enabled=False))
        self.worker.poll(self.now)
        self.change(mp.QQ,dict(enabled=False))
        self.worker.poll(self.now)
        with self.ledger._connect() as c:
            self.assertEqual(c.execute("SELECT target,state,error_code FROM outbox WHERE ns=%s ORDER BY target",(self.ns,)).fetchall(),
                [("octop","FAILED","SKIPPED_BY_POLICY"),("redis","PENDING",None)])
            self.assertEqual(c.execute("SELECT count(*) FROM module_late_results WHERE ns=%s",(self.ns,)).fetchone()[0],1)

    def test_freeze_defer_and_cancel(self):
        at=self.now.replace(hour=8,minute=40)
        row=self.change(mp.NEWS,dict(mode="on"),at)
        self.assertRaisesRegex(mp.Error,"POLICY_CUTOFF",self.change,mp.NEWS,dict(mode="off"),at.replace(minute=55))
        with self.ledger._connect() as c,c.transaction():
            self.assertEqual(mp.freeze_news(c,self.ns,self.days[0])["news_mode"],"shadow")
        self.worker.applier.ensure(at.replace(hour=10))
        scheduled=self.call()["modules"][mp.NEWS]["scheduled"]
        self.assertEqual(scheduled["effective_date"],self.days[1])
        self.assertEqual(scheduled["deferred"],"MISSED_FIRST_ROUND_CUTOFF")
        self.call("cancel",dict(module_key=mp.NEWS,version=row["version"]))
        self.worker.applier.ensure((at+timedelta(days=1)).replace(hour=10))
        self.assertEqual(self.call()["modules"][mp.NEWS]["version"],0)

    def test_expired_pending_does_not_allow_second_writer(self):
        self.change(mp.QQ,dict(enabled=True))
        with self.ledger._connect() as c:
            c.execute("""UPDATE module_runtime_policies SET lease_until=now()-interval '1s',attempt_id='old'
                WHERE ns=%s AND status='PENDING_ACK'""",(self.ns,))
        self.assertRaisesRegex(mp.Error,"IN_PROGRESS",self.change,mp.QQ,dict(enabled=True))
        self.worker.poll(self.now)
        self.assertTrue(mp.qq_on(self.ledger))
        self.assertNotEqual(self.call()["modules"][mp.QQ]["receipt"]["attempt_id"],"old")

    def test_ledger_corruption(self):
        with self.ledger._connect() as c:
            for track in ("PURE","FUSED"):
                c.execute("""INSERT INTO stk_dual_accounts VALUES(%s,%s,%s,0,'{"orders":{}}',now())""",
                          (self.ns,mp.VERSION+":baseline",track))
        self.assertRaisesRegex(mp.Error,"DUAL_LEDGER_CORRUPTED",self.call)

    def test_policy_v2_premarket(self):
        now=datetime.fromisoformat(DAYS[0]+"T08:45:00+08:00")
        current=sp.handle(self.ledger,"read",{})["current"]
        current["stop_recovery"]["overnight_review_mode"]="LEGACY"
        body=dict(policy=current)
        preview=sp.handle(self.ledger,"preview",body,now)
        sp.handle(self.ledger,"schedule",dict(body,reason="test",preview_id=preview["preview_id"]),now)
        w=object.__new__(LiveV22Worker)
        w.source,w.store=self.ledger,self.store
        from test_strategy_policy import pre
        w._premarket(pre())
        self.assertEqual(sp.handle(self.ledger,"read",{})["validator"],"etf-policy-2")
        self.assertEqual(self.store.read()["strategy_policy"],current)

    def test_inflight_off_and_late_receipt_after_new_apply(self):
        self.change(mp.PEN,dict(enabled=True,sampling=True,fixed=False,exit_replay=False))
        self.worker.poll(self.now)
        self.change(mp.DUAL,dict(mode="observe",experiment="baseline"))
        self.worker.poll(self.now)
        first=self.call()["modules"][mp.DUAL]["receipt"]
        with self.worker.work(mp.PEN) as frozen:
            self.change(mp.DUAL,dict(mode="off",experiment="baseline"))
            self.worker.poll(self.now)
            with self.ledger._connect() as c,c.transaction():
                self.assertIsNone(mp.frame_mode(c,self.ns,frozen))
            self.assertEqual(self.call()["modules"][mp.DUAL]["version"],1)
        self.worker.poll(self.now)
        with self.ledger._connect() as c,c.transaction():
            mp.lock(c,self.ns)
            self.assertFalse(sup.complete(c,self.ns,mp.DUAL,first,self.worker.boot,"ACTIVE"))
        self.assertEqual(self.call()["modules"][mp.DUAL]["version"],2)

    def test_independent_stock_threshold_and_news_when_pen_off(self):
        d=self.now.replace(hour=8,minute=0)
        from modules.stock_penetration.exit_thresholds import template
        from modules.strategy_hermes.ledger import encode
        with self.ledger._connect() as c:
            c.execute("""INSERT INTO stk_pen_exit_parameter_sets
                (ns,version,status,parameters,sha256,reason,operator,submitted_at,effective_date,preview_id)
                VALUES(%s,1,'SCHEDULED',%s,%s,'test','test',%s,%s,'test')""",
                (self.ns,encode(template()),fingerprint(template()),d,self.days[0]))
        self.addCleanup(self.drop_thresholds)
        self.change(mp.NEWS,dict(mode="on"),d)
        self.worker.applier.ensure(d.replace(hour=9))
        state=self.call()
        self.assertEqual(state["threshold_version"],1)
        self.assertEqual(state["modules"][mp.PEN]["lane_state"],"STOPPED")
        with self.ledger._connect() as c,c.transaction():
            news=mp.freeze_news(c,self.ns,self.days[0])
            self.assertEqual(news,dict(news_policy_version=1,news_mode="on"))
            self.assertEqual(mp.freeze_news(c,self.ns,self.days[0]),news)

    def drop_thresholds(self):
        with self.ledger._connect() as c:
            c.execute("DELETE FROM stk_pen_exit_parameter_sets WHERE ns=%s",(self.ns,))

    def test_switches_never_reseed_on_restart_or_database_error(self):
        with patch.dict(os.environ,ENABLE_QQ_PUSH="true",STK_DUAL_MODE="paper"):
            self.restart()
            self.assertFalse(mp.qq_on(self.ledger))
            self.assertEqual(mp.read_config(self.ledger,mp.DUAL)["mode"],"off")
            with patch.object(self.ledger,"_connect",side_effect=OSError("db unavailable")):
                self.assertRaises(OSError,mp.qq_on,self.ledger,True)
                from threading import Event
                self.assertRaises(OSError,self.worker.applier.tick,Event())
                self.assertTrue(self.worker.degraded)

    def test_observer_only_exposure_blocks_stop(self):
        with self.ledger._connect() as c:
            for track in ("PURE","FUSED"):
                c.execute("""INSERT INTO stk_dual_accounts VALUES(%s,%s,%s,0,
                    '{"positions":{},"orders":{},"observers":{"3.0":{"positions":{"x":{}},"orders":{}}}}',now())""",
                          (self.ns,mp.VERSION+":baseline",track))
        book=self.call()["book"]
        self.assertEqual((book["positions"],book["observer_positions"],book["state"]),(0,2,"EXPOSED"))
        self.assertRaisesRegex(mp.Error,"DUAL_DRAIN_REQUIRED",self.change,mp.DUAL,dict(mode="off",experiment="new"))

    def test_nonempty_ledger_blocks_stop(self):
        with self.ledger._connect() as c:
            for track in ("PURE","FUSED"):
                c.execute("""INSERT INTO stk_dual_accounts VALUES(%s,%s,%s,0,'{"positions":{"x":{}},"orders":{}}',now())""",
                          (self.ns,mp.VERSION+":baseline",track))
        self.assertEqual(self.call()["book"]["positions"],2)
        self.assertRaisesRegex(mp.Error,"DUAL_DRAIN_REQUIRED",self.change,mp.DUAL,dict(mode="off",experiment="new"))
