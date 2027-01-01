import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from qmt_bridge.live_follow import LiveFollower, LiveLedger, cycle_token, sim_view
from qmt_bridge.protocol import dump, load, validate

SH = timezone(timedelta(hours=8))
SCOPE = dict(environment="prod", bridge_mode="live", account_alias="hermes-auto")


def at(h, m, s=0, day=7):
    return datetime(2026, 12, day, h, m, s, tzinfo=SH)


class Store:
    def __init__(self, positions):
        self.positions = positions
        self.risk = None   # callable returning the snap:hermes:intraday_risk document

    def intraday_risk(self):
        return self.risk() if self.risk else None

    def target_positions(self):
        if self.positions is None:
            return None
        return {"metadata": {"report_id": "r1"}, "positions": self.positions}


def sim(symbol, opened, initial, remaining, *, status="OPEN", price="1.000", key=None, sells=()):
    fills = [dict(action="BUY", quantity=initial, raw_price=price, price=price)]
    for q, px in sells:
        fills.append(dict(action="SELL", quantity=q, raw_price=px, price=px))
    return {"id": key or f"v22:{symbol}:{opened.date().isoformat()}", "etf": symbol, "status": status,
            "opened_at": opened.isoformat(), "book": {"fills": fills, "lots": [{"remaining": remaining}]},
            "valuation": {"price_cny": price}}


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        for d in ("pending", "control", "receipts", "heartbeat", "snapshot/close"):
            (self.root / d).mkdir(parents=True, exist_ok=True)
        self.now = at(10, 0)
        self.positions = []
        self.hb_seq = 0
        self.ledger = LiveLedger(self.root / "live.sqlite")
        self.addCleanup(self.ledger.close)
        self.cfg = dict(SCOPE, trigger_boundary="full_auto", live_start_at=at(9, 0).isoformat(),
                        queue_root=str(self.root), actual_snapshot_path=str(self.root / "snapshot" / "latest.json"),
                        account_tail="9072")
        self.store = Store(self.positions)
        # A fresh NORMAL light by default; risk tests replace it.
        self.light = "NORMAL"
        self.store.risk = lambda: dict(trade_date=self.now.date().isoformat(), state=self.light,
                                       trigger="A" if self.light == "RED" else None,
                                       evaluated_at=(self.now - timedelta(seconds=20)).isoformat())
        self.f = LiveFollower(self.cfg, self.store, self.ledger, now_fn=lambda: self.now)

    # ---- fixtures ----
    def heartbeat(self, state="ACTIVE", when=None, qmt=True):
        self.hb_seq += 1
        when = when or self.now
        doc = dict(SCOPE, schema_version="qmt_bridge_v2", sequence=self.hb_seq, reported_at=when.isoformat(),
                   executor_progress_at=when.isoformat(), account_query_ok=False, qmt_connected=qmt,
                   kill_switch_active=False, position_versions={}, snapshot_at=None, request_link_state=state)
        validate("heartbeat", doc, ("prod", "live", "hermes-auto"))
        (self.root / "heartbeat" / f"hb_{self.hb_seq}.json").write_bytes(dump(doc))

    def snap(self, total="100000", cash="100000", positions=(), when=None, close_day=None):
        doc = dict(snapshot_at=(when or self.now).isoformat(), account_tail="9072",
                   statuses=dict(ACCOUNT="OK", POSITION="OK", ORDER="OK", DEAL="OK"),
                   total_asset=total, cash_available=cash, positions=list(positions))
        path = self.root / "snapshot" / ("close/%s.json" % close_day if close_day else "latest.json")
        path.write_text(json.dumps(doc), encoding="utf-8")

    def receipt(self, parent_id, status, filled=0, rev=None, price="1.000", when=None, reason_code=None):
        par = self.ledger.db.execute("select * from parent where id=?", (parent_id,)).fetchone()
        rev = rev or (par["last_rev"] + 1)
        final = status in ("FILLED", "PARTIAL_CANCELLED", "CANCELLED", "EXPIRED", "REJECTED")
        child_state = status if final else "SUBMITTED"
        fills = []
        if filled:
            fills = [dict(attempt_id="a1", market=par["symbol"][-2:], traded_id="t-" + parent_id[-6:],
                          shares=filled, price=price, amount_cny=str((float(price) * filled)).split(".")[0] + ".00"
                          if float(price) == 1 else "%.2f" % (float(price) * filled), traded_at=(when or self.now).isoformat())]
        amount = sum(float(f["amount_cny"]) for f in fills)
        msg = dict(SCOPE, schema_version="qmt_bridge_v2", client_order_id=parent_id, trade_date=par["trade_date"],
                   symbol=par["symbol"], side=par["side"], event_type="ORDER_STATE", revision=rev, is_final=final,
                   status=status, reason_code=reason_code, requested_shares=par["shares"], filled_shares=filled,
                   filled_amount_cny="%.2f" % amount, filled_avg_price=("%.9f" % (amount / filled)) if filled else None,
                   fee_cny="0.00", fee_source="ESTIMATED",
                   children=[dict(attempt_id="a1", submitted_shares=par["shares"], state=child_state)],
                   fills=fills, reported_at=(when or self.now).isoformat())
        name = validate("receipts", msg, ("prod", "live", "hermes-auto"))
        (self.root / "receipts" / name).write_bytes(dump(msg))

    def pending(self):
        return [load(p.read_bytes()) for p in sorted((self.root / "pending").glob("*.json"))]

    def controls(self):
        return [load(p.read_bytes()) for p in sorted((self.root / "control").glob("*.json"))]

    def go(self, **kw):
        return self.f.run_pass()


