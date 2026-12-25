"""Pure-Decimal v1.4 scoring formula and four-track ranking (spec §3.3-3.4, P1-6)."""
from decimal import Decimal, localcontext

from modules.strategy_hermes.simulator import PRECISION

from . import (
    GROWTH_CHASE_GAIN,
    GROWTH_SOFT_PEN_GAIN,
    MAINBOARD_CHASE_GAIN,
    MAINBOARD_SOFT_PEN_GAIN,
    SOFT_PENALTY_POINTS,
)


def percentile_rank(values):
    """P(x) = 100 * (avg_ascending_rank(x) - 1) / (n - 1); n==1 or all equal -> 50."""
    n = len(values)
    if n == 0:
        return []
    if n == 1 or all(v == values[0] for v in values):
        return [Decimal("50") for _ in values]
    indexed = sorted(enumerate(values), key=lambda pair: pair[1])
    ranks = [Decimal(0)] * n
    i = 0
    with localcontext(PRECISION):
        while i < n:
            j = i
            while j + 1 < n and indexed[j + 1][1] == indexed[i][1]:
                j += 1
            # 1-based inclusive average rank: ((i+1) + (j+1)) / 2
            avg_rank = Decimal(i + j + 2) / Decimal(2)
            score = Decimal("100") * (avg_rank - Decimal(1)) / Decimal(n - 1)
            for k in range(i, j + 1):
                ranks[indexed[k][0]] = score
            i = j + 1
    return ranks


def soft_penalty(board_type, g):
    """Soft chase penalty: 15 points when gain falls inside the upper buffer band (spec §3.3)."""
    if board_type == "MAINBOARD":
        if MAINBOARD_SOFT_PEN_GAIN < g <= MAINBOARD_CHASE_GAIN:
            return SOFT_PENALTY_POINTS
        return Decimal("0")
    if board_type in ("CHINEXT", "STAR"):
        if GROWTH_SOFT_PEN_GAIN < g <= GROWTH_CHASE_GAIN:
            return SOFT_PENALTY_POINTS
        return Decimal("0")
    return Decimal("0")


def _prior_tag(right_status, right_score, left_score):
    if right_status != "READY" or right_score is None:
        return "RIGHT_MISSING_NEUTRAL"
    if left_score is not None and left_score >= Decimal("80") and right_score < Decimal("50"):
        return "LEFT_STRONG_RIGHT_WEAK"
    if right_score < Decimal("50"):
        return "RIGHT_FLOORED"
    if right_score >= Decimal("80"):
        return "RIGHT_STRONG"
    return "RIGHT_NEUTRAL"


