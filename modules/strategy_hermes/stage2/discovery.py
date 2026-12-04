"""Bounded market-wide direction discovery, independent of ETF mapping."""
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


def select_directions(boards, active, tracked, cutoff, news=None):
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
                          retained_count=len(required), analyzed_count=len(selected),
                          unevaluated_count=len(set(eligible) - set(selected)),
                          evaluation_complete=set(eligible) <= set(selected))
