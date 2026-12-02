import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from qmt_bridge.signal_bridge import (
    BridgeLedger,
    DRY_RUN,
    FULL_AUTO,
    RedisSnapshotStore,
    SignalBridge,
    parse_targets,
    build_order,
)

SH = timezone(timedelta(hours=8))


class DictStore(RedisSnapshotStore):
    """Injected store returning canned documents, no live Redis."""

    def __init__(self, cycle=None, board=None, revision=None):
        super().__init__(url=None)
        self._cycle = cycle
        self._board = board
        self._rev = revision

    def target_positions(self):
        return self._cycle

    def board(self):
        return self._board

    def revision(self):
        return self._rev


def cycle_doc(positions):
    return {"metadata": {"report_id": "octop-test", "account_revision": 1}, "positions": positions}


def open_pos(symbol, remaining):
    return {
        "etf": symbol, "status": "OPEN",
        "book": {"lots": [{"remaining": remaining}], "fills": [{"price": "1.05"}]},
    }


def base_cfg(tmp):
    return dict(
        environment="prod", bridge_mode="live", account_alias="hermes-auto",
        trigger_boundary=FULL_AUTO,
        allowed_etfs=["159253.SZ", "515220.SH"],
        cycle_id="hermes-auto-cycle", position_version=1,
        budget_cny="11666.66", snapshot_ttl_seconds=30, validity_seconds=30,
        reason_code="HERMES_AUTO",
        actual_snapshot_path=str(tmp / "snapshot.json"),
    )


def write_snapshot(tmp, positions, snapshot_at=None):
    at = snapshot_at or datetime.now(SH).isoformat()
    doc = {"snapshot_at": at, "positions": positions}
    (tmp / "snapshot.json").write_text(json.dumps(doc), encoding="utf-8")


class ParseTargetsTests(unittest.TestCase):
    def test_open_positions_extracted(self):
        doc = cycle_doc([open_pos("159253.SZ", 1000), open_pos("515220.SH", 2000)])
        t = parse_targets(doc)
        self.assertEqual(t["159253.SZ"]["remaining"], 1000)
        self.assertEqual(t["515220.SH"]["remaining"], 2000)

    def test_closed_and_cancelled_ignored(self):
        doc = cycle_doc([
            {"etf": "159253.SZ", "status": "CLOSED", "book": {"lots": [], "fills": []}},
            {"etf": "515220.SH", "status": "CANCELLED", "book": {"lots": [], "fills": []}},
            open_pos("512480.SH", 100),
        ])
        t = parse_targets(doc)
        self.assertEqual(list(t.keys()), ["512480.SH"])

    def test_zero_remaining_open_ignored(self):
        doc = cycle_doc([open_pos("159253.SZ", 0)])
        self.assertEqual(parse_targets(doc), {})


class DiffTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def _bridge(self, cfg):
        store = DictStore(cycle=cfg["_cycle"])
        ledger = BridgeLedger(self.root / "bridge.sqlite")
        self.addCleanup(ledger.close)
        return SignalBridge(cfg, store, ledger)

    def test_buy_when_under_target(self):
        cfg = base_cfg(self.root)
        cycle = cycle_doc([open_pos("159253.SZ", 1000)])
        cfg["_cycle"] = cycle
        write_snapshot(self.root, [dict(symbol="159253.SZ", total_shares=0, market_value="0.00")])
        br = self._bridge(cfg)
        targets = parse_targets(cycle)
        actual, _ = br.actual_positions()
        instr = br.diff(targets, actual, "2026-12-01")
        self.assertEqual(instr, [("159253.SZ", "OPEN_BUY", 1000)])

    def test_exit_when_target_gone(self):
        cfg = base_cfg(self.root)
        cycle = cycle_doc([])  # no target -> actual holding should exit
        cfg["_cycle"] = cycle
        write_snapshot(self.root, [dict(symbol="159253.SZ", total_shares=1000, market_value="1050.00")])
        br = self._bridge(cfg)
        targets = parse_targets(cycle)
        actual, _ = br.actual_positions()
        instr = br.diff(targets, actual, "2026-12-01")
        self.assertEqual(instr, [("159253.SZ", "CLOSE_ALL", 1000)])

    def test_reduce_when_over_target(self):
        cfg = base_cfg(self.root)
        cycle = cycle_doc([open_pos("159253.SZ", 1000)])
        cfg["_cycle"] = cycle
        write_snapshot(self.root, [dict(symbol="159253.SZ", total_shares=1500, market_value="1575.00")])
        br = self._bridge(cfg)
        targets = parse_targets(cycle)
        actual, _ = br.actual_positions()
        instr = br.diff(targets, actual, "2026-12-01")
        self.assertEqual(instr, [("159253.SZ", "REDUCE_TO", 500)])

    def test_no_diff_when_matched(self):
        cfg = base_cfg(self.root)
        cycle = cycle_doc([open_pos("159253.SZ", 1000)])
        cfg["_cycle"] = cycle
        write_snapshot(self.root, [dict(symbol="159253.SZ", total_shares=1000, market_value="1050.00")])
        br = self._bridge(cfg)
        targets = parse_targets(cycle)
        actual, _ = br.actual_positions()
        self.assertEqual(br.diff(targets, actual, "2026-12-01"), [])


class TtlAndLockTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def _bridge(self, cfg, ledger=None):
        ledger = ledger or BridgeLedger(self.root / "bridge.sqlite")
        self.addCleanup(ledger.close)
        return SignalBridge(cfg, DictStore(cycle=cfg["_cycle"]), ledger)

    def test_stale_snapshot_emits_nothing(self):
        cfg = base_cfg(self.root)
        cfg["_cycle"] = cycle_doc([open_pos("159253.SZ", 1000)])
        stale = (datetime.now(SH) - timedelta(seconds=120)).isoformat()
        write_snapshot(self.root, [dict(symbol="159253.SZ", total_shares=0, market_value="0.00")], snapshot_at=stale)
        br = self._bridge(cfg)
        self.assertEqual(br.run_pass(), [])

    def test_dry_run_emits_nothing(self):
        cfg = base_cfg(self.root)
        cfg["trigger_boundary"] = DRY_RUN
        cfg["_cycle"] = cycle_doc([open_pos("159253.SZ", 1000)])
        write_snapshot(self.root, [dict(symbol="159253.SZ", total_shares=0, market_value="0.00")])
        br = self._bridge(cfg)
        self.assertEqual(br.run_pass(), [])

    def test_inflight_lock_blocks_and_idempotent(self):
        cfg = base_cfg(self.root)
        cfg["queue_root"] = str(self.root / "queue")
        cfg["_cycle"] = cycle_doc([open_pos("159253.SZ", 1000)])
        write_snapshot(self.root, [dict(symbol="159253.SZ", total_shares=0, market_value="0.00")])
        ledger = BridgeLedger(self.root / "bridge.sqlite")
        self.addCleanup(ledger.close)
        br = SignalBridge(cfg, DictStore(cycle=cfg["_cycle"]), ledger)
        first = br.run_pass()
        self.assertEqual(len(first), 1)
        self.assertEqual(first[0]["action_type"], "OPEN_BUY")
        # Second pass: symbol now locked -> no re-emit, and idempotent (same id would be produced).
        second = br.run_pass()
        self.assertEqual(second, [])

    def test_whitelist_gates_symbol(self):
        cfg = base_cfg(self.root)
        cfg["allowed_etfs"] = ["515220.SH"]  # 159253 not allowed
        cfg["_cycle"] = cycle_doc([open_pos("159253.SZ", 1000)])
        write_snapshot(self.root, [dict(symbol="159253.SZ", total_shares=0, market_value="0.00")])
        br = self._bridge(cfg)
        self.assertEqual(br.run_pass(), [])


class BuildOrderTests(unittest.TestCase):
    def test_buy_order_shape(self):
        cfg = base_cfg(Path("."))
        now = datetime.now(SH)
        o = build_order(cfg, "159253.SZ", "OPEN_BUY", 1000, cycle_doc([]), "2026-12-01", now, ref_price="1.05")
        self.assertEqual(o["side"], "BUY")
        self.assertEqual(o["action_type"], "OPEN_BUY")
        self.assertEqual(o["target_shares"], 1000)
        self.assertIsNone(o["sell_ratio"])
        self.assertEqual(o["urgency"], "NORMAL")
        self.assertEqual(o["bridge_emit"]["bridge"], "signal_bridge")

    def test_exit_order_shape(self):
        cfg = base_cfg(Path("."))
        now = datetime.now(SH)
        o = build_order(cfg, "159253.SZ", "CLOSE_ALL", 1000, cycle_doc([]), "2026-12-01", now, ref_price="1.05")
        self.assertEqual(o["side"], "SELL")
        self.assertEqual(o["action_type"], "CLOSE_ALL")
        self.assertEqual(o["sell_ratio"], "1.0")
        self.assertEqual(o["urgency"], "FORCE_EXIT")

    def test_deterministic_order_id(self):
        cfg = base_cfg(Path("."))
        now = datetime.now(SH)
        a = build_order(cfg, "159253.SZ", "OPEN_BUY", 1000, cycle_doc([]), "2026-12-01", now, ref_price="1.05")
        b = build_order(cfg, "159253.SZ", "OPEN_BUY", 1000, cycle_doc([]), "2026-12-01", now, ref_price="1.05")
        self.assertEqual(a["client_order_id"], b["client_order_id"])


class ObserveAndPublishTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def _bridge(self, cfg, ledger=None):
        ledger = ledger or BridgeLedger(self.root / "bridge.sqlite")
        self.addCleanup(ledger.close)
        return SignalBridge(cfg, DictStore(cycle=cfg["_cycle"]), ledger)

    def test_observe_dry_run_plans_but_no_side_effect(self):
        cfg = base_cfg(self.root)
        cfg["trigger_boundary"] = DRY_RUN
        cfg["_cycle"] = cycle_doc([open_pos("159253.SZ", 1000)])
        write_snapshot(self.root, [dict(symbol="159253.SZ", total_shares=0, market_value="0.00")])
        br = self._bridge(cfg)
        obs = br.observe()
        # dry_run blocks before planning
        self.assertEqual(obs["planned"], [])
        self.assertIn("DRY_RUN", obs["blocked"][0])
        # no lock was taken
        self.assertEqual(br._lock_map(), {})

    def test_observe_full_auto_plans(self):
        cfg = base_cfg(self.root)
        cfg["_cycle"] = cycle_doc([open_pos("159253.SZ", 1000)])
        write_snapshot(self.root, [dict(symbol="159253.SZ", total_shares=0, market_value="0.00")])
        br = self._bridge(cfg)
        obs = br.observe()
        self.assertEqual(len(obs["planned"]), 1)
        self.assertEqual(obs["planned"][0]["action"], "OPEN_BUY")
        # observe is side-effect free: no lock, no emitted marker
        self.assertEqual(br._lock_map(), {})
        self.assertFalse(br.ledger.emitted(obs["planned"][0]["order"]["client_order_id"]))

    def test_publish_order_writes_atomically(self):
        cfg = base_cfg(self.root)
        cfg["queue_root"] = str(self.root / "queue")
        cfg["_cycle"] = cycle_doc([open_pos("159253.SZ", 1000)])
        write_snapshot(self.root, [dict(symbol="159253.SZ", total_shares=0, market_value="0.00")])
        ledger = BridgeLedger(self.root / "bridge.sqlite")
        self.addCleanup(ledger.close)
        br = SignalBridge(cfg, DictStore(cycle=cfg["_cycle"]), ledger)
        emitted = br.run_pass()
        self.assertEqual(len(emitted), 1)
        pending_dir = self.root / "queue" / "pending"
        files = list(pending_dir.iterdir())
        self.assertEqual(len(files), 1)
        self.assertTrue(files[0].name.endswith(".json"))
        self.assertFalse(any(f.name.startswith(".tmp.") for f in files))
        # no half-written temp remains
        content = json.loads(files[0].read_text(encoding="utf-8"))
        self.assertEqual(content["client_order_id"], emitted[0]["client_order_id"])


