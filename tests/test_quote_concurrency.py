"""Check quote ownership, account ordering and order-level depth coverage."""
from copy import deepcopy
from datetime import timedelta
from threading import Event
from time import monotonic
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

import psycopg

from modules.strategy_hermes import account_v22 as engine
from modules.strategy_hermes.simulator import Calendar, moment
from modules.strategy_hermes.stage2.v22_monitor import QuoteMonitor
from modules.strategy_hermes.stage2.v22_replay import apply
from tests.test_engine_v22 import DAYS, candidate, event, published, quote


class QuoteConcurrencyTests(TestCase):
    def test_locked_sale_keeps_price_stop_and_only_fetches_depth_on_sellable_day(self):
        cal = Calendar(DAYS)
        state = engine.account("50000")
        apply(state, published(), cal)
        apply(state, quote(), cal)
        code = candidate(1)["etf"]
        engine.request_sale(state, event("signal", 0, "09:40:00"), code, "AI_FIRST_WEAK_REDUCE", "10")
        first = state["orders"][-1]
        first["last_block"] = "WAIT_BID"
        row = quote()["quote"]  # First tick repeats the stored L1 source timestamp.
        clock = [moment(event("tick", 0, "09:40:05")["at"])]
        requests, plans = [], []

        def market():
            return {code: row}

        def depth(codes):
            requests.append(tuple(codes))
            return {code: dict(row, book_observed_at=clock[0].isoformat())}

        def commit(frame):
            plans.append(frame["depth_order_ids"])
            apply(state, frame, cal)

        monitor = QuoteMonitor(SimpleNamespace(read=lambda: deepcopy(state), process=commit),
                               DAYS, market, depth, lambda: clock[0], failure_threshold=2)
        monitor.tick()
        self.assertEqual(first["last_block"], "WAIT_T1")
        row = quote(hour="10:00:00", price="9")["quote"]
        clock[0] = moment(row["observed_at"])
        monitor.tick()
        stop = state["orders"][-1]
        self.assertEqual((first["close_reason"], stop["reason"], stop["last_block"]), ("SUPERSEDED", "STOP_LOSS_HIT", "WAIT_T1"))
        self.assertEqual((requests, plans), ([], [[], []]))
        self.assertEqual(state["quotes"][code]["price_cny"], "9")
        row = quote(day=1, hour="09:51:00", price="9")["quote"]
        clock[0] = moment(row["observed_at"])
        monitor.tick()
        self.assertEqual((requests, plans[-1], stop["state"]), ([(code,)], [stop["id"]], "FILLED"))

    def test_partial_and_unknown_lots_keep_depth_and_do_not_sell_locked_shares(self):
        cal = Calendar(DAYS)
        code = candidate(1)["etf"]
        for unlocked, expected_fill in ((DAYS[0], 400), (None, 0)):
            with self.subTest(sellable_from=unlocked):
                state = engine.account("50000")
                apply(state, published(), cal)
                apply(state, quote(), cal)
                lots = state["positions"][code]["book"]["lots"]
                lots[0].update(remaining=600, basis="6000")
                lots.append(dict(lots[0], remaining=400, basis="4000", sellable_from=unlocked))
                engine.request_sale(state, event("signal", 0, "09:45:00"), code, "AI_RETREAT", "10")
                order = state["orders"][-1]
                row = quote(hour="10:00:00")["quote"]
                calls = []

                def depth(codes):
                    calls.append(tuple(codes))
                    return {code: dict(row, book_observed_at=row["observed_at"])}

                monitor = QuoteMonitor(SimpleNamespace(read=lambda: deepcopy(state), process=lambda e: apply(state, e, cal)),
                                       DAYS, lambda: {code: row}, depth, lambda: moment(row["observed_at"]), failure_threshold=2)
                monitor.tick()
                self.assertEqual(calls, [(code,)])
                self.assertEqual(order["remaining"], 1000 - expected_fill)
                self.assertEqual(lots[0]["remaining"], 600)
                if expected_fill:
                    monitor.tick()
                    self.assertEqual(calls, [(code,)])
                    self.assertEqual(order["last_block"], "WAIT_T1")

    def test_mixed_pending_buy_and_locked_sale_freeze_only_the_buy_id(self):
        cal = Calendar(DAYS)
        state = engine.account("50000")
        apply(state, published(2), cal)
        apply(state, quote(1), cal)
        held, buying = (candidate(i)["etf"] for i in (1, 2))
        engine.request_sale(state, event("signal", 0, "09:40:00"), held, "AI_FIRST_WEAK_REDUCE", "10")
        sale, buy = engine.active(state, held), engine.active(state, buying)
        rows = {candidate(i)["etf"]: quote(i, hour="09:40:05")["quote"] for i in (1, 2)}
        now = moment(rows[buying]["observed_at"])
        called, plans = [], []

        def depth(codes):
            called.append(codes)
            return {code: dict(rows[code], book_observed_at=now.isoformat()) for code in codes}

        def commit(frame):
            plans.append(frame["depth_order_ids"])
            apply(state, frame, cal)

        monitor = QuoteMonitor(SimpleNamespace(read=lambda: deepcopy(state), process=commit), DAYS, lambda: rows,
                               depth, lambda: now, failure_threshold=2)
        monitor.tick()
        self.assertEqual((called, plans), ([[buying]], [[buy["id"]]]))
        self.assertEqual((sale["state"], sale["last_block"], buy["state"]), ("PENDING", "WAIT_T1", "FILLED"))

    def test_only_orders_covered_by_this_depth_plan_can_consume_it(self):
        code = candidate(1)["etf"]
        for mode in ("fresh", "absent", "repeated", "replaced"):
            with self.subTest(mode=mode):
                state = engine.account("50000")
                at = moment(quote()["at"])
                clock = [at]
                depth_calls = []
                if mode == "replaced":
                    apply(state, published(hour="09:35:00"), Calendar(DAYS))
                def read():
                    old = deepcopy(state)
                    if not getattr(read, "interleaved", False):
                        read.interleaved = True
                        commit = published(hour="09:35:04")
                        if mode == "replaced":
                            engine.cancel(state, commit, state["orders"][0], "SUPERSEDED")
                        apply(state, commit, Calendar(DAYS))
                        if mode == "repeated":
                            state["quotes"][code] = quote()["quote"]
                    return old
                def market():
                    key = candidate(2)["etf"] if mode == "absent" and clock[0] == at else code
                    return {key: dict(quote()["quote"], observed_at=clock[0].isoformat())}
                def depth(codes):
                    depth_calls.append(tuple(codes))
                    return {c:dict(quote()["quote"], book_observed_at=clock[0].isoformat()) for c in codes}
                monitor = QuoteMonitor(SimpleNamespace(read=read,process=lambda e:apply(state,e,Calendar(DAYS))),
                                       DAYS, market, depth, lambda:clock[0], failure_threshold=2)
                monitor.tick()
                order = state["orders"][-1]
                self.assertEqual(depth_calls, [(code,)] if mode == "replaced" else [])
                self.assertEqual((order["retries"], order["state"]), (0, "PENDING"))
                if mode in ("fresh","replaced"):
                    self.assertEqual(state["quotes"][code]["observed_at"], at.isoformat())
                clock[0] += timedelta(seconds=5)
                monitor.tick()
                self.assertEqual(order["state"], "FILLED")

    def test_changed_exit_waits_for_its_own_book_and_new_price_stop_uses_current_batch(self):
        code = candidate(1)["etf"]
        for replacing in (False, True):
            with self.subTest(replacing=replacing):
                state = engine.account("50000")
                apply(state, published(), Calendar(DAYS))
                apply(state, quote(), Calendar(DAYS))
                if replacing:
                    engine.request_sale(state, event("signal",1,"10:00:00"), code, "AI_FIRST_WEAK_REDUCE", "10")
                at = [moment(event("tick",1,"10:00:05")["at"])]
                price = "10" if replacing else "9"
                requested = []
                def market():
                    return {code: dict(quote(price=price)["quote"], observed_at=at[0].isoformat())}
                def depth(codes):
                    if replacing and not requested:
                        # Main-thread publication committed a full exit while this batch was in flight.
                        engine.request_sale(state, event("signal",1,"10:00:04"), code, "AI_RETREAT", price)
                    requested.append(tuple(codes))
                    return {code:dict(book_observed_at=at[0].isoformat(), bid1_cny=price,
                                      ask1_cny=price, bid1_depth_cny="20000", ask1_depth_cny="20000")}
                monitor = QuoteMonitor(SimpleNamespace(read=lambda:deepcopy(state),process=lambda e:apply(state,e,Calendar(DAYS))),
                                       DAYS,market,depth,lambda:at[0],failure_threshold=2)
                monitor.tick()
                sale = state["orders"][-1]
                self.assertEqual(requested, [(code,)])
                if replacing:
                    self.assertEqual((sale["reason"],sale["state"]), ("AI_RETREAT","PENDING"))
                    at[0] += timedelta(seconds=5)
                    monitor.tick()
                else:
                    self.assertEqual(sale["reason"], "STOP_LOSS_HIT")
                self.assertEqual(sale["state"], "FILLED")

    def test_slow_maintenance_does_not_prevent_sampling_or_fake_feed_failures(self):
        at = moment(quote()["at"])
        code = candidate(1)["etf"]
        release = Event()
        entering = Event()
        second = Event()
        account_done = Event()
        calls, events = [], []
        def market():
            calls.append(monotonic())
            if len(calls) >= 2:
                second.set()
            return {code:quote()["quote"]}
        def maintenance(now):
            if not entering.is_set():
                entering.set()
                if not release.wait(3):
                    raise AssertionError("maintenance was not released")
                raise psycopg.OperationalError("single failed maintenance")
        def process(event):
            events.append(event["kind"])
            account_done.set()
        store = SimpleNamespace(read=lambda:engine.account("50000"), process=process)
        with patch("modules.strategy_hermes.stage2.v22_monitor.SAMPLE_SECONDS", .03):
            monitor=QuoteMonitor(store,DAYS,market,lambda _:self.fail("unexpected book request"),lambda:at,
                                 failure_threshold=2,maintenance=maintenance,independent_feed=True)
            with monitor:
                try:
                    self.assertTrue(entering.wait(2))
                    self.assertTrue(second.wait(2))
                    self.assertFalse(events)
                finally:
                    release.set()
                self.assertTrue(account_done.wait(2))
            self.assertFalse(monitor.thread.is_alive())
            self.assertFalse(monitor._consumer.is_alive())
            self.assertTrue(events)
            self.assertNotIn("feed", events)
            self.assertEqual(monitor.health()["stages"]["quotes"]["state"], "OK")

    def test_contended_provider_slot_does_not_burst_the_next_two_quotes(self):
        at = moment(quote()["at"])
        waiting, sampled = Event(), Event()
        started = []
        def enabled():
            waiting.set()
            return True
        def market():
            started.append(monotonic())
            if len(started) == 2:
                sampled.set()
            return {candidate(1)["etf"]: quote()["quote"]}
        store = SimpleNamespace(read=lambda: engine.account("50000"), process=lambda _: None)
        with patch("modules.strategy_hermes.stage2.v22_monitor.SAMPLE_SECONDS", .06):
            monitor = QuoteMonitor(store, DAYS, market, lambda _: {}, lambda:at, fetch_enabled=enabled,
                                   failure_threshold=2, independent_feed=True)
            monitor._call_lock.acquire()
            with monitor:
                try:
                    self.assertTrue(waiting.wait(2))
                    self.assertFalse(sampled.wait(.1))
                finally:
                    monitor._call_lock.release()
                self.assertTrue(sampled.wait(2))
        self.assertGreaterEqual(started[1] - started[0], .055)

    def test_slow_account_and_failed_alert_are_separate_from_quote_ingress(self):
        stamp = moment(quote()["at"])
        code = candidate(1)["etf"]
        wait = Event()
        reading = Event()
        two_quotes = Event()
        alert_ran = Event()
        count = 0
        def market():
            nonlocal count
            count += 1
            if count > 1:
                two_quotes.set()
            return {code:quote()["quote"]}
        def read():
            reading.set()
            if not wait.wait(3):
                raise AssertionError("account read was not released")
            return engine.account("50000")
        def alerts():
            alert_ran.set()
            raise RuntimeError("outbox unavailable")
        frames = []
        with patch("modules.strategy_hermes.stage2.v22_monitor.SAMPLE_SECONDS", .03):
            monitor = QuoteMonitor(SimpleNamespace(read=read, process=frames.append),DAYS,market,lambda _: {},
                                   lambda:stamp, failure_threshold=3, alerts=alerts, independent_feed=True)
            with monitor:
                try:
                    self.assertTrue(reading.wait(2))
                    self.assertTrue(alert_ran.wait(2))
                    self.assertTrue(two_quotes.wait(2))
                finally:
                    wait.set()
            self.assertTrue(all(f["kind"]=="snapshot" for f in frames))
            self.assertEqual(count, len(frames))
            self.assertFalse(monitor._notifier.is_alive())
            self.assertEqual(monitor.health()["stages"]["alerts"]["error_type"], "RuntimeError")
