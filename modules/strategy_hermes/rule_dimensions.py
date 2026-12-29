"""Attribution after global deduplication. Monetary values are in yuan."""
from collections import Counter, OrderedDict, defaultdict
from concurrent.futures import Future
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from threading import BoundedSemaphore, Lock
import json

from .stage2 import market_regime
from .strategy_policy import enabled
from .simulator import CHINA, money, moment
from .ledger import fingerprint

UNKNOWN = "UNKNOWN"
REGIMES = ("BEAR_DEFENSE", "RANGE_ROTATION", "BULL_OFFENSE", UNKNOWN)


class Busy(Exception):
    pass


class SnapshotCache:
    """One owner per snapshot with bounded waiting, memory and compute slots."""
    def __init__(self):
        self.lock = Lock()
        self.ready = OrderedDict()
        self.pending = {}
        self.owners = BoundedSemaphore(2)
        self.waiters = BoundedSemaphore(1)

    def get(self, key, compute):
        with self.lock:
            body = self.ready.get(key)
            if body is not None:
                self.ready.move_to_end(key)
            else:
                future = self.pending.get(key)
                owner = future is None
                if owner:
                    if not self.owners.acquire(False):
                        raise Busy()
                    future = self.pending[key] = Future()
        if body is not None:
            return json.loads(body)
        if not owner:
            if not self.waiters.acquire(False):
                raise Busy()
            try:
                return json.loads(future.result(timeout=6))
            except TimeoutError:
                raise Busy() from None
            finally:
                self.waiters.release()
        try:
            result = compute()
            body = json.dumps(result, ensure_ascii=False, separators=(",", ":")).encode()
            with self.lock:
                if len(body) <= 4 * 1024 * 1024:
                    self.ready[key] = body
                    if len(self.ready) > 8:
                        self.ready.popitem(last=False)
            future.set_result(body)
            return result
        except BaseException as exc:
            future.set_exception(exc)
            raise
        finally:
            with self.lock:
                del self.pending[key]
            self.owners.release()


def market_days(conn, days, start, end, now, ns=None):
    """Classify from the last published T-1 index history visible by 09:00 on each day."""
    if not enabled("RULE_DIMENSIONS"):
        return {}, {}
    sessions = [d for d in days if d <= now.date().isoformat()]
    eligible = [d for d in sessions if d >= start and d <= end]
    if not eligible:
        return {}, {}
    index = {d: i for i, d in enumerate(sessions)}
    window = sessions
    records = {}
    if conn.execute("SELECT to_regclass('supplier_market_batches')").fetchone()[0]:
        # Only the last version before each morning matters. Never use a later correction.
        rows = conn.execute("""SELECT DISTINCT ON (code, next_day) code,next_day,body,collected_at
          FROM (SELECT scope->>'StockID' AS code, body,collected_at,batch_id,
              ((collected_at AT TIME ZONE 'Asia/Shanghai') - interval '9 hours'
               - interval '1 microsecond')::date + 1 AS next_day
            FROM supplier_market_batches WHERE provider='kaipanla' AND endpoint='107'
              AND scope->>'purpose'='index-kline' AND collected_at <= %s
              AND collected_at >= %s::date - interval '30 days') s
          ORDER BY code,next_day,collected_at DESC,batch_id DESC""", (now,window[0])).fetchall()
        for code, d, body, at in rows:
            if code in market_regime.INDEXES["DUAL"]:
                raw = json.loads(body) if isinstance(body,str) else body
                records.setdefault(d.isoformat(), {})[code] = [
                    r for r in raw["rows"] if datetime.combine(date.fromisoformat(r["trade_date"]),time(15),CHINA)<=at]
    frozen = {}
    if ns and conn.execute("SELECT to_regclass('strategy_journal')").fetchone()[0]:
        frozen = dict(conn.execute("""SELECT (at AT TIME ZONE 'Asia/Shanghai')::date::text, event->>'regime'
            FROM strategy_journal WHERE ns=%s AND kind='premarket' AND at<=%s
            AND recorded_at<=%s AND event->>'regime' IS NOT NULL ORDER BY seq""",(ns,now,now)).fetchall())
    keys = sorted(records, reverse=True)
    current, result, runs = {}, {}, {}
    run = None
    for day in window:
        while keys and keys[-1] <= day:
            current.update(records[keys.pop()])
        status = UNKNOWN
        if index[day] and current and day+"T09:00:00" <= now.astimezone(CHINA).isoformat():
            label = market_regime.classify(current, sessions[index[day]-1], "DUAL")
            if not label["flags"]:
                status = label["market_regime"]
        # An archived fallback RANGE alone is not evidence of a successful classification.
        if frozen.get(day) in REGIMES[:3] and (status!=UNKNOWN or frozen[day]!="RANGE_ROTATION"):
            status = frozen[day]
        if run is None or run["regime"] != status:
            run = dict(id=day+"/"+status, start=day, regime=status)
        run["end"] = day
        if day in eligible:
            result[day] = status
            runs[day] = run
    return result, {day:dict(run,source=("FROZEN" if result[day]!=UNKNOWN and day in frozen else
                               "DERIVED" if result[day]!=UNKNOWN else UNKNOWN)) for day,run in runs.items()}


