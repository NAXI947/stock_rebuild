"""P2 buyability evaluation (7-level priority), slippage math, and closed R2 whitelist (spec §4.1-4.4)."""
from datetime import date, datetime, time, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP, localcontext

from modules.strategy_hermes.simulator import CHINA, PRECISION, moment

from . import (
    ETF_ROUNDTRIP_BPS,
    FIRST_SEEN_MAX_AFTER_JOB_UPDATE_SECONDS,
    FIRST_SEEN_MAX_AFTER_PLANNED_SECONDS,
    MAX_PAIR_SOURCE_SKEW_SECONDS,
    MAX_QUOTE_BOOK_SKEW_SECONDS,
    MAX_RECEIVE_LATENCY_SECONDS,
    R2_REASONS,
    R2_TRACKS,
    SAMPLING_WINDOW_SECONDS,
    STOCK_ROUNDTRIP_BPS,
)
from .universe import board_rule_defaults


def _dec(value):
    if value is None or value == "" or isinstance(value, bool):
        return None
    try:
        d = Decimal(str(value))
        return d if d.is_finite() else None
    except (InvalidOperation, ValueError, TypeError):
        return None


def _ms(end, start):
    if end is None or start is None:
        return None
    return int(((end - start).total_seconds()) * 1000)


def continuous_session_end(trade_date_str, ts):
    """Return Beijing continuous trading segment end containing ``ts`` (no lunch crossing)."""
    day = date.fromisoformat(trade_date_str)
    morning_end = datetime.combine(day, time(11, 30, 0), tzinfo=CHINA)
    afternoon_start = datetime.combine(day, time(13, 0, 0), tzinfo=CHINA)
    afternoon_end = datetime.combine(day, time(14, 57, 0), tzinfo=CHINA)
    if ts.astimezone(CHINA) <= morning_end:
        return morning_end
    if ts.astimezone(CHINA) >= afternoon_start:
        return afternoon_end
    return morning_end


def compute_deadline(trade_date_str, first_seen_at):
    """deadline_at = min(first_seen_at + 30s, current continuous trading segment end)."""
    fs = first_seen_at.astimezone(CHINA)
    return min(fs + timedelta(seconds=SAMPLING_WINDOW_SECONDS), continuous_session_end(trade_date_str, fs))


def check_first_seen_timing(first_seen_at, planned_at, job_updated_at):
    """Validate first_seen_at against planned slot (+10m) and job update (+60s)."""
    flags = []
    if planned_at is not None:
        delta = (first_seen_at - planned_at).total_seconds()
        if delta < 0:
            flags.append("CLOCK_SKEW_PLANNED")
        elif delta > FIRST_SEEN_MAX_AFTER_PLANNED_SECONDS:
            flags.append("LATE_AFTER_PLANNED")
    if job_updated_at is not None:
        delta = (first_seen_at - job_updated_at).total_seconds()
        if delta < 0:
            flags.append("CLOCK_SKEW_JOB_UPDATE")
        elif delta > FIRST_SEEN_MAX_AFTER_JOB_UPDATE_SECONDS:
            flags.append("LATE_AFTER_JOB_UPDATE")
    is_late = any(f.startswith("LATE_") for f in flags)
    return is_late, flags


def r2_window_id(run_id, track, trigger_seq=1):
    """Deterministic R2 window_id containing run_id + track + trigger_seq (spec §5.1)."""
    return f"R2:{run_id}:{track}:{trigger_seq}"


def should_trigger_r2(track, asset_type, primary_reason):
    """Closed whitelist predicate (spec §4.4, P1-7, A13)."""
    return (
        track in R2_TRACKS
        and asset_type == "STOCK"
        and primary_reason in R2_REASONS
    )


