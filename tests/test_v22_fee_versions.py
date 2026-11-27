from copy import deepcopy
from datetime import date
from decimal import Decimal as D
from unittest import TestCase

from modules.strategy_hermes import account_v22 as engine
from modules.strategy_hermes.simulator import Calendar, affordable, buy, new_book, sell
from modules.strategy_hermes.stage2.v22_replay import apply
from modules.strategy_hermes.v22_views import project_totals
from test_engine_v22 import DAYS, published, quote


COSTS = dict(fee_rate="0.0001",minimum_fee="5.00",slippage_bps="1")


class FeeVersionTests(TestCase):
    def test_order_freezes_fees_and_old_order_keeps_reserved_gross_amount(self):
        state = engine.account("50000")
        calendar = Calendar(DAYS)
        apply(state,published(),calendar)
        old_order = state["orders"][0]
        old_budget = old_order["budget"]
        gross = engine.execution_rules(state)
        old_order.update(engine.fee_binding(gross))
        state["legacy_fee_rules"] = gross.snapshot()
        state["execution_rules"] = engine.account("50000",costs=COSTS)["execution_rules"]
        apply(state,quote(),calendar)
        fill = state["fills"][0]
        self.assertEqual((fill["quantity"],D(fill["price"]),D(fill["fee"]),fill["fee_version"]),
                         (1000,D("10"),D("0"),"GROSS"))
        self.assertEqual(old_order["budget"],old_budget)
        apply(state,quote(day=1,price="9.5"),calendar)
        self.assertEqual((state["closed_cycles"][0]["fee_basis"],D(state["fills"][-1]["fee"])),("GROSS",D("0")))
        self.assertEqual(project_totals(state)["GROSS"]["closed"],1)
        self.assertEqual(project_totals(state)["NET"]["closed"],0)
        apply(state,published(n=2,day=1,hour="10:35:00"),calendar)
        apply(state,quote(2,day=1,hour="10:35:05"),calendar)
        fresh = state["fills"][-1]
        self.assertEqual((fresh["quantity"],D(fresh["price"]),D(fresh["fee"]),fresh["fee_basis"]),
                         (900,D("10.001"),D("5"),"NET"))
        self.assertNotEqual(fresh["fee_version"],fill["fee_version"])
        applied_cash = D("50000") + sum((D(f["amount"]) if f["action"]!="BUY" else -D(f["amount"]))-D(f["fee"])
                                        for f in state["fills"])
        self.assertEqual(applied_cash,D(state["cash"]))

    def test_per_order_minimum_fifo_and_partial_fill_ledger(self):
        rules = engine._build_rules(COSTS)
        day, next_day = date(2026,11,26), date(2026,11,27)
        book = new_book(rules)
        book["cash"] = "50000"
        self.assertEqual(affordable(D("10000"),rules,D(".710"),100),14000)
        bought = buy(book,rules,14000,D(".710"),day,next_day)
        self.assertEqual((D(bought["price"]),D(bought["amount"]),D(bought["fee"])),
                         (D(".710071"),D("9940.99"),D("5")))
        unsplit = deepcopy(book)
        full = sell(unsplit,rules,14000,D(".711"),next_day)
        partial = sell(book,rules,6000,D(".711"),next_day)
        balance = sell(book,rules,8000,D(".711"),next_day,previous_amount=D(partial["amount"]),
                       previous_fee=D(partial["fee"]))
        self.assertEqual((D(full["fee"]),D(partial["fee"]),D(balance["fee"])),(D(5),D(5),D(0)))
        self.assertEqual(D(book["realized"]),D("2.01"))
        self.assertEqual(D(book["cash"]),D("50002.01"))
        self.assertEqual(D(partial["basis"])+D(balance["basis"]),D("9945.99"))
        self.assertEqual(D(full["price"]),D(".7109289"))
        self.assertEqual(unsplit["cash"],book["cash"])
