from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal as D
import os
from unittest import TestCase, skipUnless
from uuid import uuid4

from modules.strategy_hermes import account_v22 as engine, ratchet_v22 as rules
from modules.strategy_hermes.simulator import Calendar, moment
from modules.strategy_hermes.stage2.postgres import PostgresLedger
from modules.strategy_hermes.stage2.settings import Settings
from modules.strategy_hermes.stage2.v22_monitor import QuoteMonitor
from modules.strategy_hermes.stage2.v22_replay import apply, FrozenAccount

DAYS = ["2026-11-20", "2026-11-23", "2026-11-24", "2026-11-25"]
REGIME = "BEAR_DEFENSE"


def event(kind, day, hour, **facts):
    stamp = DAYS[day] + "T" + hour + "+08:00"
    return dict(kind=kind, at=stamp, data_at=stamp, id=kind + stamp, **facts)


def candidate(i):
    return dict(
        etf=f"51000{i}.SH",
        sector=str(i),
        limit_ratio=".1",
        reference_price="10",
        turnover="5000000",
        exposure=".15",
        verified=True,
        atr=".04",
    )


def published(n=1, day=0, hour="09:35:00"):
    return event(
        "report",
        day,
        hour,
        published=True,
        slot="09:35",
        regime=REGIME,
        sectors={str(i): dict(state="UP", buy_priority=i) for i in range(1, n + 1)},
        choices=[candidate(i) for i in reversed(range(1, n + 1))],
    )


def quote(i=1, day=0, hour="09:35:05", price="10", **fields):
    e = event("quote", day, hour, etf=candidate(i)["etf"])
    e["id"] += e["etf"]
    e["quote"] = (
        dict(
            price_cny=price,
            observed_at=e["at"],
            tradeable=True,
            bid1_cny=price,
            ask1_cny=price,
            ask1_depth_cny="20000",
        )
        | fields
    )
    return e


