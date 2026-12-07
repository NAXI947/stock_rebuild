"""Native rounds keep the sectors that serve ETF penetration; dropped active directions retire."""
from contextlib import nullcontext
from datetime import datetime
from decimal import Decimal
import json
import sqlite3
from types import SimpleNamespace
from unittest import TestCase

from modules.strategy_hermes.ledger import Ledger, encode
from modules.strategy_hermes.stage2.discovery import (
    MAX_NEW_DIRECTIONS, etf_mapped_sectors, market_median, retain_directions, select_directions,
)
from modules.strategy_hermes.stage2.octop_analyst import OctopAnalyst

AT = datetime.fromisoformat("2026-12-04T13:05:30+08:00")


def row(sid, change, *, held=False, pending=False, ready=False, products=True):
    product = dict(etf="159001.SZ", execution_eligibility="READY" if ready else "BLOCKED")
    return dict(sector_id=sid, held=held, current=[{"ref": sid}] if change is not None else [],
                facts=dict(board_return_ratio=None if change is None else str(change)),
                etf_options=dict(products=[product] if products else []),
                **({"pending_orders": [{"id": 1}]} if pending else {}))


class RetainDirections(TestCase):
    def test_keep_rules_drop_weak_and_retire_only_observed_active_directions(self):
        evidence = {sid: r for sid, r in (
            ("held", row("held", "-0.05", held=True)),
            ("pending", row("pending", "-0.04", pending=True)),
            ("fresh", row("fresh", "-0.01")),
            ("entry", row("entry", "-0.03")),
            ("strong", row("strong", "0.001")),
            ("ready", row("ready", "0.0001", ready=True)),
            ("weak", row("weak", "-0.02")),
            ("unseen", row("unseen", None)),
        )}
        active = {sid: dict(member=True, phase="WEAKEN") for sid in ("held", "weak", "unseen", "ready", "strong")}
        active["entry"] = dict(member=True, phase="STRENGTHEN")
        kept, meta = retain_directions(evidence, active, fresh={"fresh"}, median=Decimal("0.0005"), mapped=set())
        self.assertEqual(kept, ["held", "pending", "fresh", "entry", "strong", "ready"])
        self.assertEqual(meta["kept_reasons"]["ready"], ["READY_ETF_RISING"])
        self.assertEqual(meta["kept_reasons"]["strong"], ["ABOVE_MEDIAN"])
        self.assertEqual({r["sector_id"]: r["reason"] for r in meta["dropped"]},
                         {"weak": "NOT_STRONG", "unseen": "NOT_OBSERVED"})
        self.assertEqual(meta["retired"], [dict(sector_id="weak", reason="AUTO_RETIRED_NOT_STRONG")])

    def test_capacity_orders_ready_then_mapping_then_return_and_keeps_held(self):
        evidence = {"held": row("held", "-0.01", held=True),
                    "a": row("a", "0.03", products=False), "b": row("b", "0.01", products=False),
                    "c": row("c", "0.02", ready=True), "m": row("m", "0.005", products=False)}
        active = {sid: dict(member=True, phase="MAINTAIN") for sid in evidence}
        kept, meta = retain_directions(evidence, active, fresh=set(), median=Decimal("0"), mapped={"m"}, limit=3)
        self.assertEqual(kept, ["held", "c", "m"])
        self.assertEqual({r["sector_id"] for r in meta["retired"]}, {"a", "b"})
        self.assertTrue(all(r["reason"] == "AUTO_RETIRED_CAPACITY" for r in meta["retired"]))

    def test_without_market_median_nothing_is_dropped(self):
        evidence = {"weak": row("weak", "-0.02")}
        kept, meta = retain_directions(evidence, {"weak": dict(member=True)}, fresh=set(), median=None, mapped=set())
        self.assertEqual(kept, ["weak"])
        self.assertEqual(meta["status"], "MARKET_MEDIAN_UNAVAILABLE")
        self.assertEqual(meta["retired"], [])


