"""Passive rule comparisons and bounded account-event projection, owned by LiveAccount."""
from .ledger import encode,fingerprint
from .strategy_policy import defaults, enabled, normalize_policy, validator
from . import ratchet_v22 as exits


def baseline(state, field, pick=lambda x:x):
    history = state.get("policy_history",())
    if not history:
        return None
    def value_of(policy):
        if field in policy:
            return policy[field]
        return normalize_policy(policy,validator(policy),state.get("strategy_revision"))[field]
    previous, version = value_of(state.get("policy_origin") or defaults(state.get("strategy_revision"))),0
    result = None
    for row in history:
        value = value_of(row["policy"])
        if pick(previous)!=pick(value):
            result = (version,row,previous,value)
        previous,version = value,row["version"]
    return result


def observe(state,event,code,rule,field,values,decide,enabled=bool,pick=lambda x:x):
    items = event.get("_comparisons")
    if items is None:
        return
    ref = baseline(state,field,pick)
    if not ref:
        return
    v,row,before,after = ref
    old,new = decide(before),decide(after)
    if old == new and old is not None:
        return
    key = rule,code
    item = items.setdefault(key,dict(rule_id=rule,etf=code,rule_definition_version=1,
        effective_at=row["effective_at"],old_policy_version=v,new_policy_version=row["version"],
        lifecycle_state="ACTIVE" if enabled(after) else "EXITED_SHADOW",
        shadow_baseline_id=fingerprint([v,row["version"],rule,before]),
        old_decision=old,new_decision=new,observed_values=[],evaluation_status="EVALUATED"))
    if old is None or new is None:
        item["evaluation_status"]="UNKNOWN"
    item["observed_values"].append(dict(values,old=old,new=new))


def entry(state,event,code,price,previous,high,trend=None):
    if "_comparisons" not in event:
        return
    reg = state["regime"]
    if trend is not None and reg=="RANGE_ROTATION":
        def ma(enabled):
            if trend.get("status")!="READY":
                return None
            return "BLOCK" if enabled and not (trend["above"] and trend["slope_nonnegative"]) else "PASS"
        observe(state,event,code,"RANGE_NON_BULLISH_DAILY","range_ma20",dict(trend=trend,regime=reg),ma)
    for key,rule in (("max_day_gain","CHASE_DAY_GAIN"),("max_day_high_gain","CHASE_DAY_HIGH")):
        def decide(table):
            rev = dict(state["strategy_revision"],chase_guard=table)
            # Even when the candidate disables the guard, the comparison needs a usable observation.
            if key=="max_day_gain":
                limit,gain = exits.chase_gain(rev,reg,price,previous)
            else:
                limit,gain,_ = exits.chase_high(rev,reg,price,high,previous)
            if limit is None:
                return "PASS"
            return None if gain is None else "BLOCK" if gain>=limit else "PASS"
        observe(state,event,code,rule,"chase_guard",
                dict(price=price,prev_close=previous,day_high=high,regime=reg),decide,
                lambda x:x[key][reg] is not None,lambda x:x[key][reg])


def save(conn,ns,event,item):
    item = dict(item,event_id=event["id"],at=event["at"],
                data_snapshot_id=event.get("market_snapshot_id") or fingerprint(item["observed_values"]))
    key = ns,event["id"],item["rule_id"],item["etf"]
    digest = fingerprint(item)
    row = conn.execute("""INSERT INTO strategy_shadows(ns,event_id,rule_id,etf,occurred_at,digest,body)
        VALUES (%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING RETURNING digest""",
        (*key,event["at"],digest,encode(item))).fetchone()
    if not row:
        stored = conn.execute("""SELECT digest FROM strategy_shadows
            WHERE ns=%s AND event_id=%s AND rule_id=%s AND etf=%s""",key).fetchone()
        if not stored or stored[0]!=digest:
            raise ValueError("conflicting strategy shadow")


def digest(state):
    # Views are maintained by the publishing transaction, outside replay.apply.
    return fingerprint({k:v for k,v in state.items() if k not in ("view_report","view_revision")})


def process(conn,ns,state,event,calendar,apply):
    from .stage2.v22_monitor import scope
    # Disabling new reservations never discards an active policy or its comparison evidence.
    if not (state.get("policy_version") or event.get("strategy_policy") or
            enabled("STRATEGY_POLICY") or enabled("POLICY_SIMULATIONS")):
        return apply(state,event,calendar)
    opening = None
    raw = {k:v for k,v in event.items() if not k.startswith("_")}
    kind = event["kind"]
    if kind=="premarket":
        opening = encode(dict(body=state,calendar=[d.isoformat() for d in calendar.days]))
    if kind=="snapshot":
        # Persist the active account scope plus any ETF already surfaced by today's reports so
        # relaxed candidate replays have quotes/books without leaking into the account state.
        codes = set(scope(state))
        day_start = event["at"][:10] + "T00:00:00+08:00"
        rep_rows = conn.execute(
            """SELECT DISTINCT c->>'etf' FROM strategy_journal j,
               jsonb_array_elements(coalesce(j.event->'choices', '[]'::jsonb)) c
               WHERE j.ns=%s AND j.kind='report' AND j.at>=%s::timestamptz AND j.at<=%s::timestamptz""",
            (ns, day_start, event["at"]),
        ).fetchall()
        codes |= {r[0] for r in rep_rows if r[0]}
        for key in ("quotes","books"):
            if key in raw:
                raw[key] = {k:v for k,v in raw[key].items() if k in codes}
        raw["account_scope"] = sorted(codes)
    items = {}
    effective = dict(event,_comparisons=items) if state.get("policy_version") else event
    apply(state,effective,calendar)
    for item in items.values():
        save(conn,ns,raw,item)
    state_digest = digest(state) if kind in ("premarket","report","cutoff") else None
    conn.execute("""INSERT INTO strategy_journal(ns,event_id,at,kind,event,opening,state_digest)
        VALUES (%s,%s,%s,%s,%s,%s,%s)""",
        (ns,event["id"],event["at"],kind,encode(raw),opening,state_digest))