class Engine(TestCase):
    def setUp(self):
        self.s = engine.account("50000")
        self.days = Calendar(DAYS)
        self.code = candidate(1)["etf"]

    def run_event(self, e):
        apply(self.s, e, self.days)

    def opened(self):
        self.run_event(published())
        self.run_event(quote())
        return self.s["positions"][self.code]

    def test_one_per_sector_by_exposure_turnover_then_code(self):
        r = published(2)
        r["choices"] = [candidate(2), dict(candidate(5), sector="1", turnover="99000000"),
                        dict(candidate(4), sector="1", exposure=".35", turnover="9000000"),
                        dict(candidate(3), sector="1", exposure=".35", turnover="10000000"),
                        dict(candidate(1), exposure=".35", turnover="10000000")]
        self.run_event(r)
        self.assertEqual([o["etf"] for o in self.s["orders"]], [self.code, candidate(2)["etf"]])
        self.assertCountEqual([a["etf"] for a in self.s["audit"] if a["reason"] == "SECTOR_LOWER_RANK"],
                              [candidate(i)["etf"] for i in (3, 4, 5)])
        self.assertFalse(self.s["queue"])

    def test_dec09_sector_801657_only_buys_159050(self):
        sid = "kaipanla:801657"
        r = published()
        r.update(id="octop-907398dfa17450bcd71f2e3a0476", slot="14:30",
                 at="2026-12-09T14:32:11.619747+08:00", data_at="2026-12-09T14:30:09+08:00",
                 sectors={sid: dict(state="UP", buy_priority=1)},
                 choices=[dict(candidate(1), sector=sid, etf="158037.SZ",
                               exposure="0.2188521885218852188521885219", turnover="6827800.0",
                               reference_price="1.026", atr=None),
                          dict(candidate(2), sector=sid, etf="159050.SZ",
                               exposure="0.336280", turnover="76343420.0", reference_price="0.824", atr="0.054579")])
        apply(self.s, r, Calendar(["2026-12-09", "2026-12-10"]))
        self.assertEqual([(o["action"], o["etf"]) for o in self.s["orders"]], [("BUY", "159050.SZ")])
        self.assertFalse(self.s["queue"])

    def test_rejected_leader_does_not_promote_runner_up(self):
        r = published()
        r["choices"] += [dict(candidate(2), sector="1", exposure=".5", verified=False)]
        self.run_event(r)
        self.assertFalse(self.s["orders"])
        self.assertFalse(self.s["queue"])
        self.assertEqual(self.s["audit"][-1]["reason"], "SKIP_UNVERIFIED")

    def test_pending_buy_blocks_next_report_until_cancelled(self):
        self.run_event(published())
        r = published(hour="10:35:00")
        r["choices"] = [dict(candidate(2), sector="1")]
        self.run_event(r)
        self.assertEqual(self.s["audit"][-1]["reason"], "SECTOR_OCCUPIED")
        self.assertEqual(len(self.s["orders"]), 1)
        self.run_event(quote(hour="10:35:05", ask1_cny=None))
        self.assertEqual(self.s["orders"][0]["state"], "CANCELLED")
        self.assertFalse(self.s["queue"])
        self.run_event(dict(published(hour="13:05:00"), choices=r["choices"]))
        self.assertEqual(self.s["orders"][-1]["etf"], candidate(2)["etf"])

    def test_sector_held_through_reduction_and_pending_sale_until_flat(self):
        pos = self.opened()
        other = [dict(candidate(2), sector="1")]
        self.run_event(dict(published(day=1), choices=[], sectors={"1": dict(state="WEAK")}))
        self.run_event(quote(day=1, hour="09:35:05"))
        self.assertTrue(pos["reduced"])
        self.run_event(dict(published(day=1, hour="10:35:00"), choices=other))
        self.assertEqual(self.s["audit"][-1]["reason"], "SECTOR_OCCUPIED")
        self.run_event(dict(published(day=1, hour="13:05:00"), choices=[], sectors={"1": dict(state="EXIT")}))
        self.assertEqual(engine.active(self.s, self.code)["action"], "EXIT")
        self.run_event(dict(published(day=1, hour="14:05:00"), choices=other))
        self.assertEqual(self.s["audit"][-1]["reason"], "SECTOR_OCCUPIED")
        self.run_event(quote(day=1, hour="14:05:05"))
        self.assertNotIn(self.code, self.s["positions"])
        self.run_event(dict(published(day=1, hour="14:30:00"), choices=other))
        self.assertEqual([o["etf"] for o in self.s["orders"] if o["action"] == "BUY"],
                         [self.code, candidate(2)["etf"]])

    def test_cash_reserved_by_priority_then_released_on_fourth_observation(self):
        self.run_event(published(3))
        self.assertEqual([o["etf"] for o in self.s["orders"]], [candidate(i)["etf"] for i in (1, 2)])
        for t in (5, 10, 15, 20):
            self.run_event(quote(hour=f"09:35:{t:02}", ask1_depth_cny="19999"))
        self.assertEqual(self.s["orders"][0]["close_reason"], "SKIP_THIN_BOOK")
        self.assertEqual(self.s["orders"][-1]["etf"], candidate(3)["etf"])
        self.run_event(quote(2, hour="09:35:25"))
        self.assertEqual(D(self.s["cash"]), 40000)
        self.run_event(quote(3, hour="09:35:30", bid1_cny="10", ask1_cny=None))
        self.assertEqual(self.s["orders"][-1]["close_reason"], "SKIP_LIMIT_UP")

    def test_repeated_thin_book_releases_budget_at_third_recheck(self):
        self.run_event(published(3))
        raw = quote()["quote"]
        book = dict(raw, book_observed_at=raw["observed_at"], ask1_depth_cny="19999")
        for second in (5, 6, 10, 15, 20):
            tick = event("snapshot", 0, f"09:35:{second:02}", quotes={self.code: raw}, books={self.code: book})
            self.run_event(tick)
            if second == 6:
                self.assertEqual(self.s["orders"][0]["retries"], 1)
        first = self.s["orders"][0]
        self.assertEqual(first["state"], "CANCELLED")
        self.assertEqual(first["close_reason"], "SKIP_THIN_BOOK")
        self.assertEqual(first["closed_at"], tick["at"])
        self.assertEqual(self.s["quotes"][self.code]["observed_at"], raw["observed_at"])
        self.assertEqual(self.s["orders"][-1]["etf"], candidate(3)["etf"])
        self.run_event(quote(3, hour="09:35:25"))
        self.assertEqual(self.s["fills"][-1]["etf"], candidate(3)["etf"])

    def test_early_window_ratchet_and_t1(self):
        pos = self.opened()
        self.run_event(quote(hour="10:00:00", price="10.5"))
        self.assertFalse(pos["reduced"])
        self.assertEqual(self.s["orders"][-1]["last_block"], "WAIT_T1")
        self.run_event(quote(day=1, hour="09:30:00", price="10.1"))
        self.assertFalse(pos["reduced"])
        self.run_event(quote(day=1, hour="09:40:00", price="10.45"))
        self.assertTrue(pos["target_filled"])
        self.assertEqual(D(pos["breakeven_price"]), D("10.06"))
        self.run_event(quote(day=1, hour="09:40:05", price="9.4"))
        self.assertEqual(self.s["orders"][-1]["reason"], "BREAKEVEN_PROTECT")
        self.assertFalse(self.s["stopped"])

    def test_hard_stop_rebound_once_and_day_ban(self):
        pos = self.opened()
        self.run_event(quote(hour="10:00:00", price="9.5"))
        self.run_event(quote(day=1, hour="09:30:00", price="10.1"))
        self.assertIsNotNone(engine.active(self.s, self.code))
        self.run_event(published(day=1))
        self.run_event(
            quote(
                day=1,
                hour="09:36:00",
                price="10.1",
                prev_close="10",
                amount_cny="1000",
                volume_shares="100",
                low_cny="9.8",
                high_cny="10.2",
            )
        )
        self.assertTrue(pos["cancelled_stop"])
        self.assertEqual(D(pos["stop_loss_price"]), D("9.95"))
        self.run_event(quote(day=1, hour="09:37:00", price="9.94"))
        self.run_event(published(day=1, hour="10:35:00"))
        self.assertEqual(self.s["audit"][-1]["reason"], "SKIP_STOPPED_TODAY")

    def test_reprice_only_tightens_and_audits_prior_values(self):
        p = rules.open_position("10", DAYS[0], "BULL_OFFENSE", ".04", ".2")
        rules.on_price(p, quote(price="11")["quote"], 0)
        old_trail = D(p["trailing_price"])
        rules.reprice(p, DAYS[1], REGIME)
        tight = p["stop_loss_price"]
        self.assertGreaterEqual(D(p["trailing_price"]), old_trail)
        rules.reprice(p, DAYS[2], "BULL_OFFENSE")
        self.assertEqual(tight, p["stop_loss_price"])
        self.assertEqual(p["lines"]["max_days"], 7)
        self.assertEqual(len(p["daily"]), 2)

    def test_monitor_errors_back_off_and_recover(self):
        class Store:
            def read(inner):
                return deepcopy(self.s)

            def process(inner, e):
                self.run_event(e)

        now = moment(DAYS[0] + "T10:00:00+08:00")
        stamps = iter(now + timedelta(seconds=i) for i in range(30))
        values = iter([{}, {}, {"510001.SH": quote()["quote"]}])
        monitor = QuoteMonitor(
            Store(),
            DAYS,
            lambda: next(values),
            lambda _: self.fail(),
            lambda: next(stamps),
            failure_threshold=2,
        )
        monitor.tick()
        monitor.tick()
        self.assertTrue(self.s["paused"])
        self.assertEqual(monitor.delay, 20)
        monitor.tick()
        self.assertFalse(self.s["paused"])
        self.assertEqual(monitor.delay, 5)

    def test_tail_cutoff_and_failed_round_alert_dedup(self):
        self.opened()
        weak = published(hour="14:05:00")
        weak.update(slot="14:05", sectors={"1": {"state": "WEAK"}}, choices=[])
        self.run_event(weak)
        self.run_event(quote(hour="14:40:00", price="9.99"))
        for clock in ("14:45:00", "14:45:05"):
            self.run_event(event("round_status", 0, clock, status="FAILED", slot="14:30"))
        self.assertEqual(len(self.s["alerts"]), 1)
        self.run_event(quote(hour="14:56:30", price="9"))
        self.assertEqual(self.s["audit"][-1]["reason"], "SKIP_SELL_CUTOFF")

    def test_target_cancellation_can_arm_again(self):
        pos = self.opened()
        self.run_event(quote(hour="10:00:00", price="10.35"))
        self.run_event(quote(day=1, hour="09:40:00", price="10.16"))
        self.assertFalse(pos["reduced"])
        self.assertIsNone(pos["trailing_price"])
        self.assertIsNotNone(pos["breakeven_price"])
        self.run_event(quote(day=1, hour="09:41:00", price="10.35"))
        self.assertTrue(pos["target_filled"])

    def test_absent_both_sides_deviation_and_cutoff_release_cash(self):
        self.run_event(published(2))
        self.run_event(quote(bid1_cny=None, ask1_cny=None))
        self.assertEqual(self.s["orders"][0]["state"], "PENDING")
        self.run_event(quote(hour="09:35:10", price="10.30"))
        self.assertEqual(self.s["orders"][0]["close_reason"], "SKIP_PRICE_DEVIATION")
        self.run_event(event("cutoff", 0, "14:55:00"))
        self.assertEqual(self.s["orders"][1]["close_reason"], "SKIP_ENTRY_CUTOFF")
        self.assertEqual(D(self.s["cash"]), 50000)

    def test_immediate_crash_only_for_overnight_exit(self):
        self.opened()
        self.run_event(quote(hour="10:05:00", price="9.5"))
        self.run_event(quote(day=1, hour="09:30:00", price="9.3", prev_close="9.6", bid1_cny=None))
        self.assertEqual(self.s["orders"][-1]["last_block"], "WAIT_BID")
        self.run_event(quote(day=1, hour="09:30:05", price="9.32", prev_close="9.6"))
        self.assertEqual(self.s["orders"][-1]["state"], "FILLED")

    def test_dividend_cash_arrives_on_payment_date(self):
        pos = self.opened()
        row = dict(
            id="div",
            kind="CASH_DIVIDEND",
            etf=self.code,
            source="archived:test",
            published_at=DAYS[0] + "T08:00:00+08:00",
            record_date=DAYS[0],
            ex_date=DAYS[1],
            pay_date=DAYS[2],
            cash_per_share_cny=".10",
        )
        self.run_event(event("action", 0, "15:00:00", step="RECORD", action=row))
        self.run_event(event("action", 1, "00:00:00", step="EX", action=row))
        self.assertEqual(D(pos["cost"]), D("9.9"))
        self.assertEqual(D(self.s["cash"]), 40000)
        self.run_event(event("action", 2, "00:00:00", step="PAY", action=row))
        self.assertEqual(D(self.s["cash"]), 40100)

    def test_overnight_target_does_not_bypass_morning_hard_stop(self):
        self.opened()
        self.run_event(quote(hour="10:05:00", price="10.4"))
        self.run_event(quote(day=1, hour="09:30:00", price="9.5"))
        self.assertEqual(self.s["orders"][-1]["reason"], "STOP_LOSS_HIT")
        self.assertEqual(self.s["orders"][-1]["state"], "FILLED")

    def test_five_second_monitor_batches_orders_and_keeps_only_held_quotes(self):
        self.run_event(published(2))
        stamp = moment(quote()["at"])
        raw = {candidate(i)["etf"]: quote(i)["quote"] for i in (1, 2, 3)}
        batches = []

        def depth(codes):
            batches.append(codes)
            return {
                c: dict(
                    bid1_cny="9.99", ask1_cny="10", ask1_depth_cny="30000", book_observed_at=stamp.isoformat()
                )
                for c in codes
            }

        class Store:
            def read(inner):
                return deepcopy(self.s)

            def process(inner, event):
                self.run_event(event)

        monitor = QuoteMonitor(Store(), DAYS, lambda: raw, depth, lambda: stamp, failure_threshold=2)
        monitor.tick()
        self.assertEqual(batches, [[candidate(i)["etf"] for i in (1, 2)]])
        self.assertEqual(len(self.s["fills"]), 2)
        self.assertEqual(len(self.s["quotes"]), 2)
        self.assertEqual(len(monitor.latest), 3)
        previous = deepcopy(monitor.latest)
        stamp = moment(quote(hour="10:05:10")["at"])
        raw = {candidate(i)["etf"]: quote(i, hour="09:30:00")["quote"] for i in (1, 2, 3)}
        monitor.tick()
        self.assertEqual(monitor.latest, previous)

    def test_deadline_prevents_late_morning_report_rescinding_a_stop(self):
        self.opened()
        self.run_event(quote(hour="10:00:00", price="9.5"))
        self.run_event(published(day=1, hour="09:51:00"))
        self.run_event(
            quote(
                day=1,
                hour="09:51:05",
                price="10.1",
                prev_close="10",
                amount_cny="1000",
                volume_shares="100",
                low_cny="9.8",
                high_cny="10.2",
            )
        )
        self.assertEqual(self.s["orders"][-1]["state"], "FILLED")
        self.assertEqual(self.s["stopped"][self.code], DAYS[1])

    def test_missing_atr_entry_asymmetry(self):
        event = published(2)
        for c in event["choices"]:
            c["atr"] = None
        self.run_event(event)
        self.run_event(quote(price="10.071"))
        self.run_event(quote(2, hour="09:36:00", price="9.949"))
        self.assertEqual(
            [o["close_reason"] for o in self.s["orders"]], ["SKIP_PRICE_DEVIATION", "SKIP_PRICE_DEVIATION"]
        )

    def test_sale_releases_cost_and_same_day_report_must_be_newer_than_exit(self):
        self.opened()
        r = published(day=1)
        r.update(choices=[], sectors={"1": dict(state="EXIT")})
        self.run_event(r)
        self.run_event(quote(day=1, hour="09:35:05", price="10.2"))
        stale = published(day=1, hour="10:35:00")
        stale["data_at"] = r["at"]
        self.run_event(stale)
        self.assertEqual(self.s["audit"][-1]["reason"], "SKIP_STALE_REPORT")
        self.run_event(published(day=1, hour="13:05:00"))
        self.assertEqual(self.s["orders"][-1]["state"], "PENDING")
        self.assertEqual(D(self.s["cash"]), 50200)

    def test_single_reduction_across_different_days_and_intervening_hold(self):
        p = self.opened()
        for day, clock, direction in [
            (0, "10:35:00", "WEAK"),
            (0, "13:05:00", "HOLD"),
            (1, "09:35:00", "WEAK"),
        ]:
            r = published(day=day, hour=clock)
            r.update(choices=[], sectors={"1": dict(state=direction)})
            self.run_event(r)
        self.assertEqual(self.s["orders"][-2]["close_reason"], "SUPERSEDED")
        self.assertEqual(self.s["orders"][-1]["reason"], "AI_WEAK_CROSS_DAY_2")
        self.assertEqual(len(p["weak_days"]), 2)

    def test_expiry_exemption_and_wide_limit_protection(self):
        p = rules.open_position("10", DAYS[0], REGIME, None, ".2")
        q = quote(day=2, hour="14:06:00", price="10.05")["quote"]
        self.assertIsNone(rules.on_price(p, q, 3, fresh_up=True))
        self.assertEqual(rules.on_price(p, q, 3), "TIME_EXIT_MAX_DAYS")
        rules.on_price(p, quote(price="10.35")["quote"], 0)
        self.assertEqual(D(p["breakeven_price"]), D("10.10"))
        self.assertEqual(rules.on_price(p, quote(price="9.3")["quote"], 1), "BREAKEVEN_PROTECT")

    def test_trail_after_partial_and_stagnant_after_two_sessions(self):
        pos = rules.open_position("10", DAYS[0], REGIME, ".03", ".1")
        pos["reduced"] = True
        self.assertIsNone(rules.on_price(pos, quote(price="10.7")["quote"], 0))
        line = D(pos["trailing_price"])
        self.assertEqual(line, D("10.7") * (1 - D(".012") * D(".75")))
        self.assertEqual(rules.on_price(pos, quote(price="10.5")["quote"], 1), "TRAILING_TAKE_PROFIT")
        idle = rules.open_position("10", DAYS[0], REGIME, None, ".1")
        self.assertIsNone(rules.on_price(idle, quote(hour="14:04:59")["quote"], 2))
        self.assertEqual(rules.on_price(idle, quote(hour="14:05:00")["quote"], 2), "TIME_EXIT_STAGNANT")

    def test_retreat_and_weak_exit_cannot_be_rescinded(self):
        for reason in ("AI_RETREAT", "AI_WEAK_CROSS_DAY_2", "BREAKEVEN_PROTECT", "TRAILING_TAKE_PROFIT"):
            with self.subTest(reason=reason):
                pos = rules.open_position("10", DAYS[0], REGIME, None, ".1")
                order = dict(reason=reason, action="EXIT", trigger_price="10")
                q = quote(
                    day=1,
                    hour="09:35:00",
                    price="10.3",
                    prev_close="10",
                    low_cny="10",
                    high_cny="10.4",
                    amount_cny="1000",
                    volume_shares="100",
                )["quote"]
                self.assertEqual(rules.overnight(order, pos, q, "UP"), "FILL")

    def test_split_adjustments(self):
        p = self.opened()
        action = dict(
            id="split1",
            source="archived:test",
            kind="SHARE_SPLIT",
            etf=self.code,
            effective_date=DAYS[1],
            published_at=DAYS[0] + "T08:00:00+08:00",
            numerator=2,
            denominator=1,
        )
        self.run_event(event("action", 1, "00:00:00", step="SPLIT", action=action))
        self.assertEqual(D(p["cost"]), 5)
        self.assertEqual(p["book"]["lots"][0]["remaining"], 2000)
        self.assertEqual(D(p["book"]["lots"][0]["basis"]), 10000)
        action = dict(action, id="split2", numerator=3, effective_date=DAYS[2])
        self.run_event(event("action", 2, "00:00:00", step="SPLIT", action=action))
        self.assertEqual(p["book"]["lots"][0]["remaining"], 6000)
        self.assertEqual(D(p["cost"]), D("1.666666666667"))
        rules.reprice(p, DAYS[2], "BEAR_DEFENSE")
        self.assertEqual(rules.on_price(p, quote(day=2, price="1.667")["quote"], 1), None)


