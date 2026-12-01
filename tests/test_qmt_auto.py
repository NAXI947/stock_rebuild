import hashlib
import json
import tempfile
import time
import unittest
from contextlib import closing
from datetime import timedelta
from pathlib import Path

from qmt_bridge import operator_link
from qmt_bridge.native import (
    AUTO_SCOPE,
    NativeLedger,
    binding,
    binding_auto,
    deny_reason,
    is_auto,
    poll,
)
from qmt_bridge.native_runner import build_auto_snapshot, enroll
from qmt_bridge.protocol import clock, dump, load, validate
from qmt_bridge.runner import SHANGHAI, heartbeat
from qmt_bridge.signal_bridge import (
    DRY_RUN,
    FULL_AUTO,
    SEMI_AUTO,
    BridgeLedger,
    RedisSnapshotStore,
    SignalBridge,
    build_order,
)
from qmt_bridge.transport import LocalFiles, QUEUES

NOW = clock("2026-12-01T10:15:00+08:00")
ACCOUNT = "1234567890"
SYMBOLS = ["512480.SH", "512800.SH", "159253.SZ"]


class DictStore(RedisSnapshotStore):
    def __init__(self, cycle=None, board=None, revision=1):
        super().__init__(url=None)
        self._cycle = cycle or {"metadata": {"report_id": "auto-test"}, "positions": []}
        self._board = board or {}
        self._rev = revision

    def target_positions(self):
        return self._cycle

    def board(self):
        return self._board

    def revision(self):
        return self._rev


def cycle_doc(positions):
    return {"metadata": {"report_id": "octop-auto-1", "account_revision": 7}, "positions": positions}


def open_pos(symbol, remaining, price="1.050"):
    return {
        "etf": symbol,
        "status": "OPEN",
        "book": {"lots": [{"remaining": remaining}], "fills": [{"price": price}]},
    }


def make_quotes(now, price="1.050"):
    px = float(price)
    bid = f"{px - 0.001:.3f}"
    ask = f"{px:.3f}"
    bid2 = f"{px - 0.002:.3f}"
    return {
        sym: dict(
            ask=ask,
            bid=bid,
            bid2=bid2,
            ask_depth_cny="80000",
            upper=f"{px * 1.1:.3f}",
            lower=f"{px * 0.9:.3f}",
            tick_size="0.001",
            tradeable=True,
            at=now.isoformat(),
        )
        for sym in SYMBOLS
    }


def auto_runner_cfg(root, *, trigger_boundary=FULL_AUTO, operator_approve=False, opening_positions=()):
    return dict(
        environment="prod",
        bridge_mode="live",
        account_alias="hermes-auto",
        native_mode="broker_live",
        trigger_boundary=trigger_boundary,
        operator_approve=operator_approve,
        broker_account=ACCOUNT,
        session="auto-session",
        token="A" * 48,
        port=51792,
        ledger=str(root / "auto_native.sqlite"),
        stop_file=str(root / "STOP"),
        opening_cash="20000.00",
        opening_positions=list(opening_positions),
        trading_days=["2026-12-01", "2026-12-02"],
        allowed_etfs=list(SYMBOLS),
        force_exit_reasons=["HERMES_AUTO"],
        minimum_fee="5",
        fee_rate="0.0003",
        max_quote_age_s=5,
        max_single_buy_cny="5000",
        max_daily_buy_cny="20000",
        max_daily_buy_count=6,
        require_operator_panel=True,
        require_qmt_model=True,
        sftp=dict(host="127.0.0.1", port=22, user="sftp_qmt_live1",
                  private_key="id_ed25519", known_hosts="known_hosts", root="/prod/live/auto"),
    )


def auto_bridge_cfg(queue_root, ledger_path, *, trigger_boundary=FULL_AUTO,
                    live_scale_ratio=1.0, max_position_cny="5000", operator_approve=False):
    return dict(
        environment="prod",
        bridge_mode="live",
        account_alias="hermes-auto",
        trigger_boundary=trigger_boundary,
        operator_approve=operator_approve,
        allowed_etfs=list(SYMBOLS),
        cycle_id="hermes-auto-cycle",
        position_version=0,
        budget_cny="11666.66",
        live_scale_ratio=live_scale_ratio,
        max_position_cny=max_position_cny,
        trade_unit=100,
        snapshot_ttl_seconds=30,
        validity_seconds=30,
        reason_code="HERMES_AUTO",
        queue_root=str(queue_root),
        actual_snapshot_path=str(queue_root / "snapshot" / "latest_snapshot.json"),
        bridge_ledger=str(ledger_path),
    )


class AutoBindingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.qroot = self.root / "queue"
        for q in QUEUES:
            (self.qroot / q).mkdir(parents=True)
        self.files = LocalFiles(self.qroot)

    def test_binding_auto_accepts_valid_and_rejects_first_trial_mixing(self):
        cfg = auto_runner_cfg(self.root, trigger_boundary=DRY_RUN)
        self.assertTrue(is_auto(cfg))
        raw = binding(cfg)
        self.assertEqual(raw, binding_auto(cfg))
        self.assertEqual(tuple(load(raw)[k] for k in ("environment", "bridge_mode", "account_alias")), AUTO_SCOPE)

        with self.assertRaises(ValueError):
            binding(dict(cfg, live_trial={"parent": "x"}))
        with self.assertRaises(ValueError):
            binding(dict(cfg, manifest={"opening_day": "2026-12-01"}))
        with self.assertRaises(ValueError):
            binding(dict(cfg, max_single_buy_cny="5000.01"))
        with self.assertRaises(ValueError):
            bad = dict(cfg)
            del bad["sftp"]
            binding(bad)
        with self.assertRaises(ValueError):
            binding(dict(cfg, editor_quotes={}))
        with self.assertRaises(ValueError):
            binding(dict(cfg, trigger_boundary="invalid"))

    def test_enroll_and_operator_work_without_first_trial_manifest(self):
        cfg = auto_runner_cfg(self.root, trigger_boundary=DRY_RUN)
        enroll(cfg, self.files)
        with closing(NativeLedger(cfg, business_clock=lambda: NOW)) as ledger:
            op = operator_link.Operator(cfg)
            sample = dict(
                ok=True, orders=[], deals=[], available="20000.00", frozen="0.00",
                asset="20000.00", sellable={}, quotes=make_quotes(NOW), positions=[],
            )
            req = dict(
                session=cfg["session"], mode="broker_live", boot="b1", seq=1,
                wall=time.time(),
                account_hash=hashlib.sha256(ACCOUNT.encode()).hexdigest(),
                snapshot=sample,
            )
            self.assertEqual(poll(ledger, req, NOW), {})
            operator_link.worker_event(ledger.db, "ONLINE")
            op.set("ACTIVE")
            self.assertEqual(op.snapshot()["mode"], "ACTIVE")


class AutoIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.qroot = self.root / "queue"
        for q in QUEUES:
            (self.qroot / q).mkdir(parents=True)
        self.files = LocalFiles(self.qroot)
        self.now = NOW
        self.seq = 0

    def _setup_runner(self, *, trigger_boundary=FULL_AUTO, operator_approve=False, opening_positions=()):
        rcfg = auto_runner_cfg(
            self.root,
            trigger_boundary=trigger_boundary,
            operator_approve=operator_approve,
            opening_positions=opening_positions,
        )
        enroll(rcfg, self.files)
        ledger = NativeLedger(rcfg, business_clock=lambda: self.now)
        self.addCleanup(ledger.close)
        op = operator_link.Operator(rcfg)
        sample = self._sample_from_ledger(ledger)
        self._poll(ledger, rcfg, sample)
        operator_link.worker_event(ledger.db, "ONLINE")
        op.set("ACTIVE")
        ledger.db.execute(
            "update operator_link set buy_after=?, armed_after=?",
            (self.now.timestamp() - 10, self.now.timestamp() - 10),
        )
        ledger.db.commit()
        return rcfg, ledger, sample

    def _sample_from_ledger(self, ledger, price="1.050"):
        quotes = make_quotes(self.now, price=price)
        cash = ledger.db.execute("select cash from balance").fetchone()[0]
        rows = ledger.db.execute("select symbol, total, sellable from holdings where total > 0").fetchall()
        positions = []
        sellable = {}
        asset_pos = 0.0
        for sym, total, can_sell in rows:
            bid = float(quotes[sym]["bid"])
            mv = f"{total * bid:.2f}"
            asset_pos += float(mv)
            positions.append(dict(symbol=sym, total_shares=total, sellable_shares=can_sell, market_value=mv))
            sellable[sym] = can_sell
        return dict(
            ok=True,
            orders=[],
            deals=[],
            available=cash,
            frozen="0.00",
            asset=f"{float(cash) + asset_pos:.2f}",
            sellable=sellable,
            quotes=quotes,
            positions=positions,
        )

    def _poll(self, ledger, rcfg, sample, ack=None):
        self.seq += 1
        req = dict(
            session=rcfg["session"],
            mode="broker_live",
            boot="auto-boot-1",
            seq=self.seq,
            wall=time.time(),
            account_hash=hashlib.sha256(ACCOUNT.encode()).hexdigest(),
            snapshot=sample,
        )
        if ack is not None:
            req["return"] = ack
        return poll(ledger, req, self.now)

    def _emit_snapshot(self, ledger, rcfg, sample):
        hb = heartbeat(ledger, self.now, rcfg, sample["quotes"], window=None)
        hb.update(
            cash_available=sample["available"],
            cash_frozen=sample["frozen"],
            total_asset=sample["asset"],
            positions=sample["positions"],
            snapshot_at=self.now.isoformat(),
        )
        self.files.publish("heartbeat", validate("heartbeat", hb, ledger.scope), dump(hb))
        snap = build_auto_snapshot(ledger, hb)
        self.files.publish_snapshot(dump(snap))
        return snap

    def _bridge(self, bcfg, store, b_ledger=None):
        bl = b_ledger or BridgeLedger(self.root / "bridge.sqlite")
        if b_ledger is None:
            self.addCleanup(bl.close)
        return SignalBridge(bcfg, store, bl, now_fn=lambda: self.now)

    def test_publish_snapshot_atomic_and_validates_name(self):
        self.files.publish_snapshot(b'{"seq":1}')
        self.files.publish_snapshot(b'{"seq":2}')
        snap_dir = self.qroot / "snapshot"
        self.assertEqual(json.loads((snap_dir / "latest_snapshot.json").read_text("utf-8")), {"seq": 2})
        self.assertFalse(any(p.name.startswith(".tmp.") for p in snap_dir.iterdir()))
        with self.assertRaises(ValueError):
            self.files.publish_snapshot(b"{}", name="../escape.json")
        with self.assertRaises(ValueError):
            self.files.publish_snapshot(b"{}", subdir="pending")

    def test_acceptance_1_dry_run_end_to_end_never_submits_to_broker(self):
        rcfg, ledger, sample = self._setup_runner(trigger_boundary=DRY_RUN)
        self._emit_snapshot(ledger, rcfg, sample)

        # Bridge configured in dry_run emits nothing.
        store = DictStore(cycle_doc([open_pos("512480.SH", 10700)]))
        bcfg_dry = auto_bridge_cfg(self.qroot, self.root / "bridge_dry.sqlite", trigger_boundary=DRY_RUN)
        br_dry = self._bridge(bcfg_dry, store)
        self.assertEqual(br_dry.run_pass(), [])
        self.assertEqual(self.files.list("pending"), [])

        # Even if a dry_run-marked order lands in pending/, native_runner denies it with DRY_RUN
        # and emits a final REJECTED/DRY_RUN receipt without dispatching SUBMIT to QMT.
        dry_order = build_order(bcfg_dry, "512480.SH", "OPEN_BUY", 4700, store.target_positions(),
                                "2026-12-01", self.now, ref_price="1.050", position_version=0)
        self.files.publish("pending", f"{dry_order['client_order_id']}.json", dump(dry_order))
        ledger.run_once(self.files, self.now, rcfg, sample["quotes"])
        cmd = self._poll(ledger, rcfg, sample)
        self.assertEqual(cmd, {})
        ledger.run_once(self.files, self.now, rcfg, sample["quotes"])
        receipts = self.files.list("receipts")
        self.assertGreaterEqual(len(receipts), 1)
        rec = load(self.files.read("receipts", receipts[-1]))
        self.assertEqual((rec["status"], rec["reason_code"], rec["is_final"]), ("REJECTED", "DRY_RUN", True))

        # Bridge ingests and archives the receipt + pending file.
        self.now = self.now + timedelta(seconds=2)
        self._emit_snapshot(ledger, rcfg, sample)
        consumed = br_dry.ingest_receipts()
        self.assertEqual(len(consumed), len(receipts))
        self.assertEqual(consumed[-1]["status"], "REJECTED")
        self.assertEqual(self.files.list("receipts"), [])
        self.assertEqual(self.files.list("receipts_archive"), receipts)
        self.assertEqual(self.files.list("pending"), [])
        self.assertEqual(self.files.list("pending_archive"), [f"{dry_order['client_order_id']}.json"])

    def test_acceptance_2_scaling_before_diff_prevents_infinite_rebuy(self):
        rcfg, ledger, sample = self._setup_runner(trigger_boundary=FULL_AUTO)
        self._emit_snapshot(ledger, rcfg, sample)
        store = DictStore(cycle_doc([open_pos("512480.SH", 10700)]))
        bcfg = auto_bridge_cfg(
            self.qroot, self.root / "bridge.sqlite",
            trigger_boundary=FULL_AUTO, live_scale_ratio=1.0, max_position_cny="5000",
        )
        bl = BridgeLedger(self.root / "bridge.sqlite")
        self.addCleanup(bl.close)
        br = self._bridge(bcfg, store, bl)

        # Initial pass: 10700 @ 1.050 capped at 5000 -> 4700 shares.
        emitted = br.run_pass()
        self.assertEqual(len(emitted), 1)
        order = emitted[0]
        self.assertEqual(order["target_shares"], 4700)
        self.assertEqual(order["target_amount_cny"], "5000")

        # Simulate full fill on Windows side.
        ledger.run_once(self.files, self.now, rcfg, sample["quotes"])
        cmd = self._poll(ledger, rcfg, sample)
        self.assertEqual((cmd["action"], cmd["symbol"], cmd["quantity"]), ("SUBMIT", "512480.SH", 4700))
        self.now = self.now + timedelta(seconds=1)
        sample["orders"] = [dict(
            remark=cmd["remark"], sysid="SYS-4700", ref="R1", symbol="512480.SH", side="BUY",
            day="2026-12-01", price=cmd["price"], quantity=4700, filled=4700, status=56,
        )]
        sample["deals"] = [dict(
            remark=cmd["remark"], sysid="SYS-4700", symbol="512480.SH", side="BUY",
            day="2026-12-01", id="DEAL-4700", quantity=4700, price=cmd["price"],
            amount=f"{4700 * float(cmd['price']):.2f}", at=self.now.isoformat(),
        )]
        self.assertEqual(self._poll(ledger, rcfg, sample), {})
        ledger.run_once(self.files, self.now, rcfg, sample["quotes"])
        self.now = self.now + timedelta(seconds=1)
        sample_after = self._sample_from_ledger(ledger)
        self._emit_snapshot(ledger, rcfg, sample_after)

        # Next bridge pass: unlocks and sees held == 4700 == live_target -> NO infinite re-buy!
        self.assertEqual(br.run_pass(), [])
        self.assertEqual(br.observe()["planned"], [])
        self.assertEqual(bl.locked_symbols(), [])

        # Also verify live_scale_ratio=0.01 (10700 -> 100) matched at held=100 -> [].
        snap_100 = dict(
            snapshot_at=self.now.isoformat(),
            positions=[dict(symbol="512800.SH", total_shares=100, market_value="105.00")],
        )
        (self.qroot / "snapshot" / "latest_snapshot.json").write_bytes(dump(snap_100))
        bcfg_scaled = auto_bridge_cfg(
            self.qroot, self.root / "bridge_s.sqlite",
            trigger_boundary=FULL_AUTO, live_scale_ratio=0.01, max_position_cny="5000",
        )
        br_scaled = self._bridge(bcfg_scaled, DictStore(cycle_doc([open_pos("512800.SH", 10700)])))
        self.assertEqual(br_scaled.observe()["planned"], [])

        # Verify scaled_target < held < raw_target produces REDUCE_TO, not OPEN_BUY.
        snap_5000 = dict(
            snapshot_at=self.now.isoformat(),
            positions=[dict(symbol="512800.SH", total_shares=5000, market_value="5250.00")],
        )
        (self.qroot / "snapshot" / "latest_snapshot.json").write_bytes(dump(snap_5000))
        bcfg_cap = auto_bridge_cfg(
            self.qroot, self.root / "bridge_cap.sqlite",
            trigger_boundary=FULL_AUTO, live_scale_ratio=1.0, max_position_cny="5000",
        )
        br_cap = self._bridge(bcfg_cap, DictStore(cycle_doc([open_pos("512800.SH", 10700)])))
        obs_cap = br_cap.observe()
        self.assertEqual(len(obs_cap["planned"]), 1)
        self.assertEqual((obs_cap["planned"][0]["action"], obs_cap["planned"][0]["shares"]), ("REDUCE_TO", 300))

    def test_acceptance_3_reduce_to_explicit_quantity_executes_exact_delta(self):
        opening = [dict(symbol="512480.SH", total=1500, sellable=1500, version=1,
                        cycle="hermes-auto-cycle", basis="1575.00", market_value="1573.50")]
        rcfg, ledger, sample = self._setup_runner(trigger_boundary=FULL_AUTO, opening_positions=opening)
        self._emit_snapshot(ledger, rcfg, sample)

        # Target is 1000 while holding 1500 -> REDUCE_TO 500 (not half-position 700).
        store = DictStore(cycle_doc([open_pos("512480.SH", 1000)]))
        bcfg = auto_bridge_cfg(self.qroot, self.root / "bridge.sqlite", trigger_boundary=FULL_AUTO)
        br = self._bridge(bcfg, store)
        emitted = br.run_pass()
        self.assertEqual(len(emitted), 1)
        self.assertEqual(emitted[0]["action_type"], "REDUCE_TO")
        self.assertEqual(emitted[0]["target_shares"], 500)
        self.assertEqual(emitted[0]["position_version"], 1)

        ledger.run_once(self.files, self.now, rcfg, sample["quotes"])
        cmd = self._poll(ledger, rcfg, sample)
        self.assertEqual((cmd["action"], cmd["side"], cmd["symbol"], cmd["quantity"]),
                         ("SUBMIT", "SELL", "512480.SH", 500))

    def test_acceptance_4_terminal_reject_retries_with_new_client_order_id(self):
        rcfg, ledger, sample = self._setup_runner(trigger_boundary=FULL_AUTO)
        self._emit_snapshot(ledger, rcfg, sample)
        store = DictStore(cycle_doc([open_pos("512480.SH", 1000)]))
        bcfg = auto_bridge_cfg(self.qroot, self.root / "bridge.sqlite", trigger_boundary=FULL_AUTO)
        bl = BridgeLedger(self.root / "bridge.sqlite")
        self.addCleanup(bl.close)
        br = self._bridge(bcfg, store, bl)

        # Attempt 0 emitted and submitted, then rejected by broker.
        first = br.run_pass()
        self.assertEqual(len(first), 1)
        id0 = first[0]["client_order_id"]
        ledger.run_once(self.files, self.now, rcfg, sample["quotes"])
        cmd0 = self._poll(ledger, rcfg, sample)
        self.assertEqual(cmd0["action"], "SUBMIT")

        self.now = self.now + timedelta(seconds=1)
        sample["orders"] = [dict(
            remark=cmd0["remark"], sysid="SYS-REJ-1", ref="R1", symbol="512480.SH", side="BUY",
            day="2026-12-01", price=cmd0["price"], quantity=1000, filled=0, status=57,
        )]
        self._poll(ledger, rcfg, sample)
        ledger.run_once(self.files, self.now, rcfg, sample["quotes"])

        # Newer snapshot arrives after terminal receipt -> bridge unlocks, bumps attempt -> retries!
        self.now = self.now + timedelta(seconds=1)
        sample["orders"] = []
        self._emit_snapshot(ledger, rcfg, sample)
        second = br.run_pass()
        self.assertEqual(len(second), 1)
        id1 = second[0]["client_order_id"]
        self.assertNotEqual(id0, id1)
        self.assertEqual(bl.attempt("2026-12-01", "512480.SH"), 1)

        # native_runner accepts retry without SQLite insert-or-ignore deadlock.
        ledger.run_once(self.files, self.now, rcfg, sample["quotes"])
        cmd1 = self._poll(ledger, rcfg, sample)
        self.assertEqual((cmd1["action"], cmd1["parent"], cmd1["quantity"]), ("SUBMIT", id1, 1000))

    def test_acceptance_5_full_direction_lock_and_dual_condition_unlock(self):
        opening = [dict(symbol="512480.SH", total=1500, sellable=1500, version=1,
                        cycle="hermes-auto-cycle", basis="1575.00", market_value="1573.50")]
        rcfg, ledger, sample = self._setup_runner(trigger_boundary=FULL_AUTO, opening_positions=opening)
        self._emit_snapshot(ledger, rcfg, sample)
        # Held 1500, target 1000 -> emits REDUCE_TO 500 and locks 512480.SH.
        store = DictStore(cycle_doc([open_pos("512480.SH", 1000)]))
        bcfg = auto_bridge_cfg(self.qroot, self.root / "bridge.sqlite", trigger_boundary=FULL_AUTO)
        bl = BridgeLedger(self.root / "bridge.sqlite")
        self.addCleanup(bl.close)
        br = self._bridge(bcfg, store, bl)

        # Emits reduce -> 512480.SH is locked.
        self.assertEqual(len(br.run_pass()), 1)
        self.assertEqual(bl.locked_symbols(), ["512480.SH"])

        # Opposite direction (OPEN_BUY) and full exit (CLOSE_ALL) are both blocked by INFLIGHT_LOCK!
        store._cycle = cycle_doc([open_pos("512480.SH", 3000)])
        obs_locked_buy = br.observe()
        self.assertEqual(obs_locked_buy["planned"], [])
        self.assertIn("512480.SH: INFLIGHT_LOCK", obs_locked_buy["blocked"])

        store._cycle = cycle_doc([])
        obs_locked_exit = br.observe()
        self.assertEqual(obs_locked_exit["planned"], [])
        self.assertIn("512480.SH: INFLIGHT_LOCK", obs_locked_exit["blocked"])

        # Condition 2 alone (newer snapshot without terminal receipt) does NOT unlock.
        self.now = self.now + timedelta(seconds=1)
        self._emit_snapshot(ledger, rcfg, sample)
        self.assertEqual(br.run_pass(), [])
        self.assertEqual(bl.locked_symbols(), ["512480.SH"])

        # Condition 1 alone (terminal receipt whose reported_at >= latest snapshot_at) does NOT unlock.
        t_receipt = (self.now + timedelta(seconds=1)).isoformat()
        rec = dict(
            schema_version="qmt_bridge_v2", environment="prod", bridge_mode="live", account_alias="hermes-auto",
            client_order_id="br-fake-lock-test", event_type="ORDER_STATE", revision=1, status="CANCELLED",
            is_final=True, reason_code="TEST", trade_date="2026-12-01", symbol="512480.SH", side="SELL",
            requested_shares=500, filled_shares=0, filled_amount_cny="0.00", filled_avg_price=None,
            fee_cny="0.00", fee_source="ESTIMATED", children=[], fills=[], reported_at=t_receipt,
        )
        self.files.publish("receipts", validate("receipts", rec, AUTO_SCOPE), dump(rec))
        self.assertEqual(br.run_pass(), [])
        self.assertEqual(bl.locked_symbols(), ["512480.SH"])

        # Now Condition 2 arrives AFTER terminal receipt -> unlocks and retries!
        self.now = self.now + timedelta(seconds=2)
        self._emit_snapshot(ledger, rcfg, sample)
        store._cycle = cycle_doc([open_pos("512480.SH", 1000)])
        retried = br.run_pass()
        self.assertEqual(len(retried), 1)
        self.assertEqual(retried[0]["action_type"], "REDUCE_TO")

    def test_multi_symbol_and_semi_auto_approval_gate(self):
        rcfg, ledger, sample = self._setup_runner(trigger_boundary=SEMI_AUTO, operator_approve=False)
        self._emit_snapshot(ledger, rcfg, sample)
        store = DictStore(cycle_doc([open_pos("512480.SH", 500), open_pos("512800.SH", 600)]))
        bcfg = auto_bridge_cfg(
            self.qroot, self.root / "bridge.sqlite",
            trigger_boundary=SEMI_AUTO, operator_approve=False,
        )
        br = self._bridge(bcfg, store)

        # Without operator_approve, semi_auto blocks emission.
        obs_wait = br.observe()
        self.assertEqual(obs_wait["planned"], [])
        self.assertEqual(len([b for b in obs_wait["blocked"] if "SEMI_AUTO_WAITING_APPROVAL" in b]), 2)

        # With operator_approve=True on bridge, both symbols emit concurrently,
        # while native_runner without operator_approve denies with SEMI_AUTO_WAITING_APPROVAL.
        bcfg["operator_approve"] = True
        emitted = br.run_pass()
        self.assertEqual({o["symbol"] for o in emitted}, {"512480.SH", "512800.SH"})
        seq = ledger.db.execute("select max(id) from operator_history").fetchone()[0]
        denied = deny_reason(
            ledger.db, rcfg, emitted[0],
            dict(price="1.050", submitted_shares=500, attempt_id="a1"),
            sample, seq, self.now,
        )
        self.assertEqual(denied, "SEMI_AUTO_WAITING_APPROVAL")

        # Enabling operator_approve on native_runner allows both symbols to submit.
        rcfg["operator_approve"] = True
        ledger.run_once(self.files, self.now, rcfg, sample["quotes"])
        cmd1 = self._poll(ledger, rcfg, sample)
        self.assertEqual(cmd1["action"], "SUBMIT")
        # Mark cmd1 submitted on broker so runner moves to the second symbol on next poll.
        sample["orders"] = [dict(
            remark=cmd1["remark"], sysid="SYS-M1", ref="R1", symbol=cmd1["symbol"], side="BUY",
            day="2026-12-01", price=cmd1["price"], quantity=cmd1["quantity"], filled=0, status=50,
        )]
        cmd2 = self._poll(ledger, rcfg, sample)
        self.assertEqual(cmd2["action"], "SUBMIT")
        self.assertEqual({cmd1["symbol"], cmd2["symbol"]}, {"512480.SH", "512800.SH"})


class StageAWhitelistTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_external_whitelist_config_dynamic_and_fail_closed(self):
        from unittest.mock import patch
        from qmt_bridge import embedded_native as model

        wl_path = self.root / "whitelist.json"
        wl_path.write_text(json.dumps({"allowed_etfs": ["512480.SH"]}), encoding="utf-8")
        with patch.object(model, "WHITELIST_CONFIG", str(wl_path)), patch.object(model, "SYMBOLS", ()):
            self.assertEqual(model.allowed_symbols(), ("512480.SH",))
            # Dynamically adding a new symbol takes effect immediately without editing model code.
            wl_path.write_text(json.dumps({"allowed_etfs": ["512800.SH", "512480.SH"]}), encoding="utf-8")
            self.assertEqual(model.allowed_symbols(), ("512480.SH", "512800.SH"))
            # Invalid symbol or corrupt JSON fails closed to ().
            wl_path.write_text(json.dumps({"allowed_etfs": ["BAD"]}), encoding="utf-8")
            self.assertEqual(model.allowed_symbols(), ())
            wl_path.write_text("{corrupt", encoding="utf-8")
            self.assertEqual(model.allowed_symbols(), ())
            wl_path.unlink()
            self.assertEqual(model.allowed_symbols(), ())

    def test_invoke_checks_external_whitelist_and_tradeable_book(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        from qmt_bridge import embedded_native as model

        wl_path = self.root / "whitelist.json"
        wl_path.write_text(json.dumps({"allowed_etfs": ["512480.SH"]}), encoding="utf-8")
        tick = dict(timetag="20261201 10:15:00", askPrice=[1.05], bidPrice=[1.049], askVol=[1000], openInt=13)
        detail = dict(IsTrading=True, InstrumentStatus=0, PriceTick=0.001, UpStopPrice=1.15, DownStopPrice=0.95)
        ctx = SimpleNamespace(
            get_full_tick=lambda codes: {c: dict(tick) for c in codes},
            get_instrumentdetail=lambda code: dict(detail),
        )
        calls = []

        def fake_passorder(*args):
            calls.append(args)
            return 99

        cmd_ok = dict(
            action="SUBMIT", remark="a" * 24, symbol="512480.SH", side="BUY",
            quantity=100, price="1.050", valid_until=time.time() + 0.5,
        )
        cmd_blocked = dict(cmd_ok, symbol="512800.SH")
        with patch.multiple(
            model, create=True,
            MODE="broker_live", ACCOUNT=ACCOUNT, account=ACCOUNT,
            WHITELIST_CONFIG=str(wl_path), SYMBOLS=(), passorder=fake_passorder,
        ):
            with self.assertRaises(ValueError):
                model.invoke(ctx, cmd_blocked)
            detail["IsTrading"] = False
            with self.assertRaises(ValueError):
                model.invoke(ctx, cmd_ok)
            detail["IsTrading"] = True
            self.assertEqual(model.invoke(ctx, cmd_ok), 99)
            self.assertEqual(len(calls), 1)

    def test_render_auto_model_sets_whitelist_mode_http_and_leaves_symbols_empty(self):
        from qmt_bridge.auto_windows import render_auto_model

        wl_path = self.root / "panel_auto.json"
        wl_path.write_text(json.dumps({"allowed_etfs": ["512480.SH", "512800.SH"]}), encoding="utf-8")
        out = render_auto_model(self.root / "model_out", ACCOUNT, 51792, wl_path)
        text = out.read_text("gbk")
        self.assertIn("SYMBOLS = ()", text)
        self.assertIn("WHITELIST_CONFIG = ''", text)
        self.assertIn("WHITELIST_MODE = 'http'", text)
        self.assertIn(f"ACCOUNT = {ACCOUNT!r}", text)
        compile(text, str(out), "exec")

    def test_http_whitelist_config_endpoint_and_fetch(self):
        import hmac
        import urllib.error
        import urllib.request
        from threading import Event, Thread
        from unittest.mock import patch
        from qmt_bridge import embedded_native as model
        from qmt_bridge.native_runner import serve_http

        token_val = "T" * 48
        cfg = dict(
            port=0, token=token_val, session="auto-s1", broker_account=ACCOUNT,
            native_mode="broker_live", allowed_etfs=["512800.SH", "512480.SH"],
        )
        ready, stop = Event(), Event()
        ports = []
        worker = Thread(target=serve_http, args=(cfg, stop, lambda p: (ports.append(p), ready.set())),
                        kwargs=dict(capture=lambda _: None))
        worker.start()
        try:
            self.assertTrue(ready.wait(3))
            base = f"http://127.0.0.1:{ports[0]}"

            def call_raw(account_val, bad_mac=False):
                raw = dump(dict(
                    session="auto-s1", mode="broker_live", wall=time.time(),
                    account_hash=hashlib.sha256(account_val.encode()).hexdigest(),
                ))
                mac = "0" * 64 if bad_mac else hmac.new(token_val.encode(), b"config\0" + raw, "sha256").hexdigest()
                req = urllib.request.Request(base + "/v1/native/config", data=raw, headers={"X-Hermes-MAC": mac})
                with urllib.request.urlopen(req, timeout=2) as resp:
                    body = resp.read()
                    expected = hmac.new(token_val.encode(), b"reply\0" + mac.encode() + body, "sha256").hexdigest()
                    self.assertEqual(resp.headers["X-Hermes-MAC"], expected)
                    return load(body)

            self.assertEqual(call_raw(ACCOUNT), {"allowed_etfs": ["512800.SH", "512480.SH"]})
            with self.assertRaises(urllib.error.HTTPError) as err:
                call_raw("999999999")
            self.assertEqual(err.exception.code, 409)
            with self.assertRaises(urllib.error.HTTPError) as err2:
                call_raw(ACCOUNT, bad_mac=True)
            self.assertEqual(err2.exception.code, 403)

            # Also verify embedded_native.fetch_whitelist() when requests is installed (or via urllib shim).
            try:
                import requests  # noqa: F401
                has_requests = True
            except ImportError:
                has_requests = False

            if has_requests:
                with patch.multiple(
                    model, BASE=base, TOKEN=token_val, SESSION="auto-s1",
                    MODE="broker_live", ACCOUNT=ACCOUNT, WHITELIST_MODE="http",
                    WHITELIST_CONFIG="", SYMBOLS=(), _dynamic_symbols=(),
                ):
                    self.assertEqual(model.fetch_whitelist(), ("512480.SH", "512800.SH"))
                    self.assertEqual(model.allowed_symbols(), ("512480.SH", "512800.SH"))
        finally:
            stop.set()
            worker.join(3)
            self.assertFalse(worker.is_alive())

    def test_heartbeat_cleanup_bounds_active_and_archive_files(self):
        qroot = self.root / "hb_queue"
        for q in QUEUES:
            (qroot / q).mkdir(parents=True)
        for i in range(1, 13):
            (qroot / "heartbeat" / f"hb_{i}.json").write_text(json.dumps({"seq": i}), encoding="utf-8")
        bcfg = auto_bridge_cfg(qroot, self.root / "hb_bridge.sqlite", trigger_boundary=DRY_RUN)
        bcfg["heartbeat_keep"] = 3
        bcfg["heartbeat_archive_keep"] = 4
        bl = BridgeLedger(self.root / "hb_bridge.sqlite")
        self.addCleanup(bl.close)
        br = SignalBridge(bcfg, DictStore(), bl, now_fn=lambda: NOW)

        moved = br.cleanup_heartbeats()
        self.assertEqual(moved, 9)
        self.assertEqual(sorted((p.name for p in (qroot / "heartbeat").iterdir()),
                                key=lambda n: int(n[3:-5])),
                         ["hb_10.json", "hb_11.json", "hb_12.json"])
        self.assertEqual(sorted((p.name for p in (qroot / "heartbeat_archive").iterdir()),
                                key=lambda n: int(n[3:-5])),
                         ["hb_6.json", "hb_7.json", "hb_8.json", "hb_9.json"])

    def test_build_order_limit_price_uses_slippage_band(self):
        bcfg = auto_bridge_cfg(self.root, self.root / "lp_bridge.sqlite")
        buy_order = build_order(bcfg, "512480.SH", "OPEN_BUY", 100, cycle_doc([]),
                                "2026-12-01", NOW, ref_price="1.050")
        self.assertEqual(buy_order["limit_price"], "1.0552")
        self.assertEqual(buy_order["max_buy_price"], "1.0552")

        reduce_order = build_order(bcfg, "512480.SH", "REDUCE_TO", 100, cycle_doc([]),
                                   "2026-12-01", NOW, ref_price="1.050")
        self.assertEqual(reduce_order["limit_price"], "1.0448")
        self.assertEqual(reduce_order["min_sell_price"], "1.0448")

        exit_order = build_order(bcfg, "512480.SH", "CLOSE_ALL", 100, cycle_doc([]),
                                 "2026-12-01", NOW, ref_price="1.050")
        self.assertEqual(exit_order["limit_price"], "1.0448")
        self.assertEqual(exit_order["min_sell_price"], "1.0448")

    def test_expire_at_clipped_and_trading_hours_enforced(self):
        qroot = self.root / "th_queue"
        (qroot / "snapshot").mkdir(parents=True)
        bcfg = auto_bridge_cfg(qroot, self.root / "th_bridge.sqlite")
        bcfg["enforce_trading_hours"] = True
        bcfg["trading_days"] = ["2026-12-01"]

        buy_now = clock("2026-12-01T14:54:45+08:00")
        buy_order = build_order(bcfg, "512480.SH", "OPEN_BUY", 100, cycle_doc([]),
                                "2026-12-01", buy_now, ref_price="1.050")
        self.assertEqual(buy_order["expire_at"], "2026-12-01T14:55:00+08:00")
        validate("pending", buy_order, AUTO_SCOPE)

        sell_now = clock("2026-12-01T14:56:15+08:00")
        sell_order = build_order(bcfg, "512480.SH", "CLOSE_ALL", 100, cycle_doc([]),
                                 "2026-12-01", sell_now, ref_price="1.050")
        self.assertEqual(sell_order["expire_at"], "2026-12-01T14:56:30+08:00")
        validate("pending", sell_order, AUTO_SCOPE)

        after_close = clock("2026-12-01T15:05:00+08:00")
        (qroot / "snapshot" / "latest_snapshot.json").write_bytes(
            dump({"snapshot_at": after_close.isoformat(), "positions": []})
        )
        bl = BridgeLedger(self.root / "th_bridge.sqlite")
        self.addCleanup(bl.close)
        br = SignalBridge(bcfg, DictStore(cycle_doc([open_pos("512480.SH", 1000)])), bl, now_fn=lambda: after_close)
        obs = br.observe()
        self.assertEqual(obs["planned"], [])
        self.assertIn("512480.SH: OUTSIDE_TRADING_SESSION", obs["blocked"])

    def test_live_qmt_quotes_take_priority_over_stale_fills_price(self):
        qroot = self.root / "q_queue"
        (qroot / "snapshot").mkdir(parents=True)
        now_t = NOW
        snap = {
            "snapshot_at": now_t.isoformat(),
            "positions": [],
            "quotes": {
                "512480.SH": {
                    "ask": "1.120", "bid": "1.118", "at": now_t.isoformat(), "tradeable": True,
                },
            },
        }
        (qroot / "snapshot" / "latest_snapshot.json").write_bytes(dump(snap))
        bcfg = auto_bridge_cfg(qroot, self.root / "q_bridge.sqlite")
        bl = BridgeLedger(self.root / "q_bridge.sqlite")
        self.addCleanup(bl.close)
        # Stale Redis fill says 1.050, but live QMT quote says ask=1.120.
        br = SignalBridge(bcfg, DictStore(cycle_doc([open_pos("512480.SH", 1000, price="1.050")])),
                          bl, now_fn=lambda: now_t)
        obs = br.observe()
        self.assertEqual(len(obs["planned"]), 1)
        self.assertEqual(obs["planned"][0]["order"]["ref_price"], "1.120")

        # For SELL (REDUCE_TO), bid takes priority.
        snap["positions"] = [dict(symbol="512480.SH", total_shares=1500, sellable_shares=1500, market_value="1575.00")]
        (qroot / "snapshot" / "latest_snapshot.json").write_bytes(dump(snap))
        obs_sell = br.observe()
        self.assertEqual(len(obs_sell["planned"]), 1)
        self.assertEqual(obs_sell["planned"][0]["order"]["ref_price"], "1.118")

    def test_wait_t1_already_holding_and_max_daily_attempts_guards(self):
        qroot = self.root / "g_queue"
        (qroot / "snapshot").mkdir(parents=True)
        bcfg = auto_bridge_cfg(qroot, self.root / "g_bridge.sqlite")
        bcfg["max_daily_attempts"] = 2
        bl = BridgeLedger(self.root / "g_bridge.sqlite")
        self.addCleanup(bl.close)

        # 1) sellable_shares == 0 -> WAIT_T1 blocks sell.
        (qroot / "snapshot" / "latest_snapshot.json").write_bytes(dump({
            "snapshot_at": NOW.isoformat(),
            "positions": [dict(symbol="512480.SH", total_shares=1000, sellable_shares=0, market_value="1050.00")],
        }))
        br_exit = SignalBridge(bcfg, DictStore(cycle_doc([])), bl, now_fn=lambda: NOW)
        obs_t1 = br_exit.observe()
        self.assertEqual(obs_t1["planned"], [])
        self.assertIn("512480.SH: WAIT_T1", obs_t1["blocked"])

        # 2) held > 0 and held < live_target -> ALREADY_HOLDING blocks scale-in BUY.
        (qroot / "snapshot" / "latest_snapshot.json").write_bytes(dump({
            "snapshot_at": NOW.isoformat(),
            "positions": [dict(symbol="512480.SH", total_shares=500, sellable_shares=500, market_value="525.00")],
        }))
        br_hold = SignalBridge(bcfg, DictStore(cycle_doc([open_pos("512480.SH", 1000)])), bl, now_fn=lambda: NOW)
        obs_hold = br_hold.observe()
        self.assertEqual(obs_hold["planned"], [])
        self.assertIn("512480.SH: ALREADY_HOLDING", obs_hold["blocked"])

        # 3) max_daily_attempts reached -> MAX_DAILY_ATTEMPTS blocks.
        (qroot / "snapshot" / "latest_snapshot.json").write_bytes(dump({
            "snapshot_at": NOW.isoformat(),
            "positions": [],
        }))
        bl.bump_attempt("2026-12-01", "512480.SH")
        bl.bump_attempt("2026-12-01", "512480.SH")
        obs_att = br_hold.observe()
        self.assertEqual(obs_att["planned"], [])
        self.assertIn("512480.SH: MAX_DAILY_ATTEMPTS", obs_att["blocked"])

    def test_dynamic_real_account_quota_position_pct_of_asset(self):
        qroot = self.root / "pct_queue"
        (qroot / "snapshot").mkdir(parents=True)
        (qroot / "snapshot" / "latest_snapshot.json").write_bytes(dump({
            "snapshot_at": NOW.isoformat(),
            "total_asset": "78339.09",
            "positions": [],
        }))
        bcfg = auto_bridge_cfg(qroot, self.root / "pct_bridge.sqlite")
        bcfg["position_pct_of_asset"] = 0.05
        bcfg["max_position_cny"] = "5000"
        bl = BridgeLedger(self.root / "pct_bridge.sqlite")
        self.addCleanup(bl.close)
        br = SignalBridge(bcfg, DictStore(cycle_doc([open_pos("512480.SH", 10700, price="1.050")])),
                          bl, now_fn=lambda: NOW)
        # 78339.09 * 0.05 = 3916.9545 CNY / 1.05 = 3730.43 -> floor 100 -> 3700 shares.
        obs = br.observe()
        self.assertEqual(obs["planned"][0]["shares"], 3700)

        # Cap max_position_cny="3000" overrides 3916.95 -> 3000 / 1.05 = 2857 -> 2800 shares.
        bcfg["max_position_cny"] = "3000"
        obs_cap = br.observe()
        self.assertEqual(obs_cap["planned"][0]["shares"], 2800)

    def test_embedded_native_invoke_reuses_snapshot_quotes_without_extra_market_call(self):
        from unittest.mock import patch
        from qmt_bridge import embedded_native as model

        wl_path = self.root / "wl_reuse.json"
        wl_path.write_text(json.dumps({"allowed_etfs": ["512480.SH"]}), encoding="utf-8")
        calls = []

        def fake_passorder(*args):
            calls.append(args)
            return 101

        passed_quotes = {"512480.SH": {"tradeable": True, "ask": "1.05", "bid": "1.049"}}
        cmd = dict(
            action="SUBMIT", remark="b" * 24, symbol="512480.SH", side="BUY",
            quantity=100, price="1.05", valid_until=time.time() + 0.5,
        )
        with patch.multiple(
            model, create=True,
            MODE="broker_live", ACCOUNT=ACCOUNT, account=ACCOUNT,
            WHITELIST_CONFIG=str(wl_path), SYMBOLS=(), passorder=fake_passorder,
        ), patch.object(model, "market", side_effect=AssertionError("should not call market()")):
            self.assertEqual(model.invoke(None, cmd, quotes=passed_quotes), 101)
            self.assertEqual(len(calls), 1)


if __name__ == "__main__":
    unittest.main()
