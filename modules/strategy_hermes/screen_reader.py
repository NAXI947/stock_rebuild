"""Run workspace screens against saved data with one CPU process and no waiting queue."""
from concurrent.futures import ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from multiprocessing import get_context
import os
import signal
from threading import BoundedSemaphore

from .manual_api import APIError

SCREEN_DEADLINE_SECONDS = 90


def read_saved_screen(settings, origin, query, eod_file, history_file):
    from .left_right_info import read_info
    from .stage2.postgres import PostgresLedger

    # Each child opens its own database connections through the ordinary reader.
    # The deployed Linux child exits even if it is blocked inside libpq. Only
    # a saved-data read is interrupted, and the next request can start a new pool.
    signal.setitimer(signal.ITIMER_REAL, SCREEN_DEADLINE_SECONDS)
    try:
        return read_info(PostgresLedger(settings, origin), query, eod_file, history_file)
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
