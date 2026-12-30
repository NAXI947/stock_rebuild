"""Frozen report data. Keep research samples out of both account books."""
from collections import defaultdict
from decimal import Decimal as D

from modules.strategy_hermes.simulator import CHINA, moment
from modules.strategy_hermes.v22_views import read_etf_names
from . import TRACKS
from .board_ledger import ratio
from .sampling import _json


def stamp(at):
    return at.astimezone(CHINA).isoformat() if at else None


def load_runs(c, ns, f):
    rows = c.execute("""SELECT r.id,r.report_fk,r.report_id,r.etf,r.mode,r.strategy_version,r.account_revision,
        r.trade_date::text,r.slot,r.mapping_version,r.status,coalesce(p.ranked_at,p.cutoff,p.planned_at),
        s.sector_id, CASE WHEN r.trade_date=%s THEN m.body->'sectors'->s.sector_id->>'sector_name' END
        FROM stk_pen_runs r JOIN stk_pen_reports p ON p.ns=r.ns AND p.id=r.report_fk
        LEFT JOIN stk_pen_signals s ON s.ns=r.ns AND s.run_id=r.id AND s.is_primary
        LEFT JOIN maintained_mappings m ON m.ns=r.ns AND m.version=r.mapping_version
        WHERE r.ns=%s AND r.is_primary AND (r.trade_date BETWEEN %s AND %s OR r.trade_date=%s)
        AND (r.mode=%s OR %s='ALL') AND (r.strategy_version=%s OR %s='ALL')
        AND (r.account_revision=%s OR %s='ALL') ORDER BY r.trade_date,r.slot,r.id""",
                     (f["focus_date"], ns, f["start"], f["end"], f["focus_date"], f["mode"], f["mode"],
                      f["strategy_version"], f["strategy_version"], f["account_revision"], f["account_revision"]))
    keys = "run fk report etf mode strategy_version account_revision day slot mapping status at sector sector_name".split()
    return {r[0]: dict(zip(keys, r), at=stamp(r[11])) for r in rows}


def names(c, ns, rows, now):
    codes = {r["code"] for r in rows if r.get("code")}
    if not codes:
        return
    histories = defaultdict(list)
    for code, at, name in c.execute("""SELECT entity_key,observed_at,body->>'name' FROM supplier_reference_rows
        WHERE dataset='stock_basic' AND entity_key=ANY(%s) AND observed_at<=%s AND body->>'name' IS NOT NULL
        ORDER BY observed_at DESC,business_date DESC,batch_id DESC""", (sorted(codes), now)):
        histories[code].append((at, name))
    for code, at, name in c.execute("""SELECT symbol,available_at,payload->>'name' FROM stk_pen_observations
        WHERE ns=%s AND dataset='INSTRUMENT' AND symbol=ANY(%s) AND available_at<=%s AND quality='VALID'
        AND payload->>'name' IS NOT NULL ORDER BY available_at DESC,id DESC""", (ns, sorted(codes), now)):
        histories[code].append((at, name))
    versions = [r[0] for r in c.execute("""SELECT available_at FROM maintained_mappings
        WHERE ns=%s AND available_at<=%s ORDER BY available_at DESC""", (ns, now))]
    cache = {}
    for row in rows:
        at = row.get("opened") or row.get("at")
        cutoff = moment(at) if at else now
        version = next((v for v in versions if v <= cutoff), None)
        if version and version not in cache:
            cache[version] = read_etf_names(c, ns, version)
        etfs = cache.get(version, {})
        row["name"] = next((name for t, name in histories[row["code"]] if t <= cutoff), None) or etfs.get(row["code"])
        row["etf_name"] = etfs.get(row.get("etf"))


def samples(c, ns, runs, now):
    result = defaultdict(dict)
    if not runs:
        return result
    rows = c.execute("""SELECT p.run_id,p.track,p.symbol,e.status,coalesce(e.reason,p.empty_reason),
        e.roundtrip_bps,e.slippage_bps,e.ask1,e.bid1,o.net_close,o.status,o.target_day::text,x.blocked_reason,
        e.book_source_at,e.entry_price,o.close,e.depth_ref FROM stk_pen_picks p
        LEFT JOIN stk_pen_entries e ON e.ns=p.ns AND e.id=p.entry_id AND e.decision_at<=%s
        LEFT JOIN LATERAL (SELECT net_close,status,target_day,close FROM stk_pen_outcomes
            WHERE ns=p.ns AND entry_id=e.id AND available_at<=%s ORDER BY revision DESC,id DESC LIMIT 1) o ON true
        LEFT JOIN LATERAL (SELECT blocked_reason FROM stk_pen_sim_exits
            WHERE ns=p.ns AND entry_id=e.id AND available_at<=%s ORDER BY revision DESC,id DESC LIMIT 1) x ON true
        WHERE p.ns=%s AND p.run_id=ANY(%s) ORDER BY p.run_id,p.track""", (now, now, now, ns, list(runs)))
    for rid, t, code, status, reason, bps, slip, ask, bid, net, stage, day, blocked, book, entry, close, depth in rows:
        mature = status == "FILLABLE" and stage == "CONFIRMED" and net is not None
        result[rid][t] = dict(track=t, code=code, status=status, reason=reason, stage=stage, target_day=day,
                              fee_bps=str(bps.normalize()) if bps is not None else None, book_at=stamp(book), depth_ref=depth,
                              slippage=str(slip) if slip is not None else None, ask=str(ask) if ask else None, bid=str(bid) if bid else None,
                              rate=str(net) if mature else None, blocked=blocked,
                              price_rate=str(close / entry - 1) if mature and entry and close else None)
    return result


