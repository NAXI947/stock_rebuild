"""Build the versioned Hermes model view from full, point-in-time evidence."""
from collections import Counter
from decimal import Decimal, localcontext

from ..simulator import PRECISION, moment
from .penetration import _dated_weights, _formal_members, number
from .research_contract import BUY_PRIORITY_CONTRACT, CONTRACT
from .stock_research import BREADTH_ALIGNMENT_SECONDS, MAX_STOCK_EVIDENCE, _usable_quote

STOCK_META_FIELDS = ("batch", "source", "membership_as_of")


def _stock_names(ledger, codes, cutoff):
    if not codes:
        return {}
    with ledger._connect() as conn:
        rows = conn.execute("""SELECT DISTINCT ON (entity_key)
            entity_key, btrim(body->>'name'), batch_id, observed_at
            FROM supplier_reference_rows WHERE dataset='stock_basic' AND entity_key=ANY(%s)
            AND business_date<=%s AND observed_at<=%s
            AND jsonb_typeof(body->'name')='string' AND btrim(body->>'name')<>''
            ORDER BY entity_key, observed_at DESC, business_date DESC, batch_id DESC""",
                            (sorted(codes), cutoff.date(), cutoff)).fetchall()
    return {code: dict(name=name, batch=batch, available_at=at.isoformat())
            for code, name, batch, at in rows}


def _quote_fields(row, cutoff, trade_date, source):
    previous = price = None
    source = row.get("source", source)
    if isinstance(source, str) and source.strip() and row.get("trade_date", trade_date) == cutoff.date().isoformat():
        try:
            observed = moment(row["observed_at"])
            if observed.date() == cutoff.date() and observed <= cutoff:
                previous = number(row.get("pre_close_cny"))
                price = number(row.get("price_cny", row.get("last")))
        except (KeyError, ValueError, TypeError):
            pass
    if previous is None or previous <= 0:
        return dict(prev_close=None, etf_pct_chg=None)
    with localcontext(PRECISION):
        return dict(prev_close=str(previous),
                    etf_pct_chg=str(price / previous - 1) if price is not None and price > 0 else None)


def _stock_returns(market, slot, cutoff):
    research = market.get("stock_research") or {}
    if research.get("round_slot") != slot:
        return {}
    result = {}
    for code, row in research.get("quotes", {}).items():
        if (_usable_quote(row, cutoff)
                and (cutoff - moment(row["observed_at"])).total_seconds() <= BREADTH_ALIGNMENT_SECONDS):
            change = number(row.get("return_ratio"))
            if change is not None:
                result[code] = change
    return result


def _penetration_fields(weights, complete, members, members_complete, returns, active, pair):
    result = dict(matched_weighted_ret=None, rising_exposure_share=None,
                  active12_overlap_weight=None, active12_overlap_count=None)
    with localcontext(PRECISION):
        if complete and active:
            overlap = [weights[code] for code in sorted(active & weights.keys()) if weights[code] > 0]
            result.update(active12_overlap_weight=str(sum(overlap, Decimal(0))),
                          active12_overlap_count=len(overlap))
        matched = members & weights.keys()
        if complete and members_complete:
            upper = sum((weights[code] for code in sorted(matched)), Decimal(0))
        else:
            upper = (number(pair.get("max_possible_exposure"))
                     if pair.get("upper_bound_status") == "PROVEN" else None)
        observed = [(weights[code], returns[code]) for code in sorted(matched & returns.keys())]
        denominator = sum((weight for weight, _ in observed), Decimal(0))
        if denominator > 0 and upper is not None and 2 * denominator >= upper:
            result.update(matched_weighted_ret=str(sum(weight * value for weight, value in observed) / denominator),
                          rising_exposure_share=str(sum(weight for weight, value in observed if value > 0) / denominator))
    return result


def freeze_compact_request(ledger, request, mapping, market, cutoff):
    """Augment the durable request before projecting any fields out of it."""
    market = market or {}
    request["numeric_contract"] = CONTRACT
    request["buy_priority_contract"] = BUY_PRIORITY_CONTRACT
    request["etf_policy"]["prompt_version"] = BUY_PRIORITY_CONTRACT
    codes = {stock["code"] for sector in request["evidence"].values()
             for stock in sector.get("stock_evidence", ())}
    names = _stock_names(ledger, codes, cutoff)
    returns = _stock_returns(market, request["round_slot"], cutoff)
    bases = {}
    reference_number = 0
    for sid, sector in request["evidence"].items():
        sector["numeric_contract"] = CONTRACT
        aliases = sector["stock_ref_aliases"] = {}
        stocks = sector.get("stock_evidence", ())
        active = {row["code"] for row in stocks}
        for row in stocks:
            reference_number += 1
            aliases[f"s{reference_number:03d}"] = row["ref"]
            if row["code"] in names:
                row["name_evidence"] = names[row["code"]]
        breadth = sector["facts"]["breadth"]
        count = breadth.get("member_count") or 0
        sector["evidence_grade"] = ("FULL" if breadth["status"] == "COMPLETE" and count > 0
                                    and len(active) >= min(MAX_STOCK_EVIDENCE, count) else "SPARSE")
        options = sector["etf_options"]
        candidates = options.get("products", ())
        held = [row["etf"] for row in (*candidates, *options.get("observation_products", ())) if row.get("held")]
        known = [row for row in candidates if row["representativeness"]["known_exposure"] is not None]
        strongest = max(known, key=lambda row: Decimal(row["representativeness"]["known_exposure"]),
                        default=None)
        sector["display_subjects"] = dict(held=held, strongest=strongest["etf"] if strongest else None,
                                          lead_stock=stocks[0]["code"] if stocks else None)
        members, members_complete = _formal_members(mapping, sid, cutoff)
        for option in sector["etf_options"].get("products", ()):
            index = option["index"]
            if index not in bases:
                raw = mapping["weights"].get(index)
                with localcontext(PRECISION):
                    basis = _dated_weights(raw, cutoff)
                bases[index] = (basis[2], raw.get("complete") is True) if basis else ({}, False)
            weights, complete = bases[index]
            quote = market.get("quotes", {}).get(option["etf"], {})
            option["quote"].update(_quote_fields(quote, cutoff, market.get("trade_date"), market.get("source")))
            option.update(_penetration_fields(weights, complete, members, members_complete, returns, active,
                                              option["representativeness"]))