def version_at(history, at, key="applied_at"):
    eligible = [row for row in (history or []) if row.get(key) and moment(row[key]) <= moment(at)]
    return max(eligible, key=lambda x: moment(x[key]), default={})


def detail(row):
    rid, reason = row["rule_id"], row["reason"]
    if rid == "PRICE_DEVIATION_CANCEL":
        evidence = row.get("band") or {}
        if all(evidence.get(k) is not None for k in ("low","high","last_price")):
            price = Decimal(evidence["last_price"])
            if price > Decimal(evidence["high"]):
                return "ABOVE_UPPER_BAND", "EXACT"
            if price < Decimal(evidence["low"]):
                return "BELOW_LOWER_BAND", "EXACT"
        return UNKNOWN, UNKNOWN
    if rid == "THIN_BOOK_CANCEL":
        block = row.get("book_block")
        if block in ("MISSING_BOOK","CROSSED_BOOK","HALTED","STALE_BOOK"):
            return "UNFILLABLE_BOOK","EXACT"
        value = {"ASK_DEPTH_TOO_LOW":"LOW_ASK_DEPTH", "SPREAD_TOO_WIDE":"WIDE_SPREAD"}.get(block)
        return (value,"EXACT") if value else (UNKNOWN,UNKNOWN)
    if rid == "RED_OVERLAY_SELL":
        value = {"BREAKEVEN_PROTECT":"OVERLAY_BREAKEVEN","TARGET_PROFIT_REDUCE":"OVERLAY_TARGET_REDUCE",
                 "TRAILING_TAKE_PROFIT":"OVERLAY_TRAILING"}.get(reason)
        return (value,"EXACT") if value else (UNKNOWN,UNKNOWN)
    if rid == "PRIORITY_DEMOTION_BLOCK":
        return (reason, "EXACT") if reason else (UNKNOWN, UNKNOWN)
    if rid in ("SKIP_ADD_EXTREME_PANIC", "T0_CLOSE_RECOVERED_CANCELLED", "SUPERSEDED_BY_STAGED_ADD"):
        return rid, "EXACT"
    if rid.startswith("LIMIT_") and rid.endswith(("ROTATION","OFFENSE","DEFENSE")):
        return ("CAPACITY_FULL" if row.get("_capacity_full") else "REGIME_CAP_BLOCKED"),"DERIVED"
    return (reason,"EXACT") if reason else (UNKNOWN, UNKNOWN)