def select_first_valid_pair(quotes, books, not_before, deadline_at):
    """Select the earliest valid (quote, depth) pair strictly after ``not_before``.

    Tie-break: (max(quote.available_at, book.available_at), quote.batch_id, book.batch_id).
    Returns (quote_row, book_row, diagnostic_reason).
    """
    valid_quotes = []
    seen_q_err = None
    for q in quotes:
        s_at, r_at, a_at = q["source_at"], q["received_at"], q["available_at"]
        if s_at <= not_before:
            seen_q_err = seen_q_err or "STALE"
            continue
        if s_at > r_at or r_at > a_at:
            seen_q_err = seen_q_err or "DATA_MISSING"
            continue
        if a_at > deadline_at or r_at > deadline_at:
            seen_q_err = seen_q_err or "LATE"
            continue
        if (r_at - s_at).total_seconds() > MAX_RECEIVE_LATENCY_SECONDS:
            seen_q_err = seen_q_err or "STALE"
            continue
        valid_quotes.append(q)

    valid_books = []
    seen_b_err = None
    for b in books:
        s_at, r_at, a_at = b["source_at"], b["received_at"], b["available_at"]
        if s_at <= not_before:
            seen_b_err = seen_b_err or "STALE"
            continue
        if s_at > r_at or r_at > a_at:
            seen_b_err = seen_b_err or "DATA_MISSING"
            continue
        if a_at > deadline_at or r_at > deadline_at:
            seen_b_err = seen_b_err or "LATE"
            continue
        if (r_at - s_at).total_seconds() > MAX_RECEIVE_LATENCY_SECONDS:
            seen_b_err = seen_b_err or "STALE"
            continue
        valid_books.append(b)

    if not valid_quotes or not valid_books:
        if seen_q_err == "LATE" or seen_b_err == "LATE":
            return None, None, "LATE"
        if seen_q_err == "DATA_MISSING" or seen_b_err == "DATA_MISSING":
            return None, None, "DATA_MISSING"
        if seen_q_err == "STALE" or seen_b_err == "STALE":
            return None, None, "STALE"
        return None, None, "DATA_MISSING"

    candidates = []
    skew_failed = False
    for q in valid_quotes:
        for b in valid_books:
            if abs((q["source_at"] - b["source_at"]).total_seconds()) > MAX_QUOTE_BOOK_SKEW_SECONDS:
                skew_failed = True
                continue
            candidates.append((max(q["available_at"], b["available_at"]), q["batch_id"], b["batch_id"], q, b))
    if not candidates:
        return None, None, "STALE" if skew_failed else "DATA_MISSING"
    candidates.sort(key=lambda item: (item[0], item[1], item[2]))
    _, _, _, chosen_q, chosen_b = candidates[0]
    return chosen_q, chosen_b, None


def _is_tick_multiple(price, tick_size):
    if price is None or tick_size is None or tick_size <= 0:
        return True
    with localcontext(PRECISION):
        return (price % tick_size) == 0


