"""Global, forward-only shadow rankings. No broker calls or supplier access."""
from collections import defaultdict
from decimal import Decimal, InvalidOperation
from datetime import timedelta, time

from modules.strategy_hermes.simulator import moment
from .scoring import percentile_rank, soft_penalty

D = Decimal
TRACKS = ("PURE", "FUSED")
VERSION = "dual-v1.1"
BULL, RANGE, BEAR = "BULL_OFFENSE", "RANGE_ROTATION", "BEAR_DEFENSE"
# W, R, Q, minimum E, slots, gross %, name %, per-trade risk bp, drift %
POLICY = {
    BULL: (25, 45, 30, 62, 4, 60, 15, 75, "1.5"),
    RANGE: (35, 35, 30, 65, 3, 36, 12, 60, "1"),
    BEAR: (45, 20, 35, 70, 1, 8, 8, 35, "0.7"),
}


def number(raw, default=0):
    try:
        n = D(str(raw))
        if n.is_finite():
            return n
    except InvalidOperation:
        pass
    return D(default)


def fresh(obs, now, after=None):
    if not obs or obs.get("quality") != "VALID":
        return False
    src = moment(obs["source"])
    return (src.date() == now.date() and src <= moment(obs["received"]) <= moment(obs["available"]) <= now
            and now-src <= timedelta(seconds=10) and (not after or src > moment(after)))


def window(report):
    start, updated = moment(report["seen"]), moment(report["updated"])
    plan = moment(report["planned"])
    if not (plan <= start <= plan+timedelta(seconds=600)
            and updated <= start <= updated+timedelta(seconds=60)):
        return None
    end = time(11, 30) if plan.hour < 12 else time(14, 55)
    return min(start+timedelta(seconds=30), plan+timedelta(seconds=600),
               plan.replace(hour=end.hour, minute=end.minute, second=0, microsecond=0))


def pool(rows):
    sources = defaultdict(list)
    for item in rows:
        sources[item["code"]].append(item)
    answer = {}
    for code, group in sorted(sources.items()):
        primary = min(group, key=lambda r: (-number(r["weight"]), r["priority"] or 999999,
                                            r["etf"], r["sector"]))
        answer[code] = dict(primary, sources=sorted({r["etf"] for r in group}))
    for row, score in zip(answer.values(), percentile_rank([number(r["weight"]) for r in answer.values()])):
        row["W"] = str(score)
    return answer


def metrics(stock, quote, parent):
    p, b = number(quote.get("price_cny")), number(parent.get("price_cny"))
    prev = number(quote.get("pre_close_cny"))
    base = number(parent.get("pre_close_cny") or parent.get("prev_close"))
    p0, b0 = number(stock["p0"]), number(stock["b0"])
    if min(p, b, prev, base, p0, b0) <= 0:
        return None
    u = 1 if stock["board"] == "MAINBOARD" else 2
    g, etf = 100*(p/prev-1), 100*(b/base-1)
    hi, lo = number(quote.get("high_cny")), number(quote.get("low_cny"))
    amount, shares = number(quote.get("amount_cny")), number(quote.get("volume_shares"))
    valid = (min(amount, shares, number(stock["adv5"])) > 0
             and quote.get("amount_unit_verified") is not False and quote.get("volume_unit_verified") is not False)
    return dict(last=p, gain=g, parent_gain=etf, prior=prev, unit=u, drift=100*(p/p0-1)/u,
                parent_high=100*(number(parent.get("high_cny"), b)/base-1),
                x=(g-etf+100*(p/p0-b/b0))/u, volume=amount/number(stock["adv5"]) if valid else None,
                D=100*(p-lo)/(hi-lo) if hi > lo > 0 and lo <= p <= hi else D(50),
                J=(20 if p*shares >= amount else 0) if valid else 10)


ENTRY_VERSION = "stock-entry-v2"
MAIN_CAP = "2.5"
OBSERVERS = ("2.75", "3.0")


def entry_policy():
    return dict(version=ENTRY_VERSION, main=MAIN_CAP, observers=list(OBSERVERS),
                regime=BEAR, max_age=10, max_skew=5, confirmations=2)


def parent_gate(stock, regime, cap):
    gate = stock.get("gate")
    if regime != BEAR or gate not in (None, "SKIP_CHASE_DAY_GAIN", "SKIP_CHASE_DAY_HIGH"):
        return gate
    # No retroactive change for locks produced before the new quote field existed.
    if "report_high" not in stock:
        return gate
    prior, price, high = (number(stock.get(k)) for k in ("report_prev", "b0", "report_high"))
    if min(prior, price, high) <= 0:
        return "PARENT_FACTS_MISSING"
    if (price-prior)*100 >= prior*number(cap):
        return "STOCK_PARENT_GAIN"
    if (max(price, high)-prior)*100 >= prior*number(cap):
        return "STOCK_PARENT_HIGH"
    return None


