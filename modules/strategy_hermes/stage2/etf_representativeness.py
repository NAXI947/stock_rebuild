"""Frozen formal sector/index facts used by ETF V3.2."""
from decimal import Decimal
from hashlib import sha256
import json
import os

from .settings import require_etf_mode

VERSION = "etf-representativeness-v4"
PROMPT_VERSION = "etf-representativeness-v1"  # prompt wording is unchanged by v2 and v3
METHOD = "etf-direction-first-v3"
PARAMETERS = (
    ("weak_exposure_floor", "0.03"),
    ("single_stock_guard_cap", "0.10"),
    ("single_stock_guard_min_members", 10),
    ("core_exposure_tier_floor", "0.15"),
    ("broad_sector_min_members", 300),
    ("min_observed_turnover_cny", "5000000"),
    ("observed_turnover_sessions", 5),
    ("observed_turnover_min_sessions", 3),
)
REJECTIONS = frozenset((
    "CANDIDATE_POOL_NOT_ACTIVATED", "LOW_EXPOSURE_OBSERVATION", "NO_OVERLAP_CONFIRMED", "WEAK_OVERLAP_REJECTED",
    "SINGLE_STOCK_CROSSOVER_REJECTED", "WEAK_OVERLAP_UPPER_BOUND_REJECTED",
    "BROAD_SECTOR_UNATTRIBUTED", "LOW_TURNOVER_REJECTED", "TURNOVER_UNAVAILABLE",
))
ZERO = Decimal(0)
ONE = Decimal(1)


def freeze_policy(mapping, cutoff, *, mode=None, require_candidate_pool=False):
    if mode is None:
        mode = os.environ.get("ETF_REPRESENTATIVENESS_MODE")
    require_etf_mode(mode)
    parameters = dict(PARAMETERS)
    activation = mapping.get("candidate_pool")
    version = "etf-representativeness-v3"
    if activation is not None:
        if activation != {"version": "candidate-pool-d4-v1", "entry_exposure_floor": "0.15"}:
            raise ValueError("invalid candidate pool policy")
        parameters["entry_exposure_floor"] = activation["entry_exposure_floor"]
        version = VERSION
    elif require_candidate_pool:
        version = VERSION
        parameters["entry_block"] = "CANDIDATE_POOL_NOT_ACTIVATED"
    return dict(policy_mode=mode, policy_version=version, parameters=parameters,
                parameter_digest=sha256(json.dumps(parameters, sort_keys=True).encode()).hexdigest(),
                mapping_version=mapping["version"], data_cutoff=cutoff.isoformat(),
                taxonomy_version=(mapping.get("etf_taxonomy") or {}).get("version"),
                prompt_version=PROMPT_VERSION)


