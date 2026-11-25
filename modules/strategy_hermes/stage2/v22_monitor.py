"""Single test-worker monitor for supplied market snapshots and on-demand depth."""

from copy import deepcopy
from datetime import time
from threading import Event, Thread
import logging

import psycopg
from redis.exceptions import RedisError
from time import monotonic

from .. import account_v22 as engine
from ..simulator import Calendar, moment
from .provider_errors import ProviderFailure
from .inputs import CLOSED_STATUS


def snapshot_event(state, event, calendar):
    """Persist just held/pending quotes. Execute exits before allocating incoming cash."""
    quotes = event["quotes"]
    books = event.get("books", {})
    for code in sorted(scope(state), key=lambda c: (c not in state["positions"], c)):
        item = engine.active(state, code)
        if code not in quotes:
            if item and item["action"] == "BUY":
                engine.retry_book(state, event, item)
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
        engine.quote(state, child, calendar)


def scope(state):
    return (
        set(state["positions"])
        | {o["etf"] for o in state["orders"] if o["state"] == "PENDING"}
        | {c["etf"] for c in state["queue"]}
    )


class QuoteMonitor:
    """Adapters supply one full-market snapshot, one bounded depth batch and a shared account store."""

    def __init__(
        self, store, days, market, depth, clock, *, failure_threshold, maintenance=None,
        paused=lambda: False, fetch_enabled=lambda: True,
    ):
        if not 1 <= failure_threshold <= 100:
            raise ValueError("positive failure threshold required")
        self.store, self.market, self.depth, self.clock = store, market, depth, clock
        self.calendar = Calendar(days)
        self.maintenance, self.paused = maintenance, paused
        self.fetch_enabled = fetch_enabled
        self.threshold = failure_threshold
        self.latest = None
        self.delay = 5
        self.stop = Event()
        self.thread = Thread(target=self.run, name="hermes-v22-quotes", daemon=False)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *_):
        self.stop.set()
        self.thread.join()

    def tick(self):
        now = self.clock()
        if self.paused():
            return
        if self.maintenance:
            self.maintenance(now)
            owner = getattr(self.maintenance, "__self__", None)
            if owner is not None and hasattr(owner, "calendar"):
                self.calendar = owner.calendar
        if not self.calendar.legal(now) or now.time() >= time(14, 57) or not self.fetch_enabled():
            return
        state = self.store.read()
        started = monotonic()
        try:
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
            received = self.clock().isoformat()
            event = dict(
                kind="snapshot", id="quotes:" + received, at=received, data_at=received, quotes=snapshot
            )
            preview = deepcopy(state)
            snapshot_event(preview, event, self.calendar)
            codes = sorted(
                {o["etf"] for s in (state, preview) for o in s["orders"] if o["state"] == "PENDING"}
            )
            if len(codes) > 100:
                raise ValueError("depth request exceeds batch budget")
            if codes:
                try:
                    event["books"] = self.depth(codes)
                except (ValueError, OSError, RedisError, ProviderFailure):
                    # Keep price-trigger evidence even during a depth transport outage.
                    event["books"] = {}
                    event["at"] = self.clock().isoformat()
                    self.store.process(event)
                    raise
        except (ValueError, OSError, RedisError, ProviderFailure) as exc:
            stamp = self.clock().isoformat()
            elapsed_ms = int((monotonic() - started) * 1000)
            error_code = getattr(exc, "code", None) or getattr(exc, "kind", None) or type(exc).__name__
            self.store.process(
                dict(
                    kind="feed",
                    id="failed:" + stamp,
                    at=stamp,
                    data_at=stamp,
                    success=False,
                    threshold=self.threshold,
                    error_code=str(error_code)[:64],
                    error=str(exc)[:160],
                    elapsed_ms=elapsed_ms,
                )
            )
            self.delay = min(30, self.delay * 2)
            return
        finished = self.clock().isoformat()
        event["at"] = finished
        self.store.process(event)
        if state["failures"]:
            self.store.process(
                dict(
                    kind="feed",
                    id="restored:" + finished,
                    at=finished,
                    data_at=finished,
                    success=True,
                    threshold=self.threshold,
                )
            )
        self.delay = 5

    def run(self):
        while not self.stop.is_set():
            start = monotonic()
            try:
                self.tick()
            except (psycopg.Error, RedisError, OSError, ValueError, KeyError, ProviderFailure) as error:
                logging.getLogger(__name__).error("v2.2 test worker tick failed: %s", error)
                self.delay = min(30, self.delay * 2)
            self.stop.wait(max(0, self.delay - (monotonic() - start)))
