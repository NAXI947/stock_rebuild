import unittest
from modules.strategy_hermes import rule_configuration as rc, strategy_policy as sp
from modules.strategy_hermes.restriction_impacts import CATALOG as ETF
from modules.stock_penetration.rule_tracking import CATALOG as STOCK
from modules.stock_penetration import frozen_parameters


class RuleConfigurationTests(unittest.TestCase):
    def test_every_tracking_rule_has_exactly_one_configuration_owner(self):
        from modules.strategy_hermes.entry_guard import default_entry_guard
        raw_v3 = sp.normalize_policy(None, sp.VALIDATOR, None)
        raw_v3["entry_guard"] = default_entry_guard()
        policy = sp.normalize_policy(raw_v3, sp.V3, None)
        for scope, tracking in (("etf", ETF), ("stock", STOCK)):
            rows = rc.catalog(scope)["rules"]
            self.assertEqual(len(rows), len({r["rule_id"] for r in rows}))
            self.assertEqual({r["rule_id"] for r in tracking}, {r["rule_id"] for r in rows if r["tracked"]})
            for row in rows:
                config = row["config"]
                if config["editor"] == "policy" and config["group"]:
                    value = policy
                    for key in config["group"].split("."):
                        value = value[key]
                    for key in config["fields"]:
                        self.assertIn(key, value)
                if config["editor"] == "fixed":
                    self.assertTrue(config["note"])
                    for key in config["fields"]:
                        self.assertIn(key, frozen_parameters())

    def test_invalid_scope_and_workbook_identity(self):
        with self.assertRaises(ValueError):
            rc.catalog("invalid")
        rows = rc.workbook_rows()
        self.assertEqual(len(rows), sum(len(rc.catalog(s)["rules"]) for s in ("etf", "stock")))
        for r in rows:
            scope = {"ETF": "etf", "个股": "stock"}[r[0]]
            self.assertEqual(r[-1], "#rules/"+scope+"/"+r[1])
        changed = rc.catalog("stock")
        changed["rules"][6]["config"]["fields"].append("bad")
        self.assertNotIn("bad", rc.catalog("stock")["rules"][6]["config"]["fields"])
