"""Bounded market-wide direction discovery and per-round direction retention."""
from decimal import Decimal
import os

from ..adapter import BOARD
from .penetration import number
from ..simulator import moment

MAX_NEW_DIRECTIONS = 8
MAX_NEWS_DIRECTIONS = 4
MIN_NEWS_HEAT = 3.0
NEWS_DISCOVERY_ENV = "HERMES_NEWS_DISCOVERY"


def news_discovery_mode():
    """off: ignore news; shadow (default): record news-led candidates only; on: add them to the round."""
    mode = os.environ.get(NEWS_DISCOVERY_ENV, "shadow")
    if mode not in ("off", "shadow", "on"):
        raise ValueError(NEWS_DISCOVERY_ENV + " requires off, shadow or on")
    return mode


def news_led(heat, boards, selected, cutoff):
    """Top positive-heat sectors with a same-day board observation that price discovery did not pick."""
    picked = []
    for row in heat:
        sid = row["sector_id"]
        board = boards.get(sid) or {}
        try:
            observed = moment(board["observed_at"])
        except (KeyError, TypeError, ValueError):
            continue
        if (sid in selected or sid in picked or not BOARD.fullmatch(sid) or row["heat_pos"] < MIN_NEWS_HEAT
                or observed.date() != cutoff.date() or observed > cutoff):
            continue
        picked.append(sid)
        if len(picked) == MAX_NEWS_DIRECTIONS:
            break
    return picked


def select_directions(boards, active, tracked, cutoff, news=None, etf_mapped=None):
    eligible = {}
    for sid, row in boards.items():
        try:
            at = moment(row["observed_at"])
            change = number(row.get("return_ratio"))
            if (BOARD.fullmatch(sid) and at.date() == cutoff.date()
                    and at <= cutoff and change is not None):
                eligible[sid] = (change, number(row.get("strength")))
        except (ValueError, KeyError, TypeError):
            continue
    ranked_return = sorted(eligible, key=lambda sid: (-eligible[sid][0], sid))
    ranked_strength = sorted((sid for sid in eligible if eligible[sid][1] is not None),
                             key=lambda sid: (-eligible[sid][1], -eligible[sid][0], sid))
    fresh = []
    for sid in (*ranked_return[:4], *ranked_strength[:4], *ranked_return):
        if sid not in fresh:
            fresh.append(sid)
        if len(fresh) == MAX_NEW_DIRECTIONS:
            break
    required = set(active) | set(tracked)
    selected = sorted(required | set(fresh))
    retention = {}
    if etf_mapped is not None:
        # Whitelisted ETF sectors stronger than the market median join the round even outside the top movers.
        median = market_median(boards, cutoff)
        strong = strong_etf_sectors(boards, cutoff, median, etf_mapped, set(selected))
        selected = sorted(set(selected) | set(strong))
        retention = dict(fresh=list(fresh), market_median_return=None if median is None else str(median),
                         etf_strong_added=strong)
    extra = {}
    if news is not None:
        mode = news.get("mode", "shadow")
        candidates = news_led(news.get("heat") or [], boards, set(selected), cutoff) if mode != "off" else []
        extra = dict(news_mode=mode, news_window=news.get("window"), news_led=candidates)
        if mode == "on" and candidates:
            selected = sorted(set(selected) | set(candidates))
    return selected, dict(method="market-discovery-v3" if extra.get("news_mode") == "on" else "market-discovery-v2",
                          **extra, observed_count=len(eligible),
                          new_direction_limit=MAX_NEW_DIRECTIONS,
                          **retention, retained_count=len(required), analyzed_count=len(selected),
                          unevaluated_count=len(set(eligible) - set(selected)),
                          evaluation_complete=set(eligible) <= set(selected))


RETENTION_METHOD = "strength-retention-v1"
MAX_RETAINED_DIRECTIONS = 30
ENTRY_PHASES = frozenset(("NEW", "STRENGTHEN"))


def market_median(boards, cutoff):
    """Median same-day board return at the cutoff, from the same rows discovery ranks; None when absent."""
    values = []
    for sid, row in boards.items():
        try:
            at = moment(row["observed_at"])
            change = number(row.get("return_ratio"))
        except (ValueError, KeyError, TypeError):
            continue
        if BOARD.fullmatch(sid) and at.date() == cutoff.date() and at <= cutoff and change is not None:
            values.append(change)
    if not values:
        return None
    values.sort()
    middle = len(values) // 2
    return values[middle] if len(values) % 2 else (values[middle - 1] + values[middle]) / 2


