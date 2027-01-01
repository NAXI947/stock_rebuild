"""Versioned ETF association facts, direction choices and execution eligibility."""
from bisect import bisect_left, bisect_right
from datetime import date, timedelta
from decimal import Decimal, localcontext
import re

from ..adapter import normalize
from ..simulator import CODE, PRECISION, decimal, integer, moment
from .etf_representativeness import METHOD as V3_METHOD, apply_turnover, evaluate_pair_representativeness
from .inputs import document

MIN_ADV20 = Decimal("30000000")
MIN_AUM = Decimal("200000000")
METHOD = "etf-r3-main-2-v14-observability"
# In coverage gaps ``products`` counts the whole catalog (bond, money, broad and cross-border funds included) and is
# for the workbench; ``scope_products`` counts only products admitted to the strategy scope and is what a push reports.
STRATEGY_SCOPE = "domestic_passive_sector"


def number(value):
    try:
        return decimal(value)
    except ValueError:
        return None


def weights(basis, day):
    if not isinstance(basis, dict):
        return None
    try:
        as_of=date.fromisoformat(basis["as_of_date"])
        rows=basis["rows"]
        values={row["code"]: decimal(row["weight"]) for row in rows}
    except (ValueError, KeyError, TypeError):
        return None
    total=sum(values.values())
    if (as_of>day or not values or len(values)!=len(rows)
            or min(values.values())<0 or total>Decimal("1.005") or total<=0
            or (basis.get("complete") is True and abs(total-1)>Decimal(".005"))):
        return None
    ordered=sorted(rows,key=lambda row:(-values[row["code"]],row["code"]))
    return as_of, ordered, {code:value/total if basis.get("complete") is True else value for code,value in values.items()}


def product_settlement(rule):
    """Read both spellings; retain the original T+1 contract for verified archives."""
    values = [rule[key] for key in ("settlement_cycle", "settlement") if key in rule]
    if not values:
        return "T+1" if rule.get("verified") is True else None
    if any(not isinstance(value, str) or not value.strip() for value in values):
        return None
    values = [value.strip().upper() for value in values]
    return values[0] if len(set(values)) == 1 else None


def _product_rule_reason(product, at):
    if not isinstance(product, dict):
        return "PRODUCT_IDENTITY_INVALID"
    rule = product.get("rule") if isinstance(product.get("rule"), dict) else {}
    if rule.get("review_required") is True:
        return "RULE_REVIEW_REQUIRED"
    if not isinstance(product.get("index_code"), str) or not product["index_code"].strip():
        return "PRODUCT_IDENTITY_INVALID"
    if product.get("list_status") not in (None, "L"):
        return "PRODUCT_NOT_LISTED"
    try:
        if ((product.get("catalog_available_at") and moment(product["catalog_available_at"]) > at)
                or (product.get("list_date") and date.fromisoformat(str(product["list_date"])) > at.date())):
            return "PRODUCT_IDENTITY_UNVERIFIED"
    except (TypeError, ValueError):
        return "PRODUCT_IDENTITY_UNVERIFIED"
    try:
        if (rule.get("verified") is not True or moment(rule["verified_at"]) > at
                or (rule.get("available_at") and moment(rule["available_at"]) > at)
                or (rule.get("effective_at") and moment(rule["effective_at"]) > at)
                or (rule.get("as_of_date") and date.fromisoformat(rule["as_of_date"]) > at.date())):
            return "PRODUCT_RULE_UNVERIFIED"
    except (TypeError, ValueError, KeyError):
        return "PRODUCT_RULE_UNVERIFIED"
    settlement = product_settlement(rule)
    if settlement is None:
        return "SETTLEMENT_RULE_CONFLICT"
    if (rule.get("scope") != "domestic_passive_sector"
            or rule.get("index_code") != product["index_code"] or settlement != "T+1"):
        return "PRODUCT_OUTSIDE_SCOPE"
    ratio = number(rule.get("price_limit_ratio"))
    if ratio is None or not 0 < ratio <= 1:
        return "PRODUCT_RULE_UNVERIFIED"
    return None


def product_entry_reason(product, at):
    """Pure current-entry rule check shared by reporting and transaction admission."""
    at = moment(at) if isinstance(at, str) else at
    reason = _product_rule_reason(product, at)
    if reason:
        return reason
    try:
        integer(product["trade_unit"])
    except (KeyError, ValueError, TypeError):
        return "TRADE_UNIT_UNVERIFIED"
    return None


def _verified_product(product, at, *, legacy=False):
    return (_product_rule_reason(product, at) is None
            and (not legacy or number(product["rule"].get("price_limit_ratio")) == Decimal(".1")))


def verified_product(product, at):
    """Validate the recorded product rule, including its actual price-limit ratio."""
    return _verified_product(product, at)


def instrument_units(mapping, at, *, legacy=False):
    units = {}
    for code, item in mapping["products"].items():
        if CODE.fullmatch(code) and _verified_product(item, at, legacy=legacy):
            try:
                units[code] = integer(item["trade_unit"])
            except (KeyError, ValueError):
                continue
    return units


def research_products(mapping, at):
    """Catalog identities eligible for bounded research, without granting execution."""
    products = {}
    for code, product in mapping.get("products", {}).items():
        if (not isinstance(code, str) or not CODE.fullmatch(code) or not isinstance(product, dict)
                or not isinstance(product.get("index_code"), str) or not product["index_code"].strip()
                or product.get("list_status") not in (None, "L")):
            continue
        try:
            if product.get("catalog_available_at") and moment(product["catalog_available_at"]) > at:
                continue
            listed = product.get("list_date")
            if listed and date.fromisoformat(str(listed)) > at.date():
                continue
        except (ValueError, TypeError):
            continue
        products[code] = product
    return products


def maintained_stats(product, at):
    """Overlay only dated, already-available maintenance facts on the legacy input.

    Existing frozen mappings retain their original behavior. This is a read-time
    copy: neither historic reports nor a product's archived ``stats`` are changed.
    """
    from .momentum import history_count, history_ready

    original = product.get("stats") or {}
    result = dict(original)
    if "aum_available_at" in original or "aum_valid_until" in original:
        try:
            dated_aum = (date.fromisoformat(original["aum_as_of"]) <= at.date()
                         <= date.fromisoformat(original["aum_valid_until"])
                         and moment(original["aum_available_at"]) <= at)
        except (KeyError, TypeError, ValueError):
            dated_aum = False
        if not dated_aum:
            result["aum_verified"] = False
    current = product.get("recommendation_stats") or {}
    if not isinstance(current, dict):
        return result
    if history_ready(current, at):
        # A known partial new window explicitly keeps its missing metrics unknown.
        for key, count in (("adv20", 20), ("adv5", 5)):
            if key in current:
                result[key] = current[key] if history_count(current) >= count else None
    try:
        aum_current = (current.get("aum_verified") is True
                       and date.fromisoformat(current["aum_as_of"]) <= at.date()
                       <= date.fromisoformat(current["aum_valid_until"])
                       and moment(current["aum_available_at"]) <= at)
    except (KeyError, TypeError, ValueError):
        aum_current = False
    if aum_current:
        result.update({key: value for key, value in current.items() if key.startswith("aum_")})
    return result


def _metrics(rows, w, members, core, stock_quotes, at, ratios=None):
    # A code outside the index adds nothing, so only the index's own codes are summed, in code order.
    weighted=lambda keys:sum((w[code] for code in sorted(w.keys() & keys)),Decimal(0))
    top3=[row["code"] for row in rows[:3]]
    top10={row["code"] for row in rows[:10]}
    if ratios is not None:
        # Aligned quotes already passed the cutoff checks; their returns were parsed once per snapshot.
        covered={code:ratios[code] for code in w if code in stock_quotes}
    else:
        covered={}
        for code in w:
            row=stock_quotes.get(code)
            if not isinstance(row,dict):
                continue
            try:
                seen=moment(row["observed_at"])
            except (KeyError,TypeError,ValueError):
                continue
            ratio=number(row.get("return_ratio"))
            if seen.date()==at.date() and seen<=at and ratio is not None:
                covered[code]=ratio
    exposure=weighted(members)
    q=weighted(covered)
    targets=members.intersection(covered)
    target_weight=weighted(targets)
    m=weighted([row["code"] for row in rows if row.get("mainboard") is True])
    unknown=weighted([row["code"] for row in rows if row.get("mainboard") is None])
    core=core.intersection(members)
    r_top3=(sum(w[code]*covered[code] for code in top3)/weighted(top3)
            if top3 and all(code in covered for code in top3) else None)
    return dict(E=exposure,E_sector=exposure,Cw=weighted(core),Cc=Decimal(len(core.intersection(w)))/len(core) if core else None,Hit10=len(core.intersection(top10)),
        core_count=len(core),M=m,M_unknown=unknown,Q=q,Qt=target_weight/exposure if exposure else None,
        R_top3=r_top3,U_active=weighted([code for code in targets if covered[code]>=Decimal(".015")])/target_weight
          if target_weight else None,
        R_est=sum(w[code]*value for code,value in covered.items())/q if q>=Decimal(".85") else None)