PENDING_LABELS = {
    "QUOTE_MISSING": "决策时缺少个股报价",
    "QUOTE_SKEW": "个股与母基报价不同步",
    "QUOTE_INVALID": "决策报价不可用",
    "ENTRY_WINDOW": "入场采样失败或超时",
    "OUT_OF_SCOPE": "超出选股范围",
    "NO_STOCK_TRADE": "个股被拦截，无可用成交退出",
    "STOCK_EXIT": "缺少带版本的退出或配对结果",
    "NO_REFERENCE": "缺少有效参考价",
    "FIRST_SESSION": "缺少可用的后续日线",
    "OBSERVATION": "尚无完整的退出结果",
    "LIVE_RESULT": "缺少实盘周期结算",
    "COMPARISON": "缺少对照成交或价格",
}


def pending_reason(row):
    """Attribute missing evidence without marking a blocked stock as a simulated fill."""
    if row["verdict"] != "PENDING":
        return None
    if row.get("asset_type") == "STOCK":
        if row["rule_id"] == "STK_QUOTE_STALE_OR_INVALID":
            return {"STOCK_QUOTE_MISSING": "QUOTE_MISSING",
                    "STOCK_ETF_SKEW_EXCEEDED": "QUOTE_SKEW"}.get(row["reason"], "QUOTE_INVALID")
        if row["rule_id"] == "STK_P2_DATA_OR_TIMING_FAULT":
            return "ENTRY_WINDOW"
        if row["rule_id"] == "STK_OUT_OF_SCOPE":
            return "OUT_OF_SCOPE"
        if row["mechanism"] != "ENTRY_BLOCK":
            return "STOCK_EXIT"
        return "NO_STOCK_TRADE" if row.get("ref_price") else "NO_REFERENCE"
    if row["mechanism"] == "LIVE_SKIP":
        return "LIVE_RESULT"
    if row["mechanism"] != "ENTRY_BLOCK":
        return "COMPARISON"
    if not row.get("ref_price"):
        return "NO_REFERENCE"
    return "OBSERVATION" if row.get("t1_return") is not None else "FIRST_SESSION"


def summary(rows, rule=False):
    primary = [r for r in rows if r["dedup_primary" if rule else "global_primary"]]
    counts = Counter(r["verdict"] for r in primary)
    positive,negative = counts["AVOIDED_RISK"],counts["MISSED_PROFIT"]
    decided = positive+negative+counts["NEUTRAL"]
    values = [Decimal(r["rule_impact_cny"]) for r in primary if r["rule_impact_cny"] is not None]
    rates = [Decimal(r["eval_return"]) for r in primary if r.get("eval_return") is not None]
    by_rule, by_mechanism = defaultdict(Decimal),defaultdict(Decimal)
    for row in primary:
        if row["rule_impact_cny"] is not None:
            val = Decimal(row["rule_impact_cny"])
            by_rule[row["rule_id"]] += val
            by_mechanism[row["mechanism"]] += val
    return dict(triggers=len(rows), unique_triggers=len(primary), positive=positive,negative=negative,
                pending=counts["PENDING"],decided=decided,priced=len(values),
                positive_rate=str(round(Decimal(positive)/decided,4)) if decided else None,
                mean_eval_return=str(round(sum(rates)/len(rates),6)) if rates else None,
                net_impact_cny=str(money(sum(values,Decimal(0)))),
                avoided=str(money(sum((v for v in values if v>0),Decimal(0)))),
                missed=str(money(sum((v for v in values if v<0),Decimal(0)))),
                best=max((k for k in by_rule if by_rule[k]>0),key=by_rule.get,default=None),
                worst=min((k for k in by_rule if by_rule[k]<0),key=by_rule.get,default=None),
                mechanisms={k:str(money(v)) for k,v in by_mechanism.items()})


def group(rows, fields, rule=False):
    buckets = defaultdict(list)
    for r in rows:
        buckets[tuple(r.get(f) or UNKNOWN for f in fields)].append(r)
    return [dict(zip(fields,key), **summary(items,rule)) for key,items in sorted(buckets.items())]


