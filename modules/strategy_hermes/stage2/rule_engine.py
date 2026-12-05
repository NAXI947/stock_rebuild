"""Shadow rule engine ``rule-engine-v1`` (news plan P3): a program-only buy-order draft per committed round.

Computed after the close from the same frozen round inputs the AI saw, plus the latest news-heat snapshot
published before the report. Results are stored as ``candidate_scores`` rows with engine ``RULE`` and
labelled like the AI rows. Nothing here reaches publication, orders or exits: it is a comparison only.
"""
from decimal import Decimal, InvalidOperation
import json
import math

from ..simulator import moment
from . import candidate_outcomes as co

ENGINE = "RULE"
VERSION = "rule-engine-v1"
ENTRY_STATES = ("NEW", "STRENGTHEN")
WEIGHTS = dict(sector=0.30, news=0.20, carrier=0.25, liquidity=0.15, t1=0.10)
PARAMS = dict(change_step="0.005", new_top_share="0.20", new_up_ratio="0.55", strengthen_up_ratio="0.50",
              min_coverage="0.6", event_top="max(3, 10% of sectors)", retreat_neg="4", tie_points="5", max_etfs=3,
              overextended_gap="0.01", limit_share="0.6", weights=WEIGHTS)


def num(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        result = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    return float(result) if result.is_finite() else None


def percentile(value, values):
    """Share of values below, counting ties as half; 0..1."""
    if value is None or not values:
        return None
    below = sum(1 for item in values if item < value)
    equal = sum(1 for item in values if item == value)
    return (below + 0.5 * equal) / len(values)


def sector_facts(info):
    facts = info.get("facts") or {}
    breadth = facts.get("breadth") or {}
    r, c = num(facts.get("board_return_ratio")), num(facts.get("board_return_change_ratio"))
    # The first round of a day has no same-day comparison; its change since the last close is the return itself.
    return dict(r=r, c=c if c is not None else r, c_basis="ROUND" if c is not None else "SINCE_CLOSE",
                u=num(breadth.get("up_ratio")), median=num(breadth.get("median_return")),
                coverage=num(breadth.get("coverage")), prior_active=bool(info.get("prior_active")))


def classify(fx, rank_share, heat):
    """Program sector state; the order of the checks follows the plan's F4 table."""
    pos, neg, event = (heat or {}).get("pos") or 0.0, (heat or {}).get("neg") or 0.0, (heat or {}).get("event")
    if fx["r"] is None:
        return "NOT_COVERED"
    if fx["coverage"] is not None and fx["coverage"] < 0.6:
        return "UNKNOWN"
    if not fx["prior_active"]:
        if event and pos > 0 and (fx["r"] <= 0 or (fx["u"] or 0) < 0.5):
            return "EVENT_ONLY"
        if rank_share is not None and rank_share <= 0.20 and (fx["u"] or 0) >= 0.55 and fx["r"] > 0 \
                and (fx["median"] is None or fx["median"] >= 0):
            return "NEW"
        return "UNKNOWN"
    if neg > pos and neg >= 4 and fx["r"] < 0 and (fx["median"] or 0) < 0:
        return "RETREAT"
    if fx["c"] <= -0.005 or (fx["r"] > 0 and fx["median"] is not None and fx["median"] < 0):
        return "WEAKEN"
    if fx["c"] >= 0.005 and (fx["u"] or 0) >= 0.5 and (fx["median"] is None or fx["median"] >= 0):
        return "STRENGTHEN"
    return "MAINTAIN"


def etf_parts(product, fx):
    quote = product.get("quote") or {}
    pct, matched = num(quote.get("etf_pct_chg")), num(product.get("matched_weighted_ret"))
    exposure = num((product.get("representativeness") or {}).get("known_exposure")) or 0.0
    rising = num(product.get("rising_exposure_share"))
    limit = num((product.get("rule") or {}).get("price_limit_ratio")) or 0.1
    gap = abs(pct - matched) if pct is not None and matched is not None else None
    carrier = 100 * (0.4 * min(1.0, max(0.0, exposure)) + 0.4 * min(1.0, max(0.0, rising or 0.0))
                     + 0.2 * (max(0.0, 1 - gap / 0.02) if gap is not None else 0.0))
    t1 = 100 * min(1.0, max(0.0, 1 - max(0.0, pct or 0.0) / (0.6 * limit)))
    penalty = 0.0
    if pct is not None and matched is not None and pct - matched > 0.01:
        penalty = 15.0
    if pct is not None and pct >= 0.6 * limit:
        penalty = 30.0
    divergent = matched is not None and fx["r"] is not None and fx["r"] * matched < 0
    weak = rising is not None and rising < 0.5
    flag = "CARRIER_DIVERGENT" if divergent else "CARRIER_BREADTH_LOW" if weak else None
    return dict(carrier=round(carrier, 2), t1=round(t1, 2), penalty=penalty, flag=flag,
                amount=num((product.get("observed_turnover") or {}).get("mean_amount_cny")))


def draft(sectors, heat):
    """States, ETF scores and the rule buy order for one round. ``heat``: sector_id -> dict(pos, neg, change)."""
    facts = {sid: sector_facts(info or {}) for sid, info in sectors.items()}
    covered = [fx["r"] for fx in facts.values() if fx["r"] is not None]
    ranked = sorted(covered, reverse=True)
    changes = [fx["c"] for fx in facts.values() if fx["c"] is not None]
    ups = [fx["u"] for fx in facts.values() if fx["u"] is not None]
    positives = sorted((row["pos"] for row in heat.values() if row.get("pos", 0) > 0), reverse=True)
    states, scored = {}, []
    for sid, fx in facts.items():
        share = (ranked.index(fx["r"]) + 1) / len(ranked) if fx["r"] is not None and ranked else None
        row = heat.get(sid) or {}
        # News-led: among the top 10% by positive heat, and never fewer than the top 3.
        event = row.get("pos", 0) > 0 and positives.index(row["pos"]) < max(3, math.ceil(0.1 * len(facts)))
        states[sid] = classify(fx, share, dict(row, event=event))
    amounts = []
    for sid, info in sectors.items():
        if states[sid] in ENTRY_STATES:
            for product in (info or {}).get("products") or []:
                if isinstance(product, dict) and product.get("execution_eligibility") == "READY":
                    parts = etf_parts(product, facts[sid])
                    scored.append((sid, product, parts))
                    if parts["amount"] is not None:
                        amounts.append(parts["amount"])
    rows = []
    for sid, product, parts in scored:
        fx, news = facts[sid], heat.get(sid) or {}
        pieces = [percentile(fx["r"], covered), percentile(fx["c"], changes) if fx["c"] is not None else None,
                  percentile(fx["u"], ups)]
        pieces = [p for p in pieces if p is not None]
        sector = 100 * sum(pieces) / len(pieces) if pieces else 0.0
        news_score = 100 * (percentile(news.get("pos"), positives) or 0.0) if news.get("pos", 0) > 0 else 0.0
        if news_score and (news.get("change") or 0) > 0:
            news_score = min(100.0, news_score + 10)
        liquidity = 100 * (percentile(parts["amount"], amounts) or 0.0) if parts["amount"] is not None else 0.0
        total = (WEIGHTS["sector"] * sector + WEIGHTS["news"] * news_score + WEIGHTS["carrier"] * parts["carrier"]
                 + WEIGHTS["liquidity"] * liquidity + WEIGHTS["t1"] * parts["t1"] - parts["penalty"])
        rows.append(dict(sector_id=sid, etf=product["etf"], index=product.get("index"), state=states[sid],
                         score=round(total, 2), product=product,
                         components=dict(sector=round(sector, 2), news=round(news_score, 2), carrier=parts["carrier"],
                                         liquidity=round(liquidity, 2), t1=parts["t1"], penalty=parts["penalty"]),
                         flag=parts["flag"]))
    by_sector = {}
    for row in sorted(rows, key=lambda r: (-r["score"], r["etf"])):
        chosen = by_sector.setdefault(row["sector_id"], [])
        if not chosen:
            chosen.append(row)
        elif (len(chosen) < PARAMS["max_etfs"] and chosen[0]["score"] - row["score"] <= 5
              and row["index"] not in {item["index"] for item in chosen}):
            chosen.append(row)
    demoted = {sid for sid, chosen in by_sector.items() if all(item["flag"] for item in chosen)}
    order = sorted(by_sector, key=lambda sid: (sid in demoted, -by_sector[sid][0]["score"], sid))
    return dict(states=states, rows=rows, order=order, chosen={sid: [r["etf"] for r in c] for sid, c in by_sector.items()},
                demoted={sid: next(item["flag"] for item in by_sector[sid]) for sid in demoted})


def candidate_rows(sectors, heat, ai_phases):
    result = draft(sectors, heat)
    rows = []
    for row in result["rows"]:
        sid, product = row["sector_id"], row["product"]
        chosen = row["etf"] in result["chosen"].get(sid, [])
        quote = product.get("quote") or {}
        position = result["order"].index(sid) + 1 if chosen else None
        demotion = result["demoted"].get(sid) if chosen else None
        news = heat.get(sid) or {}
        rows.append(dict(sector_id=sid, etf=row["etf"], phase=row["state"], selected=chosen, queued=chosen,
                         queue_position=position,
                         valid_rank=position if chosen and not demotion else None, submitted_rank=None,
                         warning=("PRIORITY_DEMOTED:" + demotion) if demotion else None, demotion=demotion,
                         demotion_source="SHADOW" if demotion else None,
                         reference_price=quote.get("price_cny"), quote_observed_at=quote.get("observed_at"),
                         features=dict(version=VERSION, score=str(row["score"]), components=row["components"],
                                       carrier_flag=row["flag"], ai_phase=(ai_phases.get(sid) or {}).get("phase"),
                                       heat_pos=news.get("pos"), heat_rank=news.get("rank"))))
    return rows, result


HEAT_SQL = """SELECT h.sector_id, h.heat_pos, h.heat_neg, h.heat_rank, h.heat_change FROM sector_news_heat h
WHERE h.ns=%s AND h.window_id=(SELECT window_id FROM news_windows WHERE ns=%s AND trade_date=%s AND state='PUBLISHED'
                               AND published_at<=%s ORDER BY published_at DESC LIMIT 1)"""


def project(ledger, *, limit=1):
    """Shadow-score committed rounds not yet recorded for the RULE engine."""
    with ledger._connect() as conn:
        fetched = conn.execute(co.ROUND_SQL, (ledger.ns, co.BUY_PRIORITY_CONTRACT, ENGINE, limit)).fetchall()
    stored = 0
    for report_id, day, slot, at, _decisions, sectors, phases, _octop, _discovery in fetched:
        published = moment(at)
        with ledger._connect() as conn:
            heat = {sid: dict(pos=float(pos), neg=float(neg), rank=rank, change=None if change is None else float(change))
                    for sid, pos, neg, rank, change in conn.execute(HEAT_SQL, (ledger.ns, ledger.ns, day, published))}
        rows, _ = candidate_rows(co._json(sectors) or {}, heat, co._json(phases) or {})
        with ledger._connect() as conn, conn.transaction():
            inserted = conn.execute(
                """INSERT INTO candidate_rounds (ns, report_id, engine, trade_date, slot, published_at, version, candidates)
                   VALUES (%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING RETURNING report_id""",
                (ledger.ns, report_id, ENGINE, day, slot, published, VERSION, len(rows))).fetchone()
            if not inserted:
                continue
            for row in rows:
                conn.execute(
                    """INSERT INTO candidate_scores (ns, report_id, engine, sector_id, etf, trade_date, slot, published_at,
                           phase, selected, queued, queue_position, valid_rank, submitted_rank, warning, demotion,
                           demotion_source, reference_price, quote_observed_at, features)
                       VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb)
                       ON CONFLICT DO NOTHING""",
                    (ledger.ns, report_id, ENGINE, row["sector_id"], row["etf"], day, slot, published, row["phase"],
                     row["selected"], row["queued"], row["queue_position"], row["valid_rank"], None, row["warning"],
                     row["demotion"], row["demotion_source"], co._number(row["reference_price"]),
                     moment(row["quote_observed_at"]) if row["quote_observed_at"] else None,
                     json.dumps(row["features"], ensure_ascii=False)))
            stored += 1
    return stored


AGREEMENT_SQL = """
SELECT r.report_id, r.trade_date::text, r.slot,
  (SELECT array_agg(DISTINCT s.sector_id) FROM candidate_scores s WHERE s.ns=r.ns AND s.report_id=r.report_id
     AND s.engine='AI' AND s.queued),
  (SELECT min(s.sector_id) FILTER (WHERE s.queue_position=1) FROM candidate_scores s WHERE s.ns=r.ns
     AND s.report_id=r.report_id AND s.engine='AI' AND s.queued),
  (SELECT array_agg(DISTINCT s.sector_id) FROM candidate_scores s WHERE s.ns=r.ns AND s.report_id=r.report_id
     AND s.engine='RULE' AND s.queued),
  (SELECT min(s.sector_id) FILTER (WHERE s.queue_position=1) FROM candidate_scores s WHERE s.ns=r.ns
     AND s.report_id=r.report_id AND s.engine='RULE' AND s.queued)
FROM candidate_rounds r
WHERE r.ns=%s AND r.engine='RULE' AND r.trade_date BETWEEN %s AND %s
  AND EXISTS (SELECT 1 FROM candidate_rounds a WHERE a.ns=r.ns AND a.report_id=r.report_id AND a.engine='AI')
ORDER BY r.published_at DESC
"""


def agreement(ledger, start, end, *, limit=60):
    """Round-by-round overlap of the AI queue and the rule draft."""
    with ledger._connect() as conn:
        raw = conn.execute(AGREEMENT_SQL, (ledger.ns, start, end)).fetchall()
    rounds, same_top, overlaps = [], 0, []
    for report_id, day, slot, ai, ai_top, rule, rule_top in raw:
        ai, rule = set(ai or []), set(rule or [])
        union = ai | rule
        overlap = len(ai & rule) / len(union) if union else None
        if overlap is not None:
            overlaps.append(overlap)
        same_top += int(ai_top is not None and ai_top == rule_top)
        rounds.append(dict(report_id=report_id, trade_date=day, slot=slot, ai_queue=sorted(ai), rule_queue=sorted(rule),
                           ai_top=ai_top, rule_top=rule_top, overlap=None if overlap is None else round(overlap, 4)))
    return dict(rounds=len(rounds), same_top=same_top,
                mean_overlap=round(sum(overlaps) / len(overlaps), 4) if overlaps else None, recent=rounds[:limit])