def eligible(s, m, regime, blocked):
    if blocked:
        return blocked
    if m["gain"] <= 0:
        return "NOT_RISING"
    if regime != BULL and m["gain"] < m["parent_gain"]:
        return "WEAKER_THAN_ETF"
    if regime == RANGE and max(m["parent_gain"], m["parent_high"]) >= 2:
        return "ETF_CHASE"
    if regime == BEAR:
        if m["parent_gain"] >= number(s.get("entry_cap", MAIN_CAP)):
            return "ETF_CHASE"
        if m["parent_gain"] <= 0 or m["J"] != 20:
            return "DEFENSIVE_GATE"
    if not D("-1.5") <= m["drift"] <= number(POLICY[regime][8]):
        return "DRIFT"
    if m["gain"] > (7 if m["unit"] == 1 else 13):
        return "CHASE"
    return None


def order(rows, track):
    return sorted(rows, key=lambda r: (-number(r[track]), -number(r["PURE"]),
                                        -number(r["weight"]), r["code"]))


def rank(stocks, quotes, now, report, regime, fallback, previous, blocked, *, cap=MAIN_CAP):
    """Both accounts always see the same sample base, independent of seats and book coverage."""
    age = (now-moment(report["cutoff"])).total_seconds()
    policy = POLICY[regime]
    floor = (70 if fallback else policy[3]) + (5 if age > 480 else 2 if age > 300 else 0)
    valid, result = {}, {}
    for code, stock in stocks.items():
        q, b = quotes.get(code), quotes.get(stock["etf"])
        row = result[code] = dict(stock, reason="QUOTE_STALE", floor=floor, entry_version=ENTRY_VERSION,
                                  entry_cap=cap if regime == BEAR else None, gate=parent_gate(stock, regime, cap))
        if not (fresh(q, now, report["ranked"]) and fresh(b, now, report["ranked"])):
            continue
        if abs(moment(q["source"])-moment(b["source"])) > timedelta(seconds=5):
            row["reason"] = "PAIR_SKEW"
            continue
        m = metrics(stock, q["payload"], b["payload"])
        if m:
            valid[code] = m
            row.update(q_at=q["source"], b_at=b["source"], quote=q["batch"], benchmark=b["batch"])
    for field, key in (("x", "R"), ("volume", "V")):
        group = [m for m in valid.values() if m[field] is not None]
        for m, v in zip(group, percentile_rank([m[field] for m in group])):
            m[key] = v
    for code, m in valid.items():
        r = result[code]
        adj = max(0, m["R"]-soft_penalty(r["board"], m["gain"]/100))
        quality = (50*m.get("V", D(50))+30*m["D"])/100 + m["J"]
        e = (policy[0]*number(r["W"])+policy[1]*adj+policy[2]*quality)/100
        l = max(D(50), number(r["right"])) if r["right_status"] == "READY" else D(50)
        f = (7*e+3*l)/10
        reason = eligible(r, m, regime, blocked.get(code) or blocked.get(r["etf"]) or r.get("gate"))
        if not 0 <= age <= 600:
            reason = "LATE"
        before = previous.get(code, {})
        consecutive = (before.get("base_ok") and 0 < (now-moment(before["at"])).total_seconds() <= 10
                       and moment(r["q_at"]) > moment(before["q_at"])
                       and moment(r["b_at"]) > moment(before["b_at"])
                       and number(before["E"]) >= floor)
        if e < floor:
            reason = reason or "LOW_E"
        r.update(E=str(e), F=str(f), L=str(l), R=str(adj), Q=str(quality), V=str(m.get("V", 50)),
                 volume_known="V" in m, D=str(m["D"]), J=m["J"], gain=str(m["gain"]), parent_gain=str(m["parent_gain"]),
                 last=str(m["last"]), prior=str(m["prior"]), drift=str(m["drift"]), at=now.isoformat(),
                 base_ok=not reason, reason=reason or (None if consecutive else "WAIT_SECOND"),
                 PURE=str(min(e, number(before["E"])) if consecutive else e),
                 FUSED=str(min(f, number(before["F"])) if consecutive else f))
    for track in TRACKS:
        for i, item in enumerate(order([result[k] for k in valid], track), 1):
            item[track+"_rank"] = i
    return result


def shortlist(rows, accounts, limit, previous=None, alternate=False, report_id=None):
    """Take one leader per free sector, then backups. Deduplicate at the physical request boundary."""
    picks, queues = [], []
    previous = previous or {}
    for track in (TRACKS[::-1] if alternate else TRACKS):
        account = accounts[track]
        used = {x["sector"] for x in list(account["positions"].values()) + list(account["orders"].values())}
        left = limit-len(used)
        if left <= 0:
            continue
        leaders, rest, retry, seen = [], [], [], set()
        for r in order([item for item in rows.values() if item.get("base_ok")], track):
            if report_id and report_id+":"+r["code"] in account["tried"]:
                continue
            if r["sector"] in used or r["code"] in account["positions"] or r["code"] in account["orders"]:
                continue
            if previous.get(r["code"],{}).get("misses",0)>=2:
                retry.append(r["code"])
                continue
            (rest if r["sector"] in seen else leaders).append(r["code"])
            seen.add(r["sector"])
        queues.append((leaders+rest+retry)[:2*left+3])
    for i in range(max(map(len,queues),default=0)):
        for queue in queues:
            if i<len(queue) and queue[i] not in picks:
                picks.append(queue[i])
    return picks
