"""Read-only comparisons on frozen frames. No new sampling, positions or orders."""
from collections import defaultdict
from decimal import Decimal as D

from modules.strategy_hermes.simulator import moment
from .dual_account import level, units, valid_price
from .dual_rank import TRACKS, fresh, number
from .sampling import _json


def visible_books(frame):
    """Save the actual top level even when the stock is no longer on the short list."""
    ticks = {}
    for code, book in frame["books"].items():
        if not fresh(book, frame["now"]):
            continue
        price, depth = level(book,"ask")
        rule = frame["rules"].get(code,{})
        if book["payload"].get("unit")!="SHARES" or not rule:
            continue
        if price and not valid_price(rule,price):
            continue
        ticks[code] = dict(source=book["source"], ask=str(price), depth=depth, batch=book["batch"],
                           blocked=code in frame["blocked"] or price>=number(rule.get("limit_up")))
    return ticks


def simulate(order, frames):
    """Compare only observable fills after the decision, using the same 50% participation cap."""
    if not order:
        return None
    left = order["left"]
    last, deadline = moment(order["sent"]),moment(order["expires"])
    total, observed = D(0),False
    for at, risk, books in frames:
        if at<=last or at>deadline:
            continue
        if risk=="RED":
            observed = True
            break
        tick = books.get(order["code"])
        if not tick:
            continue
        source = moment(tick["source"])
        if not last<source<deadline or source>at:
            continue
        last,observed = source,True
        if tick["blocked"]:
            break
        px=number(tick["ask"])
        if not 0<px<=number(order["limit"]):
            continue
        n=min(left, tick["depth"]//2)
        n=units(order["board"],n) if n<left else n
        total+=px*n
        left-=n
        if not left:
            break
    return dict(code=order["code"],sector=order["sector"],sent=order["sent"],
                value=str(total) if observed else None,qty=order["left"]-left if observed else None)


def paired_replay(conn, args):
    """Take only the earliest valid attempt per policy and track in a report."""
    reports=defaultdict(list)
    for fk,at,summary in conn.execute("""SELECT report_fk,decision_at,
          jsonb_build_object('probes',summary->'probes','ticks',summary->'ticks',
              'risk',summary->'risk','calls',summary->'data'->'calls','mode',summary->'mode',
              'slot',summary->'report'->'slot','regime',regime)
          FROM stk_dual_frames WHERE ns=%s AND experiment=%s AND day BETWEEN %s AND %s
              AND report_fk IS NOT NULL ORDER BY decision_at DESC""",args):
        reports[fk].append((at,_json(summary)))
    rows=[]
    for fk, frames in reports.items():
        frames.reverse()
        evidence=[(at,s["risk"],s["ticks"] or {}) for at,s in frames]
        requests=sum(sum((s["calls"] or {}).values()) for _,s in frames)
        first=frames[0][1]
        for track in TRACKS:
            choices={}
            for _,s in frames:
                for kind,order in (s["probes"] or {}).get(track,{}).items():
                    choices.setdefault(kind,order)
            row=dict(report=fk,slot=first["slot"],regime=first["regime"],mode=first["mode"],
                     track=track,calls=requests,day=moment(frames[0][0].isoformat()).date().isoformat())
            for kind in ("single","confirmed"):
                row[kind]=simulate(choices.get(kind),evidence)
            rows.append(row)
    return rows
