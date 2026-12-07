"""compact-tables-v1 keeps every decision reference and value while removing repeated keys."""
from unittest import TestCase

from modules.strategy_hermes.ledger import encode
from modules.strategy_hermes.stage2.native_rounds import ANALYSIS_FORMAT, _compact_transport


def sector(sid, *, stocks=True, watch=True):
    return dict(
        sector_id=sid, sector_name=sid, trade_date="2026-12-07", data_as_of="2026-12-07T09:37:00+08:00",
        numeric_contract="scoped-facts-v2", etf_selection_contract="explicit-etfs-v1",
        prior_active=False, held=False, previous=[], current=[{"ref": f"{sid}:cur", "observed_at": "09:37"}],
        facts=dict(board_return_ratio="0.012", quality=[], breadth={"up": 3, "batch": None}),
        fact_catalog={"sector_return": {"scope": "SECTOR", "text": "t"}},
        stock_evidence=[dict(ref="s1", code="600001.SH", name="甲", observed_at="09:36:00",
                             return_ratio="0.02", amount_cny="1E+8")] if stocks else [],
        etf_options=dict(
            method="etf-direction-first-v3", mapping_version="m1", reason=None,
            products=[dict(etf="159001.SZ", name="产品一", index="000001.SH", execution_eligibility="READY",
                           quote=dict(price_cny="1.2", source=None))],
            observation_products=[dict(etf="159002.SZ", name="观察一", exposure_basis="KNOWN_LOWER_BOUND",
                                       representativeness=dict(representativeness_status="LOW_EXPOSURE_OBSERVATION",
                                                               exposure_tier="CORE_REPRESENTATIVE",
                                                               known_exposure="0.21", upper_bound_status="UNPROVEN",
                                                               max_possible_exposure=None))] if watch else []))


class CompactTransport(TestCase):
    def view(self):
        return dict(trade_date="2026-12-07", numeric_contract="scoped-facts-v2",
                    etf_selection_contract="explicit-etfs-v1", research_sector_ids=["a"],
                    sectors=[sector("a"), sector("b", stocks=False, watch=False)])

    def test_references_and_values_survive(self):
        view = self.view()
        compact = _compact_transport(view)
        self.assertEqual(compact["analysis_format"], ANALYSIS_FORMAT)
        self.assertEqual(compact["etf_selection_contract"], "explicit-etfs-v1")
        self.assertEqual(compact["shared"], {"data_as_of": "2026-12-07T09:37:00+08:00",
                                              "etf_options": {"method": "etf-direction-first-v3", "mapping_version": "m1"}})
        a, b = compact["sectors"]
        for key in ("trade_date", "numeric_contract", "etf_selection_contract", "data_as_of"):
            self.assertNotIn(key, a)
        self.assertEqual(a["current"], view["sectors"][0]["current"])
        self.assertEqual(a["fact_catalog"], view["sectors"][0]["fact_catalog"])
        table = a["stock_evidence"]
        rows = [dict(zip(table["columns"], values)) for values in table["rows"]]
        self.assertEqual(rows, view["sectors"][0]["stock_evidence"])
        product, = a["etf_options"]["products"]
        self.assertEqual(product, dict(etf="159001.SZ", name="产品一", index="000001.SH",
                                       execution_eligibility="READY", quote=dict(price_cny="1.2")))
        watch = a["etf_options"]["observation_products"]
        self.assertEqual(watch["columns"], ["etf", "representativeness_status", "exposure_tier", "known_exposure"])
        self.assertEqual(watch["rows"], [["159002.SZ", "LOW_EXPOSURE_OBSERVATION", "CORE_REPRESENTATIVE", "0.21"]])
        self.assertEqual(compact["etf_reference"], {"159002.SZ": {"name": "观察一"}})
        self.assertEqual((b["previous"], b["held"], b["prior_active"]), ([], False, False))
        self.assertNotIn("stock_evidence", b)
        self.assertNotIn("observation_products", b["etf_options"])
        self.assertNotIn("batch", a["facts"]["breadth"])
        self.assertLess(len(encode(compact).encode()), len(encode(view).encode()))

    def test_held_watch_flag_and_differing_constants_stay_in_sector(self):
        view = self.view()
        view["sectors"][1]["data_as_of"] = "2026-12-07T09:36:00+08:00"
        view["sectors"][0]["etf_options"]["observation_products"][0]["held"] = True
        compact = _compact_transport(view)
        self.assertNotIn("data_as_of", compact["shared"])
        self.assertEqual(compact["sectors"][1]["data_as_of"], "2026-12-07T09:36:00+08:00")
        watch = compact["sectors"][0]["etf_options"]["observation_products"]
        self.assertEqual(dict(zip(watch["columns"], watch["rows"][0]))["held"], True)
