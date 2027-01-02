"""Frozen, research-only contracts. No order or account fields are accepted."""
from .discovery import retain_directions

HORIZONS = ("M5", "M15", "M30", "M60", "CLOSE", "NEXT_OPEN", "NEXT_0935", "NEXT_CLOSE", "D3_CLOSE")
LEVELS = ("HIGH", "MEDIUM", "LOW", "UNKNOWN")
DIRECTIONS = ("STRENGTHENING", "RANGE", "WEAKENING", "UNKNOWN")
FORECAST = dict(direction=DIRECTIONS, expected_horizon=HORIZONS, confidence=LEVELS)
ENUMS = dict(**FORECAST, etf_direction=DIRECTIONS, persistence=LEVELS,
             risk_flag=("NONE", "WEAKENING", "RISK_WATCH"),
             tracking=("LEADING", "IN_LINE", "LAGGING", "DIVERGENT", "UNKNOWN"),
             trend_stage=("STARTING", "ACCELERATING", "CONTINUING", "DIVERGING", "FADING", "UNKNOWN"))
FIELDS = set(ENUMS) | {"sector_id", "signal_note", "has_tradeable_etf", "watch_etf", "evidence_refs"}


def trading_decision(item, request):
    if "forecast" not in item:
        return item
    f = item["forecast"]
    if (request.get("forecast_version") != "v1" or not isinstance(f, dict)
            or set(f) != set(FORECAST) or item.get("phase") in ("UNKNOWN", "NOT_COVERED")
            or any(f[k] not in values for k, values in FORECAST.items())):
        raise ValueError("INVALID_FORMAL_FORECAST")
    return {k: v for k, v in item.items() if k != "forecast"}


class ObservationError(ValueError):
    def __init__(self, code, sid):
        super().__init__(code)
        self.details = {"invalid_sector_ids": [str(sid)[:80]]}


def validate_light(rows, context):
    by_id = {r["sector_id"]: r for r in context["focus_sectors"]}
    seen = set()
    for row in rows:
        sid = row["sector_id"]
        if sid not in by_id or sid in seen:
            raise ObservationError("INVALID_OR_DUPLICATE_LIGHT_SECTOR", sid)
        seen.add(sid)
        if (set(row) != FIELDS or any(row[k] not in values for k, values in ENUMS.items())
                or not isinstance(row["signal_note"], str) or len(row["signal_note"]) > 300):
            raise ObservationError("INVALID_LIGHT_CONTRACT", sid)
        if context["slot"] == "14:50" and ("STRENGTHENING" in (row["direction"], row["etf_direction"])
                                          or row["trend_stage"] in ("STARTING", "ACCELERATING")):
            raise ObservationError("EXIT_WATCH_ONLY", sid)
        board = by_id[sid]
        code = row["watch_etf"]
        candidates = {p["etf"]: p for p in board["pairs"] if p["ready"]}
        if row["has_tradeable_etf"] is not board["has_tradeable_etf"]:
            raise ObservationError("INVALID_ETF_AVAILABILITY", sid)
        if code is not None and (not isinstance(code, str) or code not in candidates):
            raise ObservationError("INVALID_WATCH_ETF", sid)
        refs = row["evidence_refs"]
        allowed = {board["ref"]} | {p["ref"] for p in board["pairs"]}
        if (not isinstance(refs, list) or any(not isinstance(k, str) or k not in allowed for k in refs)
                or len(refs)!=len(set(refs)) or board["ref"] not in refs or (code and candidates[code]["ref"] not in refs)):
            raise ObservationError("INVALID_LIGHT_EVIDENCE", sid)
        if (not code and row["etf_direction"] != "UNKNOWN") or (
                row["tracking"] != "UNKNOWN" and (not code or context["products"][code]["quality"] != "OK")):
            raise ObservationError("INVALID_LIGHT_TRACKING", sid)
    return rows


def review_selection(evidence, active, extra, **kwargs):
    """Run retention twice over identical facts. Only final retirements may be applied."""
    def select(pool):
        return retain_directions(pool, active, **kwargs)

    original = {k: v for k, v in evidence.items() if k not in extra}
    base = select(original)
    locked = {sid for sid in base[0] if sid in active or original[sid].get("held")
              or original[sid].get("pending_orders")}
    pool = dict(evidence)
    withdrawn = []
    while True:
        final = select(pool)
        if locked.issubset(final[0]):
            break
        additions = [k for k in final[0] if k in extra]
        if not additions:
            final = base
            break
        from .discovery import retention_key
        loser = max(additions, key=lambda sid: retention_key(sid, pool[sid], kwargs["mapped"]))
        withdrawn.append(loser)
        del pool[loser]
    return base, final, withdrawn