def explain_sector(mapping, sector_id, quotes, at, core=(), *, iopv=None, stock_quotes=None):
    from .findesk_iopv import usable_reading

    sector=mapping["sectors"].get(sector_id)
    if not isinstance(sector,dict) or not isinstance(sector.get("members"),list) or not sector["members"]:
        return {"reason":"SECTOR_MEMBERS_UNAVAILABLE"}
    members,core=set(sector["members"]),set(core)
    units=instrument_units(mapping,at,legacy=True)
    products,by_index=[],{}
    missing_weights, in_scope, missing_indexes = 0, 0, set()
    with localcontext(PRECISION):
        bases={index:weights(basis,at.date()) for index,basis in mapping["weights"].items()}
        for code,product in mapping["products"].items():
            if not CODE.fullmatch(code) or not isinstance(product,dict):
                continue
            index=product.get("index_code")
            basis=bases.get(index)
            if not basis:
                missing_weights += 1
                in_scope += (product.get("rule") or {}).get("scope") == STRATEGY_SCOPE
                if isinstance(index, str):
                    missing_indexes.add(index)
                continue
            as_of,rows,w=basis
            if not members.intersection(w):
                continue
            m=_metrics(rows,w,members,core,quotes if stock_quotes is None else stock_quotes,at)
            stats=maintained_stats(product, at)
            adv20,adv5=number(stats.get("adv20")),number(stats.get("adv5"))
            aum=number(stats.get("aum_yuan")) if stats.get("aum_verified") is True else None
            threshold=Decimal(".50") if m["core_count"]>=2 else Decimal(".60")
            reasons=[]
            if mapping["weights"][index].get("complete") is not True:
                reasons.append("PARTIAL_WEIGHTS")
            if code not in units:
                reasons.append("PRODUCT_RULE_UNVERIFIED")
            if m["E"]<threshold:
                reasons.append("EXPOSURE_LOW")
            if m["M"]<Decimal(".65"):
                reasons.append("MAINBOARD_LOW_OR_UNKNOWN")
            if m["core_count"]>=2 and m["Cw"]<Decimal(".12") and m["Hit10"]<2:
                reasons.append("CORE_EXPOSURE_LOW")
            if adv20 is not None and adv20<MIN_ADV20:
                reasons.append("LIQUIDITY_BELOW_MINIMUM")
            if aum is not None and aum<MIN_AUM:
                reasons.append("AUM_BELOW_MINIMUM")
            quote=quotes.get(code) or {}
            if quote.get("trading_status")=="SUSPENDED":
                reasons.append("TRADING_SUSPENDED")
            labels=[]
            if (at.date()-as_of).days>60:
                labels.append("OLDER_MAPPING")
            if adv20 is None:
                labels.append("LIQUIDITY_UNKNOWN")
            if aum is None:
                labels.append("AUM_UNKNOWN")
            if m["Q"]<Decimal(".85"):
                labels.append("LOW_COVERAGE")
            reading = iopv.get(code) if iopv else None
            verified_iopv = reading if usable_reading(reading, at) else None
            if verified_iopv is None and number(quote.get("iopv")) is None:
                labels.append("IOPV_MISSING")
            matched=[dict(code=row["code"],weight=str(w[row["code"]]),core=row["code"] in core)
                     for row in rows if row["code"] in members]
            products.append(dict(etf=code,index=index,weight_as_of=as_of.isoformat(),matched=matched,
                metrics={key:str(value) if isinstance(value,Decimal) else value for key,value in m.items()},
                rejection_reasons=reasons,quality=labels, iopv=verified_iopv))
            if not reasons:
                by_index.setdefault(index,[]).append((code,m,adv20 or Decimal(0),adv5 or Decimal(0)))
        representatives=[min(group,key=lambda row:(-row[2],-row[3],row[0])) for group in by_index.values()]
        representatives.sort(key=lambda row:(-row[1]["Cw"],-row[1]["Hit10"],-row[1]["E"],-row[1]["M"],
                                             mapping["products"][row[0]]["index_code"]))
    return dict(products=products,representatives=[row[0] for row in representatives[:3]],
                coverage_gaps=dict(weights=dict(reason="WEIGHTS_UNVERIFIED", products=missing_weights,
                                                scope_products=in_scope, indexes=len(missing_indexes))))


def evaluate(report_event, mapping, market, *, use_report_core=True):
    report=normalize(report_event)
    raw=document(report["raw"])
    at=moment(report["at"])
    quotes=market.body["quotes"] if market else {}
    iopv = market.body.get("iopv", {}).get("readings") if market else None
    explanation,candidates={},[]
    for sid,signal in report["sectors"].items():
        core=(raw["sectors"][signal["row"]].get("core_stock_codes") or ()) if use_report_core else ()
        stocks = (market.body.get("stock_research") or {}).get("quotes") if market else None
        details=explain_sector(mapping,sid,quotes,at,core,iopv=iopv,stock_quotes=stocks)
        explanation[sid]=details
        if signal["state"]=="UP":
            candidates.extend(dict(etf=code,sector_id=sid,rank=rank,mapping_ref=mapping["version"])
                              for rank,code in enumerate(details.get("representatives",[]),1))
    return candidates,dict(method=METHOD,mapping_version=mapping["version"],
                           market_snapshot=market.snapshot_id if market else None,sectors=explanation)


RECOMMENDATION_METHOD = "etf-v16-recommendation-v1"
STOCK_ID = re.compile(r"[0-9]{6}\.(?:SH|SZ|BJ)\Z")


def _verified_events(entry, at, sources):
    """Only explicitly sourced, already-verified event identities enter H."""
    if not isinstance(entry, dict) or entry.get("status") != "VERIFIED":
        return set()
    codes, refs = entry.get("codes"), entry.get("evidence_refs")
    try:
        stamp = moment(entry["observed_at"])
    except (KeyError, TypeError, ValueError):
        return set()
    if (stamp > at or not isinstance(codes, list) or not isinstance(refs, list)
            or not refs or not all(isinstance(ref,str) and ref for ref in refs)
            or not set(refs).issubset(sources)):
        return set()
    return {code for code in codes if isinstance(code, str) and STOCK_ID.fullmatch(code)}


def _usable_stock_quotes(stock_quotes, at, reference, cache):
    """Reuse quote alignment within one immutable recommendation run.

    The checks that ignore the ETF clock, and the parsed returns, are kept once per snapshot.
    A catalog holds hundreds of distinct ETF clocks, so the clocks that admit the same stock
    quotes share one aligned view.
    """
    from .momentum import MAX_SKEW_SECONDS, valid_quote
    if reference is None:
        return {}
    snapshot = (id(stock_quotes), at)
    if snapshot not in cache:
        for stale in [item for item in cache if len(item) == 2]:
            del cache[stale]
        rows = [(code, row, seen, ratio) for code, row in stock_quotes.items()
                if isinstance(row, dict) and row.get("source")
                and (seen := valid_quote(row, at)) is not None
                and (ratio := number(row.get("return_ratio"))) is not None]
        cache[snapshot] = (rows, sorted(seen for _, _, seen, _ in rows),
                           {code: ratio for code, _, _, ratio in rows})
    rows, clocks, _ = cache[snapshot]
    skew = timedelta(seconds=MAX_SKEW_SECONDS)
    first, last = reference - skew, reference + skew
    key = (*snapshot, bisect_left(clocks, first), bisect_right(clocks, last))
    if key not in cache:
        # Bound memory even if the stock quotes are spread over many different windows.
        if len(cache) >= 16:
            cache.pop(next(item for item in cache if len(item) == 4))
        cache[key] = {code: row for code, row, seen, _ in rows if first <= seen <= last}
    return cache[key]


def _usable_stock_window(stock_quotes, at, reference, cache):
    """Delegate through _usable_stock_quotes so monkeypatch tests work, returning a value-based window key."""
    from .momentum import MAX_SKEW_SECONDS
    if reference is None:
        return None, {}, None
    usable = _usable_stock_quotes(stock_quotes, at, reference, cache)
    if not usable:
        return None, {}, None
    snap_entry = cache.get((id(stock_quotes), at))
    if snap_entry is None:
        return None, usable, None
    _, clocks, ratios = snap_entry
    skew = timedelta(seconds=MAX_SKEW_SECONDS)
    first, last = reference - skew, reference + skew
    win_id = (id(stock_quotes), at, bisect_left(clocks, first), bisect_right(clocks, last))
    return win_id, usable, ratios


def _aligned_returns(stock_quotes, at, cache):
    """Returns parsed for the snapshot that _usable_stock_quotes aligned, or None before any alignment."""
    entry = cache.get((id(stock_quotes), at))
    return entry[2] if entry else None