def _components(policy):
    """Changing another rule never ends a rule's effective interval."""
    for regime,cap in policy["caps"].items():
        yield "LIMIT_"+regime,regime,cap,True
        for key,rule in (("max_day_gain","CHASE_DAY_GAIN"),("max_day_high_gain","CHASE_DAY_HIGH")):
            limit = policy["chase_guard"][key][regime]
            yield rule,regime,limit,limit is not None
    yield "RANGE_NON_BULLISH_DAILY","RANGE_ROTATION",policy["range_ma20"],policy["range_ma20"]
    yield "RED_OVERLAY_SELL",None,policy["red_overlay"],policy["red_overlay"]
    yield "PRICE_DEVIATION_CANCEL",None,policy["band"],policy["band"]["enabled"]
    yield "STOP_COOLDOWN_TODAY",None,policy["cooldown"],policy["cooldown"]!="DISABLED"
    weak = policy["weak"]
    recovery = policy.get("stop_recovery")
    if recovery:
        priority, staged = policy["priority_guard"],policy["staged_entry"]
        yield "PRIORITY_DEMOTION_BLOCK",None,priority,priority["enabled"] and any(
            priority[k] for k in ("hard_block_reasons","strict_block_slots","strict_block_regimes"))
        for rule in ("SKIP_ADD_EXTREME_PANIC","SUPERSEDED_BY_STAGED_ADD"):
            yield rule,None,staged,staged["enabled"] and bool(staged["regimes"])
        yield "T0_CLOSE_RECOVERED_CANCELLED",None,recovery,recovery["t0_close_unlock"]
    yield "WEAK_CONFIRMATION_HOLD",None,(weak,recovery),bool(weak["skip_morning"] or weak["check_price"]
            or weak["late_repair_slots"] or recovery and recovery["overnight_review_mode"]!="DISABLED")


def rule_intervals(state,rows,markets):
    """Half-open effective intervals within the available policy history, one per changed definition."""
    origin = state.get("policy_origin")
    if not origin or not markets:
        return []
    history = [dict(version=0,policy=origin,effective_at=None),*state["policy_history"]]
    series = defaultdict(list)
    for row in history:
        from .strategy_policy import normalize_policy,validator
        policy=row["policy"]
        if any("stop_recovery" in h["policy"] for h in history):
            policy=normalize_policy(policy,validator(policy),state.get("strategy_revision"))
        for rule,regime,value,on in _components(policy):
            bucket=series[rule,regime]
            if bucket and bucket[-1]["definition"]==value:
                continue
            if bucket:
                bucket[-1]["end"]=row["effective_at"]
            bucket.append(dict(rule_id=rule,regime=regime,version=row["version"],definition=value,
                               start=row["effective_at"],end=None,lifecycle_state="ACTIVE" if on else
                               ("EXITED_SHADOW" if any(x["lifecycle_state"]=="ACTIVE" for x in bucket) else "PRE_JOIN")))
    result = []
    for (rule,regime),bucket in series.items():
        if len(bucket)==1:
            continue
        for item in bucket:
            start,end=item["start"],item["end"]
            days=[d for d in markets if (not start or d>=start[:10]) and (not end or d<end[:10])]
            if not days:
                continue
            selected = [r for r in rows if r["rule_id"]==rule and r["trade_date"] in days and
                        (not regime or regime==r["execution_regime"])]
            stats=summary(selected,True)
            result.append(dict(item,sessions=len(days),sample=stats["unique_triggers"],priced=stats["priced"],
                               daily_cny=str(money(Decimal(stats["net_impact_cny"])/len(days)))
                               if stats["priced"] else None,net_cny=stats["net_impact_cny"] if stats["priced"] else None,
                               by_market=dict(Counter(markets[d] for d in days))))
    return result


