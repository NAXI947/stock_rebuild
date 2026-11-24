"""Activate the reviewed D1-D4 candidate pool in one immutable mapping version."""
import argparse
from copy import deepcopy
from datetime import datetime
import json

from modules.strategy_hermes.ledger import fingerprint
from modules.strategy_hermes.simulator import CHINA
from modules.strategy_hermes.stage2.maintenance_store import live_mapping, publish_mapping
from modules.strategy_hermes.stage2.penetration import product_entry_reason
from modules.strategy_hermes.stage2.postgres import PostgresLedger
from modules.strategy_hermes.stage2.settings import Settings

POLICY = {"version": "candidate-pool-d4-v1", "entry_exposure_floor": "0.15"}
D1_PRODUCTS = ("158012.SZ", "159176.SZ", "159325.SZ", "159582.SZ")


def activate(ledger, at):
    mapping = live_mapping(ledger, None, at)
    for code in D1_PRODUCTS:
        if product_entry_reason(mapping["products"].get(code, {}), at) is not None:
            raise ValueError("D1 verification incomplete for " + code)
    if sum(product_entry_reason(p, at) is None for p in mapping["products"].values()) < 6:
        raise ValueError("D1 requires at least six verified products")
    if mapping.get("candidate_pool") == POLICY:
        return dict(status="CURRENT", mapping_version=mapping["version"])
    updated = deepcopy(mapping)
    updated["candidate_pool"] = POLICY
    updated["parent_mapping_version"] = mapping["version"]
    updated["version"] = "candidate-pool-" + fingerprint(updated)[:32]
    publish_mapping(ledger, updated, dict(candidate_pool=POLICY), at,
                    expected_parent=mapping["version"])
    return dict(status="PUBLISHED", mapping_version=updated["version"])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--env-file", required=True)
    args = parser.parse_args()
    settings = Settings.read(args.env_file)
    ledger = PostgresLedger(settings, "FROZEN" if settings.env == "test" else "LIVE")
    print(json.dumps(activate(ledger, datetime.now(CHINA)), ensure_ascii=False))


if __name__ == "__main__":
    main()