class SafetyTests(Base):
    def start(self, t0=False):
        pos = sim("512480.SH", at(9, 40), 1000, 1000)
        if t0:
            pos["book"]["lots"][0]["sellable_from"] = "2026-12-07"
        self.positions.append(pos)
        self.heartbeat()
        self.snap()
        pid = self.go()["emitted"][0]
        self.receipt(pid, "SUBMITTED")
        self.go()
        self.now += timedelta(seconds=11)
        return pid

    def test_dry_run_blocks_new_policy_buy_but_reconciles_existing_receipt(self):
        # Inherited in-flight order in a temporary protocol directory. No broker or relay.
        pid = self.start()
        self.cfg["trigger_boundary"] = "dry_run"
        self.f = LiveFollower(self.cfg, self.store, self.ledger, now_fn=lambda: self.now)
        target = sim("512880.SH", at(9, 41), 1000, 1000)
        target.update(policy_version=1, policy_history=[{"version": 1}])
        self.positions.append(target)
        self.heartbeat()
        self.snap()
        self.assertEqual(len(self.pending()), 1)
        self.receipt(pid, "PARTIAL_CANCELLED", 100, rev=2)
        for _ in range(2):
            result = self.go()
            self.assertEqual(result["emitted"], [])
            self.assertIn("TRIGGER_BOUNDARY:dry_run", result["blocked"])
            self.assertEqual(self.pending(), [])  # Final receipts retire the original instruction.
        row = self.ledger.db.execute("SELECT filled,last_rev,is_final FROM parent WHERE id=?", (pid,)).fetchone()
        self.assertEqual(tuple(row), (100, 2, 1))
        self.assertEqual(self.ledger.db.execute("SELECT sum(owned) FROM live_cycle").fetchone()[0], 100)

    def test_cancel_outbox_recovers_identical_bytes(self):
        from unittest.mock import patch
        pid = self.start()
        with patch.object(self.f, "_atomic_write", side_effect=OSError("disk")):
            self.go()
        raw = self.ledger.db.execute("select raw from cancel_outbox").fetchone()[0]
        self.assertFalse(self.ledger.open_parents()[0]["cancel_sent_at"])
        self.assertEqual(load(raw)["client_order_id"], pid)
        self.f.republish_unsent()
        self.go()
        self.assertEqual(self.controls(), [load(raw)])
        self.assertEqual(self.ledger.db.execute("select count(*) from cancel_outbox").fetchone()[0], 0)

    def test_cancel_retries_next_pass_and_does_not_starve_other_parent(self):
        from unittest.mock import patch
        self.positions.append(sim("512880.SH", at(9, 41), 1000, 1000))
        pid = self.start()
        other = next(p["id"] for p in self.ledger.open_parents() if p["id"] != pid)
        self.receipt(other, "SUBMITTED", when=at(10, 0))
        original = self.f._atomic_write
        def fault(queue, name, raw):
            if queue == "control" and load(raw)["client_order_id"] == pid:
                raise OSError("busy")
            original(queue, name, raw)
        with patch.object(self.f, "_atomic_write", side_effect=fault):
            self.go()
        self.assertEqual([m["client_order_id"] for m in self.controls()], [other])
        self.go()
        self.assertEqual(len(self.controls()), 2)

    def test_redis_outage_does_not_prevent_timeout(self):
        from unittest.mock import Mock
        self.start()
        self.store.target_positions = Mock(side_effect=ConnectionError())
        self.store.intraday_risk = Mock(side_effect=ConnectionError())
        self.assertIn("NO_STRATEGY_TARGETS", self.go()["blocked"])
        self.assertEqual(self.controls()[0]["reason_code"], "TIMEOUT")

    def test_terminal_cannot_reopen(self):
        pid = self.start()
        self.receipt(pid, "FILLED", 2000)
        self.go()
        self.receipt(pid, "SUBMITTED")
        self.go()
        self.assertFalse(self.ledger.open_parents())
        self.assertEqual(self.ledger.owned_by_symbol()["512480.SH"], 2000)
        self.assertTrue(self.ledger.db.execute("select 1 from event where kind='FINAL_STATE_CONFLICT'").fetchone())

    def test_parent_quantity_and_identity(self):
        pid = self.start()
        for key, value in (("requested_shares", 3000), ("side", "SELL"), ("symbol", "512880.SH"),
                           ("trade_date", "2026-12-08")):
            self.receipt(pid, "FILLED", 2000)
            path = next((self.root / "receipts").glob("*.json"))
            msg = load(path.read_bytes())
            msg[key] = value
            if key == "requested_shares":
                msg.update(filled_shares=3000, filled_amount_cny="3000.00")
                msg["children"][0]["submitted_shares"] = 3000
                msg["fills"][0].update(shares=3000, amount_cny="3000.00")
            validate("receipts", msg, self.f.scope)
            path.write_bytes(dump(msg))
            self.go()
            self.assertEqual(self.ledger.open_parents()[0]["filled"], 0)
            self.assertTrue((self.root / "quarantine" / path.name).exists())

    def test_fee_and_invalid_receipt_isolated(self):
        pid = self.start()
        msg = dict(SCOPE, schema_version="qmt_bridge_v2", event_type="FEE_ADJUSTMENT", revision=2,
                   settled_revision=1, fee_source="BROKER", fee_cny="1.00", voucher_id="v", client_order_id=pid,
                   reported_at=self.now.isoformat(), trade_date="2026-12-07")
        folder = self.root / "receipts"
        (folder / validate("receipts", msg, self.f.scope)).write_bytes(dump(msg))
        (folder / "bad.json").write_bytes(b"{}")
        self.receipt(pid, "PARTIAL_FILLED", 500, rev=3)
        self.go()
        self.assertEqual(self.ledger.open_parents()[0]["filled"], 500)
        self.assertEqual(len(self.controls()), 1)
        self.assertEqual(len(list((self.root / "quarantine").glob("*.json"))), 2)

    def test_dirty_active_never_liquidates(self):
        SellTests.own(self)
        for status in ("OPEN", "WAIT_EXIT"):
            for lots in (None, [], [{}], [{"remaining": -1}], [{"remaining": "bad"}], [{"remaining": 0}]):
                self.positions[0]["status"] = status
                self.positions[0]["book"]["lots"] = lots
                self.assertIn("512480.SH: DIRTY_SIM_VIEW", self.go()["blocked"])
                self.assertFalse(self.pending())
        del self.positions[0]["book"]
        self.assertIn("512480.SH: DIRTY_SIM_VIEW", self.go()["blocked"])

    def close_today(self, t0):
        pid = self.start(t0)
        self.receipt(pid, "FILLED", 2000)
        self.positions[0]["status"] = "CLOSED"
        self.positions[0]["book"]["lots"][0]["remaining"] = 0
        self.snap(positions=[dict(symbol="512480.SH", total_shares=2100, sellable_shares=100, market_value="2100")])
        return self.go()

    def test_t1_cannot_borrow_external_shares(self):
        self.assertIn("512480.SH: WAIT_T1", self.close_today(False)["blocked"])
        self.assertFalse(self.pending())

    def test_explicit_t0(self):
        self.close_today(True)
        self.assertEqual(self.pending()[0]["target_shares"], 100)

    def test_pre_upgrade_holding_and_exit_alert_once(self):
        SellTests.own(self)
        self.ledger.db.execute("update live_cycle set sellable_from=null")
        self.f.cfg["force_exit_attempts"] = 1
        self.positions[0]["status"] = "CLOSED"
        self.positions[0]["book"]["lots"][0]["remaining"] = 0
        pid = self.go()["emitted"][0]
        self.receipt(pid, "REJECTED")
        self.go()
        self.go()
        self.assertEqual(self.ledger.db.execute("select count(*) from event where detail like "
                                                "'%EXIT_ATTEMPTS_EXHAUSTED%'").fetchone()[0], 1)

    def test_calendar_skips_holiday_and_does_not_alert(self):
        self.heartbeat()
        self.snap()
        self.positions.append(sim("512480.SH", at(9, 40), 1000, 1000))
        self.store.target_positions = lambda: dict(positions=self.positions, metadata={
            "trading_days": ["2026-12-04", "2026-12-07", "2026-12-09"]})
        self.go()
        self.assertEqual(next(iter(self.ledger.cycles().values()))["sellable_from"], "2026-12-09")
        self.now = at(15, 6, day=8)
        self.go()
        self.assertFalse(self.ledger.db.execute("select 1 from event where detail like "
                                                "'%MISSING_CLOSE_1505%'").fetchone())

    def test_reduction_alert_only_if_target_not_reached(self):
        SellTests.own(self)
        self.positions[0]["book"]["lots"][0]["remaining"] = 5000
        pid = self.go()["emitted"][0]
        self.receipt(pid, "FILLED", 10000)
        self.go()
        self.assertFalse(self.ledger.db.execute("select 1 from event where detail like "
                                                "'%REDUCE_ATTEMPTS_EXHAUSTED%'").fetchone())
        self.positions[0]["book"]["lots"][0]["remaining"] = 2500
        pid = self.go()["emitted"][0]
        self.receipt(pid, "REJECTED")
        self.go()
        self.go()
        self.assertEqual(self.ledger.db.execute("select count(*) from event where detail like "
                                                "'%REDUCE_ATTEMPTS_EXHAUSTED%'").fetchone()[0], 1)

    def test_close_watch_without_heartbeat_and_old_close(self):
        self.now = at(15, 5)
        self.go()
        self.go()
        self.assertEqual(self.ledger.db.execute("select count(*) from event where detail like "
                                                "'%MISSING_CLOSE_1505%'").fetchone()[0], 1)
        self.now = at(10, 0, day=8)
        self.snap(close_day="2026-12-04")
        self.heartbeat()
        self.snap()
        self.go()
        self.assertTrue(self.ledger.db.execute("select 1 from event where detail like "
                                               "'%STALE_CLOSE_SNAPSHOT%'").fetchone())