def validation(runs, picks, f):
    groups = defaultdict(list)
    for rid, r in runs.items():
        if f["start"] <= r["day"] <= f["end"]:
            groups[r["mode"], r["strategy_version"], r["account_revision"]].append(picks[rid])
    answer = []
    for key, items in sorted(groups.items()):
        common = sum(all(row.get(t, {}).get("rate") is not None for t in TRACKS) for row in items)
        tracks = []
        for t in TRACKS:
            subset = [row.get(t, {}) for row in items]
            valid = [D(x["rate"]) for x in subset if x.get("rate") is not None]
            n = len(valid)
            if f["track"] != "ALL" and t != f["track"]:
                continue
            tracks.append(dict(track=t, fillable=sum(x.get("status") == "FILLABLE" for x in subset),
                               mature=n, missing=len(items) - n, common=common, win_rate=ratio(D(sum(v > 0 for v in valid)), n),
                               mean=ratio(sum(valid, D(0)), n), fees=sorted({x["fee_bps"] for x in subset if x.get("fee_bps")})))
        answer.append(dict(mode=key[0], strategy_version=key[1], account_revision=key[2], tracks=tracks))
    return answer


def candidates(c, ns, runs, picks, f):
    ids = [k for k, r in runs.items() if f["start"] <= r["day"] <= f["end"]]
    fields = "run code board weight_rank weight adv5 pure_rank fused_rank W R Q E L F eligible reason filters".split()
    rows = c.execute("""SELECT run_id,stock_code,board_type,weight_rank,weight,adv5,pure_rank,fused_rank,
        w_score,r_adj,q_score,e_score,l_score,f_score,eligible,primary_filter_reason,filter_reasons
        FROM stk_pen_candidates WHERE ns=%s AND run_id=ANY(%s) AND weight_rank<=15
        ORDER BY run_id,weight_rank,stock_code""", (ns, ids))
    gates = defaultdict(list)
    for rid, reason in c.execute("""SELECT DISTINCT run_id,raw_code FROM stk_pen_gates
        WHERE ns=%s AND run_id=ANY(%s) ORDER BY run_id,raw_code""", (ns, ids)):
        gates[rid].append(reason)
    answer = []
    for row in rows:
        rid, code = row[:2]
        hit = [p for p in picks[rid].values() if p["code"] == code and f["track"] in ("ALL", p["track"])]
        if f["track"] != "ALL" and not hit:
            continue
        item = dict(runs[rid], **dict(zip(fields, [str(v) if isinstance(v, D) else v for v in row])))
        if hit:
            item.update(hit[0], tracks=[x["track"] for x in hit])
        item["gates"] = gates[rid]
        item["fee_bps"] = hit[0].get("fee_bps") if hit else None
        answer.append(item)
    return answer


def order_groups(events):
    groups = {}
    for e in events:
        k = (e["order"], e["side"])
        o = groups.setdefault(k, dict(order=k[0], side=k[1], code=e["code"], day=e["day"], report=e.get("report"),
                                      etf=e.get("etf"), submitted=None, filled=0, cancelled=0, events=[]))
        if e["kind"] == "SUBMIT":
            o["submitted"] = e["left"]
        elif e["kind"] in ("FILL", "PARTIAL"):
            o["filled"] += e["quantity"]
        elif e["kind"] == "CANCEL":
            o["cancelled"] += e["quantity"]
        o["events"].append(e)
    return list(groups.values())


def classify(hits):
    tracks = set()
    for h in hits:
        selected = h.get("reference", [])
        tracks.update(selected)
        if len(selected) == 2:
            return "双榜共识"
    if len(tracks) == 2:
        return "日内两榜入选"
    return next(iter(tracks)) + " 首选" if tracks else "其他候选"


