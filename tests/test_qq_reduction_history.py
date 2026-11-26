import json
import unittest
from unittest.mock import Mock

from modules.strategy_hermes.qq_ledger import _position_history


class QQPositionHistoryTest(unittest.TestCase):
    def test_previous_cycle_partial_fills_and_later_exit(self):
        code = "510000.SH"
        def fill(hour, action, quantity):
            return dict(etf=code, at=f"2025-01-02T{hour}:00:00+08:00", action=action,
                        quantity=quantity, order_id=f"example:{action}")

        first = fill("08", "REDUCE", 60)
        buy = fill("09", "BUY", 800)
        sale = fill("10", "REDUCE", 200)
        split = dict(etf=code, at="2025-01-02T11:00:00+08:00", step="SPLIT", position_shares_after=1200)
        second = fill("12", "REDUCE", 100)
        exit_fill = fill("15", "EXIT", 1100)
        rows = [first, buy, sale, split, second, exit_fill]
        conn = Mock()
        conn.execute.return_value.fetchall.return_value = [(json.dumps(row), None) for row in rows]
        order = dict(order={"remaining": 0}, fills=[exit_fill.copy()])
        position, = _position_history(conn, "example", "2025-01-02T14:00:00+08:00",
                                      f"{code} 示例｜已部分减仓｜", [order])
        self.assertEqual([f["position_shares_after_fill"] for f in position["reduction_fills"]], [600, 1100])
        self.assertEqual(position["position_shares_at_report"], 1100)
        self.assertEqual(order["fills"][0]["position_shares_after_fill"], 0)