class BuyTests(Base):
    def test_pre_live_cycle_ignored_and_new_cycle_scaled(self):
        self.positions += [sim("159253.SZ", at(9, 0, day=4), 10700, 10700),       # opened before live start
                           sim("512480.SH", at(9, 40), 10000, 10000, price="1.200")]
        self.heartbeat(); self.snap(total="100000", cash="100000")
        r = self.go()
        orders = self.pending()
        self.assertEqual(len(orders), 1, r)
        o = orders[0]
        self.assertEqual((o["symbol"], o["side"], o["target_shares"]), ("512480.SH", "BUY", 20000))  # k = 2
        self.assertEqual(o["max_buy_price"], "1.206")
        self.assertEqual(o["cycle_id"], cycle_token("v22:512480.SH:2026-12-07"))
        self.assertEqual(self.go()["emitted"], [])   # in flight: no duplicate

    def test_foreign_holdings_reduce_capital_and_are_never_sold(self):
        self.positions.append(sim("512480.SH", at(9, 40), 10000, 10000))
        held = [dict(symbol="159805.SZ", total_shares=20000, sellable_shares=20000, market_value="50000")]
        self.heartbeat(); self.snap(total="100000", cash="50000", positions=held)
        self.go()
        self.assertEqual(self.pending()[0]["target_shares"], 10000)    # capital 50,000 -> k = 1
        self.assertFalse(any(o["symbol"] == "159805.SZ" for o in self.pending()))

    def test_link_gates(self):
        self.positions.append(sim("512480.SH", at(9, 40), 10000, 10000))
        self.snap()
        self.assertIn("LINK:NO_HEARTBEAT", self.go()["blocked"])
        self.heartbeat("EXIT_ONLY")
        self.go()
        self.assertEqual(self.pending(), [])
        self.heartbeat("ACTIVE", when=self.now - timedelta(seconds=40))
        self.assertTrue(any(b.startswith("LINK:") for b in self.go()["blocked"]))
        self.heartbeat("ACTIVE")
        self.go()
        self.assertEqual(len(self.pending()), 1)

    def test_two_pcs_block_new_orders(self):
        self.positions.append(sim("512480.SH", at(9, 40), 10000, 10000))
        self.snap()
        self.heartbeat()
        doc = load((self.root / "heartbeat" / "hb_1.json").read_bytes())
        doc.update(sequence=2, state_source="relay-OTHER")
        (self.root / "heartbeat" / "hb_2.json").write_bytes(dump(doc))
        self.assertTrue(any(b.startswith("LINK:MULTIPLE_PCS") for b in self.go()["blocked"]))
        self.assertEqual(self.pending(), [])

    def test_server_status_published_for_windows(self):
        self.snap()
        self.go()
        doc = json.loads((self.root / "status" / "live_follow.json").read_text(encoding="utf-8"))
        self.assertFalse(doc["can_trade"])
        self.assertIn("LINK:NO_HEARTBEAT", doc["blocked"])
        self.positions.append(sim("512480.SH", at(9, 40), 10000, 10000))
        self.heartbeat()
        self.go()
        doc = json.loads((self.root / "status" / "live_follow.json").read_text(encoding="utf-8"))
        self.assertTrue(doc["can_trade"])
        self.assertEqual(doc["emitted"], 1)

    def test_server_chain_log(self):
        self.f = LiveFollower(dict(self.cfg, chain_log_dir=str(self.root / "logs")), self.store, self.ledger,
                              now_fn=lambda: self.now)
        self.positions.append(sim("512480.SH", at(9, 40), 10000, 10000))
        self.snap()
        self.go()
        self.heartbeat()
        self.go()
        text = (self.root / "logs" / "order_chain_20261207.log").read_text(encoding="utf-8")
        for kind in ("SERVER_GATE", "PC_LINK", "DAY_BASIS", "EMIT"):
            self.assertIn(kind, text)
        self.assertIn("cid=lf-", text)

    def test_weekend_sends_nothing(self):
        self.now = datetime(2026, 12, 6, 10, 0, tzinfo=SH)          # Sunday
        self.positions.append(sim("512480.SH", self.now - timedelta(minutes=5), 10000, 10000))
        self.heartbeat(); self.snap()
        self.go()
        self.assertEqual(self.pending(), [])

    def test_zero_asset_and_missing_targets_block(self):
        self.positions.append(sim("512480.SH", at(9, 40), 10000, 10000))
        self.heartbeat(); self.snap(total="0", cash="0")
        self.assertIn("ZERO_ASSET_SNAPSHOT", self.go()["blocked"])
        self.store.positions = None
        self.snap()
        self.assertIn("NO_STRATEGY_TARGETS", self.go()["blocked"])
        self.assertEqual(self.pending(), [])

    def test_opening_check_blocks_buys(self):
        self.snap(total="100000", close_day="2026-12-04")
        self.positions.append(sim("512480.SH", at(9, 40), 10000, 10000))
        self.heartbeat(); self.snap(total="80000", cash="80000")
        r = self.go()
        self.assertIn("OPENING_CHECK:ASSET_DEVIATION", r["blocked"])
        self.assertEqual(self.pending(), [])

    def test_capital_from_close_snapshot(self):
        self.snap(total="60000", cash="60000", close_day="2026-12-04")
        self.positions.append(sim("512480.SH", at(9, 40), 10000, 10000))
        self.heartbeat(); self.snap(total="61000", cash="61000")
        self.go()
        self.assertEqual(self.pending()[0]["target_shares"], 12000)   # k = 60000/50000

    def test_single_fuse_rejects_instead_of_trimming(self):
        self.positions.append(sim("512480.SH", at(9, 40), 20000, 20000))   # 40% of sim capital: a fault
        self.heartbeat(); self.snap()
        self.assertIn("512480.SH: FUSE_SINGLE_CAP", self.go()["blocked"])
        self.assertEqual(self.pending(), [])

    def test_cash_limits_quantity(self):
        self.positions.append(sim("512480.SH", at(9, 40), 10000, 10000))
        self.heartbeat(); self.snap(total="100000", cash="5000")
        self.go()
        self.assertEqual(self.pending()[0]["target_shares"], 4900)

    def test_buy_timeout_cancel_and_no_rebuy(self):
        self.positions.append(sim("512480.SH", at(9, 40), 10000, 10000))
        self.heartbeat(); self.snap()
        self.go()
        pid = self.pending()[0]["client_order_id"]
        self.receipt(pid, "SUBMITTED")
        self.go()
        self.assertEqual(self.controls(), [])
        self.now += timedelta(seconds=11)
        self.heartbeat(); self.snap()
        r = self.go()
        self.assertEqual(len(r["cancels"]), 1)
        c = self.controls()[0]
        self.assertEqual((c["client_order_id"], c["reason_code"]), (pid, "TIMEOUT"))
        self.receipt(pid, "PARTIAL_CANCELLED", filled=3000)
        self.now += timedelta(seconds=2)
        self.heartbeat(); self.snap()
        self.go()
        cyc = self.ledger.cycles()["v22:512480.SH:2026-12-07"]
        self.assertEqual((cyc["owned"], cyc["buy_done"]), (3000, 1))
        self.assertEqual(self.ledger.db.execute("select count(*) from parent").fetchone()[0], 1)   # never re-bought
        self.assertTrue((self.root / "pending_archive" / (pid + ".json")).exists())

    def test_strategy_withdrawn_buy_is_cancelled(self):
        self.positions.append(sim("512480.SH", at(9, 40), 10000, 10000))
        self.heartbeat(); self.snap()
        self.go()
        self.positions[0]["status"] = "CLOSED"
        self.positions[0]["book"]["lots"][0]["remaining"] = 0
        r = self.go()
        self.assertEqual(self.controls()[0]["reason_code"], "STRATEGY_WITHDRAWN")


