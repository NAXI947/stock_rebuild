"""One owned thread per periodic workload; a slow iteration never queues another."""
from contextlib import contextmanager
import logging
from threading import Event, Lock, Thread


@contextmanager
def periodic(name, operation, *, interval, drain_seconds):
    stop = Event()
    guard = Lock()
    latest = {}

    def run():
        nonlocal latest
        while not stop.is_set():
            try:
                result = operation(stop)
            except Exception as error:
                logging.getLogger(__name__).exception("%s iteration failed", name)
                result = {"background_error": type(error).__name__}
            with guard:
                latest = result or {}
            stop.wait(interval)

    def snapshot():
        with guard:
            return latest.copy()

    thread = Thread(name=name, target=run, daemon=False)
    thread.start()
    try:
        yield snapshot
    finally:
        stop.set()
        thread.join(timeout=drain_seconds)
        if thread.is_alive():
            raise RuntimeError(f"{name} exceeded its shutdown deadline")
