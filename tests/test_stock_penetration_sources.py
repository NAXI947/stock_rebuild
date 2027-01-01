"""Unit & contract tests for §2 signal intake, multi-sector grouping, switches, and revision attribution (A01, A02, A06, A07)."""
import ast
from datetime import datetime
from pathlib import Path
import unittest

from modules.stock_penetration import PenetrationSwitches
from modules.stock_penetration.consumer import StockPenetrationConsumer
from modules.stock_penetration.metrics import group_red_light_by_revision
from modules.stock_penetration.sources import (
    extract_gates,
    extract_signals_and_runs,
    resolve_account_revision,
    validate_report_bundle,
)
from modules.strategy_hermes.simulator import CHINA


def _make_bundle(
    *,
    report_id="rpt-1",
    trade_date="2026-12-25",
    slot="10:35",
    contract="eligible-entries-v1",
    choices=None,
    sectors_payload=None,
    pair_facts=None,
    evidence=None,
    analysis_sectors=None,
    mapping_products=None,
    entry_admission=None,
):
    cutoff = datetime.fromisoformat(f"{trade_date}T{slot}:20+08:00")
    return {
        "ns": "stock-v4:test:sp",
        "report_id": report_id,
        "source_run_id": "run-uuid-1",
        "trade_date": trade_date,
        "slot": slot,
        "payload_slot": slot,
        "updated_at": datetime.fromisoformat(f"{trade_date}T{slot}:50+08:00"),
        "report_at": datetime.fromisoformat(f"{trade_date}T{slot}:45+08:00"),
        "data_as_of": datetime.fromisoformat(f"{trade_date}T{slot}:10+08:00"),
        "cutoff": cutoff,
        "request_trade_date": trade_date,
        "request_slot": slot,
        "contract": contract,
        "mapping_version": "map-v1",
        "payload_mapping_version": "map-v1",
        "market_snapshot_id": "snap-1",
        "payload_octop": {
            "market_snapshot_id": "snap-1",
            "input_cutoff": cutoff.isoformat(),
            "etf_choices": choices or {},
            "buy_priority_order": [],
            "buy_priority_etfs": {},
            "buy_priority_warnings": {},
            "buy_priority_submitted": {},
            "buy_priority_demoted": {},
        },
        "payload_sectors": sectors_payload or {},
        "payload_entry_admission": entry_admission or {},
        "mapping_products": mapping_products or {},
        "mapping_weights": {},
        "mapping_sectors": {},
        "pair_facts": pair_facts or {},
        "evidence": evidence or {},
        "analysis_sectors": analysis_sectors or [],
        "stock_research": {},
        "calendar": [trade_date],
    }


def _admitted_product(index_code="000905.SH"):
    return {
        "index_code": index_code,
        "list_status": "L",
        "trade_unit": 100,
        "rule": {
            "verified": True,
            "verified_at": "2026-12-01T00:00:00+08:00",
            "scope": "domestic_passive_sector",
            "index_code": index_code,
            "settlement_cycle": "T+1",
            "price_limit_ratio": "0.1",
            "review_required": False,
        },
    }


def _opt(etf, index_code="000905.SH", price="1.000", prev="0.990", obs="2026-12-25T10:35:05+08:00", elig="READY"):
    return {
        "etf": etf,
        "index": index_code,
        "execution_eligibility": elig,
        "quote": {"price_cny": price, "prev_close": prev, "observed_at": obs, "source": "tickflow"},
    }