class SellTests(Base):
    def own(self, shares=20000):
        self.positions.append(sim("512480.SH", at(9, 40), 10000, 10000))
        self.heartbeat(); self.snap()
        self.go()
        pid = self.pending()[0]["client_order_id"]
        self.receipt(pid, "FILLED", filled=shares)
        self.go()
        (self.root / "pending" / (pid + ".json")).unlink(missing_ok=True)
        self.now = at(9, 45, day=8)
        held = [dict(symbol="512480.SH", total_shares=shares + 5000, sellable_shares=shares + 5000, market_value="25000")]
        self.heartbeat(); self.snap(total="100000", cash="80000", positions=held)
        return held

    def test_reduce_sells_owned_fraction_once_per_day(self):
        held = self.own()
        self.positions[0]["book"]["lots"][0]["remaining"] = 5000      # sim halved
        self.go()
        o = self.pending()[0]
        self.assertEqual((o["side"], o["action_type"], o["target_shares"], o["urgency"]), ("SELL", "REDUCE_TO", 10000, "NORMAL"))
        self.receipt(o["client_order_id"], "SUBMITTED")
        self.now += timedelta(seconds=9)
        self.heartbeat(); self.snap(positions=held)
        self.go()
        self.receipt(o["client_order_id"], "CANCELLED")
        self.now += timedelta(seconds=1)
        self.heartbeat(); self.snap(positions=held)
        r = self.go()
        self.assertIn("512480.SH: NORMAL_SELL_DONE_TODAY", r["blocked"])

    def test_exit_sells_only_owned_and_retries_with_live_step_down(self):
        held = self.own()
        self.positions[0]["status"] = "CLOSED"
        self.positions[0]["book"]["lots"][0]["remaining"] = 0
        self.positions[0]["book"]["fills"].append(dict(action="SELL", quantity=10000, raw_price="1.100", price="1.100"))
        self.go()
        first = self.pending()[0]
        self.assertEqual((first["action_type"], first["urgency"], first["target_shares"]), ("CLOSE_ALL", "FORCE_EXIT", 20000))
        # min(live_px=1.000, sim_px=1.100) * 0.980 = 0.980
        self.assertEqual(first["min_sell_price"], "0.980")
        # Server issues TIMEOUT cancel after 8s, then receives PARTIAL_CANCELLED -> allowed to retry.
        self.receipt(first["client_order_id"], "SUBMITTED")
        self.now += timedelta(seconds=9)
        self.heartbeat(); self.snap(positions=held)
        self.go()
        self.assertEqual(len(self.controls()), 1)
        self.receipt(first["client_order_id"], "PARTIAL_CANCELLED", filled=5000)
        (self.root / "pending" / (first["client_order_id"] + ".json")).unlink(missing_ok=True)
        # Market drops further; live snapshot shows 0.960/share and unfrozen remaining 15000.
        held[0].update(total_shares=20000, sellable_shares=20000, market_value="19200")
        self.now += timedelta(seconds=1)
        self.heartbeat(); self.snap(positions=held)
        self.go()
        second = self.pending()[0]
        # retry_step=1 -> floor ratio 0.980 - 0.005 = 0.975; 0.960 * 0.975 = 0.936
        self.assertEqual((second["target_shares"], second["min_sell_price"]), (15000, "0.936"))

    def test_wait_exit_waits_until_simulator_closes(self):
        held = self.own()
        self.positions[0]["status"] = "WAIT_EXIT"
        self.positions[0]["book"]["lots"][0]["remaining"] = 10000
        r = self.go()
        self.assertIn("512480.SH: SIM_WAIT_EXIT", r["blocked"])
        self.assertEqual(self.pending(), [])
        self.positions[0]["status"] = "CLOSED"
        self.positions[0]["book"]["lots"][0]["remaining"] = 0
        self.positions[0]["book"]["fills"].append(dict(action="SELL", quantity=10000, raw_price="1.000", price="1.000"))
        self.now += timedelta(seconds=1)
        self.heartbeat(); self.snap(positions=held)
        self.go()
        self.assertEqual(len(self.pending()), 1)
        self.assertEqual(self.pending()[0]["action_type"], "CLOSE_ALL")

    def test_unfreeze_wait_blocks_100_share_fragment_after_cancel(self):
        # Reproduce 12/11 515880.SH: 20100 total (20000 owned + 100 foreign), stale snapshot still freezes 20000.
        held = self.own(shares=20000)
        held[0].update(total_shares=20100, sellable_shares=20100, frozen_shares=0, market_value="7859.1")
        self.positions[0]["status"] = "CLOSED"
        self.positions[0]["book"]["lots"][0]["remaining"] = 0
        self.positions[0]["book"]["fills"].append(dict(action="SELL", quantity=10000, raw_price="0.410", price="0.410"))
        self.heartbeat(); self.snap(positions=held)
        self.go()
        first = self.pending()[0]
        self.assertEqual(first["target_shares"], 20000)
        self.receipt(first["client_order_id"], "SUBMITTED")
        self.now += timedelta(seconds=9)
        self.heartbeat(); self.snap(positions=held)
        self.go()
        self.assertEqual(len(self.controls()), 1)
        # Cancel completes at t+10s, but snapshot is from t+9s (still shows frozen=20000, sellable=100).
        self.now += timedelta(seconds=1)
        self.receipt(first["client_order_id"], "CANCELLED", when=self.now)
        (self.root / "pending" / (first["client_order_id"] + ".json")).unlink(missing_ok=True)
        held[0].update(total_shares=20100, sellable_shares=100, frozen_shares=20000, market_value="7859.1")
        self.heartbeat(when=self.now)
        self.snap(positions=held, when=self.now - timedelta(seconds=1))
        r = self.go()
        self.assertIn("512480.SH: WAIT_UNFREEZE", r["blocked"])
        self.assertEqual(self.pending(), [])
        # Snapshot refreshes after unfreeze -> emits full 20000 shares at current live price (~0.391).
        self.now += timedelta(seconds=3)
        held[0].update(total_shares=20100, sellable_shares=20100, frozen_shares=0, market_value="7859.1")
        self.heartbeat(when=self.now); self.snap(positions=held, when=self.now)
        r2 = self.go()
        self.assertEqual(len(r2["emitted"]), 1)
        self.assertEqual(self.pending()[0]["target_shares"], 20000)

    def test_manual_app_cancel_locks_symbol_and_external_sell_settles_owned(self):
        held = self.own(shares=20000)
        held[0].update(total_shares=20100, sellable_shares=20100, frozen_shares=0, market_value="7859.1")
        self.positions[0]["status"] = "CLOSED"
        self.positions[0]["book"]["lots"][0]["remaining"] = 0
        self.positions[0]["book"]["fills"].append(dict(action="SELL", quantity=10000, raw_price="0.410", price="0.410"))
        self.heartbeat(); self.snap(positions=held)
        self.go()
        first = self.pending()[0]
        self.receipt(first["client_order_id"], "SUBMITTED")
        self.go()
        # Server sent CANCEL > 45s ago (or never sent): user manually cancelled on broker APP.
        self.now += timedelta(seconds=60)
        self.receipt(first["client_order_id"], "CANCELLED", when=self.now)
        (self.root / "pending" / (first["client_order_id"] + ".json")).unlink(missing_ok=True)
        self.heartbeat(when=self.now); self.snap(positions=held, when=self.now)
        r = self.go()
        self.assertIn("512480.SH: MANUAL_INTERVENTION", r["blocked"])
        self.assertEqual(self.pending(), [])
        # User sells 20000 manually on APP; QMT snapshot carries the deal and leaves 100 foreign shares.
        self.now += timedelta(seconds=5)
        held[0].update(total_shares=100, sellable_shares=100, frozen_shares=0, market_value="39.1")
        deals = [dict(id="APP9001", sysid="999", remark="", symbol="512480.SH", side="SELL",
                      quantity=20000, price="0.391", day=self.now.strftime("%Y%m%d"),
                      time=self.now.strftime("%H%M%S"))]
        doc = dict(snapshot_at=self.now.isoformat(), account_tail="9072",
                   statuses=dict(ACCOUNT="OK", POSITION="OK", ORDER="OK", DEAL="OK"),
                   total_asset="100000", cash_available="99960.9", positions=held, deals=deals)
        (self.root / "snapshot" / "latest.json").write_text(json.dumps(doc), encoding="utf-8")
        self.heartbeat(when=self.now)
        r2 = self.go()
        self.assertEqual(r2["manual_locks"], [])
        self.assertEqual(self.ledger.cycles()["v22:512480.SH:2026-12-07"]["owned"], 0)
        self.assertEqual(self.pending(), [])

    def test_t1_waits(self):
        self.positions.append(sim("512480.SH", at(9, 40), 10000, 10000))
        self.heartbeat(); self.snap()
        self.go()
        pid = self.pending()[0]["client_order_id"]
        self.receipt(pid, "FILLED", filled=20000)
        self.go()
        self.positions[0]["status"] = "CLOSED"
        self.positions[0]["book"]["lots"][0]["remaining"] = 0
        held = [dict(symbol="512480.SH", total_shares=20000, sellable_shares=0, market_value="20000")]
        self.now += timedelta(seconds=5)
        self.heartbeat(); self.snap(positions=held)
        self.assertIn("512480.SH: WAIT_T1", self.go()["blocked"])

    def test_missing_cycle_is_not_sold(self):
        self.own()
        self.positions.clear()
        self.positions.append(sim("515220.SH", at(9, 0, day=1), 100, 0, status="CLOSED"))
        self.assertIn("512480.SH: CYCLE_MISSING", self.go()["blocked"])
        self.assertEqual(self.pending(), [])


