"""Independent rate and price-band checks for the six isolated acceptance inputs."""
from decimal import Decimal as D
from unittest import TestCase

from modules.strategy_hermes import account_v22 as engine, ratchet_v22 as exits
from modules.strategy_hermes.simulator import Calendar
from modules.strategy_hermes.stage2.v22_replay import apply
from test_engine_v22 import DAYS, published, quote
from test_v22_freeze_rules import REVISION


# stop, breakeven activation, take-profit, trailing distance, low and high at reference 10.
CASES = {
    ("BEAR_DEFENSE", ".10"): (".0232", ".018", ".022", ".012", "9.9275", "10.1015"),
    ("BEAR_DEFENSE", ".20"): (".03248", ".0203", ".02842", ".015428", "9.8985", "10.1421"),
    ("RANGE_ROTATION", ".10"): (".0315", ".020", ".028", ".01575", "9.9125", "10.1225"),
    ("RANGE_ROTATION", ".20"): (".0441", ".02695", ".0392", ".02205", "9.8775", "10.1715"),
    ("BULL_OFFENSE", ".10"): (".0375", ".025", ".0375", ".020625", "9.90625", "10.13125"),
    ("BULL_OFFENSE", ".20"): (".0525", ".034125", ".0525", ".028875", "9.86875", "10.18375"),
}


class FallbackAcceptance(TestCase):
    def test_exit_rates_and_both_inclusive_entry_boundaries(self):
        calendar = Calendar(DAYS)
        for (regime, limit), values in CASES.items():
            lines = exits.levels(regime, None, limit, revision=REVISION)
            expected = list(map(D, values))
            self.assertEqual([D(lines[k]) for k in ("stop","arm","target","drawdown")], expected[:4])
            low, high = expected[-2:]
            for price, accepted in [(low,True),(high,True),(low-D(".000001"),False),(high+D(".000001"),False)]:
                with self.subTest(regime=regime, limit=limit, price=price):
                    state = engine.account("50000",strategy_revision=REVISION)
                    report = published()
                    report.update(regime=regime)
                    report["choices"][0].update(atr=None,limit_ratio=limit)
                    apply(state,report,calendar)
                    apply(state,quote(price=str(price)),calendar)
                    order = state["orders"][0]
                    if accepted:
                        self.assertEqual(order["state"],"FILLED")
                        self.assertIsNone(state["positions"][order["etf"]]["atr"])
                    else:
                        self.assertEqual(order["close_reason"],"SKIP_PRICE_DEVIATION")
