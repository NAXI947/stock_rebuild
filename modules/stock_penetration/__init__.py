"""ETF Penetration Stock & T+1 Selection Verification System (v1.4 frozen spec).

Strictly read-only research package: zero direct supplier HTTP/SDK imports, zero
writes to live ETF account or QMT bridge state. External observations are always
requested via stk_pen_demands and fulfilled by the shared collector layer.
"""
from dataclasses import dataclass
from decimal import Decimal
import os

from modules.strategy_hermes.ledger import fingerprint

STRATEGY_VERSION = "v1.4"
LABEL_VERSION = "fixed_t1_v1"
EXIT_POLICY_VERSION = "sim_exit_v1"
DATASET_NAME = "stock-penetration"
TOPIC_DATASETS = "datasets"
CONTRACT_ELIGIBLE_ENTRIES = "eligible-entries-v1"

SLOTS = ("09:35", "10:35", "13:05", "14:05", "14:30")
MODES = ("FORWARD", "REPLAY")
TRACKS = ("ETF", "TOP_WEIGHT", "PURE", "FUSED")
R2_TRACKS = ("PURE", "FUSED")
R2_REASONS = frozenset({"LIMIT_LOCKED", "CHASE_GUARD", "NO_ASK", "THIN_BOOK", "LIMIT_POLICY"})

STOCK_ROUNDTRIP_BPS = Decimal("15")
ETF_ROUNDTRIP_BPS = Decimal("4")
ADV5_MIN_CNY = Decimal("200000000")
TOP_N_CONSTITUENTS = 15

MAX_QUOTE_AGE_SECONDS = 120
MAX_STOCK_ETF_SKEW_SECONDS = 60
FIRST_SEEN_MAX_AFTER_PLANNED_SECONDS = 600
FIRST_SEEN_MAX_AFTER_JOB_UPDATE_SECONDS = 60
SAMPLING_WINDOW_SECONDS = 30
MAX_RECEIVE_LATENCY_SECONDS = 10
MAX_QUOTE_BOOK_SKEW_SECONDS = 5
MAX_PAIR_SOURCE_SKEW_SECONDS = 5

MAINBOARD_SOFT_PEN_GAIN = Decimal("0.055")
MAINBOARD_CHASE_GAIN = Decimal("0.07")
GROWTH_SOFT_PEN_GAIN = Decimal("0.10")
GROWTH_CHASE_GAIN = Decimal("0.13")
SOFT_PENALTY_POINTS = Decimal("15")

BUCKET_LOW_UPPER = Decimal("0.01")
BUCKET_HIGH_LOWER = Decimal("0.03")

ENTRY_PHASES = frozenset({"NEW", "STRENGTHEN"})
FILL_BACKFILL_MAX_OPEN_DAYS = 3
EXIT_TRUNCATE_OPEN_DAYS = 3

SWITCH_NAMES = (
    "STK_PEN_ENABLED",
    "STK_PEN_SAMPLING",
    "STK_PEN_FIXED",
    "STK_PEN_EXIT_REPLAY",
)


def _parse_bool_env(mapping, name):
    raw = str(mapping.get(name, "false")).strip().lower()
    if raw not in ("true", "false"):
        raise ValueError(f"{name} requires true or false")
    return raw == "true"


@dataclass(frozen=True)
class PenetrationSwitches:
    enabled: bool = False
    sampling: bool = False
    fixed: bool = False
    exit_replay: bool = False

    @classmethod
    def from_env(cls, env=None):
        source = os.environ if env is None else env
        return cls(
            enabled=_parse_bool_env(source, "STK_PEN_ENABLED"),
            sampling=_parse_bool_env(source, "STK_PEN_SAMPLING"),
            fixed=_parse_bool_env(source, "STK_PEN_FIXED"),
            exit_replay=_parse_bool_env(source, "STK_PEN_EXIT_REPLAY"),
        )

    @property
    def p1_active(self):
        return self.enabled

    @property
    def p2_active(self):
        return self.enabled and self.sampling

    @property
    def p3_fixed_active(self):
        return self.enabled and self.fixed

    @property
    def p3_exit_active(self):
        return self.enabled and self.exit_replay

    def as_dict(self):
        return {
            "STK_PEN_ENABLED": self.enabled,
            "STK_PEN_SAMPLING": self.sampling,
            "STK_PEN_FIXED": self.fixed,
            "STK_PEN_EXIT_REPLAY": self.exit_replay,
        }


def frozen_parameters():
    return {
        "strategy_version": STRATEGY_VERSION,
        "label_version": LABEL_VERSION,
        "exit_policy_version": EXIT_POLICY_VERSION,
        "top_n": TOP_N_CONSTITUENTS,
        "adv5_min_cny": str(ADV5_MIN_CNY),
        "right_cutoff_time": "09:25:00+08:00",
        "max_quote_age_seconds": MAX_QUOTE_AGE_SECONDS,
        "max_stock_etf_skew_seconds": MAX_STOCK_ETF_SKEW_SECONDS,
        "sampling_window_seconds": SAMPLING_WINDOW_SECONDS,
        "max_receive_latency_seconds": MAX_RECEIVE_LATENCY_SECONDS,
        "max_quote_book_skew_seconds": MAX_QUOTE_BOOK_SKEW_SECONDS,
        "max_pair_source_skew_seconds": MAX_PAIR_SOURCE_SKEW_SECONDS,
        "mainboard_soft_pen_gain": str(MAINBOARD_SOFT_PEN_GAIN),
        "mainboard_chase_gain": str(MAINBOARD_CHASE_GAIN),
        "growth_soft_pen_gain": str(GROWTH_SOFT_PEN_GAIN),
        "growth_chase_gain": str(GROWTH_CHASE_GAIN),
        "soft_penalty_points": str(SOFT_PENALTY_POINTS),
        "weights": {
            "E": {"W": "0.35", "R_adj": "0.35", "Q": "0.30"},
            "Q": {"V": "0.50", "D": "0.30", "above_vwap": "20"},
            "F": {"E": "0.70", "L": "0.30"},
            "right_floor": "50",
        },
        "roundtrip_bps": {
            "STOCK": str(STOCK_ROUNDTRIP_BPS),
            "ETF": str(ETF_ROUNDTRIP_BPS),
        },
        "r2_reasons": sorted(R2_REASONS),
        "buckets": {"low_lt": str(BUCKET_LOW_UPPER), "high_gt": str(BUCKET_HIGH_LOWER)},
    }


def parameters_digest():
    return fingerprint(frozen_parameters())