def _formal_members(mapping, sid, at):
    sector = mapping["sectors"].get(sid) or {}
    raw_members = sector.get("members") if isinstance(sector,dict) else None
    members = {code for code in raw_members if isinstance(code,str) and STOCK_ID.fullmatch(code)} if isinstance(raw_members,list) else set()
    try:
        complete_members = (bool(members) and len(members)==len(raw_members)==sector["reported_count"]
            and sector["unresolved_count"]==0 and bool(sector["source_batches"])
            and date.fromisoformat(sector["as_of_date"])<=at.date()
            and ("available_at" not in sector or moment(sector["available_at"])<=at))
    except (KeyError,TypeError,ValueError):
        complete_members=False
    try:
        if date.fromisoformat(sector["as_of_date"])>at.date() or ("available_at" in sector and moment(sector["available_at"])>at):
            members=set()
    except (KeyError,TypeError,ValueError):
        members=set()
    return members, complete_members


def _dated_weights(raw, at):
    if isinstance(raw, dict) and raw.get("available_at"):
        try:
            if moment(raw["available_at"]) > at:
                return None
        except (ValueError, TypeError):
            return None
    return weights(raw, at.date())


def missing_strategy_weights(mapping, at):
    bases = mapping["weights"]
    usable = {index for index, basis in bases.items() if _dated_weights(basis, at)}
    return sum(isinstance(product, dict) and CODE.fullmatch(code) is not None
               and (product.get("rule") or {}).get("scope") == STRATEGY_SCOPE
               and product.get("index_code") not in usable
               for code, product in mapping["products"].items())


def _index_geometry(rows, w):
    """Precompute index-level invariants shared across sectors and ETFs sharing an index."""
    w_keys = frozenset(w.keys())
    mainboard = sorted({row["code"] for row in rows if row.get("mainboard") is True} & w_keys)
    unknown_mb = sorted({row["code"] for row in rows if row.get("mainboard") is None} & w_keys)
    top3 = [row["code"] for row in rows[:3]]
    top3_keys = sorted(w_keys & set(top3))
    top10 = frozenset(row["code"] for row in rows[:10])
    return dict(
        w_keys=w_keys,
        known_weight=str(sum(w.values())),
        M=sum((w[c] for c in mainboard), Decimal(0)),
        M_unknown=sum((w[c] for c in unknown_mb), Decimal(0)),
        top3=top3,
        top3_weight=sum((w[c] for c in top3_keys), Decimal(0)),
        top10=top10,
    )


def _window_index_metrics(index, geom, w, win_id, usable, ratios, win_cache):
    """Cache index-level quote coverage/returns per value-keyed stock-quote window."""
    if not usable:
        return (Decimal(0), None, None)
    key = (index, win_id) if win_id is not None else None
    if key is not None:
        cached = win_cache.get(key)
        if cached is not None:
            return cached
    if ratios is not None:
        covered_codes = sorted(geom["w_keys"] & usable.keys())
        q_val = sum((w[c] for c in covered_codes), Decimal(0))
        r_est = sum((w[c] * ratios[c] for c in covered_codes), Decimal(0)) / q_val if q_val >= Decimal(".85") else None
        top3 = geom["top3"]
        r_top3 = (
            sum((w[c] * ratios[c] for c in top3), Decimal(0)) / geom["top3_weight"]
            if top3 and all(c in usable for c in top3) and geom["top3_weight"]
            else None
        )
        result = (q_val, r_est, r_top3)
    else:
        covered = {}
        for code in geom["w_keys"]:
            row = usable.get(code)
            if not isinstance(row, dict):
                continue
            try:
                moment(row["observed_at"])
            except (KeyError, TypeError, ValueError):
                continue
            ratio = number(row.get("return_ratio"))
            if ratio is not None:
                covered[code] = ratio
        covered_codes = sorted(covered)
        q_val = sum((w[c] for c in covered_codes), Decimal(0))
        r_est = sum((w[c] * covered[c] for c in covered_codes), Decimal(0)) / q_val if q_val >= Decimal(".85") else None
        top3 = geom["top3"]
        r_top3 = (
            sum((w[c] * covered[c] for c in top3), Decimal(0)) / geom["top3_weight"]
            if top3 and all(c in covered for c in top3) and geom["top3_weight"]
            else None
        )
        result = (q_val, r_est, r_top3)
    if key is not None and len(win_cache) < 4096:
        win_cache[key] = result
    return result


def _etf_static_info(etf, product, index, quote, market_body, iopv_val, at, direction_policy, etf_cache):
    """Cache per-ETF immutable stats, rule checks, momentum, and execution facts within one run."""
    from .momentum import check, evaluate as momentum, history_ready, history_count, valid_quote
    key = (etf, index, id(product), id(quote), id(market_body), id(iopv_val), at, direction_policy)
    cached = etf_cache.get(key)
    if cached is not None:
        return cached
    stats = {**(product.get("stats") or {}), **(product.get("recommendation_stats") or {})}
    history = history_ready(stats, at)
    adv20 = number(stats.get("adv20")) if history and history_count(stats) >= 20 else None
    adv5 = number(stats.get("adv5")) if history and history_count(stats) >= 5 else None
    aum = number(stats.get("aum_yuan")) if stats.get("aum_verified") is True else None
    try:
        aum_day = date.fromisoformat(stats["aum_as_of"])
        aum_until = date.fromisoformat(stats["aum_valid_until"])
        if not aum_day <= at.date() <= aum_until or moment(stats["aum_available_at"]) > at:
            aum = None
    except (KeyError, TypeError, ValueError):
        aum = None
    rule = product.get("rule") or {}
    product_status = "PASS" if _verified_product(product, at, legacy=True) else "UNKNOWN"
    try:
        rule_available = rule.get("verified") is True and moment(rule["verified_at"]) <= at
    except (KeyError, TypeError, ValueError):
        rule_available = False
    if rule_available and (rule.get("scope") not in (None, "domestic_passive_sector")
            or (number(rule.get("price_limit_ratio")) is not None
                and number(rule["price_limit_ratio"]) != Decimal(".1"))
            or rule.get("index_code") not in (None, index)):
        product_status = "FAIL"
    ref = valid_quote(quote, at)
    product_check = check(product_status, "PRODUCT_RULE", rule.get("scope"))
    liq_check = check("UNKNOWN" if adv20 is None else "PASS" if adv20 >= MIN_ADV20 else "FAIL",
                      "ADV20_UNKNOWN" if adv20 is None else "MIN_ADV20_30_MILLION", adv20)
    aum_check = check("UNKNOWN" if aum is None else "PASS" if aum >= MIN_AUM else "FAIL",
                      "AUM_UNAVAILABLE" if aum is None else "MIN_AUM_200_MILLION", aum, required=False)
    exec_facts = _execution_facts(etf, product, quote, at, market_body=market_body)
    info = dict(
        stats=stats, adv20=adv20, adv5=adv5, aum=aum, rule=rule, ref=ref,
        product_check=product_check, liq_check=liq_check, aum_check=aum_check,
        exec_facts=exec_facts,
    )
    if len(etf_cache) < 8192:
        etf_cache[key] = info
    return info


