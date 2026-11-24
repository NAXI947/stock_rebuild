"""Read-only v2.2 trigger audit against archived entries and price observations."""

import argparse
from datetime import time
import gzip
import json
from pathlib import Path
from modules.strategy_hermes import ratchet_v22 as rules
from modules.strategy_hermes.simulator import Calendar, moment


def replay(bundle, limits):
    result = []
    calendar = Calendar(bundle["calendar"])
    for cycle in bundle["cycles"]:
        code = cycle["etf"]
        frozen = cycle["exit_plan"]
        entry = cycle["book"]["fills"][0]
        start = moment(entry["filled_at"])
        position = rules.open_position(
            entry["price"], start.date().isoformat(), frozen["market_regime"], frozen["atr20"], limits[code]
        )
        end = moment(cycle["closed_at"]) if cycle.get("closed_at") else None
        first_reduce = first_exit = None
        samples = 0
        fresh_up = None
        for kind, row in sorted(bundle["events"], key=lambda e: moment(e[1]["at"])):
            at = moment(row["at"])
            if at <= start or end and at > end:
                continue
            if kind == "report":
                s = row["sectors"].get(cycle["primary_sector"], {})
                fresh_up = at.date() if s.get("state") == "UP" and not s.get("duplicate_evidence") else None
                continue
            if row["etf"] != code or not row["tradeable"]:
                continue
            observed = moment(row["observed_at"])
            if observed <= start or not calendar.legal(observed):
                continue
            days = sum(start.date() < d <= observed.date() for d in calendar.days)
            reason = rules.on_price(position, row, days, fresh_up=fresh_up == observed.date())
            samples += 1
            if reason and observed.time() < time(14, 56, 30):
                hit = dict(at=row["observed_at"], reason=reason, price=row["price_cny"])
                if reason == "TARGET_PROFIT_REDUCE":
                    first_reduce = first_reduce or hit
                else:
                    first_exit = hit
                    break
        result.append(
            dict(
                etf=code,
                entry=entry["filled_at"],
                prior_status=cycle["status"],
                observations=samples,
                price_limit_ratio=limits[code],
                lines=position["lines"],
                first_reduction_signal=first_reduce,
                first_exit_signal=first_exit,
            )
        )
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("cycles", type=Path)
    parser.add_argument("mapping_archive", type=Path, help="gzip JSONL containing verified product rules")
    args = parser.parse_args()
    bundle = json.loads(args.cycles.read_text(encoding="utf-8-sig"))
    codes = {c["etf"] for c in bundle["cycles"]}
    limits = {}
    with gzip.open(args.mapping_archive, "rt") as stream:
        for line in stream:
            for code, product in json.loads(line)["mapping"]["products"].items():
                rule = product.get("rule") or {}
                if code in codes and rule.get("verified") and rule.get("price_limit_ratio"):
                    limit = rule["price_limit_ratio"]
                    if code in limits and rules.decimal(limits[code]) != rules.decimal(limit):
                        raise ValueError("price limit changed within archive")
                    limits[code] = limit
    if set(limits) != codes:
        raise ValueError("missing verified price limits")
    print(json.dumps(replay(bundle, limits), indent=2))


if __name__ == "__main__":
    main()
