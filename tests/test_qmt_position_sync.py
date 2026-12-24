"""Tests for read-only QMT live position snapshot sync, non-strategy isolation,
idempotent actual_trades ingestion, and /api/v1/workspace/qmt-sync."""
from dataclasses import replace
from io import BytesIO
import json
import os
import unittest
from uuid import uuid4
from unittest.mock import patch

from modules.strategy_hermes import account_v22, actual_trades, qmt_position_sync
from modules.strategy_hermes.simulator import CHINA, moment
from modules.strategy_hermes.stage2.postgres import PostgresLedger
from modules.strategy_hermes.stage2.settings import Settings
from modules.strategy_hermes.workspace_web import API, application

ENV = os.environ.get("STAGE2_TEST_ENV_FILE")
ALLOWED = ["159253.SZ", "515220.SH", "512480.SH", "512800.SH", "515880.SH", "159805.SZ"]
DAYS = ("2026-12-01", "2026-12-02", "2026-12-03")


def _sample_snapshot(snapshot_at="2026-12-02T15:15:40+08:00"):
    return dict(
        account_alias="stage-auto",
        account_tail="9072",
        snapshot_at=snapshot_at,
        reported_at=snapshot_at,
        statuses=dict(ACCOUNT="OK", POSITION="OK", ORDER="OK", DEAL="OK"),
        cash_available="76793.68",
        cash_frozen="0",
        total_asset="78330.88",
        positions=[
            dict(symbol="515880.SH", total_shares=100, sellable_shares=0,
                 frozen_shares=0, market_value="45.2", unit_cost="0.4480001", float_profit="0.4"),
            dict(symbol="000833.SZ", total_shares=100, sellable_shares=100,
                 frozen_shares=0, market_value="1491", unit_cost="38.9250001", float_profit="-9"),
        ],
        orders_count=2,
        deals_count=3,
        deals=[
            dict(id="0000060004825245", sysid="320995", remark="a93715bb7af17c8ca6e28048",
                 symbol="515880.SH", side="BUY", quantity=100, price="0.448",
                 amount="44.8", day="20261202", time="111517"),
            dict(id="0106000034929599", sysid="320472", remark="0263a870ace1c0260d1a8418",
                 symbol="159805.SZ", side="SELL", quantity=100, price="1.053",
                 amount="105.3", day="20261202", time="111446"),
            dict(id="9999000011112222", sysid="320999", remark="",
                 symbol="000833.SZ", side="BUY", quantity=100, price="15.0",
                 amount="1500", day="20261202", time="100000"),
        ],
    )