class CancelTests(Base):
    def test_stopped_and_sweep_cancel_everything(self):
        self.positions.append(sim("512480.SH", at(9, 40), 10000, 10000))
        self.heartbeat(); self.snap()
        self.go()
        self.heartbeat("STOPPED")
        r = self.go()
        self.assertEqual(self.controls()[0]["reason_code"], "LINK_STOPPED")
        self.assertEqual(r["emitted"], [])

    def test_session_sweep(self):
        self.now = at(14, 54, 40)
        self.positions.append(sim("512480.SH", at(14, 50), 10000, 10000))
        self.heartbeat(); self.snap()
        self.go()
        self.assertEqual(len(self.pending()), 1)
        self.assertLessEqual(self.pending()[0]["expire_at"], at(14, 55).isoformat())
        self.now = at(14, 57, 1)
        self.go()
        self.assertEqual(self.controls()[0]["reason_code"], "SESSION_SWEEP")

    def test_no_receipt_cancel(self):
        self.positions.append(sim("512480.SH", at(9, 40), 10000, 10000))
        self.heartbeat(); self.snap()
        self.go()
        self.now += timedelta(seconds=61)
        self.go()
        self.assertEqual(self.controls()[0]["reason_code"], "NO_RECEIPT")


class ViewTests(unittest.TestCase):
    def test_sim_view(self):
        v = sim_view(sim("512480.SH", at(9, 40), 10000, 5000, sells=[(5000, "1.05")]))
        self.assertEqual((v["initial"], v["remaining"], v["buy_price"], v["sell_price"]), (10000, 5000, "1.000", "1.05"))


if __name__ == "__main__":
    unittest.main()

