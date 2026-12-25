"""Deliver committed Redis notices from one supervised child of the worker."""

import logging
from multiprocessing import get_context
from pathlib import Path
from queue import Empty, Full
from time import monotonic

import psycopg
from redis.exceptions import RedisError

from ..ledger import encode
from ..workspace_readiness import WORKER_STATUS_TTL, worker_status_key
from .inputs import cache_client
from .market_snapshots import dispatch_market
from .outbox import dispatch, redis_delivery
from .postgres import PostgresLedger

LOG = logging.getLogger(__name__)


def _run(settings, origin, stop, statuses, pause_file):
    ledger = PostgresLedger(settings, origin)
    status = None
    reconnect = False
    with cache_client(settings) as cache:
        while not stop.is_set():
            delay = 1
            try:
                try:
                    status = statuses.get_nowait()
                except Empty:
                    pass
                if reconnect:
                    cache.ping()
                    reconnect = False
                if status is not None:
                    cache.set(worker_status_key(ledger.ns), encode(status), ex=WORKER_STATUS_TTL)
                    status = None
                if not (pause_file and Path(pause_file).exists()):
                    # A single delivery failure leaves the claimed row durable. Probe Redis
                    # before claiming more work so a sustained outage cannot exhaust the queue.
                    result = dispatch_market(ledger, cache)
                    if result in ("PENDING", "FAILED"):
                        reconnect = True
                    elif not stop.is_set():
                        report = dispatch(ledger, "redis", lambda event: redis_delivery(ledger, cache, event))
                        reconnect = report in ("PENDING", "FAILED")
                        stk_pen = "EMPTY"
                        if not reconnect and not stop.is_set():
                            from modules.stock_penetration.notices import dispatch_penetration_notices
                            stk_pen = dispatch_penetration_notices(ledger, cache)
                            reconnect = stk_pen in ("PENDING", "FAILED")
                        if "SENT" in (result, report, stk_pen):
                            delay = 0.25
            except (OSError, RedisError) as exc:
                if not reconnect:
                    LOG.warning("Redis delivery unavailable: %s", type(exc).__name__)
                reconnect = True
            except psycopg.Error as exc:
                LOG.warning("Outbox database unavailable: %s", type(exc).__name__)
            stop.wait(2 if reconnect else delay)


class RedisExecutor:
    def __init__(self, ledger, *, pause_file=None):
        self.ledger = ledger
        self.pause_file = pause_file
        self.context = get_context("spawn")
        self.stop = self.context.Event()
        self.statuses = self.context.Queue(maxsize=1)
        self.process = None
        self.next_start = 0

    def __enter__(self):
        self.pulse()
        return self

    def pulse(self):
        now = monotonic()
        if now < self.next_start or self.process is not None and self.process.is_alive():
            return
        self.next_start = now + 5
        if self.process is not None:
            LOG.warning("Restarting Redis delivery child (exit %s)", self.process.exitcode)
            self.process.close()
            self.process = None
        process = self.context.Process(target=_run, name="redis-outbox", daemon=True, args=(
            self.ledger.settings, self.ledger.origin, self.stop, self.statuses, self.pause_file,
        ))
        try:
            process.start()
        except OSError as exc:
            LOG.warning("Redis delivery child could not start: %s", type(exc).__name__)
            return
        self.process = process

    def publish_status(self, status):
        try:
            self.statuses.put_nowait(status)
        except Full:
            pass

    def __exit__(self, *_):
        self.stop.set()
        if self.process is not None:
            self.process.join(timeout=8)
            if self.process.is_alive():
                # The durable lease permits a successor to reclaim in-flight delivery.
                self.process.kill()
                self.process.join(timeout=2)
            if not self.process.is_alive():
                self.process.close()
        self.statuses.cancel_join_thread()
        self.statuses.close()