class StockPenetrationSourcesTest(unittest.TestCase):
    def test_A01_switches_gate_stages_and_zero_direct_http_imports(self):
        sw_off = PenetrationSwitches.from_env({})
        self.assertFalse(sw_off.p1_active)
        self.assertFalse(sw_off.p2_active)
        self.assertFalse(sw_off.p3_fixed_active)
        self.assertFalse(sw_off.p3_exit_active)

        sw_sub = PenetrationSwitches.from_env({"STK_PEN_ENABLED": "false", "STK_PEN_SAMPLING": "true", "STK_PEN_FIXED": "true"})
        self.assertFalse(sw_sub.p2_active)
        self.assertFalse(sw_sub.p3_fixed_active)

        sw_p12 = PenetrationSwitches.from_env({"STK_PEN_ENABLED": "true", "STK_PEN_SAMPLING": "true"})
        self.assertTrue(sw_p12.p1_active)
        self.assertTrue(sw_p12.p2_active)
        self.assertFalse(sw_p12.p3_fixed_active)
        self.assertFalse(sw_p12.p3_exit_active)

        consumer = StockPenetrationConsumer(None, ["2026-12-25"], switches=sw_off)
        st = consumer.tick()
        self.assertEqual(st["reports_claimed"], 0)
        self.assertEqual(st["demands_processed"], 0)
        self.assertEqual(st["fixed_updated"], 0)
        self.assertEqual(st["exits_replayed"], 0)

        # Static import fence: zero direct HTTP/SDK imports in modules/stock_penetration.
        forbidden_roots = {"requests", "httpx", "tushare", "websockets"}
        forbidden_modules = {"urllib.request", "urllib.error", "http.client", "http.server"}
        pkg_dir = Path(__file__).resolve().parents[1] / "modules" / "stock_penetration"
        for py in pkg_dir.glob("*.py"):
            tree = ast.parse(py.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        self.assertNotIn(alias.name.split(".")[0], forbidden_roots, f"{py.name} imports {alias.name}")
                        self.assertNotIn(alias.name, forbidden_modules, f"{py.name} imports {alias.name}")
                elif isinstance(node, ast.ImportFrom) and node.module:
                    self.assertNotIn(node.module.split(".")[0], forbidden_roots, f"{py.name} imports from {node.module}")
                    self.assertNotIn(node.module, forbidden_modules, f"{py.name} imports from {node.module}")

        # Reverse import fence: core ETF files must never import modules.stock_penetration.
        hermes = Path(__file__).resolve().parents[1] / "modules" / "strategy_hermes"
        for rel in ("account_v22.py", "stage2/v22_worker.py", "stage2/v22_replay.py", "stage2/penetration.py"):
            text = (hermes / rel).read_text(encoding="utf-8")
            self.assertNotIn("stock_penetration", text, f"{rel} must not reverse-import stock_penetration")

    def test_A02_ready_signal_survives_downstream_blocks_and_pending_is_not_primary(self):
        bundle = _make_bundle(
            choices={"kaipanla:801001": ["512480.SH"], "kaipanla:801002": ["512690.SH"]},
            sectors_payload={
                "kaipanla:801001": {"phase": "NEW", "evidence_key": "ev-1"},
                "kaipanla:801002": {"phase": "STRENGTHEN", "evidence_key": "ev-2"},
            },
            mapping_products={"512480.SH": _admitted_product(), "512690.SH": _admitted_product()},
            pair_facts={
                "kaipanla:801001": {"512480.SH": {"entry_allowed": True}},
                "kaipanla:801002": {"512690.SH": {"entry_allowed": False}},
            },
            evidence={
                "kaipanla:801001": {"etf_options": {"products": [_opt("512480.SH", elig="READY")]}},
                "kaipanla:801002": {"etf_options": {"products": [_opt("512690.SH", elig="PENDING")]}},
            },
            entry_admission={"512480.SH": {"status": "REJECTED", "reason": "TRADE_UNIT_CHANGED"}},
        )
        self.assertEqual(validate_report_bundle(bundle), ("OK", None))
        bundle["parent_quotes"] = {"512480.SH": dict(observed_at=_opt("512480.SH")["quote"]["observed_at"], high_cny="1.021")}
        runs = {r["etf"]: r for r in extract_signals_and_runs(bundle)}
        self.assertEqual(runs["512480.SH"]["etf_frozen_quote"]["stock_day_high"], "1.021")
        bundle["parent_quotes"]["512480.SH"]["observed_at"] = "2026-12-25T10:35:06+08:00"
        other = {r["etf"]: r for r in extract_signals_and_runs(bundle)}
        self.assertIsNone(other["512480.SH"]["etf_frozen_quote"]["stock_day_high"])
        # Downstream publication rejection must NOT exclude 512480.SH primary run.
        self.assertTrue(runs["512480.SH"]["is_primary"])
        self.assertEqual(runs["512480.SH"]["status"], "PENDING")
        # PENDING / entry_allowed=false stays diagnostic only.
        self.assertFalse(runs["512690.SH"]["is_primary"])
        self.assertEqual(runs["512690.SH"]["status"], "NOT_READY")

        # Unknown contract is isolated.
        bad = _make_bundle(contract="legacy-v0")
        self.assertEqual(validate_report_bundle(bad), ("ISOLATED", "UNSUPPORTED_CONTRACT"))

    def test_A06_multi_sector_same_etf_produces_single_run_and_isolates_quote_conflict(self):
        choices_a = {"kaipanla:801210": ["159613.SZ"], "kaipanla:801388": ["159613.SZ"]}
        choices_b = {"kaipanla:801388": ["159613.SZ"], "kaipanla:801210": ["159613.SZ"]}
        common = dict(
            sectors_payload={
                "kaipanla:801210": {"phase": "NEW", "evidence_key": "ev-a"},
                "kaipanla:801388": {"phase": "STRENGTHEN", "evidence_key": "ev-b"},
            },
            mapping_products={"159613.SZ": _admitted_product("399976.SZ")},
            pair_facts={
                "kaipanla:801210": {"159613.SZ": {"entry_allowed": True}},
                "kaipanla:801388": {"159613.SZ": {"entry_allowed": True}},
            },
            evidence={
                "kaipanla:801210": {"etf_options": {"products": [_opt("159613.SZ", "399976.SZ")]}},
                "kaipanla:801388": {"etf_options": {"products": [_opt("159613.SZ", "399976.SZ")]}},
            },
        )
        runs_a = extract_signals_and_runs(_make_bundle(choices=choices_a, **common))
        runs_b = extract_signals_and_runs(_make_bundle(choices=choices_b, **common))
        self.assertEqual(len(runs_a), 1)
        self.assertEqual(len(runs_a[0]["signals"]), 2)
        self.assertEqual(runs_a, runs_b)  # Order-independent.

        # Cross-sector quote price conflict MUST isolate.
        conflict_bundle = _make_bundle(
            choices=choices_a,
            sectors_payload=common["sectors_payload"],
            mapping_products=common["mapping_products"],
            pair_facts=common["pair_facts"],
            evidence={
                "kaipanla:801210": {"etf_options": {"products": [_opt("159613.SZ", "399976.SZ", price="1.000")]}},
                "kaipanla:801388": {"etf_options": {"products": [_opt("159613.SZ", "399976.SZ", price="1.005")]}},
            },
        )
        conflict_runs = extract_signals_and_runs(conflict_bundle)
        self.assertEqual(conflict_runs[0]["status"], "ISOLATED")
        self.assertEqual(conflict_runs[0]["error_code"], "INPUT_CONFLICT")
        self.assertFalse(conflict_runs[0]["is_primary"])

    def test_A07_account_revision_resolution_and_partitioned_red_light_stats(self):
        account_body = {
            "revision_history": [
                {"id": "v224-20261217", "previous": "v223-20261216", "effective_at": "2026-12-17T09:00:00+08:00"},
                {"id": "v225-20261225", "previous": "v224-20261217", "effective_at": "2026-12-25T09:00:00+08:00"},
            ],
            "audit": [
                {"event": "rpt-1", "etf": "512480.SH", "reason": "SKIP_INTRADAY_SYS_RISK", "regime": "RANGE_ROTATION", "sys_risk_state": "RED"},
                {"event": "rpt-2", "etf": "512800.SH", "reason": "DAILY_TREND_UNKNOWN", "regime": "RANGE_ROTATION"},
            ],
            "orders": [],
            "positions": {},
            "closed_cycles": [],
        }
        r1, _ = resolve_account_revision(account_body, datetime.fromisoformat("2026-12-24T14:35:00+08:00"))
        r2, _ = resolve_account_revision(account_body, datetime.fromisoformat("2026-12-25T09:35:00+08:00"))
        r0, _ = resolve_account_revision(account_body, datetime.fromisoformat("2026-12-16T10:35:00+08:00"))
        self.assertEqual((r0, r1, r2), ("v223-20261216", "v224-20261217", "v225-20261225"))

        # Broken revision chain -> UNKNOWN.
        broken = {"revision_history": [
            {"id": "v224-20261217", "previous": "v223-20261216", "effective_at": "2026-12-17T09:00:00+08:00"},
            {"id": "v225-20261225", "previous": "wrong-prev", "effective_at": "2026-12-25T09:00:00+08:00"},
        ]}
        rb, _ = resolve_account_revision(broken, datetime.fromisoformat("2026-12-25T10:35:00+08:00"))
        self.assertEqual(rb, "UNKNOWN")

        # Warning-only audit never counts as BLOCKED_RED_LIGHT or PASSED_ETF.
        bundle = _make_bundle(
            report_id="rpt-2",
            choices={"kaipanla:801027": ["512800.SH"]},
            sectors_payload={"kaipanla:801027": {"phase": "NEW", "evidence_key": "ev-w"}},
            mapping_products={"512800.SH": _admitted_product()},
            pair_facts={"kaipanla:801027": {"512800.SH": {"entry_allowed": True}}},
            evidence={"kaipanla:801027": {"etf_options": {"products": [_opt("512800.SH")]}}},
        )
        run = extract_signals_and_runs(bundle)[0]
        gates = extract_gates(bundle, run, account_body, r2)
        sim_groups = {g["reason_group"] for g in gates if g["layer"] == "SIM_ACCOUNT"}
        self.assertEqual(sim_groups, {"WARNING_ONLY"})

        # Red-light grouping must stay partitioned by account_revision.
        grouped = group_red_light_by_revision([
            {"account_revision": "v224-20261217", "gate_group": "BLOCKED_RED_LIGHT", "etf_net_close": "0.01"},
            {"account_revision": "v225-20261225", "gate_group": "BLOCKED_RED_LIGHT", "etf_net_close": "-0.02"},
        ])
        self.assertEqual([g["account_revision"] for g in grouped], ["v224-20261217", "v225-20261225"])
        self.assertEqual(grouped[0]["groups"]["BLOCKED_RED_LIGHT"]["net_close_summary"]["mean"], "0.01000000")
        self.assertEqual(grouped[1]["groups"]["BLOCKED_RED_LIGHT"]["net_close_summary"]["mean"], "-0.02000000")


if __name__ == "__main__":
    unittest.main()
