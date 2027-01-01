"""Per-namespace module configuration. The worker alone owns activation and v0."""
from dataclasses import asdict
from datetime import datetime
import re

from modules.stock_penetration import PenetrationSwitches, frozen_parameters
from modules.stock_penetration.dual_rank import VERSION
from .exit_thresholds import ThresholdError as Error, _json, effective_date, CUTOFF
from .ledger import encode, fingerprint
from .simulator import CHINA

PEN, DUAL, NEWS, QQ = KEYS = ("stock_penetration","stock_dual","news_discovery","qq_push")
SCHEMA = "module-policy-1"


def managed(ledger):
    return getattr(ledger, "module_managed", False) is True


def lock(c, ns):
    c.execute("SET LOCAL lock_timeout='2s'")
    c.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",(ns+":module_policies",))


def dual_lock(c, ns, *experiments):
    for exp in sorted(set(experiments)):
        c.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",(ns+":dual:"+VERSION+":"+exp,))


def validate(key, cfg):
    if not isinstance(cfg,dict):
        raise Error("INVALID_MODULE_POLICY")
    if key==PEN and cfg.keys()==asdict(PenetrationSwitches()).keys() and all(type(v)==bool for v in cfg.values()):
        if not cfg["enabled"] and any(v for k,v in cfg.items() if k!="enabled"):
            raise Error("P1_REQUIRED",409)
    elif key==DUAL and cfg.keys()=={"mode","experiment"} and cfg["mode"] in ("off","observe","paper","drain"):
        if not isinstance(cfg["experiment"],str) or not re.fullmatch(r"[\w.-]{1,40}",cfg["experiment"]):
            raise Error("INVALID_EXPERIMENT")
    elif key==NEWS and cfg.keys()=={"mode"} and cfg["mode"] in ("off","shadow","on"):
        pass
    elif key==QQ and cfg.keys()=={"enabled"} and type(cfg["enabled"])==bool:
        pass
    else:
        raise Error("INVALID_MODULE_POLICY")
    return cfg


def active(cfg):
    return cfg["enabled"] if "enabled" in cfg else cfg["mode"]!="off"


def current(c, ns, key):
    row = c.execute("""SELECT version,config FROM module_runtime_policies
        WHERE ns=%s AND module_key=%s AND status='APPLIED'""",(ns,key)).fetchone()
    if row is None:
        raise Error("MODULE_NOT_INITIALIZED",503)
    return row[0],_json(row[1])


def read_config(ledger,key):
    with ledger._connect() as c:
        return current(c,ledger.ns,key)[1]


def qq_on(ledger, fallback=False, conn=None):
    if not managed(ledger):
        return fallback
    if conn is None:
        with ledger._connect() as c:
            return qq_on(ledger,conn=c)
    return bool(conn.execute("""SELECT 1 FROM module_runtime_policies WHERE ns=%s AND module_key='qq_push'
        AND status='APPLIED' AND config->>'enabled'='true' AND NOT EXISTS
        (SELECT 1 FROM module_runtime_policies WHERE ns=%s AND module_key='qq_push'
         AND status='PENDING_ACK' AND config->>'enabled'='false')""",(ledger.ns,ledger.ns)).fetchone())


def freeze_news(c, ns, day):
    lock(c,ns)
    version,cfg = current(c,ns,NEWS)
    c.execute("""INSERT INTO round_news_policy(ns,trade_date,version,mode) VALUES(%s,%s,%s,%s)
        ON CONFLICT DO NOTHING""",(ns,day,version,cfg["mode"]))
    version, mode = c.execute("SELECT version,mode FROM round_news_policy WHERE ns=%s AND trade_date=%s",
                              (ns,day)).fetchone()
    return dict(news_policy_version=version,news_mode=mode)


def exposures(c, ns, exp):
    rows = c.execute("""SELECT track,body FROM stk_dual_accounts
        WHERE ns=%s AND experiment=%s""",(ns,VERSION+":"+exp)).fetchall()
    result = dict(positions=0,orders=0,tracks={},frozen_version=None)
    if not rows:
        return dict(result,state="UNINITIALIZED_FLAT")
    if len(rows)!=2:
        raise Error("DUAL_LEDGER_CORRUPTED",500)
    for track,raw in rows:
        body = _json(raw)
        if not isinstance(body,dict) or not all(isinstance(body.get(k),dict) for k in ("positions","orders")):
            raise Error("DUAL_LEDGER_CORRUPTED",500)
        result["tracks"][track] = counts = {k:len(body[k]) for k in ("orders","positions")}
        for k,n in counts.items():
            result[k]+=n
        observers = body.get("observers", {})
        if not isinstance(observers, dict):
            raise Error("DUAL_LEDGER_CORRUPTED",500)
        for observer in observers.values():
            if not isinstance(observer,dict) or not all(isinstance(observer.get(k),dict) for k in ("positions","orders")):
                raise Error("DUAL_LEDGER_CORRUPTED",500)
            for k in ("positions", "orders"):
                result.setdefault("observer_"+k, 0)
                result["observer_"+k] += len(observer[k])
        result["frozen_version"] = (body.get("setup") or {}).get("version")
    return dict(result,state="EXPOSED" if any(result.get(k) for k in ("orders","positions","observer_orders","observer_positions")) else "FLAT")


