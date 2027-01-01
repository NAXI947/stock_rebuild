"""Account-scoped policies. Version zero delegates to the original revision."""
from copy import deepcopy
from datetime import datetime
from decimal import Decimal
import os
import re

from . import entry_guard
from . import ratchet_v22 as exits
from .exit_thresholds import _account, _json, effective_date, ThresholdError as Error, CUTOFF
from .ledger import encode, fingerprint
from .simulator import CHINA

MODES = ("LEGACY_CONDITIONAL_EXEMPT", "STRICT_SAME_DAY", "EXEMPT_NEW_STRENGTHEN", "DISABLED")
LIMITS = {"BEAR_DEFENSE": (2, "0.40"), "RANGE_ROTATION": (3, "0.70"), "BULL_OFFENSE": (5, "0.90")}
VALIDATOR = "etf-policy-1"
V2 = "etf-policy-2"
V3 = "etf-policy-3"


def enabled(feature):
    """Roll out read views, new reservations and simulations independently."""
    default = "true"
    return os.getenv("ENABLE_"+feature,default).lower()=="true"


def defaults(revision=None):
    revision = revision or {}
    chase_default = exits.CHASE_GUARD_V226_DEFAULTS if exits.is_v226(revision) else exits.CHASE_GUARD_V224_DEFAULTS
    return dict(caps={reg: dict(slots=n, total=total, single="0.25") for reg,(n,total) in LIMITS.items()},
                cooldown=MODES[0], band=dict(enabled=True, lower="0.25", upper="0.35"),
                chase_guard=deepcopy(revision.get("chase_guard", chase_default)),
                range_ma20=True, red_overlay=True,
                weak=dict(deepcopy(revision.get("weak_policy", exits.WEAK_POLICY_DEFAULTS)),
                          skip_morning=True, check_price=True))


def validator(raw):
    if isinstance(raw, dict) and "entry_guard" in raw:
        return V3
    return V2 if isinstance(raw,dict) and "stop_recovery" in raw else VALIDATOR


def normalize_policy(raw_policy, validator, frozen_revision):
    """Resolve revision defaults on a copy. Never expand persisted P0 / v1 events."""
    raw = deepcopy(raw_policy or defaults(frozen_revision))
    if validator == V3:
        return validate(raw, V3)
    if validator == V2:
        return validate(raw, V2)
    revision = frozen_revision or {}
    modern = exits.is_v226(revision)
    raw.update(
        priority_guard=dict(deepcopy(revision.get("priority_guard",exits.PRIORITY_GUARD_V226_DEFAULTS)),
                            enabled=modern,morning_enabled=modern),
        staged_entry=dict(deepcopy(revision.get("staged_entry",exits.STAGED_ENTRY_V226_DEFAULTS)),enabled=modern),
        stop_recovery=dict(deepcopy(revision.get("stop_recovery",exits.STOP_RECOVERY_V226_DEFAULTS)),
                           t0_close_unlock=modern,overnight_review_mode="V226" if modern else "LEGACY"))
    return raw