def _recommend_sector(mapping, sid, market, at, core, core_status, events, *, quote_cache=None,
                      direction_policy=False, weight_cache=None, index_cache=None,
                      win_cache=None, etf_cache=None):
    from .momentum import aggregate, check, evaluate as momentum, valid_quote
    from .findesk_iopv import usable_reading

    members, complete_members = _formal_members(mapping, sid, at)
    sector = mapping["sectors"].get(sid) or {}
    if not members and (not events if direction_policy else len(events) < 5):
        return dict(scope_mode="sector_members", core_status=core_status, products=[], representatives=[],
                    static_representatives=[], reason="SECTOR_MEMBERS_UNAVAILABLE", evaluation_complete=False,
                    evaluation_scope="MAPPED_PRODUCTS")
    event_scope = len(events) >= 5 or (direction_policy and not members and bool(events))
    target = events if event_scope else members | events
    scope = "event_members" if event_scope else "sector_plus_event_members" if events else "sector_members"
    core_outside = sorted(set(core) - target)
    core = set(core).intersection(target)
    market_body = market.body if market else None
    quotes = market_body.get("quotes", {}) if market_body else {}
    research = market_body.get("stock_research", {}) if market_body else {}
    stock_quotes = research.get("quotes", {})
    iopvs = market_body.get("iopv", {}).get("readings", {}) if market_body else {}
    products, eligible = [], {}
    missing_weights, in_scope, missing_indexes = 0, 0, set()
    quote_cache = {} if quote_cache is None else quote_cache
    weight_cache = {} if weight_cache is None else weight_cache
    index_cache = {} if index_cache is None else index_cache
    win_cache = {} if win_cache is None else win_cache
    etf_cache = {} if etf_cache is None else etf_cache
    sector_index_cache = {}
    sector_win_cache = {}
    target_core = core.intersection(members)
    empty_quote = {}
    for etf, product in sorted(mapping["products"].items()):
        if not isinstance(product, dict) or not CODE.fullmatch(etf):
            continue
        index = product.get("index_code")
        raw_basis = mapping["weights"].get(index)
        if index not in weight_cache:
            weight_cache[index] = _dated_weights(raw_basis, at) if direction_policy else weights(raw_basis, at.date())
        basis = weight_cache[index]
        if basis is None:
            # A catalog entry without weights has no demonstrated relationship
            # to this sector. Keep the coverage gap without inventing a candidate.
            missing_weights += 1
            in_scope += (product.get("rule") or {}).get("scope") == STRATEGY_SCOPE
            if isinstance(index, str):
                missing_indexes.add(index)
            continue
        weight_date, rows, w = basis
        geom = index_cache.get(index)
        if geom is None:
            geom = _index_geometry(rows, w)
            index_cache[index] = geom
        sec_idx = sector_index_cache.get(index)
        if sec_idx is None:
            target_overlap = sorted(geom["w_keys"] & target)
            if not target_overlap:
                sector_index_cache[index] = False
                continue
            member_overlap = sorted(geom["w_keys"] & members) if members else []
            cw_codes = sorted(geom["w_keys"] & target_core)
            exposure_val = sum((w[c] for c in target_overlap), Decimal(0))
            e_sector_val = sum((w[c] for c in member_overlap), Decimal(0)) if members else None
            matched_rows = [dict(code=row["code"], weight=str(w[row["code"]]), core=row["code"] in core)
                            for row in rows if row["code"] in target]
            complete_weights = raw_basis.get("complete") is True
            sec_idx = dict(
                target_overlap=target_overlap,
                E=exposure_val,
                E_sector=e_sector_val,
                Cw=sum((w[c] for c in cw_codes), Decimal(0)),
                Cc=Decimal(len(target_core.intersection(w))) / len(target_core) if target_core else None,
                Hit10=len(target_core.intersection(geom["top10"])),
                core_count=len(target_core),
                matched=matched_rows,
                complete_weights=complete_weights,
                weight_source=raw_basis.get("source"),
            )
            sector_index_cache[index] = sec_idx
        elif sec_idx is False:
            continue
        complete_weights = sec_idx["complete_weights"]
        quote = quotes.get(etf)
        quote_dict = quote if quote is not None else empty_quote
        iopv_val = iopvs.get(etf)
        einfo = _etf_static_info(etf, product, index, quote_dict, market_body, iopv_val, at, direction_policy, etf_cache)
        ref = einfo["ref"]
        win_id, usable, ratios = _usable_stock_window(stock_quotes, at, ref or (at if direction_policy else None), quote_cache)
        q_val, r_est, r_top3 = _window_index_metrics(index, geom, w, win_id, usable, ratios, win_cache)
        sw_key = (index, win_id) if win_id is not None else None
        sw_metrics = sector_win_cache.get(sw_key) if sw_key is not None else None
        if sw_metrics is None:
            if usable and ratios is not None:
                targets_cov = [c for c in sec_idx["target_overlap"] if c in usable]
                tw = sum((w[c] for c in targets_cov), Decimal(0))
                qt = tw / sec_idx["E"] if sec_idx["E"] else None
                u_active = sum((w[c] for c in targets_cov if ratios[c] >= Decimal(".015")), Decimal(0)) / tw if tw else None
            elif usable:
                local_ratios = {
                    c: r for c in sec_idx["target_overlap"]
                    if c in usable and isinstance(usable[c], dict)
                    and (r := number(usable[c].get("return_ratio"))) is not None
                }
                tw = sum((w[c] for c in local_ratios), Decimal(0))
                qt = tw / sec_idx["E"] if sec_idx["E"] else None
                u_active = sum((w[c] for c, r in local_ratios.items() if r >= Decimal(".015")), Decimal(0)) / tw if tw else None
            else:
                qt = Decimal(0) / sec_idx["E"] if sec_idx["E"] else None
                u_active = None
            sw_metrics = (qt, u_active)
            if sw_key is not None:
                sector_win_cache[sw_key] = sw_metrics
        qt, u_active = sw_metrics
        m = dict(
            E=sec_idx["E"], E_sector=sec_idx["E_sector"], Cw=sec_idx["Cw"], Cc=sec_idx["Cc"],
            Hit10=sec_idx["Hit10"], core_count=sec_idx["core_count"],
            M=geom["M"], M_unknown=geom["M_unknown"], Q=q_val, Qt=qt,
            R_top3=r_top3, U_active=u_active, R_est=r_est,
            core_outside_target=core_outside,
        )
        exposure = m["E"] if scope == "event_members" else m["E_sector"]
        threshold = Decimal(".30") if scope == "event_members" else Decimal(".50")
        main_status = "PASS" if m["M"] >= Decimal(".65") else "UNKNOWN" if m["M"]+m["M_unknown"] >= Decimal(".65") else "FAIL"
        checks = {
            "product": dict(einfo["product_check"]),
            "weights": check("PASS" if complete_weights else "UNKNOWN", "COMPLETE_WEIGHTS" if complete_weights else "PARTIAL_WEIGHTS", weight_date.isoformat()),
            "mainboard": check(main_status, "MIN_MAINBOARD_65_PERCENT", m["M"]),
            "exposure": check("PASS" if exposure >= threshold else "FAIL" if complete_weights and (complete_members or scope == "event_members") else "UNKNOWN", "MIN_EXPOSURE", exposure),
            "liquidity": dict(einfo["liq_check"]),
            "aum": dict(einfo["aum_check"]),
        }
        if core_status != "VERIFIED":
            checks["core"] = check("UNKNOWN", "CORE_NOT_RESEARCHED")
        elif len(core) < 2:
            checks["core"] = check("NOT_APPLICABLE", "FEWER_THAN_TWO_VERIFIED_CORES", len(core))
        else:
            checks["core"] = check("PASS" if m["Cw"] >= Decimal(".12") or m["Hit10"] >= 2 else "FAIL",
                                   "CORE_WEIGHT_OR_TOP10", {"Cw":str(m["Cw"]), "Hit10":m["Hit10"]})
        # Geometry is separate from evidence/representative quality.
        static_status = aggregate([checks[key] for key in ("product", "weights", "mainboard", "exposure")])
        result = momentum(quote_dict, m, einfo["stats"], at, iopv=iopv_val)
        result["iopv"] = iopv_val if usable_reading(iopv_val, at) else None
        result["checks"] = {**checks, **result["checks"]}
        known_static_fail = static_status == "FAIL" or checks["liquidity"]["result"] == "FAIL" or checks["aum"]["result"] == "FAIL"
        if known_static_fail:
            status = "REJECTED"
        elif result["execution_status"] == "FAILED" or result["momentum_status"] == "FAIL":
            status = "STATIC_ONLY" if static_status == "PASS" else "PENDING"
        elif (static_status != "PASS" or checks["liquidity"]["result"] == "UNKNOWN"
              or checks["core"]["result"] in ("FAIL", "UNKNOWN") or result["momentum_status"] != "PASS"):
            status = "PENDING"
        else:
            status = "CONFIRMED"
        quality = []
        if (at.date()-weight_date).days > 60:
            quality.append("OLDER_MAPPING")
        quality.extend(row["reason"] for row in checks.values() if row["result"] == "UNKNOWN")
        rejection_reasons = [row["reason"] for row in checks.values() if row["result"] == "FAIL"]
        result.update(etf=etf,index=index,weight_as_of=weight_date.isoformat(),static_status=static_status,
            exposure_basis="COMPLETE" if complete_weights and complete_members else "KNOWN_LOWER_BOUND",
            coverage=dict(known_members=len(members), reported_members=sector.get("reported_count"),
                          known_weight=geom["known_weight"], weights_complete=complete_weights,
                          members_complete=complete_members, weight_source=sec_idx["weight_source"]),
            recommendation_status=status,representative_current=False,quality=quality,rejection_reasons=rejection_reasons,
            metrics={key:str(value) if isinstance(value, Decimal) else value for key,value in m.items()},
            matched=list(sec_idx["matched"]))
        products.append(result)
        if not known_static_fail and static_status == "PASS":
            adv20, adv5 = einfo["adv20"], einfo["adv5"]
            rank=(-adv20 if adv20 is not None else Decimal(0),-adv5 if adv5 is not None else Decimal(0),
                  result["spread"] is None, Decimal(result["spread"]) if result["spread"] is not None else Decimal(0),etf)
            eligible.setdefault(index,[]).append((result,rank,m))
    representatives, static_representatives = [], []
    for index, group in eligible.items():
        group.sort(key=lambda x:x[1])
        static_representatives.append(group[0])
        current=[item for item in group if item[0]["quote_current"] and item[0]["execution_status"] != "FAILED"]
        if current:
            representative=current[0]
            representatives.append(representative)
        for result,_,_ in group:
            result["alternatives"]=[row[0]["etf"] for row in group if row[0]["etf"] != result["etf"]]
    rank=lambda row:(-row[2]["Cw"],-row[2]["Hit10"],-row[2]["E"],-row[2]["M"],str(row[0]["index"]))
    representatives.sort(key=rank)
    static_representatives.sort(key=rank)
    for representative,_,_ in representatives[:3]:
        representative["representative_current"]=True
    return dict(scope_mode=scope,core_status=core_status,core_codes=sorted(core),core_outside_target=core_outside,
                reason=None if complete_members else "SECTOR_MEMBERS_UNAVAILABLE",
                products=products,representatives=[item[0]["etf"] for item in representatives[:3]],
                static_representatives=[item[0]["etf"] for item in static_representatives[:3]],
                coverage_gaps=dict(weights=dict(reason="WEIGHTS_UNVERIFIED", products=missing_weights,
                                                scope_products=in_scope, indexes=len(missing_indexes))),
                evaluation_complete=True,evaluated_products=len(products),evaluation_scope="MAPPED_PRODUCTS")


