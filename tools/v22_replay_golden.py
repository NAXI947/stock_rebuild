"""Build the frozen v2.2 replay fixture: fixed event streams and their final account states.

Run against the pre-v2.2.1 code (40ea665) to record the expected states; tests replay the
same events with the current code and require field-by-field equality.
"""
import json
import sys
from copy import deepcopy

sys.path.insert(0, "tests")
from modules.strategy_hermes import account_v22 as engine  # noqa: E402
from modules.strategy_hermes.simulator import Calendar  # noqa: E402
from modules.strategy_hermes.stage2.v22_replay import apply  # noqa: E402
from test_engine_v22 import DAYS, event, published, quote  # noqa: E402

REVISION = {"id": "v22-freeze-20261127", "fallback_atr": {
    "BEAR_DEFENSE": {"0.10": ".0290", "0.20": ".0406"},
    "RANGE_ROTATION": {"0.10": ".0350", "0.20": ".0490"},
    "BULL_OFFENSE": {"0.10": ".0375", "0.20": ".0525"},
}}


def report(day, hour, slot, regime, n=3, key="k", **sector):
    ev = published(n, day=day, hour=hour)
    ev.update(slot=slot, regime=regime)
    ev["id"] += slot
    for i, row in enumerate(ev["choices"]):
        row["explicit_selection"] = True
        if i == 0:
            row["atr"] = None
    for sid, s in ev["sectors"].items():
        s.update(phase="STRENGTHEN", evidence_key=f"{key}-{sid}-{day}-{slot}", data_as_of=ev["data_at"], **sector)
    return ev


def stream():
    rebound = dict(prev_close="9.8", amount_cny="990", volume_shares="100", low_cny="9.5", high_cny="10.5")
    ev = [report(0, "09:35:00", "09:35", "RANGE_ROTATION")]
    ev += [quote(i, hour="09:35:05") for i in (1, 2, 3)]
    ev += [quote(1, hour="10:00:00", price="10.40"), quote(2, hour="13:00:00", price="9.6"),
           quote(3, hour="13:30:00", price="10.31")]
    ev.append(report(0, "14:05:00", "14:05", "RANGE_ROTATION", key="b"))
    ev.append(dict(event("cutoff", 0, "14:55:00")))
    ev.append(dict(event("premarket", 1, "09:00:00"), regime="BEAR_DEFENSE"))
    ev.append(report(1, "09:35:00", "09:35", "BEAR_DEFENSE", key="c"))
    ev += [quote(2, day=1, hour="09:36:00", price="9.7", **rebound), quote(1, day=1, hour="09:40:00", price="10.45"),
           quote(3, day=1, hour="09:41:00", price="10.0", **rebound), quote(1, day=1, hour="10:30:00", price="10.60"),
           quote(1, day=1, hour="13:30:00", price="10.35")]
    ev.append(dict(event("premarket", 2, "09:00:00"), regime="RANGE_ROTATION"))
    ev += [quote(3, day=2, hour="09:40:00", price="10.0"), quote(1, day=2, hour="14:10:00", price="10.30")]
    return ev


def turn(day, hour, slot, regime, states, key="w"):
    """A report with no new choices that moves held sectors to ``states`` (sector id -> direction)."""
    ev = report(day, hour, slot, regime, n=max(map(int, states)), key=key)
    ev["choices"] = []
    ev["sectors"] = {sid: dict(ev["sectors"][sid], state=direction) for sid, direction in states.items()}
    return ev


def weak_stream():
    """AI WEAK paths of 2026-12-08/09 (159325.SZ): buy-day WEAK, carried first-weak reduce at
    the open, 09:35 WEAK making the cross-day exit, 09:35 UP clearing and a later re-weakening."""
    line = dict(prev_close="10", amount_cny="1005", volume_shares="100", low_cny="9.8", high_cny="10.3")
    ev = [report(0, "13:05:00", "13:05", "RANGE_ROTATION", n=3, key="o")]
    ev += [quote(i, hour="13:10:00", **line) for i in (1, 2, 3)]
    ev.append(turn(0, "14:05:00", "14:05", "RANGE_ROTATION", {"1": "WEAK", "2": "WEAK", "3": "HOLD"}))
    ev += [quote(i, hour="14:06:00", price="9.95", **line) for i in (1, 2)]
    ev.append(dict(event("cutoff", 0, "14:55:00")))
    ev.append(dict(event("premarket", 1, "09:00:00"), regime="RANGE_ROTATION"))
    ev += [quote(1, day=1, hour="09:30:06", price="9.95", **line),
           quote(2, day=1, hour="09:30:06", price="9.96", tradeable=False, **line),
           quote(3, day=1, hour="09:30:06", price="10.0", **line)]
    morning = turn(1, "09:39:34", "09:35", "RANGE_ROTATION", {"1": "WEAK", "2": "UP", "3": "WEAK"})
    morning["data_at"] = morning["at"].replace("09:39:34", "09:35:00")
    ev.append(morning)
    ev += [quote(1, day=1, hour="09:40:56", price="10.05", **line), quote(2, day=1, hour="09:41:00", price="10.0", **line),
           quote(3, day=1, hour="09:41:00", price="10.02", **line)]
    ev.append(turn(1, "10:35:00", "10:35", "RANGE_ROTATION", {"2": "WEAK", "3": "WEAK"}, key="x"))
    ev += [quote(2, day=1, hour="10:36:00", price="9.98", **line), quote(3, day=1, hour="10:36:00", price="9.97", **line)]
    ev.append(dict(event("premarket", 2, "09:00:00"), regime="RANGE_ROTATION"))
    ev.append(turn(2, "13:05:00", "13:05", "RANGE_ROTATION", {"2": "WEAK", "3": "WEAK"}, key="y"))
    ev += [quote(2, day=2, hour="13:06:00", price="9.97", **line), quote(3, day=2, hour="13:06:00", price="9.96", **line)]
    return ev


def run(revision, build=stream):
    state = engine.account("50000", strategy_revision=deepcopy(revision)) if revision else engine.account("50000")
    events = build()
    for e in events:
        apply(state, deepcopy(e), Calendar(DAYS))
    return events, state


if __name__ == "__main__":
    cases = {}
    for name, revision in (("freeze", REVISION), ("legacy", None)):
        for suffix, build in (("", stream), ("_weak", weak_stream)):
            events, state = run(revision, build)
            cases[name + suffix] = dict(revision=revision, events=events, state=state)
    json.dump(dict(schema_version="v22-replay-golden-v1", source_commit=sys.argv[1], days=DAYS, cases=cases),
              open(sys.argv[2], "w", encoding="utf-8"), ensure_ascii=False, indent=1, sort_keys=True)
