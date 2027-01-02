"""Project bounded market evidence from committed data. No provider calls."""
from decimal import Decimal

from ..simulator import moment
from .compact_research import _quote_fields, _penetration_fields, _stock_returns
from .etf_representativeness import freeze_policy
from .etf_statistics import overlay_mapping
from .etf_support_facts import attach_static_support
from .inputs import SharedMarket
from .maintenance_store import live_mapping
from .market_snapshots import LIVE_ETFS, MARKET, read_snapshot
from .momentum import MAX_SKEW_SECONDS
from .penetration import freeze_pair_facts, prepare_etf_facts, _formal_members, _dated_weights
from .reference_runtime import runtime_calendar
from .forecast_contract import ENUMS
from .stock_research import for_sector


def focus_rows(items, exit_only, account):
    positions = account.get("positions") or {}
    held = {p.get("sector") for p in positions.values()}
    pending = {(o.get("candidate") or {}).get("sector") or positions.get(o.get("etf"), {}).get("sector")
               for o in account.get("orders", []) if o.get("state") == "PENDING"}
    groups = {}
    for row in items:
        sid = row["sector_id"]
        must = row.get("category") == "MUST_KEEP"
        weak = row.get("data_state") == "WEAKENING"
        if exit_only:
            if not (must or weak):
                continue
            tier = 0 if sid in held else 1 if sid in pending else 2 if must and weak else 3 if must else 4
        elif must or row.get("category") in ("FORMAL_DISCOVERY", "SLOPE_WATCH"):
            tier = 0
        else:
            continue
        groups.setdefault(sid, (tier, row))
    ranked = sorted(groups.values(), key=lambda pair: pair[0])
    return [dict(row) for _, row in ranked[:30]], {
        "tiers": {r["sector_id"]: tier for tier, r in ranked},
        "omitted": [r["sector_id"] for _, r in ranked[30:]],
        "account_missing": not bool(account),
        "capacity_alert": exit_only and any(t <= 1 for t, _ in ranked[30:])}


def aligned(row, scan_at, cutoff):
    if not row.get("observed_at"):
        return "NO_QUOTE"
    at = moment(row["observed_at"])
    if at.date() != cutoff.date() or not 0 <= (cutoff - at).total_seconds() <= MAX_SKEW_SECONDS:
        return "QUOTE_STALE"
    if not 0 <= (cutoff - scan_at).total_seconds() <= MAX_SKEW_SECONDS or abs(
            (at - scan_at).total_seconds()) > MAX_SKEW_SECONDS:
        return "QUOTE_TIME_UNALIGNED"
    return "OK"


