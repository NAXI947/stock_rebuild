import json
import tempfile
import unittest
import zlib
from datetime import datetime, timedelta, timezone
from pathlib import Path

from qmt_bridge.live_follow import LiveFollower, LiveLedger
from qmt_bridge.pending_relay import Relay, parse_line
from qmt_bridge.protocol import dump, load
from qmt_bridge.shm_protocol import user_order_id

SH = timezone(timedelta(hours=8))
SCOPE = dict(environment="prod", bridge_mode="live", account_alias="hermes-auto")


def at(h, m, s=0, day=7):
    return datetime(2026, 12, day, h, m, s, tzinfo=SH)


class DirFiles:
    """The SFTP chroot seen from Windows, backed by the server's queue directory."""

    def __init__(self, root):
        self.root = Path(root)

    def list(self, queue):
        d = self.root / queue
        return sorted(n for n in (p.name for p in d.iterdir()) if n.endswith(".json") and not n.startswith(".")) \
            if d.is_dir() else []

    def read(self, queue, name):
        return (self.root / queue / name).read_bytes()

    def publish(self, queue, name, raw):
        assert queue in ("receipts", "heartbeat")
        d = self.root / queue
        d.mkdir(exist_ok=True)
        (d / name).write_bytes(raw)

    def remove(self, queue, name):
        assert queue == "heartbeat"
        p = self.root / queue / name
        if p.exists():
            p.unlink()


class Pub:
    def __init__(self):
        self.signals, self.status = [], None

    def publish(self, sig):
        self.signals.append(sig)
        return len(self.signals)

    def set_status(self, link, max_order, max_buys, now=None):
        self.status = (link, max_order, max_buys)


class Tail:
    def __init__(self):
        self.lines = []

    def read(self, now):
        out, self.lines = self.lines, []
        return out


def frame_line(frame):
    body = json.dumps(frame, separators=(",", ":"))
    return "HERMES_POS_SNAP_BEGIN %08x %s HERMES_POS_SNAP_END" % (zlib.crc32(body.encode()) & 0xFFFFFFFF, body)


class Store:
    def __init__(self, positions, now_fn=None):
        self.positions = positions
        self.now_fn = now_fn

    def target_positions(self):
        return {"metadata": {"report_id": "r1"}, "positions": self.positions}

    def intraday_risk(self):
        # A fresh NORMAL intraday-risk light (OCTOP v2.2.1); the live follower fails closed without one.
        now = self.now_fn()
        return dict(trade_date=now.date().isoformat(), state="NORMAL", evaluated_at=now.isoformat())


