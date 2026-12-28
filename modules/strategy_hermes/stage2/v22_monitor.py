"""Single test-worker monitor for supplied market snapshots and on-demand depth."""

from copy import deepcopy
from datetime import time
from queue import Empty, Full, Queue
from threading import Event, Lock, Thread
import logging

import psycopg
from redis.exceptions import RedisError
from time import monotonic

from .. import account_v22 as engine
from ..simulator import Calendar, moment
from .provider_errors import ProviderFailure
from .inputs import CLOSED_STATUS


def snapshot_event(state, event, calendar, dispatch=None):
    """Persist just held/pending quotes. Execute exits before allocating incoming cash."""
    quotes = event["quotes"]
    books = event.get("books", {})
    for code in sorted(scope(state), key=lambda c: (c not in state["positions"], c)):
        item = engine.active(state, code)
        if code not in quotes:
            if item and item["action"] in ("BUY", "ADD"):
                if engine.book_covered(event, item):
                    engine.retry_book(state, event, item, "MISSING_QUOTE")
                engine.allocate(state, event)
            continue
        raw = quotes[code]
        book = books.get(code) or {}
        q = dict(
            raw,
            prev_close=raw.get("pre_close_cny", raw.get("prev_close")),
            tradeable=raw.get("tradeable") is True
            and raw.get("trading_status") not in CLOSED_STATUS | {"HALTED", "DELISTED"},
        )
        for key in ("bid1_cny", "ask1_cny", "ask1_depth_cny", "bid1_depth_cny", "book_observed_at"):
            q.pop(key, None)
        if book and moment(q["observed_at"]) <= moment(book["book_observed_at"]) <= moment(event["at"]):
            for key in ("book_observed_at", "bid1_cny", "ask1_cny", "bid1_depth_cny", "ask1_depth_cny"):
                if key in book:
                    q[key] = book[key]
        child = dict(event, id=event["id"] + ":" + code, etf=code, quote=q, data_at=raw["observed_at"])
        engine.quote(state, child, calendar, dispatch)


def scope(state):
    return (
        set(state["positions"])
        | {o["etf"] for o in state["orders"] if o["state"] == "PENDING"}
        | {c["etf"] for c in state["queue"]}
    )


def pending_depth_orders(state, day):
    for order in state["orders"]:
        if order["state"] == "PENDING":
            pos = state["positions"].get(order["etf"])
            if order["action"] in ("BUY", "ADD") or pos is None or not engine.sale_locked_today(pos["book"], day):
                yield order


SAMPLE_SECONDS = 5
DRAIN_SECONDS = 120


