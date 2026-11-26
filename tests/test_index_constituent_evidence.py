from datetime import date
from io import BytesIO
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch
from xml.etree import ElementTree as ET
from zipfile import ZipFile

from modules.strategy_hermes.stage2.build_sources import CSI, csi_evidence
from modules.strategy_hermes.stage2.cni_weights import apply_reference, historical_evidence, matches_historical_weights
from modules.strategy_hermes.stage2.mapping_maintenance import weight_basis


def parse_csi(securities):
    header = ["日期Date", "指数代码", "", "", "成份券代码", "", "", "交易所Exchange", ""]
    rows = [header] + [
        ["20261125", "931238", "", "", code, "", "", exchange, ""] for code, exchange in securities
    ]
    sheet = SimpleNamespace(nrows=len(rows), ncols=9, row_values=rows.__getitem__)
    with patch("modules.strategy_hermes.stage2.build_sources.xlrd.open_workbook") as open_book:
        open_book.return_value.sheet_by_index.return_value = sheet
        return csi_evidence(b"mixed-market-fixture", "931238", CSI + "931238cons.xls")


class IndexConstituentEvidence(TestCase):
    def test_mainland_and_hong_kong_members_keep_distinct_exchange_identities(self):
        evidence = parse_csi([("600547", "上海证券交易所"), ("000017", "深圳证券交易所"),
                              ("0358.HK", "香港证券交易所"), ("02899.HK", "香港证券交易所")])
        self.assertEqual(evidence["codes"], ["000017.SZ", "00358.HK", "02899.HK", "600547.SH"])
        self.assertEqual(evidence["as_of"], "2026-11-25")

    def test_hong_kong_exchange_and_code_must_agree_and_normalized_codes_are_unique(self):
        for rows in ([("0358.HK", "上海证券交易所")], [("600547", "香港证券交易所")],
                     [("0358.HK", "香港证券交易所"), ("00358.HK", "香港证券交易所")]):
            with self.subTest(rows=rows), self.assertRaises(ValueError):
                parse_csi(rows)

    def workbook(self, code, day="2026-10-30"):
        sheet = ET.Element("worksheet")
        data = ET.SubElement(sheet, "sheetData")
        for i in range(101):
            row = ET.SubElement(data, "row")
            values = ("日期", "样本代码", "权重（%）") if i == 0 else (day, f"{i:06d}", "1.00")
            for column, value in zip("ABF", values):
                cell = ET.SubElement(row, "c", r=f"{column}{i+1}", t="inlineStr")
                ET.SubElement(ET.SubElement(cell, "is"), "t").text = value
        file = BytesIO()
        with ZipFile(file, "w") as archive:
            archive.writestr("xl/workbook.xml", f'<workbook><sheets><sheet name="{code}_cons"/></sheets></workbook>')
            archive.writestr("xl/worksheets/sheet1.xml", ET.tostring(sheet))
        return file.getvalue()

    def test_shenzhen_100_and_value_require_same_index_date_members_and_weights(self):
        day = date(2026, 10, 30)
        for code in ("399330", "399348"):
            index = code + ".SZ"
            rows = [dict(index_code=index, con_code=f"{i:06d}.SZ", trade_date="20261030", weight="1")
                    for i in range(1, 101)]
            raw = self.workbook(code)
            with self.assertRaises(ValueError):
                historical_evidence(raw, "399348.SZ" if code == "399330" else "399330.SZ", day.isoformat())
            with self.assertRaises(ValueError):
                historical_evidence(raw, index, "2026-11-25")
            evidence = historical_evidence(raw, index, day.isoformat())
            for count in (99, 100):
                with self.subTest(index=index, count=count):
                    basis = weight_basis(rows[:count], index, day, day, {})
                    apply_reference(basis, index)
                    self.assertFalse(basis["complete"])
                    self.assertEqual(matches_historical_weights(basis, index, evidence), count == 100)
                    self.assertEqual(basis["as_of_date"], "2026-10-30")
                    self.assertEqual(basis["source"], "tushare:index_weight")
                    self.assertEqual(basis["index_identity"]["source_ref"],
                                     f"https://www.cnindex.com.cn/docs/gz_{code}.pdf")
            evidence["weights_pct"]["000001.SZ"] = "0.99"
            self.assertFalse(matches_historical_weights(basis, index, evidence))
