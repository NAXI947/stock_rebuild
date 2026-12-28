"""Project a committed report and its frozen native context into a v2.2 account event."""

from .daily_trend import daily_trend
from .penetration import product_entry_reason
from .. import ratchet_v22 as exits
from ..simulator import moment


def _day_high(row, quote, cutoff):
    """Day high of the frozen market quote that the option quote was taken from, else None."""
    try:
        observed = moment(row["observed_at"])
        if observed != moment(quote["observed_at"]) or observed.date() != cutoff.date() or observed > cutoff:
            return None
        value = row.get("high_cny")
        return value if isinstance(value, str) else None
    except (KeyError, TypeError, ValueError, AttributeError):
        return None


def published_event(report, context, regime, atr_by_code, *, strategy_revision=None, daily_by_code=None, policy_contract=False):
    """``strategy_revision`` is the account's effective revision; ``daily_by_code`` maps an ETF to
    its stored 20-session closes ``{"closes": [...] or None, "as_of", "coverage", "basis", "reason"}``
    (see ``daily_trend.stored_closes``)."""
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
    if strategy_revision:
        for sid, row in report["sectors"].items():
            signals[sid].update(phase=row.get("phase"), evidence_key=row.get("evidence_key"),
                                data_as_of=row.get("data_as_of"))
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
            facts = atr_by_code.get(code)
            atr = facts.get("atr20") if isinstance(facts, dict) else facts
            choices.append(
                dict(
                    sector=sid,
                    etf=code,
                    verified=pair["entry_allowed"]
                    and product_entry_reason(product, cutoff) is None
                    and product.get("trade_unit") == 100,
                    limit_ratio=product["rule"].get("price_limit_ratio"),
                    reference_price=options[code]["quote"].get("price_cny"),
                    atr=atr,
                    exposure=pair.get("known_exposure"),
                    turnover=observed.get("mean_amount_cny") if observed.get("sessions", 0) >= 3 else None,
                )
            )
            if policy_contract or exits.is_v221(strategy_revision):
                daily = (daily_by_code or {}).get(code) or {}
                choices[-1]["daily_trend"] = dict(
                    daily_trend(daily.get("closes"), choices[-1]["reference_price"], as_of=daily.get("as_of")),
                    coverage=daily.get("coverage", 0), c20_basis=daily.get("basis"),
                    unknown_reason=daily.get("reason"))
            if policy_contract or exits.is_v223(strategy_revision):
                # Previous close of the same frozen quote: the no-chase guard measures the day gain from it.
                choices[-1]["prev_close"] = options[code]["quote"].get("prev_close")
            if policy_contract or exits.is_v224(strategy_revision):
                # Day high of the same frozen quote; ``market_quotes`` is the round's frozen market snapshot.
                choices[-1]["day_high"] = _day_high((context.get("market_quotes") or {}).get(code),
                                                    options[code]["quote"], cutoff)
            if policy_contract or exits.is_v226(strategy_revision):
                demoted_map = octop.get("buy_priority_demoted") or {}
                notes_map = octop.get("buy_priority_carrier_notes") or {}
                if sid in demoted_map:
                    choices[-1]["demotion"] = demoted_map[sid]
                if isinstance(warnings, dict) and sid in warnings:
                    choices[-1]["priority_warning"] = warnings[sid]
                elif isinstance(warnings, (list, tuple, set)) and sid in warnings:
                    choices[-1]["priority_warning"] = "PRIORITY_WARNING"
                if code in (notes_map.get(sid) or {}):
                    choices[-1]["carrier_note"] = notes_map[sid][code]
            if policy_contract:
                c = choices[-1]
                c["fact_quality"] = dict(
                    daily_trend="READY" if c["daily_trend"].get("status")=="READY" else
                        c["daily_trend"].get("unknown_reason") or "MISSING_DAILY",
                    prev_close="READY" if c["prev_close"] else "MISSING_PREVIOUS",
                    day_high="READY" if c["day_high"] else "MISSING_OR_LATE_HIGH")
            if strategy_revision:
                choices[-1]["explicit_selection"] = True
                choices[-1]["atr_facts"] = (facts if isinstance(facts, dict) else
                                            {"atr20": atr, "atr_reason": "MEASURED" if atr is not None else "NO_MEASURED_ATR"})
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
        **(dict(projection_version=1,market_snapshot_id=request["market_snapshot_id"]) if policy_contract else {}),
    )