def snapshot(c,ns):
    mods = {k:dict(history=[],top_version=-1,ready=False,lane_state="INFRA_UNAVAILABLE",
                   pending=None,scheduled=None,busy_since=None) for k in KEYS}
    for key,raw in c.execute("""SELECT module_key,row_to_json(p) FROM module_runtime_policies p WHERE ns=%s
        AND status IN ('APPLIED','PENDING_ACK','SCHEDULED') ORDER BY version DESC""",(ns,)):
        row = _json(raw)
        mod = mods[key]
        if row["status"]=="APPLIED":
            mod.update(current=row["config"],version=row["version"],applied_at=row["applied_at"])
        else:
            mod["pending" if row["status"]=="PENDING_ACK" else "scheduled"]=row
    for k,v in c.execute("SELECT module_key,max(version) FROM module_runtime_policies WHERE ns=%s GROUP BY 1",(ns,)):
        mods[k]["top_version"]=v
    if any("current" not in m for m in mods.values()):
        raise Error("MODULE_NOT_INITIALIZED",503)
    for k,raw in c.execute("""SELECT module_key,row_to_json(s) FROM module_lane_state s WHERE ns=%s""",(ns,)):
        mods[k].update(_json(raw))
    return mods


def guards(c,ns,mods,key,cfg, *, applying=False):
    if active(cfg) and not mods[key]["ready"]:
        raise Error("INFRA_UNAVAILABLE",409)
    if key not in (PEN,DUAL):
        return
    dual,pen = mods[DUAL],mods[PEN]
    old = dual["current"]
    target = cfg if key==DUAL else old
    dual_lock(c,ns,old["experiment"],target["experiment"])
    book = exposures(c,ns,old["experiment"])
    if key==PEN:
        if cfg["enabled"] and cfg["sampling"]:
            return
        if active(old) or any(r and active(r["config"]) for r in (dual["pending"],dual["scheduled"])):
            raise Error("DUAL_REQUIRES_P1_P2",409)
    elif active(cfg):
        for other in [pen["current"],*(r["config"] for r in (pen["pending"],pen["scheduled"]) if r)]:
            if not other["enabled"] or not other["sampling"] or not pen["ready"]:
                raise Error("DUAL_REQUIRES_P1_P2",409)
    switching = target["experiment"]!=old["experiment"]
    if switching and exposures(c,ns,target["experiment"])["state"]=="EXPOSED":
        raise Error("TARGET_EXPERIMENT_EXPOSED",409)
    if switching or target["mode"] in ("off","observe"):
        if book["state"]=="EXPOSED":
            raise Error("DUAL_DRAIN_REQUIRED",409)
        if dual["busy_since"] and (applying or key==PEN or switching):
            raise Error("DUAL_FRAME_IN_FLIGHT",409)


def cutoff(pending,now):
    if not pending or pending["deferred"]:
        return
    day = pending["effective_date"]
    if day<now.date().isoformat() or (day==now.date().isoformat() and now.time()>=CUTOFF):
        raise Error("POLICY_CUTOFF",409)


