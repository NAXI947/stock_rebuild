"""Read-only reconstruction from the first fill, even for short report windows."""
from collections import defaultdict
from datetime import timedelta
from decimal import Decimal as D

from modules.strategy_hermes.ledger import fingerprint
from modules.strategy_hermes.simulator import CHINA, moment
from .dual_account import money, CAPITAL
from .dual_rank import number
from .sampling import _json


def ratio(a, b):
    return str(a / b) if a is not None and b > 0 else None


def returns(end, base):
    if end is None or base is None or base <= 0:
        return dict(pnl=None, rate=None)
    delta = money(end - base)
    return dict(pnl=str(delta), rate=ratio(delta, base))


def timeline(days, daily, setup, first, last, today):
    def valid(day, close):
        row = daily.get(day) or {}
        if row.get("stale") or (close and not row.get("closed")):
            return None
        return D(row["nav"]) if row.get("nav") is not None else None

    opened = setup.get("start")
    initial = opened and opened == min(daily, default=None)
    series, previous, start, base, end = [], None, None, None, None
    current = returns(None, None)
    for day in days:
        opening = CAPITAL if initial and day == opened else valid(previous, True)
        value = valid(day, day < today)
        change = returns(value, opening)
        if day == today:
            current = change
        if first <= day <= last:
            if start is None and opened and day >= opened:
                start, base = day, opening
            end = value
            series.append(dict(day=day, **change, nav=str(value) if value is not None else None,
                               opening=str(opening) if opening is not None else None,
                               cumulative=returns(value, base)["pnl"] if change["pnl"] is not None else None,
                               stale=(daily.get(day) or {}).get("stale", [])))
        previous = day
    return series, dict(today=current, period=dict(returns(end, base), start=start))


def journals(conn, ns, exp, track):
    rows = conn.execute("""SELECT occurred_at,e.frame_key,seq,body,decision_at,
        CASE WHEN body->>'kind'='SUBMIT' THEN ranks->(body->>'code')->'sources' END
        FROM stk_dual_events e JOIN stk_dual_frames f USING(ns,experiment,frame_key)
        WHERE ns=%s AND experiment=%s AND track=%s ORDER BY occurred_at,decision_at,e.frame_key,seq""",
                        (ns, exp, track))
    events, orders, ties = [], {}, defaultdict(list)
    for at, key, seq, body, decision, sources in rows:
        e = _json(body)
        e.update(id=fingerprint([ns, exp, track, key, seq]), frame=key, seq=seq,
                 at=at.astimezone(CHINA).isoformat(), day=at.astimezone(CHINA).date().isoformat())
        events.append(e)
        if e["kind"] == "SUBMIT":
            e["sources"] = _json(sources) or []
            orders[e["side"], e["order"]] = e
        if e["kind"] in ("PARTIAL", "FILL"):
            tie = (at, decision, e["code"])
            ties[tie].append(e)
    # A sell referencing the opening order cannot precede that buy. Other
    # same-time, cross-frame cost changes require review rather than key order.
    for group in ties.values():
        if len({e["frame"] for e in group}) < 2:
            continue
        buys = {e["order"] for e in group if e["side"] == "BUY"}
        if len(group) == 2 and len(buys) == 1 and any(
                e["side"] == "SELL" and e.get("entry_order") in buys for e in group):
            if group[0]["side"] == "SELL":
                left, right = (events.index(e) for e in group)
                events[left], events[right] = events[right], events[left]
        else:
            for e in group:
                e["sequence_gap"] = True
    for e in events:
        order = orders.get((e["side"], e["order"]), {})
        entry = e["order"] if e["side"] == "BUY" else e.get("entry_order") or order.get("entry_order")
        source = orders.get(("BUY", entry), {})
        e.update(entry_order=entry, entry_frame=source.get("frame") or e.get("entry_frame"),
                 etf=source.get("etf") or e.get("etf") or order.get("etf"),
                 sources=source.get("sources", []), board=source.get("board") or order.get("board"),
                 sector=source.get("sector") or order.get("sector"))
    return events


