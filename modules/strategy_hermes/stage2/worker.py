"""Five-round orchestration on the development database."""
from datetime import date, datetime, time, timedelta
from time import monotonic, sleep
from random import uniform

from ..adapter import READ_ONLY_OBSERVATION, normalize
from ..simulator import CHINA, moment
from .notifications import report_market_scope, stock_watchlist
from .penetration import compact_recommendations_for_storage, evaluate_recommendations, instrument_units, recommendation_candidates

SLOTS = ("09:35","10:35","13:05","14:05","14:30")


def planned_at(day, slot):
    if slot not in SLOTS:
        raise ValueError("unknown Hermes round slot")
    return datetime.combine(date.fromisoformat(day),time.fromisoformat(slot),tzinfo=CHINA)


def due_round(now, days, grace=8):
    now=now.astimezone(CHINA)
    day=now.date().isoformat()
    if day not in days:
        return None
    for slot in SLOTS:
        planned=planned_at(day,slot)
        if planned<=now<planned+timedelta(minutes=grace):
            return day, slot, planned
    return None


class RequestBudget:
    def __init__(self, ledger, claim, *, seconds=75):
        self.ledger, self.claim = ledger, claim
        self.deadline=monotonic()+seconds

    def call(self, service, operation, *, attempts, timeout):
        if service not in ("hermes","mx"):
            raise ValueError("unsupported round service")
        failure=None
        retries=0
        while True:
            remaining=self.deadline-monotonic()
            if remaining<=0 or not self.ledger.take_call(self.claim, service, attempts):
                raise TimeoutError(f"{service} request budget exhausted") from failure
            try:
                return operation(timeout=min(timeout,remaining))
            except (TimeoutError,ConnectionError) as exc:
                failure=exc
                retries += 1
                sleep(min(max(0, self.deadline-monotonic()), uniform(0, min(4, .25 * 2**min(retries, 4)))))


def rotation_window(ledger, days, day, slot, report_id):
    idx=days.index(day)
    keys=[]
    if idx:
        keys.extend((days[idx-1],s) for s in SLOTS[2:])
    keys.extend((day,s) for s in SLOTS[:SLOTS.index(slot)+1])
    with ledger._connect() as conn:
        rows=conn.execute(
            """SELECT trade_date,slot,state,report_id FROM round_tasks
               WHERE ns=%s AND trade_date=ANY(%s::date[])""",
            (ledger.ns,sorted({d for d,_ in keys})),
        )
        found={(d.isoformat(),s):(status,rid) for d,s,status,rid in rows}
    found[day,slot]=("PUBLISHED",report_id)
    return [dict(trade_date=d,slot=s,status=found.get((d,s),("MISSING",None))[0],
                 report_id=found.get((d,s),("MISSING",None))[1],
                 planned_at=planned_at(d,s).isoformat()) for d,s in keys]


def publish_round(ledger, claim, envelope, days, mapping, market, *, targets=("redis",), prepared=None, timer=None):
    from contextlib import nullcontext
    ctx = timer.span if timer is not None else (lambda _name, **_kw: nullcontext())
    if envelope.get("input_kind") != ledger.origin:
        raise ValueError("round report input kind does not match its environment")
    if envelope.get("purpose") == READ_ONLY_OBSERVATION:
        raise ValueError("read-only OCTOP observation cannot publish a round")
    event = {"kind":"report","report_json":envelope["report_json"],
             "published_at":envelope["published_at"],"judgments":envelope.get("judgments",[])}
    decoded=normalize(event)
    at=moment(decoded["at"])
    if at.date().isoformat() != claim.day or claim.day not in days:
        raise ValueError("report outside the configured trading day")
    if ledger.origin=="LIVE":
        if market and moment(market.observed_at)>at:
            raise ValueError("market snapshot postdates the report publication")
    octop = envelope.get("octop", {})
    if not prepared or (prepared.get("etf_policy") or {}).get("policy_mode") != "V3_ENFORCE":
        raise ValueError("publication requires frozen V3_ENFORCE policy and pairs")
    policy = prepared["etf_policy"]
    pairs = prepared["etf_pair_facts"]
    if not isinstance(pairs, dict):
        raise ValueError("missing frozen ETF pairs")
    with ctx("recommendations"):
        recommendations = evaluate_recommendations(event, mapping, market,
            core_leaders=octop.get("core_leaders"), event_members=octop.get("event_members"),
            etf_choices=octop.get("etf_choices"),
            representation=pairs,
            selection_audit=octop.get("etf_selection_audit"),
            timer=timer)
        event["candidates"] = recommendation_candidates(recommendations)
        stored_recommendations = compact_recommendations_for_storage(recommendations)
    # One saved evaluation feeds display, candidate admission, and replay.
    with ctx("publish_metadata"):
        metadata=dict(etf_recommendations=stored_recommendations,
                      mapping_version=mapping["version"],
                      source_observed_at=market.observed_at if market else None,
                      rotation_window=rotation_window(ledger,days,claim.day,claim.slot,decoded["id"]),
                      analyst_version=envelope.get("analyst_version"),
                      stock_watchlist=stock_watchlist(decoded,mapping,market,slot=claim.slot),
                      market_scope=report_market_scope(market,mapping,decoded))
        if "octop" in envelope:
            metadata["octop"] = envelope["octop"]
        if "manual_recovery" in envelope:
            metadata["manual_recovery"] = envelope["manual_recovery"]
        metadata["etf_policy"] = policy
        quoted = sorted(octop.get("market_evidence", {}))
        units = instrument_units(mapping, at)
    options = {"etf_projection": dict(policy=policy, pairs=pairs, mapping=mapping, quote_sectors=quoted)}
    if getattr(ledger,"v22_worker",None):
        # market_quotes: the frozen snapshot's ETF quotes, read by the account for the day high (v224).
        options["v22_context"]=dict(request=prepared,mapping=mapping,cutoff=octop["input_cutoff"],
                                    market_quotes=(getattr(market,"body",None) or {}).get("quotes") or {})
    if timer is not None:
        options["timer"] = timer
    return ledger.publish(claim,event,days,units,metadata,targets=targets,**options)


def apply_market(ledger, now, days, mapping, market):
    if ledger.origin == "LIVE":
        ledger.refresh_entry_admission()
    if getattr(getattr(ledger, "v22_worker", None), "is_live", False):
        return {"quote_events": 0, "quote_issues": {}}
    if (market is None or now.date().isoformat() not in days
            or (ledger.origin == "LIVE" and moment(market.observed_at).date() != now.date())):
        return {"quote_events": 0, "quote_issues": {}}
    from .execution_units import quote_instruments
    units = quote_instruments(ledger, instrument_units(mapping, now))
    quotes, issues = market.quote_events(units, now)
    if quotes:
        ledger.apply_quotes(quotes, days, units)
    return {"quote_events": len(quotes), "quote_issues": issues}
