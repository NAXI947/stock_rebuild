"""Backend tests for rotation_overview (5D default, 1/3/5D switching, dynamic held cabin, C detail)."""
from datetime import datetime
from io import BytesIO
import json
import os
import unittest
from uuid import uuid4

from modules.strategy_hermes.ledger import encode
from modules.strategy_hermes.simulator import CHINA
from modules.strategy_hermes.stage2.inputs import cache_client
from modules.strategy_hermes.stage2.postgres import PostgresLedger
from modules.strategy_hermes.stage2.settings import Settings
from modules.strategy_hermes.workspace_web import API, application

ENV = os.environ.get("STAGE2_TEST_ENV_FILE")
DAYS = ["2026-12-25", "2026-12-28", "2026-12-29", "2026-12-30", "2026-12-31"]
SLOTS = ("09:35", "10:35", "13:05", "14:05", "14:30")


@unittest.skipUnless(ENV, "set STAGE2_TEST_ENV_FILE to verify rotation overview on PostgreSQL")
class RotationOverviewTest(unittest.TestCase):
    def setUp(self):
        settings = Settings.read(ENV)
        self.ns = f"{settings.redis_prefix}rot-ov-{uuid4().hex[:10]}"
        self.settings = type(settings)(
            settings.env, settings.dsn, settings.redis_url,
            settings.redis_prefix, self.ns, settings.evaluation_rule, settings.regime_mode,
        )
        self.ledger = PostgresLedger(self.settings, "FROZEN")
        self.token = "tok-" + uuid4().hex
        self.app = application(self.ledger, self.token, calendar=DAYS)
        self.cache = cache_client(self.settings)

    def tearDown(self):
        with self.ledger._connect() as conn, conn.transaction():
            for tbl in ("native_light_round_jobs", "opportunity_scans", "entry_opportunities", "v22_accounts", "events", "runs"):
                if conn.execute("SELECT to_regclass(%s)", (tbl,)).fetchone()[0]:
                    conn.execute(f"DELETE FROM {tbl} WHERE ns=%s", (self.ns,))

    def request(self, method, path):
        path_only, _, query = path.partition("?")
        env = {
            "REQUEST_METHOD": method, "PATH_INFO": path_only, "QUERY_STRING": query,
            "CONTENT_LENGTH": "0", "wsgi.input": BytesIO(b""),
            "HTTP_AUTHORIZATION": "Bearer " + self.token,
        }
        statuses = []
        raw = b"".join(self.app(env, lambda status, headers: statuses.append(int(status.split()[0]))))
        return statuses[0], raw

    def _seed_five_days(self, *, missing_slot=("2026-12-30", "09:35")):
        with self.ledger._connect() as conn, conn.transaction():
            conn.execute("INSERT INTO runs(ns, config, origin) VALUES (%s, '{}', 'FROZEN')", (self.ns,))
            for d_idx, day in enumerate(DAYS):
                for s_idx, slot in enumerate(SLOTS):
                    if missing_slot and (day, slot) == missing_slot:
                        continue
                    rid = f"rep-{day}-{slot.replace(':', '')}"
                    at = f"{day}T{slot}:20+08:00"
                    sectors = {
                        "kaipanla:801346": dict(
                            row=0, phase="STRENGTHEN" if s_idx >= 1 else "MAINTAIN",
                            state="UP" if s_idx >= 1 else "HOLD", streak=s_idx + 1,
                            reasons=[f"{day} {slot} 电网放量"], declared_phase="STRENGTHEN" if s_idx >= 1 else "MAINTAIN",
                        ),
                        "kaipanla:801085": dict(
                            row=1, phase="NEW" if d_idx == 2 and s_idx == 0 else "STRENGTHEN" if s_idx >= 2 else "MAINTAIN",
                            state="UP", streak=s_idx + 1,
                            reasons=[f"{day} {slot} AI扩散"], declared_phase="STRENGTHEN" if s_idx >= 2 else "MAINTAIN",
                        ),
                    }
                    raw_sectors = [dict(sector_name="智能电网"), dict(sector_name="人工智能")]
                    source_facts = {
                        "kaipanla:801346": dict(board_return_ratio=str(round(0.005 + d_idx * 0.003 + s_idx * 0.002, 5))),
                        "kaipanla:801085": dict(board_return_ratio=str(round(0.004 + d_idx * 0.005 + s_idx * 0.003, 5))),
                    }
                    if d_idx >= 2:
                        sectors["kaipanla:803023"] = dict(
                            row=2, phase="NEW" if (d_idx == 2 and s_idx == 0) else "STRENGTHEN",
                            state="UP", streak=min(5, (d_idx - 2) * 2 + s_idx + 1),
                            reasons=["应用端持续走强"], declared_phase="STRENGTHEN",
                        )
                        raw_sectors.append(dict(sector_name="AI应用"))
                        source_facts["kaipanla:803023"] = dict(board_return_ratio=str(round(0.01 + (d_idx - 2) * 0.01 + s_idx * 0.004, 5)))
                    payload = dict(
                        id=rid, status="PARTIAL", data_as_of=at, round_slot=slot,
                        candidates={"515230.SH": [dict(rank=1, sector_id="kaipanla:803023")]} if d_idx == 4 and s_idx == 4 else {},
                        sectors=sectors,
                        raw=encode(dict(summary=f"{day} {slot} 摘要", sectors=raw_sectors, source_facts=source_facts)),
                        input_meta=dict(rotation_window=[]),
                    )
                    conn.execute(
                        "INSERT INTO events(ns, kind, id, at, fingerprint, payload) VALUES (%s, 'report', %s, %s, %s, %s)",
                        (self.ns, rid, at, rid, encode(payload)),
                    )

    def _seed_v22_positions(self, count=5):
        positions, orders = {}, []
        specs = [
            ("159326.SZ", "kaipanla:801346", "2026-12-30", "1.30", "1.32", "1.26", None, None),
            ("515980.SH", "kaipanla:801085", "2026-12-29", "0.75", "0.76", "0.72", "0.74", "REDUCE"),
            ("512400.SH", "kaipanla:801088", "2026-12-31", "1.00", "1.02", "0.96", None, None),
            ("515080.SH", "kaipanla:801071", "2026-12-28", "3.00", "3.02", "2.90", None, None),
        ]
        quotes = {}
        for etf, sid, day, cost, price, stop, trail, pending_action in specs[:min(count, 4)]:
            positions[etf] = dict(
                etf=etf, sector=sid, day=day, cost=cost, peak=price, atr="0.03", regime="BULL_OFFENSE",
                stop_loss_price=stop, trailing_price=trail, weak_days=["2026-12-31"] if pending_action == "REDUCE" else [],
                lines=dict(stop="0.03", arm="0.025", drawdown="0.015", max_days=5),
                book=dict(lots=[dict(remaining=1000, basis=str(float(cost) * 1000), day=day)], fills=[dict(action="BUY", quantity=1000, price=cost, amount=str(float(cost) * 1000), fee="1.00", at=f"{day}T10:00:00+08:00")], realized="0.00"),
            )
            quotes[etf] = dict(price_cny=price, observed_at="2026-12-31T14:35:00+08:00", tradeable=True)
            if pending_action:
                orders.append(dict(
                    id=f"ord-{etf}", etf=etf, action=pending_action, state="PENDING",
                    at="2026-12-31T14:30:00+08:00", budget="0", last_block="WAIT_PRICE",
                ))
        if count >= 5:
            orders.append(dict(
                id="ord-buy-chip", etf="159995.SZ", action="BUY", state="PENDING",
                at="2026-12-31T14:30:00+08:00", budget="7000.00", last_block="WAIT_BOOK",
                candidate=dict(sector="kaipanla:801001", reference_price="1.20"),
            ))
        state = dict(
            version="hermes_signal_cycle_v2_2", capital="50000.00", cash="30000.00", regime="BULL_OFFENSE",
            last_event_at="2026-12-31T14:35:00+08:00", positions=positions, orders=orders,
            closed_cycles=[], queue=[], quotes=quotes, failures=0, paused=False, alerts=[],
            parameters={k: ["0.03", "0.025", "0.04", "0.015", "0", 3, "0.01", 5] for k in ("BEAR_DEFENSE", "RANGE_ROTATION", "BULL_OFFENSE")},
        )
        config = dict(calendar=DAYS)
        with self.ledger._connect() as conn, conn.transaction():
            conn.execute(
                "INSERT INTO v22_accounts(ns, config, body) VALUES (%s, %s, %s)",
                (self.ns, encode(config), encode(state)),
            )

    def test_overview_defaults_to_5d_handles_1_3_5_and_rejects_invalid_queries(self):
        self._seed_five_days()
        status, raw = self.request("GET", API + "/overview")
        self.assertEqual(status, 200, raw)
        data = json.loads(raw)
        board = data["rotation_board"]
        self.assertEqual(board["window_days"], 5)
        self.assertEqual(board["default_window"], 5)
        self.assertEqual(board["all_trade_dates"], DAYS)
        self.assertEqual(board["trade_dates"], DAYS)
        self.assertEqual(board["cadence"]["rounds"]["published"], 24)
        self.assertEqual(board["cadence"]["rounds"]["expected"], 25)
        self.assertEqual(board["cadence"]["rounds"]["missing"], [dict(day="2026-12-30", slot="09:35", status="MISSING")])
        self.assertEqual(board["held"]["recommended_layout"], "empty")
        self.assertEqual(board["held"]["count"], 0)
        # Opportunities contain AI应用 with 3/5 active days
        opp_map = {o["sector_id"]: o for o in board["opportunities"]}
        self.assertIn("kaipanla:803023", opp_map)
        self.assertEqual(len(opp_map["kaipanla:803023"]["active_days"]), 3)
        self.assertEqual(opp_map["kaipanla:803023"]["matrix"]["2026-12-30"]["09:35"]["k"], "missing")
        self.assertEqual(opp_map["kaipanla:803023"]["carrier"]["etf"], "515230.SH")

        for days in (1, 3, 5):
            st, body = self.request("GET", f"{API}/overview?days={days}")
            self.assertEqual(st, 200, body)
            self.assertEqual(json.loads(body)["rotation_board"]["window_days"], days)
            self.assertEqual(len(json.loads(body)["rotation_board"]["trade_dates"]), days)

        for bad in ("?days=2", "?days=0", "?days=10", "?foo=1", "?days=5&days=3"):
            st, _ = self.request("GET", API + "/overview" + bad)
            self.assertEqual(st, 400, bad)

    def test_held_cabin_layouts_and_alert_inflight_sorting(self):
        self._seed_five_days()
        self._seed_v22_positions(count=2)
        st, raw = self.request("GET", API + "/overview")
        self.assertEqual(st, 200, raw)
        held2 = json.loads(raw)["rotation_board"]["held"]
        self.assertEqual(held2["count"], 2)
        self.assertEqual(held2["recommended_layout"], "cards")
        self.assertEqual(held2["items"][0]["tier"], "ALERT")
        self.assertEqual(held2["items"][0]["etf"], "515980.SH")

        with self.ledger._connect() as conn, conn.transaction():
            conn.execute("DELETE FROM v22_accounts WHERE ns=%s", (self.ns,))
        self._seed_v22_positions(count=5)
        st, raw = self.request("GET", API + "/overview")
        self.assertEqual(st, 200, raw)
        held5 = json.loads(raw)["rotation_board"]["held"]
        self.assertEqual(held5["count"], 5)
        self.assertEqual(held5["recommended_layout"], "table")
        self.assertEqual(held5["holding_count"], 4)
        self.assertEqual(held5["pending_count"], 1)
        self.assertEqual([i["tier"] for i in held5["items"]], ["ALERT", "INFLIGHT", "NORMAL", "NORMAL", "NORMAL"])
        self.assertEqual(held5["items"][0]["etf"], "515980.SH")
        self.assertEqual(held5["items"][1]["etf"], "159995.SZ")

    def test_sector_penetration_detail_and_error_codes(self):
        self._seed_five_days()
        self._seed_v22_positions(count=2)
        # Seed optional scan + light round + entry opportunity when tables exist
        with self.ledger._connect() as conn, conn.transaction():
            if conn.execute("SELECT to_regclass('opportunity_scans')").fetchone()[0]:
                conn.execute(
                    """INSERT INTO opportunity_scans(ns, scan_id, trade_date, source_minute, source_at, content_digest, items, coverage, diff_summary)
                       VALUES (%s, 'scan-1', '2026-12-31', '14:32', '2026-12-31T14:32:00+08:00', 'd1', %s, %s, %s)""",
                    (self.ns, encode([dict(sector_id="kaipanla:803023", category="SLOPE_WATCH", data_state="NOT_DETAILED", deltas={"1m": "0.001", "3m": "0.0028", "5m": "0.004"})]),
                     encode(dict(boards_with_return=220, slope_watch_count=1)), encode(dict(NEW=["kaipanla:803023"]))),
                )
            if conn.execute("SELECT to_regclass('native_light_round_jobs')").fetchone()[0]:
                conn.execute(
                    """INSERT INTO native_light_round_jobs(ns, run_id, trade_date, slot, mode, state, observations)
                       VALUES (%s, %s, '2026-12-31', '13:35', 'INTER_ROUND_WATCH', 'RECORDED', %s)""",
                    (self.ns, str(uuid4()), encode([dict(sector_id="kaipanla:803023", signal_note="午后量能持续", risk_flag="NONE", watch_etf="515230.SH")])),
                )
            if conn.execute("SELECT to_regclass('entry_opportunities')").fetchone()[0]:
                conn.execute(
                    """INSERT INTO entry_opportunities(ns, opportunity_id, trade_date, etf, sector_id, entry_path, guard_mode, final_state, final_reason)
                       VALUES (%s, 'opp-1', '2026-12-31', '515230.SH', 'kaipanla:803023', 'REPORT_ENTRY', 'ENFORCE', 'BLOCK', 'SKIP_CHASE_DAY_GAIN')""",
                    (self.ns,),
                )

        # Verify board picks up scan, light round, and entry_opportunity
        st, ov_raw = self.request("GET", API + "/overview")
        self.assertEqual(st, 200, ov_raw)
        board = json.loads(ov_raw)["rotation_board"]
        if board["cadence"]["scan"]["status"] == "READY":
            self.assertEqual(board["cadence"]["scan"]["source_minute"], "14:32")
        ai_opp = next(o for o in board["opportunities"] if o["sector_id"] == "kaipanla:803023")
        self.assertIn("gate", ai_opp)

        # Opportunity detail
        st, raw = self.request("GET", API + "/rotation-sector?sector_id=kaipanla:803023&days=5")
        self.assertEqual(st, 200, raw)
        detail = json.loads(raw)
        self.assertEqual(detail["name"], "AI应用")
        self.assertEqual(detail["window_days"], 5)
        self.assertEqual(len(detail["trade_dates"]), 5)
        self.assertEqual(len(detail["series"]), 25)
        self.assertEqual(detail["carrier"]["code"], "515230.SH")
        self.assertEqual(len(detail["checks"]), 5)
        self.assertEqual(len(detail["held_shortcuts"]), 2)
        self.assertEqual(detail["matrix"]["2026-12-30"]["09:35"]["k"], "missing")

        # Held detail
        st, raw_held = self.request("GET", API + "/rotation-sector?sector_id=kaipanla:801085&days=3")
        self.assertEqual(st, 200, raw_held)
        held_detail = json.loads(raw_held)
        self.assertTrue(held_detail["held"])
        self.assertEqual(len(held_detail["trade_dates"]), 3)
        self.assertEqual(len(held_detail["checks"]), 5)
        self.assertEqual(held_detail["checks"][0]["rule"], "硬止损安全垫")

        # Error codes
        self.assertEqual(self.request("GET", API + "/rotation-sector")[0], 400)
        self.assertEqual(self.request("GET", API + "/rotation-sector?sector_id=kaipanla:999999")[0], 404)
        self.assertEqual(self.request("POST", API + "/rotation-sector?sector_id=kaipanla:803023")[0], 405)
        self.assertEqual(self.request("GET", "/rotation-overview.css")[0], 200)