class QuoteMonitor:
    """One provider owner and one ordered account consumer, with bounded in-flight work."""
    def __init__(
        self, store, days, market, depth, clock, *, failure_threshold, maintenance=None,
        paused=lambda: False, fetch_enabled=lambda: True, alerts=None, independent_feed=False,
    ):
        if not 1 <= failure_threshold <= 100:
            raise ValueError("positive failure threshold required")
        self.store, self.market, self.depth, self.clock = store, market, depth, clock
        self.calendar = Calendar(days)
        self.maintenance, self.paused = maintenance, paused
        self.fetch_enabled, self.alerts = fetch_enabled, alerts
        self.threshold = failure_threshold
        self.latest = None
        self.stop = Event()
        self._lock = Lock()
        self._call_lock = Lock()
        self._capture_started = 0.0
        self._delays = {"quotes": SAMPLE_SECONDS, "depth": SAMPLE_SECONDS}
        self._health = {}
        self._backpressure = False
        self._frames = Queue(maxsize=1) if independent_feed else None
        self._producer_done = Event()
        self._alerts_due = Event()
        self._alerts_stop = Event()
        self.thread = Thread(target=self.run, name="hermes-v22-quotes", daemon=False)
        self._consumer = (Thread(target=self._consume, name="hermes-v22-account", daemon=False)
                          if independent_feed else None)
        self._notifier = (Thread(target=self._notify, name="hermes-v22-alerts", daemon=False) if alerts else None)

    @property
    def delay(self):
        with self._lock:
            return max(self._delays.values())

    def _observe(self, stage, error=None):
        stamp = self.clock().isoformat()
        with self._lock:
            entry = self._health.setdefault(stage, {"failures": 0})
            changed = error and (entry.get("state") != "ERROR" or entry.get("error_type") != type(error).__name__)
            entry.update(state="ERROR" if error else "OK", at=stamp)
            if error:
                entry.update(last_error_at=stamp, error_type=type(error).__name__, failures=entry["failures"] + 1)
            else:
                entry["last_success_at"] = stamp
        if changed:
            logging.getLogger(__name__).warning("v2.2 %s failed: %s", stage, type(error).__name__)

    def health(self):
        with self._lock:
            return {"stages": {k: dict(v) for k, v in self._health.items()},
                    "backpressure": self._backpressure, "feed_alive": self.thread.is_alive(),
                    "account_alive": self._consumer.is_alive() if self._consumer else self.thread.is_alive(),
                    "alerts_alive": self._notifier.is_alive() if self._notifier else None}

    def __enter__(self):
        started = []
        try:
            for thread in (self._notifier, self._consumer, self.thread):
                if thread is not None:
                    thread.start()
                    started.append(thread)
        except BaseException:
            self.stop.set()
            self._producer_done.set()
            self._alerts_stop.set()
            self._alerts_due.set()
            for thread in started:
                thread.join()
            raise
        return self

    def __exit__(self, *_):
        self.stop.set()
        deadline = monotonic() + DRAIN_SECONDS
        for thread in (self.thread, self._consumer):
            if thread is not None:
                thread.join(max(0, deadline - monotonic()))
        if self._notifier:
            self._alerts_stop.set()
            self._alerts_due.set()
            self._notifier.join(max(0, deadline - monotonic()))
        active = [t.name for t in (self.thread, self._consumer, self._notifier) if t and t.is_alive()]
        if active:
            raise RuntimeError("v2.2 worker did not drain: " + ", ".join(active))

    def _notify(self):
        while True:
            self._alerts_due.wait()
            self._alerts_due.clear()
            try:
                self.alerts()
                self._observe("alerts")
            except Exception as exc:
                self._observe("alerts", exc)
            if self._alerts_stop.is_set():
                return

    def _feed_failure(self, stage, exc, started):
        self._observe(stage, exc)
        with self._lock:
            self._delays[stage] = min(30, self._delays[stage] * 2)
        stamp = self.clock().isoformat()
        code = getattr(exc, "code", None) or getattr(exc, "kind", None) or type(exc).__name__
        return dict(kind="feed", id="failed:" + stamp, at=stamp, data_at=stamp, success=False,
                    threshold=self.threshold, error_code=str(code)[:64], error=str(exc)[:160],
                    elapsed_ms=int((monotonic() - started) * 1000))

    def _capture(self, now):
        with self._lock:
            cal = self.calendar
        if not cal.legal(now) or now.time() >= time(14, 57) or not self.fetch_enabled():
            return None
        started = monotonic()
        try:
            with self._call_lock:
                if self.stop.is_set() or self.paused() or not self.fetch_enabled():
                    return None
                self._capture_started = monotonic()
                snapshot = self.market()
            if not snapshot:
                raise ValueError("missing full-market snapshot")
            latest = {code: q for code, q in (self.latest or {}).items()
                      if moment(q["observed_at"]).date() == now.date()}
            for code, q in snapshot.items():
                when = moment(q["observed_at"])
                if when.date() == now.date() and when <= now and (
                    code not in latest or when >= moment(latest[code]["observed_at"])
                ):
                    latest[code] = q
            self.latest = latest
        except (ValueError, OSError, RedisError, ProviderFailure) as exc:
            return self._feed_failure("quotes", exc, started)
        received = self.clock().isoformat()
        self._observe("quotes")
        with self._lock:
            self._delays["quotes"] = SAMPLE_SECONDS
        return dict(kind="snapshot", id="quotes:" + received, at=received, data_at=received, quotes=snapshot)

    def _apply_frame(self, now, event):
        if self.alerts:
            self._alerts_due.set()
        if event and event["kind"] == "feed":
            self.store.process(event)
            return
        if self.maintenance:
            try:
                self.maintenance(now)
                owner = getattr(self.maintenance, "__self__", None)
                if owner is not None and hasattr(owner, "calendar"):
                    with self._lock:
                        self.calendar = owner.calendar
                self._observe("maintenance")
            except Exception as exc:
                # Collection and the shared snapshot have their own owner. Never execute
                # account decisions before their required corporate actions/day rules.
                self._observe("maintenance", exc)
                return
        if event is None:
            return
        state = self.store.read()
        preview = deepcopy(state)
        snapshot_event(preview, event, self.calendar)
        day = moment(event["at"]).date()
        pending = [o for s in (state, preview) for o in pending_depth_orders(s, day)]
        codes = sorted({o["etf"] for o in pending})
        event["depth_order_ids"] = sorted({o["id"] for o in pending})
        if len(codes) > 100:
            raise ValueError("depth request exceeds batch budget")
        if codes:
            started = monotonic()
            try:
                with self._call_lock:
                    requested_at = self.clock()
                    request_book = (not self.stop.is_set() and not self.paused() and self.fetch_enabled()
                                    and requested_at.date() == now.date() and self.calendar.legal(requested_at)
                                    and requested_at.time() < time(14, 57))
                    if request_book:
                        event["books"] = self.depth(codes)
            except (ValueError, OSError, RedisError, ProviderFailure) as exc:
                # Account for this one physical attempt; preserve price-trigger evidence.
                event["books"] = {}
                event["at"] = self.clock().isoformat()
                failure = self._feed_failure("depth", exc, started)
                self.store.process(event)
                self.store.process(failure)
                return
            if not request_book:
                # A paused/late handoff still carries committed price evidence.
                # No order was checked against a book during this frame.
                event["depth_order_ids"] = []
                self.store.process(event)
                self._observe("account")
                return
            self._observe("depth")
        finished = self.clock().isoformat()
        event["at"] = finished
        self.store.process(event)
        if state["failures"]:
            self.store.process(dict(kind="feed", id="restored:" + finished, at=finished, data_at=finished,
                                    success=True, threshold=self.threshold))
        with self._lock:
            self._delays["depth"] = SAMPLE_SECONDS
        self._observe("account")

    def tick(self):
        """Synchronous single step for replay and deterministic test clocks."""
        if not self.paused():
            now = self.clock()
            self._apply_frame(now, self._capture(now))

    def _consume(self):
        while True:
            try:
                now, event = self._frames.get(timeout=.2)
            except Empty:
                if self._producer_done.is_set() and self._frames.empty():
                    return
                continue
            try:
                self._apply_frame(now, event)
            except Exception as exc:
                self._observe("account", exc)

    def _enqueue(self, frame):
        # Retain the acquired sample even while shutting down. One running frame,
        # one queued frame and at most one producer handoff can exist.
        while True:
            try:
                self._frames.put(frame, timeout=.2)
                with self._lock:
                    self._backpressure = False
                return
            except Full:
                with self._lock:
                    self._backpressure = True
                if not self._consumer.is_alive():
                    raise RuntimeError("v2.2 account consumer stopped")

    def run(self):
        try:
            while not self.stop.is_set():
                start = monotonic()
                try:
                    if self._frames is None:
                        self.tick()
                    elif not self.paused():
                        now = self.clock()
                        self._enqueue((now, self._capture(now)))
                except Exception as exc:
                    self._observe("collection" if self._frames is not None else "account", exc)
                # Waiting behind an earlier depth call must not shorten the interval
                # from this physical quote attempt to the next one.
                next_sample = max(start, self._capture_started) + self.delay
                self.stop.wait(max(0, next_sample - monotonic()))
        finally:
            self._producer_done.set()
