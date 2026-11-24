"""A retired automatic snapshot remains readable and cannot execute trades."""
from copy import deepcopy
from importlib.util import find_spec
import json
from pathlib import Path
from unittest import TestCase

from modules.strategy_hermes.signal_cycle import view
from modules.strategy_hermes.simulator import Rules, moment


class HistoricalCycle(TestCase):
    def test_display_preserves_frozen_book_and_orders(self):
        saved = json.loads(Path(__file__).with_name("fixtures").joinpath("retired_cycle_snapshots.json").read_text())[1]
        before = deepcopy(saved)
        displayed = view(saved, None, moment(saved["book"]["fills"][-1]["filled_at"]))
        self.assertEqual(displayed["book"], before["book"])
        self.assertEqual(displayed["orders"], before["orders"])
        self.assertEqual(saved, before)
        with self.assertRaises((TypeError, ValueError)):
            Rules(**saved["rule"])
        self.assertIsNone(find_spec("tools.migrate_cycles_to_exit_v2_1"))
