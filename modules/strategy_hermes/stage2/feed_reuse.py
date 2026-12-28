"""Share the worker's in-flight market reads with lower-priority consumers.

The ETF monitor never waits for a research request. Retain only the latest batch
per feed, with the original receive time; subscriptions do not create threads.
"""
from contextlib import contextmanager
from datetime import datetime
import os
from threading import Condition
from time import monotonic
from ..simulator import CHINA

_guard = Condition()
_active = {}
_latest = {}
_control = None


@contextmanager
def bind(control):
    global _control
    previous, _control = _control, control
    try:
        yield
    finally:
        _control = previous


def enabled():
    control = _control
    if control is not None:
        return control.last_known_applied["stock_dual"]["lane_state"] == "ACTIVE"
    return os.environ.get("STK_DUAL_MODE","off").strip().lower() in ("observe","paper","drain")


def observe(config, name, fetch):
    if not enabled():
        return fetch()
    key = (str(config), name)
    with _guard:
        _active[key] = _active.get(key, 0)+1
    try:
        body = fetch()
        with _guard:
            _latest[key] = (datetime.now(CHINA), body)
        return body
    finally:
        with _guard:
            _active[key] -= 1
            _guard.notify_all()


def in_flight(config, name):
    with _guard:
        return bool(_active.get((str(config),name)))


def recent(config, name, now, wait=0.4):
    key = (str(config), name)
    with _guard:
        until = monotonic()+wait
        while _active.get(key) and monotonic() < until:
            _guard.wait(max(0, until-monotonic()))
        received, raw = _latest.get(key, (None, None))
        if received and -1 <= (now-received).total_seconds() < 5 and received.date() == now.date():
            return received, raw
        return None, None