class SysRiskTests(Base):
    """OCTOP v2.2.1: the intraday systemic-risk light gates live buys only (docs/qmt-live-shm.md)."""

    own = SellTests.own

    def test_red_pauses_buys_and_cancels_in_flight_buy_only(self):
        self.positions.append(sim("512480.SH", at(9, 40), 10000, 10000))
        self.heartbeat(); self.snap()
        self.go()
        pid = self.pending()[0]["client_order_id"]
        self.receipt(pid, "SUBMITTED")
        self.go()
        self.light = "RED"
        self.positions.append(sim("512660.SH", at(9, 50), 10000, 10000))
        self.now += timedelta(seconds=2)
        self.heartbeat(); self.snap()
        r = self.go()
        self.assertEqual([(c["client_order_id"], c["reason_code"]) for c in self.controls()], [(pid, "INTRADAY_SYS_RISK")])
        self.assertIn("BUY:INTRADAY_SYS_RISK", r["blocked"])
        self.assertEqual(len(self.pending()), 1)                       # no new buy for 512660
        status = json.loads((self.root / "status" / "live_follow.json").read_text(encoding="utf-8"))
        self.assertEqual(status["sys_risk"]["state"], "RED")
        kinds = [row[0] for row in self.ledger.db.execute("select kind from event")]
        self.assertIn("SYS_RISK", kinds)
        # The cancelled cycle already has a live_cycle row and is never bought again after the light clears.
        self.receipt(pid, "CANCELLED")
        self.light = "NORMAL"
        self.now += timedelta(seconds=2)
        self.heartbeat(); self.snap()
        self.go()
        bought = {o["symbol"] for o in self.pending()}
        self.assertEqual(self.ledger.db.execute(
            "select count(*) from parent where symbol='512480.SH'").fetchone()[0], 1)
        self.assertIn("512660.SH", bought)                              # cleared: other cycles follow again

    def test_unknown_light_pauses_buys_without_cancelling(self):
        for case, doc in (("missing", None),
                          ("other_day", dict(trade_date="2026-12-06", state="NORMAL")),
                          ("stale", dict(state="NORMAL", age=181))):
            with self.subTest(case=case):
                self.setUp()
                self.positions.append(sim("512480.SH", at(9, 40), 10000, 10000))
                self.heartbeat(); self.snap()
                self.go()
                pid = self.pending()[0]["client_order_id"]
                self.receipt(pid, "SUBMITTED")
                self.go()
                if doc is None:
                    self.store.risk = lambda: None
                else:
                    age = doc.get("age", 10)
                    self.store.risk = lambda doc=doc, age=age: dict(
                        trade_date=doc.get("trade_date", self.now.date().isoformat()), state=doc["state"],
                        evaluated_at=(self.now - timedelta(seconds=age)).isoformat())
                self.positions.append(sim("512660.SH", at(9, 50), 10000, 10000))
                self.now += timedelta(seconds=2)
                self.heartbeat(); self.snap()
                r = self.go()
                self.assertEqual(self.controls(), [])
                self.assertTrue(any(b.startswith("BUY:SYS_RISK_") for b in r["blocked"]), r["blocked"])
                self.assertEqual(len(self.pending()), 1)
                # Recovery the same day buys the cycle opened while the light was unknown (D6 same-day).
                self.store.risk = lambda: dict(trade_date=self.now.date().isoformat(), state="NORMAL",
                                               evaluated_at=self.now.isoformat())
                self.receipt(pid, "FILLED", filled=self.pending()[0]["target_shares"])
                self.now += timedelta(seconds=2)
                self.heartbeat(); self.snap()
                self.go()
                self.assertIn("512660.SH", {o["symbol"] for o in self.pending()})

    def test_data_stale_silent_follows_normally(self):
        self.light = "DATA_STALE_SILENT"
        self.positions.append(sim("512480.SH", at(9, 40), 10000, 10000))
        self.heartbeat(); self.snap()
        r = self.go()
        self.assertEqual(len(self.pending()), 1, r)

    def test_cycle_opened_under_red_is_skipped_permanently(self):
        position = sim("512480.SH", at(9, 40), 10000, 10000)
        position["sys_risk_at_open"] = True
        self.positions.append(position)
        self.heartbeat(); self.snap()
        self.go()
        self.assertEqual(self.pending(), [])
        row = self.ledger.db.execute("select reason from skipped_cycle").fetchone()
        self.assertEqual(row[0], "SKIP_INTRADAY_SYS_RISK")
        self.now += timedelta(minutes=30)
        self.heartbeat(); self.snap()
        self.go()
        self.assertEqual(self.pending(), [])                           # still skipped after the light is NORMAL
        self.positions[0]["book"]["lots"][0]["remaining"] = 0
        self.positions[0]["status"] = "CLOSED"
        self.now += timedelta(seconds=2)
        self.heartbeat(); self.snap()
        self.go()
        self.assertEqual(self.pending(), [])                           # its exit is ignored: nothing owned

    def test_red_keeps_sells_flowing(self):
        held = self.own()
        self.light = "RED"
        self.positions[0]["book"]["lots"][0]["remaining"] = 5000
        self.go()
        o = self.pending()[0]
        self.assertEqual((o["side"], o["action_type"]), ("SELL", "REDUCE_TO"))

    def test_reads_prefixed_physical_key(self):
        from qmt_bridge.live_follow import RedisSnapshotStore

        class Fake:
            def __init__(self):
                self.keys = []

            def get(self, key):
                self.keys.append(key)
                return json.dumps(dict(state="NORMAL"))

        store = RedisSnapshotStore(prefix="stock-v4:test:")
        store._r = Fake()
        self.assertEqual(store.intraday_risk()["state"], "NORMAL")
        self.assertEqual(store._r.keys, ["stock-v4:test:snap:hermes:intraday_risk"])