def evaluate_pair_representativeness(frozen_sector_members, known_weights, *,
                                     sector_members_complete, weights_complete_and_valid,
                                     partial_upper_bound_proven=False, explicit_relation=False,
                                     attributed=False, policy=None):
    parameters = dict(PARAMETERS) if policy is None else policy["parameters"]
    floor = Decimal(parameters["weak_exposure_floor"])
    guard = Decimal(parameters["single_stock_guard_cap"])
    core = Decimal(parameters["core_exposure_tier_floor"])
    members = set(frozen_sector_members)
    complete = bool(known_weights and sector_members_complete and weights_complete_and_valid)
    match = positive = exposure = upper = reverse = None
    basis, tier = "UNAVAILABLE", "UNKNOWN"
    status = "REPRESENTATIVENESS_UNKNOWN"
    associated = explicit_relation
    if known_weights:
        intersection = members.intersection(known_weights)
        match = len(intersection)
        positive = sum(known_weights[code] > ZERO for code in intersection)
        exposure = sum((known_weights[code] for code in sorted(intersection)), ZERO)
        associated = associated or bool(intersection)
        basis = "COMPLETE" if complete else "KNOWN_LOWER_BOUND"
        tier = ("CORE_REPRESENTATIVE" if exposure >= core else
                "LOW_EXPOSURE_CAUTION" if exposure >= floor else "BELOW_FLOOR")
        if complete:
            upper = exposure
            reverse = Decimal(match) / len(members) if members else None
            if exposure == ZERO:
                status = "NO_OVERLAP_CONFIRMED"
            elif exposure < floor:
                status = "WEAK_OVERLAP_REJECTED"
            elif exposure < guard and len(members) >= parameters["single_stock_guard_min_members"] and positive == 1:
                status = "SINGLE_STOCK_CROSSOVER_REJECTED"
            else:
                status = "RELEVANCE_NOT_REJECTED"
        else:
            total = sum(known_weights.values(), ZERO)
            if sector_members_complete and partial_upper_bound_proven and ZERO < total <= ONE:
                upper = exposure + (ONE - total)
            if upper is not None and upper < floor:
                status = "WEAK_OVERLAP_UPPER_BOUND_REJECTED"
            elif exposure >= floor:
                status = "RELEVANCE_NOT_REJECTED"
    # Membership overlap cannot tell a related index from an unrelated one once a concept
    # sector holds a large part of the market, so entry there needs a reviewed attribution.
    broad = parameters.get("broad_sector_min_members")
    if (status not in REJECTIONS and broad is not None and len(members) >= broad
            and not (attributed or explicit_relation)):
        status = "BROAD_SECTOR_UNATTRIBUTED"
    if status not in REJECTIONS and not associated:
        status = "ASSOCIATION_UNCONFIRMED"
    entry_floor = parameters.get("entry_exposure_floor")
    if (entry_floor is not None and status not in REJECTIONS
            and (exposure is None or exposure < Decimal(entry_floor))):
        status = "LOW_EXPOSURE_OBSERVATION"
    reasons = [] if status == "RELEVANCE_NOT_REJECTED" else [status]
    if explicit_relation and status == "NO_OVERLAP_CONFIRMED":
        reasons.append("EXPLICIT_RELATION_CONFLICT")
    if parameters.get("entry_block"):
        status = parameters["entry_block"]
        reasons.insert(0, status)
    return dict(matched_count=match, positive_weight_matched_count=positive, sector_member_count=len(members),
                known_exposure=str(exposure) if exposure is not None else None,
                max_possible_exposure=str(upper) if upper is not None else None,
                reverse_coverage=str(reverse) if reverse is not None else None,
                upper_bound_status="PROVEN" if upper is not None else "UNPROVEN",
                exposure_basis=basis, exposure_tier=tier, representativeness_status=status,
                entry_allowed=associated and status not in REJECTIONS, reason_codes=reasons)


def apply_turnover(pair, sessions, policy):
    """Close entry for a thinly traded ETF; a pair already rejected keeps its own reason.

    ``sessions`` are the stored same-day amounts of completed sessions, newest last.
    Policies frozen before the turnover rule carry no minimum and are returned unchanged.
    """
    parameters = policy["parameters"]
    minimum = parameters.get("min_observed_turnover_cny")
    if minimum is None or not pair["entry_allowed"]:
        return pair
    amounts = []
    for row in (sessions or ())[-parameters["observed_turnover_sessions"]:]:
        try:
            amount = Decimal(str(row["amount_cny"]))
        except (ArithmeticError, KeyError, TypeError, ValueError):
            continue
        if amount.is_finite() and amount >= ZERO:
            amounts.append(amount)
    mean = sum(amounts, ZERO) / len(amounts) if amounts else None
    seen = dict(mean_amount_cny=str(mean) if amounts else None, sessions=len(amounts), minimum_cny=minimum)
    if len(amounts) < parameters["observed_turnover_min_sessions"]:
        status = "TURNOVER_UNAVAILABLE"
    elif mean < Decimal(minimum):
        status = "LOW_TURNOVER_REJECTED"
    else:
        return dict(pair, observed_turnover=seen)
    return dict(pair, representativeness_status=status, entry_allowed=False,
                reason_codes=[*pair["reason_codes"], status], observed_turnover=seen)