def endpoint(conn, ns, item, at):
    code = item.get("etf")
    if not code or not at:
        return dict(gap="缺主母基或估值时间")
    stamp = moment(at)
    frozen = item.get("etf_quote_at")
    if frozen and number(item.get("etf_price")) > 0:
        try:
            lag = (stamp - moment(frozen)).total_seconds()
        except (TypeError, ValueError):
            lag = -1
        if 0 <= lag <= 10 and stamp.date() == moment(frozen).date():
            return dict(price=item["etf_price"], source=item.get("etf_quote_source") or "frame",
                        at=frozen, lag=lag)
    lower = max(stamp - timedelta(seconds=10), stamp.replace(hour=0, minute=0, second=0, microsecond=0))
    row = conn.execute("""SELECT * FROM (
        (SELECT observed_at,price_cny::text,'supplier' FROM supplier_etf_quote_observations
         WHERE provider='tickflow' AND code=%s AND observed_at BETWEEN %s AND %s AND price_cny>0 ORDER BY observed_at DESC,batch_id LIMIT 1)
        UNION ALL
        (SELECT source_at,payload->>'price_cny','shared' FROM stk_pen_observations
         WHERE ns=%s AND trade_date=%s AND symbol=%s AND dataset='QUOTE' AND quality='VALID'
         AND source_at BETWEEN %s AND %s AND available_at<=%s AND (payload->>'price_cny')::numeric>0
         ORDER BY source_at DESC,id DESC LIMIT 1)
        ) q ORDER BY 1 DESC,3 LIMIT 1""",
                       (code, lower, stamp, ns, stamp.date(), code, lower, stamp, stamp)).fetchone()
    if conn.execute("SELECT to_regclass('v22_quotes')").fetchone()[0]:
        v22 = conn.execute("""SELECT observed_at,quote::jsonb->>'price_cny','v22' FROM v22_quotes
            WHERE ns=%s AND etf=%s AND observed_at BETWEEN %s AND %s
            AND (quote::jsonb->>'price_cny')::numeric>0 ORDER BY observed_at DESC,event_id LIMIT 1""",
                           (ns, code, lower, stamp)).fetchone()
        if v22 and (not row or v22[0] > row[0]):
            row = v22
    if row:
        return dict(price=row[1], source=row[2], at=row[0].astimezone(CHINA).isoformat(),
                    lag=(stamp - row[0]).total_seconds())
    daily = conn.execute("SELECT close FROM supplier_daily_bars WHERE code=%s AND trade_date=%s",
                         (code, stamp.date())).fetchone()
    return dict(gap=item.get("etf_missing") or "10 秒内无有效报价",
                daily=str(daily[0]) if daily and daily[0] else None)


def benchmark(cycle):
    """Carry proportional cost and ETF units, including partial exits."""
    legs = cycle["endpoints"]
    daily = any(x.get("gap") for x in legs)
    basis = units = gain = D(0)
    for leg in legs:
        px = number(leg.get("daily" if daily else "price"))
        if px <= 0:
            return dict(label="基准待核", rate=None, excess_pp=None)
        amount = D(leg["amount"])
        if leg["side"] == "BUY":
            basis += amount
            units += amount / px
        elif basis > 0:
            portion = units * amount / basis
            gain += portion * px - amount
            units -= portion
            basis -= amount
    rate = gain / D(cycle["bought"])
    if daily:
        return dict(label="日线参考", daily_rate=str(rate), rate=None, excess_pp=None)
    return dict(label="成交同期" if all(x["source"] in ("frame", "etf-live") for x in legs) else "盘中配对",
                rate=str(rate), excess_pp=str(100 * (D(cycle["rate"]) - rate)))