def enrich(rows, state, rules, markets, runs, stock=False):
    if not enabled("RULE_DIMENSIONS"):
        return {}
    revisions = state.get("revision_history",[])
    history = state.get("policy_history",[])
    occurrences = Counter()
    for r in rows:
        day, at, rid = r["trade_date"],r["at"],r["rule_id"]
        revision = version_at(revisions, at, "effective_at")
        rev = revision.get("id") or (revisions[0].get("previous") if revisions else
                                     (state.get("strategy_revision") or {}).get("id"))
        policy = version_at(history,at,"effective_at") if not stock else {}
        version = policy.get("version",0)
        if stock:
            epoch = str(r.get("research_version") or UNKNOWN) + "/门限" + str(
                r["parameters_version"] if r.get("parameters_version") is not None else UNKNOWN)
        else:
            threshold = version_at(state.get("parameter_history",[]), at).get("version",0)
            epoch = f"{rev or UNKNOWN}/P{version}/门限{threshold}"
        d = date.fromisoformat(day)
        primary = r.get("_global_primary", r["_entry_primary"] if r["mechanism"]=="ENTRY_BLOCK" else r["dedup_primary"])
        sub,quality = detail(r)
        missing = pending_reason(r)
        r.update(pending_reason=missing, pending_note=PENDING_LABELS.get(missing))
        r.update(global_primary=bool(primary and not rules[rid]["diagnostic"]),
                 diagnostic=rules[rid]["diagnostic"], sub_reason=sub, evidence_quality=quality,
                 market_regime_at_decision=markets.get(day,UNKNOWN), execution_regime=r.get("execution_regime",r.get("regime")),
                 entry_regime=r.get("entry_regime"), market_classifier="DUAL-v1", market_cutoff=day+"T09:00:00+08:00", market_source=runs.get(day,{}).get("source",UNKNOWN),
                 week=(d-timedelta(days=d.weekday())).isoformat(), run_id_market=runs.get(day,{}).get("id",UNKNOWN),
                 policy_version=None if stock else version,epoch=epoch,lifecycle_state="ACTIVE",
                 event_key=fingerprint([at,rid,r.get("run_id"),r.get("symbol") or r["etf"],r.get("cycle_id"),r["reason"]]))
        occurrences[r["event_key"]] += 1
        if occurrences[r["event_key"]]>1:
            r["event_key"] += "-"+str(occurrences[r["event_key"]])
        r["board_group"] = ("ETF" if not stock or r.get("asset_type")=="ETF"
                            else r.get("board_type") or UNKNOWN)
    population = [r for r in rows if not r["diagnostic"]]
    periods = {}
    for label,field in [("DAY","trade_date"),("WEEK","week"),("REGIME_RUN","run_id_market")]:
        groups = defaultdict(list)
        dates = defaultdict(list)
        for day,regime in markets.items():
            d = date.fromisoformat(day)
            name = {"DAY":day, "WEEK":(d-timedelta(days=d.weekday())).isoformat(),
                    "REGIME_RUN":runs[day]["id"]}[label]
            dates[name].append(day)
        for r in population:
            groups[r[field]].append(r)
        periods[label] = []
        for key in sorted(set(dates)|set(groups)):
            days = dates[key] or sorted({r["trade_date"] for r in groups[key]})
            info = runs.get(days[0],{}) if label=="REGIME_RUN" else {}
            periods[label].append(dict(id=key, start=days[0],end=days[-1],sessions=len(days),
                regime=markets.get(days[0],UNKNOWN) if label!="WEEK" else None,
                full_start=info.get("start"),full_end=info.get("end"),**summary(groups[key])))
    return dict(by_regime=[dict(regime=k,**summary([r for r in population if r["market_regime_at_decision"]==k]))
                           for k in REGIMES],by_period=periods,
                by_lifecycle=group(population,["epoch","lifecycle_state"]),
                rule_intervals=[] if stock else rule_intervals(state,population,markets),
                sub_breakdowns=group(rows,["rule_id","market_regime_at_decision","board_group","sub_reason"],True),
                pending_reasons=dict(Counter(r["pending_reason"] for r in population
                                             if r["global_primary"] and r["pending_reason"])),
                quality=dict(Counter(r["evidence_quality"] for r in rows)),
                market_quality=dict(Counter(r["market_source"] for r in rows)),
                calendar=list(markets),algorithm="rule-dimensions-v1")