def etf_mapped_sectors(mapping):
    """Sectors with an attributed ETF index in the formal taxonomy (the penetration whitelist)."""
    taxonomy = (mapping or {}).get("etf_taxonomy") or {}
    return frozenset(row["sector_id"] for row in taxonomy.get("rows", ())
                     if isinstance(row, dict) and isinstance(row.get("sector_id"), str))


def strong_etf_sectors(boards, cutoff, median, mapped, selected):
    """Whitelisted ETF sectors stronger than the market median that discovery did not pick."""
    if median is None:
        return []
    picked = []
    for sid in sorted(mapped):
        row = boards.get(sid) or {}
        try:
            at = moment(row["observed_at"])
            change = number(row.get("return_ratio"))
        except (ValueError, KeyError, TypeError):
            continue
        if (sid not in selected and BOARD.fullmatch(sid) and at.date() == cutoff.date() and at <= cutoff
                and change is not None and change > median):
            picked.append(sid)
    return picked


def _ready(row):
    return any(isinstance(product, dict) and product.get("execution_eligibility") == "READY"
               for product in (row.get("etf_options") or {}).get("products", ()))


def retention_key(sid, row, mapped):
    change = number((row.get("facts") or {}).get("board_return_ratio")) if row.get("current") else None
    products = (row.get("etf_options") or {}).get("products") or ()
    return (not _ready(row), not (sid in mapped or products),
            -(change if change is not None else Decimal("-1e9")), sid)


def retain_directions(evidence, active, *, fresh, median, mapped, limit=MAX_RETAINED_DIRECTIONS):
    """Keep the sectors that serve ETF penetration and automated entries; the others leave this round.

    Kept: held or pending, fresh discovery, prior NEW/STRENGTHEN, stronger than the market median, or
    rising with a READY ETF. At most ``limit`` kept sectors (held and pending always stay), ordered by
    held/pending, READY ETF, ETF mapping, then board return. An active direction that leaves with a
    same-day observation is retired from the rotation chain; one without an observation only skips.
    Without a market median nothing is dropped.
    """
    if median is None:
        return list(evidence), dict(method=RETENTION_METHOD, status="MARKET_MEDIAN_UNAVAILABLE",
                                    limit=limit, kept_count=len(evidence), dropped=[], retired=[])
    reasons, protected, ranked, dropped = {}, [], [], []
    for sid, row in evidence.items():
        change = number((row.get("facts") or {}).get("board_return_ratio")) if row.get("current") else None
        why = []
        if row.get("held"):
            why.append("HELD")
        if row.get("pending_orders"):
            why.append("PENDING")
        if sid in fresh:
            why.append("FRESH")
        if (active.get(sid) or {}).get("phase") in ENTRY_PHASES:
            why.append("PRIOR_ENTRY_PHASE")
        if change is not None and change > median:
            why.append("ABOVE_MEDIAN")
        if change is not None and change > 0 and _ready(row):
            why.append("READY_ETF_RISING")
        if not why:
            dropped.append(dict(sector_id=sid, reason="NOT_STRONG" if row.get("current") else "NOT_OBSERVED"))
            continue
        reasons[sid] = why
        if "HELD" in why or "PENDING" in why:
            protected.append(sid)
        else:
            ranked.append((retention_key(sid, row, mapped), sid))
    ranked.sort()
    room = max(0, limit - len(protected))
    kept = set(protected) | {sid for _, sid in ranked[:room]}
    dropped.extend(dict(sector_id=sid, reason="CAPACITY") for _, sid in ranked[room:])
    retired = [dict(sector_id=row["sector_id"],
                    reason="AUTO_RETIRED_CAPACITY" if row["reason"] == "CAPACITY" else "AUTO_RETIRED_NOT_STRONG")
               for row in dropped if row["reason"] != "NOT_OBSERVED" and (active.get(row["sector_id"]) or {}).get("member", True)
               and row["sector_id"] in active]
    order = [sid for sid in evidence if sid in kept]
    return order, dict(method=RETENTION_METHOD, status="APPLIED", market_median_return=str(median), limit=limit,
                       kept_count=len(order), kept_reasons={sid: reasons[sid] for sid in order},
                       dropped=dropped, retired=retired)
