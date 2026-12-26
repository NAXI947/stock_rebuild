"""P3-B dynamic exit simulation replay on stored 1m bars (spec §8, P0-2, P0-3, P1-8, A09, A10, A14, A21).

Reads only already-persisted minute bars and daily limits/status. Zero external calls,
never mutates stk_pen_outcomes. Only runs on FILLABLE STOCK entries (never ETFs).
"""
from dataclasses import dataclass
from datetime import date, datetime, time
from decimal import Decimal, ROUND_HALF_UP, localcontext
import json

from modules.strategy_hermes.ledger import encode, fingerprint
from modules.strategy_hermes.simulator import CHINA, PRECISION, moment

from . import EXIT_POLICY_VERSION, EXIT_TRUNCATE_OPEN_DAYS, STOCK_ROUNDTRIP_BPS
from .outcomes import net_return

QUANT_PX = Decimal("0.00000001")


@dataclass(frozen=True)
class ExitParams:
    sl: Decimal
    gain1: Decimal
    trail1: Decimal
    gain2: Decimal
    trail2: Decimal
    limit_up_break: Decimal

    def __post_init__(self):
        for name in ("sl", "gain1", "trail1", "gain2", "trail2", "limit_up_break"):
            val = getattr(self, name)
            if not isinstance(val, Decimal):
                raise ValueError(f"{name} must be Decimal")
            if not (Decimal("0") < val < Decimal("1")):
                raise ValueError(f"{name} must satisfy 0 < {name} < 1 (got {val})")
        if self.gain2 <= self.gain1:
            raise ValueError("gain2 must be strictly greater than gain1")

    def as_dict(self):
        return {
            "sl": str(self.sl), "gain1": str(self.gain1), "trail1": str(self.trail1),
            "gain2": str(self.gain2), "trail2": str(self.trail2),
            "limit_up_break": str(self.limit_up_break),
        }


MAINBOARD_EXIT = ExitParams(
    sl=Decimal("0.04"), gain1=Decimal("0.025"), trail1=Decimal("0.020"),
    gain2=Decimal("0.050"), trail2=Decimal("0.015"), limit_up_break=Decimal("0.015"),
)
GROWTH_EXIT = ExitParams(
    sl=Decimal("0.06"), gain1=Decimal("0.040"), trail1=Decimal("0.030"),
    gain2=Decimal("0.080"), trail2=Decimal("0.025"), limit_up_break=Decimal("0.025"),
)


def exit_params_for_board(board_type):
    if board_type == "MAINBOARD":
        return MAINBOARD_EXIT
    if board_type in ("CHINEXT", "STAR"):
        return GROWTH_EXIT
    raise ValueError(f"unsupported board_type for dynamic exit: {board_type}")


def compute_protection_line(entry_price, s_old, peak_new, params):
    """Pure update returning (new_line, new_tier) per §8.1 (unrounded comparison, only moves up)."""
    with localcontext(PRECISION):
        gain = peak_new / entry_price - Decimal(1)
        if gain < params.gain1:
            return s_old, 0
        if gain < params.gain2:
            cand = max(s_old, entry_price * Decimal("1.003"), peak_new * (Decimal(1) - params.trail1))
            return cand, 1
        cand = max(s_old, peak_new * (Decimal(1) - params.trail2))
        return cand, 2


def _normalize_bars(raw_bars, allowed_days):
    allowed = set(allowed_days)
    out = []
    for bar in raw_bars or ():
        ts = bar.get("bar_at")
        if isinstance(ts, str):
            ts = moment(ts)
        elif isinstance(ts, datetime):
            ts = ts.astimezone(CHINA)
        else:
            continue
        day_str = ts.date().isoformat()
        if day_str not in allowed:
            continue
        t_local = ts.time().replace(tzinfo=None)
        if t_local == time(9, 30):
            continue
        if not ((time(9, 30) < t_local <= time(11, 30)) or (time(13, 0) < t_local <= time(15, 0))):
            continue
        out.append({
            "bar_at": ts,
            "day": day_str,
            "time": t_local,
            "open": Decimal(str(bar["open"])),
            "high": Decimal(str(bar["high"])),
            "low": Decimal(str(bar["low"])),
            "close": Decimal(str(bar["close"])),
            "bar_ref": bar.get("bar_ref") or ts.isoformat(),
            "first_non_limit_down_price": (
                Decimal(str(bar["first_non_limit_down_price"]))
                if bar.get("first_non_limit_down_price") is not None else None
            ),
        })
    out.sort(key=lambda b: b["bar_at"])
    return out


