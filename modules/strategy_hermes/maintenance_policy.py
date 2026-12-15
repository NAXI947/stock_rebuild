"""Shared maintenance clocks; source-specific cadence stays in the collectors."""
from datetime import time

from .simulator import CHINA

ACTIVE_MODES = {'eod_history': '05:00', 'market': '10:00', 'retry': '14:15'}
# ETF daily history only, submitted by the worker at 05:00 on the next trading day for the previous
# completed session; no references or mapping work. Tushare publishes same-day bars hours after the
# close at a variable time, so nothing Tushare-dependent runs on the session's own day.
# 'operator_history' is the same history-only work, queued by an operator from the workspace
# collection page: it has no clock window and names its own TickFlow attempt.
OPERATOR_MODES = {'operator_history': '手动补采'}
HISTORY_ONLY_MODES = {'eod_history', *OPERATOR_MODES}
# Product verification modes ('verify', 'materials') were removed with the per-product
# document review; admission now follows the catalogue and exchange rule table.
LEGACY_MODES = {'close': '18:00', 'review': '21:00', 'preopen': '08:45', 'verify': '已停用', 'materials': '已停用'}
MODES = {**LEGACY_MODES, **ACTIVE_MODES, **OPERATOR_MODES, 'weight_repair':'指定失败项补采'}
WINDOWS = {'eod_history': (time(5), time(5, 45)),
           'market': (time(10), time(10, 15)),
           'retry': (time(14, 15), time(14, 27))}


def allowed_window(mode, now):
    window = WINDOWS.get(mode)
    return window is not None and window[0] <= now.astimezone(CHINA).time() < window[1]


def maintenance_attempt(now):
    return next((mode for mode in ACTIVE_MODES if allowed_window(mode, now)), None)


def completed_session(calendar, now):
    clock = now.astimezone(CHINA)
    closed = [day for day in calendar if day < clock.date().isoformat()
              or (day == clock.date().isoformat() and clock.time() >= time(15, 35))]
    return max(closed) if closed else None