class DiscoveryChannel(TestCase):
    def boards(self):
        return {f"kaipanla:{800000+i}": dict(sector_id=f"kaipanla:{800000+i}", sector_name=f"board{i}",
                                               observed_at=AT.isoformat(), source_batch="batch",
                                               return_ratio=str((i - 15) / 1000), strength=str(i))
                for i in range(30)}

    def test_whitelisted_sector_stronger_than_median_joins_outside_top_movers(self):
        boards = self.boards()
        median = market_median(boards, AT)
        self.assertEqual(median, Decimal("-0.0005"))
        strong, weak = "kaipanla:800016", "kaipanla:800010"
        selected, scope = select_directions(boards, {}, [], AT, etf_mapped={strong, weak})
        self.assertIn(strong, selected)
        self.assertNotIn(weak, selected)
        self.assertEqual(scope["etf_strong_added"], [strong])
        self.assertEqual(len(scope["fresh"]), MAX_NEW_DIRECTIONS)
        self.assertEqual(etf_mapped_sectors({"etf_taxonomy": {"rows": [{"sector_id": strong}, {}]}}), {strong})

    def test_prepare_retains_strong_sectors_and_records_retirement(self):
        boards = self.boards()
        market = SimpleNamespace(observed_at=AT.isoformat(), snapshot_id="market",
                                 body=dict(sectors=list(boards.values()), quality={}))
        empty_db = SimpleNamespace(execute=lambda sql, args: [])
        ledger = SimpleNamespace(ns="test:retention", _connect=lambda: nullcontext(empty_db))
        analyst = OctopAnalyst(ledger, {"sectors": {}, "version": "empty"}, market, None, AT)
        weak, mid = "kaipanla:800001", "kaipanla:800016"
        request = dict(active_directions={weak: dict(member=True, phase="WEAKEN"),
                                          mid: dict(member=True, phase="MAINTAIN")},
                       tracked_sectors=[], round_slot="13:05", trade_date="2026-12-04")
        output = analyst.prepare(request, None, retain=True)
        self.assertNotIn(weak, output["evidence"])
        self.assertIn(mid, output["evidence"])
        retention = output["discovery"]["retention"]
        self.assertEqual(retention["retired"], [dict(sector_id=weak, reason="AUTO_RETIRED_NOT_STRONG")])
        self.assertEqual(retention["kept_count"], len(output["evidence"]))
        full = analyst.prepare(request, None)
        self.assertIn(weak, full["evidence"])
        self.assertNotIn("retention", full["discovery"])


class RotationRetirement(TestCase):
    def test_report_retirement_leaves_chain_once_and_keeps_reported_sectors(self):
        db = sqlite3.connect(":memory:")
        db.execute("CREATE TABLE rotation(ns TEXT, sector_id TEXT, body TEXT, PRIMARY KEY(ns,sector_id))")
        for sid in ("weak", "reported", "gone"):
            member = sid != "gone"
            db.execute("INSERT INTO rotation VALUES (?,?,?)", ("ns", sid, encode(dict(
                member=member, phase="WEAKEN", streak=3, seen=["k"], report_id="r0"))))
        retired = [dict(sector_id=sid, reason="AUTO_RETIRED_NOT_STRONG") for sid in ("weak", "reported", "gone", "absent")]
        report = dict(id="r1", sectors={"reported": {"phase": "WEAKEN"}},
                      input_meta={"octop": {"discovery": {"retention": {"retired": retired}}}})
        Ledger._retire_directions(db, "ns", [report])
        Ledger._retire_directions(db, "ns", [dict(report, id="r2")])
        state = {sid: json.loads(body) for sid, body in db.execute("SELECT sector_id, body FROM rotation")}
        self.assertFalse(state["weak"]["member"])
        self.assertEqual((state["weak"]["retired_reason"], state["weak"]["retired_report_id"]),
                         ("AUTO_RETIRED_NOT_STRONG", "r1"))
        self.assertEqual((state["weak"]["phase"], state["weak"]["streak"]), ("WEAKEN", 3))
        self.assertTrue(state["reported"]["member"])
        self.assertNotIn("retired_reason", state["gone"])
        Ledger._retire_directions(db, "ns", [dict(id="r3", sectors={})])