def reconstruct(scope, events, positions, mark, daily_price=None):
    active, cycles, gaps = {}, [], []
    for e in events:
        code = e["code"]
        entry = e.get("entry_order")
        e["cycle_id"] = fingerprint([*scope, code, entry]) if entry else None
        if e["kind"] not in ("PARTIAL", "FILL"):
            continue
        buy = e["side"] == "BUY"
        if buy and code not in active:
            cycle = dict(id=e["cycle_id"], code=code, etf=e.get("etf"), board=e.get("board"),
                         entry_order=entry, entry_frame=e.get("entry_frame"), sources=e.get("sources", []),
                         report=e.get("report"), opened=e["at"], closed=None, qty=0, invested=D(0),
                         bought=D(0), realized=D(0), fees=D(0), endpoints=[], gaps=[])
            active[code] = cycle
            cycles.append(cycle)
        c = active.get(code)
        n = e["quantity"]
        if not c or (not buy and n > c["qty"]):
            gaps.append(code + " 缺期初持仓")
            if c:
                c["gaps"].append("数量异常")
            continue
        e["cycle_id"] = c["id"]
        if e.get("sequence_gap"):
            c["gaps"].append("跨帧顺序待核")
        if c["etf"] != e.get("etf"):
            c["gaps"].append("母基归属待核")
        fee, value = D(e["fee"]), D(e["price"]) * n
        c["fees"] += fee
        if buy:
            amount = value + fee
            c["bought"] += amount
            c["invested"] += amount
            c["qty"] += n
        else:
            amount = money(c["invested"] * n / c["qty"])
            pnl = value - fee - amount
            booked = D(e["pnl"]) if e.get("pnl") is not None else pnl
            if booked != pnl:
                c["gaps"].append("分摊差异")
            c["realized"] += booked
            c["invested"] -= amount
            c["qty"] -= n
            if not c["qty"]:
                c["closed"] = e["at"]
                del active[code]
        leg = mark(e, e["at"])
        e["benchmark_endpoint"] = leg
        c["endpoints"].append(dict(leg, side=e["side"], amount=str(amount), time=e["at"]))
    for c in cycles:
        floating = D(0)
        if c["qty"]:
            p = positions.get(c["code"])
            if not p or p["qty"] != c["qty"] or D(p["invested"]) != c["invested"]:
                c["gaps"].append("持仓与流水待核")
            elif p.get("stale"):
                c["gaps"].append("估值过期")
            else:
                floating = D(p["floating"])
                c["endpoints"].append(dict(mark(p, p.get("last_at")), side="MARK",
                                           amount=str(c["invested"]), time=p.get("last_at")))
        pnl = money(c["realized"] + floating) if not c["gaps"] else None
        c.update(pnl=str(pnl) if pnl is not None else None, rate=ratio(pnl, c["bought"]))
        if daily_price and c["rate"] is not None and any(leg.get("gap") for leg in c["endpoints"]):
            for leg in c["endpoints"]:
                if not leg.get("daily") and leg.get("time") and c.get("etf"):
                    leg["daily"] = daily_price(c["etf"], moment(leg["time"]).date())
        c["benchmark"] = benchmark(c) if c["rate"] is not None else dict(label="基准待核", rate=None)
        for k in ("invested", "bought", "realized", "fees"):
            c[k] = str(c[k])
        gaps.extend(c["code"] + " " + reason for reason in c["gaps"] if reason != "估值过期")
    linked = {cy["id"] for cy in cycles}
    for e in events:
        if e["cycle_id"] not in linked:
            e["cycle_id"] = None
    return cycles, gaps


def stats(cycles):
    results = [D(c["pnl"]) for c in cycles if c["pnl"] is not None]
    plus, minus = [x for x in results if x > 0], [x for x in results if x < 0]
    paired = [D(c["benchmark"]["excess_pp"]) for c in cycles if c["benchmark"].get("excess_pp") is not None]
    return dict(total=len(results), wins=len(plus), win_rate=ratio(D(len(plus)), len(results)),
                payoff=ratio(sum(plus) / len(plus), -sum(minus) / len(minus)) if plus and minus else None,
                paired=len(paired), outperform=sum(x > 0 for x in paired), excluded=len(cycles) - len(paired))
