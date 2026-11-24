"""Project a committed report and its frozen native context into a v2.2 account event."""

from .penetration import product_entry_reason
from ..simulator import moment


def published_event(report, context, regime, atr_by_code):
    meta = report["input_meta"]
    octop = meta["octop"]
    mapping = context["mapping"]
    request = context["request"]
    cutoff = moment(context["cutoff"])
    if (
        meta["mapping_version"] != mapping["version"]
        or request["round_slot"] != report["round_slot"]
        or request["trade_date"] != moment(report["at"]).date().isoformat()
        or octop["market_snapshot_id"] != request["market_snapshot_id"]
        or moment(octop["input_cutoff"]) != cutoff
    ):
        raise ValueError("report and frozen input mismatch")
    signals = {
        sid: dict(state=row["state"], duplicate_evidence=row.get("duplicate_evidence", False))
        for sid, row in report["sectors"].items()
    }
    order = octop["buy_priority_order"]
    warnings = octop["buy_priority_warnings"]
    choices = []
    for rank, sid in enumerate(order, 1):
        if sid not in warnings:
            signals[sid]["buy_priority"] = rank
        evidence = request["evidence"][sid]
        options = {item["etf"]: item for item in evidence["etf_options"]["products"]}
        for code in octop["etf_choices"].get(sid, []):
            if not any(c["sector_id"] == sid for c in report["candidates"].get(code, ())):
                continue
            product = mapping["products"][code]
            pair = request["etf_pair_facts"][sid][code]
            observed = pair.get("observed_turnover") or {}
            choices.append(
                dict(
                    sector=sid,
                    etf=code,
                    verified=pair["entry_allowed"]
                    and product_entry_reason(product, cutoff) is None
                    and product.get("trade_unit") == 100,
                    limit_ratio=product["rule"].get("price_limit_ratio"),
                    reference_price=options[code]["quote"].get("price_cny"),
                    atr=atr_by_code.get(code),
                    exposure=pair.get("known_exposure"),
                    turnover=observed.get("mean_amount_cny") if observed.get("sessions", 0) >= 3 else None,
                )
            )
    return dict(
        id=report["id"],
        kind="report",
        published=True,
        at=report["at"],
        data_at=report["data_as_of"],
        slot=report["round_slot"],
        regime=regime,
        sectors=signals,
        choices=choices,
    )
