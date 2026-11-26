"""Verified CNI identities and fixed-size references for existing weight data."""
from datetime import date
from decimal import Decimal, InvalidOperation
from hashlib import sha256
from io import BytesIO
import re
from urllib.parse import urlencode
from xml.etree import ElementTree
from zipfile import BadZipFile, ZipFile

VERSION = "cni-index-reference-v1"
REFERENCES = {
    "399006": (100, "https://www.cnindex.com.cn/docs/gz_399006.pdf"),
    "399330": (100, "https://www.cnindex.com.cn/docs/gz_399330.pdf"),
    "399348": (100, "https://www.cnindex.com.cn/docs/gz_399348.pdf"),
    "399441": (30, "https://www.cnindex.com.cn/docs/gz_399441.pdf"),
}
ALIASES = {f"{code}.{suffix}": code for code in REFERENCES for suffix in ("SZ", "CNI")}
HISTORICAL_WEIGHTS = {"399330", "399348"}


def provider_code(index):
    return ALIASES.get(index)


def identity(index):
    code = provider_code(index)
    if code is None:
        return None
    expected, evidence = REFERENCES[code]
    return dict(provider="CNI", provider_index_code=code, index_code=index,
                data_index_code=f"{code}.SZ", expected_count=expected, source_ref=evidence,
                reference_version=VERSION)


def apply_reference(basis, index):
    """Validate one Tushare date against the reviewed CNI sample count."""
    reference = identity(index)
    if reference is None:
        return
    basis.update(index_identity=reference)
    if reference["provider_index_code"] in HISTORICAL_WEIGHTS:
        basis.pop("cni_evidence", None)
        basis.pop("absolute_weight_proof", None)
    total = sum((Decimal(row["weight"]) for row in basis["rows"]), Decimal(0))
    complete = (reference["provider_index_code"] not in HISTORICAL_WEIGHTS and
                len(basis["rows"]) == reference["expected_count"] and abs(total - 1) <= Decimal(".005"))
    basis.update(complete=complete, completeness_basis="CNI_DOCUMENTED_COUNT" if complete else "CNI_PARTIAL_SET")


def historical_url(index, as_of):
    code = provider_code(index)
    if code not in HISTORICAL_WEIGHTS:
        return None
    month = date.fromisoformat(as_of).strftime("%Y-%m")
    return "https://www.cnindex.com.cn/sample-detail/download-history?" + urlencode(
        {"indexcode": code, "start": month, "end": month})


def historical_evidence(raw, index, as_of):
    """Read CNI's public month-end weight file for the exact index and weight date."""
    code = provider_code(index)
    url = historical_url(index, as_of)
    if not url:
        raise ValueError("unsupported CNI historical index")
    def xml(archive, path):
        if archive.getinfo(path).file_size > 2 * 1024 * 1024:
            raise ValueError("CNI workbook exceeds the worksheet limit")
        return ElementTree.fromstring(archive.read(path))
    try:
        with ZipFile(BytesIO(raw)) as archive:
            workbook = xml(archive, "xl/workbook.xml")
            sheets = workbook.findall("{*}sheets/{*}sheet")
            if len(sheets) != 1 or sheets[0].get("name") != code + "_cons":
                raise ValueError("CNI workbook index mismatch")
            sheet = xml(archive, "xl/worksheets/sheet1.xml")
    except (BadZipFile, KeyError, ElementTree.ParseError) as exc:
        raise ValueError("invalid CNI historical weight workbook") from exc
    weights = {}
    rows = sheet.findall("{*}sheetData/{*}row")
    for i, row in enumerate(rows):
        cells = {re.sub(r"[0-9]+$", "", c.get("r", "")):
                 c.findtext("{*}is/{*}t") or c.findtext("{*}v") for c in row.findall("{*}c")}
        if i == 0:
            if [cells.get(k) for k in ("A", "B", "F")] != ["日期", "样本代码", "权重（%）"]:
                raise ValueError("unexpected CNI historical weight headers")
            continue
        symbol = cells.get("B") or ""
        if cells.get("A") != as_of or not re.fullmatch(r"[0-9]{6}", symbol) or symbol + ".SZ" in weights:
            raise ValueError("invalid CNI historical date or security")
        try:
            weight = Decimal(cells.get("F") or "")
        except InvalidOperation as exc:
            raise ValueError("invalid CNI historical weight") from exc
        if not weight.is_finite() or not 0 <= weight <= 100:
            raise ValueError("invalid CNI historical weight")
        weights[symbol + ".SZ"] = str(weight)
    if len(weights) != REFERENCES[code][0]:
        raise ValueError("incomplete CNI historical weight file")
    return dict(source=url, sha256=sha256(raw).hexdigest(), as_of=as_of, codes=sorted(weights),
                weights_pct=weights)


def matches_historical_weights(basis, index, evidence):
    """CNI publishes percentages to two decimal places; Tushare retains finer precision."""
    if (evidence.get("source") != historical_url(index, basis["as_of_date"])
            or evidence.get("as_of") != basis["as_of_date"]):
        return False
    weights = {r["code"]: Decimal(r["weight"]) for r in basis["rows"]}
    official = evidence.get("weights_pct") or {}
    return (len(weights) == REFERENCES[provider_code(index)][0] and weights.keys() == official.keys()
            and abs(sum(weights.values()) - 1) <= Decimal(".005")
            and all(abs(value * 100 - Decimal(official[symbol])) <= Decimal(".005")
                    for symbol, value in weights.items()))
