"""SHM_READER_MODEL v2 against a real shared-memory segment with fake QMT built-ins."""
import datetime as dt
import importlib
import io
import os
import time
import unittest
from contextlib import redirect_stdout
from types import SimpleNamespace

if os.name == "nt":
    from qmt_bridge.shm_publisher import SignalPublisher

# Never touch the live segment "hermes_signal_v2": tests use a PID-scoped section.
TEST_SEG_NAME = "hermes_signal_v2_test_%d" % os.getpid()


class FakeCtx:
    do_back_test = False
    account = "135209072"

    def schedule_run(self, *a, **k):
        pass

    def set_account(self, a):
        pass


@unittest.skipUnless(os.name == "nt", "named shared memory and the QMT model need Windows")
class Model(unittest.TestCase):
    def setUp(self):
        import qmt_bridge.shm_reader_model as m
        self.m = importlib.reload(m)
        self.m.SEG_NAME = TEST_SEG_NAME
        self.calls, self.cancels, self.orders = [], [], []
        self.m.passorder = lambda *a: self.calls.append(a) or 0
        self.m.cancel = lambda *a: self.cancels.append(a) or True
        self.m.can_cancel_order = lambda *a: True
        self.m.get_trade_detail_data = lambda acct, kind, what: self.orders
        self.pub = SignalPublisher(name=TEST_SEG_NAME, epoch=int(time.time()))
        self.addCleanup(self.pub.close)
        self.pub.set_status("ACTIVE", 20000, 10)
        self.out = io.StringIO()
        with redirect_stdout(self.out):
            self.m.init(FakeCtx())      # mounts and aligns
        self.day = dt.date.today().isoformat()
        self.m._in_session = lambda side, now: True
        self.m._cancel_open = lambda now: True

    def tick(self):
        with redirect_stdout(self.out):
            self.m._tick()
        return self.out.getvalue()

    def order(self, sid="H01", side="BUY", qty=1000, px="1.0055", **kw):
        sig = dict(t="ORDER", sid=sid, cid="lf-x", sym="512480.SH", side=side, qty=qty, px=px,
                   exp=int(time.time()) + 20, day=self.day, acct="9072")
        sig.update(kw)
        self.pub.publish(sig)

    def test_order_passes_and_rounds_price(self):
        self.order()
        log = self.tick()
        self.assertEqual(len(self.calls), 1, log)
        op, otype, acct, sym, prtype, px, qty, name, quick, sid, ctx = self.calls[0]
        self.assertEqual((op, otype, acct, sym, prtype, px, qty, quick, sid), (23, 1101, "135209072", "512480.SH", 11, 1.006, 1000, 2, "H01"))
        self.assertIn("HSHM ORDER", log)
        self.order()             # same sid again: ignored
        self.tick()
        self.assertEqual(len(self.calls), 1)

    def test_gates(self):
        cases = [
            (dict(sid="A1", acct="0000"), "ACCOUNT_TAIL"),
            (dict(sid="A2", day="2000-01-01"), "WRONG_DAY"),
            (dict(sid="A3", exp=int(time.time()) - 1), "EXPIRED"),
            (dict(sid="A4", qty=150), "NOT_ROUND_LOT"),
            (dict(sid="A5", qty=30000), "FUSE_NOTIONAL"),
        ]
        for kw, reason in cases:
            self.order(**kw)
        log = self.tick()
        for kw, reason in cases:
            self.assertIn("sid=%s" % kw["sid"], log)
            self.assertIn("reason=%s" % reason, log)
        self.assertEqual(self.calls, [])

    def test_link_and_heartbeat(self):
        self.pub.set_status("EXIT_ONLY", 20000, 10)
        self.order(sid="B1")
        self.order(sid="S1", side="SELL", qty=150)
        log = self.tick()
        self.assertIn("reason=LINK_STATE_2", log)
        self.assertEqual([c[0] for c in self.calls], [24])      # odd-lot sell allowed, buy blocked
        self.pub.set_status("ACTIVE", 20000, 10, now=time.time() - 30)
        self.order(sid="B2")
        self.assertIn("reason=RELAY_HEARTBEAT", self.tick())

    def test_daily_buy_fuse(self):
        self.pub.set_status("ACTIVE", 20000, 2)
        for i in range(3):
            self.order(sid="D%d" % i)
        log = self.tick()
        self.assertEqual(len(self.calls), 2)
        self.assertIn("reason=FUSE_DAILY_BUYS", log)

    def test_cancel_waits_for_order_then_cancels(self):
        self.pub.publish(dict(t="CANCEL", sid="H09", cid="lf-x", exp=0, day=self.day, acct="9072"))
        self.tick()
        self.assertEqual(self.cancels, [])                      # order not visible yet: retry
        self.orders.append(SimpleNamespace(m_strRemark="H09", m_strOrderSysID="S77"))
        log = self.tick()
        self.assertEqual(self.cancels[0][:3], ("S77", "135209072", "STOCK"))
        self.assertIn("HSHM CANCEL", log)

    def test_weekend_session_closed(self):
        import importlib
        m = importlib.reload(self.m)
        self.assertFalse(m._in_session("BUY", dt.datetime(2026, 12, 6, 10, 0)))   # Sunday
        self.assertTrue(m._in_session("BUY", dt.datetime(2026, 12, 7, 10, 0)))    # Monday

    def test_dry_run(self):
        self.m.DRY_RUN = True
        self.order(sid="R1")
        self.assertIn("HSHM DRYRUN", self.tick())
        self.assertEqual(self.calls, [])

    def test_epoch_change_never_replays(self):
        self.order(sid="E1")
        self.pub.close()
        self.pub = SignalPublisher(name=TEST_SEG_NAME, epoch=int(time.time()) + 5)
        self.pub.set_status("ACTIVE", 20000, 10)
        self.order(sid="E2")
        log = self.tick()
        self.assertIn("HSHM ALIGN", log)
        self.assertEqual(self.calls, [])

    def test_cancel_with_direct_sysid_bypasses_broken_order_query(self):
        def broken_query(*a, **k):
            raise AttributeError("'NoneType' object has no attribute 'request_id'")

        self.m.get_trade_detail_data = broken_query
        self.pub.publish(dict(t="CANCEL", sid="H10", cid="lf-x", exp=0, day=self.day, acct="9072"))
        log = self.tick()
        self.assertEqual(self.cancels, [])
        self.assertIn("CANCEL_SKIP", log)
        self.assertIn("QUERY_AttributeError", log)
        # Follow-up CANCEL carrying sysid from HERMES_POS immediately cancels without get_trade_detail_data.
        self.pub.publish(dict(t="CANCEL", sid="H10", cid="lf-x", sysid="36502", exp=0, day=self.day, acct="9072"))
        log = self.tick()
        self.assertEqual(self.cancels, [("36502", "135209072", "STOCK", self.m._CTX)])
        self.assertIn("sysid=36502", log)

    def test_reader_source_is_pure_ascii(self):
        with open(self.m.__file__, "rb") as fp:
            raw = fp.read()
        self.assertTrue(all(b < 128 for b in raw))


if __name__ == "__main__":
    unittest.main()