def _tier_stop_reason(tier):
    if tier >= 2:
        return "TRAILING_STOP_T2"
    if tier == 1:
        return "TRAILING_STOP_T1"
    return "STOP_LOSS"


def _resolve_pending_exit(bars, start_idx, *, entry_price, daily_limits, daily_status,
                          deadline_day, roundtrip_bps, events, seq_start, trigger_at, trigger_reason):
    """Execute §8.3 pending exit simulation across [T+1..T+3] without ever touching T+4."""
    seq = seq_start
    blocked_since = None
    blocked_reason = None
    last_mark = None
    last_bar_at = None
    flags = []

    for bar in bars[start_idx:]:
        day_str = bar["day"]
        if day_str > deadline_day:
            break
        last_bar_at = bar["bar_at"]
        last_mark = bar["close"]

        st = (daily_status or {}).get(day_str) or "OK"
        if st == "HALTED":
            blocked_reason = "HALTED"
            blocked_since = blocked_since or day_str
            flags.append("HALTED")
            events.append({
                "seq": seq, "bar_ref": bar["bar_ref"], "event_at": bar["bar_at"],
                "event_kind": "BLOCKED_HALTED", "status": "HALTED", "flags": ["HALTED"],
            })
            seq += 1
            continue
        if st == "STATUS_UNKNOWN":
            blocked_reason = "STATUS_UNKNOWN"
            blocked_since = blocked_since or day_str
            flags.append("STATUS_UNKNOWN")
            continue
        if st == "CORP_ACTION_REVIEW":
            blocked_reason = "CORP_ACTION_REVIEW"
            blocked_since = blocked_since or day_str
            flags.append("CORP_ACTION_REVIEW")
            continue

        lims = (daily_limits or {}).get(day_str) or {}
        lim_down = Decimal(str(lims["limit_down"])) if lims.get("limit_down") is not None else None
        if lim_down is None:
            blocked_reason = "STATUS_UNKNOWN"
            blocked_since = blocked_since or day_str
            flags.append("MISSING_LIMIT_DOWN")
            continue

        # Case 1: open strictly above limit_down -> estimated fill at open.
        if bar["open"] > lim_down:
            exit_px = bar["open"].quantize(QUANT_PX, rounding=ROUND_HALF_UP)
            ret = net_return(exit_px, entry_price, roundtrip_bps)
            events.append({
                "seq": seq, "bar_ref": bar["bar_ref"], "event_at": bar["bar_at"],
                "event_kind": "EXIT_FILLED", "status": "EXITED_SIM", "flags": [],
                "evidence_ref": {"open": str(bar["open"]), "limit_down": str(lim_down), "price_source": "MINUTE_BAR_SIM"},
            })
            return {
                "exit_status": "EXITED_SIM",
                "blocked_reason": blocked_reason,
                "blocked_since": blocked_since,
                "exit_at": bar["bar_at"],
                "exit_trade_date": day_str,
                "price_source": "MINUTE_BAR_SIM",
                "exit_price": exit_px,
                "exit_ret_net": ret,
                "last_mark": last_mark,
                "last_mark_ret_net": net_return(last_mark, entry_price, roundtrip_bps),
                "last_bar_at": last_bar_at,
                "flags": list(dict.fromkeys(flags)),
            }

        # Case 2: open == limit_down and high > limit_down (opened intrabar).
        if bar["high"] > lim_down:
            tick_px = bar.get("first_non_limit_down_price")
            if tick_px is not None and tick_px > lim_down:
                exit_px = tick_px.quantize(QUANT_PX, rounding=ROUND_HALF_UP)
                ret = net_return(exit_px, entry_price, roundtrip_bps)
                events.append({
                    "seq": seq, "bar_ref": bar["bar_ref"], "event_at": bar["bar_at"],
                    "event_kind": "EXIT_RELEASE_TICK", "status": "EXITED_SIM", "flags": [],
                    "evidence_ref": {"first_non_limit_down_price": str(tick_px), "price_source": "TICK_RELEASE"},
                })
                return {
                    "exit_status": "EXITED_SIM",
                    "blocked_reason": blocked_reason,
                    "blocked_since": blocked_since,
                    "exit_at": bar["bar_at"],
                    "exit_trade_date": day_str,
                    "price_source": "TICK_RELEASE",
                    "exit_price": exit_px,
                    "exit_ret_net": ret,
                    "last_mark": last_mark,
                    "last_mark_ret_net": net_return(last_mark, entry_price, roundtrip_bps),
                    "last_bar_at": last_bar_at,
                    "flags": list(dict.fromkeys(flags)),
                }
            flags.append("RELEASE_PRICE_UNKNOWN")
            blocked_since = blocked_since or day_str
            blocked_reason = "EXIT_PENDING_LIMIT_DOWN"
            events.append({
                "seq": seq, "bar_ref": bar["bar_ref"], "event_at": bar["bar_at"],
                "event_kind": "RELEASE_PRICE_UNKNOWN", "status": "RELEASE_PRICE_UNKNOWN",
                "flags": ["RELEASE_PRICE_UNKNOWN"],
                "evidence_ref": {"open": str(bar["open"]), "high": str(bar["high"]), "limit_down": str(lim_down)},
            })
            return {
                "exit_status": "RELEASE_PRICE_UNKNOWN",
                "blocked_reason": blocked_reason,
                "blocked_since": blocked_since,
                "exit_at": bar["bar_at"],
                "exit_trade_date": day_str,
                "price_source": None,
                "exit_price": None,
                "exit_ret_net": None,
                "last_mark": last_mark,
                "last_mark_ret_net": net_return(last_mark, entry_price, roundtrip_bps),
                "last_bar_at": last_bar_at,
                "flags": list(dict.fromkeys(flags)),
            }

        # Case 3: locked at limit_down throughout this bar.
        blocked_since = blocked_since or day_str
        blocked_reason = "EXIT_PENDING_LIMIT_DOWN"
        if "LIMIT_DOWN_BLOCKED" not in flags:
            flags.append("LIMIT_DOWN_BLOCKED")
        events.append({
            "seq": seq, "bar_ref": bar["bar_ref"], "event_at": bar["bar_at"],
            "event_kind": "BLOCKED_LIMIT_DOWN", "status": "EXIT_PENDING_LIMIT_DOWN",
            "flags": ["LIMIT_DOWN_BLOCKED"],
        })
        seq += 1

    # Reached end of available bars up to T+3 without a usable release price.
    reached_deadline = last_bar_at is not None and last_bar_at.date().isoformat() == deadline_day and last_bar_at.time().replace(tzinfo=None) >= time(15, 0)
    final_status = "CENSORED_T3" if reached_deadline else (
        blocked_reason if blocked_reason in ("HALTED", "STATUS_UNKNOWN", "CORP_ACTION_REVIEW", "EXIT_PENDING_LIMIT_DOWN") else "DATA_GAP"
    )
    return {
        "exit_status": final_status,
        "blocked_reason": blocked_reason,
        "blocked_since": blocked_since,
        "exit_at": None,
        "exit_trade_date": None,
        "price_source": None,
        "exit_price": None,
        "exit_ret_net": None,
        "last_mark": last_mark,
        "last_mark_ret_net": net_return(last_mark, entry_price, roundtrip_bps) if last_mark is not None else None,
        "last_bar_at": last_bar_at,
        "flags": list(dict.fromkeys(flags)),
    }