@skipUnless(os.environ.get("STAGE2_TEST_ENV_FILE"), "isolated PostgreSQL required")
class Durable(TestCase):
    def test_restart_applies_overdue_actions_before_report_exactly_once(self):
        from unittest.mock import patch
        from modules.strategy_hermes.stage2.v22_worker import FrozenWorker

        settings = Settings.read(os.environ["STAGE2_TEST_ENV_FILE"])
        ledger = PostgresLedger(settings, "FROZEN")
        ledger.migrate()
        code = candidate(1)["etf"]
        common = dict(etf=code, source="frozen:test", published_at=DAYS[0] + "T08:00:00+08:00")
        actions = [
            dict(common, id="d", kind="CASH_DIVIDEND", record_date=DAYS[0], ex_date=DAYS[1],
                 pay_date=DAYS[2], cash_per_share_cny=".10"),
            dict(common, id="s", kind="SHARE_SPLIT", effective_date=DAYS[2], numerator=2, denominator=1),
        ]
        config = dict(namespace="stock-v4:test:v22:" + uuid4().hex, capital="50000", calendar=DAYS,
                      failure_threshold=2, corporate_actions=actions,
                      sessions={DAYS[3]: dict(regime=REGIME, regime_as_of=DAYS[2] + "T15:00:00+08:00",
                                              atr_by_code={})})
        worker = FrozenWorker(ledger, config)
        store = worker.store
        store.process(published())
        store.process(quote())
        report = published(day=3)
        try:
            # First exercise monitor-only recovery using its own persistent account.
            monitor_config = dict(config, namespace="stock-v4:test:v22:" + uuid4().hex)
            monitor = FrozenWorker(ledger, monitor_config)
            try:
                monitor.store.process(published())
                monitor.store.process(quote())
                for _ in range(2):
                    FrozenWorker(ledger, monitor_config).maintenance(moment(DAYS[3] + "T09:01:00+08:00"))
                recovered = monitor.store.read()
                self.assertEqual(D(recovered["cash"]), 40100)
                self.assertEqual(recovered["positions"][code]["book"]["lots"][0]["remaining"], 2000)
                # A retroactively supplied split after the ledger has moved on needs
                # historical evidence. Never apply it to today's position.
                late = dict(actions[1], id="late", effective_date=DAYS[1])
                changed = FrozenWorker(ledger, dict(monitor_config, corporate_actions=actions + [late]))
                with self.assertRaisesRegex(ValueError, "restore and replay"):
                    changed.maintenance(moment(DAYS[3] + "T09:02:00+08:00"))
                self.assertEqual(recovered, monitor.store.read())
            finally:
                with ledger._connect() as conn:
                    conn.execute("DELETE FROM v22_test_receipts WHERE ns=%s", (monitor_config["namespace"],))
                    conn.execute("DELETE FROM v22_test_accounts WHERE ns=%s", (monitor_config["namespace"],))
            # A publication can arrive before the first monitor tick after restart.
            with patch("modules.strategy_hermes.stage2.v22_worker.published_event", return_value=report):
                with self.assertRaisesRegex(RuntimeError, "rollback"):
                    with ledger._connect() as conn, conn.transaction():
                        worker.published(conn, report, {})
                        raise RuntimeError("rollback")
                self.assertFalse(store.read()["actions"])
                with ledger._connect() as conn, conn.transaction():
                    worker.published(conn, report, {})
            for _ in range(2):
                FrozenWorker(ledger, config).maintenance(moment(DAYS[3] + "T10:00:00+08:00"))
            state = store.read()
            self.assertEqual([a["step"] for a in state["actions"]], ["RECORD", "EX", "SPLIT", "PAY"])
            self.assertEqual(state["entitlements"]["d"]["quantity"], 1000)
            self.assertEqual(D(state["cash"]), 40100)
            pos = state["positions"][code]
            self.assertEqual(D(pos["cost"]), D("4.95"))
            self.assertEqual(pos["book"]["lots"][0]["remaining"], 2000)
        finally:
            with ledger._connect() as conn, conn.transaction():
                conn.execute("DELETE FROM v22_test_receipts WHERE ns=%s", (config["namespace"],))
                conn.execute("DELETE FROM v22_test_accounts WHERE ns=%s", (config["namespace"],))

    def test_existing_worker_runs_the_frozen_monitor_on_its_own_thread(self):
        import json
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from types import SimpleNamespace
        from time import monotonic, sleep
        from unittest.mock import patch
        from modules.strategy_hermes.stage2.v22_worker import monitor_worker

        settings = Settings.read(os.environ["STAGE2_TEST_ENV_FILE"])
        ns = "stock-v4:test:v22:" + uuid4().hex
        source = PostgresLedger(settings, "FROZEN")
        source.migrate()
        store = FrozenAccount(PostgresLedger(replace(settings, namespace=ns), "FROZEN"))
        store.initialize("50000", DAYS)
        store.process(published())
        q = quote()
        raw = dict(q["quote"], source="frozen:test", book_observed_at=q["at"])
        snap = dict(
            schema_version="hotspot_market_snapshot_v1",
            snapshot_id="v22-thread",
            source="frozen:test",
            revision_seq=1,
            trade_date=DAYS[0],
            observed_at=q["at"],
            mode="PARTIAL_REALTIME",
            quality={},
            sectors=[],
            quotes={q["etf"]: raw},
        )
        config = dict(
            namespace=ns,
            capital="50000",
            calendar=DAYS,
            failure_threshold=2,
            sessions={DAYS[0]: dict(regime=REGIME, regime_as_of="2026-11-19T15:00:00+08:00", atr_by_code={})},
        )
        try:
            with TemporaryDirectory(dir=os.environ.get("STAGE1_TEST_ROOT")) as tmp:
                market = Path(tmp, "market.json")
                path = Path(tmp, "config.json")
                market.write_text(json.dumps(snap))
                path.write_text(json.dumps(config))
                args = SimpleNamespace(snapshot_key=None, snapshot_file=market, received_at=q["at"])
                with (
                    patch.dict(os.environ, HERMES_V22_TEST_CONFIG=str(path)),
                    monitor_worker(source, None, args, lambda: False),
                ):
                    deadline = monotonic() + 2
                    while not store.read()["fills"] and monotonic() < deadline:
                        sleep(0.02)
                    self.assertEqual(len(store.read()["fills"]), 1)
                self.assertFalse(hasattr(source, "v22_worker"))
        finally:
            with source._connect() as conn, conn.transaction():
                conn.execute("DELETE FROM v22_test_receipts WHERE ns=%s", (ns,))
                conn.execute("DELETE FROM v22_test_accounts WHERE ns=%s", (ns,))

    def test_racing_events_apply_once_and_conflict_rolls_back(self):
        settings = replace(
            Settings.read(os.environ["STAGE2_TEST_ENV_FILE"]), namespace="stock-v4:test:v22:" + uuid4().hex
        )
        ledger = PostgresLedger(settings, "FROZEN")
        ledger.migrate()
        store = FrozenAccount(ledger)
        store.initialize("50000", DAYS)
        try:
            store.process(published())
            q = quote()
            with ThreadPoolExecutor(2) as pool:
                list(pool.map(store.process, [q, q]))
            saved = FrozenAccount(ledger).read()
            self.assertEqual(len(saved["fills"]), 1)
            self.assertEqual(D(saved["cash"]), 40000)
            with self.assertRaisesRegex(ValueError, "conflicting"):
                store.process(q | {"data_at": published()["at"]})
            self.assertEqual(saved, store.read())
        finally:
            with ledger._connect() as conn, conn.transaction():
                conn.execute("DELETE FROM v22_test_receipts WHERE ns=%s", (ledger.ns,))
                conn.execute("DELETE FROM v22_test_accounts WHERE ns=%s", (ledger.ns,))