class ScaleCapTests(unittest.TestCase):
    """Hidden-risk #1: simulated 10700-lot target must be clamped to live money
    before diffing, so Windows never truncates and the next diff never re-buys."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def _bridge(self, cfg):
        ledger = BridgeLedger(self.root / "bridge.sqlite")
        self.addCleanup(ledger.close)
        return SignalBridge(cfg, DictStore(cycle=cfg["_cycle"]), ledger)

    def test_buy_target_clamped_to_single_symbol_cap(self):
        # Simulated target 10700 lots at 1.05 -> ~11235 CNY, far above a 5000 cap.
        cfg = base_cfg(self.root)
        cfg["max_position_cny"] = "5000"
        cfg["live_scale_ratio"] = 1.0
        cfg["_cycle"] = cycle_doc([open_pos("159253.SZ", 10700)])
        write_snapshot(self.root, [dict(symbol="159253.SZ", total_shares=0, market_value="0.00")])
        br = self._bridge(cfg)
        obs = br.observe()
        self.assertEqual(len(obs["planned"]), 1)
        shares = obs["planned"][0]["shares"]
        # 5000 / 1.05 = 4761.9 -> floor to 100-lot => 4700
        self.assertEqual(shares, 4700)
        self.assertLessEqual(shares * 1.05, 5000)

    def test_scaled_target_rounds_down_to_unit(self):
        cfg = base_cfg(self.root)
        cfg["live_scale_ratio"] = 0.01  # 10700 -> 107 -> floor to 100
        cfg["_cycle"] = cycle_doc([open_pos("159253.SZ", 10700)])
        write_snapshot(self.root, [dict(symbol="159253.SZ", total_shares=0, market_value="0.00")])
        br = self._bridge(cfg)
        obs = br.observe()
        self.assertEqual(obs["planned"][0]["shares"], 100)

    def test_below_unit_emits_nothing(self):
        # 0.001 scale -> 10 lots -> floor to 0 -> must NOT emit (else infinite re-buy).
        cfg = base_cfg(self.root)
        cfg["live_scale_ratio"] = 0.001
        cfg["_cycle"] = cycle_doc([open_pos("159253.SZ", 10700)])
        write_snapshot(self.root, [dict(symbol="159253.SZ", total_shares=0, market_value="0.00")])
        br = self._bridge(cfg)
        obs = br.observe()
        self.assertEqual(obs["planned"], [])
        self.assertTrue(any("BELOW_LIVE_UNIT" in b for b in obs["blocked"]))


class IdempotencyRetryTests(unittest.TestCase):
    """Hidden-risk #3: a terminal-but-unfilled order must be retryable with a new
    client_order_id, not silently swallowed by insert-or-ignore dedup."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def _bridge(self, cfg, ledger):
        return SignalBridge(cfg, DictStore(cycle=cfg["_cycle"]), ledger)

    def test_attempt_counter_changes_id_across_retries(self):
        cfg = base_cfg(self.root)
        cfg["queue_root"] = str(self.root / "queue")
        cfg["_cycle"] = cycle_doc([open_pos("159253.SZ", 1000)])
        write_snapshot(self.root, [dict(symbol="159253.SZ", total_shares=0, market_value="0.00")])
        ledger = BridgeLedger(self.root / "bridge.sqlite")
        self.addCleanup(ledger.close)
        br = self._bridge(cfg, ledger)

        # First emission: attempt 0.
        first = br.run_pass()
        self.assertEqual(len(first), 1)
        id0 = first[0]["client_order_id"]

        # Simulate terminal-but-unfilled: unlock + bump attempt, position still short.
        ledger.unlock("159253.SZ")
        cfg["attempt"] = 1
        second = br.run_pass()
        self.assertEqual(len(second), 1)
        id1 = second[0]["client_order_id"]
        self.assertNotEqual(id0, id1)

    def test_same_attempt_is_idempotent(self):
        cfg = base_cfg(self.root)
        cfg["queue_root"] = str(self.root / "queue")
        cfg["_cycle"] = cycle_doc([open_pos("159253.SZ", 1000)])
        write_snapshot(self.root, [dict(symbol="159253.SZ", total_shares=0, market_value="0.00")])
        ledger = BridgeLedger(self.root / "bridge.sqlite")
        self.addCleanup(ledger.close)
        br = self._bridge(cfg, ledger)
        first = br.run_pass()
        self.assertEqual(len(first), 1)
        # Without unlock, second pass is blocked by the in-flight lock (idempotent).
        second = br.run_pass()
        self.assertEqual(second, [])


if __name__ == "__main__":
    unittest.main()


class NonStrategyIsolationTests(unittest.TestCase):
    def test_non_strategy_holding_excluded_from_asset_base_and_diff(self):
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            snap_path = td / "latest_snapshot.json"
            from datetime import timezone, timedelta
            now = datetime(2026, 12, 2, 10, 30, tzinfo=timezone(timedelta(hours=8)))
            snap_doc = {
                "snapshot_at": now.isoformat(),
                "total_asset": "100000",
                "positions": [
                    {"symbol": "000833.SZ", "total_shares": 1000, "sellable_shares": 1000, "market_value": "50000"},
                ],
                "quotes": {
                    "512480.SH": {"ask": "1.00", "bid": "0.999", "at": now.isoformat(), "tradeable": True},
                },
            }
            snap_path.write_bytes(json.dumps(snap_doc).encode())
            cfg = base_cfg(td)
            cfg["actual_snapshot_path"] = str(snap_path)
            cfg["trigger_boundary"] = FULL_AUTO
            cfg["allowed_etfs"] = ["512480.SH"]
            cfg["position_pct_of_asset"] = 0.10
            cfg["max_position_cny"] = "10000"
            cfg["budget_cny"] = "10000"
            store = DictStore(cycle={
                "positions": [{"etf": "512480.SH", "status": "OPEN", "book": {"lots": [{"remaining": 20000}]}}],
            })
            ledger = BridgeLedger(td / "bridge.sqlite")
            try:
                br = SignalBridge(cfg, store, ledger, now_fn=lambda: now)
                obs = br.observe()
                # strategy_asset_base = 100000 - 50000 = 50000 -> 10% = 5000 CNY -> 5000 shares (not 10000)
                self.assertEqual(obs["strategy_asset_base"], "50000")
                self.assertEqual(obs["non_strategy_market_value"], "50000")
                self.assertEqual(obs["non_strategy_actual"], {"000833.SZ": 1000})
                planned_syms = [x["symbol"] for x in obs["planned"]]
                self.assertEqual(planned_syms, ["512480.SH"])
                self.assertEqual(obs["planned"][0]["shares"], 5000)
            finally:
                ledger.close()