def simulate_exit(
    *,
    entry_price,
    board_type,
    params=None,
    trade_date,
    window_days,
    raw_bars,
    daily_limits,
    daily_status=None,
    roundtrip_bps=STOCK_ROUNDTRIP_BPS,
):
    """Pure simulation of spec §8.1-8.3 on [T+1, T+2, T+3] minute bars.

    ``window_days`` must be the ordered trading days strictly after T (up to 3 sessions).
    """
    ep = Decimal(str(entry_price))
    if ep <= 0:
        raise ValueError("entry_price must be positive")
    cfg = exit_params_for_board(board_type) if params is None else params
    if not isinstance(cfg, ExitParams):
        raise ValueError("params must be an ExitParams instance")
    days = sorted(d for d in window_days if d > trade_date)[:EXIT_TRUNCATE_OPEN_DAYS]
    if not days:
        raise ValueError("window_days must contain at least T+1")
    target_day = days[0]
    deadline_day = days[-1]

    bars = _normalize_bars(raw_bars, days)
    with localcontext(PRECISION):
        s_line = ep * (Decimal(1) - cfg.sl)
    peak = ep
    tier = 0
    prev_sealed_limit_up = False
    flags = []
    events = []
    seq = 1
    trigger_at = None
    trigger_reason = None
    trigger_idx = None
    last_bar_at = None
    last_mark = None

    for idx, bar in enumerate(bars):
        day_str = bar["day"]
        last_bar_at = bar["bar_at"]
        last_mark = bar["close"]
        if day_str != target_day:
            # T+2/T+3 only used to execute already-triggered exits.
            break

        lims = (daily_limits or {}).get(day_str) or {}
        lim_up = Decimal(str(lims["limit_up"])) if lims.get("limit_up") is not None else None
        s_old = s_line
        old_peak = peak
        old_tier = tier

        # Step 2: check existing protection line against low BEFORE updating peak/line.
        stop_hit = bar["low"] <= s_old
        peak_candidate = max(old_peak, bar["high"])
        cand_line, cand_tier = compute_protection_line(ep, s_old, peak_candidate, cfg)
        tp_cond = (cand_tier > old_tier) or (cand_line > s_old) or (
            prev_sealed_limit_up and lim_up is not None
            and bar["low"] <= lim_up * (Decimal(1) - cfg.limit_up_break)
        )

        if stop_hit:
            if tp_cond:
                flags.append("AMBIGUOUS_INTRABAR")
            trigger_at = bar["bar_at"]
            trigger_reason = _tier_stop_reason(old_tier)
            trigger_idx = idx + 1
            events.append({
                "seq": seq, "bar_ref": bar["bar_ref"], "event_at": bar["bar_at"],
                "event_kind": "TRIGGER_STOP", "old_line": s_old, "new_line": s_old,
                "old_peak": old_peak, "new_peak": old_peak,
                "flags": ["AMBIGUOUS_INTRABAR"] if tp_cond else [],
                "status": "TRIGGERED",
                "evidence_ref": {"low": str(bar["low"]), "s_old": str(s_old), "reason": trigger_reason},
            })
            seq += 1
            break

        # Step 3: limit-up break (only if previous bar closed at limit_up).
        if prev_sealed_limit_up and lim_up is not None:
            with localcontext(PRECISION):
                break_px = lim_up * (Decimal(1) - cfg.limit_up_break)
            if bar["low"] <= break_px:
                trigger_at = bar["bar_at"]
                trigger_reason = "LIMIT_UP_BREAK"
                trigger_idx = idx + 1
                events.append({
                    "seq": seq, "bar_ref": bar["bar_ref"], "event_at": bar["bar_at"],
                    "event_kind": "TRIGGER_LIMIT_UP_BREAK", "old_line": s_old, "new_line": s_old,
                    "old_peak": old_peak, "new_peak": peak_candidate, "flags": [],
                    "status": "TRIGGERED",
                    "evidence_ref": {"low": str(bar["low"]), "break_px": str(break_px)},
                })
                seq += 1
                break

        # Step 4: 14:50 forced time exit (stop-loss already checked above and takes precedence).
        if bar["time"] >= time(14, 50):
            trigger_at = bar["bar_at"]
            trigger_reason = "TIME_EXIT"
            trigger_idx = idx + 1
            events.append({
                "seq": seq, "bar_ref": bar["bar_ref"], "event_at": bar["bar_at"],
                "event_kind": "TRIGGER_TIME_EXIT", "old_line": s_old, "new_line": s_old,
                "old_peak": old_peak, "new_peak": old_peak, "flags": [],
                "status": "TRIGGERED",
            })
            seq += 1
            break

        # Step 4b: bar completed without exit -> update peak & protection line (effective next bar).
        peak = peak_candidate
        s_line, tier = cand_line, max(old_tier, cand_tier)
        if s_line > s_old:
            new_line_breached = bar["low"] <= s_line
            if new_line_breached:
                flags.append("AMBIGUOUS_INTRABAR")
            events.append({
                "seq": seq, "bar_ref": bar["bar_ref"], "event_at": bar["bar_at"],
                "event_kind": "LINE_RAISED", "old_line": s_old, "new_line": s_line,
                "old_peak": old_peak, "new_peak": peak,
                "flags": ["AMBIGUOUS_INTRABAR"] if new_line_breached else [],
                "status": "ACTIVE",
            })
            seq += 1

        # Update limit-up seal proxy (close == limit_up; high-only touch does not count).
        prev_sealed_limit_up = (lim_up is not None and bar["close"] == lim_up)
        if prev_sealed_limit_up and "LIMIT_UP_SEALED" not in flags:
            flags.append("LIMIT_UP_SEALED")

    # Compute fixed 14:50 time-exit control using identical pending-exit rules.
    control_idx = next((i + 1 for i, b in enumerate(bars) if b["day"] == target_day and b["time"] >= time(14, 50)), None)
    time_control = None
    if control_idx is not None:
        ctrl_events = []
        ctrl_res = _resolve_pending_exit(
            bars, control_idx, entry_price=ep, daily_limits=daily_limits, daily_status=daily_status,
            deadline_day=deadline_day, roundtrip_bps=roundtrip_bps, events=ctrl_events, seq_start=1,
            trigger_at=bars[control_idx - 1]["bar_at"], trigger_reason="TIME_EXIT",
        )
        time_control = {
            "exit_status": ctrl_res["exit_status"],
            "exit_price": str(ctrl_res["exit_price"]) if ctrl_res["exit_price"] is not None else None,
            "exit_ret_net": str(ctrl_res["exit_ret_net"]) if ctrl_res["exit_ret_net"] is not None else None,
            "exit_at": ctrl_res["exit_at"].isoformat() if ctrl_res["exit_at"] else None,
            "blocked_reason": ctrl_res["blocked_reason"],
        }

    if trigger_at is None:
        return {
            "params_hash": fingerprint(cfg.as_dict()),
            "board_type": board_type,
            "target_day": target_day,
            "deadline_day": deadline_day,
            "peak": peak.quantize(QUANT_PX, rounding=ROUND_HALF_UP),
            "line": s_line.quantize(QUANT_PX, rounding=ROUND_HALF_UP),
            "tier": tier,
            "last_bar_at": last_bar_at,
            "trigger_at": None,
            "trigger_reason": None,
            "flags": list(dict.fromkeys(flags)),
            "exit_status": "DATA_GAP",
            "blocked_reason": None,
            "blocked_since": None,
            "exit_at": None,
            "exit_trade_date": None,
            "price_source": None,
            "exit_price": None,
            "exit_ret_net": None,
            "last_mark": last_mark,
            "last_mark_ret_net": net_return(last_mark, ep, roundtrip_bps) if last_mark is not None else None,
            "time_exit_control": time_control,
            "events": events,
        }

    exec_res = _resolve_pending_exit(
        bars, trigger_idx, entry_price=ep, daily_limits=daily_limits, daily_status=daily_status,
        deadline_day=deadline_day, roundtrip_bps=roundtrip_bps, events=events, seq_start=seq,
        trigger_at=trigger_at, trigger_reason=trigger_reason,
    )
    all_flags = list(dict.fromkeys(flags + exec_res["flags"]))
    return {
        "params_hash": fingerprint(cfg.as_dict()),
        "board_type": board_type,
        "target_day": target_day,
        "deadline_day": deadline_day,
        "peak": peak.quantize(QUANT_PX, rounding=ROUND_HALF_UP),
        "line": s_line.quantize(QUANT_PX, rounding=ROUND_HALF_UP),
        "tier": tier,
        "last_bar_at": exec_res["last_bar_at"] or last_bar_at,
        "trigger_at": trigger_at,
        "trigger_reason": trigger_reason,
        "flags": all_flags,
        "exit_status": exec_res["exit_status"],
        "blocked_reason": exec_res["blocked_reason"],
        "blocked_since": exec_res["blocked_since"],
        "exit_at": exec_res["exit_at"],
        "exit_trade_date": exec_res["exit_trade_date"],
        "price_source": exec_res["price_source"],
        "exit_price": exec_res["exit_price"],
        "exit_ret_net": exec_res["exit_ret_net"],
        "last_mark": exec_res["last_mark"],
        "last_mark_ret_net": exec_res["last_mark_ret_net"],
        "time_exit_control": time_control,
        "events": events,
    }


