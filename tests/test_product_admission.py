"""Product admission is a pure function of the catalogue row and the exchange rule table."""
from copy import deepcopy
from datetime import datetime
import unittest

from modules.strategy_hermes.simulator import CHINA
from modules.strategy_hermes.stage2 import product_admission as admission
from modules.strategy_hermes.stage2.penetration import product_entry_reason

AT = datetime(2026, 12, 11, 9, 35, tzinfo=CHINA)


def product(**overrides):
    base = dict(name="银行ETF", index_code="399986.SZ", index_name="中证银行", list_status="L",
                source_classification="纯境内", catalog_available_at="2026-12-10T10:05:00+08:00", catalog_batch="b1")
    base.update(overrides)
    return base


class Admission(unittest.TestCase):
    def test_domestic_listed_sector_etf_is_admitted_with_exchange_rules(self):
        item = product()
        self.assertTrue(admission.apply_admission("512800.SH", item))
        rule = item["rule"]
        self.assertEqual((rule["scope"], rule["settlement_cycle"], rule["price_limit_ratio"], item["trade_unit"]),
                         ("domestic_passive_sector", "T+1", "0.1", 100))
        self.assertEqual((rule["verified_at"], rule["available_at"]), (item["catalog_available_at"],) * 2)
        self.assertEqual(rule["effective_at"], admission.RULES_EFFECTIVE_AT)
        self.assertEqual(rule["basis"], dict(catalog_batch="b1", etf_type="纯境内", price_limit_basis="DEFAULT"))
        self.assertIsNone(product_entry_reason(item, AT))          # the shared entry rule accepts it unchanged
        twice = deepcopy(item)
        admission.apply_admission("512800.SH", twice)
        self.assertEqual(twice, item)                               # deterministic

    def test_twenty_percent_families_by_name_or_star_market_prefix(self):
        for code, name, index_name, basis in (("588000.SH", "科创50ETF", "上证科创板50成份", "CODE_PREFIX_588"),
                                              ("159915.SZ", "创业板ETF", "创业板指", "NAME_MATCH:创业"),
                                              ("159781.SZ", "双创50ETF", "中证科创创业50", "NAME_MATCH:双创"),
                                              ("159967.SZ", "创成长ETF", "创业板动量成长", "NAME_MATCH:创成长")):
            item = product(name=name, index_name=index_name)
            admission.apply_admission(code, item)
            self.assertEqual((item["rule"]["price_limit_ratio"], item["rule"]["basis"]["price_limit_basis"]), ("0.2", basis), code)
        item = product(name="深创100ETF", index_name="深证创新100")   # 创新 is not 创业
        admission.apply_admission("159716.SZ", item)
        self.assertEqual(item["rule"]["price_limit_ratio"], "0.1")

    def test_rejections_keep_the_reason_and_no_trade_unit(self):
        cases = {
            "CATALOG_TYPE_UNKNOWN": product(source_classification=None),
            "CATALOG_TYPE_QDII": product(source_classification="QDII", name="纳指ETF"),
            "PRODUCT_DELISTED": product(list_status="D"),
            "PRODUCT_NOT_LISTED": product(list_status="P"),
            "PRODUCT_IDENTITY_INVALID": product(index_code=""),
            "NAME_EXCLUDED:增强": product(name="中证A500增强策略ETF", index_name="中证A500"),
            "NAME_EXCLUDED:黄金": product(name="黄金ETF", index_name="黄金现货"),
            "NAME_EXCLUDED:债": product(name="国债ETF", index_name="上证5年期国债"),
            "NAME_EXCLUDED:港股": product(name="港股通科技ETF", index_name="中证港股通科技"),
            "NAME_EXCLUDED:沪港深": product(name="中证沪港深互联网ETF", index_name="中证沪港深互联网"),
            "NAME_EXCLUDED:北证": product(name="北证50成份ETF", index_name="北证50"),
        }
        for reason, item in cases.items():
            self.assertFalse(admission.apply_admission("159001.SZ", item), reason)
            self.assertEqual(item["rule"]["reason"], reason)
            self.assertFalse(item["rule"]["verified"])
            self.assertNotIn("trade_unit", item)
            self.assertIsNotNone(product_entry_reason(item, AT))

    def test_sector_names_that_resemble_commodities_stay_admitted(self):
        for name, index_name in (("有色金属ETF", "中证有色金属"), ("煤炭ETF", "中证煤炭"), ("证券ETF", "中证全指证券公司")):
            item = product(name=name, index_name=index_name)
            self.assertTrue(admission.apply_admission("512400.SH", item), name)

    def test_mapping_wide_admission_skips_uncatalogued_entries_and_counts(self):
        mapping = dict(products={
            "512800.SH": product(),
            "513100.SH": product(source_classification="QDII"),
            "fixture": dict(name="手工", index_code="x", rule=dict(verified=True)),
        })
        self.assertEqual(admission.admit_products(mapping), (2, 1))
        self.assertEqual(mapping["products"]["fixture"], dict(name="手工", index_code="x", rule=dict(verified=True)))

    def test_republish_only_when_the_outcome_changed(self):
        mapping = dict(schema_version="stock-v4-etf-mapping-v1", version="maintained-" + "0" * 32,
                       products={"512800.SH": product()}, sectors={}, weights={})
        admission.admit_products(mapping)
        same, summary = admission.republish_admission(mapping)
        self.assertIs(same, mapping)
        self.assertEqual(summary["status"], "CURRENT")
        mapping["products"]["512800.SH"]["rule"] = dict(verified=False, reason="PRODUCT_REFERENCE_REQUIRES_VERIFICATION")
        updated, summary = admission.republish_admission(mapping)
        self.assertNotEqual(updated["version"], mapping["version"])
        self.assertEqual(updated["parent_mapping_version"], mapping["version"])
        self.assertTrue(updated["products"]["512800.SH"]["rule"]["verified"])
        self.assertEqual((summary["admitted_products"], summary["unverified_products"]), (1, 0))
        self.assertIn(admission.RULES_VERSION, summary["message"])


if __name__ == "__main__":
    unittest.main()