def evaluate_entry(
    *,
    asset_type,
    board_type,
    symbol,
    frozen_last,
    cutoff_at,
    ranked_at,
    decision_at,
    status_info,
    rule_info,
    quote_obs,
    depth_obs,
    pair_error=None,
    first_seen_at=None,
    late_flag=False,
):
    """Apply §4.3 7-level buyability priority strictly.

    Returns an entry dict ready for stk_pen_entries insertion.
    """
    aux = []
    roundtrip_bps = ETF_ROUNDTRIP_BPS if asset_type == "ETF" else STOCK_ROUNDTRIP_BPS
    frozen_px = _dec(frozen_last)
    defaults = board_rule_defaults(board_type) if asset_type == "STOCK" else {
        "min_order_qty": 100, "qty_unit": 100, "chase_gain": None, "tick_size": Decimal("0.001"),
    }
    sample_qty = (rule_info or {}).get("min_order_qty") or (defaults["min_order_qty"] if defaults else 100)
    tick_size = _dec((rule_info or {}).get("tick_size")) or (defaults["tick_size"] if defaults else None)
    limit_up = _dec((rule_info or {}).get("limit_up"))
    limit_down = _dec((rule_info or {}).get("limit_down"))

    signal_delay_ms = _ms(first_seen_at, cutoff_at) if (first_seen_at and cutoff_at) else None
    ranking_ms = _ms(ranked_at, first_seen_at) if (ranked_at and first_seen_at) else None
    sampling_ms = _ms(decision_at, ranked_at) if (decision_at and ranked_at) else None

    def make(status, reason, *, ask1=None, ask_qty=None, bid1=None, live_last=None,
             q_ref=None, d_ref=None, q_s_at=None, b_s_at=None, recv_at=None, entry_price=None):
        delay_bps = spread_cost_bps = slippage_bps = None
        with localcontext(PRECISION):
            if live_last is not None and frozen_px is not None and frozen_px > 0:
                delay_bps = ((live_last / frozen_px - Decimal(1)) * Decimal("10000")).quantize(
                    Decimal("0.00000001"), rounding=ROUND_HALF_UP
                )
            if ask1 is not None and live_last is not None and live_last > 0:
                spread_cost_bps = ((ask1 / live_last - Decimal(1)) * Decimal("10000")).quantize(
                    Decimal("0.00000001"), rounding=ROUND_HALF_UP
                )
            if status == "FILLABLE" and entry_price is not None and frozen_px is not None and frozen_px > 0:
                slippage_bps = ((entry_price / frozen_px - Decimal(1)) * Decimal("10000")).quantize(
                    Decimal("0.00000001"), rounding=ROUND_HALF_UP
                )
        s_at = max(q_s_at, b_s_at) if (q_s_at and b_s_at) else (q_s_at or b_s_at)
        return {
            "symbol": symbol,
            "asset_type": asset_type,
            "sample_qty": int(sample_qty) if sample_qty else None,
            "rule_ref": rule_info,
            "status_ref": (status_info or {}).get("refs"),
            "quote_ref": q_ref,
            "depth_ref": d_ref,
            "quote_source_at": q_s_at,
            "book_source_at": b_s_at,
            "source_at": s_at,
            "received_at": recv_at,
            "decision_at": decision_at,
            "ask1": ask1,
            "ask_qty": ask_qty,
            "bid1": bid1,
            "live_last": live_last,
            "frozen_last": frozen_px,
            "status": status,
            "reason": reason,
            "aux_codes": list(dict.fromkeys(aux)),
            "entry_price": entry_price if status == "FILLABLE" else None,
            "roundtrip_bps": roundtrip_bps,
            "signal_delay_ms": signal_delay_ms,
            "ranking_ms": ranking_ms,
            "sampling_ms": sampling_ms,
            "delay_bps": delay_bps,
            "spread_cost_bps": spread_cost_bps,
            "slippage_bps": slippage_bps,
        }

    # Priority 1: data faults (LATE -> DATA_MISSING -> STALE -> STATUS_UNKNOWN).
    if late_flag or pair_error == "LATE":
        return make("FAULT", "LATE")

    # Priority 2 (early check when explicit halt/ineligible evidence already exists).
    if status_info and status_info.get("known_halted"):
        return make("RESTRICTED", "HALTED")
    if status_info and status_info.get("known_st"):
        return make("RESTRICTED", "INELIGIBLE")

    if pair_error == "DATA_MISSING":
        return make("FAULT", "DATA_MISSING")
    if pair_error == "STALE":
        return make("FAULT", "STALE")
    if quote_obs is None or depth_obs is None:
        return make("FAULT", "DATA_MISSING")

    q_payload = quote_obs.get("payload") or {}
    d_payload = depth_obs.get("payload") or {}
    q_s_at = quote_obs["source_at"]
    b_s_at = depth_obs["source_at"]
    recv_at = max(quote_obs["received_at"], depth_obs["received_at"])
    q_ref = quote_obs.get("id")
    d_ref = depth_obs.get("id")

    live_last = _dec(q_payload.get("last_price") if q_payload.get("last_price") is not None else q_payload.get("price_cny"))
    prev_close = _dec(q_payload.get("prev_close") if q_payload.get("prev_close") is not None else q_payload.get("pre_close_cny"))
    if live_last is None or live_last <= 0 or prev_close is None or prev_close <= 0:
        return make("FAULT", "DATA_MISSING", q_ref=q_ref, d_ref=d_ref, q_s_at=q_s_at, b_s_at=b_s_at, recv_at=recv_at)

    # Check depth completeness and unit verification.
    if depth_obs.get("quality") in ("UNVERIFIED", "CROSSED", "MISSING", "INVALID"):
        return make("FAULT", "DATA_MISSING", live_last=live_last, q_ref=q_ref, d_ref=d_ref,
                    q_s_at=q_s_at, b_s_at=b_s_at, recv_at=recv_at)
    if quote_obs.get("unit") in (None, "", "UNKNOWN") or depth_obs.get("unit") in (None, "", "UNKNOWN"):
        return make("FAULT", "DATA_MISSING", live_last=live_last, q_ref=q_ref, d_ref=d_ref,
                    q_s_at=q_s_at, b_s_at=b_s_at, recv_at=recv_at)

    ask_empty = bool(d_payload.get("ask_empty"))
    ask_prices = d_payload.get("ask_prices")
    ask_qtys = d_payload.get("ask_quantities")
    bid_prices = d_payload.get("bid_prices")
    if not isinstance(ask_prices, list) or not isinstance(ask_qtys, list):
        return make("FAULT", "DATA_MISSING", live_last=live_last, q_ref=q_ref, d_ref=d_ref,
                    q_s_at=q_s_at, b_s_at=b_s_at, recv_at=recv_at)

    bid1 = _dec(bid_prices[0]) if (isinstance(bid_prices, list) and bid_prices and bid_prices[0] not in (None, 0, "0", "0.0")) else None
    ask1 = None
    ask_qty = None
    if not ask_empty:
        if not ask_prices or not ask_qtys:
            # Empty list without explicit ask_empty flag is missing data, never NO_ASK.
            return make("FAULT", "DATA_MISSING", bid1=bid1, live_last=live_last, q_ref=q_ref, d_ref=d_ref,
                        q_s_at=q_s_at, b_s_at=b_s_at, recv_at=recv_at)
        ask1 = _dec(ask_prices[0])
        raw_qty = _dec(ask_qtys[0])
        if ask1 is None or ask1 <= 0 or raw_qty is None or raw_qty <= 0 or raw_qty != int(raw_qty):
            return make("FAULT", "DATA_MISSING", bid1=bid1, live_last=live_last, q_ref=q_ref, d_ref=d_ref,
                        q_s_at=q_s_at, b_s_at=b_s_at, recv_at=recv_at)
        ask_qty = int(raw_qty)

    # Crossed or out-of-range book prices.
    if bid1 is not None and ask1 is not None and ask1 <= bid1:
        return make("FAULT", "DATA_MISSING", ask1=ask1, ask_qty=ask_qty, bid1=bid1, live_last=live_last,
                    q_ref=q_ref, d_ref=d_ref, q_s_at=q_s_at, b_s_at=b_s_at, recv_at=recv_at)
    if not _is_tick_multiple(live_last, tick_size) or (ask1 is not None and not _is_tick_multiple(ask1, tick_size)):
        aux.append("INVALID_TICK")
        return make("FAULT", "DATA_MISSING", ask1=ask1, ask_qty=ask_qty, bid1=bid1, live_last=live_last,
                    q_ref=q_ref, d_ref=d_ref, q_s_at=q_s_at, b_s_at=b_s_at, recv_at=recv_at)
    if limit_down is not None and live_last < limit_down:
        aux.append("BELOW_LIMIT_DOWN")
        return make("FAULT", "DATA_MISSING", ask1=ask1, ask_qty=ask_qty, bid1=bid1, live_last=live_last,
                    q_ref=q_ref, d_ref=d_ref, q_s_at=q_s_at, b_s_at=b_s_at, recv_at=recv_at)
    if limit_up is not None and (live_last > limit_up or (ask1 is not None and ask1 > limit_up)):
        aux.append("ABOVE_LIMIT_UP")
        return make("FAULT", "DATA_MISSING", ask1=ask1, ask_qty=ask_qty, bid1=bid1, live_last=live_last,
                    q_ref=q_ref, d_ref=d_ref, q_s_at=q_s_at, b_s_at=b_s_at, recv_at=recv_at)

    # Status gate verification (must pass before any formal market rejection / FILLABLE).
    if not status_info or not status_info.get("status_known"):
        return make("FAULT", "STATUS_UNKNOWN", ask1=ask1, ask_qty=ask_qty, bid1=bid1, live_last=live_last,
                    q_ref=q_ref, d_ref=d_ref, q_s_at=q_s_at, b_s_at=b_s_at, recv_at=recv_at)

    # Priority 2: LIMIT_POLICY when touching limit_up with visible ask liquidity.
    if limit_up is not None and (
        (ask1 is not None and ask1 >= limit_up and ask_qty is not None and ask_qty > 0)
        or (live_last >= limit_up and not ask_empty and ask_qty is not None and ask_qty > 0)
    ):
        return make("RESTRICTED", "LIMIT_POLICY", ask1=ask1, ask_qty=ask_qty, bid1=bid1, live_last=live_last,
                    q_ref=q_ref, d_ref=d_ref, q_s_at=q_s_at, b_s_at=b_s_at, recv_at=recv_at)

    # Priority 3: LIMIT_LOCKED (at limit_up with explicit empty ask).
    if limit_up is not None and live_last >= limit_up and ask_empty:
        return make("REJECTED", "LIMIT_LOCKED", bid1=bid1, live_last=live_last,
                    q_ref=q_ref, d_ref=d_ref, q_s_at=q_s_at, b_s_at=b_s_at, recv_at=recv_at)

    # Priority 4: CHASE_GUARD (stocks only; ETFs never apply stock chase thresholds).
    if asset_type == "STOCK" and defaults and defaults.get("chase_gain") is not None:
        thresh = defaults["chase_gain"]
        with localcontext(PRECISION):
            live_g = live_last / prev_close - Decimal(1)
            ask_g = (ask1 / prev_close - Decimal(1)) if ask1 is not None else None
        if live_g > thresh or (ask_g is not None and ask_g > thresh):
            return make("REJECTED", "CHASE_GUARD", ask1=ask1, ask_qty=ask_qty, bid1=bid1, live_last=live_last,
                        q_ref=q_ref, d_ref=d_ref, q_s_at=q_s_at, b_s_at=b_s_at, recv_at=recv_at)

    # Priority 5: NO_ASK (explicit empty ask, not limit-locked).
    if ask_empty:
        return make("REJECTED", "NO_ASK", bid1=bid1, live_last=live_last,
                    q_ref=q_ref, d_ref=d_ref, q_s_at=q_s_at, b_s_at=b_s_at, recv_at=recv_at)

    # Priority 6: THIN_BOOK (ask1 qty < frozen min_order_qty; never sum ask2..ask5).
    if ask_qty < sample_qty:
        return make("REJECTED", "THIN_BOOK", ask1=ask1, ask_qty=ask_qty, bid1=bid1, live_last=live_last,
                    q_ref=q_ref, d_ref=d_ref, q_s_at=q_s_at, b_s_at=b_s_at, recv_at=recv_at)

    # Priority 7: FILLABLE.
    return make(
        "FILLABLE",
        "FILLABLE",
        ask1=ask1,
        ask_qty=ask_qty,
        bid1=bid1,
        live_last=live_last,
        q_ref=q_ref,
        d_ref=d_ref,
        q_s_at=q_s_at,
        b_s_at=b_s_at,
        recv_at=recv_at,
        entry_price=ask1,
    )


def pair_source_skew_ok(entry_a, entry_b):
    """Return True if two entries' four source timestamps span <= 5 seconds (spec §4.1.5, A17)."""
    times = []
    for item in (entry_a, entry_b):
        if not item:
            return False
        qs = item.get("quote_source_at")
        bs = item.get("book_source_at")
        if qs is None or bs is None:
            return False
        times.extend((qs, bs))
    return (max(times) - min(times)).total_seconds() <= MAX_PAIR_SOURCE_SKEW_SECONDS
