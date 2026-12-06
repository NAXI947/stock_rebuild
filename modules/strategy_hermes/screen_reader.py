"""Run workspace screens against saved data with one CPU process and no waiting queue."""
from collections import OrderedDict
from concurrent.futures import ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from multiprocessing import get_context
import os
from pathlib import Path
import signal
from threading import BoundedSemaphore

from .manual_api import APIError

SCREEN_DEADLINE_SECONDS = 90
_SCREEN_CACHE = OrderedDict()
_SCREEN_CACHE_MAX = 16


def _file_watermark(path):
    if path is None:
        return None
    try:
        stat = Path(path).stat()
        return (stat.st_mtime_ns, stat.st_size)
    except OSError:
        return None


def _screen_watermark(ledger, eod_file, history_file):
    with ledger._connect() as conn, conn.transaction():
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        conn.execute("SET LOCAL statement_timeout='5000ms'")
        lr = conn.execute("SELECT count(*),max(published_at),max(trade_date) FROM left_right_assessments WHERE ns=%s",
                          (ledger.ns,)).fetchone()
        batches = conn.execute("SELECT count(*),max(collected_at) FROM supplier_batches WHERE api='daily'").fetchone()
        market = conn.execute("""SELECT count(*),max(collected_at) FROM supplier_market_batches
            WHERE provider='tushare' AND endpoint IN ('adj_factor','stock_basic')""").fetchone()
        snaps = conn.execute("""SELECT count(*),max(observed_at) FROM snapshot_state
            WHERE ns=%s AND (dataset='left_right_eod' OR dataset ~ '^left_right_eod:[0-9]{4}-[0-9]{2}-[0-9]{2}$')""",
            (ledger.ns,)).fetchone()
    return (lr, batches, market, snaps, _file_watermark(eod_file), _file_watermark(history_file))


def read_saved_screen(settings, origin, query, eod_file, history_file):
    from . import left_right_info as info, left_right_views as views
    from .stage2.postgres import PostgresLedger

    # Each child opens its own database connections through the ordinary reader.
    # The deployed Linux child exits even if it is blocked inside libpq. Only
    # a saved-data read is interrupted, and the next request can start a new pool.
    signal.setitimer(signal.ITIMER_REAL, SCREEN_DEADLINE_SECONDS)
    try:
        ledger = PostgresLedger(settings, origin)
        _, day, query_text, page, page_size, mode, parameters = info._query(query)
        if mode == "ALL":
            return info.read_info(ledger, query, eod_file, history_file)
        seeds = info.load_history(ledger, eod_file, history_file, include_database=False)
        available = sorted(set(info._available_dates(ledger)) |
                           {row["trade_date"] for row in seeds["archives"]}, reverse=True)[:info.MAX_DAYS]
        resolved_day = day or (available[0] if available else None)
        watermark = _screen_watermark(ledger, eod_file, history_file)
        key = (settings.dsn, ledger.ns, origin, resolved_day, mode,
               parameters["min_left"], parameters["min_right_gain"], parameters["max_ma20_distance"],
               str(eod_file) if eod_file else None, str(history_file) if history_file else None)
        cached = _SCREEN_CACHE.get(key)
        if cached is not None and cached[0] == watermark:
            _SCREEN_CACHE.move_to_end(key)
            base = cached[1]
        else:
            base = views.compute_structure(ledger, day=resolved_day, available=available, mode=mode,
                                           parameters=parameters, seeds=seeds,
                                           eod_file=eod_file, history_file=history_file)
            _SCREEN_CACHE[key] = (watermark, base)
            _SCREEN_CACHE.move_to_end(key)
            while len(_SCREEN_CACHE) > _SCREEN_CACHE_MAX:
                _SCREEN_CACHE.popitem(last=False)
        return views.finalize_structure(base, query=query_text, page=page, page_size=page_size)
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)


def initialize_reader():
    os.nice(5)
    signal.signal(signal.SIGALRM, signal.SIG_DFL)


class ScreenReader:
    def __init__(self):
        self.slot = BoundedSemaphore(1)
        self.pool = None

    def read(self, ledger, query, eod_file, history_file):
        if not self.slot.acquire(blocking=False):
            raise APIError(503, "SCREEN_BUSY")
        try:
            if self.pool is None:
                self.pool = ProcessPoolExecutor(max_workers=1, mp_context=get_context("spawn"),
                                                initializer=initialize_reader)
            return self.pool.submit(read_saved_screen, ledger.settings, ledger.origin,
                                    query, eod_file, history_file).result()
        except BrokenProcessPool as exc:
            self.close()
            raise APIError(503, "SCREEN_UNAVAILABLE") from exc
        finally:
            self.slot.release()

    def close(self):
        if self.pool is not None:
            self.pool.shutdown(wait=True, cancel_futures=True)
            self.pool = None