def compact_sector(evidence):
    """Return only model-side stock rows, with exact shared provenance groups."""
    aliases = {ref: alias for alias, ref in evidence["stock_ref_aliases"].items()}
    rows = []
    groups = {}
    for stock in evidence.get("stock_evidence", ()):
        provenance = tuple(stock.get(field) for field in STOCK_META_FIELDS)
        group = groups.setdefault(provenance, len(groups))
        rows.append(dict(ref=aliases[stock["ref"]], code=stock["code"],
                         name=stock.get("name_evidence", {}).get("name"),
                         observed_at=moment(stock["observed_at"]).strftime("%H:%M:%S"),
                         return_ratio=stock.get("return_ratio"), amount_cny=stock.get("amount_cny"),
                         meta=group))
    if len(groups) == 1:
        for row in rows:
            del row["meta"]
    metadata = [dict(zip(STOCK_META_FIELDS, values)) for values in groups]
    facts = dict(evidence["facts"])
    facts["breadth"] = {key: value for key, value in facts["breadth"].items()
                        if key not in ("batch", "mapping_version")}
    return {**{key: value for key, value in evidence.items() if key not in ("stock_ref_aliases", "display_subjects")},
            "facts": facts, "stock_evidence": rows,
            "stock_evidence_meta": metadata[0] if len(metadata) == 1 else metadata}


def expand_counter_refs(decision, evidence):
    """Resolve model aliases only where stock evidence is a permitted reference."""
    research = decision.get("research")
    if not isinstance(research, dict) or not isinstance(research.get("counter_evidence_refs"), list):
        return decision
    aliases = evidence["stock_ref_aliases"]
    observations = {row["ref"] for key in ("current", "previous") for row in evidence[key]}
    refs = [aliases.get(ref, ref if ref in observations else None) if isinstance(ref, str) else None
            for ref in research["counter_evidence_refs"]]
    return {**decision, "research": {**research, "counter_evidence_refs": refs}}


def buy_order(decisions, choices):
    selected = [(sid, item.get("buy_priority")) for sid, item in decisions.items() if choices.get(sid)]
    counts = Counter(priority for _, priority in selected if type(priority) is int and priority > 0)
    valid, tail, warnings = [], [], {}
    for sid, priority in selected:
        if type(priority) is int and counts[priority] == 1:
            valid.append((priority, sid))
        else:
            tail.append(sid)
            warnings[sid] = ("BUY_PRIORITY_MISSING" if "buy_priority" not in decisions[sid]
                             else "BUY_PRIORITY_DUPLICATE" if type(priority) is int and counts[priority] > 1
                             else "BUY_PRIORITY_INVALID")
    return [sid for _, sid in sorted(valid)] + tail, warnings


def finalize_buy_priority(meta, sectors, candidates):
    """Rank explicit choices left in the committed, admission-filtered candidate set."""
    octop = meta.get("octop", {})
    if octop.get("buy_priority_contract") != BUY_PRIORITY_CONTRACT:
        return meta
    submitted = octop["buy_priority_submitted"]
    selected = octop.get("etf_choices", {})
    guarded = octop.get("buy_priority_guard_version") is not None
    guard = octop.get("buy_priority_guard", {}) if guarded else {}
    choices, decisions, demoted, notes = {}, {}, {}, {}
    for sid in octop.get("buy_priority_sector_order", list(selected)):
        sector = sectors.get(sid, {})
        if sector.get("state") != "UP" or sector.get("phase") not in ("NEW", "STRENGTHEN"):
            continue
        if sid in octop.get("judgment_review", {}) or sid in octop.get("etf_selection_review", {}):
            continue
        codes = [code for code in selected.get(sid, ())
                 if any(row["sector_id"] == sid for row in candidates.get(code, ()))]
        reason = None
        if guarded and codes:
            from .priority_guard import demotion
            reason, flags = demotion(guard, sid, codes)
            if flags:
                notes[sid] = flags
        if codes:
            choices[sid] = codes
            # A demoted sector stays buyable: it only loses its rank and joins the tail in submission order.
            decisions[sid] = {"buy_priority": submitted[sid]} if sid in submitted and not reason else {}
            if reason:
                demoted[sid] = reason
    order, warnings = buy_order(decisions, choices)
    warnings.update({sid: "PRIORITY_DEMOTED:" + reason for sid, reason in demoted.items()})
    extra = dict(buy_priority_demoted=demoted, buy_priority_carrier_notes=notes) if guarded else {}
    return {**meta, "octop": {**octop, "buy_priority_etfs": choices,
                              "buy_priority_order": order, "buy_priority_warnings": warnings, **extra}}