def score_and_rank(candidates, etf_symbol, *, priors_by_code=None):
    """Compute E/F scores on the eligible pool and produce the 4 frozen picks (spec §3.3-3.4).

    Mutates copies of candidate rows with score columns and ranks; returns (rows, picks, meta).
    """
    priors_by_code = priors_by_code or {}
    rows = [dict(c) for c in candidates]
    eligible = [r for r in rows if r.get("eligible")]
    total_expected = len(rows)
    checked_count = len(rows)
    priced_weight = sum((r["weight"] for r in rows if r.get("_parsed_quote") is not None), Decimal(0))
    total_weight = sum((r["weight"] for r in rows), Decimal(0))
    with localcontext(PRECISION):
        priced_weight_ratio = (priced_weight / total_weight) if total_weight > 0 else Decimal(0)

    # Clear scoring fields for ineligible candidates; attach prior tags only.
    for r in rows:
        if not r.get("eligible"):
            for key in (
                "w_score", "r_score", "pen", "r_adj", "v_score", "d_score",
                "vwap", "q_score", "e_score", "l_score", "f_score", "pure_rank", "fused_rank",
            ):
                r[key] = None
            r.pop("_parsed_quote", None)

    if eligible:
        with localcontext(PRECISION):
            w_ranks = percentile_rank([r["weight"] for r in eligible])
            r_ranks = percentile_rank([r["relative_gain"] for r in eligible])
            vol_ratios = [r["_parsed_quote"]["amount_cny"] / r["adv5"] for r in eligible]
            v_ranks = percentile_rank(vol_ratios)

            right_ready_count = 0
            for idx, r in enumerate(eligible):
                pq = r.pop("_parsed_quote")
                w_score = w_ranks[idx]
                r_score = r_ranks[idx]
                pen = soft_penalty(r["board_type"], r["g"])
                r_adj = max(Decimal("0"), r_score - pen)
                v_score = v_ranks[idx]
                vwap = pq["amount_cny"] / pq["volume_shares"]
                if pq["high"] == pq["low"]:
                    d_score = Decimal("50")
                else:
                    d_score = Decimal("100") * (pq["last"] - pq["low"]) / (pq["high"] - pq["low"])
                above_vwap = Decimal("20") if pq["last"] >= vwap else Decimal("0")
                q_score = Decimal("0.50") * v_score + Decimal("0.30") * d_score + above_vwap
                e_score = Decimal("0.35") * w_score + Decimal("0.35") * r_adj + Decimal("0.30") * q_score

                right_info = priors_by_code.get((r["stock_code"], "RIGHT")) or {}
                left_info = priors_by_code.get((r["stock_code"], "LEFT")) or {}
                r_status = right_info.get("status")
                r_raw = right_info.get("raw_score") if r_status == "READY" else None
                l_raw = left_info.get("raw_score") if left_info.get("status") == "READY" else None
                if r_raw is not None:
                    right_ready_count += 1
                    l_score = max(Decimal("50"), r_raw)
                else:
                    l_score = Decimal("50")
                f_score = Decimal("0.70") * e_score + Decimal("0.30") * l_score

                r["w_score"] = w_score
                r["r_score"] = r_score
                r["pen"] = pen
                r["r_adj"] = r_adj
                r["v_score"] = v_score
                r["d_score"] = d_score
                r["vwap"] = vwap
                r["q_score"] = q_score
                r["e_score"] = e_score
                r["l_score"] = l_score
                r["f_score"] = f_score
                tags = list(r.get("tags") or [])
                tags.append(_prior_tag(r_status, r_raw, l_raw))
                r["tags"] = tags

        # Deterministic ranking on full unrounded Decimal precision (spec §3.4).
        pure_ordered = sorted(eligible, key=lambda r: (-r["e_score"], -r["weight"], r["stock_code"]))
        fused_ordered = sorted(eligible, key=lambda r: (-r["f_score"], -r["e_score"], -r["weight"], r["stock_code"]))
        weight_ordered = sorted(eligible, key=lambda r: (-r["weight"], r["stock_code"]))
        for rank_idx, r in enumerate(pure_ordered, 1):
            r["pure_rank"] = rank_idx
        for rank_idx, r in enumerate(fused_ordered, 1):
            r["fused_rank"] = rank_idx

        top_weight_sym = weight_ordered[0]["stock_code"]
        pure_sym = pure_ordered[0]["stock_code"]
        pure_r2 = pure_ordered[1]["stock_code"] if len(pure_ordered) >= 2 else None
        fused_sym = fused_ordered[0]["stock_code"]
        fused_r2 = fused_ordered[1]["stock_code"] if len(fused_ordered) >= 2 else None

        picks = [
            {"track": "ETF", "symbol": etf_symbol, "rank": 1, "r2_symbol": None, "empty_reason": None},
            {"track": "TOP_WEIGHT", "symbol": top_weight_sym, "rank": 1, "r2_symbol": None, "empty_reason": None},
            {"track": "PURE", "symbol": pure_sym, "rank": 1, "r2_symbol": pure_r2, "empty_reason": None},
            {"track": "FUSED", "symbol": fused_sym, "rank": 1, "r2_symbol": fused_r2, "empty_reason": None},
        ]

        if len(eligible) == 1:
            sample_quality = "SINGLE"
        else:
            # Any missing/unverified quote/ADV5 row (not structural exclusion) marks PARTIAL_INPUT.
            has_gap = any(
                any(code in ("STOCK_QUOTE_MISSING", "STOCK_QUOTE_BAD_TIME", "STOCK_QUOTE_STALE",
                             "STOCK_ETF_SKEW_EXCEEDED", "STOCK_QUOTE_FIELDS_MISSING",
                             "STOCK_QUOTE_INVALID_VALUES", "ADV5_DATA_MISSING")
                    for code in (r.get("filter_reasons") or ()))
                for r in rows if not r.get("eligible")
            )
            sample_quality = "PARTIAL_INPUT" if has_gap else "COMPLETE"
        right_coverage = {
            "eligible_count": len(eligible),
            "right_ready_count": right_ready_count,
            "all_right_missing": right_ready_count == 0,
        }
    else:
        picks = [
            {"track": "ETF", "symbol": etf_symbol, "rank": 1, "r2_symbol": None, "empty_reason": None},
            {"track": "TOP_WEIGHT", "symbol": None, "rank": None, "r2_symbol": None, "empty_reason": "NO_CANDIDATE"},
            {"track": "PURE", "symbol": None, "rank": None, "r2_symbol": None, "empty_reason": "NO_CANDIDATE"},
            {"track": "FUSED", "symbol": None, "rank": None, "r2_symbol": None, "empty_reason": "NO_CANDIDATE"},
        ]
        sample_quality = "NO_CANDIDATE"
        right_coverage = {"eligible_count": 0, "right_ready_count": 0, "all_right_missing": True}

    meta = {
        "expected_count": total_expected,
        "checked_count": checked_count,
        "eligible_count": len(eligible),
        "priced_weight_ratio": priced_weight_ratio,
        "sample_quality": sample_quality,
        "right_coverage": right_coverage,
    }
    return rows, picks, meta