class ClassifySnapshotTests(unittest.TestCase):
    def test_non_strategy_excluded_from_asset_base_and_tagged_readonly(self):
        norm = qmt_position_sync.classify_snapshot(_sample_snapshot(), ALLOWED)
        self.assertEqual(norm["total_asset"], "78330.88")
        self.assertEqual(norm["non_strategy_market_value"], "1491")
        self.assertEqual(norm["strategy_asset_base"], "76839.88")
        self.assertEqual([p["symbol"] for p in norm["strategy_positions"]], ["515880.SH"])
        self.assertEqual([p["symbol"] for p in norm["non_strategy_positions"]], ["000833.SZ"])
        self.assertTrue(norm["non_strategy_positions"][0]["read_only"])
        self.assertTrue(norm["non_strategy_positions"][0]["excluded_from_strategy"])

    def test_skipped_cycles_are_optional_display_metadata(self):
        snap = _sample_snapshot()
        self.assertEqual(qmt_position_sync.classify_snapshot(snap, ALLOWED)["skipped_cycles"], {})
        good = dict(etf="159613.SZ", reason="SKIP_INTRADAY_SYS_RISK", skipped_at="2026-12-16T14:38:48.909472+08:00",
                    capital="75411.10")
        snap["skipped_cycles"] = {
            "v22:159613.SZ:2026-12-16": good,                                 # an ETF the account never held
            "no-capital": dict(good, capital=None), "bad-capital": dict(good, capital="-1"),
            "float-capital": dict(good, capital=75411.1), "bad-etf": dict(good, etf="159613"),
            "bad-reason": dict(good, reason="not a code"), "bad-clock": dict(good, skipped_at="2026-12-16 14:38"),
            "naive-clock": dict(good, skipped_at="2026-12-16T14:38:48"), "not-a-row": "x", "": good,
        }
        result = qmt_position_sync.classify_snapshot(snap, ALLOWED)["skipped_cycles"]
        self.assertEqual(result["v22:159613.SZ:2026-12-16"], good)
        self.assertEqual(sorted(result), ["bad-capital", "float-capital", "no-capital", "v22:159613.SZ:2026-12-16"])
        self.assertEqual({result[key]["capital"] for key in ("bad-capital", "float-capital", "no-capital")}, {None})
        for junk in ([], "x", None, 3):
            snap["skipped_cycles"] = junk
            self.assertEqual(qmt_position_sync.classify_snapshot(snap, ALLOWED)["skipped_cycles"], {})

    def test_red_light_cycle_without_a_ratio_is_not_a_target_to_resolve(self):
        sym = "515880.SH"
        cycle = dict(id="key", etf=sym, status="OPEN", sys_risk_at_open=True, book=dict(lots=[dict(remaining=300)]))

        def resolve(follow=None):
            return qmt_position_sync._strategy_open_targets(None, None, follow or {}, snapshot_view=dict(cycles=[cycle]))[sym]

        self.assertEqual((resolve().target, resolve().red_light), (None, True))
        cycle["status"] = "WAIT_EXIT"
        self.assertTrue(resolve().red_light)
        # A cycle the follower did buy keeps its target, and one that closed has nothing left to show.
        cycle["status"] = "OPEN"
        followed = resolve({"key": dict(etf=sym, k="2")})
        self.assertEqual((followed.target, followed.red_light), (600, False))
        cycle["sys_risk_at_open"] = False
        self.assertFalse(resolve().red_light)

    def test_missing_invalid_or_unmatched_ratio_and_lots(self):
        sym = "515880.SH"
        cycle = dict(id="key", etf=sym, status="OPEN", book=dict(lots=[dict(remaining=300)]))

        def resolve(k, code=sym):
            snap = _sample_snapshot()
            snap["follow_cycles"] = {"key": dict(etf=code, k=k)}
            follow = qmt_position_sync.classify_snapshot(snap, ALLOWED)["follow_cycles"]
            return qmt_position_sync._strategy_open_targets(
                None, None, follow, snapshot_view=dict(cycles=[cycle]))[sym][2]

        self.assertEqual(resolve("0.999999999"), 200)
        self.assertIsNone(resolve("2", "159805.SZ"))
        for invalid in ("NaN", "0", "-1", None, "Infinity", "bad"):
            self.assertIsNone(resolve(invalid))
        for lots in ([], [dict(remaining=-1)], [dict(remaining=True)], [dict(remaining="100")]):
            cycle["book"]["lots"] = lots
            self.assertIsNone(resolve("2"))

    def test_exit_indicators_require_one_matching_held_cycle(self):
        cycle = dict(id="one", etf="515880.SH", status="OPEN", book=dict(lots=[dict(remaining=100)]))
        follow = {"one": dict(etf=cycle["etf"], k="1")}

        def matched(*cycles):
            return qmt_position_sync._strategy_open_targets(
                None, None, follow, snapshot_view=dict(cycles=cycles))[cycle["etf"]].cycle

        self.assertIs(matched(cycle), cycle)
        self.assertIsNone(matched(cycle, dict(cycle, id="other")))
        self.assertIsNone(matched(dict(cycle, id="other")))
        self.assertIsNone(matched(dict(cycle, status="CLOSED")))
        self.assertIsNone(matched(dict(cycle, book=dict(lots=[]))))
        self.assertEqual(matched(dict(cycle, status="WAIT_EXIT"))["status"], "WAIT_EXIT")

    def test_exit_quote_and_settlement_boundaries(self):
        now = moment("2026-12-14T10:33:33+08:00")
        lot = dict(remaining=100, sellable_from="2026-12-15")
        cycle = dict(id="one", status="OPEN", book=dict(lots=[lot]), valuation=dict(price_cny="0.407"))

        def indicators():
            return qmt_position_sync._exit_indicators(cycle, now, ["2026-12-14"], 60)

        self.assertIsNone(indicators())
        cycle["exit_view"] = dict(strategy_cost="0.404", quote_tradeable=True, arm_ratio="0.026", target_ratio="0.034")
        self.assertIsNone(indicators()["price"])
        for at in ("10:32:32", "10:33:34", "09:34:59"):
            cycle["exit_view"]["sampled_at"] = "2026-12-14T" + at + "+08:00"
            self.assertFalse(indicators()["quote_live"])
        self.assertFalse(indicators()["after_open"])
        cycle["exit_view"]["sampled_at"] = now.isoformat()
        self.assertTrue(indicators()["quote_live"])
        cycle["exit_view"]["quote_tradeable"] = False
        self.assertFalse(indicators()["quote_live"])
        cycle["exit_view"]["quote_tradeable"] = True
        self.assertEqual(indicators()["locked_until"], "2026-12-15")
        self.assertEqual(indicators()["arm_price"], "0.414504")
        self.assertEqual(indicators()["target_price"], "0.417736")
        lot.pop("sellable_from")
        self.assertIsNone(indicators()["locked_until"])
        cycle["valuation"]["price_cny"] = "0"
        self.assertFalse(indicators()["quote_live"])

    def test_incomplete_status_rejected(self):
        bad = _sample_snapshot()
        bad["statuses"]["POSITION"] = "ERR:AttributeError"
        with self.assertRaisesRegex(ValueError, "incomplete snapshot status"):
            qmt_position_sync.classify_snapshot(bad, ALLOWED)

    def test_five_digit_morning_deal_time_is_padded(self):
        self.assertEqual(qmt_position_sync._normalize_deal_time(dict(day="20261209", time="93009")),
                         "2026-12-09T09:30:09+08:00")
        self.assertEqual(qmt_position_sync._normalize_deal_time(dict(day="20261210", time="93807")),
                         "2026-12-10T09:38:07+08:00")
        self.assertEqual(qmt_position_sync._normalize_deal_time(dict(day="20261210", time="110445")),
                         "2026-12-10T11:04:45+08:00")
        for bad_time in ("99999", ""):
            with self.assertRaises(ValueError):
                qmt_position_sync._normalize_deal_time(dict(day="20261210", time=bad_time))