def validate(raw, schema=None):
    def require(ok):
        if not ok:
            raise Error("INVALID_STRATEGY_POLICY")

    def check(obj, template):
        require(type(obj) is dict and obj.keys() == template.keys())
        for k, v in template.items():
            if isinstance(v,dict):
                check(obj[k],v)
            elif isinstance(v,bool):
                require(type(obj[k]) is bool)

    def fraction(x, low, high):
        require(isinstance(x,str) and re.fullmatch(r"[01](?:\.\d{1,6})?",x))
        require(Decimal(low) <= Decimal(x) <= Decimal(high))
        return Decimal(x)

    schema = schema or validator(raw)
    require(schema in (VALIDATOR,V2,V3) and schema == validator(raw))
    if schema == V3:
        require(isinstance(raw, dict) and "entry_guard" in raw)
        try:
            entry_guard.validate_entry_guard(raw["entry_guard"])
        except (ValueError, TypeError, ArithmeticError):
            raise Error("INVALID_ENTRY_GUARD") from None
        v2_part = {k: v for k, v in raw.items() if k != "entry_guard"}
        validated = validate(v2_part, V2)
        validated["entry_guard"] = deepcopy(raw["entry_guard"])
        return validated
    if schema == V2:
        check(raw,normalize_policy(None,VALIDATOR,None))
        priority,staged,stop = (raw[k].copy() for k in ("priority_guard","staged_entry","stop_recovery"))
        priority.pop("enabled")
        priority.pop("morning_enabled")
        staged.pop("enabled")
        stop.pop("t0_close_unlock")
        require(stop.pop("overnight_review_mode") in ("LEGACY","V226","DISABLED"))
        try:
            exits._validate_priority_guard(priority)
            exits._validate_staged_entry(staged)
            exits._validate_stop_recovery(stop)
            require(set(priority["hard_block_reasons"]) <= set(exits.PRIORITY_GUARD_V226_DEFAULTS["hard_block_reasons"]))
            require(Decimal(".30") <= Decimal(staged["tranche_ratios"][0]) <= Decimal(".70"))
            require(Decimal(staged["extreme_panic_up_ratio"]) <= 1)
            require(stop["overnight_review_deadline"] >= "09:35:00")
        except (ValueError,TypeError,ArithmeticError):
            raise Error("INVALID_STRATEGY_POLICY") from None
    else:
        check(raw,defaults())
    for cap in raw["caps"].values():
        require(type(cap["slots"]) is int and 1 <= cap["slots"] <= 8)
        require(fraction(cap["single"],".1",".5") <= fraction(cap["total"],".1",".95"))
    for line in raw["chase_guard"].values():
        for v in line.values():
            if v is not None:
                fraction(v,".005",".1")
    for k in ("lower","upper"):
        fraction(raw["band"][k],"0","1")
    require(raw["cooldown"] in MODES)
    slots = raw["weak"]["late_repair_slots"]
    require(isinstance(slots,list) and all(s in ("14:05","14:30") for s in slots)
            and len(set(slots)) == len(slots))
    return deepcopy(raw)


def apply_policy(state, change, at):
    v = change["version"]
    policy = validate(change["policy"],change.get("validator"))
    if validator(policy) in (V2, V3) and not exits.is_v226(state.get("strategy_revision")):
        raise ValueError("v2/v3 requires v226")
    if (type(v) is not int or v <= state.get("policy_version",0) or
            fingerprint(policy) != change["sha256"] or not exits.is_v225(state.get("strategy_revision"))):
        raise ValueError("incompatible strategy policy")
    if not state.get("policy_version"):
        state["policy_origin"] = defaults(state["strategy_revision"])
    state.update(policy_version=v, strategy_policy=policy)
    state.setdefault("policy_history",[]).append(dict(version=v,effective_at=at,
                                                     sha256=change["sha256"],policy=deepcopy(policy)))


def lock(conn, ns):
    conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",(ns,))
    return _account(conn,ns,lock=True)


def pending_buy(state):
    return bool(state.get("queue") or any(Decimal(p.get("add_budget") or "0")>0 for p in state.get("positions",{}).values()) or any(o["state"]=="PENDING" and o["action"] in ("BUY","ADD")
                                          for o in state.get("orders",[])))


def _reserved_total(state, counted):
    reserved = sum((Decimal(o["budget"]) + Decimal(o.get("staged_add_budget") or "0") for o in state["orders"]
                    if o["action"]=="BUY" and o["state"]=="PENDING"),Decimal(0))
    counted_codes = {code for code,p in state["positions"].items() if p in counted}
    for code in counted_codes:
        reserved += Decimal(state["positions"][code].get("add_budget") or "0")
    for o in state["orders"]:
        if o["action"]=="ADD" and o["state"]=="PENDING":
            pos = state["positions"].get(o["etf"])
            if o["etf"] not in counted_codes or pos is None or Decimal(pos.get("add_budget") or "0")==0:
                reserved += Decimal(o["budget"])
    return reserved


