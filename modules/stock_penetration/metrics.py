"""Pure-Decimal metrics, paired comparisons, three-bucket stats, and revision-isolated red-light views."""
from collections import defaultdict
from decimal import Decimal, ROUND_HALF_UP, localcontext
import statistics

from modules.strategy_hermes.simulator import PRECISION

from . import TRACKS
from .entry import pair_source_skew_ok

SIX_PAIRS = (
    ("TOP_WEIGHT", "ETF"),
    ("PURE", "ETF"),
    ("FUSED", "ETF"),
    ("PURE", "TOP_WEIGHT"),
    ("FUSED", "TOP_WEIGHT"),
    ("FUSED", "PURE"),
)


def _str_dec(value, places="0.00000001"):
    if value is None:
        return None
    with localcontext(PRECISION):
        return format(Decimal(str(value)).quantize(Decimal(places), rounding=ROUND_HALF_UP), "f")


def _summarize_values(values):
    nums = [Decimal(str(v)) for v in values if v is not None]
    if not nums:
        return {
            "count": 0, "mean": None, "median": None,
            "positive_rate": None, "negative_tail_p10": None,
            "reason": "NO_VALID_SAMPLES",
        }
    nums_sorted = sorted(nums)
    n = len(nums_sorted)
    with localcontext(PRECISION):
        mean_v = sum(nums_sorted, Decimal(0)) / Decimal(n)
        if n % 2 == 1:
            med_v = nums_sorted[n // 2]
        else:
            med_v = (nums_sorted[n // 2 - 1] + nums_sorted[n // 2]) / Decimal(2)
        pos_rate = Decimal(sum(1 for x in nums_sorted if x > 0)) / Decimal(n)
        p10_idx = max(0, int((n - 1) * 0.10))
        tail_v = nums_sorted[p10_idx]
    return {
        "count": n,
        "mean": _str_dec(mean_v),
        "median": _str_dec(med_v),
        "positive_rate": _str_dec(pos_rate, "0.000001"),
        "negative_tail_p10": _str_dec(tail_v),
        "reason": None,
    }


def compute_paired_comparisons(run_records, *, point="net_close"):
    """Compute six synchronous pairwise differences across four tracks (spec §7.2, A15).

    Each item in ``run_records`` represents one primary run with:
      - run_id, trade_date, sample_quality
      - picks: {track: {symbol, entry: {status, quote_source_at, book_source_at, ...}, outcome: {net_close, ...}}}
    """
    results = {}
    four_way_common = []

    for a, b in SIX_PAIRS:
        label = f"{a}-{b}"
        deltas = []
        swapped_deltas = []
        counts = {
            "both_fillable": 0, "only_a": 0, "only_b": 0,
            "both_rejected": 0, "data_fault": 0, "async": 0, "pending": 0,
            "same_symbol": 0, "swapped": 0, "excluded_single": 0,
        }
        for rec in run_records:
            if rec.get("sample_quality") == "SINGLE" and a != "ETF" and b != "ETF":
                counts["excluded_single"] += 1
                continue
            pa = (rec.get("picks") or {}).get(a) or {}
            pb = (rec.get("picks") or {}).get(b) or {}
            ea = pa.get("entry")
            eb = pb.get("entry")
            oa = pa.get("outcome")
            ob = pb.get("outcome")
            sa = ea.get("status") if ea else None
            sb = eb.get("status") if eb else None
            if sa == "FAULT" or sb == "FAULT":
                counts["data_fault"] += 1
                continue
            if sa == "FILLABLE" and sb == "FILLABLE":
                if not pair_source_skew_ok(ea, eb):
                    counts["async"] += 1
                    continue
                counts["both_fillable"] += 1
                va = (oa or {}).get(point)
                vb = (ob or {}).get(point)
                if va is None or vb is None:
                    counts["pending"] += 1
                    continue
                same_sym = (pa.get("symbol") is not None and pa.get("symbol") == pb.get("symbol"))
                diff = Decimal("0") if same_sym else (Decimal(str(va)) - Decimal(str(vb)))
                deltas.append(diff)
                if same_sym:
                    counts["same_symbol"] += 1
                else:
                    counts["swapped"] += 1
                    swapped_deltas.append(diff)
            elif sa == "FILLABLE":
                counts["only_a"] += 1
            elif sb == "FILLABLE":
                counts["only_b"] += 1
            elif sa in ("REJECTED", "RESTRICTED") and sb in ("REJECTED", "RESTRICTED"):
                counts["both_rejected"] += 1
            else:
                counts["pending"] += 1

        results[label] = {
            "counts": counts,
            "all_paired": _summarize_values(deltas),
            "swapped_only": _summarize_values(swapped_deltas),
        }

    for rec in run_records:
        picks = rec.get("picks") or {}
        if all(((picks.get(t) or {}).get("entry") or {}).get("status") == "FILLABLE" for t in TRACKS):
            if all(((picks.get(t) or {}).get("outcome") or {}).get(point) is not None for t in TRACKS):
                four_way_common.append(rec["run_id"])

    return {"pairs": results, "four_way_common_count": len(four_way_common)}


def compute_bucket_metrics(ref_rows):
    """Two-level equal-weighted bucket statistics on frozen T-day gain g (spec §7.3, A05).

    First average within each (run_id, bucket), then equal-weight across runs;
    also returns raw row counts and eligible/whole-pool splits.
    """
    buckets = ("LOW", "MID", "HIGH", "UNKNOWN")
    out = {}
    for scope_name, pred in (("ALL_TOP15", lambda r: True), ("ELIGIBLE_ONLY", lambda r: bool(r.get("eligible")))):
        scope_map = {}
        for bkt in buckets:
            scoped = [r for r in ref_rows if r.get("asset_type") == "STOCK" and r.get("bucket") == bkt and pred(r)]
            by_run = defaultdict(list)
            for r in scoped:
                by_run[r["run_id"]].append(r)
            run_means = []
            run_excess_means = []
            valid_rows = 0
            wins = 0
            lows = []
            for rid, items in by_run.items():
                rets = [Decimal(str(x["ret_close"])) for x in items if x.get("ret_close") is not None]
                excs = [
                    Decimal(str(x["ret_close"])) - Decimal(str(x["etf_ret_close"]))
                    for x in items
                    if x.get("ret_close") is not None and x.get("etf_ret_close") is not None
                ]
                low_vals = [Decimal(str(x["ret_low"])) for x in items if x.get("ret_low") is not None]
                if rets:
                    valid_rows += len(rets)
                    wins += sum(1 for v in rets if v > 0)
                    run_means.append(sum(rets, Decimal(0)) / Decimal(len(rets)))
                if excs:
                    run_excess_means.append(sum(excs, Decimal(0)) / Decimal(len(excs)))
                lows.extend(low_vals)
            summary = _summarize_values(run_means)
            exc_summary = _summarize_values(run_excess_means)
            low_summary = _summarize_values(lows)
            scope_map[bkt] = {
                "stock_rows": len(scoped),
                "run_count": len(by_run),
                "valid_stock_rows": valid_rows,
                "row_win_rate": _str_dec(Decimal(wins) / Decimal(valid_rows), "0.000001") if valid_rows else None,
                "run_equal_mean": summary["mean"],
                "run_equal_median": summary["median"],
                "excess_vs_etf_mean": exc_summary["mean"],
                "low_ret_mean": low_summary["mean"],
                "reason": summary["reason"],
            }
        out[scope_name] = scope_map
    return out


def group_red_light_by_revision(run_gate_rows):
    """Strictly partition BLOCKED_RED_LIGHT vs PASSED_ETF by account_revision (spec §2.3, A07).

    Never computes a pooled mean across different account revisions.
    """
    by_rev = defaultdict(lambda: defaultdict(list))
    for row in run_gate_rows:
        rev = row.get("account_revision") or "UNKNOWN"
        grp = row.get("gate_group") or "UNRESOLVED"
        by_rev[rev][grp].append(row)

    output = []
    for rev in sorted(by_rev):
        groups = {}
        for grp in ("BLOCKED_RED_LIGHT", "PASSED_ETF", "WARNING_ONLY", "UNRESOLVED", "AMBIGUOUS", "REVISION_CONFLICT"):
            items = by_rev[rev].get(grp, [])
            if not items:
                continue
            groups[grp] = {
                "run_count": len(items),
                "net_close_summary": _summarize_values([x.get("etf_net_close") for x in items]),
                "ref_close_summary": _summarize_values([x.get("etf_ref_close") for x in items]),
            }
        output.append({"account_revision": rev, "groups": groups})
    return output