@unittest.skipUnless(ENV, "set STAGE2_TEST_ENV_FILE to run PostgreSQL sync tests")
class QmtPositionSyncIntegrationTests(unittest.TestCase):
    def setUp(self):
        settings = Settings.read(ENV)
        self.ns = f"stock-v4:test:qmt-sync-{uuid4().hex[:10]}"
        self.ledger = PostgresLedger(replace(settings, namespace=self.ns), "FROZEN")
        self.ledger.migrate()
        # LiveAccount creates this table lazily outside the core migrations.
        with self.ledger._connect() as conn, conn.transaction():
            conn.execute("""CREATE TABLE IF NOT EXISTS v22_accounts
                (ns text PRIMARY KEY, config jsonb NOT NULL, body jsonb NOT NULL)""")
        self.token = "t" * 32
        self.paused = False
        self.app = application(self.ledger, self.token, calendar=DAYS, paused=lambda: self.paused)

    def tearDown(self):
        with self.ledger._connect() as conn, conn.transaction():
            conn.execute("DELETE FROM v22_accounts WHERE ns=%s", (self.ns,))
            conn.execute("DELETE FROM qmt_live_snapshots WHERE ns=%s", (self.ns,))
            conn.execute("DELETE FROM actual_trades WHERE ns=%s", (self.ns,))
            conn.execute("DELETE FROM actual_fee_rules WHERE ns=%s", (self.ns,))

    def request(self, method, path, body=None, auth=True):
        raw = json.dumps(body).encode() if body is not None else b""
        env = {
            "REQUEST_METHOD": method,
            "PATH_INFO": path,
            "QUERY_STRING": "",
            "CONTENT_LENGTH": str(len(raw)),
            "CONTENT_TYPE": "application/json",
            "wsgi.input": BytesIO(raw),
        }
        if auth:
            env["HTTP_AUTHORIZATION"] = "Bearer " + self.token
        captured = {}
        def start(status, headers):
            captured["status"] = int(status.split()[0])
        chunks = b"".join(self.app(env, start))
        return captured["status"], chunks

    def test_frozen_exit_lines_via_api(self):
        # 2026-12-14 10:33:33 frozen strategy prices and QMT holdings, synthetic lots and ratios for new buys.
        at = "2026-12-14T10:33:33+08:00"
        days = ("2026-12-11", "2026-12-14", "2026-12-15")
        self.app = application(self.ledger, self.token, calendar=days)
        state = account_v22.account("50000")
        state["last_event_at"] = at
        snap = _sample_snapshot(at)
        snap.update(deals=[], positions=[], allowed_etfs=[], follow_cycles={})
        for sym, cost, broker, price, peak, atr, stop, arm, target, size, value in (
            ("159207.SZ", "1.236", "1.236", "1.259", "1.260", "0.012978", "1.205100", "0.015", "0.021", 14300, "18003.7"),
            ("512690.SH", "0.488", "0.488", "0.487", "0.491", "0.024590", "0.475800", "0.015", "0.021", 35900, "17483.3"),
            ("515880.SH", "0.404", "0.414", "0.407", "0.412", "0.061771", "0.385820", "0.026", "0.034", 43500, "17704.5"),
        ):
            old = sym == "159207.SZ"
            day, qty = (days[0], 9400) if old else (days[1], size)
            snap["allowed_etfs"].append(sym)
            snap["follow_cycles"][f"v22:{sym}:{day}"] = dict(etf=sym, k="1.5284058" if old else "1")
            snap["positions"].append(dict(symbol=sym, total_shares=size, sellable_shares=size if old else 0,
                                          market_value=value, unit_cost=broker))
            state["quotes"][sym] = dict(observed_at=at, price_cny=price, tradeable=True)
            state["positions"][sym] = dict(
                day=day, sector="test", regime="RANGE_ROTATION", cost=cost, peak=peak, atr=atr,
                stop_loss_price=stop, breakeven_price="1.242180" if old else None,
                lines=dict(arm=arm, target=target, high="0.045", max_days=5, stagnant_days=3, stagnant_return="0.01",
                           stop="0.045" if sym == "515880.SH" else "0.025",
                           drawdown="0.019" if sym == "515880.SH" else "0.011",
                           strategy_revision_id="v221-20261210" if old else "v222-20261214"),
                book=dict(lots=[dict(remaining=qty, basis="10000", sellable_from=days[1] if old else days[2])],
                          fills=[dict(action="BUY", quantity=qty, amount="10000", fee="0", at=day+"T09:45:00+08:00")]))
        code, body = self.request("POST", API + "/qmt-sync", snap)
        self.assertEqual(code, 200, body)
        with self.ledger._connect() as conn, conn.transaction():
            conn.execute("INSERT INTO v22_accounts(ns,config,body) VALUES(%s,'{}',%s)", (self.ns, json.dumps(state)))
        code, body = self.request("GET", API + "/qmt-sync")
        self.assertEqual(code, 200, body)
        rows = {row["etf"]: row for row in json.loads(body)["reconciliation"]}
        risk = rows["159207.SZ"]["exit_indicators"]
        self.assertEqual((risk["strategy_revision_id"], risk["elapsed_trade_days"]), ("v221-20261210", 1))
        self.assertEqual((risk["stop_loss_price"], risk["arm_price"], risk["breakeven_price"], risk["target_price"]),
                         ("1.205100", "1.254540", "1.242180", "1.261956"))
        self.assertEqual(rows["512690.SH"]["exit_indicators"]["target_price"], "0.498248")
        risk = rows["515880.SH"]["exit_indicators"]
        self.assertEqual((risk["strategy_cost"], risk["target_price"], risk["price"]), ("0.404", "0.417736", "0.407"))
        self.assertIsNone(risk["breakeven_price"])
        self.assertNotIn("book", risk)

    def test_frozen_follow_target_via_api(self):
        # 2026-12-14 09:38:14 QMT quantities and 12-11 ratio, synthetic deal ID and test account.
        sym = "159207.SZ"
        key = "v22:159207.SZ:2026-12-11"
        self.app = application(self.ledger, self.token, calendar=("2026-12-11", "2026-12-14", "2026-12-15"))
        snap = _sample_snapshot("2026-12-14T09:38:14+08:00")
        snap.update(allowed_etfs=[sym], follow_cycles={key: dict(etf=sym, k="1.5284058")},
                    positions=[dict(symbol=sym, total_shares=14300, sellable_shares=14300,
                                    market_value="17846.4", unit_cost="1.236")],
                    deals=[dict(id="test159207", symbol=sym, side="BUY", quantity=14300,
                                price="1.236", day="20261211", time="130843")])
        cycle = dict(id=key, etf=sym, status="OPEN", book=dict(lots=[dict(remaining=9400)]))

        def read():
            with patch("modules.strategy_hermes.workspace_archive.snapshot", return_value=dict(cycles=[cycle])):
                code, raw = self.request("GET", API + "/qmt-sync")
            self.assertEqual(code, 200, raw)
            view = json.loads(raw)
            return view["reconciliation"][0], view["portfolio_summary"]["target_diff_count"]

        code, raw = self.request("POST", API + "/qmt-sync", snap)
        self.assertEqual(code, 200, raw)
        state = account_v22.account("50000")
        state["last_event_at"] = "2026-12-14T09:38:14+08:00"
        state["positions"][sym] = dict(
            day="2026-12-11", sector="test", cost="1.236", peak="1.248",
            book=dict(lots=[dict(remaining=9400, basis="11618.40")],
                      fills=[dict(action="BUY", quantity=9400, amount="11618.40", fee="0",
                                  at="2026-12-11T13:08:40+08:00")]))
        with self.ledger._connect() as conn, conn.transaction():
            conn.execute("INSERT INTO v22_accounts(ns,config,body) VALUES(%s,'{}',%s)",
                         (self.ns, json.dumps(state)))
        code, raw = self.request("GET", API + "/qmt-sync")
        self.assertEqual(code, 200, raw)
        view = json.loads(raw)
        row, count = view["reconciliation"][0], view["portfolio_summary"]["target_diff_count"]
        self.assertIsNone(row["exit_indicators"])
        self.assertEqual(row["ledger_shares"], 14300)
        self.assertEqual((row["sim_shares"], row["follow_ratio"], row["target_shares"],
                          row["target_minus_qmt"], row["status"], count),
                         (9400, "1.5284058", 14300, 0, "MATCHED", 0))
        cycle["book"]["lots"] = [dict(remaining=4700)]
        row, count = read()
        self.assertEqual((row["target_shares"], row["target_minus_qmt"], count), (7100, -7200, 1))
        cycle["status"] = "WAIT_EXIT"
        self.assertIsNone(read()[0]["target_shares"])
        cycle.update(status="CLOSED", book=dict(lots=[]))
        self.assertEqual(read()[0]["target_shares"], 0)
        cycle.update(id=key+"-new", status="OPEN", book=dict(lots=[dict(remaining=9400)]))
        row, count = read()
        self.assertEqual((row["status"], row["target_shares"], count), ("TARGET_UNKNOWN", None, 0))

    def test_red_light_cycle_is_labelled_and_compared_through_the_api(self):
        # One tail-round cycle opened under the RED light, produced by the real engine.
        from decimal import Decimal
        from modules.strategy_hermes.simulator import Calendar, money
        from modules.strategy_hermes.stage2.v22_replay import apply
        from test_engine_v22 import DAYS as ENGINE_DAYS, V221, candidate, published, quote, risk
        state = account_v22.account("50000", strategy_revision=V221)
        days = Calendar(ENGINE_DAYS)
        report = published(1, hour="14:30:00")
        report.update(slot="14:30", regime="RANGE_ROTATION")
        report["id"] += "14:30"
        for row in report["choices"]:
            row["explicit_selection"] = True
        for event in (risk(0, "10:00:00"), report, quote(hour="14:31:00")):
            apply(state, event, days)
        state["last_event_at"] = ENGINE_DAYS[0] + "T14:31:00+08:00"
        code_etf = candidate(1)["etf"]
        position = state["positions"][code_etf]
        self.assertIs(position["sys_risk_at_open"], True)
        shares = position["book"]["fills"][0]["quantity"]
        key = f"v22:{code_etf}:{ENGINE_DAYS[0]}"
        with self.ledger._connect() as conn, conn.transaction():
            conn.execute("INSERT INTO v22_accounts(ns,config,body) VALUES(%s,'{}',%s)", (self.ns, json.dumps(state)))
        self.app = application(self.ledger, self.token, calendar=tuple(ENGINE_DAYS))

        def get(path):
            status, raw = self.request("GET", API + path)
            self.assertEqual(status, 200, raw)
            return json.loads(raw)

        # Before the relay reports the skip only the simulated side is known.
        view = get("/red-light-skips")
        row, = view["cycles"]
        self.assertEqual((row["cycle_id"], row["etf"], row["status"], row["sim"]["shares"], row["sim"]["price"]),
                         (key, code_etf, "OPEN", shares, "10"))
        self.assertEqual((row["live"], row["skip"]),
                         (dict(capital=None, ratio=None, shares=None, amount=None, profit=None), None))
        self.assertEqual((view["sim_capital"], view["totals"]["cycles"], view["totals"]["open"],
                          view["totals"]["live_estimated"], view["totals"]["live_profit"]),
                         ("50000.00", 1, 1, 0, None))

        snap = dict(_sample_snapshot(), allowed_etfs=ALLOWED, positions=[], deals=[], skipped_cycles={
            key: dict(etf=code_etf, reason="SKIP_INTRADAY_SYS_RISK", skipped_at=ENGINE_DAYS[0] + "T14:31:01+08:00",
                      capital="75411.10")})
        status, raw = self.request("POST", API + "/qmt-sync", snap)
        self.assertEqual(status, 200, raw)
        view = get("/red-light-skips")
        row, = view["cycles"]
        live_shares = int(Decimal("75411.10") / Decimal("50000.00") * shares // 100) * 100
        self.assertGreater(live_shares, shares)
        profit = Decimal(row["sim"]["profit"])
        self.assertEqual(row["live"], dict(capital="75411.10", ratio="1.508222", shares=live_shares,
                                           amount=str(money(Decimal(10) * live_shares)),
                                           profit=str(money(profit * live_shares / shares))))
        self.assertEqual(row["skip"], dict(reason="SKIP_INTRADAY_SYS_RISK", skipped_at=ENGINE_DAYS[0] + "T14:31:01+08:00"))
        self.assertEqual((view["totals"]["live_estimated"], view["totals"]["live_amount"], view["totals"]["live_profit"]),
                         (1, row["live"]["amount"], row["live"]["profit"]))

        # The live ledger page names the reason instead of asking for the target to be checked.
        sync = get("/qmt-sync")
        recon = {item["etf"]: item for item in sync["reconciliation"]}[code_etf]
        self.assertEqual((recon["status"], recon["target_shares"], recon["qmt_shares"], recon["sim_shares"]),
                         ("RED_LIGHT_SKIPPED", None, 0, shares))
        self.assertEqual(sync["portfolio_summary"]["target_diff_count"], 0)
        # Shares of it in the account are not explained by the skip and still need checking.
        held = dict(snap, snapshot_at="2026-12-02T15:16:40+08:00", reported_at="2026-12-02T15:16:40+08:00",
                    allowed_etfs=ALLOWED + [code_etf],
                    positions=[dict(symbol=code_etf, total_shares=100, sellable_shares=100, market_value="1000",
                                    unit_cost="10")])
        status, raw = self.request("POST", API + "/qmt-sync", held)
        self.assertEqual(status, 200, raw)
        recon = {item["etf"]: item for item in get("/qmt-sync")["reconciliation"]}[code_etf]
        self.assertNotEqual(recon["status"], "RED_LIGHT_SKIPPED")
        self.assertEqual(self.request("POST", API + "/red-light-skips", {})[0], 404)

    def test_ingest_monotonic_idempotent_and_web_api(self):
        # 1. Auth & pause checks
        self.assertEqual(self.request("GET", API + "/qmt-sync", auth=False)[0], 401)
        self.assertEqual(self.request("POST", API + "/qmt-sync", auth=False)[0], 401)
        self.paused = True
        self.assertEqual(self.request("POST", API + "/qmt-sync", dict(_sample_snapshot(), allowed_etfs=ALLOWED))[0], 503)
        self.paused = False

        # 2. First POST ingests snapshot + records only strategy deals (skips 000833.SZ)
        payload = dict(_sample_snapshot("2026-12-02T15:15:40+08:00"), allowed_etfs=ALLOWED)
        status, raw = self.request("POST", API + "/qmt-sync", payload)
        self.assertEqual(status, 200, raw)
        res = json.loads(raw)
        self.assertTrue(res["stored"])
        self.assertFalse(res["stale_ignored"])
        self.assertEqual(res["strategy_asset_base"], "76839.88")
        self.assertEqual(res["non_strategy_market_value"], "1491")
        self.assertEqual(res["deals_recorded"], 2)
        self.assertEqual(res["deals_ignored_non_strategy"], 1)
        self.assertEqual(res["deals_conflicts"], 0)

        # 3. Re-posting same snapshot is idempotent (0 new deals)
        status2, raw2 = self.request("POST", API + "/qmt-sync", payload)
        self.assertEqual(status2, 200)
        res2 = json.loads(raw2)
        self.assertEqual(res2["deals_recorded"], 0)
        self.assertEqual(res2["deals_skipped"], 2)

        # 4. Stale snapshot (older snapshot_at) is ignored monotonically
        older = dict(_sample_snapshot("2026-12-02T15:10:00+08:00"), allowed_etfs=ALLOWED)
        status3, raw3 = self.request("POST", API + "/qmt-sync", older)
        self.assertEqual(status3, 200)
        res3 = json.loads(raw3)
        self.assertFalse(res3["stored"])
        self.assertTrue(res3["stale_ignored"])

        # 5. GET /qmt-sync returns three-way reconciliation + read-only non-strategy positions
        status4, raw4 = self.request("GET", API + "/qmt-sync")
        self.assertEqual(status4, 200, raw4)
        view = json.loads(raw4)
        self.assertEqual(view["snapshot"]["snapshot_at"], "2026-12-02T15:15:40+08:00")
        self.assertEqual(view["snapshot"]["strategy_asset_base"], "76839.88")
        self.assertEqual([p["symbol"] for p in view["non_strategy_positions"]], ["000833.SZ"])
        recon_by_etf = {r["etf"]: r for r in view["reconciliation"]}
        self.assertIn("515880.SH", recon_by_etf)
        self.assertNotIn("000833.SZ", recon_by_etf)
        self.assertEqual(recon_by_etf["515880.SH"]["qmt_shares"], 100)
        self.assertEqual(recon_by_etf["515880.SH"]["qmt_sellable"], 0)
        self.assertEqual(recon_by_etf["515880.SH"]["ledger_shares"], 100)

        # Verify actual_trades has ONLY the 2 strategy ETF deals
        trades = actual_trades.read(self.ledger, DAYS, moment("2026-12-02T16:00:00+08:00"))
        self.assertEqual(len(trades["fills"]), 2)
        self.assertNotIn("000833.SZ", {f["etf"] for f in trades["fills"]})

    def test_bad_deal_does_not_block_later_deals(self):
        snap = _sample_snapshot("2026-12-02T15:15:40+08:00")
        snap["deals"] = [
            dict(id="0000060004800001", symbol="515880.SH", side="BUY", quantity=100, price="0.448",
                 amount="44.8", day="20261202", time="93807"),
            dict(id="0000060004800002", symbol="515880.SH", side="BUY", quantity=100, price="0.448",
                 amount="44.8", day="20261202", time="99999"),
            dict(id="0000060004800003", symbol="515880.SH", side="BUY", quantity=200, price="0.449",
                 amount="89.8", day="20261202", time="111517"),
        ]
        status, raw = self.request("POST", API + "/qmt-sync", dict(snap, allowed_etfs=ALLOWED))
        self.assertEqual(status, 200, raw)
        res = json.loads(raw)
        self.assertEqual(res["deals_recorded"], 2)
        self.assertEqual(res["deals_invalid"], 1)
        trades = actual_trades.read(self.ledger, DAYS, moment("2026-12-02T16:00:00+08:00"))
        self.assertEqual(sorted(f["quantity"] for f in trades["fills"]), [100, 200])

    def test_fee_rules_adjust_backfill_and_closed_pnl(self):
        # 1. Default fee rules & estimation
        s, raw = self.request("GET", API + "/trades/fee-rules")
        self.assertEqual(s, 200)
        rules = json.loads(raw)
        self.assertEqual(rules["etf_commission_rate"], "0.00025")
        self.assertEqual(rules["etf_min_fee_cny"], "0")
        self.assertEqual(actual_trades.estimate_fee("SELL", "1.053", 100, rules), "0.03")
        self.assertEqual(actual_trades.estimate_fee("BUY", "0.448", 100, rules), "0.01")

        # 2. Save custom rules then restore real defaults
        s, raw = self.request("POST", API + "/trades/fee-rules", {
            "etf_commission_rate": "0.00025",
            "etf_min_fee_cny": "5",
            "transfer_fee_rate": "0",
            "stamp_duty_sell_rate": "0",
        })
        self.assertEqual(s, 200)
        self.assertEqual(actual_trades.estimate_fee("BUY", "0.448", 100, json.loads(raw)), "5")
        s, _ = self.request("POST", API + "/trades/fee-rules", {
            "etf_commission_rate": "0.00025",
            "etf_min_fee_cny": "0",
            "transfer_fee_rate": "0",
            "stamp_duty_sell_rate": "0",
        })
        self.assertEqual(s, 200)

        # 3. Sync snapshot with 1 broker fee + 1 omitted fee (estimated)
        snap = _sample_snapshot("2026-12-02T15:15:40+08:00")
        snap["deals"][0]["fees_cny"] = "0.02"  # BROKER_ACTUAL override
        s, raw = self.request("POST", API + "/qmt-sync", dict(snap, allowed_etfs=ALLOWED))
        self.assertEqual(s, 200, raw)
        res = json.loads(raw)
        self.assertEqual(res["deals_recorded"], 2)

        trades = json.loads(self.request("GET", API + "/trades")[1])
        by_etf_fill = {f["etf"]: f for f in trades["fills"]}
        self.assertEqual(by_etf_fill["515880.SH"]["fee_source"], "BROKER_ACTUAL")
        self.assertEqual(by_etf_fill["515880.SH"]["fees_cny"], "0.02")
        self.assertEqual(by_etf_fill["159805.SZ"]["fee_source"], "ESTIMATED")
        self.assertEqual(by_etf_fill["159805.SZ"]["fees_cny"], "0.03")

        # Missing prior buy detected for 159805.SZ
        pos_by_etf = {p["etf"]: p for p in trades["positions"]}
        self.assertEqual(pos_by_etf["159805.SZ"]["issue"], "MISSING_PRIOR_BUY")
        self.assertEqual(pos_by_etf["159805.SZ"]["suggested_backfill"]["quantity"], 100)

        # 4. Fee adjust on missing request_id -> 404; on real fill -> MANUAL_CONFIRMED
        self.assertEqual(self.request("POST", API + "/trades/fee-adjust", {
            "request_id": "missing_fill_0001", "fees_cny": "0.01",
        })[0], 404)
        req_buy = by_etf_fill["515880.SH"]["request_id"]
        s, raw = self.request("POST", API + "/trades/fee-adjust", {
            "request_id": req_buy, "fees_cny": "0.01", "fee_note": "实盘交割单核销",
        })
        self.assertEqual(s, 200, raw)
        self.assertEqual(json.loads(raw)["record"]["fee_source"], "MANUAL_CONFIRMED")

        # Re-posting original QMT snapshot does NOT overwrite MANUAL_CONFIRMED or conflict
        s, raw = self.request("POST", API + "/qmt-sync", dict(snap, allowed_etfs=ALLOWED))
        self.assertEqual(s, 200)
        res_again = json.loads(raw)
        self.assertEqual(res_again["deals_conflicts"], 0)
        self.assertEqual(res_again["deals_skipped"], 2)

        # 5. Backfill 2026-12-01 BUY 100 @ 1.055 fee 0.03 -> FIFO closes cleanly
        s, raw = self.request("POST", API + "/trades", {
            "request_id": "backfill-159805-20261201",
            "etf": "159805.SZ",
            "side": "BUY",
            "executed_at": "2026-12-01T13:57:05+08:00",
            "price_cny": "1.055",
            "quantity": 100,
            "fees_cny": "0.03",
            "fee_note": "补录前一日买入",
        })
        self.assertEqual(s, 201, raw)

        # Confirm view + reconciliation + overview qmt_summary
        sync_view = json.loads(self.request("GET", API + "/qmt-sync")[1])
        self.assertIn(sync_view["sync_state"], ("LIVE_ONLINE", "LIVE_STALE", "MARKET_CLOSED"))
        closed = {c["etf"]: c for c in sync_view["closed_summary"]}
        self.assertEqual(closed["159805.SZ"]["realized_pnl_cny"], "-0.26")
        self.assertEqual(closed["159805.SZ"]["total_fees_cny"], "0.06")
        recon = {r["etf"]: r for r in sync_view["reconciliation"]}
        self.assertEqual(recon["515880.SH"]["ledger_basis_cny"], "44.81")
        self.assertEqual(recon["515880.SH"]["weight_pct"], "0.06")
        self.assertEqual(recon["515880.SH"]["qmt_current_price"], "0.452")
        self.assertEqual(recon["515880.SH"]["qmt_return_pct"], "0.89")
        self.assertEqual(sync_view["portfolio_summary"]["ledger_realized_pnl_cny"], "-0.26")
        self.assertEqual(sync_view["portfolio_summary"]["total_pnl_cny"], "0.14")
        self.assertEqual(sync_view["portfolio_summary"]["non_strategy_float_profit_cny"], "-9.00")
        self.assertEqual(sync_view["portfolio_summary"]["target_diff_count"], 0)
        self.assertEqual(recon["515880.SH"]["status"], "TARGET_UNKNOWN")
        self.assertIsNone(recon["515880.SH"]["target_minus_qmt"])
        self.assertEqual(sync_view["portfolio_summary"]["ledger_diff_count"], 0)
        self.assertEqual(sync_view["portfolio_summary"]["total_fees_cny"], "0.07")
        self.assertEqual(sync_view["non_strategy_positions"][0]["total_asset_weight_pct"], "1.90")

        ov = qmt_position_sync.read_sync_summary(self.ledger, DAYS, moment("2026-12-02T19:00:00+08:00"))
        self.assertEqual(ov["sync_state"], "MARKET_CLOSED")
        self.assertEqual(ov["ledger_realized_pnl_cny"], "-0.26")
        stale = qmt_position_sync.read_sync_summary(self.ledger, DAYS, moment("2026-12-03T10:00:00+08:00"))
        self.assertEqual(stale["sync_state"], "LIVE_STALE")

    def test_closed_performance_counts_fifo_round_trips_and_excludes_open(self):
        # Two closed cycles on the same ETF (1 win + 1 loss) plus one open position and one incomplete ETF.
        fills = [
            dict(request_id="cp-buy-1-001", etf="515880.SH", side="BUY", executed_at="2026-12-01T10:00:00+08:00",
                 price_cny="1.000", quantity=1000, fees_cny="1.00"),
            dict(request_id="cp-sell-1-01", etf="515880.SH", side="SELL", executed_at="2026-12-02T10:00:00+08:00",
                 price_cny="1.100", quantity=1000, fees_cny="1.00"),   # +98.00
            dict(request_id="cp-buy-2-001", etf="515880.SH", side="BUY", executed_at="2026-12-02T14:00:00+08:00",
                 price_cny="1.000", quantity=1000, fees_cny="1.00"),
            dict(request_id="cp-sell-2-01", etf="515880.SH", side="SELL", executed_at="2026-12-03T10:00:00+08:00",
                 price_cny="0.950", quantity=1000, fees_cny="1.00"),   # -52.00
            dict(request_id="cp-open-0001", etf="512480.SH", side="BUY", executed_at="2026-12-03T10:05:00+08:00",
                 price_cny="1.000", quantity=500, fees_cny="0.50"),    # still open
            dict(request_id="cp-inc-00001", etf="159805.SZ", side="SELL", executed_at="2026-12-03T10:10:00+08:00",
                 price_cny="1.000", quantity=100, fees_cny="0.50"),    # missing prior buy
        ]
        for row in fills:
            self.assertEqual(self.request("POST", API + "/trades", row)[0], 201)
        from modules.strategy_hermes import actual_trades
        view = actual_trades.read(self.ledger, ("2026-12-01", "2026-12-02", "2026-12-03", "2026-12-04"),
                                  moment("2026-12-03T15:00:00+08:00"))
        cp = view["summary"]["closed_performance"]
        self.assertEqual((cp["basis"], cp["open_cycles"], cp["incomplete_count"]), ("NET", 1, 1))
        self.assertEqual(cp["all"], dict(
            closed=2, wins=1, losses=1, flat=0, win_pct="50.00",
            average_profit_cny="98.00", average_loss_cny="52.00", payoff_ratio="1.88", realized_pnl_cny="46.00"))
        self.assertEqual(cp["recent_20d"], cp["all"])