def allocation(state,policy):
    capital = Decimal(state["capital"])
    pending = [o for o in state["orders"] if o["action"]=="BUY" and o["state"]=="PENDING"]
    positions = [p for p in state["positions"].values() if not p.get("sys_risk_at_open")]
    used = sum((Decimal(lot["basis"]) for p in positions for lot in p["book"]["lots"]),Decimal(0))
    reserved = _reserved_total(state, positions)
    count = len(positions)+len(pending)
    out = {}
    for name,cap in policy["caps"].items():
        total=capital*Decimal(cap["total"])
        room=total-used-reserved
        amount=min(total/cap["slots"],capital*Decimal(cap["single"]),room,Decimal(state["cash"])-reserved)
        if count>=cap["slots"] or room<capital*Decimal(".1") or amount<=0:
            amount=Decimal(0)
        out[name]=dict(slots_remaining=max(cap["slots"]-count,0),room=str(room),
                       next_budget=str(amount.quantize(Decimal(".01"),rounding="ROUND_DOWN")))
    return dict(used=str(used),pending=str(reserved),count=count,regimes=out)


def handle(ledger, action, body, now=None):
    ns = ledger.ns
    write = action in ("schedule","cancel")
    if action in ("preview","schedule") and not enabled("STRATEGY_POLICY"):
        raise Error("POLICY_READ_ONLY",409)
    with ledger._connect() as conn, conn.transaction():
        conn.execute("SET LOCAL lock_timeout='2s'")
        if not write:
            conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        state, calendar = lock(conn,ns) if write else _account(conn,ns)
        now = (now or datetime.now(CHINA)).astimezone(CHINA)
        if not state:
            raise Error("ACCOUNT_UNAVAILABLE",409)
        revision = state.get("strategy_revision") or {}
        active = state.get("strategy_policy") or defaults(revision)
        version = state.get("policy_version",0)
        history = [_json(r[0]) for r in conn.execute("""SELECT row_to_json(p) FROM strategy_policies p
            WHERE ns=%s ORDER BY version DESC LIMIT 50""",(ns,)).fetchall()]
        pending = next((r for r in history if r["status"]=="SCHEDULED"),None)
        if action=="read":
            fixed = dict(exposure="0.15",turnover=5000000,min_room="0.10",
                         risk=revision.get("sys_risk"),stock="dual-v1.1")
            if exits.is_v226(revision):
                fixed.update(priority_guard=revision.get("priority_guard"),
                             staged_entry=revision.get("staged_entry"),
                             stop_recovery=revision.get("stop_recovery"))
            modern = exits.is_v226(revision)
            journal = conn.execute("""SELECT
                (SELECT at FROM strategy_journal WHERE ns=%s ORDER BY at LIMIT 1),
                (SELECT at FROM strategy_journal WHERE ns=%s ORDER BY at DESC LIMIT 1),
                (SELECT at FROM strategy_journal WHERE ns=%s AND opening IS NOT NULL ORDER BY at LIMIT 1)""",
                (ns,ns,ns)).fetchone()
            return dict(version=version,revision=revision.get("id"),allocation=allocation(state,active),
                        capital=state["capital"],cash=state["cash"],validator=validator(active),sys_risk=revision.get("sys_risk"),
                        available_journal_range=[t.astimezone(CHINA).date().isoformat() if t else None for t in journal],
                        current=normalize_policy(active,validator(active),revision) if modern else active,
                        defaults=normalize_policy(None,VALIDATOR,revision) if modern else defaults(revision),
                        editable=exits.is_v225(revision) and enabled("STRATEGY_POLICY"),
                        compatible=exits.is_v225(revision),simulations=enabled("POLICY_SIMULATIONS"),
                        scheduled=pending,history=history,fixed=fixed)
        if action=="cancel":
            v = body["version"]
            if type(v) is not int:
                raise Error("INVALID_VERSION")
            if any(r["version"]==v and r["status"]=="CANCELLED" for r in history):
                return dict(cancelled=v)
            if not pending or v!=pending["version"]:
                raise Error("STALE_POLICY_VERSION",409)
        else:
            policy = validate(body["policy"])
            schema = validator(policy)
            if schema in (V2, V3) and not exits.is_v226(revision):
                raise Error("REQUIRES_V226",409)
            digest = fingerprint(policy)
            if action=="schedule":
                old = conn.execute("""SELECT version,digest,reason,status FROM strategy_policies
                    WHERE ns=%s AND preview_id=%s""",(ns,body["preview_id"])).fetchone()
                if old:
                    if (old[1],old[2])!=(digest,body["reason"]):
                        raise Error("POLICY_CONFLICT",409)
                    return dict(version=old[0],status=old[3])
        if pending:
            day = pending["effective_date"]
            if day<now.date().isoformat() or (day==now.date().isoformat() and now.time()>=CUTOFF):
                if not pending["deferred"]:
                    raise Error("POLICY_CUTOFF",409)
        if action=="cancel":
            conn.execute("""UPDATE strategy_policies SET status='CANCELLED',cancelled_at=%s
                WHERE ns=%s AND version=%s""",(now,ns,v))
            return dict(cancelled=v)
        if not exits.is_v225(revision):
            raise Error("REQUIRES_V225",409)
        day = effective_date(calendar,now)
        top = history[0]["version"] if history else 0
        token = fingerprint([ns,schema,revision,digest,version,top,(pending or {}).get("version"),day])
        if action=="preview":
            preview_resp = dict(preview_id=token,allocation=allocation(state,policy),effective_date=day,replacing=(pending or {}).get("version"),
                        changed=[k for k in policy if (normalize_policy(active,validator(active),revision) if schema in (V2, V3) else active).get(k)!=policy[k]],current_version=version,
                        deferred="PENDING_BUY" if pending_buy(state) else None,
                        existing_positions=sorted(state.get("positions",{})),policy=policy)
            if schema == V3:
                anchors = [
                    dict(etf=o["etf"], anchor_price=(o.get("candidate") or {}).get("reference_price"))
                    for o in state.get("orders", [])
                    if o.get("action") == "BUY" and o.get("state") == "PENDING"
                    and (o.get("candidate") or {}).get("reference_price")
                ]
                if not anchors:
                    anchors = [dict(etf="EXAMPLE", anchor_price="0.744")]
                preview_resp["entry_guard_preview"] = entry_guard.entry_guard_preview_items(anchors, policy["entry_guard"])
            return preview_resp
        if action!="schedule" or body["preview_id"]!=token:
            raise Error("PREVIEW_EXPIRED",409)
        reason = body["reason"]
        if not isinstance(reason,str) or not reason.strip() or len(reason)>200:
            raise Error("INVALID_REASON")
        conn.execute("""UPDATE strategy_policies SET status='SUPERSEDED',cancelled_at=%s
            WHERE ns=%s AND status='SCHEDULED'""",(now,ns))
        conn.execute("""INSERT INTO strategy_policies
            (ns,version,status,policy,digest,preview_id,revision,reason,operator,submitted_at,effective_date,validator)
            VALUES(%s,%s,'SCHEDULED',%s,%s,%s,%s,%s,'workspace',%s,%s,%s)""",
            (ns,top+1,encode(policy),digest,token,revision["id"],reason,now,day,schema))
        return dict(version=top+1,status="SCHEDULED")


