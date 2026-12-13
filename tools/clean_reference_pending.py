"""Offline reconciler for stale reference_maintenance.pending & pre-Dec-10 full-sum Tushare weights."""
import argparse
from copy import deepcopy
from datetime import datetime
from decimal import Decimal
import json
from pathlib import Path
import re

from modules.strategy_hermes.ledger import fingerprint
from modules.strategy_hermes.simulator import CHINA
from modules.strategy_hermes.stage2.maintenance_store import live_mapping, publish_mapping
from modules.strategy_hermes.stage2.mapping_maintenance import BOND_REFERENCES, _absolute_weight_proof
from modules.strategy_hermes.stage2.postgres import PostgresLedger
from modules.strategy_hermes.stage2.reference_policy import ReferencePolicy
from modules.strategy_hermes.stage2.settings import Settings

_AUM_DAY = re.compile(r"^aum:(\d{4}-\d{2}-\d{2})$")


def reconcile_reference_state(ledger, mapping_file, at, *, dry_run=False):
    """Clean superseded/non-admitted pending entries and promote full-sum Tushare weights offline."""
    current = live_mapping(ledger, mapping_file, at)
    updated = deepcopy(current)
    policy = ReferencePolicy(updated, at, "retry")
    pending = policy.pending
    pending_weights = updated.get("pending_weights")
    if not isinstance(pending_weights, dict):
        pending_weights = {}

    # 1. Remove historical aum:YYYY-MM-DD pending entries superseded by newer verified aum_as_of
    aum_dates = [
        stats.get("aum_as_of")
        for product in (updated.get("products") or {}).values()
        if isinstance(product, dict)
        for stats in [product.get("stats") or {}]
        if isinstance(stats, dict) and stats.get("aum_verified") and isinstance(stats.get("aum_as_of"), str)
    ]
    latest_aum_as_of = max(aum_dates) if aum_dates else None
    removed_stale_aum = []
    if latest_aum_as_of:
        for key in sorted(list(pending)):
            m = _AUM_DAY.fullmatch(key)
            if m and m.group(1) < latest_aum_as_of:
                pending.pop(key, None)
                removed_stale_aum.append(key)

    # 2. Remove weights:<idx> pending entries whose index has no admitted/active strategy ETF
    all_by_index = set()
    eligible_weight_indexes = set(BOND_REFERENCES)
    for product in (updated.get("products") or {}).values():
        if not isinstance(product, dict):
            continue
        idx = product.get("index_code")
        if not isinstance(idx, str) or not idx.strip():
            continue
        all_by_index.add(idx)
        rule = product.get("rule")
        if product.get("list_status", "L") == "L" and not (isinstance(rule, dict) and rule.get("verified") is False):
            eligible_weight_indexes.add(idx)

    removed_non_admitted_weights = []
    for key in sorted(list(pending)):
        if not key.startswith("weights:"):
            continue
        idx = key.split(":", 1)[1]
        if idx in all_by_index and idx not in eligible_weight_indexes:
            pending.pop(key, None)
            removed_non_admitted_weights.append(key)

    # 3. Promote pre-Dec-10 stored weights whose rows already sum to 100% +/- 0.5%
    promoted_complete_weights = []
    cleared_complete_pending = []
    weights_map = updated.get("weights") or {}
    for idx, basis in sorted(weights_map.items()):
        if not isinstance(basis, dict):
            continue
        rows = basis.get("rows")
        if basis.get("complete") is not True and isinstance(rows, list) and rows:
            try:
                total = sum((Decimal(str(r["weight"])) for r in rows), Decimal(0))
            except (KeyError, TypeError, ValueError, ArithmeticError):
                total = None
            if total is not None and abs(total - Decimal("1")) <= Decimal("0.005"):
                basis["complete"] = True
                basis["completeness_basis"] = "TUSHARE_INDEX_WEIGHT"
                batches = basis.get("source_batches")
                if isinstance(batches, list) and batches:
                    proof = _absolute_weight_proof(basis, idx, {"batch": batches[0]})
                    if proof:
                        basis["absolute_weight_proof"] = proof
                pending_weights.pop(idx, None)
                policy.succeeded("weights:" + idx, basis.get("as_of_date") or at.date().isoformat())
                promoted_complete_weights.append(idx)
        elif basis.get("complete") is True and ("weights:" + idx) in pending and idx not in pending_weights:
            policy.succeeded("weights:" + idx, basis.get("as_of_date") or at.date().isoformat())
            cleared_complete_pending.append(idx)

    remaining_pending_count = len(pending)
    remaining_high_count = sum(1 for v in pending.values() if isinstance(v, dict) and (v.get("attempts") or 0) >= 4)

    if updated == current:
        return dict(
            status="CURRENT",
            mapping_version=current["version"],
            removed_stale_aum=removed_stale_aum,
            removed_non_admitted_weights=removed_non_admitted_weights,
            promoted_complete_weights=promoted_complete_weights,
            cleared_complete_pending=cleared_complete_pending,
            remaining_pending_count=remaining_pending_count,
            remaining_high_count=remaining_high_count,
        )

    updated["parent_mapping_version"] = current["version"]
    updated["version"] = "maintained-" + fingerprint({k: v for k, v in updated.items() if k != "version"})[:32]
    summary = dict(
        task="clean_reference_pending",
        removed_stale_aum=len(removed_stale_aum),
        removed_non_admitted_weights=len(removed_non_admitted_weights),
        promoted_complete_weights=len(promoted_complete_weights),
        cleared_complete_pending=len(cleared_complete_pending),
        remaining_pending_count=remaining_pending_count,
        remaining_high_count=remaining_high_count,
    )
    if dry_run:
        return dict(
            status="DRY_OK",
            mapping_version=updated["version"],
            parent_mapping_version=current["version"],
            removed_stale_aum=removed_stale_aum,
            removed_non_admitted_weights=removed_non_admitted_weights,
            promoted_complete_weights=promoted_complete_weights,
            cleared_complete_pending=cleared_complete_pending,
            remaining_pending_count=remaining_pending_count,
            remaining_high_count=remaining_high_count,
        )
    publish_mapping(ledger, updated, summary, at, expected_parent=current["version"])
    return dict(
        status="PUBLISHED",
        mapping_version=updated["version"],
        parent_mapping_version=current["version"],
        removed_stale_aum=removed_stale_aum,
        removed_non_admitted_weights=removed_non_admitted_weights,
        promoted_complete_weights=promoted_complete_weights,
        cleared_complete_pending=cleared_complete_pending,
        remaining_pending_count=remaining_pending_count,
        remaining_high_count=remaining_high_count,
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--environment-file", required=True)
    parser.add_argument("--mapping-file", type=Path, required=True)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    settings = Settings.read(args.environment_file)
    ledger = PostgresLedger(settings, "LIVE" if settings.env == "production" else "FROZEN")
    result = reconcile_reference_state(ledger, args.mapping_file, datetime.now(CHINA), dry_run=args.dry_run)
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
