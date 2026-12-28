"""Account-scoped policies. Version zero delegates to the original revision."""
from copy import deepcopy
from datetime import datetime
from decimal import Decimal
import os
import re

from . import ratchet_v22 as exits
from .exit_thresholds import _account, _json, effective_date, ThresholdError as Error, CUTOFF
from .ledger import encode, fingerprint
from .simulator import CHINA

MODES = ("LEGACY_CONDITIONAL_EXEMPT", "STRICT_SAME_DAY", "EXEMPT_NEW_STRENGTHEN", "DISABLED")
LIMITS = {"BEAR_DEFENSE": (2, "0.40"), "RANGE_ROTATION": (3, "0.70"), "BULL_OFFENSE": (5, "0.90")}
VALIDATOR = "etf-policy-1"


def enabled(feature):
    """Roll out read views, new reservations and simulations independently."""
    default = "true" if feature=="RULE_DIMENSIONS" or os.getenv("APP_ENV") in ("development","test") else "false"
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


def validate(raw):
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
    policy = validate(change["policy"])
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
    return bool(state.get("queue") or any(o["state"]=="PENDING" and o["action"] in ("BUY","ADD")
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
            return dict(version=version,revision=revision.get("id"),current=active,defaults=defaults(revision),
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
        token = fingerprint([ns,VALIDATOR,revision,digest,version,top,(pending or {}).get("version"),day])
        if action=="preview":
            return dict(preview_id=token,allocation=allocation(state,policy),effective_date=day,replacing=(pending or {}).get("version"),
                        changed=[k for k in active if active[k]!=policy[k]],current_version=version,
                        deferred="PENDING_BUY" if pending_buy(state) else None,
                        existing_positions=sorted(state.get("positions",{})),policy=policy)
        if action!="schedule" or body["preview_id"]!=token:
            raise Error("PREVIEW_EXPIRED",409)
        reason = body["reason"]
        if not isinstance(reason,str) or not reason.strip() or len(reason)>200:
            raise Error("INVALID_REASON")
        conn.execute("""UPDATE strategy_policies SET status='CANCELLED',cancelled_at=%s
            WHERE ns=%s AND status='SCHEDULED'""",(now,ns))
        conn.execute("""INSERT INTO strategy_policies
            (ns,version,status,policy,digest,preview_id,revision,reason,operator,submitted_at,effective_date)
            VALUES(%s,%s,'SCHEDULED',%s,%s,%s,%s,%s,'workspace',%s,%s)""",
            (ns,top+1,encode(policy),digest,token,revision["id"],reason,now,day))
        return dict(version=top+1,status="SCHEDULED")


def due(conn, ns, day, state):
    row = conn.execute("""SELECT version,policy,digest,revision FROM strategy_policies
        WHERE ns=%s AND status='SCHEDULED' AND effective_date<=%s FOR UPDATE""",(ns,day)).fetchone()
    if not row:
        return None
    version,raw,digest,revision = row
    current = state.get("strategy_revision") or {}
    # A later v225 may switch just before this premarket. Its fixed risk/fallback settings
    # stay authoritative, while the pending complete policy owns its editable fields.
    compatible = exits.is_v225(current) and current["id"]>=revision
    issue = "PENDING_BUY" if pending_buy(state) else None if compatible else "REVISION_REQUIRED"
    if issue:
        conn.execute("UPDATE strategy_policies SET deferred=%s WHERE ns=%s AND version=%s",(issue,ns,version))
        return None
    return dict(version=version,policy=validate(_json(raw)),sha256=digest)


def mark_applied(conn, ns, version, at):
    conn.execute("UPDATE strategy_policies SET status='SUPERSEDED' WHERE ns=%s AND status='APPLIED'",(ns,))
    conn.execute("""UPDATE strategy_policies SET status='APPLIED',effective_at=%s,applied_at=clock_timestamp(),
        deferred=NULL WHERE ns=%s AND version=%s AND status='SCHEDULED'""",(at,ns,version))
