"""Independent paper portfolios. No broker actions or private market subscriptions."""
from datetime import timedelta, time
from decimal import Decimal as D, ROUND_HALF_UP, ROUND_DOWN, ROUND_UP
from math import ceil

from modules.strategy_hermes.ledger import fingerprint
from modules.strategy_hermes.simulator import moment
from .dual_rank import POLICY, BEAR, number, fresh, order
from .exit_replay import compute_protection_line
from .exit_thresholds import params
from .scoring import soft_penalty

CAPITAL = D("50000")
FEE = D("0.00075")


def money(x, rounding=ROUND_HALF_UP):
    return x.quantize(D(".01"), rounding=rounding)


def account():
    return dict(cash=str(CAPITAL), positions={}, orders={}, fees="0", realized="0", tried=[],
                day=None, buys=0, turnover="0", top=None)


def balances(a):
    held = sum((number(p["last"])*p["qty"] for p in a["positions"].values()), D(0))
    locked = sum((number(o["reserve"]) for o in a["orders"].values()), D(0))
    return dict(nav=str(money(number(a["cash"])+held)), gross=str(held), locked=str(locked),
                free=str(number(a["cash"])-locked))


def reserve(qty, px):
    gross = qty*px
    return money(gross+max(D(5), gross*FEE), ROUND_UP) if qty else D(0)


