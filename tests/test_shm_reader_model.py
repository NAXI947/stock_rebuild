"""SHM_READER_MODEL v2 against a real shared-memory segment with fake QMT built-ins."""
import datetime as dt
import importlib
import io
import os
import sys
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


class ContextLifecycleTests(unittest.TestCase):
    """Cross-platform regression tests simulating QMT se_base.dll f_locals frame-walker and ContextInfo lifecycle."""

    def setUp(self):
        import qmt_bridge.shm_reader_model as m
        self.m = importlib.reload(m)
        self.day = dt.date.today().isoformat()
        self.m._in_session = lambda side, now: True
        self.m._cancel_open = lambda now: True
        self.m._mount = lambda: True

        class FakePyContext:
            do_back_test = False
            account = "135209072"

            def __init__(self, alive=True, last_bar=True):
                self.context = SimpleNamespace(request_id="req-live") if alive else None
                self._last_bar = last_bar

            @property
            def request_id(self):
                return self.context.request_id  # raises AttributeError when context is None

            def is_last_bar(self):
                return self._last_bar

            def schedule_run(self, *a, **k):
                pass

            def set_account(self, a):
                pass

        self.FakePyContext = FakePyContext

        def require_live_ctx_in_stack():
            f = sys._getframe(1)
            while f is not None:
                if any(isinstance(v, FakePyContext) and v.context is not None for v in f.f_locals.values()):
                    return
                f = f.f_back
            raise AttributeError("no live __PyContext in f_locals")

        self.calls, self.cancels, self.orders = [], [], []

        def fake_query(acct, kind, what):
            require_live_ctx_in_stack()
            return self.orders

        def fake_can_cancel(sysid, acct, kind):
            require_live_ctx_in_stack()
            return True

        def fake_cancel(sysid, acct, kind, ctx):
            require_live_ctx_in_stack()
            _ = ctx.request_id
            self.cancels.append((sysid, acct, kind, ctx))
            return True

        def fake_passorder(*args):
            require_live_ctx_in_stack()
            _ = args[-1].request_id
            self.calls.append(args)
            return 0

        self.m.get_trade_detail_data = fake_query
        self.m.can_cancel_order = fake_can_cancel
        self.m.cancel = fake_cancel
        self.m.passorder = fake_passorder
        # Fake header reads for _order
        self.m._u32 = lambda off: {
            self.m.HDR_RELAY_HB: int(time.time()),
            self.m.HDR_LINK_STATE: self.m.LINK_ACTIVE,
            self.m.HDR_MAX_ORDER_CNY: 30000,
            self.m.HDR_MAX_DAILY_BUYS: 10,
        }.get(off, 0)

    def test_source_is_pure_ascii_and_version_204(self):
        self.assertEqual(self.m.VERSION, "HSHM-2.0.4")
        with open(self.m.__file__, "rb") as fp:
            raw = fp.read()
        self.assertTrue(all(b < 128 for b in raw))

    def test_cancel_attempt_survives_both_dedup_layers(self):
        ctx = self.FakePyContext(alive=True)
        now = time.time()
        sig = dict(t="CANCEL", sid="H99", sysid="S9", day=self.day, acct="9072")
        for attempt in (0, 0, 1, 1, 2, 2):
            self.m._handle(ctx, dict(sig, cancel_attempt=attempt), now)
            if "H99" in self.m._cancels:
                self.assertTrue(self.m._try_cancel(ctx, "H99", now))
                self.m._cancels.pop("H99")
        self.assertEqual(len(self.cancels), 3)

    def test_temporarily_not_cancellable(self):
        ctx = self.FakePyContext(alive=True)
        now = time.time()
        sig = dict(t="CANCEL", sid="H98", sysid="S9", day=self.day, acct="9072")
        self.m.can_cancel_order = lambda *args: False
        self.m._handle(ctx, sig, now)
        self.assertTrue(self.m._try_cancel(ctx, "H98", now))
        self.assertNotIn("H98", self.m._cancel_done)
        self.m.can_cancel_order = lambda *args: True
        self.m._handle(ctx, dict(sig, cancel_attempt=1), now)
        self.assertTrue(self.m._try_cancel(ctx, "H98", now))
        self.assertEqual(len(self.cancels), 1)

    def test_qmt_frame_walker_and_post_init_invalidated_ctx(self):
        init_ctx = self.FakePyContext(alive=True)
        out = io.StringIO()
        with redirect_stdout(out):
            self.m.ACCOUNT = ""
            # init runs _tick once with empty slot range
            self.m._u32 = lambda off: 2 if off == self.m.HDR_PROTOCOL else 0
            self.m.init(init_ctx)
        # QMT invalidates init()'s wrapper after init() returns!
        init_ctx.context = None
        # Restore header values for order/cancel
        self.m._u32 = lambda off: {
            self.m.HDR_RELAY_HB: int(time.time()),
            self.m.HDR_LINK_STATE: self.m.LINK_ACTIVE,
            self.m.HDR_MAX_ORDER_CNY: 30000,
            self.m.HDR_MAX_DAILY_BUYS: 10,
        }.get(off, 0)
        live_ctx = self.FakePyContext(alive=True)
        now_ts = time.time()
        with redirect_stdout(out):
            self.m._handle(live_ctx, dict(t="ORDER", sid="H21", cid="lf-x", sym="515880.SH", side="BUY",
                                          qty=1000, px="0.400", exp=now_ts + 20, day=self.day, acct="9072"), now_ts)
            # Cancel with direct sysid
            self.m._handle(live_ctx, dict(t="CANCEL", sid="H21", cid="lf-x", sysid="36502",
                                          exp=0, day=self.day, acct="9072"), now_ts)
            self.assertTrue(self.m._try_cancel(live_ctx, "H21", now_ts))
            # Cancel without sysid (exercises _find_order -> get_trade_detail_data with live f_locals ContextInfo)
            self.orders.append(SimpleNamespace(m_strRemark="H22", m_strOrderSysID="36503"))
            self.m._handle(live_ctx, dict(t="CANCEL", sid="H22", cid="lf-y", exp=0, day=self.day, acct="9072"), now_ts)
            self.assertTrue(self.m._try_cancel(live_ctx, "H22", now_ts))
        self.assertEqual(len(self.calls), 1)
        self.assertEqual([c[0] for c in self.cancels], ["36502", "36503"])

    def test_transient_cancel_error_or_false_retries_via_handlebar(self):
        dead_ctx = self.FakePyContext(alive=False)
        live_ctx = self.FakePyContext(alive=True, last_bar=True)
        hist_ctx = self.FakePyContext(alive=True, last_bar=False)
        now_ts = time.time()
        out = io.StringIO()
        with redirect_stdout(out):
            self.m._handle(live_ctx, dict(t="CANCEL", sid="H31", cid="lf-z", sysid="114311",
                                          exp=0, day=self.day, acct="9072"), now_ts)
            # First attempt with dead ctx raises AttributeError -> stays in _cancels, logged once with detail=
            done = self.m._try_cancel(dead_ctx, "H31", now_ts)
            self.assertFalse(done)
            self.assertIn("H31", self.m._cancels)
            # Historical bar is ignored
            self.m.handlebar(hist_ctx)
            self.assertEqual(self.cancels, [])
            # Real-time handlebar retries with live ctx and succeeds!
            self.m._u32 = lambda off: 2 if off == self.m.HDR_PROTOCOL else 0
            self.m._epoch = 0
            self.m.handlebar(live_ctx)
        self.assertEqual([c[0] for c in self.cancels], ["114311"])
        self.assertNotIn("H31", self.m._cancels)
        self.assertIn("detail=", out.getvalue())

        # Also verify cancel() returning False retries and succeeds on next attempt
        attempts = [0]
        def flaky_cancel(sysid, acct, kind, ctx):
            attempts[0] += 1
            return attempts[0] >= 2

        self.m.cancel = flaky_cancel
        with redirect_stdout(out):
            self.m._handle(live_ctx, dict(t="CANCEL", sid="H32", cid="lf-w", sysid="114312",
                                          exp=0, day=self.day, acct="9072"), now_ts)
            self.assertFalse(self.m._try_cancel(live_ctx, "H32", now_ts))
            self.assertTrue(self.m._try_cancel(live_ctx, "H32", now_ts + 1))
        self.assertEqual(attempts[0], 2)
        self.assertIn("CANCEL_FALSE", out.getvalue())
