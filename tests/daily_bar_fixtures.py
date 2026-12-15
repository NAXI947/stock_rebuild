"""Stored TickFlow product batches for tests that label candidates from daily bars."""
from datetime import datetime

from modules.strategy_hermes.simulator import CHINA
from modules.strategy_hermes.stage2.etf_statistics import DAILY, PROVIDER
from modules.strategy_hermes.stage2.market_bootstrap import save


class ProductBars:
    """Each save carries a product's whole window, as a provider batch does."""

    def __init__(self, store, marker):
        self.store, self.marker, self.rows = store, marker, {}

    def add(self, day, bars):
        """``bars``: one ``dict(ts_code, open, high, low, close)`` for each product traded that day."""
        for bar in bars:
            code = bar["ts_code"]
            window = self.rows.setdefault(code, {})
            window[day] = dict(code=code, trade_date=day, pre_close_cny="1", amount_cny="1000",
                               **{key + "_cny": str(bar[key]) for key in ("open", "high", "low", "close")})
            scope = dict(ts_code=code, start_date=min(window).replace("-", ""), end_date=max(window).replace("-", ""),
                         history_version="fixture", fixture=self.marker)
            save(self.store, PROVIDER, DAILY, scope, dict(rows=[window[item] for item in sorted(window)]),
                 len(window), None, datetime.now(CHINA))

    def clean(self):
        with self.store._connect() as conn:
            conn.execute("DELETE FROM supplier_market_batches WHERE provider=%s AND endpoint=%s AND scope->>'fixture'=%s",
                         (PROVIDER, DAILY, self.marker))