def opportunities(c, ns, f, runs, picks, orders, cycles):
    focus, track = f["focus_date"], f["account_id"]
    by_pair = {(r["fk"], r["etf"]): r for r in runs.values()}
    hits, counts, covered = defaultdict(list), defaultdict(set), set()
    books = {}
    if f["mode"] == "FORWARD":
        for code, batch, payload in c.execute("""SELECT symbol,batch_id,payload FROM stk_pen_observations
            WHERE ns=%s AND dataset='DEPTH' AND trade_date=%s ORDER BY id""", (ns, focus)):
            q = _json(payload)
            books[code, batch] = {k: q.get(k, [])[:5] for k in ("bid_prices", "ask_prices", "bid_quantities", "ask_quantities")}
        rows = c.execute("""SELECT day::text,frame_key,decision_at,report_fk,summary->'reference',
            summary->>'mode',summary->>'risk',CASE WHEN day=%s THEN ranks END
            FROM stk_dual_frames WHERE ns=%s AND experiment=%s AND report_fk IS NOT NULL
            AND (day BETWEEN %s AND %s OR day=%s) ORDER BY decision_at,frame_key""",
                         (focus, ns, f["experiment"], f["start"], f["end"], focus))
        reports = {r["fk"]: r for r in runs.values()}
        for day, key, at, fk, refs, mode, risk, ranks in rows:
            if fk not in reports:
                continue
            refs = _json(refs) or {}
            covered.add(day)
            for code in set(refs.values()) - {None, ""}:
                if f["consensus_only"] == "0" or refs.get("PURE") == refs.get("FUSED") == code:
                    counts[day].add((reports[fk]["strategy_version"], code))
            for code, r in (_json(ranks) or {}).items():
                run = by_pair.get((fk, r["etf"]))
                if not run:
                    continue
                if f["track"] != "ALL" and picks[run["run"]].get(f["track"], {}).get("code") != code:
                    continue
                ref = [t for t in ("PURE", "FUSED") if refs.get(t) == code]
                reason = r.get(track + "_reason") or r.get("reason") or risk or ("OBSERVE" if mode == "observe" else None)
                sample = picks[run["run"]].get(track, {})
                hits[code].append(dict(run, at=stamp(at), frame=key, code=code, reference=ref,
                                       eligible=r.get(track + "_eligible"), reason=reason, mode=mode, rank=r.get(track + "_rank"),
                                       score=r.get(track), sources=r.get("sources", []), book=books.get((code, r.get("book") or r.get("evidence", {}).get("depth", {}).get("batch"))),
                                       sample=sample if sample.get("code") == code else {}, **{k: r.get(k) for k in
                                                                                               ("board", "E", "F", "right", "W", "R", "Q", "q_at", "b_at", "ask", "depth", "book_at")}))
    dynamic = {h["run"] for group in hits.values() for h in group}
    for rid, run in runs.items():
        if run["day"] != focus or rid in dynamic:
            continue
        for t, s in picks[rid].items():
            if not s["code"] or (f["track"] != "ALL" and f["track"] != t):
                continue
            hits[s["code"]].append(dict(run, code=s["code"], sample=s, track=t, reason=s["reason"], reference=[]))
    buys = defaultdict(list)
    for o in orders:
        if o["side"] == "BUY" and o["day"] == focus and (
                (f["account_revision"] == f["strategy_version"] == "ALL") or
                any(r["report"] == o["report"] for r in runs.values())):
            buys[o["code"]].append(o)
    items = []
    board_map = {}
    if hits:
        board_map = dict(c.execute("""SELECT DISTINCT ON (stock_code) stock_code,board_type
            FROM stk_pen_candidates WHERE ns=%s AND run_id=ANY(%s) ORDER BY stock_code,run_id DESC""",
                                   (ns, [k for k, v in runs.items() if v["day"] == focus])).fetchall())
    for code in sorted(set(hits) | set(buys)):
        group = hits[code]
        os = buys[code]
        primary_order = next((o for o in os if o["filled"]), None) or (os[0] if os else None)
        best = next((h for h in group if primary_order and h.get("frame") == primary_order["events"][0]["frame"]), None) or next(
            (h for h in group if h["reference"]), None) or (group[-1] if group else {})
        evaluation = classify(group) if any(h.get("frame") for h in group) else " / ".join(sorted({h.get("track", "") for h in group}))
        if f["consensus_only"] == "1" and evaluation != "双榜共识":
            continue
        parent = primary_order["etf"] if primary_order else best.get("etf")
        sources = sorted({s for h in group for s in [h.get("etf"), *h.get("sources", [])] if s and s != parent})
        linked = [cy for cy in cycles if any(cy["entry_order"] == o["order"] for o in os)]
        sample = best.get("sample") or {}
        bench = dict(label="基准待核", rate=None)
        rate = sample.get("rate")
        if linked:
            bench, rate = linked[0]["benchmark"], linked[0]["rate"]
        elif rate and best.get("run"):
            etf = picks[best["run"]].get("ETF", {})
            if etf.get("price_rate") and etf["target_day"] == sample.get("target_day") and etf["book_at"] and sample.get("book_at") and (
                    0 <= (moment(sample["book_at"]) - moment(etf["book_at"])).total_seconds() <= 5):
                bench = dict(label="盘中配对", rate=etf["price_rate"], excess_pp=str(100 * (D(rate) - D(etf["price_rate"]))))
        items.append(dict(code=code, etf=parent, at=best.get("at"), board=best.get("board") or board_map.get(code),
                          sector_name=best.get("sector_name"), evaluation=evaluation, reason=best.get("reason"), eligible=best.get("eligible"),
                          selected=any(h["reference"] for h in group), orders=os, hits=group, sources=sources, benchmark=bench, rate=rate,
                          sample=sample, cycles=linked, filled=sum(o["filled"] for o in os), research=not best.get("frame") and not os))
    items.sort(key=lambda i: (not i["filled"], not i["selected"], not i["orders"], i.get("etf") or "", i["code"]))
    return items, counts, covered