class StagedAddTests(Base):
    """v226: tranche-2 staged add emits OPEN_BUY attempt=1 and is exempt from normal RED."""

    def test_staged_add_emits_attempt_1_and_exempt_from_normal_red(self):
        self.positions.append(sim("512480.SH", at(9, 41), 5000, 5000))
        self.heartbeat(); self.snap()
        self.go()
        pid0 = self.pending()[0]["client_order_id"]
        self.receipt(pid0, "FILLED", filled=self.pending()[0]["target_shares"])
        self.go()
        self.assertEqual(self.ledger.cycles()["v22:512480.SH:2026-12-07"]["buy_done"], 1)
        self.assertEqual(self.ledger.cycles()["v22:512480.SH:2026-12-07"]["add_done"], 0)

        # Normal RED turns on; simulator fills tranche-2 dip add (initial 5000 -> 10000).
        self.light = "RED"
        self.positions[0]["book"]["fills"].append(dict(action="BUY", quantity=5000, raw_price="0.985", price="0.985"))
        self.positions[0]["book"]["lots"].append(dict(remaining=5000, sellable_from="2026-12-08"))
        self.positions[0]["latest_buy_price"] = "0.985"
        self.positions[0]["tranche_count"] = 2
        self.now += timedelta(minutes=35)
        self.heartbeat(); self.snap()
        r = self.go()
        self.assertEqual(len(self.pending()), 1, r)
        add_order = self.pending()[0]
        self.assertEqual((add_order["action_type"], add_order["target_shares"], add_order["ref_price"]),
                         ("OPEN_BUY", 10000, "0.985"))
        # Normal RED must NOT cancel attempt=1 staged add.
        self.assertEqual(self.controls(), [])
        self.receipt(add_order["client_order_id"], "FILLED", filled=add_order["target_shares"])
        self.go()
        cyc = self.ledger.cycles()["v22:512480.SH:2026-12-07"]
        self.assertEqual((cyc["owned"], cyc["buy_done"], cyc["add_done"]), (20000, 1, 1))

    def _add_tranche2(self, pos, qty=5000, price="0.985"):
        pos["book"]["fills"].append(dict(action="BUY", quantity=qty, raw_price=price, price=price))
        pos["book"]["lots"].append(dict(remaining=qty, sellable_from="2026-12-08"))
        pos.update(latest_buy_price=price, tranche_count=2)

    def _add_shares(self):
        return [r[0] for r in self.ledger.db.execute(
            "select shares from parent where side='BUY' and attempt=1 order by emitted_at")]

    def _reset_state(self):
        self.positions.clear()
        for tbl in ("parent", "live_cycle", "add_intent", "skipped_cycle", "manual_lock", "receipt", "cancel_outbox"):
            self.ledger.db.execute(f"delete from {tbl}")
        self.ledger.db.commit()
        for q in ("pending", "pending_archive", "control", "receipts", "receipts_archive"):
            for f in (self.root / q).glob("*.json"):
                f.unlink()

    def test_zero_base_rejected_or_expired_blocks_orphan_add(self):
        for status in ("REJECTED", "EXPIRED"):
            with self.subTest(status=status):
                self._reset_state()
                self.positions.append(sim("512480.SH", at(9, 41), 5000, 5000))
                self.heartbeat(); self.snap()
                self.go()
                pid0 = self.pending()[0]["client_order_id"]
                self.receipt(pid0, status, filled=0)
                self.go()
                self._add_tranche2(self.positions[0])
                self.now += timedelta(minutes=35)
                self.heartbeat(); self.snap()
                r = self.go()
                self.assertEqual(self._add_shares(), [], status)
                self.assertIn("512480.SH: ADD_SKIP_NO_BASE_POSITION", r["blocked"])
                cyc = self.ledger.cycles()["v22:512480.SH:2026-12-07"]
                self.assertEqual((cyc["owned"], cyc["buy_done"], cyc["add_done"]), (0, 1, 1))
                self.assertEqual(self.ledger.add_intent("v22:512480.SH:2026-12-07")["reason"],
                                 "SKIP_NO_BASE_POSITION")

    def test_partial_base_fill_caps_add_at_independent_authorization(self):
        self.positions.append(sim("512480.SH", at(9, 41), 5000, 5000))
        self.heartbeat(); self.snap()
        self.go()
        pid0 = self.pending()[0]["client_order_id"]
        self.receipt(pid0, "SUBMITTED")
        self.go()
        self.now += timedelta(seconds=11)
        self.heartbeat(); self.snap()
        self.go()
        self.receipt(pid0, "PARTIAL_CANCELLED", filled=3000)
        self.go()
        self._add_tranche2(self.positions[0])
        self.now += timedelta(minutes=35)
        self.heartbeat(); self.snap()
        r = self.go()
        self.assertEqual(self._add_shares(), [10000], r)
        self.assertEqual(self.ledger.add_intent("v22:512480.SH:2026-12-07")["state"], "EMITTED")

    def test_late_initial_sync_with_two_tranches_blocks_merged_buy(self):
        pos = sim("512480.SH", at(9, 41), 5000, 5000)
        self._add_tranche2(pos)
        self.positions.append(pos)
        self.heartbeat(); self.snap()
        r = self.go()
        self.assertEqual(self.pending(), [])
        self.assertIn("512480.SH: MULTI_TRANCHE_SYNC_BLOCKED", r["blocked"])
        self.assertIn("v22:512480.SH:2026-12-07", self.ledger.skipped())

    def test_cancel_pending_waits_for_final_receipt_and_rechecks_once(self):
        self.positions.append(sim("512480.SH", at(9, 41), 5000, 5000))
        self.heartbeat(); self.snap()
        self.go()
        pid0 = self.pending()[0]["client_order_id"]
        self.receipt(pid0, "SUBMITTED")
        self.go()
        self.now += timedelta(seconds=11)
        self.heartbeat(); self.snap()
        self.go()
        self._add_tranche2(self.positions[0])
        for step in (1, 24, 28):
            self.now += timedelta(seconds=step)
            self.heartbeat(); self.snap()
            self.go()
            self.assertEqual(self._add_shares(), [])
        intent = self.ledger.add_intent("v22:512480.SH:2026-12-07")
        self.assertEqual((intent["state"], intent["reason"]), ("WAIT_BASE_FINAL", "BASE_CANCEL_PENDING"))
        # Simulate restart before final receipt arrives.
        self.f = LiveFollower(self.cfg, self.store, self.ledger, now_fn=lambda: self.now)
        self.now += timedelta(seconds=1)
        self.receipt(pid0, "FILLED", filled=10000, rev=3)
        self.heartbeat(); self.snap()
        self.go()
        self.assertEqual(self._add_shares(), [10000])
        # Duplicate final receipt must not emit a second add.
        self.receipt(pid0, "FILLED", filled=10000, rev=3)
        self.go()
        self.assertEqual(self._add_shares(), [10000])

    def test_cancel_pending_explicit_server_cancel_partial_and_zero(self):
        for filled, expected in ((3000, [10000]), (0, [])):
            with self.subTest(filled=filled):
                self._reset_state()
                self.positions.append(sim("512480.SH", at(9, 41), 5000, 5000))
                self.heartbeat(); self.snap()
                self.go()
                pid0 = self.pending()[0]["client_order_id"]
                self.receipt(pid0, "SUBMITTED")
                self.go()
                self.now += timedelta(seconds=11)
                self.heartbeat(); self.snap()
                self.go()
                self._add_tranche2(self.positions[0])
                self.heartbeat(); self.snap()
                self.go()
                self.assertEqual(self._add_shares(), [])
                status = "PARTIAL_CANCELLED" if filled else "CANCELLED"
                self.receipt(pid0, status, filled=filled, rev=3, reason_code="SERVER_CANCEL")
                self.heartbeat(); self.snap()
                self.go()
                self.assertEqual(self._add_shares(), expected)

    def test_cancel_pending_aborted_when_cycle_exits(self):
        self.positions.append(sim("512480.SH", at(9, 41), 5000, 5000))
        self.heartbeat(); self.snap()
        self.go()
        pid0 = self.pending()[0]["client_order_id"]
        self.receipt(pid0, "SUBMITTED")
        self.go()
        self.now += timedelta(seconds=11)
        self.heartbeat(); self.snap()
        self.go()
        self._add_tranche2(self.positions[0])
        self.heartbeat(); self.snap()
        self.go()
        self.assertEqual(self.ledger.add_intent("v22:512480.SH:2026-12-07")["state"], "WAIT_BASE_FINAL")
        self.positions[0]["status"] = "WAIT_EXIT"
        self.heartbeat(); self.snap()
        self.go()
        self.receipt(pid0, "FILLED", filled=10000, rev=3)
        self.heartbeat(); self.snap()
        self.go()
        self.assertEqual(self._add_shares(), [])
        self.assertEqual(self.ledger.add_intent("v22:512480.SH:2026-12-07")["reason"], "CYCLE_EXITING")

    def test_single_cap_headroom_caps_add_below_tranche2_auth(self):
        # Single cap = 50,000 * 0.255 = 12,750 CNY. With k=1, base filled=3,000 and add auth=10,000 exceeds single_cap.
        self.positions.append(sim("512480.SH", at(9, 41), 5000, 5000))
        self.heartbeat(); self.snap(total="50000", cash="50000")
        self.go()
        pid0 = self.pending()[0]["client_order_id"]
        self.receipt(pid0, "SUBMITTED")
        self.go()
        self.now += timedelta(seconds=11)
        self.heartbeat(); self.snap(total="50000", cash="50000")
        self.go()
        self.receipt(pid0, "PARTIAL_CANCELLED", filled=3000, reason_code="SERVER_CANCEL")
        self.go()
        self._add_tranche2(self.positions[0], qty=10000, price="0.995")
        self.now += timedelta(minutes=35)
        self.heartbeat(); self.snap(total="50000", cash="50000")
        r = self.go()
        self.assertEqual(self._add_shares(), [])
        self.assertIn("512480.SH: ADD_FUSE_SINGLE_CAP", r["blocked"])

    def test_manual_lock_blocks_add_without_auto_unlock(self):
        self.positions.append(sim("512480.SH", at(9, 41), 5000, 5000))
        self.heartbeat(); self.snap()
        self.go()
        pid0 = self.pending()[0]["client_order_id"]
        self.receipt(pid0, "PARTIAL_CANCELLED", filled=3000, reason_code="EXTERNAL_CANCEL")
        self.go()
        self._add_tranche2(self.positions[0])
        self.now += timedelta(minutes=35)
        self.heartbeat(); self.snap()
        r = self.go()
        self.assertEqual(self._add_shares(), [])
        self.assertIn("512480.SH: MANUAL_INTERVENTION", r["blocked"])
        self.assertIn("v22:512480.SH:2026-12-07", self.ledger.manual_locks("2026-12-07"))

    def test_d3b_projection_uses_raw_price_and_caps_limit_price(self):
        pos = sim("515980.SH", at(9, 41, 15), 5000, 5000, price="0.7460746")
        valid_until = (self.now + timedelta(seconds=18)).isoformat()
        pos.update(
            raw_buy_price="0.746",
            latest_raw_buy_price="0.746",
            opportunity_id="opp-515980-01",
            entry_anchor_price="0.744",
            entry_cap_price="0.746",
            entry_valid_until=valid_until,
            entry_auth={
                "opportunity_id": "opp-515980-01",
                "raw_buy_price": "0.746",
                "anchor_price": "0.744",
                "cap_price": "0.746",
                "valid_until": valid_until,
                "current_ask1_cny": "0.745",
            },
        )
        self.positions.append(pos)
        self.heartbeat(); self.snap()
        r = self.go()
        self.assertEqual(len(self.pending()), 1, r)
        order = self.pending()[0]
        self.assertEqual(order["ref_price"], "0.746")
        self.assertEqual(order["limit_price"], "0.746")
        self.assertEqual(order["max_buy_price"], "0.746")
        self.assertLessEqual(datetime.fromisoformat(order["expire_at"]), datetime.fromisoformat(valid_until))

    def test_d3b_ask_above_entry_cap_blocks_buy(self):
        pos = sim("515980.SH", at(9, 41, 15), 5000, 5000, price="0.745")
        valid_until = (self.now + timedelta(seconds=25)).isoformat()
        pos.update(
            raw_buy_price="0.745",
            entry_cap_price="0.746",
            entry_valid_until=valid_until,
            entry_auth={"cap_price": "0.746", "valid_until": valid_until, "current_ask1_cny": "0.749"},
        )
        self.positions.append(pos)
        self.heartbeat(); self.snap()
        r = self.go()
        self.assertEqual(self.pending(), [])
        self.assertIn("515980.SH: ASK_ABOVE_ENTRY_CAP", r["blocked"])

    def test_d3b_entry_auth_expired_blocks_buy(self):
        pos = sim("515980.SH", at(9, 41, 15), 5000, 5000, price="0.745")
        valid_until = (self.now + timedelta(seconds=4)).isoformat()
        pos.update(
            raw_buy_price="0.745",
            entry_cap_price="0.746",
            entry_valid_until=valid_until,
            entry_auth={"cap_price": "0.746", "valid_until": valid_until, "current_ask1_cny": "0.745"},
        )
        self.positions.append(pos)
        self.heartbeat(); self.snap()
        r = self.go()
        self.assertEqual(self.pending(), [])
        self.assertIn("515980.SH: ENTRY_AUTH_EXPIRED", r["blocked"])
        self.assertIn("v22:515980.SH:2026-12-07", self.ledger.skipped())

    def test_d3b_submitted_base_past_auth_deadline_emits_cancel(self):
        pos = sim("515980.SH", at(9, 41, 15), 5000, 5000, price="0.745")
        valid_until = (self.now + timedelta(seconds=8)).isoformat()
        pos.update(
            raw_buy_price="0.745",
            entry_cap_price="0.746",
            entry_valid_until=valid_until,
            entry_auth={"cap_price": "0.746", "valid_until": valid_until, "current_ask1_cny": "0.745"},
        )
        self.positions.append(pos)
        self.heartbeat(); self.snap()
        self.go()
        pid0 = self.pending()[0]["client_order_id"]
        self.receipt(pid0, "SUBMITTED")
        self.go()
        self.now += timedelta(seconds=9)
        self.heartbeat(); self.snap()
        r = self.go()
        self.assertEqual(len(r["cancels"]), 1, r)
        ctl = self.controls()[0]
        self.assertEqual(ctl["reason_code"], "AUTH_DEADLINE")

    def test_d3b_add_tranche2_keeps_independent_pricing_and_validity(self):
        pos = sim("515980.SH", at(9, 41, 15), 5000, 5000, price="0.745")
        base_valid_until = (self.now + timedelta(seconds=25)).isoformat()
        pos.update(
            raw_buy_price="0.745",
            entry_cap_price="0.746",
            entry_valid_until=base_valid_until,
            entry_auth={"cap_price": "0.746", "valid_until": base_valid_until, "current_ask1_cny": "0.745"},
        )
        self.positions.append(pos)
        self.heartbeat(); self.snap()
        self.go()
        pid0 = self.pending()[0]["client_order_id"]
        self.receipt(pid0, "FILLED", filled=self.pending()[0]["target_shares"], price="0.745")
        self.go()
        # Move well past tranche-1 valid_until and add tranche-2 at 0.750 (above tranche-1 cap 0.746).
        self.now += timedelta(minutes=35)
        self._add_tranche2(pos, qty=5000, price="0.750")
        pos["latest_raw_buy_price"] = "0.750"
        self.heartbeat(); self.snap()
        r = self.go()
        self.assertEqual(len(self.pending()), 1, r)
        add_order = self.pending()[0]
        self.assertEqual(add_order["ref_price"], "0.750")
        self.assertGreater(datetime.fromisoformat(add_order["expire_at"]),
                           datetime.fromisoformat(base_valid_until))
        self.assertGreater(float(add_order["limit_price"]), 0.746)