def evaluate_recommendations_legacy(report_event, mapping, market, *, core_leaders=None, event_members=None,
                                    _direction_policy=False, _timer=None, _index_cache=None,
                                    _win_cache=None, _etf_cache=None):
    """Evaluate the new recommendation version separately from immutable automatic candidates."""
    from .momentum import check, valid_quote
    from time import monotonic
    report = normalize(report_event)
    raw = document(report["raw"])
    at = moment(report["at"])
    explanations, quote_cache, weight_cache = {}, {}, {}
    index_cache = {} if _index_cache is None else _index_cache
    win_cache = {} if _win_cache is None else _win_cache
    etf_cache = {} if _etf_cache is None else _etf_cache
    with localcontext(PRECISION):
        for sid, signal in report["sectors"].items():
            source = raw["sectors"][signal["row"]]
            core_entry = (core_leaders or {}).get(sid) or {}
            codes = core_entry.get("codes", [])
            status = core_entry.get("status", "UNKNOWN")
            stock_quotes = market.body.get("stock_research",{}).get("quotes",{}) if market else {}
            evidence = core_entry.get("evidence") or []
            verified = {row.get("code") for row in evidence if isinstance(row,dict) and row.get("ref")}
            if (status != "VERIFIED" or not isinstance(codes,list) or len(codes)>8
                    or any(not isinstance(code,str) or not STOCK_ID.fullmatch(code) or code not in verified
                           or valid_quote(stock_quotes.get(code),at) is None for code in codes)):
                codes, status = [], "UNKNOWN"
            events = _verified_events((event_members or {}).get(sid),at,set(signal.get("sources",[])))
            t0 = monotonic() if _timer is not None else 0.0
            details = _recommend_sector(mapping,sid,market,at,codes,status,events,quote_cache=quote_cache,
                                        direction_policy=_direction_policy, weight_cache=weight_cache,
                                        index_cache=index_cache, win_cache=win_cache, etf_cache=etf_cache)
            if _timer is not None:
                _timer.add_sub("recommendations", "recommend_sector_seconds", monotonic() - t0)
                _timer.add_sub("recommendations", "recommend_sector_calls", 1)
                _timer.add_sub("recommendations", "product_pair_count", len(details.get("products") or ()))
            positive = signal["phase"] in ("NEW","MAINTAIN","STRENGTHEN")
            details["direction"] = signal["phase"]
            for product in details["products"]:
                product["checks"]["direction"] = check("PASS" if positive else "UNKNOWN",
                    "POSITIVE_DIRECTION" if positive else "DIRECTION_NOT_POSITIVE",signal["phase"])
                if not positive and product["recommendation_status"] == "CONFIRMED":
                    product["recommendation_status"] = "PENDING"
            explanations[sid] = details
    return dict(method=RECOMMENDATION_METHOD,automatic_method=METHOD,mapping_version=mapping["version"],
                market_snapshot=market.snapshot_id if market else None,sectors=explanations,
                mapping_scope=dict(sectors=len(mapping["sectors"]),products=len(mapping["products"]),indexes=len(mapping["weights"])))


MAX_ETF_CHOICES = 3


def _execution_facts(code, product, quote, at, *, market_body=None):
    """Only product identity, actual trading rules and usable prices govern entry."""
    from .inputs import CLOSED_STATUS
    from .momentum import check, valid_quote
    blocked, pending = [], []
    market_body = market_body or {}
    if market_body.get("mode") == "EOD":
        blocked.append("EOD_OBSERVATION_ONLY")
    if market_body.get("trade_date", at.date().isoformat()) != at.date().isoformat():
        pending.append("MARKET_DATE_MISMATCH")
    rule = product.get("rule") if isinstance(product.get("rule"), dict) else {}
    reason = product_entry_reason(product, at) if CODE.fullmatch(code) else "PRODUCT_IDENTITY_INVALID"
    rule_blocks = {"PRODUCT_IDENTITY_INVALID", "PRODUCT_OUTSIDE_SCOPE", "PRODUCT_NOT_LISTED", "SETTLEMENT_RULE_CONFLICT"}
    if reason:
        (blocked if reason in rule_blocks else pending).append(reason)
    try:
        unit = integer(product["trade_unit"])
    except (KeyError, ValueError, TypeError):
        unit = None
        if "TRADE_UNIT_UNVERIFIED" not in pending:
            pending.append("TRADE_UNIT_UNVERIFIED")
    quote = quote if isinstance(quote, dict) else {}
    source = quote.get("source", market_body.get("source"))
    price_quote = {**quote, "price_cny":quote.get("price_cny", quote.get("last"))}
    status = str(quote.get("trading_status", "")).upper()
    if status in CLOSED_STATUS | {"HALTED", "DELISTED"} or quote.get("tradeable") is False:
        blocked.append("TRADING_UNAVAILABLE")
    elif not isinstance(source, str) or not source.strip() or valid_quote(price_quote, at) is None:
        pending.append("USABLE_PRICE_UNAVAILABLE")
    state = "BLOCKED" if blocked else "PENDING" if pending else "READY"
    checks = {
        "product": check("PASS" if verified_product(product, at) else "FAIL" if reason in rule_blocks else "UNKNOWN",
                         _product_rule_reason(product, at) or "VERIFIED_PRODUCT_RULE", rule.get("scope")),
        "trade_unit": check("PASS" if unit else "UNKNOWN", "VERIFIED_TRADE_UNIT", unit),
        "entry_quote": check("FAIL" if "TRADING_UNAVAILABLE" in blocked else
                             "UNKNOWN" if "USABLE_PRICE_UNAVAILABLE" in pending else "PASS",
                             "USABLE_SAME_DAY_PRICE", quote.get("observed_at")),
    }
    for item in checks.values():
        item["effect"] = "EXECUTION"
    return dict(execution_eligibility=state, execution_reasons=blocked + pending,
                execution_checks=checks, trade_unit=unit)


def _fact_rank(item, mapping, held):
    adv20 = number(((item.get("checks") or {}).get("liquidity") or {}).get("value"))
    return (item["etf"] not in held, item.get("execution_eligibility") != "READY",
            -(number(item.get("metrics", {}).get("E")) or Decimal(0)),
            -(adv20 or Decimal(0)), -len(item.get("matched", [])), item["etf"])


def _explicit_relations(mapping, sid, at):
    relations = {}
    for row in mapping.get("sector_index_relations", []):
        if (not isinstance(row, dict) or row.get("sector_id") != sid or row.get("verified") is not True
                or not isinstance(row.get("index_code"), str) or not row["index_code"]
                or not isinstance(row.get("evidence_refs"), list) or not row["evidence_refs"]
                or any(not isinstance(ref, str) or not ref for ref in row["evidence_refs"])):
            continue
        try:
            if moment(row["available_at"]) > at or (row.get("as_of_date") and date.fromisoformat(row["as_of_date"]) > at.date()):
                continue
        except (ValueError, TypeError, KeyError):
            continue
        relations[row["index_code"]] = row
    return relations


def _add_explicit_relations(details, mapping, sid, market, at):
    """A verified dated sector/index link supplies association, never invented weights."""
    from .momentum import check, evaluate as momentum
    relations = _explicit_relations(mapping, sid, at)
    existing = {item["etf"] for item in details["products"]}
    for code, product in research_products(mapping, at).items():
        index = product["index_code"]
        if code in existing or index not in relations:
            continue
        quote = (market.body.get("quotes", {}) if market else {}).get(code) or {}
        stats = {**(product.get("stats") or {}), **(product.get("recommendation_stats") or {})}
        metrics = dict.fromkeys(("E", "E_sector", "M", "M_unknown", "Q", "Qt", "Cw", "Cc", "Hit10",
                                 "R_top3", "U_active", "R_est", "core_count"))
        item = momentum(quote, metrics, stats, at)
        item["checks"].update(weights=check("UNKNOWN", "WEIGHTS_UNVERIFIED"),
                              exposure=check("UNKNOWN", "EXPOSURE_UNAVAILABLE"))
        item.update(etf=code, index=index, weight_as_of=None, static_status="UNKNOWN", matched=[],
                    metrics=metrics, quality=["WEIGHTS_UNVERIFIED"], rejection_reasons=[],
                    association_status="VERIFIED", association_basis="EXPLICIT_INDEX_RELATION",
                    association_evidence=relations[index]["evidence_refs"], exposure_basis="UNAVAILABLE",
                    coverage=dict(known_members=None, reported_members=None, known_weight=None,
                                  weights_complete=False, members_complete=False, weight_source=None))
        details["products"].append(item)
    if relations:
        details["evaluated_products"] = len(details["products"])