# ---------------- OCTOP v2.2.1 (sections 4.1, 5.4-5.7, 6) ----------------
V221 = {"id": "v221-20261210", "fallback_atr": {
    "BEAR_DEFENSE": {"0.10": ".0290", "0.20": ".0406"},
    "RANGE_ROTATION": {"0.10": ".0350", "0.20": ".0490"},
    "BULL_OFFENSE": {"0.10": ".0375", "0.20": ".0525"},
}, "sys_risk": dict(rules.SYS_RISK_DEFAULTS)}


def risk(day, hour, state="RED", trigger="A"):
    e = event("sys_risk", day, hour, trade_date=DAYS[day], state=state,
              trigger=trigger if state == "RED" else None, metrics={})
    e["lit_at"] = e["at"] if state == "RED" else None
    return e


def trend(status="READY", bullish=True):
    if status != "READY":
        return dict(status="UNKNOWN", above=None, slope_nonnegative=None)
    return dict(status="READY", above=bullish, slope_nonnegative=True)


class V221Engine(TestCase):
    def setUp(self):
        self.days = Calendar(DAYS)
        self.code = candidate(1)["etf"]
        self.s = engine.account("50000", strategy_revision=V221)

    def run_event(self, e):
        apply(self.s, e, self.days)

    def report(self, n=1, day=0, hour="09:35:00", slot="09:35", regime="RANGE_ROTATION", trends=None):
        e = published(n, day=day, hour=hour)
        e.update(slot=slot, regime=regime)
        e["id"] += slot
        for row in e["choices"]:
            row["explicit_selection"] = True
            if trends is not None:
                row["daily_trend"] = trends.get(row["etf"], trend())
        return e

    def opened(self, regime="RANGE_ROTATION"):
        self.run_event(self.report(regime=regime))
        self.run_event(quote())
        return self.s["positions"][self.code]

    def order(self):
        return engine.active(self.s, self.code)

    # ---- sell overlay (5.4) ----
    def test_overlay_is_read_only(self):
        self.opened()
        normal, red = deepcopy(self.s), deepcopy(self.s)
        apply(red, risk(1, "09:59:00"), self.days)
        for state in (normal, red):
            apply(state, quote(day=1, hour="10:00:00", price="10.21"), self.days)
        self.assertEqual(normal["positions"][self.code], red["positions"][self.code])
        self.assertIsNone(engine.active(red, self.code))

    def test_overlay_reduce_with_snapshot_target_and_trailing_init(self):
        pos = self.opened()
        self.run_event(risk(1, "09:59:00"))
        self.run_event(quote(day=1, hour="10:00:00", price="10.29"))
        sale = [o for o in self.s["orders"] if o["action"] == "REDUCE"][0]
        self.assertEqual((sale["reason"], sale["trigger_lines"], sale["state"]), ("TARGET_PROFIT_REDUCE", "OVERLAY", "FILLED"))
        self.assertEqual(D(sale["trigger_target"]), D(".028"))
        self.assertEqual(sale["sys_risk_event"], self.s["sys_risk"]["id"])
        self.assertTrue(pos["reduced"] and pos["target_filled"])
        self.assertEqual(D(pos["trailing_price"]), D("10.29") * (1 - D(pos["lines"]["drawdown"])))  # base lines

    def test_overlay_breakeven_and_trailing(self):
        self.opened()
        base = deepcopy(self.s)
        self.run_event(quote(day=1, hour="10:00:00", price="10.21"))      # peak +2.1%: base arm 2.2% not reached
        self.assertIsNone(self.s["positions"][self.code]["breakeven_price"])
        self.run_event(risk(1, "10:00:30"))
        self.run_event(quote(day=1, hour="10:01:00", price="10.05"))
        exit_ = [o for o in self.s["orders"] if o["action"] == "EXIT"][0]
        self.assertEqual((exit_["reason"], exit_["trigger_lines"]), ("BREAKEVEN_PROTECT", "OVERLAY"))
        self.s = base
        self.run_event(quote(day=1, hour="10:00:00", price="10.30"))      # +3.0%: below the 3.2% base target
        self.assertIsNone(self.s["positions"][self.code]["trailing_price"])
        self.run_event(risk(1, "10:00:30"))
        self.run_event(quote(day=1, hour="10:01:00", price="10.14"))      # 10.30 x (1 - 1.52%) = 10.1434
        exit_ = [o for o in self.s["orders"] if o["action"] == "EXIT"][0]
        self.assertEqual((exit_["reason"], exit_["trigger_lines"]), ("TRAILING_TAKE_PROFIT", "OVERLAY"))

    def test_stop_and_time_exit_stay_on_base_lines(self):
        self.opened()
        self.run_event(risk(1, "10:00:00"))
        self.run_event(quote(day=1, hour="10:00:05", price="9.66"))       # weaker BEAR stop would be 9.68
        self.assertIsNone(self.order())
        self.run_event(risk(2, "14:09:00"))
        self.run_event(quote(day=2, hour="14:10:00", price="10"))         # BEAR stagnant 2 days; RANGE 3
        self.assertIsNone(self.order())
        self.run_event(quote(day=2, hour="14:10:05", price="9.63"))
        self.assertEqual((self.order() or self.s["orders"][-1])["reason"], "STOP_LOSS_HIT")
        self.assertEqual(self.s["orders"][-1]["trigger_lines"], "BASE")

    def test_locked_same_day_position_is_not_overlaid(self):
        self.opened()
        self.run_event(risk(0, "10:00:00"))
        self.run_event(quote(hour="10:00:05", price="10.29"))
        self.assertIsNone(self.order())

    def test_release_states_a_and_c(self):
        self.opened()
        self.run_event(risk(1, "10:00:00"))
        self.run_event(risk(1, "10:20:00", state="NORMAL"))
        self.run_event(quote(day=1, hour="10:20:05", price="10.29"))       # A: overlay gone with the light
        self.assertIsNone(self.order())
        self.run_event(risk(1, "10:30:00"))
        self.run_event(quote(day=1, hour="10:30:05", price="10.29", bid1_cny=None))
        pending = self.order()
        self.assertEqual((pending["trigger_lines"], pending["last_block"]), ("OVERLAY", "WAIT_BID"))
        self.run_event(risk(1, "10:50:00", state="NORMAL"))
        self.assertEqual(self.order()["state"], "PENDING")                  # C: release does not cancel

    # ---- reduce review (5.5) ----
    def test_overnight_review_uses_trigger_target_with_legacy_fallback(self):
        pos = self.opened()
        order = dict(reason="TARGET_PROFIT_REDUCE", action="REDUCE", trigger_target=".028")
        q = quote(day=2, hour="09:40:00", price="10.18")["quote"]         # +1.8%: 0.6 x 2.8% = 1.68%
        self.assertEqual(rules.overnight(order, pos, q, None), "FILL")
        del order["trigger_target"]                                        # 0.6 x base 3.2% = 1.92%
        self.assertEqual(rules.overnight(order, pos, q, None), "CANCEL")

    def review_cancel(self, revision):
        self.s = engine.account("50000", strategy_revision=revision) if revision else engine.account("50000")
        pos = self.opened()
        pos.update(peak="10.30", trailing_price="10.10")
        engine.record_admitted_sale(self.s, event("quote", 1, "14:50:00"), self.code, "TARGET_PROFIT_REDUCE", "10.30")
        self.run_event(quote(day=2, hour="09:40:00", price="10.05"))
        return self.s["orders"][-2 if self.code not in self.s["positions"] else -1]

    def test_review_cancel_keeps_v221_trailing_and_old_revision_clears_it(self):
        cancelled = self.review_cancel(V221)
        self.assertEqual(cancelled["close_reason"], "OVERNIGHT_REVIEW_CANCELLED")
        self.assertNotIn(self.code, self.s["positions"])                   # trailing exit on the same frame
        self.assertEqual(self.s["orders"][-1]["reason"], "TRAILING_TAKE_PROFIT")
        self.review_cancel(None)
        self.assertIsNone(self.s["positions"][self.code]["trailing_price"])

    # ---- AI WEAK double confirmation (v2.2.1 weak patch) ----
    def vq(self, day, hour, price, avg="10.05", **fields):
        """Quote whose intraday VWAP is ``avg`` (prev_close 10, range 9.8-10.3)."""
        line = dict(prev_close="10", low_cny="9.8", high_cny="10.3", volume_shares="1000000",
                    amount_cny=str(D(avg) * 1000000)) if avg else {}
        self.run_event(quote(day=day, hour=hour, price=price, **(line | fields)))

    def weak(self, day, hour, slot, direction="WEAK"):
        r = self.report(day=day, hour=hour, slot=slot)
        r.update(choices=[], sectors={"1": dict(state=direction)})
        self.run_event(r)
        return self.s["audit"][-1]["reason"] if self.s["audit"] else None

    def test_weak_confirms_against_frames_committed_while_the_report_was_publishing(self):
        # Report stamped 14:09:11, committed after 14:10:40 frames moved observed_at/quote_polled_at past it.
        pos = self.opened()
        self.vq(1, "14:04:30", "9.95")
        self.run_event(event("snapshot", 1, "14:10:40", quotes={self.code: dict(
            price_cny="9.95", observed_at=DAYS[1] + "T14:10:39+08:00", tradeable=True, pre_close_cny="10",
            low_cny="9.8", high_cny="10.3", volume_shares="1000000", amount_cny="10050000")}))
        self.assertEqual(pos["quote_polled_at"], DAYS[1] + "T14:10:40+08:00")
        r = self.report(day=1, hour="14:09:11", slot="14:05")
        r.update(choices=[], sectors={"1": dict(state="WEAK")}, data_at=DAYS[1] + "T14:05:13+08:00")
        self.run_event(r)
        self.assertEqual(self.s["last_event_at"], DAYS[1] + "T14:10:40+08:00")
        self.assertEqual((pos["weak_days"], self.order()["reason"]), ([DAYS[1]], "AI_FIRST_WEAK_REDUCE"))
        self.assertFalse([a for a in self.s["audit"] if a["reason"] == "SKIP_WEAK_QUOTE_UNAVAILABLE"])

    def test_weak_report_clock_still_rejects_a_poll_older_than_120_trading_seconds(self):
        pos = self.opened()
        self.run_event(event("snapshot", 1, "14:07:00", quotes={self.code: dict(
            price_cny="9.95", observed_at=DAYS[1] + "T14:06:58+08:00", tradeable=True, pre_close_cny="10",
            low_cny="9.8", high_cny="10.3", volume_shares="1000000", amount_cny="10050000")}))
        self.run_event(event("feed", 1, "14:10:40", threshold=6, success=True))
        r = self.report(day=1, hour="14:09:11", slot="14:05")
        r.update(choices=[], sectors={"1": dict(state="WEAK")})
        self.run_event(r)
        self.assertEqual(self.s["audit"][-1]["reason"], "SKIP_WEAK_QUOTE_UNAVAILABLE")
        self.assertEqual(self.s["audit"][-1]["quote_issue"], "STALE")
        self.assertEqual((pos["weak_days"], self.order()), ([], None))

    def test_weak_on_the_buy_day_is_not_counted(self):
        pos = self.opened()
        self.vq(0, "14:04:30", "9.95")
        self.assertEqual(self.weak(0, "14:05:00", "14:05"), "SKIP_WEAK_T0_LOCKED")
        self.assertEqual((pos["weak_days"], self.order()), ([], None))

    def test_morning_slot_neither_counts_nor_clears_and_exit_still_retreats(self):
        pos = self.opened()
        pos["weak_days"] = [DAYS[0]]
        self.vq(1, "09:35:05", "9.95")                                     # below VWAP 10.05
        self.assertEqual(self.weak(1, "09:39:34", "09:35"), "SKIP_WEAK_MORNING_SLOT")
        self.assertEqual((pos["weak_days"], self.order()), ([DAYS[0]], None))
        self.weak(1, "09:40:00", "09:35", "UP")                            # the 09:35 pulse keeps the count
        self.assertEqual(pos["weak_days"], [DAYS[0]])
        self.assertEqual(self.s["morning"][self.code][1], "UP")
        self.weak(1, "09:41:00", "09:35", "EXIT")
        self.assertEqual(self.order()["reason"], "AI_RETREAT")

    def test_up_from_1035_still_clears_weak_days(self):
        pos = self.opened()
        pos["weak_days"] = [DAYS[0]]
        self.weak(1, "10:35:00", "10:35", "UP")
        self.assertEqual(pos["weak_days"], [])

    def test_carried_first_weak_reduce_is_cancelled_at_the_open_keeping_trailing(self):
        for revision, expected in ((V221, "CANCELLED"), (None, "FILLED")):
            self.s = engine.account("50000", strategy_revision=revision) if revision else engine.account("50000")
            pos = self.opened()
            pos.update(peak="10.05", trailing_price="9.80", weak_days=[DAYS[1]])
            sale = engine.record_admitted_sale(self.s, event("report", 1, "14:05:00"), self.code,
                                               "AI_FIRST_WEAK_REDUCE", "9.95")
            self.run_event(quote(day=2, hour="09:30:06", price="10.0"))
            self.assertEqual(sale["state"], expected)
            if revision:
                self.assertEqual(sale["close_reason"], "OVERNIGHT_REVIEW_CANCELLED")
                self.assertIsNotNone(pos["trailing_price"])
                self.assertEqual((pos["reduced"], pos["weak_days"]), (False, [DAYS[1]]))

    def test_carried_cross_day_exit_keeps_the_exit_review(self):
        pos = self.opened()
        sale = engine.record_admitted_sale(self.s, event("report", 1, "14:05:00"), self.code,
                                           "AI_WEAK_CROSS_DAY_2", "9.95")
        self.run_event(quote(day=2, hour="09:30:06", price="10.0"))
        self.assertEqual((sale["state"], pos["reduced"]), ("PENDING", False))   # waits for 09:35 as before
        self.run_event(quote(day=2, hour="09:35:06", price="10.0"))
        self.assertEqual(sale["state"], "FILLED")

    def test_above_vwap_blocks_then_a_later_round_below_vwap_confirms(self):
        for prior, reason in (([], "AI_FIRST_WEAK_REDUCE"), ([DAYS[0]], "AI_WEAK_CROSS_DAY_2")):
            self.s = engine.account("50000", strategy_revision=V221)
            pos = self.opened()
            pos["weak_days"] = list(prior)
            self.vq(1, "10:34:30", "10.10")
            self.assertEqual(self.weak(1, "10:35:00", "10:35"), "SKIP_WEAK_ABOVE_VWAP")
            self.assertEqual((pos["weak_days"], self.order()), (prior, None))
            self.vq(1, "13:04:30", "10.00")
            self.weak(1, "13:05:00", "13:05")
            self.assertEqual(pos["weak_days"], prior + [DAYS[1]])
            self.assertEqual(self.s["orders"][-1]["reason"], reason)

    def test_price_equal_to_vwap_is_blocked(self):
        self.opened()
        self.vq(1, "10:34:30", "10.05")
        self.assertEqual(self.weak(1, "10:35:00", "10:35"), "SKIP_WEAK_ABOVE_VWAP")

    def test_previous_close_is_the_fallback_without_vwap(self):
        for field in ("prev_close", "pre_close_cny"):
            for price, blocked in (("9.95", None), ("10.0", "SKIP_WEAK_ABOVE_PREV_CLOSE")):
                self.s = engine.account("50000", strategy_revision=V221)
                pos = self.opened()
                self.vq(1, "10:34:30", price, avg=None, **{field: "10.0"})
                self.assertIsNone(rules.vwap(self.s["quotes"][self.code]))
                audit = self.weak(1, "10:35:00", "10:35")
                if blocked:
                    self.assertEqual((audit, pos["weak_days"]), (blocked, []))
                else:
                    self.assertEqual(self.order()["reason"], "AI_FIRST_WEAK_REDUCE")
        self.s = engine.account("50000", strategy_revision=V221)
        self.opened()
        self.vq(1, "10:34:30", "9.95", avg=None)
        self.assertEqual(self.weak(1, "10:35:00", "10:35"), "SKIP_WEAK_QUOTE_UNAVAILABLE")

    def test_quote_must_be_fresh_tradeable_and_from_the_report_day(self):
        cases = [
            ("10:32:59", {}, "10:35:00", "SKIP_WEAK_QUOTE_UNAVAILABLE"),          # 121 trading seconds
            ("10:33:00", {}, "10:35:00", "AI_FIRST_WEAK_REDUCE"),                 # 120 seconds
            ("11:29:30", {}, "13:01:00", "AI_FIRST_WEAK_REDUCE"),                 # lunch excluded: 90 seconds
            ("11:28:30", {}, "13:01:00", "SKIP_WEAK_QUOTE_UNAVAILABLE"),          # 150 seconds
            ("10:34:30", {"tradeable": False}, "10:35:00", "SKIP_WEAK_QUOTE_UNAVAILABLE"),
        ]
        for observed, fields, at, expected in cases:
            with self.subTest(observed=observed, at=at, fields=fields):
                self.s = engine.account("50000", strategy_revision=V221)
                self.opened()
                self.vq(1, observed, "9.95", **fields)
                slot = "13:05" if at >= "13:00" else "10:35"
                audit = self.weak(1, at, slot)
                got = self.order()["reason"] if self.order() else audit
                self.assertEqual(got, expected)
        self.s = engine.account("50000", strategy_revision=V221)
        self.opened()
        self.vq(1, "10:34:30", "9.95")
        self.s["quotes"][self.code]["observed_at"] = DAYS[1] + "T10:36:00+08:00"   # stamped after every account event
        self.assertEqual(self.weak(1, "10:35:00", "10:35"), "SKIP_WEAK_QUOTE_UNAVAILABLE")
        stored = self.s["quotes"].pop(self.code)
        self.assertEqual(self.weak(1, "13:05:00", "13:05"), "SKIP_WEAK_QUOTE_UNAVAILABLE")
        self.s["quotes"][self.code] = dict(stored, observed_at=DAYS[0] + "T13:04:50+08:00")  # yesterday's quote
        self.assertEqual(self.weak(1, "13:05:00", "13:05"), "SKIP_WEAK_QUOTE_UNAVAILABLE")

    def frame(self, day, hour, observed, price="9.95", avg="10.05", **fields):
        """A monitor snapshot frame at ``hour`` whose quote was last traded at ``observed``."""
        e = event("snapshot", day, hour)
        raw = dict(price_cny=price, observed_at=DAYS[day] + "T" + observed + "+08:00", tradeable=True,
                   pre_close_cny="10", low_cny="9.8", high_cny="10.3", volume_shares="1000000",
                   amount_cny=str(D(avg) * 1000000)) | fields
        e["quotes"] = {self.code: raw}
        self.run_event(e)

    def test_sparse_etf_freshness_follows_the_poll_not_the_last_trade(self):
        pos = self.opened()
        self.frame(1, "14:28:12", "14:28:09")
        self.assertEqual(pos["quote_polled_at"], DAYS[1] + "T14:28:12+08:00")
        self.assertEqual(self.weak(1, "14:30:13", "14:30"), "SKIP_WEAK_QUOTE_UNAVAILABLE")  # 121 s since the poll
        for clock in ("14:31:00", "14:32:05"):                                # no new trade, still polled
            self.frame(1, clock, "14:28:09")
        self.assertEqual(self.s["quotes"][self.code]["observed_at"], DAYS[1] + "T14:28:09+08:00")
        self.assertEqual(pos["quote_polled_at"], DAYS[1] + "T14:32:05+08:00")
        self.weak(1, "14:32:12", "14:30")
        self.assertEqual(self.order()["reason"], "AI_FIRST_WEAK_REDUCE")

    def test_halted_frame_paused_account_and_old_trades_are_unavailable(self):
        pos = self.opened()
        self.frame(1, "10:34:50", "10:34:45")
        self.frame(1, "10:34:55", "10:34:45", tradeable=False)                 # halted: poll clock cleared
        self.assertIsNone(pos["quote_polled_at"])
        self.assertEqual(self.weak(1, "10:35:00", "10:35"), "SKIP_WEAK_QUOTE_UNAVAILABLE")
        self.frame(1, "13:04:50", "13:04:45")
        self.s["paused"] = True
        self.assertEqual(self.weak(1, "13:05:00", "13:05"), "SKIP_WEAK_QUOTE_UNAVAILABLE")
        self.s["paused"] = False
        self.s["quotes"][self.code]["observed_at"] = DAYS[0] + "T14:50:00+08:00"   # fresh poll, stale trade day
        self.assertEqual(self.weak(1, "13:05:01", "13:05"), "SKIP_WEAK_QUOTE_UNAVAILABLE")
        self.assertEqual(rules.weak_confirmation(self.s["quotes"][self.code] | {"observed_at": DAYS[1] + "T13:04:45+08:00"},
                                                 DAYS[1] + "T13:05:02+08:00", polled_at=DAYS[1] + "T13:05:03+08:00"),
                         "SKIP_WEAK_QUOTE_UNAVAILABLE")                          # poll after the report

    def test_old_revision_positions_carry_no_poll_clock(self):
        self.s = engine.account("50000")
        pos = self.opened()
        self.frame(1, "10:34:50", "10:34:45")
        self.assertNotIn("quote_polled_at", pos)

    def test_weak_that_changes_nothing_is_not_checked(self):
        pos = self.opened()
        pos.update(reduced=True, weak_days=[DAYS[1]])
        before = len(self.s["audit"])
        self.weak(1, "13:05:00", "13:05")                                        # no quote at all
        self.assertEqual((len(self.s["audit"]), self.order()), (before, None))

    def test_old_revision_still_counts_the_morning_round(self):
        self.s = engine.account("50000")
        pos = self.opened()
        self.weak(1, "09:35:00", "09:35")
        self.assertEqual((pos["weak_days"], self.order()["reason"]), ([DAYS[1]], "AI_FIRST_WEAK_REDUCE"))

    # ---- buy side (5.6) ----
    def test_red_before_1405_cancels_buys_and_clears_queue_without_revival(self):
        self.run_event(self.report(4))
        self.assertEqual((len(self.s["orders"]), len(self.s["queue"])), (3, 1))
        self.run_event(risk(0, "09:36:00"))
        self.assertTrue(all(o["close_reason"] == "SKIP_INTRADAY_SYS_RISK" for o in self.s["orders"]))
        self.assertEqual(self.s["queue"], [])
        self.assertEqual(sum(a["reason"] == "SKIP_INTRADAY_SYS_RISK" for a in self.s["audit"]), 4)
        self.run_event(risk(0, "10:00:00", state="NORMAL"))
        self.assertTrue(all(o["state"] == "CANCELLED" for o in self.s["orders"]))

    def test_red_after_1405_keeps_late_round_buys_and_flags_fast_exit(self):
        self.run_event(self.report(1, hour="13:05:00", slot="13:05"))
        self.run_event(self.report(2, hour="14:05:00", slot="14:05"))
        early, late = self.s["orders"]
        self.assertEqual((early["candidate"]["slot"], late["candidate"]["slot"]), ("13:05", "14:05"))
        missing = deepcopy(self.s)
        del missing["orders"][1]["candidate"]["slot"]
        self.run_event(risk(0, "14:10:00"))
        self.assertEqual(early["close_reason"], "SKIP_INTRADAY_SYS_RISK")
        self.assertEqual((late["state"], late["candidate"]["fast_exit"]), ("PENDING", True))
        apply(missing, risk(0, "14:10:00"), self.days)
        self.assertTrue(all(o["state"] == "CANCELLED" for o in missing["orders"]))
        del late["candidate"]["fast_exit"]                                 # still RED at the fill
        self.run_event(quote(2, hour="14:10:05"))
        pos = self.s["positions"][candidate(2)["etf"]]
        self.assertEqual((pos["fast_exit"], pos["sys_risk_at_open"]), (True, True))

    def test_red_rounds_skip_early_slots_and_flag_late_slots(self):
        self.run_event(risk(0, "10:00:00"))
        self.run_event(self.report(1, hour="10:35:00", slot="10:35"))
        self.assertEqual((self.s["orders"], self.s["audit"][-1]["reason"]), ([], "SKIP_INTRADAY_SYS_RISK"))
        self.run_event(self.report(1, hour="14:30:00", slot="14:30"))
        self.assertTrue(self.s["orders"][0]["candidate"]["fast_exit"])
        self.run_event(risk(0, "14:30:30", state="NORMAL"))
        self.run_event(quote(hour="14:31:00"))
        pos = self.s["positions"][self.code]
        self.assertEqual((pos["fast_exit"], pos["sys_risk_at_open"]), (True, True))
        normal = engine.account("50000", strategy_revision=V221)
        apply(normal, self.report(1, hour="14:30:00", slot="14:30"), self.days)
        apply(normal, quote(hour="14:31:00"), self.days)
        self.assertEqual(normal["positions"][self.code]["fast_exit"], False)

    def test_yesterdays_red_does_not_block_today(self):
        self.run_event(risk(0, "10:00:00"))
        self.run_event(self.report(1, day=1))
        self.assertEqual(len(self.s["orders"]), 1)

    # ---- FAST_EXIT (5.7) ----
    def test_fast_exit_uses_defensive_lines_in_both_premarket_branches(self):
        pos = self.opened()
        pos["fast_exit"] = True
        branches = deepcopy(self.s)
        self.run_event(dict(event("premarket", 1, "09:00:00"), regime="RANGE_ROTATION"))
        self.assertEqual((pos["regime"], D(pos["lines"]["stop"]), D(pos["stop_loss_price"])),
                         ("BEAR_DEFENSE", D(".032"), D("9.68")))
        self.run_event(dict(event("premarket", 2, "09:00:00"), regime="BULL_OFFENSE"))
        self.assertEqual((pos["regime"], pos["fast_exit"]), ("BEAR_DEFENSE", True))
        change = dict(version=1, parameters=deepcopy(rules.PARAMETERS), sha256="fixture")
        apply(branches, dict(event("premarket", 1, "09:00:00"), regime="BULL_OFFENSE", exit_parameters=change), self.days)
        moved = branches["positions"][self.code]
        self.assertEqual((moved["regime"], D(moved["lines"]["stop"]), moved["fast_exit"]), ("BEAR_DEFENSE", D(".032"), True))

    # ---- P0-B entry filter (6) ----
    def test_range_entry_filter_skips_non_bullish_and_next_rank_fills_in(self):
        codes = [candidate(i)["etf"] for i in range(1, 5)]
        trends = {codes[0]: trend(bullish=False)}
        self.run_event(self.report(4, trends=trends))
        self.assertEqual([o["etf"] for o in self.s["orders"]], codes[1:])
        self.assertIn(dict(reason="SKIP_NON_BULLISH_DAILY_IN_RANGE", etf=codes[0]),
                      [dict(reason=a["reason"], etf=a["etf"]) for a in self.s["audit"]])
        for regime in ("BEAR_DEFENSE", "BULL_OFFENSE"):
            other = engine.account("50000", strategy_revision=V221)
            apply(other, self.report(1, regime=regime, trends=trends), self.days)
            self.assertEqual([o["etf"] for o in other["orders"]], codes[:1], regime)
        old = engine.account("50000", strategy_revision={"id": rules.FREEZE_REVISION,
                                                          "fallback_atr": V221["fallback_atr"]})
        apply(old, self.report(1, trends=trends), self.days)
        self.assertEqual([o["etf"] for o in old["orders"]], codes[:1])

    def test_unknown_daily_trend_passes_with_audit(self):
        self.run_event(self.report(1, trends={self.code: trend("UNKNOWN")}))
        self.assertEqual(len(self.s["orders"]), 1)
        self.assertIn("DAILY_TREND_UNKNOWN", [a["reason"] for a in self.s["audit"]])
        fresh = engine.account("50000", strategy_revision=V221)
        apply(fresh, self.report(1), self.days)                            # older event without the field
        self.assertIn("DAILY_TREND_UNKNOWN", [a["reason"] for a in fresh["audit"]])

    def test_sys_risk_requires_v221_account(self):
        with self.assertRaisesRegex(ValueError, "v221"):
            apply(engine.account("50000"), risk(0, "10:00:00"), self.days)