def due(conn, ns, day, state):
    row = conn.execute("""SELECT version,policy,digest,revision,validator FROM strategy_policies
        WHERE ns=%s AND status='SCHEDULED' AND effective_date<=%s FOR UPDATE""",(ns,day)).fetchone()
    if not row:
        return None
    version,raw,digest,revision,schema = row
    current = state.get("strategy_revision") or {}
    # A later v225 may switch just before this premarket. Its fixed risk/fallback settings
    # stay authoritative, while the pending complete policy owns its editable fields.
    compatible = exits.is_v225(current) and current["id"]>=revision and (schema not in (V2, V3) or exits.is_v226(current))
    issue = "PENDING_BUY" if pending_buy(state) else None if compatible else "REVISION_REQUIRED"
    if issue:
        conn.execute("UPDATE strategy_policies SET deferred=%s WHERE ns=%s AND version=%s",(issue,ns,version))
        return None
    return dict(version=version,policy=validate(_json(raw),schema),sha256=digest,validator=schema)


def mark_applied(conn, ns, version, at):
    conn.execute("UPDATE strategy_policies SET status='SUPERSEDED' WHERE ns=%s AND status='APPLIED'",(ns,))
    conn.execute("""UPDATE strategy_policies SET status='APPLIED',effective_at=%s,applied_at=clock_timestamp(),
        deferred=NULL WHERE ns=%s AND version=%s AND status='SCHEDULED'""",(at,ns,version))