def _reference_stats(product, at):
    """Small, dated statistics from existing storage, with no threshold verdicts."""
    from .momentum import history_count

    def group(prefix):
        candidates = [value for value in (product.get("recommendation_stats"), product.get("stats"))
                      if isinstance(value, dict) and any(key.startswith(prefix + "_")
                          or (prefix == "history" and key in ("adv20", "adv5")) for key in value)]
        available = []
        for value in candidates:
            try:
                day = date.fromisoformat(value[prefix + "_as_of"])
                seen = moment(value[prefix + "_available_at"])
                if seen <= at and (day < at.date() if prefix == "history" else day <= at.date()):
                    available.append((day, seen, value))
            except (KeyError, TypeError, ValueError):
                continue
        return max(available, key=lambda row: row[:2])[2] if available else (candidates[0] if candidates else {})

    def fact(stats, key, prefix, days=None):
        observed, available = stats.get(prefix + "_as_of"), stats.get(prefix + "_available_at")
        until, source = stats.get(prefix + "_valid_until"), stats.get(prefix + "_source")
        row = dict(value=None, unit="CNY" if days is None else "CNY/trading_day",
                   as_of_date=observed, available_at=available, valid_until=until,
                   source=source if isinstance(source, str) else None,
                   missing=True, expired=None, age_days=None, status="MISSING")
        if days is not None:
            batches = stats.get("history_batches")
            batches = [value for value in batches if isinstance(value, str)] if isinstance(batches, list) else []
            row.update(covered_days=history_count(stats), required_days=days,
                       source_batches=batches[:4], source_batch_count=len(batches))
        try:
            day = date.fromisoformat(observed)
            seen = moment(available)
        except (TypeError, ValueError):
            if stats:
                row["status"] = "TIMING_UNVERIFIED"
            return row
        if seen > at or (day >= at.date() if days is not None else day > at.date()):
            row["status"] = "NOT_YET_AVAILABLE"
            return row
        row["age_days"] = (at.date() - day).days
        if until is not None:
            try:
                expiry = date.fromisoformat(until)
                if expiry < day:
                    raise ValueError("validity precedes source date")
                row["expired"] = at.date() > expiry
            except (TypeError, ValueError):
                row["status"] = "VALIDITY_UNVERIFIED"
                return row
        value = number(stats.get(key))
        if days is None and stats.get("aum_verified") is not True:
            row["status"] = "UNVERIFIED"
        elif days is not None and history_count(stats) < days:
            row["status"] = "INSUFFICIENT_HISTORY"
        elif value is None or value < 0:
            row["status"] = "MISSING" if stats.get(key) is None else "INVALID"
        else:
            row.update(value=str(value), missing=False, status="EXPIRED" if row["expired"] else "AVAILABLE")
        return row

    aum, history = group("aum"), group("history")
    return dict(effect="REFERENCE", aum_yuan=fact(aum, "aum_yuan", "aum"),
                adv20=fact(history, "adv20", "history", 20), adv5=fact(history, "adv5", "history", 5))


def freeze_pair_facts(mapping, at, sector_ids, policy):
    """Compute the complete associated pair set from one point-in-time mapping."""
    products = research_products(mapping, at)
    indexes = {item["index_code"] for item in products.values()}
    bases = {idx: _dated_weights(mapping.get("weights", {}).get(idx), at) for idx in indexes}
    taxonomy = mapping.get("etf_taxonomy") or {}
    attributed = {(row["sector_id"], row["index_code"]) for row in taxonomy.get("rows", ())
                  if policy.get("taxonomy_version") and taxonomy.get("version") == policy["taxonomy_version"]
                  and row.get("evidence_refs") and moment(row["available_at"]) <= at}
    facts = {}
    for sid in dict.fromkeys(sector_ids):
        members, complete = _formal_members(mapping, sid, at)
        relations = _explicit_relations(mapping, sid, at)
        by_index = {}
        for index, source in bases.items():
            linked = index in relations
            known = source[2] if source else {}
            if not linked and members.isdisjoint(known):
                continue
            raw = mapping.get("weights", {}).get(index) or {}
            proof = raw.get("absolute_weight_proof")
            by_index[index] = evaluate_pair_representativeness(
                members, known, sector_members_complete=complete,
                weights_complete_and_valid=source is not None and raw.get("complete") is True,
                partial_upper_bound_proven=bool(source and isinstance(proof, dict)
                    and proof.get("scope") == "FULL_INDEX_ABSOLUTE"
                    and proof.get("index_code") == index and proof.get("as_of_date") == raw.get("as_of_date")
                    and proof.get("source_ref") and raw.get("available_at")),
                explicit_relation=linked, attributed=(sid, index) in attributed, policy=policy)
            by_index[index].update(explicit_relation=linked, weight_available=source is not None,
                                   weight_complete=source is not None and raw.get("complete") is True,
                                   source_time=raw.get("available_at") if source else relations.get(index, {}).get("available_at"))
        facts[sid] = {
            code: dict(apply_turnover(by_index[p["index_code"]], p.get("observed_turnover"), policy),
                       sector_id=sid, etf=code, index=p["index_code"],
                       policy_mode=policy["policy_mode"], policy_version=policy["policy_version"],
                       parameter_digest=policy["parameter_digest"], mapping_version=policy["mapping_version"],
                       fact_refs=["etf_exposure_" + code.replace(".", "_")]
                       if by_index[p["index_code"]]["known_exposure"] is not None else [])
            for code, p in products.items() if p["index_code"] in by_index
        }
    return facts