def handle(ledger,calendar,action,body,now=None):
    ns = ledger.ns
    with ledger._connect() as c,c.transaction():
        if action in ("read","preview"):
            c.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        else:
            lock(c,ns)
        now=(now or datetime.now(CHINA)).astimezone(CHINA)
        mods=snapshot(c,ns)
        for m in mods.values():
            if m.get("heartbeat") and (datetime.now(CHINA)-datetime.fromisoformat(m["heartbeat"])).total_seconds()>30:
                m.update(lane_state="CONFIG_SYNC_DEGRADED",ready=False)
        if action=="read":
            for k,m in mods.items():
                m["history"]=[_json(r[0]) for r in c.execute("""SELECT row_to_json(p)
                    FROM module_runtime_policies p WHERE ns=%s AND module_key=%s ORDER BY version DESC LIMIT 12""",(ns,k))]
                last=c.execute("""SELECT row_to_json(r) FROM module_runtime_receipts r
                    WHERE ns=%s AND module_key=%s ORDER BY acked_at DESC LIMIT 1""",(ns,k)).fetchone()
                m["receipt"]=_json(last[0]) if last else None
            book=exposures(c,ns,mods[DUAL]["current"]["experiment"])
            row=c.execute("""SELECT version FROM stk_pen_exit_parameter_sets WHERE ns=%s
                AND status='APPLIED' ORDER BY applied_at DESC LIMIT 1""",(ns,)).fetchone()
            return dict(modules=mods,book=book,research=frozen_parameters(),threshold_version=row[0] if row else "SIM_TEMPLATE_V1",prefix=VERSION+":")
        key=body["module_key"]
        if key not in KEYS:
            raise Error("INVALID_MODULE")
        m=mods[key]
        scheduled=m["scheduled"]
        if action=="cancel":
            v=body["version"]
            if type(v)!=int:
                raise Error("INVALID_VERSION")
            if c.execute("""SELECT 1 FROM module_runtime_policies WHERE ns=%s AND module_key=%s
                    AND version=%s AND status='CANCELLED'""",(ns,key,v)).fetchone():
                return dict(cancelled=v)
            if not scheduled or scheduled["version"]!=v:
                raise Error("STALE_POLICY_VERSION",409)
            cutoff(scheduled,now)
            c.execute("""UPDATE module_runtime_policies SET status='CANCELLED',cancelled_at=%s
                WHERE ns=%s AND module_key=%s AND version=%s""",(now,ns,key,v))
            return dict(cancelled=v)
        cfg=validate(key,body["config"])
        digest=fingerprint(cfg)
        if action=="schedule":
            reason=body["reason"]
            if not isinstance(reason,str) or not reason.strip() or len(reason)>200:
                raise Error("INVALID_REASON")
            old=c.execute("""SELECT version,digest,reason,status FROM module_runtime_policies
                WHERE ns=%s AND module_key=%s AND preview_id=%s""",(ns,key,body["preview_id"])).fetchone()
            if old:
                if (old[1],old[2])!=(digest,reason):
                    raise Error("POLICY_CONFLICT",409)
                return dict(version=old[0],status=old[3])
        if m["pending"] or (m["lane_state"]=="DRAINING_STUCK" and m["busy_since"]):
            raise Error("MODULE_SWITCH_IN_PROGRESS",409)
        cutoff(scheduled,now)
        pre = key==NEWS or key==DUAL and (cfg["mode"]=="paper" or cfg["experiment"]!=m["current"]["experiment"])
        if scheduled and not pre:
            raise Error("CANCEL_SCHEDULE_FIRST",409)
        if cfg==m["current"] and m["lane_state"]!="DRAINING_STUCK":
            raise Error("NO_CHANGE",409)
        if key==DUAL and active(cfg) and not any(str(day)>=now.date().isoformat() for day in calendar):
            raise Error("TRADING_CALENDAR_EXHAUSTED",409)
        guards(c,ns,mods,key,cfg)
        day=effective_date(calendar,now) if pre else None
        mode="PREMARKET" if pre else "IMMEDIATE"
        binding=[(k,d["version"],d["top_version"],(d["pending"] or {}).get("version"),
                  (d["scheduled"] or {}).get("version")) for k,d in mods.items() if k==key or k in (PEN,DUAL) and key in (PEN,DUAL)]
        token=fingerprint([ns,key,SCHEMA,VERSION,binding,digest,day])
        if action=="preview":
            return dict(preview_id=token,apply_mode=mode,effective_date=day,
                        replacing=(scheduled or {}).get("version"),current=m["current"],config=cfg)
        if body["preview_id"]!=token:
            raise Error("PREVIEW_EXPIRED",409)
        if scheduled:
            c.execute("""UPDATE module_runtime_policies SET status='SUPERSEDED',cancelled_at=%s
                WHERE ns=%s AND module_key=%s AND status='SCHEDULED'""",(now,ns,key))
        version=m["top_version"]+1
        status="SCHEDULED" if pre else "PENDING_ACK"
        c.execute("""INSERT INTO module_runtime_policies
            (ns,module_key,version,status,apply_mode,config,digest,preview_id,reason,effective_date,submitted_at)
            VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
            (ns,key,version,status,mode,encode(cfg),digest,token,reason,day,now))
        return dict(version=version,status=status)


def dual_settings(cfg):
    return cfg["mode"],VERSION+":"+cfg["experiment"]


def frame_mode(c,ns,frozen):
    """Lock before settle() can mutate either book, through the checkpoint commit."""
    lock(c,ns)
    latest=snapshot(c,ns)
    pen,dual=latest[PEN],latest[DUAL]
    mode,exp=dual_settings(dual["current"])
    dual_lock(c,ns,dual["current"]["experiment"])
    if any(latest[k]["worker_boot_id"]!=frozen[k]["worker_boot_id"]
           or latest[k]["version"]!=frozen[k]["version"] for k in (PEN,DUAL)):
        return None
    if pen["pending"] or pen["lane_state"]!="ACTIVE" or mode=="off" or dual["lane_state"]=="DRAINING_STUCK":
        return None
    if dual["pending"]:
        target=dual["pending"]["config"]
        if target["mode"]!="drain" or dual_settings(target)[1]!=exp:
            return None
        return "drain"
    return mode
