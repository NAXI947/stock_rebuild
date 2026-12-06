# -*- coding: utf-8 -*-
"""Order-chain log: one human-readable line per event, one file per day.

    2026-12-07 09:35:02.114 PC  PUBLISH_ORDER  cid=lf-... sid=H... side=BUY sym=512480.SH qty=11700 px=1.085 shm_seq=3

Every order line carries cid (client_order_id); grep one cid across the PC and server logs to
follow an order end to end. Files: <dir>/order_chain_YYYYMMDD.log, older than keep_days are removed.
"""
import os
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

SH = timezone(timedelta(hours=8))


def _fmt(value):
    text = str(value)
    return '"%s"' % text.replace('"', "'") if (" " in text or not text) else text


class ChainLog:
    def __init__(self, directory, side, keep_days=90, now_fn=None):
        self.dir = Path(directory)
        self.side = side
        self.keep_days = int(keep_days)
        self.now_fn = now_fn or (lambda: datetime.now(SH))
        self._lock = threading.Lock()
        self._day = None
        self.last = {}            # throttled keys -> last text (log only on change)

    def path(self, now=None):
        now = now or self.now_fn()
        return self.dir / ("order_chain_%s.log" % now.strftime("%Y%m%d"))

    def _rotate(self, now):
        day = now.strftime("%Y%m%d")
        if day == self._day:
            return
        self._day = day
        cutoff = (now - timedelta(days=self.keep_days)).strftime("%Y%m%d")
        try:
            for name in os.listdir(self.dir):
                if name.startswith("order_chain_") and name.endswith(".log") and name[12:20] < cutoff:
                    os.remove(self.dir / name)
        except OSError:
            pass

    def write(self, kind, now=None, **fields):
        now = now or self.now_fn()
        parts = ["%s.%03d" % (now.strftime("%Y-%m-%d %H:%M:%S"), now.microsecond // 1000), self.side.ljust(3),
                 kind.ljust(16)]
        parts += ["%s=%s" % (k, _fmt(v)) for k, v in fields.items() if v is not None]
        line = " ".join(parts) + "\n"
        try:
            with self._lock:
                self.dir.mkdir(parents=True, exist_ok=True)
                self._rotate(now)
                with open(self.path(now), "a", encoding="utf-8") as fp:
                    fp.write(line)
        except OSError:
            pass      # logging must never stop trading
        return line

    def change(self, key, kind, text, now=None, **fields):
        """Write only when the value for key changes (link state, model online, server blocked reasons...)."""
        if self.last.get(key) == text:
            return None
        self.last[key] = text
        return self.write(kind, now=now, state=text, **fields)