def prepare_etf_facts(mapping, market, at, sector_ids, *, held_codes=(), limit=8, representation=None):
    """Bounded shared facts for AI selection via two-stage lightweight prescreen + shortlist detail."""
    if type(limit) is not int or not 1 <= limit <= 32:
        raise ValueError("invalid ETF facts limit")
    at = moment(at) if isinstance(at, str) else at
    if representation is None:
        from .etf_representativeness import freeze_policy
        representation = freeze_pair_facts(mapping, at, sector_ids, freeze_policy(mapping, at))
    from .momentum import check, evaluate as momentum, history_ready, history_count
    from .findesk_iopv import usable_reading
    held = set(held_codes)
    market_body = market.body if market else None
    quotes = market_body.get("quotes", {}) if market_body else {}
    research = market_body.get("stock_research", {}) if market_body else {}
    stock_quotes = research.get("quotes", {})
    iopvs = market_body.get("iopv", {}).get("readings", {}) if market_body else {}
    all_products = sorted(
        (code, prod) for code, prod in (mapping.get("products") or {}).items()
        if isinstance(prod, dict) and CODE.fullmatch(code)
    )
    research_prods = research_products(mapping, at)
    result, quote_cache, weight_cache, index_cache, win_cache, etf_cache = {}, {}, {}, {}, {}, {}
    empty_quote = {}
    sectors_map = mapping.get("sectors") or {}
    weights_map = mapping.get("weights") or {}
    products_map = mapping.get("products") or {}
    for sid in dict.fromkeys(sector_ids):
        members, complete_members = _formal_members(mapping, sid, at)
        sector = sectors_map.get(sid) or {}
        pairs = representation.get(sid, {})
        relations = _explicit_relations(mapping, sid, at)
        missing_weights, in_scope, missing_indexes = 0, 0, set()
        sector_index_cache = {}
        entries = []
        seen_codes = set()
        # Stage 1: lightweight exact rank key for every associated ETF (weighted + explicit).
        if members:
            for etf, product in all_products:
                index = product.get("index_code")
                raw_basis = weights_map.get(index)
                if index not in weight_cache:
                    weight_cache[index] = _dated_weights(raw_basis, at)
                basis = weight_cache[index]
                if basis is None:
                    missing_weights += 1
                    in_scope += (product.get("rule") or {}).get("scope") == STRATEGY_SCOPE
                    if isinstance(index, str):
                        missing_indexes.add(index)
                    continue
                weight_date, rows, w = basis
                geom = index_cache.get(index)
                if geom is None:
                    geom = _index_geometry(rows, w)
                    index_cache[index] = geom
                sec_idx = sector_index_cache.get(index)
                if sec_idx is None:
                    overlap = sorted(geom["w_keys"] & members)
                    if not overlap:
                        sector_index_cache[index] = False
                        continue
                    e_val = sum((w[c] for c in overlap), Decimal(0))
                    e_rank = number(str(e_val)) or Decimal(0)
                    sec_idx = (overlap, e_val, e_rank, len(overlap), raw_basis.get("complete") is True, raw_basis.get("source"))
                    sector_index_cache[index] = sec_idx
                elif sec_idx is False:
                    continue
                overlap, e_val, e_rank, matched_len, complete_weights, weight_source = sec_idx
                quote_dict = quotes.get(etf) or empty_quote
                einfo = _etf_static_info(etf, product, index, quote_dict, market_body, iopvs.get(etf), at, True, etf_cache)
                exec_facts = einfo["exec_facts"]
                adv_rank = (number(str(einfo["adv20"])) if einfo["adv20"] is not None else None) or Decimal(0)
                rank_key = (etf not in held, exec_facts["execution_eligibility"] != "READY",
                            -e_rank, -adv_rank, -matched_len, etf)
                entries.append((rank_key, etf, index, False, (weight_date, rows, w, geom, overlap, e_val, complete_weights, weight_source, einfo)))
                seen_codes.add(etf)
        if relations:
            for code, product in sorted(research_prods.items()):
                index = product["index_code"]
                if code in seen_codes or index not in relations:
                    continue
                quote_dict = quotes.get(code) or empty_quote
                einfo = _etf_static_info(code, product, index, quote_dict, market_body, iopvs.get(code), at, True, etf_cache)
                exec_facts = einfo["exec_facts"]
                rank_key = (code not in held, exec_facts["execution_eligibility"] != "READY",
                            Decimal(0), Decimal(0), 0, code)
                entries.append((rank_key, code, index, True, (relations[index], einfo)))
                seen_codes.add(code)
        entries.sort(key=lambda row: row[0])
        # Stage 2: run identical admission limits first, then compute full details for shortlist only.
        chosen, observations = [], []
        indexes, ready_indexes = set(), set()
        held_count = sum(row[1] in held for row in entries)
        for _, etf, index, is_explicit, payload in entries:
            pair = pairs.get(etf)
            rejected = not (pair and pair["entry_allowed"])
            if rejected and (not pair or (len(observations) >= limit and etf not in held)):
                continue
            exec_facts = (payload[1] if is_explicit else payload[8])["exec_facts"]
            ready_alternative = exec_facts["execution_eligibility"] == "READY" and index not in ready_indexes
            if not rejected and etf not in held and (len(chosen) >= max(limit, held_count)
                    or (index in indexes and not ready_alternative)):
                continue
            product = products_map[etf]
            quote_dict = quotes.get(etf) or empty_quote
            execution = {key: exec_facts[key] for key in ("execution_eligibility", "execution_reasons", "execution_checks", "trade_unit")}
            if is_explicit:
                rel, einfo = payload
                metrics = dict.fromkeys(("E", "E_sector", "M", "M_unknown", "Q", "Qt", "Cw", "Cc", "Hit10",
                                         "R_top3", "U_active", "R_est", "core_count"))
                item = momentum(quote_dict, metrics, einfo["stats"], at)
                item.update(weight_as_of=None, exposure_basis="UNAVAILABLE",
                            association_basis="EXPLICIT_INDEX_RELATION",
                            association_evidence=rel["evidence_refs"],
                            matched_count=0, matched=[], metrics=metrics,
                            coverage=dict(known_members=None, reported_members=None, known_weight=None,
                                          weights_complete=False, members_complete=False, weight_source=None))
            else:
                weight_date, rows, w, geom, overlap, e_val, complete_weights, weight_source, einfo = payload
                win_id, usable, ratios = _usable_stock_window(stock_quotes, at, einfo["ref"] or at, quote_cache)
                q_val, r_est, r_top3 = _window_index_metrics(index, geom, w, win_id, usable, ratios, win_cache)
                if usable and ratios is not None:
                    targets_cov = [c for c in overlap if c in usable]
                    tw = sum((w[c] for c in targets_cov), Decimal(0))
                    qt = tw / e_val if e_val else None
                    u_active = sum((w[c] for c in targets_cov if ratios[c] >= Decimal(".015")), Decimal(0)) / tw if tw else None
                elif usable:
                    local_ratios = {
                        c: r for c in overlap
                        if c in usable and isinstance(usable[c], dict)
                        and (r := number(usable[c].get("return_ratio"))) is not None
                    }
                    tw = sum((w[c] for c in local_ratios), Decimal(0))
                    qt = tw / e_val if e_val else None
                    u_active = sum((w[c] for c, r in local_ratios.items() if r >= Decimal(".015")), Decimal(0)) / tw if tw else None
                else:
                    qt = Decimal(0) / e_val if e_val else None
                    u_active = None
                m = dict(E=e_val, E_sector=e_val, Cw=Decimal(0), Cc=None, Hit10=0, core_count=0,
                         M=geom["M"], M_unknown=geom["M_unknown"], Q=q_val, Qt=qt,
                         R_top3=r_top3, U_active=u_active, R_est=r_est, core_outside_target=[])
                matched_rows = [dict(code=row["code"], weight=str(w[row["code"]]), core=False)
                                for row in rows if row["code"] in members]
                item = dict(weight_as_of=weight_date.isoformat(),
                            exposure_basis="COMPLETE" if complete_weights and complete_members else "KNOWN_LOWER_BOUND",
                            association_basis="WEIGHTED_MEMBERS",
                            association_evidence=[],
                            matched_count=len(matched_rows), matched=matched_rows[:8],
                            metrics={k: str(v) if isinstance(v, Decimal) else v for k, v in m.items()},
                            coverage=dict(known_members=len(members), reported_members=sector.get("reported_count"),
                                          known_weight=geom["known_weight"], weights_complete=complete_weights,
                                          members_complete=complete_members, weight_source=weight_source))
            option = dict(etf=etf, name=product.get("name"), index=index,
                weight_as_of=item["weight_as_of"], association_status="VERIFIED",
                association_basis=item["association_basis"],
                association_evidence=item["association_evidence"], exposure_basis=item["exposure_basis"],
                metrics=item["metrics"], coverage=item["coverage"], reference_stats=_reference_stats(product, at),
                matched_count=item["matched_count"],
                matched=item["matched"], held=etf in held,
                quote=dict(price_cny=quote_dict.get("price_cny", quote_dict.get("last")), observed_at=quote_dict.get("observed_at"),
                           source=quote_dict.get("source", market_body.get("source") if market_body else None),
                           trading_status=quote_dict.get("trading_status")),
                rule=dict(scope=(product.get("rule") or {}).get("scope"),
                          verified=verified_product(product, at),
                          review_required=(product.get("rule") or {}).get("review_required") is True,
                          settlement_cycle=product_settlement(product.get("rule") or {}),
                          price_limit_ratio=(product.get("rule") or {}).get("price_limit_ratio")),
                **execution)
            if pair is not None:
                option.update(
                    representativeness=pair,
                    exposure_basis=pair.get("exposure_basis", option["exposure_basis"]),
                    matched_count=pair.get("matched_count", option["matched_count"]),
                )
            if rejected:
                observations.append(option)
                continue
            chosen.append(option)
            indexes.add(index)
            if exec_facts["execution_eligibility"] == "READY":
                ready_indexes.add(index)
        gaps = (dict(weights=dict(reason="WEIGHTS_UNVERIFIED", products=missing_weights,
                                  scope_products=in_scope, indexes=len(missing_indexes)))
                if members else {})
        result[sid] = dict(products=chosen,
                           coverage_gaps=gaps,
                           reason=None if complete_members else "SECTOR_MEMBERS_UNAVAILABLE",
                           associated_products=len(entries),
                           omitted_products=max(0, len(entries)-len(chosen)), method=V3_METHOD,
                           mapping_version=mapping.get("version"),
                           observation_products=observations,
                           omitted_count=max(0, len(pairs)-len(observations)-len(chosen)))
    return result


