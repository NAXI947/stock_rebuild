"""D7: Section 2.8 full-chain rehearsal using 515980.SH (anchor 0.744, cap 0.746)."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
from pathlib import Path
import tempfile
import unittest

from modules.strategy_hermes import account_v22 as engine
from modules.strategy_hermes import entry_guard as eg
from modules.strategy_hermes import restriction_impacts as ri
from modules.strategy_hermes import strategy_policy as sp
from modules.strategy_hermes.simulator import Calendar, moment
from modules.strategy_hermes.stage2 import opportunity_scan as oscan
from modules.strategy_hermes.stage2 import v22_monitor, v22_replay
from modules.strategy_hermes.v22_views import _position_view
from qmt_bridge.live_follow import LiveFollower, LiveLedger
from qmt_bridge.pending_relay import Relay
from test_d2_entry_guard import DAYS, _policy_v3, _quote, _report_515980
from test_pending_relay import DirFiles, Pub, Tail, frame_line
from test_v226_staged_and_stop_recovery import COSTS, V226

DAY = "2026-12-31"
ETF = "515980.SH"
SH = timezone(timedelta(hours=8))


def _ts(hhmmss):
    return f"{DAY}T{hhmmss}+08:00"


def _fresh_state(mode="ENFORCE", recheck=2, wait_seconds=90):
    state = engine.account("50000.00", costs=COSTS, strategy_revision=V226)
    state["regime"] = "BEAR_DEFENSE"
    pol = _policy_v3(mode=mode, recheck=recheck, wait_seconds=wait_seconds)
    sp.apply_policy(
        state,
        dict(version=1, policy=pol, sha256=sp.fingerprint(pol), validator=sp.V3),
        _ts("09:00:00"),
    )
    return state


class FullChainRehearsalTests(unittest.TestCase):
    def test_section_2_8_515980_cap_three_branches_and_relay(self):
        cal = Calendar(DAYS)
        pol_eg = _policy_v3(mode="ENFORCE")["entry_guard"]
        # 0) Anchor 0.744 with 0.40% morning cap floors strictly to 0.746 (blocks 0.749).
        self.assertEqual(str(eg.compute_anchor_cap("0.744", "09:35", pol_eg)), "0.746")

        # Branch A: stale source clock at 09:41:15 waits; 09:41:16 ask1=0.745 fills immediately.
        st_a = _fresh_state("ENFORCE")
        v22_replay.apply(st_a, _report_515980(rid="rpt-0935"), cal)
        ord_a = st_a["orders"][0]
        self.assertEqual(ord_a["entry_cap_price"], "0.746")
        v22_replay.apply(
            st_a,
            _quote(_ts("09:41:15"), _ts("09:41:11"), book_at=_ts("09:41:14"), ask="0.749", bid="0.748", price="0.748"),
            cal,
        )
        self.assertEqual(ord_a["last_block"], "WAIT_MORNING_GATE")
        self.assertNotIn("entry_wait", ord_a)

        v22_replay.apply(
            st_a,
            _quote(_ts("09:41:16"), _ts("09:41:15"), book_at=_ts("09:41:16"), ask="0.745", bid="0.744", price="0.745"),
            cal,
        )
        self.assertEqual(ord_a["state"], "FILLED")
        pos_a = st_a["positions"][ETF]
        self.assertEqual(pos_a["raw_buy_price"], "0.745")
        self.assertGreater(Decimal(pos_a["book"]["fills"][0]["slippage_cny"]), 0)

        # Follower + Relay check on Branch A: ask jump to 0.749 blocks; normal 0.745 emits px="0.746".
        proj = _position_view(ETF, pos_a, st_a, moment(_ts("09:41:16")), [d.isoformat() for d in cal.days], {ETF: "AI ETF"}, st_a["orders"])
        proj["entry_cap_price"] = "0.746"
        proj["entry_valid_until"] = _ts("09:42:00")
        proj["entry_auth"] = {
            "cap_price": "0.746",
            "valid_until": _ts("09:42:00"),
            "current_ask1_cny": "0.745",
        }
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            for d in ("pending", "control", "receipts", "heartbeat", "snapshot/close"):
                (root / d).mkdir(parents=True, exist_ok=True)
            now = datetime(2026, 12, 31, 9, 41, 17, tzinfo=SH)
            cfg = dict(
                environment="prod", bridge_mode="live", account_alias="hermes-auto",
                trigger_boundary="full_auto", live_start_at=_ts("09:00:00"),
                queue_root=str(root), account_tail="9072",
                actual_snapshot_path=str(root / "snapshot" / "latest.json"),
            )

            class _Store:
                def __init__(self, positions):
                    self._p = positions

                def target_positions(self):
                    return {"metadata": {"report_id": "rpt-0935"}, "positions": self._p}

                def intraday_risk(self):
                    return dict(trade_date=DAY, state="NORMAL", evaluated_at=now.isoformat())

            ledger = LiveLedger(root / "live.sqlite")
            try:
                link = root / "link.json"
                link.write_text(json.dumps({"state": "ACTIVE"}), encoding="utf-8")
                pub, tail = Pub(), Tail()
                relay = Relay(
                    dict(
                        environment="prod", bridge_mode="live", account_alias="hermes-auto",
                        account_tail="9072", link_file=str(link), qmt_log_dir=str(root),
                        log_dir=str(root / "logs"),
                    ),
                    DirFiles(root), pub, root / "relay.sqlite", now_fn=lambda: now, log_tail=tail,
                )
                try:
                    snap = dict(
                        seq=1, at=now.isoformat(), snapshot_at=now.isoformat(), account_tail="9072",
                        total_asset="100000", cash_available="100000",
                        statuses=dict(ACCOUNT="OK", POSITION="OK", ORDER="OK", DEAL="OK"),
                        positions=[], orders=[], deals=[],
                    )
                    (root / "snapshot" / "latest.json").write_text(json.dumps(snap), encoding="utf-8")
                    tail.lines.extend(["HSHM ALIVE ver=HSHM-2.0.0 epoch=1 seq=0 dry=0 proto=2", frame_line(snap)])
                    relay.last_hb = 0
                    relay.step()

                    jumped = deepcopy(proj)
                    jumped["entry_auth"]["current_ask1_cny"] = "0.749"
                    f_blk = LiveFollower(cfg, _Store([jumped]), ledger, now_fn=lambda: now)
                    r_blk = f_blk.run_pass()
                    self.assertIn(f"{ETF}: ASK_ABOVE_ENTRY_CAP", r_blk["blocked"])
                    self.assertEqual(r_blk["emitted"], [])

                    f_ok = LiveFollower(cfg, _Store([proj]), ledger, now_fn=lambda: now)
                    r_ok = f_ok.run_pass()
                    self.assertEqual(len(r_ok["emitted"]), 1)
                    relay.step()
                    sig = [x for x in pub.signals if x["t"] == "ORDER"][0]
                    self.assertEqual((sig["sym"], sig["side"], sig["px"]), (ETF, "BUY", "0.746"))
                finally:
                    relay.db.close()
            finally:
                ledger.close()

        # Branch B: ask1=0.749 waits -> 25s and 28s independent 0.746 samples confirm and fill.
        st_b = _fresh_state("ENFORCE", recheck=2, wait_seconds=90)
        v22_replay.apply(st_b, _report_515980(rid="rpt-b"), cal)
        ord_b = st_b["orders"][0]
        v22_replay.apply(
            st_b,
            _quote(_ts("09:41:16"), _ts("09:41:15"), book_at=_ts("09:41:16"), ask="0.749", bid="0.745", price="0.749"),
            cal,
        )
        self.assertEqual(ord_b["state"], "PENDING")
        self.assertEqual(ord_b["last_block"], "WAIT_ENTRY_PRICE")
        # 25s: pullback sample 1.
        v22_replay.apply(
            st_b,
            _quote(_ts("09:41:41"), _ts("09:41:40"), book_at=_ts("09:41:41"), ask="0.746", bid="0.745", price="0.746"),
            cal,
        )
        self.assertEqual(ord_b["state"], "PENDING")
        self.assertEqual(ord_b["last_block"], "WAIT_ENTRY_RECOVERY")
        self.assertEqual(len(ord_b["entry_wait"]["recovery_samples"]), 1)
        # Duplicate book_observed_at does NOT increment confirmation count.
        v22_replay.apply(
            st_b,
            _quote(_ts("09:41:42"), _ts("09:41:41"), book_at=_ts("09:41:41"), ask="0.746", bid="0.745", price="0.746"),
            cal,
        )
        self.assertEqual(ord_b["state"], "PENDING")
        self.assertEqual(len(ord_b["entry_wait"]["recovery_samples"]), 1)
        # 28s: second independent sample fills at raw_buy_price=0.746.
        v22_replay.apply(
            st_b,
            _quote(_ts("09:41:44"), _ts("09:41:43"), book_at=_ts("09:41:44"), ask="0.746", bid="0.745", price="0.746"),
            cal,
        )
        self.assertEqual(ord_b["state"], "FILLED")
        self.assertEqual(st_b["positions"][ETF]["raw_buy_price"], "0.746")

        # Branch C: outage past 90s -> independent expiry clock fires, late quote cannot revive.
        st_c = _fresh_state("ENFORCE", recheck=2, wait_seconds=90)
        v22_replay.apply(st_c, _report_515980(rid="rpt-c"), cal)
        v22_replay.apply(
            st_c,
            _quote(_ts("09:41:16"), _ts("09:41:15"), book_at=_ts("09:41:16"), ask="0.749", bid="0.748", price="0.748"),
            cal,
        )
        ord_c = st_c["orders"][0]
        events_seen = []

        class _MemStore:
            class _L:
                ns = "test:d7"

            ledger = _L()

            def read(self):
                return st_c

            def process(self, ev):
                events_seen.append(ev)
                v22_replay.apply(st_c, ev, cal)
                return st_c

        mon = v22_monitor.QuoteMonitor(
            _MemStore(), DAYS, lambda: {},
            lambda codes: (_ for _ in ()).throw(AssertionError("depth must not be called")),
            lambda: datetime.fromisoformat(_ts("09:42:50")), failure_threshold=3,
        )
        self.assertEqual(mon.sweep_expiry(), 1)
        self.assertEqual(ord_c["state"], "CANCELLED")
        self.assertEqual(ord_c["close_reason"], "ENTRY_WAIT_EXPIRED")
        self.assertEqual(events_seen[0]["kind"], "entry_expiry")
        # Late quote at 0.745 cannot revive cancelled order.
        v22_replay.apply(
            st_c,
            _quote(_ts("09:42:55"), _ts("09:42:54"), book_at=_ts("09:42:55"), ask="0.745", bid="0.744", price="0.745"),
            cal,
        )
        self.assertEqual(ord_c["state"], "CANCELLED")
        self.assertNotIn(ETF, st_c["positions"])

        # D5 scan check + D6 three-column summary check.
        scan = oscan.compute_scan(
            ns="ns:d7", trade_date=DAY, source_minute="09:41", source_at=_ts("09:41:16"),
            boards={"kaipanla:801001": {"observed_at": _ts("09:41:16"), "return_ratio": "0.0064"}},
            must_keep=["kaipanla:801001"],
        )
        self.assertEqual(scan["coverage"]["must_keep_omitted"], 0)
        summary = ri.evaluate_entry_opportunities(
            [
                {"opportunity_id": "opp-a", "trade_date": DAY, "etf": ETF, "trial_group": "SHADOW",
                 "would_block": False, "status": "FILLED", "checks_count": 1},
                {"opportunity_id": "opp-b", "trade_date": DAY, "etf": ETF, "trial_group": "ENFORCE",
                 "status": "FILLED", "checks_count": 3},
                {"opportunity_id": "opp-c", "trade_date": DAY, "etf": ETF, "trial_group": "ENFORCE",
                 "status": "EXPIRED", "checks_count": 1},
            ],
            actual_fills={"opp-a": {"net_pnl_cny": "0.00"}},
            sim_outcomes={
                "opp-b": {"counterfactual_impact_cny": "60.00"},
                "opp-c": {"counterfactual_impact_cny": "180.00"},
            },
            portfolio_delta_cny="240.00",
        )
        self.assertEqual(summary["unique_opportunities"], 3)
        self.assertTrue(summary["three_columns"]["mutually_exclusive_do_not_sum"])
        self.assertEqual(summary["totals_by_caliber"]["COUNTERFACTUAL_BOOK"]["net_cny"], "240.00")


if __name__ == "__main__":
    unittest.main()