def units(board, qty):
    if board == "STAR":
        return qty if qty >= 200 else 0
    return (qty//100)*100


def level(book, side):
    raw = book["payload"]
    ps = raw.get(side+"_prices") or []
    qs = raw.get(side+"_quantities") or []
    if not ps or not qs or raw.get("unit") != "SHARES":
        return D(0), 0
    return number(ps[0]), int(number(qs[0]))


def valid_price(rule, price):
    tick = number(rule.get("tick_size"))
    return (tick > 0 and number(rule.get("limit_up")) >= price >= number(rule.get("limit_down")) > 0
            and price % tick == 0)


def precheck(r, frame):
    code, now = r["code"], frame["now"]
    book = frame["books"].get(code)
    rule = frame["rules"].get(code, {})
    if not fresh(book, now, frame["report"]["ranked"]):
        return "BOOK_STALE"
    clocks = [moment(x) for x in (r["q_at"], r["b_at"], book["source"])]
    if max(clocks)-min(clocks) > timedelta(seconds=5):
        return "BOOK_SKEW"
    ask, qty = level(book, "ask")
    bid, bid_qty = level(book, "bid")
    if ask <= 0 or qty <= 0:
        return "NO_ASK"
    if bid <= 0 or bid_qty <= 0 or ask <= bid or (ask/bid-1) > D(".003"):
        return "SPREAD"
    last = number(r["last"])
    if not all(valid_price(rule, p) for p in (ask, bid, last)):
        return "RULE_PARTIAL"
    if max(ask, last) >= number(rule["limit_up"]):
        return "LIMIT_POLICY"
    g = max(ask, last)/number(r["prior"])-1
    main = r["board"] == "MAINBOARD"
    if g > (D(".07") if main else D(".13")):
        return "CHASE"
    if not D("-1.5") <= 100*(ask/number(r["p0"])-1)/(1 if main else 2) <= number(frame["policy"][8]):
        return "DRIFT"
    if not units(r["board"], qty//2):
        return "THIN_BOOK"
    if soft_penalty(r["board"], g) > soft_penalty(r["board"], number(r["gain"])/100):
        deduction = min(D(15), number(r["R"]))*frame["policy"][1]/100
        e = number(r["E"])-deduction
        f = number(r["F"])-deduction*D(".7")
        r.update(E=str(e), F=str(f), R=str(max(D(0),number(r["R"])-15)), PURE=str(min(number(r["PURE"]),e)),
                 FUSED=str(min(number(r["FUSED"]),f)),ask_penalty=str(deduction))
        if e < r["floor"]:
            r["base_ok"] = False
            return "LOW_E"
    r.update(ask=str(ask), depth=qty, book=book["batch"], book_at=book["source"])
    return None


def position_exit(p, quote, rule, now):
    """A raised protection line is effective on the next minute of observed quotes."""
    if not fresh(quote, now) or (p.get("last_at") and moment(quote["source"])<moment(p["last_at"])):
        return
    px = number(quote["payload"].get("price_cny"))
    if px <= 0:
        return
    p.update(last=str(px), last_at=quote["source"])
    day = now.date().isoformat()
    if day < p["next_day"] or p.get("exit"):
        return
    at = moment(quote["source"])
    minute = at.strftime("%Y-%m-%dT%H:%M")
    cfg = params(p["params"])
    if p.get("minute") != minute:
        if p.get("minute"):
            new, tier = compute_protection_line(number(p["cost"]), number(p["stop"]), number(p["peak"]), cfg)
            p.update(stop=str(new), tier=tier, locked=p.get("closed_at_limit", False) and p["minute"][:10] == day)
        p["minute"] = minute
    up = number(rule.get("limit_up"))
    if px <= number(p["stop"]):
        p["exit"] = "HARD_STOP" if not p["tier"] else "TRAILING_STOP_T"+str(p["tier"])
    elif p.get("locked") and up > 0 and px <= up*(1-cfg.limit_up_break):
        p["exit"] = "LIMIT_UP_BREAK"
    elif at.time() >= time(14, 50) or day > p["next_day"]:
        p["exit"] = "TIME_EXIT"
    p.update(peak=str(max(px, number(p["peak"]))), closed_at_limit=px == up)


def match(a, o, now, book, rule):
    side, code = o["side"], o["code"]
    buy = side == "BUY"
    px, depth = level(book, "ask" if buy else "bid")
    if not valid_price(rule, px) or px <= 0 or depth <= 0:
        return None
    if buy and (px > number(o["limit"]) or px >= number(rule.get("limit_up"))):
        return None
    qty = min(o["left"], depth//2)
    if qty < o["left"]:
        qty = units(o["board"], qty)
    if not qty:
        return None
    value, cash = px*qty, number(a["cash"])
    cost = money(value*FEE)
    p = a["positions"].get(code)
    if buy:
        other_locked = number(balances(a)["locked"])-number(o["reserve"])
        if value+cost > cash-other_locked:
            return None
        if p is None:
            p = a["positions"][code] = dict(code=code, sector=o["sector"], board=o["board"], qty=0,
                day=a["day"], opened=now.isoformat(), next_day=o["next_day"], params=o["params"],
                version=o["version"], regime=o["regime"], invested="0", basis="0", tier=0,
                entry_version=o.get("entry_version"), entry_cap=o.get("entry_cap"),
                entry_order=o["id"], entry_frame=o.get("entry_frame"), etf=o["etf"], delay=o["delay"], report=o["report"], replacement=o.get("replacement"))
        p["qty"] += qty
        avg = (number(p["basis"])+value)/p["qty"]
        p.update(invested=str(number(p["invested"])+value+cost), basis=str(number(p["basis"])+value),
                 last=str(px), cost=str(avg), stop=str(avg*(1-number(p["params"]["sl"]))), peak=str(avg))
        a["cash"] = str(cash-value-cost)
        a["turnover"] = str(number(a["turnover"])+value)
        pnl = None
    else:
        allocation = money(number(p["invested"])*qty/p["qty"])
        pnl = value-cost-allocation
        p.update(invested=str(number(p["invested"])-allocation), qty=p["qty"]-qty)
        if not p["qty"]:
            del a["positions"][code]
        a["cash"] = str(cash+value-cost)
        a["realized"] = str(number(a["realized"])+pnl)
    a["fees"] = str(number(a["fees"])+cost)
    o["left"] -= qty
    if buy:
        # The fee buffer belongs to the order, not to each partial fill.
        o["reserve"] = str(max(D(0),min(reserve(o["left"], number(o["limit"])),number(o["reserve"])-value-cost)))
    return dict(kind="FILL" if not o["left"] else "PARTIAL", side=side, code=code, order=o["id"],
                etf=o.get("etf") or p.get("etf"), entry_frame=p.get("entry_frame"),
                entry_version=p.get("entry_version"), entry_cap=p.get("entry_cap"),
                quantity=qty, price=str(px), fee=str(cost), pnl=str(pnl) if pnl is not None else None,
                reason=o["reason"], book=book["batch"], source=book["source"], limit=o.get("limit"),
                regime=o["regime"], version=o["version"], entry_order=p["entry_order"], cost=p["cost"],
                stop=p["stop"], report=o["report"], delay=o["delay"], replacement=p.get("replacement"), remaining=o["left"])


def journal(a, event):
    return dict(event, cash=a["cash"], **balances(a))


def settle(a, frame):
    now, events = frame["now"], []
    day = now.date().isoformat()
    if a["day"] != day:
        a.update(day=day, buys=0, turnover="0", tried=[], top=None)
    for code, o in sorted(a["orders"].items(),key=lambda item:item[1]["side"]!="SELL"):
        book = frame["books"].get(code)
        stop = moment(o["expires"])
        reason = frame["halt"].get(code)
        if o["side"] == "BUY":
            reason = reason or frame.get("blocked", {}).get(code)
            if frame["risk"] == "RED" or not frame["enabled"]:
                reason = "RED" if frame["risk"] == "RED" else "DRAIN"
        if (not reason and fresh(book, now, o["sent"]) and moment(book["source"]) < stop
                and now <= stop and (not o.get("used") or moment(book["source"]) > moment(o["used"]))):
            o["used"] = book["source"]
            fill = match(a, o, now, book, frame["rules"].get(code, {}))
            if fill:
                events.append(journal(a, fill))
        if not o["left"] or reason or now >= stop:
            del a["orders"][code]
            if o["left"]:
                events.append(journal(a, dict(o, kind="CANCEL", order=o["id"], quantity=o["left"],
                                              released=o["reserve"], reason=reason or "EXPIRED")))
                if o["side"]=="BUY" and code not in a["positions"]:
                    a.setdefault("released", []).append((o["report"],o["id"]))
    for code, p in a["positions"].items():
        position_exit(p, frame["quotes"].get(code), frame["rules"].get(code, {}), now)
        if not p.get("exit") or code in a["orders"] or code in frame["halt"] or now.time() >= time(14,56,30):
            continue
        o = dict(side="SELL", etf=p.get("etf"), entry_frame=p.get("entry_frame"), code=code, board=p["board"], sector=p["sector"], sent=now.isoformat(),
                 expires=min(now+timedelta(seconds=15), now.replace(hour=14, minute=56, second=30, microsecond=0)).isoformat(),
                 left=p["qty"], reserve="0", reason=p["exit"], report=p["report"], delay=p["delay"],
                 entry_version=p.get("entry_version"), entry_cap=p.get("entry_cap"),
                 stop=p["stop"], cost=p["cost"], entry_order=p["entry_order"],
                 regime=p["regime"], version=p["version"], id=fingerprint([p["entry_order"], now.isoformat()])[:24])
        a["orders"][code] = o
        events.append(journal(a, dict(o, order=o["id"], kind="SUBMIT")))
    return events


def place(a, r, frame, track):
    now, report = frame["now"], frame["report"]
    code = r["code"]
    caps = POLICY[BEAR] if frame["fallback"] else frame["policy"]
    key = report["id"]+":"+code
    occupied = set(a["orders"]) | set(a["positions"])
    if code in occupied or key in a["tried"]:
        return "ALREADY_USED"
    if r["sector"] in {p["sector"] for p in list(a["orders"].values())+list(a["positions"].values())}:
        return "SECTOR_BUSY"
    if len(occupied) >= caps[4] or a["buys"] >= 10:
        return "NO_SEAT"
    cfg = frame["parameters"][r["board"]][frame["regime"]]
    px = number(r["ask"])
    b = balances(a)
    locked = number(b["locked"])
    risk_cap = CAPITAL*caps[7]/10000/(number(cfg["sl"])+D(".01"))
    limit = min(CAPITAL*caps[6]/100, risk_cap)
    delay = ceil((now-moment(report["cutoff"])).total_seconds())
    if delay > 480:
        limit /= 2
    budget = money(min(limit, number(b["free"]), CAPITAL*caps[5]/100-number(b["gross"])-locked,
                       CAPITAL*D(".90")-number(a["turnover"])-locked), ROUND_DOWN)
    qty = units(r["board"], min(int(budget/px), r["depth"]//2))
    while qty > 0 and reserve(qty, px) > budget:
        qty = units(r["board"], qty-1)
    if qty <= 0:
        return "BUDGET"
    o = dict(side="BUY", id=fingerprint([frame["experiment"], track, key])[:24],
             entry_version=r.get("entry_version"),entry_cap=r.get("entry_cap"),
             entry_frame=frame.get("key"), report=report["id"], reason=track, code=code, board=r["board"], etf=r["etf"],
             sector=r["sector"], limit=str(px), left=qty, reserve=str(reserve(qty, px)),
             sent=now.isoformat(), expires=min(now+timedelta(seconds=10), frame["deadline"]).isoformat(),
             next_day=frame["next_day"], params=cfg, version=frame["version"], regime=frame["regime"],
             rank=r[track+"_rank"], score=r[track], book=r["book"])
    a["released"] = [x for x in a.get("released",[]) if x[0]==report["id"]]
    o.update(delay=delay, replacement=a["released"].pop(0)[1] if a["released"] else None,
             eligible_rank=r.get(track+"_eligible"), right_status=r["right_status"], right=r["right"])
    a["orders"][code] = o
    a["buys"] += 1
    a["tried"].append(key)
    return journal(a, dict(o, order=o["id"], kind="SUBMIT"))


def probe(candidate):
    """Keep only the assumptions needed for a read-only, single-seat comparison."""
    return {k:candidate[k] for k in ("code","board","limit","left","sent","expires","sector","right_status","right")}


def decide(accounts, rows, frame):
    events = {track: settle(a, frame) for track, a in accounts.items()}
    if not frame.get("report"):
        return events
    for code, r in rows.items():
        if r.get("base_ok") and code in frame["selected"]:
            reason = precheck(r, frame)
            if reason:
                r["reason"] = reason
        elif r.get("base_ok") and not r["reason"]:
            r["reason"] = "WAIT_DEPTH"
    frame["reference"], frame["probes"] = {}, {}
    for track, a in accounts.items():
        sent = permitted = 0
        ranked = order([r for r in rows.values() if r.get("E") is not None], track)
        a["top"] = None
        can_probe = (not frame["risk"] and frame["next_day"] and
                     frame["now"]+timedelta(seconds=5) < frame["deadline"])
        probes = frame["probes"][track] = {}
        if can_probe:
            singles = sorted((r for r in ranked if r.get("ask") and r["reason"] in (None,"WAIT_SECOND")),
                key=lambda r:(-number(r["E" if track=="PURE" else "F"]),-number(r["E"]),-number(r["weight"]),r["code"]))
            for single in singles:
                candidate = place(account(),single,frame,track)
                if isinstance(candidate,dict):
                    probes["single"] = probe(candidate)
                    break
        for idx, r in enumerate(ranked, 1):
            r[track+"_rank"] = idx
            why = r["reason"] or frame["risk"]
            if not why and not frame["next_day"]:
                why = "WAIT_CALENDAR"
            if not why and frame["now"]+timedelta(seconds=5) >= frame["deadline"]:
                why = "WINDOW_END"
            if not why:
                candidate = place(account(),r,frame,track)
                if isinstance(candidate,dict):
                    permitted += 1
                    r[track+"_eligible"] = permitted
                    if track not in frame["reference"]:
                        frame["reference"][track] = r["code"]
                        probes["confirmed"] = probe(candidate)
                else:
                    why = candidate
            if not why and not frame["enabled"]:
                why = "OBSERVE"
            if r["code"] in a["orders"] or r["code"] in a["positions"]:
                why = "ALREADY_USED"
            if not why and sent >= 2:
                why = "FRAME_LIMIT"
            if not why:
                result = place(a, r, frame, track)
                if isinstance(result, dict):
                    if not sent:
                        a["top"] = r["code"]
                    events[track].append(result)
                    sent += 1
                    why = "SUBMIT"
                else:
                    why = result
            r[track+"_reason"] = why
    return events