def evaluate_recommendations(report_event, mapping, market, *, core_leaders=None, event_members=None,
                             etf_choices=None, representation=None, selection_audit=None, timer=None):
    """One direction-first result for notification, workbench and new signal entries."""
    from time import monotonic
    report = normalize(report_event)
    at = moment(report["at"])
    index_cache, win_cache, etf_cache = {}, {}, {}
    result = evaluate_recommendations_legacy(report_event, mapping, market, core_leaders=core_leaders,
                                            event_members=event_members, _direction_policy=True, _timer=timer,
                                            _index_cache=index_cache, _win_cache=win_cache, _etf_cache=etf_cache)
    if representation is None:
        from .etf_representativeness import freeze_policy
        representation = freeze_pair_facts(mapping, at, result["sectors"], freeze_policy(mapping, at))
    result.update(method=V3_METHOD, automatic_method=V3_METHOD)
    all_choices = etf_choices if isinstance(etf_choices, dict) else {}
    market_body = market.body if market else None
    quotes = market_body.get("quotes", {}) if market_body else {}
    iopvs = market_body.get("iopv", {}).get("readings", {}) if market_body else {}
    weight_cache = {}
    quote_cache = {}
    for sid, details in result["sectors"].items():
        pairs = representation.get(sid, {})
        if details["scope_mode"] != "sector_members":
            already = {item["etf"] for item in details["products"]}
            t0 = monotonic() if timer is not None else 0.0
            formal = _recommend_sector(mapping, sid, market, at, [], "UNKNOWN", set(), quote_cache=quote_cache,
                                       direction_policy=True, weight_cache=weight_cache, index_cache=index_cache,
                                       win_cache=win_cache, etf_cache=etf_cache)
            if timer is not None:
                timer.add_sub("recommendations", "non_sector_members_seconds", monotonic() - t0)
                timer.add_sub("recommendations", "non_sector_members_calls", 1)
            details["products"].extend(item for item in formal["products"]
                                       if item["etf"] in pairs and item["etf"] not in already)
        _add_explicit_relations(details, mapping, sid, market, at)
        products = {item["etf"]: item for item in details["products"]}
        te = monotonic() if timer is not None else 0.0
        for code, item in products.items():
            prod = mapping["products"][code]
            quote = quotes.get(code) or {}
            einfo = etf_cache.get((code, item.get("index"), id(prod), id(quote), id(market_body), id(iopvs.get(code)), at, True))
            if einfo is not None:
                item.update(einfo["exec_facts"])
            else:
                item.update(_execution_facts(code, prod, quote, at, market_body=market_body))
        if timer is not None:
            timer.add_sub("recommendations", "execution_facts_seconds", monotonic() - te)
        requested = all_choices.get(sid)
        valid_selection = (isinstance(requested, list) and len(requested) <= MAX_ETF_CHOICES
            and all(isinstance(code, str) and code in products for code in requested)
            and len(set(requested)) == len(requested))
        if valid_selection:
            requested = [code for code in requested if pairs.get(code, {}).get("entry_allowed") is True]
        selected, indexes = [], set()
        if valid_selection:
            ordered = sorted(requested, key=lambda code:(products[code]["execution_eligibility"] != "READY", requested.index(code)))
            for code in ordered:
                index = products[code]["index"]
                if index not in indexes:
                    selected.append(code)
                    indexes.add(index)
            selected.sort(key=requested.index)
        details["selection_status"] = "CONFIRMED" if valid_selection else "UNCONFIRMED"
        details["selection_reasons"] = [] if valid_selection else ["ETF_SELECTION_UNCONFIRMED"]
        if selection_audit and sid in selection_audit:
            details["selection_audit"] = selection_audit[sid]
        details["requested_choices"] = list(requested) if valid_selection else []
        details["selection_duplicates"] = [code for code in requested if code not in selected] if valid_selection else []
        details["representatives"] = selected
        details["direction_state"] = report["sectors"][sid]["state"]
        positive = details["direction_state"] == "UP"
        static, static_indexes = [], set()
        for item in sorted(products.values(), key=lambda row: _fact_rank(row, mapping, set(selected))):
            code = item["etf"]
            pair = pairs.get(code)
            if pair is not None:
                item["representativeness"] = pair
            if (pair and pair["entry_allowed"]) and item["index"] not in static_indexes and len(static) < MAX_ETF_CHOICES:
                static.append(code)
                static_indexes.add(item["index"])
            item["reference_static_status"] = item["static_status"]
            item["reference_execution_status"] = item["execution_status"]
            for check in item["checks"].values():
                check.update(required=False, effect="REFERENCE")
            execution = {key:item[key] for key in ("execution_eligibility", "execution_reasons", "execution_checks", "trade_unit")}
            item["checks"].update(execution["execution_checks"])
            item["association_status"] = "VERIFIED"
            item.setdefault("association_basis", "WEIGHTED_MEMBERS")
            item["static_status"] = "PASS"
            item["ai_selected"] = code in selected
            item["selection_basis"] = "AI_CHOICE" if code in selected else "ASSOCIATION_OBSERVATION"
            eligible = execution["execution_eligibility"]
            item["execution_status"] = {"READY":"COMPLETE", "PENDING":"PARTIAL", "BLOCKED":"FAILED"}[eligible]
            item["rejection_reasons"] = execution["execution_reasons"] if eligible == "BLOCKED" else []
            item["reference_reasons"] = [row["reason"] for row in item["checks"].values()
                                         if row.get("effect") == "REFERENCE" and row["result"] in ("FAIL", "UNKNOWN")]
            item["quality"] = list(dict.fromkeys(item.get("quality", []) + execution["execution_reasons"]
                                                + item["reference_reasons"]))
            item["recommendation_status"] = ("OBSERVE" if code not in selected or not positive else
                "CONFIRMED" if eligible == "READY" else "REJECTED" if eligible == "BLOCKED" else "PENDING")
            item["representative_current"] = code in selected and positive and eligible == "READY"
        details["static_representatives"] = static
    _global_index_representatives(result)
    result["candidates"] = recommendation_candidates(result)
    return result


def _global_index_representatives(result):
    """Choose only among explicit executable choices; keep each sector's own intent."""
    groups = {}
    for sid, details in result["sectors"].items():
        ranks = {code:rank for rank, code in enumerate(details["representatives"], 1)}
        for item in details["products"]:
            if item["recommendation_status"] == "CONFIRMED":
                adv20 = number((item["checks"].get("liquidity") or {}).get("value")) or Decimal(0)
                groups.setdefault(item["index"], []).append((ranks[item["etf"]], -adv20, item["etf"], sid, item))
    for rows in groups.values():
        winner = min(rows, key=lambda row:row[:3])[2]
        source_sectors = sorted({sid for _, _, code, sid, _ in rows if code == winner})
        for _, _, code, _, item in rows:
            if code != winner:
                item.update(recommendation_status="OBSERVE", representative_current=False,
                            same_index_alternative=winner,
                            selection_basis="AI_CHOICE_SAME_INDEX_ALTERNATIVE")
            else:
                item["selected_source_sectors"] = source_sectors


def recommendation_candidates(result):
    """Project the same selected facts into the existing signal candidate contract."""
    candidates = []
    for sid, details in result.get("sectors", {}).items():
        products = {item["etf"]: item for item in details.get("products", [])}
        for rank, code in enumerate(details.get("representatives", []), 1):
            item = products.get(code, {})
            if (details.get("selection_status") == "CONFIRMED" and item.get("ai_selected") is True
                    and item.get("association_status") == "VERIFIED"
                    and item.get("recommendation_status") == "CONFIRMED"
                    and item.get("execution_eligibility") == "READY"):
                candidates.append(dict(etf=code, sector_id=sid, rank=rank, mapping_ref=result["mapping_version"]))
    return candidates


COMPACT_NON_ADMITTED_PRODUCT_KEYS = (
    "etf", "index", "recommendation_status", "static_status",
    "reference_static_status", "execution_status", "reference_execution_status",
    "execution_eligibility", "ai_selected", "representative_current",
    "association_status", "association_basis", "selection_basis",
    "rejection_reasons", "execution_reasons", "representativeness",
    "same_index_alternative", "selected_source_sectors",
    "quote_current", "weight_as_of", "exposure_basis",
)


def compact_recommendations_for_storage(recommendations):
    """Preserve full detail for admitted/selected ETFs; slim strictly non-admitted OBSERVE entries."""
    if not isinstance(recommendations, dict):
        return recommendations
    sectors = recommendations.get("sectors")
    if not isinstance(sectors, dict):
        return recommendations
    compact_sectors = {}
    for sid, details in sectors.items():
        if not isinstance(details, dict) or not isinstance(details.get("products"), list):
            compact_sectors[sid] = details
            continue
        keep_full = (
            set(details.get("representatives") or ())
            | set(details.get("static_representatives") or ())
            | set(details.get("requested_choices") or ())
        )
        slim_products = []
        for item in details["products"]:
            if not isinstance(item, dict):
                slim_products.append(item)
                continue
            pair = item.get("representativeness")
            if (
                item.get("ai_selected") is True
                or item.get("etf") in keep_full
                or item.get("recommendation_status") != "OBSERVE"
                or not isinstance(pair, dict)
                or pair.get("entry_allowed") is not False
            ):
                slim_products.append(item)
                continue
            slim = {k: item[k] for k in COMPACT_NON_ADMITTED_PRODUCT_KEYS if k in item}
            metrics = item.get("metrics")
            if isinstance(metrics, dict) and "E" in metrics:
                slim["metrics"] = {"E": metrics["E"]}
            slim_products.append(slim)
        compact_sectors[sid] = {**details, "products": slim_products}
    return {**recommendations, "sectors": compact_sectors}
