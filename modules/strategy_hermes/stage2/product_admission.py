"""Product admission from the Tushare ETF catalogue and the exchange rule table.

Admission decides whether a catalogued ETF may be bought. It replaces the per-product
official-document review: identity, tracked index and listing come from Tushare
``etf_basic`` (already stored with its batch id); trading unit, settlement cycle and the
price-limit ratio come from the exchange trading rules, which apply per exchange and
product category rather than per product. Everything is deterministic for a given
catalogue row, so republishing the same catalogue yields the same mapping content.

The rule table is maintained here with a version and effective date. When an exchange
revises a rule, update the table, bump ``RULES_VERSION`` and record the change in the
strategy/architecture changelog.
"""
import re

SCOPE = "domestic_passive_sector"
METHOD = "CATALOG_EXCHANGE_RULES_V1"
# SSE / SZSE trading rules (2026 revision), in force since 2026-07-06: ETF lots of 100 units,
# T+1 settlement for domestic equity ETFs, 10% price limit, 20% for ETFs tracking indexes
# whose constituents are all STAR Market / ChiNext (or other 20%-limit) stocks.
RULES_VERSION = "exchange-rules-v1"
RULES_EFFECTIVE_AT = "2026-07-06T00:00:00+08:00"
TRADE_UNIT = 100
SETTLEMENT_CYCLE = "T+1"
LIMIT_DEFAULT = "0.1"
LIMIT_WIDE = "0.2"
# Index or product names of the 20%-limit families; SSE lists every STAR Market ETF under 588.
WIDE_LIMIT_NAMES = re.compile(r"创业|科创|双创|创成长|创蓝筹|创价值")
WIDE_LIMIT_PREFIX = ("588",)
# Not a domestic passive A-share sector product by name: enhanced/active/quant strategies;
# cross-border and Hong Kong exposure (港股通 / 沪港深 products, which also trade outside the A-share
# T+1 regime); Beijing Stock Exchange (30% limit); bond, money-market and commodity funds.
EXCLUDED_NAMES = re.compile(r"增强|主动|量化|QDII|跨境|港股|沪港深|沪深港|港深|恒生|北证|北交|债|货币|黄金|白银|原油|期货|商品")
DOMESTIC_TYPE = "纯境内"


def price_limit_ratio(code, *names):
    if any(str(code).startswith(prefix) for prefix in WIDE_LIMIT_PREFIX):
        return LIMIT_WIDE, "CODE_PREFIX_588"
    for name in names:
        if isinstance(name, str) and WIDE_LIMIT_NAMES.search(name):
            return LIMIT_WIDE, "NAME_MATCH:" + WIDE_LIMIT_NAMES.search(name).group(0)
    return LIMIT_DEFAULT, "DEFAULT"


def rejection_reason(product):
    """Why a catalogue row is not admitted, or None."""
    if product.get("list_status") not in (None, "L"):
        return "PRODUCT_DELISTED" if product.get("list_status") == "D" else "PRODUCT_NOT_LISTED"
    index = product.get("index_code")
    if not isinstance(index, str) or not index.strip():
        return "PRODUCT_IDENTITY_INVALID"
    classification = product.get("source_classification")
    if classification != DOMESTIC_TYPE:
        return "CATALOG_TYPE_UNKNOWN" if not classification else "CATALOG_TYPE_" + str(classification).upper()
    for name in (product.get("name"), product.get("index_name")):
        if isinstance(name, str):
            hit = EXCLUDED_NAMES.search(name)
            if hit:
                return "NAME_EXCLUDED:" + hit.group(0)
    return None


def admission_rule(code, product):
    """The ``rule`` block (and trade unit) for one catalogue product."""
    index = product.get("index_code")
    reason = rejection_reason(product)
    if reason:
        return dict(verified=False, index_code=index, scope=None, reason=reason,
                    verification_method=METHOD, rules_version=RULES_VERSION), None
    ratio, basis = price_limit_ratio(code, product.get("name"), product.get("index_name"))
    available = product.get("catalog_available_at")
    rule = dict(verified=True, verified_at=available, available_at=available, effective_at=RULES_EFFECTIVE_AT,
                index_code=index, scope=SCOPE, settlement_cycle=SETTLEMENT_CYCLE, price_limit_ratio=ratio,
                review_required=False, verification_method=METHOD, rules_version=RULES_VERSION,
                basis=dict(catalog_batch=product.get("catalog_batch"), etf_type=product.get("source_classification"),
                           price_limit_basis=basis))
    return rule, TRADE_UNIT


def apply_admission(product_code, product):
    """Write the admission outcome into a product dict in place; returns True when admitted."""
    rule, unit = admission_rule(product_code, product)
    product["rule"] = rule
    if unit is None:
        product.pop("trade_unit", None)
        return False
    product["trade_unit"] = unit
    return True


def catalogued(product):
    """Only rows that came through the Tushare catalogue carry the fields admission reads."""
    return isinstance(product, dict) and "source_classification" in product


def admit_products(mapping):
    """Re-derive admission for every catalogued product; returns (admitted, rejected) counts.

    Products without catalogue provenance (fixtures, hand-maintained entries) keep their stored rule.
    """
    admitted = 0
    for code, product in mapping.get("products", {}).items():
        if catalogued(product):
            admitted += apply_admission(code, product)
        elif isinstance(product, dict):
            admitted += (product.get("rule") or {}).get("verified") is True
    return admitted, len(mapping.get("products", {})) - admitted

def republish_admission(mapping, mode="admission"):
    """A mapping with admission re-applied; unchanged mappings keep their version."""
    from copy import deepcopy
    from .mapping_maintenance import _finish, VERSION
    updated = deepcopy(mapping)
    admit_products(updated)
    if updated == mapping:
        return mapping, dict(status="CURRENT", message="产品准入与当前目录一致")
    updated, summary = _finish(mapping, updated, dict(mode=mode, version=VERSION))
    summary["message"] = (f"按目录与交易所规则表（{RULES_VERSION}）重新判定准入："
                          f"{summary['admitted_products']}只可准入、{summary['unverified_products']}只未准入")
    return updated, summary


def main(argv=None):
    """Operator: republish the live mapping with the current admission rules (no provider requests)."""
    import argparse
    import json
    import os
    from datetime import datetime
    from pathlib import Path
    from ..runtime import _ledger, _paused
    from ..simulator import CHINA
    from .maintenance_store import live_mapping, publish_mapping
    parser = argparse.ArgumentParser(description="Re-apply product admission to the live mapping and publish it.")
    parser.add_argument("--apply", action="store_true", help="publish; without it only report the outcome")
    args = parser.parse_args(argv)
    ledger = _ledger()
    now = datetime.now(CHINA)
    mapping = live_mapping(ledger, Path(os.environ.get("APP_MAPPING_FILE", "/app/data/etf-mapping.json")), now)
    updated, summary = republish_admission(mapping)
    report = dict(previous_version=mapping["version"], version=updated["version"], changed=updated != mapping,
                  message=summary.get("message"), rules_version=RULES_VERSION)
    if args.apply and updated != mapping:
        if _paused()():
            raise SystemExit("RELEASE_PAUSED")
        publish_mapping(ledger, updated, summary, expected_parent=mapping["version"])
        report["published"] = True
    print(json.dumps(report, ensure_ascii=False))


if __name__ == "__main__":
    main()
