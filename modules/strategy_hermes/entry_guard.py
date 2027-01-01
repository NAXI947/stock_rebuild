"""D2: 首仓买点保护（锚价封顶、超价等待回带、高位 VWAP、量价脉冲观察）与 P0 基线冻结。"""

from copy import deepcopy
from decimal import Decimal as D, ROUND_FLOOR
import re

from . import ratchet_v22 as exits
from .ledger import fingerprint
from .simulator import decimal

ENTRY_GUARD_VERSION = "entry-guard-v1"
VALID_MODES = ("OFF", "SHADOW", "ENFORCE")
SHADOW_ONLY_MODES = ("OFF", "SHADOW")
ALLOWED_ENFORCE_PATHS = ("REPORT_ENTRY",)

ENTRY_GUARD_DEFAULTS = dict(
    anchor_cap=dict(
        mode="OFF",
        max_anchor_gap_morning="0.004",
        max_anchor_gap_intraday="0.004",
        tick_size="0.001",
        paths=["REPORT_ENTRY"],
    ),
    wait_recovery=dict(
        mode="OFF",
        wait_seconds=90,
        recheck_samples=2,
    ),
    high_vwap=dict(
        mode="SHADOW",
        high_vwap_gap="0.005",
    ),
    pulse_support=dict(
        mode="SHADOW",
        windows_seconds=[30, 60, 180],
    ),
)

_DEC_RE = re.compile(r"0(?:\.\d{1,6})?\Z")


def default_entry_guard():
    return deepcopy(ENTRY_GUARD_DEFAULTS)


def _check_decimal(raw, low, high):
    if not isinstance(raw, str) or not _DEC_RE.fullmatch(raw):
        raise ValueError("INVALID_ENTRY_GUARD_DECIMAL")
    val = D(raw)
    if not D(low) <= val <= D(high):
        raise ValueError("INVALID_ENTRY_GUARD_RANGE")
    return val


def validate_entry_guard(cfg):
    """Validate etf-policy-3 entry_guard block with strict server-side enforce bounds."""
    if not isinstance(cfg, dict) or set(cfg) != set(ENTRY_GUARD_DEFAULTS):
        raise ValueError("INVALID_ENTRY_GUARD_KEYS")
    cap = cfg["anchor_cap"]
    wait = cfg["wait_recovery"]
    high = cfg["high_vwap"]
    pulse = cfg["pulse_support"]
    if not all(isinstance(x, dict) for x in (cap, wait, high, pulse)):
        raise ValueError("INVALID_ENTRY_GUARD_TYPE")
    if set(cap) != set(ENTRY_GUARD_DEFAULTS["anchor_cap"]):
        raise ValueError("INVALID_ENTRY_GUARD_CAP_KEYS")
    if set(wait) != set(ENTRY_GUARD_DEFAULTS["wait_recovery"]):
        raise ValueError("INVALID_ENTRY_GUARD_WAIT_KEYS")
    if set(high) != set(ENTRY_GUARD_DEFAULTS["high_vwap"]):
        raise ValueError("INVALID_ENTRY_GUARD_HIGH_KEYS")
    if set(pulse) != set(ENTRY_GUARD_DEFAULTS["pulse_support"]):
        raise ValueError("INVALID_ENTRY_GUARD_PULSE_KEYS")

    if cap["mode"] not in VALID_MODES or wait["mode"] != cap["mode"]:
        # 封顶与等待必须配套校验
        raise ValueError("INVALID_ENTRY_GUARD_MODE_PAIR")
    if high["mode"] not in SHADOW_ONLY_MODES or pulse["mode"] not in SHADOW_ONLY_MODES:
        # 首期服务端禁止高位/脉冲开启执行模式
        raise ValueError("ENTRY_GUARD_ENFORCE_FORBIDDEN")

    paths = cap["paths"]
    if (not isinstance(paths, list) or not paths
            or any(p not in ALLOWED_ENFORCE_PATHS for p in paths)
            or len(set(paths)) != len(paths)):
        # 首期禁止为 ADD 开启首仓保护执行模式
        raise ValueError("ENTRY_GUARD_PATH_FORBIDDEN")

    _check_decimal(cap["max_anchor_gap_morning"], "0.0005", "0.05")
    _check_decimal(cap["max_anchor_gap_intraday"], "0.0005", "0.05")
    _check_decimal(cap["tick_size"], "0.0001", "0.1")

    if type(wait["wait_seconds"]) is not int or not 10 <= wait["wait_seconds"] <= 300:
        raise ValueError("INVALID_ENTRY_GUARD_WAIT_SECONDS")
    if type(wait["recheck_samples"]) is not int or not 1 <= wait["recheck_samples"] <= 5:
        raise ValueError("INVALID_ENTRY_GUARD_RECHECK_SAMPLES")

    _check_decimal(high["high_vwap_gap"], "0.0005", "0.05")

    windows = pulse["windows_seconds"]
    if (not isinstance(windows, list) or not windows or len(windows) > 6
            or any(type(w) is not int or not 5 <= w <= 600 for w in windows)
            or windows != sorted(set(windows))):
        raise ValueError("INVALID_ENTRY_GUARD_WINDOWS")
    return deepcopy(cfg)