def enrich(queue, conn, ctx, scan, cutoff, *, snapshot=None):
    ledger = queue.ledger
    exit_only = ctx["slot"] == "14:50"
    account = None
    if exit_only and conn.execute("SELECT to_regclass('v22_accounts')").fetchone()[0]:
        account = conn.execute("SELECT body FROM v22_accounts WHERE ns=%s", (ledger.ns,)).fetchone()
    from .light_rounds import _decode
    focus, audit = focus_rows((scan or {}).get("items", []), exit_only, _decode(account[0]) if account else {})
    if exit_only:
        allowed = {r["sector_id"] for r in focus}
        ctx["diff_summary"] = {k: [i for i in ids if i in allowed] for k, ids in ctx.get("diff_summary", {}).items()}
    ctx.update(schema_version="light-observation-v2", input_cutoff=cutoff.isoformat(),
               focus_sectors=focus, products={}, enums=ENUMS, _audit=audit)
    ctx["instructions"] += (" 按 enums 输出全部枚举字段及 sector_id、signal_note、has_tradeable_etf、watch_etf、"
                            "evidence_refs。引用本板块 ref，选产品时同时引用 ready 的配对 ref。无报价或未选择时"
                            " tracking=UNKNOWN。未选时 etf_direction=UNKNOWN。期限从提交后首个可用行情按交易分钟推进，"
                            "跳过午休、周末及休市，14:50 的 M15/M30/M60 跨入下一交易日。")
    for i, row in enumerate(focus):
        row.pop("reasons", None)
        row.update(ref=f"B{i}", pairs=[], has_tradeable_etf=None, missing_reason="NO_MAPPING")
    if not focus:
        audit["gap"] = "NO_SCAN" if not scan else "NO_FOCUS"
        return
    if not scan.get("mapping_version"):
        return
    mapping = live_mapping(ledger, getattr(queue.args, "mapping", None), cutoff)
    if not mapping or mapping.get("version") != scan["mapping_version"]:
        return
    days = runtime_calendar(ledger, queue.calendar, cutoff)
    mapping = overlay_mapping(ledger, mapping, days, cutoff)
    raw = snapshot if snapshot is not None else (read_snapshot(conn, ledger.ns, LIVE_ETFS) or {})
    if (raw.get("trade_date") != ctx["trade_date"] or not raw.get("received_at")
            or moment(raw["received_at"]) > cutoff):
        raw = {}
    source = moment(scan["source_at"])
    quotes = {c: q for c, q in raw.get("quotes", {}).items() if aligned(q, source, cutoff) == "OK"}
    body = dict(raw, quotes=quotes, trade_date=ctx["trade_date"])
    market = SharedMarket(body, cutoff.isoformat(), 0, raw.get("snapshot_id"))
    policy = freeze_policy(mapping, cutoff, require_candidate_pool=True)
    ids = [r["sector_id"] for r in focus]
    facts = freeze_pair_facts(mapping, cutoff, ids, policy)
    options = prepare_etf_facts(mapping, market, cutoff, ids, representation=facts)
    if policy.get("taxonomy_version"):
        attach_static_support(options, mapping, facts, policy)
    ctx.update(mapping_version=mapping["version"], policy_version=policy["policy_version"],
               snapshot_id=market.snapshot_id, scan_source_at=scan["source_at"],
               received_at=raw.get("received_at"),units=dict(returns="ratio",amount="CNY"))
    saved = read_snapshot(conn, ledger.ns, MARKET) or {}
    stock_slot = (saved.get("stock_research") or {}).get("round_slot")
    returns = _stock_returns(saved, stock_slot, cutoff) if (stock_slot and saved.get("received_at")
        and saved.get("trade_date")==ctx["trade_date"] and moment(saved["received_at"]) <= cutoff) else {}
    stocks = SharedMarket(saved, cutoff.isoformat(), 0, saved.get("snapshot_id")) if returns else None
    for i, row in enumerate(focus):
        sid = row["sector_id"]
        opt = options.get(sid, {})
        members, complete = _formal_members(mapping, sid, cutoff)
        active = {s["code"] for s in for_sector(stocks,sid,stock_slot,cutoff)} if stocks else set()
        if opt.get("support_facts"):
            row["support"] = [{k:f[k] for k in ("etf","family_id","branch_count")} for f in opt["support_facts"]]
        weights_gap = (opt.get("coverage_gaps") or {}).get("weights",{})
        if weights_gap.get("products"):
            row["missing_weights"] = weights_gap["products"]
        for j, product in enumerate(opt.get("products", ())):
            code = product["etf"]
            quote = raw.get("quotes", {}).get(code, {})
            quality = aligned(quote, source, cutoff)
            change = _quote_fields(quotes.get(code, {}), cutoff, ctx["trade_date"], "tickflow")["etf_pct_chg"]
            if quality == "OK" and change is None:
                quality = "NO_RETURN"
            rep = product.get("representativeness") or {}
            ctx["products"][code] = dict(name=product.get("name"), index=product["index"],
                observed_at=quote.get("observed_at"), etf_pct_chg=change, quality=quality,
                amount_cny=quotes.get(code,{}).get("amount_cny"),
                observed_turnover=rep.get("observed_turnover", product.get("observed_turnover")))
            pair = {k: product.get(k) for k in ("etf", "association_basis", "weight_as_of",
                                                "matched_count", "exposure_basis")}
            pair.update(ref=f"P{i}.{j}", known_exposure=rep.get("known_exposure"),
                        exposure_tier=rep.get("exposure_tier"), tracking_gap=None,
                        max_possible_exposure=rep.get("max_possible_exposure"),
                        ready=not policy["parameters"].get("entry_block") and product.get("execution_eligibility") == "READY" and quality == "OK",
                        reasons=product.get("execution_reasons", []))
            weights = mapping.get("weights", {}).get(product["index"]) or {}
            basis = _dated_weights(weights, cutoff)
            pair.update(_penetration_fields(basis[2] if basis else {}, bool(basis and weights.get("complete")),
                                            members, complete, returns, active, rep))
            if not returns:
                pair["missing_reason"] = "STOCK_QUOTES_NOT_COLLECTED"
            if change is not None and row.get("return_ratio") is not None:
                pair["tracking_gap"] = str(Decimal(change) - Decimal(row["return_ratio"]))
            row["pairs"].append(pair)
        row["blocked_count"] = len(opt.get("observation_products", []))
        row["blocked_reasons"] = sorted({r for p in opt.get("observation_products", [])
                                         for r in (p.get("representativeness") or {}).get("reason_codes", [])})
        ready = any(p["ready"] for p in row["pairs"])
        unknown = opt.get("reason") or row.get("missing_weights") or not quotes or any(
            ctx["products"][p["etf"]]["quality"] != "OK" for p in row["pairs"])
        row.update(has_tradeable_etf=True if ready else None if unknown else False,
                   missing_reason=None if ready else opt.get("reason") or
                   ("NO_ALIGNED_QUOTE" if unknown else "NO_ELIGIBLE_PRODUCT"))