class Harness(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        for d in ("pending", "control", "receipts", "heartbeat", "snapshot/close"):
            (self.root / d).mkdir(parents=True, exist_ok=True)
        self.now = at(10, 0)
        self.link = self.root / "link.json"
        self.set_link("ACTIVE")
        self.pub, self.tail = Pub(), Tail()
        self.relay = Relay(dict(SCOPE, account_tail="9072", link_file=str(self.link), qmt_log_dir=str(self.root),
                                log_dir=str(self.root / "logs")),
                           DirFiles(self.root), self.pub, self.root / "relay.sqlite",
                           now_fn=lambda: self.now, log_tail=self.tail)
        self.addCleanup(self.relay.db.close)
        self.positions = []
        self.ledger = LiveLedger(self.root / "live.sqlite")
        self.addCleanup(self.ledger.close)
        self.server = LiveFollower(dict(SCOPE, trigger_boundary="full_auto", live_start_at=at(9, 0).isoformat(),
                                        queue_root=str(self.root), account_tail="9072",
                                        actual_snapshot_path=str(self.root / "snapshot" / "latest.json")),
                                   Store(self.positions, lambda: self.now), self.ledger, now_fn=lambda: self.now)
        self.frame = dict(seq=1, at=self.now.isoformat(), account_tail="9072", total_asset="100000",
                          cash_available="100000", statuses=dict(ACCOUNT="OK", POSITION="OK", ORDER="OK", DEAL="OK"),
                          positions=[], orders=[], deals=[])

    def set_link(self, state):
        self.link.write_text(json.dumps(dict(state=state)), encoding="utf-8")

    def qmt(self, *lines):
        self.tail.lines.extend(lines)

    def snapshot(self):
        doc = dict(self.frame, snapshot_at=self.now.isoformat())
        (self.root / "snapshot" / "latest.json").write_text(json.dumps(doc), encoding="utf-8")

    def tick(self, seconds=1):
        self.now += timedelta(seconds=seconds)
        self.frame["at"] = self.now.isoformat()
        self.qmt("HSHM ALIVE ver=HSHM-2.0.0 epoch=1 seq=0 dry=0 proto=2", frame_line(self.frame))
        self.snapshot()
        self.relay.last_hb = 0
        r = self.relay.step()
        s = self.server.run_pass()
        return r, s

    def receipts(self):
        return [load(p.read_bytes()) for p in sorted((self.root / "receipts_archive").glob("*.json"))]


class EndToEnd(Harness):
    def test_buy_timeout_cancel_partial(self):
        self.tick()       # heartbeat out
        self.positions.append({"id": "v22:512480.SH:2026-12-07", "etf": "512480.SH", "status": "OPEN",
                               "opened_at": at(9, 59).isoformat(), "valuation": {"price_cny": "1.000"},
                               "book": {"fills": [dict(action="BUY", quantity=10000, raw_price="1.000")],
                                        "lots": [{"remaining": 10000}]}})
        _, s = self.tick()
        self.assertEqual(len(s["emitted"]), 1, s)
        pid = s["emitted"][0]
        sid = user_order_id(pid)
        self.tick()       # relay pulls and publishes
        order = [x for x in self.pub.signals if x["t"] == "ORDER"][0]
        self.assertEqual((order["sid"], order["side"], order["qty"], order["px"]), (sid, "BUY", 20000, "1.005"))
        self.qmt("HSHM ORDER px=1.005 qty=20000 rc=0 side=BUY sid=%s sym=512480.SH" % sid)
        self.frame["orders"] = [dict(sysid="S1", remark=sid, symbol="512480.SH", side="BUY", status=50, volume=20000,
                                     traded=0, price="1.005")]
        self.tick()
        self.assertIsNotNone(self.ledger.db.execute("select submitted_at from parent").fetchone()[0])
        self.tick(11)    # buy timeout -> server CANCEL
        self.tick()      # relay forwards the cancel
        self.assertTrue(any(x["t"] == "CANCEL" and x["sid"] == sid for x in self.pub.signals))
        self.frame["orders"][0].update(status=53, traded=3000)
        self.frame["deals"] = [dict(id="T1", sysid="S1", remark=sid, symbol="512480.SH", side="BUY", quantity=3000,
                                    price="1.004", amount="3012", day="20261207", time="100012", fees_cny="5")]
        self.tick()
        self.tick()
        final = [r for r in self.receipts() if r["is_final"]]
        self.assertEqual([(r["status"], r["filled_shares"], r["fee_cny"]) for r in final],
                         [("PARTIAL_CANCELLED", 3000, "5.00")])
        cyc = self.ledger.cycles()["v22:512480.SH:2026-12-07"]
        self.assertEqual((cyc["owned"], cyc["buy_done"]), (3000, 1))
        self.assertEqual(len([x for x in self.pub.signals if x["t"] == "ORDER"]), 1)

    def test_exit_only_blocks_buys_at_relay(self):
        self.tick()
        self.set_link("EXIT_ONLY")
        self.positions.append({"id": "v22:512480.SH:2026-12-07", "etf": "512480.SH", "status": "OPEN",
                               "opened_at": at(9, 59).isoformat(), "valuation": {},
                               "book": {"fills": [dict(action="BUY", quantity=10000, raw_price="1.000")],
                                        "lots": [{"remaining": 10000}]}})
        _, s = self.tick()
        self.assertEqual(s["emitted"], [])
        self.assertEqual(self.pub.status[0], "EXIT_ONLY")


class RelayUnit(Harness):
    def put_parent(self, side="BUY", qty=1000, px="1.005", expire_s=30, pid="lf-0123456789abcdef0123"):
        msg = dict(SCOPE, schema_version="qmt_bridge_v2", created_at=self.now.isoformat(), signal_at=self.now.isoformat(),
                   expire_at=(self.now + timedelta(seconds=expire_s)).isoformat(), trade_date="2026-12-07",
                   client_order_id=pid, source_order_id="hermes:x", cycle_id="c-x", position_version=0,
                   symbol="512480.SH", reason_code="HERMES_AUTO", side=side, target_shares=qty, ref_price="1.000",
                   action_type="OPEN_BUY", urgency="NORMAL", sell_ratio=None, min_sell_price=None, limit_price=px,
                   max_buy_price=px, target_amount_cny="99999")
        (self.root / "pending" / (pid + ".json")).write_bytes(dump(msg))
        return pid

    def last_receipt(self):
        names = sorted((self.root / "receipts").glob("*.json"), key=lambda p: p.stat().st_mtime_ns)
        return load(names[-1].read_bytes())

    def test_expiry_requires_current_successful_queries(self):
        pid = self.put_parent()
        self.tick()
        for statuses in ({"ORDER": "ERROR", "DEAL": "ERROR"}, {"ORDER": "OK"}, {"DEAL": "OK"}):
            self.frame["statuses"] = statuses
            self.tick(32)
            self.assertFalse(self.relay._parent(pid)["final"])
        self.frame["statuses"] = dict(ORDER="OK", DEAL="OK")
        self.tick()
        self.assertEqual(self.relay._parent(pid)["reason"], "QMT_NO_ORDER")

    def test_control_attempt_budget_restart_and_late_cancel_ack(self):
        pid = self.put_parent()
        self.tick()
        self.frame["orders"] = [dict(sysid="S9", remark=user_order_id(pid), status=50, volume=1000, traded=0)]
        ctl = dict(SCOPE, schema_version="qmt_bridge_v2", control_id="cx-1", control_type="CANCEL",
                   client_order_id=pid, created_at=self.now.isoformat(), trade_date="2026-12-07")
        (self.root / "control" / "cx-1.json").write_bytes(dump(ctl))
        self.tick()
        self.frame["orders"][0]["status"] = 51
        self.tick(21)
        self.frame["orders"][0]["status"] = 50
        self.frame["statuses"]["ORDER"] = "ERROR"
        self.tick()
        self.assertEqual(len(self.pub.signals), 2)
        self.frame["statuses"]["ORDER"] = "OK"
        self.tick()
        self.relay.db.close()
        self.relay = Relay(self.relay.cfg, DirFiles(self.root), self.pub, self.root / "relay.sqlite",
                           now_fn=lambda: self.now, log_tail=self.tail)
        self.addCleanup(self.relay.db.close)
        self.frame["orders"][0]["status"] = 55
        self.tick(20)
        self.tick(20)
        self.tick(20)
        self.assertEqual([m["cancel_attempt"] for m in self.pub.signals if m["t"] == "CANCEL"], [0, 1, 2])
        self.assertIn("CANCEL_ATTEMPTS_EXHAUSTED", self.relay.chain.path(self.now).read_text(encoding="utf8"))
        self.frame["orders"][0].update(status=54, msg="cancelled")
        self.tick()
        self.assertEqual(self.relay._parent(pid)["reason"], "SERVER_CANCEL")

    def test_model_offline_rejects(self):
        self.put_parent()
        self.relay.step()
        r = self.last_receipt()
        self.assertEqual((r["status"], r["reason_code"]), ("REJECTED", "QMT_MODEL_OFFLINE"))
        self.assertEqual(self.pub.signals, [])

    def test_local_fuse(self):
        self.put_parent(qty=40000)    # 40,200 > 100000 * 0.26
        self.qmt("HSHM ALIVE dry=0", frame_line(self.frame))
        self.relay.step()
        self.assertEqual(self.last_receipt()["reason_code"], "LOCAL_FUSE_NOTIONAL")

    def test_cancel_before_send_and_no_republish(self):
        pid = self.put_parent()
        ctl = dict(SCOPE, schema_version="qmt_bridge_v2", control_id="cx-1", control_type="CANCEL",
                   client_order_id=pid, created_at=self.now.isoformat(), trade_date="2026-12-07")
        (self.root / "control" / "cx-1.json").write_bytes(dump(ctl))
        self.qmt("HSHM ALIVE dry=0", frame_line(self.frame))
        self.relay.step()
        self.assertEqual(self.last_receipt()["status"], "CANCELLED")
        self.assertEqual(self.pub.signals, [])
        self.relay.step()
        self.assertEqual(self.pub.signals, [])

    def test_dry_run_model_reports_rejected(self):
        pid = self.put_parent()
        self.qmt("HSHM ALIVE dry=1", frame_line(self.frame))
        self.relay.step()
        self.qmt("HSHM DRYRUN px=1.005 qty=1000 side=BUY sid=%s sym=512480.SH" % user_order_id(pid))
        self.relay.step()
        self.assertEqual(self.last_receipt()["reason_code"], "QMT_DRY_RUN")

    def test_filled(self):
        pid = self.put_parent()
        sid = user_order_id(pid)
        self.qmt("HSHM ALIVE dry=0", frame_line(self.frame))
        self.relay.step()
        self.frame["orders"] = [dict(sysid="S9", remark=sid, status=56, volume=1000, traded=1000)]
        self.frame["deals"] = [dict(id="T9", remark=sid, quantity=600, price="1.003", day="20261207", time="100001"),
                               dict(id="T10", remark=sid, quantity=400, price="1.004", day="20261207", time="100002")]
        self.qmt("HSHM ORDER rc=0 sid=%s" % sid, frame_line(self.frame))
        self.relay.step()
        r = self.last_receipt()
        self.assertEqual((r["status"], r["filled_shares"], r["filled_amount_cny"]), ("FILLED", 1000, "1003.40"))

    def test_heartbeat_rotation(self):
        for _ in range(8):
            self.relay.last_hb = 0
            self.relay.step()
        self.assertEqual(len(list((self.root / "heartbeat").glob("hb_*.json"))), 5)

    def test_heartbeat_continues_after_server_sequence(self):
        (self.root / "heartbeat" / "hb_41.json").write_bytes(b"{}")      # left by the old PC
        self.relay.last_hb = 0
        self.relay.step()
        self.assertTrue((self.root / "heartbeat" / "hb_42.json").exists())
        doc = load((self.root / "heartbeat" / "hb_42.json").read_bytes())
        self.assertTrue(doc["state_source"].startswith("relay-"))

    def test_two_order_models_block(self):
        self.put_parent()
        self.qmt("2026-12-07 10:00:00 reqid = 0D:\\XTQMT\\python\\SHM_READER_MODEL_ACTION.py_00030044, output = HSHM ALIVE dry=0",
                 "2026-12-07 10:00:00 reqid = 0D:\\XTQMT\\python\\SHM_READER_MODEL_TEST.py_00030045, output = HSHM ALIVE dry=1",
                 frame_line(self.frame))
        status = self.relay.step()
        self.assertEqual(self.last_receipt()["reason_code"], "QMT_MULTIPLE_ORDER_MODELS")
        self.assertEqual(status["models"], ["SHM_READER_MODEL_ACTION", "SHM_READER_MODEL_TEST"])
        self.assertEqual(self.pub.signals, [])

    def test_server_status_shown(self):
        (self.root / "status").mkdir(exist_ok=True)
        (self.root / "status" / "live_follow.json").write_text(json.dumps(dict(can_trade=False, blocked=["NO_STRATEGY_TARGETS"])), encoding="utf-8")
        self.relay.last_hb = 0
        status = self.relay.step()
        self.assertEqual(status["server"]["blocked"], ["NO_STRATEGY_TARGETS"])

    def test_order_chain_log(self):
        pid = self.put_parent()
        sid = user_order_id(pid)
        self.qmt("HSHM ALIVE dry=0", frame_line(self.frame))
        self.relay.step()
        self.qmt("x reqid = 0D:\\XTQMT\\python\\SHM_READER_MODEL_ACTION.py_0001, output = HSHM ORDER rc=0 sid=%s" % sid)
        self.relay.step()
        text = self.relay.chain.path().read_text(encoding="utf-8")
        for kind in ("LINK_STATE", "RECV_ORDER", "PUBLISH_ORDER", "QMT_ORDER", "RECEIPT", "RECEIPT_SENT"):
            self.assertIn(kind, text)
        self.assertIn("cid=" + pid, text)
        self.assertIn("model=SHM_READER_MODEL_ACTION", text)

    def test_old_log_lines_do_not_count_as_alive(self):
        old = (self.now - timedelta(minutes=30)).strftime("%Y-%m-%d %H:%M:%S")
        fresh = self.now.strftime("%Y-%m-%d %H:%M:%S")
        self.qmt(old + ",1 reqid = 0D:\\XTQMT\\python\\SHM_READER_MODEL_TEST.py_01, output = HSHM ALIVE dry=1",
                 fresh + ",1 reqid = 0D:\\XTQMT\\python\\SHM_READER_MODEL_ACTION.py_02, output = HSHM INIT dry=0",
                 "HSHM ALIVE dry=0",                 # continuation line: inherits ACTION and its time
                 frame_line(self.frame))
        status = self.relay.step()
        self.assertEqual(status["models"], ["SHM_READER_MODEL_ACTION"])
        self.assertTrue(status["model_alive"])
        self.assertFalse(status["model_dry"])

    def test_parse_cancel_skip_and_followup_sysid_cancel(self):
        self.assertEqual(
            parse_line("2026-12-11 09:30:12 HSHM CANCEL_SKIP reason=QUERY_AttributeError sid=H1"),
            ("HSHM", "CANCEL_SKIP", {"reason": "QUERY_AttributeError", "sid": "H1"}),
        )
        pid = self.put_parent()
        sid = user_order_id(pid)
        self.qmt("HSHM ALIVE dry=0", frame_line(self.frame))
        self.relay.step()
        ctl = dict(SCOPE, schema_version="qmt_bridge_v2", control_id="cx-1", control_type="CANCEL",
                   client_order_id=pid, created_at=self.now.isoformat(), trade_date="2026-12-07")
        (self.root / "control" / "cx-1.json").write_bytes(dump(ctl))
        self.relay.step()
        cancels = [x for x in self.pub.signals if x["t"] == "CANCEL"]
        self.assertEqual(len(cancels), 1)
        self.assertNotIn("sysid", cancels[0])
        # Once HERMES_POS reports sysid, relay sends a follow-up CANCEL carrying sysid.
        self.frame["orders"] = [dict(sysid="36502", remark=sid, status=50, volume=1000, traded=0)]
        self.qmt("HSHM ALIVE dry=0", frame_line(self.frame))
        self.relay.step()
        cancels = [x for x in self.pub.signals if x["t"] == "CANCEL"]
        self.assertEqual(len(cancels), 2)
        self.assertEqual(cancels[1]["sysid"], "36502")

    def test_external_cancel_marks_receipt_and_locks_follower(self):
        self.tick()
        self.positions.append({"id": "v22:512480.SH:2026-12-07", "etf": "512480.SH", "status": "OPEN",
                               "opened_at": at(9, 59).isoformat(), "valuation": {"price_cny": "1.000"},
                               "book": {"fills": [dict(action="BUY", quantity=10000, raw_price="1.000")],
                                        "lots": [{"remaining": 10000}]}})
        _, s = self.tick()
        pid = s["emitted"][0]
        sid = user_order_id(pid)
        self.tick()
        self.qmt("HSHM ORDER px=1.005 qty=20000 rc=0 side=BUY sid=%s sym=512480.SH" % sid)
        # Broker reports status=54 CANCELLED with NO server control file -> external manual cancel.
        self.frame["orders"] = [dict(sysid="S1", remark=sid, symbol="512480.SH", side="BUY", status=54,
                                     volume=20000, traded=0, price="1.005")]
        self.tick()
        self.tick()
        final = [r for r in self.receipts() if r["is_final"]]
        self.assertEqual(final[-1]["reason_code"], "EXTERNAL_CANCEL")
        locks = self.ledger.manual_locks("2026-12-07")
        self.assertIn("v22:512480.SH:2026-12-07", locks)
        self.assertEqual(self.ledger.cycles()["v22:512480.SH:2026-12-07"]["buy_done"], 1)
        self.tick()
        self.assertEqual(len([x for x in self.pub.signals if x["t"] == "ORDER"]), 1)

    def test_write_status_tolerates_windows_permission_error(self):
        from unittest.mock import patch
        from qmt_bridge.pending_relay import _write_status

        path = self.root / "status_lock.json"
        with patch("qmt_bridge.pending_relay.os.replace", side_effect=PermissionError("locked")), \
                patch("qmt_bridge.pending_relay.time.sleep"):
            _write_status(path, {"ok": True})
        self.assertEqual(list(self.root.glob("status_lock.json.tmp.*")), [])

    def test_parse_line(self):
        self.assertEqual(parse_line("x HSHM REJECT reason=EXPIRED sid=H1"), ("HSHM", "REJECT", dict(reason="EXPIRED", sid="H1")))

    def test_cancel_pending_cross_end_timing_and_tranche_caps(self):
        from test_live_follow import sim

        cases = (
            (44, 53, 3000, False, "SERVER_CANCEL", [10000], False),
            (45, 53, 3000, False, "SERVER_CANCEL", [10000], False),
            (46, 53, 3000, False, "EXTERNAL_CANCEL", [], True),
            (54, 53, 3000, False, "EXTERNAL_CANCEL", [], True),
            (54, 53, 3000, True, "SERVER_CANCEL", [10000], False),
            (54, 56, 10000, False, None, [10000], False),
            (54, 54, 0, True, "SERVER_CANCEL", [], False),
        )
        for delay, final_status, qty, allow_retry, expected_reason, expected_sizes, expected_lock in cases:
            with self.subTest(delay=delay, final_status=final_status, qty=qty, allow_retry=allow_retry):
                b = Harness()
                b.setUp()
                try:
                    b.tick()
                    sym = "512480.SH"
                    pos = sim(sym, at(9, 59), 5000, 5000)
                    b.positions.append(pos)
                    _, s = b.tick()
                    pid = s["emitted"][0]
                    sid = user_order_id(pid)
                    b.tick()
                    first = [p for p in b.pub.signals if p["t"] == "ORDER"][0]
                    self.assertEqual(first["qty"], 10000)
                    b.qmt("HSHM ORDER px=1.005 qty=10000 rc=0 side=BUY sid=%s sym=512480.SH" % sid)
                    order = dict(sysid="S1", remark=sid, symbol=sym, side="BUY", status=50,
                                 volume=10000, traded=0, price="1.005")
                    b.frame["orders"] = [order]
                    b.tick()
                    b.tick(11)
                    b.tick()
                    self.assertEqual(len([p for p in b.pub.signals if p["t"] == "CANCEL"]), 1)
                    if not allow_retry:
                        order["status"] = 51
                    pos["book"]["fills"].append(dict(action="BUY", quantity=5000, raw_price="0.985", price="0.985"))
                    pos["book"]["lots"].append(dict(remaining=5000, sellable_from="2026-12-08"))
                    pos.update(latest_buy_price="0.985", tranche_count=2)

                    def sizes():
                        return [row[0] for row in b.ledger.db.execute(
                            "select shares from parent where side='BUY' and attempt=1")]

                    for step in (1, 20, 20):
                        b.tick(step)
                        self.assertEqual(sizes(), [])
                    order.update(status=final_status, traded=qty)
                    if qty:
                        b.frame["deals"] = [dict(id="T1", sysid="S1", remark=sid, symbol=sym, side="BUY",
                                                 quantity=qty, price="1.000", amount=str(qty),
                                                 day="20261207", time="100004", fees_cny="5")]
                    b.tick(delay - 41)
                    b.tick()
                    final = [r for r in b.receipts() if r["is_final"]][0]
                    if expected_reason is not None:
                        self.assertEqual(final["reason_code"], expected_reason)
                    self.assertEqual(sizes(), expected_sizes)
                    self.assertEqual(bool(b.ledger.manual_locks("2026-12-07")), expected_lock)
                finally:
                    b.doCleanups()

    def test_d3b_capped_buy_forwards_exact_px_through_relay(self):
        from test_live_follow import sim
        b = Harness()
        b.setUp()
        try:
            b.tick()
            valid_until = (b.now + timedelta(seconds=20)).isoformat()
            pos = sim("515980.SH", at(9, 59), 5000, 5000, price="0.7460746")
            pos.update(
                raw_buy_price="0.746",
                entry_cap_price="0.746",
                entry_valid_until=valid_until,
                entry_auth={"cap_price": "0.746", "valid_until": valid_until, "current_ask1_cny": "0.745"},
            )
            b.positions.append(pos)
            _, s = b.tick()
            self.assertEqual(len(s["emitted"]), 1, s)
            b.tick()
            order = [x for x in b.pub.signals if x["t"] == "ORDER"][0]
            self.assertEqual((order["sym"], order["side"], order["px"]), ("515980.SH", "BUY", "0.746"))
        finally:
            b.doCleanups()


if __name__ == "__main__":
    unittest.main()