def make_opportunity_id(ns, report_id, sector, etf, path="REPORT_ENTRY"):
    return "opp-" + fingerprint([ns or "", report_id or "", sector or "", etf or "", path])[:24]


def floor_tick(price, tick_size="0.001"):
    px = decimal(str(price))
    tick = decimal(str(tick_size or "0.001"))
    if tick <= 0:
        raise ValueError("tick_size must be positive")
    floored = (px / tick).to_integral_value(rounding=ROUND_FLOOR) * tick
    return floored.quantize(tick)


def compute_anchor_cap(anchor_price, slot, cfg=None):
    """Floor anchor * (1 + gap) to tick_size without ever rounding upward."""
    cap_cfg = ((cfg or {}).get("anchor_cap") or ENTRY_GUARD_DEFAULTS["anchor_cap"])
    gap_raw = cap_cfg["max_anchor_gap_morning"] if slot == "09:35" else cap_cfg["max_anchor_gap_intraday"]
    gap = decimal(str(gap_raw))
    tick = str(cap_cfg.get("tick_size") or "0.001")
    anchor = decimal(str(anchor_price))
    if anchor <= 0:
        raise ValueError("positive anchor_price required")
    return floor_tick(anchor * (D(1) + gap), tick)


def p0_baseline_snapshot(state, *, fallback_defaults=None):
    """Freeze implicit P0 baseline even when policy_version is absent."""
    revision = state.get("strategy_revision") or {}
    policy = state.get("strategy_policy") or (fallback_defaults(revision) if fallback_defaults else {})
    payload = dict(
        revision_id=revision.get("id"),
        parameters=state.get("parameters"),
        execution_rules=state.get("execution_rules"),
        policy_version=state.get("policy_version", 0),
        policy=policy,
        guard_version=ENTRY_GUARD_VERSION,
    )
    baseline_id = "P0-" + fingerprint(payload)[:20]
    return dict(baseline_id=baseline_id, **payload)


def evaluate_high_vwap(quote, cfg=None):
    """Shadow observation: ask1 at known day high and >= high_vwap_gap above intraday VWAP."""
    high_cfg = ((cfg or {}).get("high_vwap") or ENTRY_GUARD_DEFAULTS["high_vwap"])
    gap = decimal(str(high_cfg.get("high_vwap_gap") or "0.005"))
    if not isinstance(quote, dict):
        return dict(status="UNKNOWN", reason="MISSING_QUOTE", triggered=False)
    avg = exits.vwap(quote)
    raw_ask = quote.get("ask1_cny") or quote.get("price_cny")
    if avg is None or avg <= 0 or not raw_ask:
        return dict(status="UNKNOWN", reason="VWAP_UNAVAILABLE", triggered=False, vwap=str(avg) if avg else None)
    try:
        ask = decimal(str(raw_ask))
        candidates = [ask]
        for k in ("price_cny", "high_cny"):
            if quote.get(k):
                candidates.append(decimal(str(quote[k])))
        known_high = max(candidates)
    except ValueError:
        return dict(status="UNKNOWN", reason="INVALID_PRICE", triggered=False)
    ratio = (ask / avg) - D(1)
    triggered = ask >= known_high and ratio >= gap
    return dict(
        status="EVALUATED",
        triggered=triggered,
        verdict="WOULD_FLAG" if triggered else "PASS",
        reason="HIGH_ABOVE_VWAP" if triggered else None,
        ask1_cny=str(ask),
        known_high_cny=str(known_high),
        vwap_cny=str(avg.quantize(D("0.00001"))),
        vwap_gap_ratio=str(ratio.quantize(D("0.000001"))),
        threshold=str(gap),
    )


def entry_guard_preview_items(anchors, cfg):
    """Compute effective floored cap and realized gap per anchor for policy preview."""
    cap_cfg = cfg["anchor_cap"]
    tick = str(cap_cfg.get("tick_size") or "0.001")
    out = []
    for item in anchors:
        anchor = decimal(str(item["anchor_price"]))
        if anchor <= 0:
            continue
        morning_cap = compute_anchor_cap(str(anchor), "09:35", cfg)
        intraday_cap = compute_anchor_cap(str(anchor), "10:35", cfg)
        out.append(dict(
            etf=item.get("etf"),
            anchor_price=str(anchor),
            tick_size=tick,
            morning_cap=str(morning_cap),
            morning_effective_gap=str(((morning_cap / anchor) - D(1)).quantize(D("0.000001"))),
            intraday_cap=str(intraday_cap),
            intraday_effective_gap=str(((intraday_cap / anchor) - D(1)).quantize(D("0.000001"))),
        ))
    return out