def _json(val):
    if val is None:
        return None
    if isinstance(val, (str, bytes)):
        return json.loads(val, parse_float=str)
    return val


def replay_due_exits(ledger, calendar_days, *, now=None, exit_policy_version=EXIT_POLICY_VERSION, limit=50):
    """Persist sim_exits & exit_events from already-stored 1m bars. Zero external requests."""
    from .exit_thresholds import params
    from modules.strategy_hermes.stage2 import market_regime

    ns = ledger.ns
    now_dt = (now or datetime.now(CHINA)).astimezone(CHINA)
    ordered_days = sorted({str(d) for d in calendar_days})
    created = 0

    with ledger._connect() as conn, conn.transaction():
        rows = conn.execute(
            """SELECT e.id, e.run_id, e.symbol, e.entry_price, e.roundtrip_bps, e.rule_ref,
                      r.trade_date, c.board_type, e.decision_at, p.version, p.parameters
               FROM stk_pen_entries e
               JOIN stk_pen_runs r ON r.ns = e.ns AND r.id = e.run_id
               LEFT JOIN stk_pen_candidates c ON c.ns = e.ns AND c.run_id = e.run_id AND c.stock_code = e.symbol
               LEFT JOIN LATERAL (
                   SELECT version, parameters FROM stk_pen_exit_parameter_sets p
                   WHERE p.ns=e.ns AND p.applied_at <= e.decision_at
                   ORDER BY p.applied_at DESC, p.version DESC LIMIT 1
               ) p ON true
               WHERE e.decision_at <= %s AND e.ns = %s AND e.status = 'FILLABLE' AND e.asset_type = 'STOCK'
                 AND NOT EXISTS (
                     SELECT 1 FROM stk_pen_sim_exits s
                     WHERE s.ns = e.ns AND s.entry_id = e.id AND s.exit_policy_version = %s
                       AND s.exit_status IN ('EXITED_SIM', 'CENSORED_T3', 'RELEASE_PRICE_UNKNOWN')
                 )
               ORDER BY r.trade_date ASC, e.id ASC
               LIMIT %s""",
            (now_dt, ns, exit_policy_version, limit),
        ).fetchall()

        regimes = {}
        for entry_id, run_id, symbol, entry_px, bps, rule_ref, t_date, board_type, decision, version, raw_params in rows:
            t_str = t_date.isoformat() if isinstance(t_date, date) else str(t_date)
            later_days = [d for d in ordered_days if d > t_str][:EXIT_TRUNCATE_OPEN_DAYS]
            if not later_days or not board_type or board_type not in ("MAINBOARD", "CHINEXT", "STAR"):
                continue

            cfg = regime = None
            if version is not None:
                previous = [d for d in ordered_days if d < t_str]
                if not previous:
                    continue
                key = (previous[-1], decision)
                if key not in regimes:
                    regimes[key] = market_regime.classify(
                        market_regime.stored_series(conn, at=decision), previous[-1], "DUAL")
                if regimes[key]["flags"]:
                    continue
                regime = regimes[key]["market_regime"]
                cfg = params(_json(raw_params)[board_type][regime])
            obs_rows = conn.execute(
                """SELECT trade_date, batch_id, payload FROM stk_pen_observations
                   WHERE ns = %s AND symbol = %s AND dataset = 'KLINE_1M' AND trade_date = ANY(%s::date[]) AND available_at <= %s
                     AND source_at<=received_at AND received_at<=available_at AND quality='VALID'
                   ORDER BY trade_date ASC, available_at DESC, batch_id DESC""",
                (ns, symbol, later_days, now_dt),
            ).fetchall()
            bars_by_day = {}
            batches = []
            for d_val, bid, raw in obs_rows:
                ds = d_val.isoformat() if isinstance(d_val, date) else str(d_val)
                if ds in bars_by_day:
                    continue
                bars_by_day[ds] = (_json(raw) or {}).get("bars") or []
                batches.append(bid)
            all_bars = [b for ds in later_days for b in bars_by_day.get(ds, ())
                        if b.get("bar_at") and moment(b["bar_at"]) <= now_dt]

            # Never substitute entry-day limits for a later trading session.
            daily_limits = {}
            inst_rows = conn.execute(
                """SELECT DISTINCT ON (trade_date) trade_date, payload FROM stk_pen_observations
                   WHERE ns = %s AND symbol = %s AND dataset = 'INSTRUMENT' AND trade_date = ANY(%s::date[]) AND available_at <= %s
                     AND source_at<=received_at AND received_at<=available_at AND quality='VALID'
                   ORDER BY trade_date ASC, available_at DESC, batch_id DESC""",
                (ns, symbol, later_days, now_dt),
            ).fetchall()
            for d_val, raw in inst_rows:
                ds = d_val.isoformat() if isinstance(d_val, date) else str(d_val)
                payload = _json(raw) or {}
                daily_limits[ds] = {"limit_up": payload.get("limit_up"), "limit_down": payload.get("limit_down")}

            sim = simulate_exit(
                entry_price=entry_px, board_type=board_type, trade_date=t_str, params=cfg,
                window_days=later_days, raw_bars=all_bars, daily_limits=daily_limits,
                roundtrip_bps=Decimal(str(bps)) if bps is not None else STOCK_ROUNDTRIP_BPS,
            )
            src_hash = fingerprint([entry_id, version, regime, sim["params_hash"], batches, daily_limits,
                                    sim["exit_status"], str(sim["exit_price"]), str(sim["last_bar_at"]),
                                    str(sim["trigger_at"]), str(sim["line"]), str(sim["peak"])])
            prev = conn.execute(
                "SELECT revision, source_hash FROM stk_pen_sim_exits WHERE ns=%s AND entry_id=%s AND exit_policy_version=%s ORDER BY revision DESC LIMIT 1",
                (ns, entry_id, exit_policy_version),
            ).fetchone()
            if prev and prev[1] == src_hash:
                continue
            next_rev = 0 if prev is None else prev[0] + 1

            sim_id = conn.execute(
                """INSERT INTO stk_pen_sim_exits (
                       ns, entry_id, run_id, trade_date, exit_policy_version, revision,
                       params_hash, board_type, target_day, deadline_day, peak, line, tier,
                       last_bar_at, trigger_at, trigger_reason, flags, exit_status,
                       blocked_reason, blocked_since, exit_at, exit_trade_date, price_source,
                       exit_price, exit_ret_net, last_mark, last_mark_ret_net, time_exit_control,
                       source_hash, available_at, stock_version, stock_regime
                   ) VALUES (%s,%s,%s,%s::date,%s,%s,%s,%s,%s::date,%s::date,%s,%s,%s,%s,%s,%s,%s::jsonb,%s,
                             %s,%s::date,%s,%s::date,%s,%s,%s,%s,%s,%s::jsonb,%s,%s,%s,%s)
                   RETURNING id""",
                (
                    ns, entry_id, run_id, t_str, exit_policy_version, next_rev,
                    sim["params_hash"], sim["board_type"], sim["target_day"], sim["deadline_day"],
                    sim["peak"], sim["line"], sim["tier"], sim["last_bar_at"],
                    sim["trigger_at"], sim["trigger_reason"], encode(sim["flags"]), sim["exit_status"],
                    sim["blocked_reason"], sim["blocked_since"], sim["exit_at"], sim["exit_trade_date"],
                    sim["price_source"], sim["exit_price"], sim["exit_ret_net"],
                    sim["last_mark"], sim["last_mark_ret_net"],
                    encode(sim["time_exit_control"]) if sim["time_exit_control"] is not None else None,
                    src_hash, now_dt, version, regime,
                ),
            ).fetchone()[0]
            for ev in sim["events"]:
                conn.execute(
                    """INSERT INTO stk_pen_exit_events (
                           ns, sim_exit_id, seq, bar_ref, event_at, event_kind,
                           old_line, new_line, old_peak, new_peak, flags, status, evidence_ref
                       ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb,%s,%s::jsonb)""",
                    (
                        ns, sim_id, ev["seq"], ev.get("bar_ref"), ev["event_at"], ev["event_kind"],
                        ev.get("old_line"), ev.get("new_line"), ev.get("old_peak"), ev.get("new_peak"),
                        encode(ev.get("flags") or []), ev["status"], encode(ev.get("evidence_ref") or {}),
                    ),
                )
            from .sampling import _emit_outbox
            _emit_outbox(conn, ns, f"stock-sim-exit:{sim_id}", run_id, now_dt,
                         {"entry_id": entry_id, "stock_version": version, "status": sim["exit_status"]})
            created += 1
    return {"sim_exits_written": created}
