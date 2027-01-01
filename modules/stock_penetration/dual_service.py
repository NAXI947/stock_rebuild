"""Persistent single-worker shadow portfolios. A frame and both account revisions commit together."""
from datetime import datetime, timedelta, time
import os
import re

import psycopg

from modules.strategy_hermes.ledger import encode, fingerprint
from modules.strategy_hermes.simulator import CHINA, moment
from modules.strategy_hermes.stage2 import market_regime
from modules.strategy_hermes.stage2.market_snapshots import read_snapshot
from .dual_account import account, balances, decide
from .dual_rank import fresh, number, VERSION, TRACKS, POLICY, BEAR, pool, rank, shortlist, window, entry_policy, OBSERVERS, ENTRY_VERSION, MAIN_CAP
from .exit_thresholds import template
from .dual_review import visible_books
from .sampling import _emit_outbox, _json
from .universe import load_status_as_of


def config():
    mode = os.environ.get("STK_DUAL_MODE", "off").strip().lower()
    label = os.environ.get("STK_DUAL_EXPERIMENT", "baseline")
    if mode not in ("off", "observe", "paper", "drain") or not re.fullmatch(r"[\w.-]{1,40}", label):
        return "off", VERSION+":invalid"
    return mode, VERSION+":"+label


def latest(conn, ns, day):
    row = conn.execute("""SELECT id,report_id,slot,planned_at,cutoff,first_seen_at,job_updated_at,ranked_at,reported_at,status
        FROM stk_pen_reports WHERE ns=%s AND trade_date=%s AND mode='FORWARD' AND strategy_version='v1.4'
        ORDER BY planned_at DESC NULLS LAST, id DESC LIMIT 1""",(ns,day)).fetchone()
    if not row or row[-1]!="LOCKED" or not all(row[3:8]):
        return None
    return dict(fk=row[0],id=row[1],slot=row[2],**dict(zip(("planned","cutoff","seen","updated","ranked","published"),
                [t.astimezone(CHINA).isoformat() if t else None for t in row[3:9]])))


def candidates(conn, ns, fk):
    rows = conn.execute("""SELECT c.stock_code,r.etf,s.sector_id,s.priority,c.weight,c.weight_rank,c.board_type,
                   c.adv5,c.frozen_quote->>'price_cny',r.etf_frozen_quote->>'price_cny',p.status,p.raw_score,c.pure_rank,c.fused_rank,
                   r.etf_frozen_quote ? 'stock_day_high', r.etf_frozen_quote->>'stock_day_high',
                   coalesce(r.etf_frozen_quote->>'prev_close',r.etf_frozen_quote->>'pre_close_cny'),
                   (SELECT g.raw_code FROM stk_pen_gates g WHERE g.ns=r.ns AND g.run_id=r.id
                    AND g.layer='SIM_ACCOUNT' AND g.raw_code IN ('SKIP_NON_BULLISH_DAILY_IN_RANGE',
                    'SKIP_ENTRY_FACTS','SKIP_CHASE_DAY_HIGH','SKIP_CHASE_DAY_GAIN')
                    ORDER BY (g.raw_code LIKE 'SKIP_CHASE%%'),g.raw_code LIMIT 1)
               FROM stk_pen_runs r JOIN stk_pen_candidates c ON c.ns=r.ns AND c.run_id=r.id AND c.eligible
               JOIN stk_pen_signals s ON s.ns=r.ns AND s.run_id=r.id AND s.is_primary
               LEFT JOIN stk_pen_priors p ON p.ns=c.ns AND p.id=c.prior_ref AND p.family='RIGHT'
                    AND p.published_at <= p.cutoff_at AND p.trade_date=r.trade_date AND p.stock_code=c.stock_code
               WHERE r.ns=%s AND r.report_fk=%s AND r.status='RANKED' AND r.is_primary""",(ns,fk)).fetchall()
    return pool(dict(code=c,etf=e,sector=s,priority=pr,weight=str(w),source_rank=i,board=bt,adv5=str(a),
                     p0=p0,b0=b0,original_pure=op,original_fused=of,right_status=status or "MISSING",right=str(right or 50),gate=gate,
                     **(dict(report_high=high, report_prev=prior) if frozen else {}))
                for c,e,s,pr,w,i,bt,a,p0,b0,status,right,op,of,frozen,high,prior,gate in rows if p0 and b0)


def risk_reason(data, now):
    if data and data.get("trade_date")==now.date().isoformat():
        if data.get("state")=="RED":
            return "RED"
        if data.get("evaluated_at") and 0 <= (now-moment(data["evaluated_at"])).total_seconds() <= 180:
            if data.get("state") in ("NORMAL","DATA_STALE_SILENT"):
                return None
    return "RISK_STALE"


def load_holdings(conn, ns, exp):
    accounts, revisions = {}, {}
    for t, rev, body in conn.execute("""SELECT track,revision,body FROM stk_dual_accounts
        WHERE ns=%s AND experiment=%s""",(ns,exp)):
        accounts[t], revisions[t] = _json(body), rev
    return {t:accounts.get(t) or account() for t in TRACKS}, revisions


def observer_accounts(accounts, mode):
    """Keep comparison cash and lots inside the same revision, outside main balances."""
    if mode not in ("paper", "drain"):
        return {}
    return {cap: {t: a.setdefault("observers", {}).setdefault(cap, account())
                  for t, a in accounts.items()} for cap in OBSERVERS}


def observe_caps(observers, frame, stocks, expired, selected):
    result = {}
    for cap, books in observers.items():
        memory = books["PURE"]
        report = frame["report"] if frame["regime"] == BEAR else None
        before = memory.pop("previous", {})
        rows = {}
        if report:
            prev = before["rows"] if before.get("id") == report["id"] else {}
            rows = rank(stocks, frame["quotes"], frame["now"], report, BEAR, frame["fallback"],
                        prev, frame["blocked"], cap=cap)
            if expired:
                for row in rows.values():
                    row.update(reason="WINDOW_END", base_ok=False)
        subframe = dict(frame, report=report, experiment=frame["experiment"]+":watch:"+cap,
                        selected=selected.get(cap, set()))
        events = decide(books, rows, subframe)
        if report and not expired:
            memory["previous"] = dict(id=report["id"], rows={
                code: {k:row[k] for k in ("base_ok","at","q_at","b_at","E","F")}
                for code,row in rows.items() if row.get("base_ok")})
        result[cap] = {t:dict(events=events[t], nav=balances(a)["nav"], realized=a["realized"],
                              positions=len(a["positions"]), orders=len(a["orders"]),
                              ready=sum(x.get(t+"_reason")=="SUBMIT" for x in rows.values()),
                              stale=any(not pos.get("last_at") or
                                (frame["now"]-moment(pos["last_at"])).total_seconds()>60
                                for pos in a["positions"].values()))
                       for t,a in books.items()}
    return result


def parent_symbols(accounts):
    return {item["etf"] for a in accounts.values() for group in ("positions", "orders")
            for item in a[group].values() if item.get("etf")}


def parent_mark(code, q, now, source="frame"):
    mark = dict(etf=code, etf_price=None, etf_quote_at=None, etf_quote_source=source,
                etf_missing="NO_QUOTE" if code else "NO_SOURCE")
    if isinstance(q,dict):
        try:
            mark.update(etf_quote_at=q.get("source"), etf_batch=q.get("batch"), etf_missing="INVALID_QUOTE")
            data = q["payload"]
            price = number(data.get("price_cny"))
            if (fresh(q, now) and price > 0 and data.get("trading_status") not in
                    ("SUSPENDED", "DELISTED", "HALTED")):
                mark.update(etf_price=str(price), etf_missing=None)
        except (KeyError, TypeError, ValueError, AttributeError, ArithmeticError):
            pass
    return mark


def explain_fills(conn, ns, frame, accounts, events, summary):
    """Only after matching. Reuse the shared ETF feed without new supplier slots."""
    import psycopg
    from modules.strategy_hermes.stage2.market_snapshots import LIVE_ETFS
    fills = [(t,e) for t,items in events.items() for e in items if e["kind"] in ("FILL","PARTIAL")]
    now = frame["now"]
    parents = parent_symbols(accounts) | {e["etf"] for _,e in fills if e.get("etf")}
    marks = {s:parent_mark(s,frame["quotes"].get(s),now) for s in parents}
    try:
        if any(not e.get("etf") for _,e in fills) or any(m["etf_missing"] for m in marks.values()):
            with conn.transaction():
                old = conn.execute("SHOW statement_timeout").fetchone()[0]
                conn.execute("SET LOCAL statement_timeout='100ms'")
                for t,e in fills:
                    if not e.get("etf") and e.get("entry_order"):
                        row=conn.execute("""SELECT body->>'etf',frame_key FROM stk_dual_events
                            WHERE ns=%s AND experiment=%s AND track=%s AND body->>'kind'='SUBMIT'
                            AND body->>'side'='BUY' AND body->>'order'=%s LIMIT 1""",
                            (ns,frame["experiment"],t,e["entry_order"])).fetchone()
                        if row and row[0]:
                            e.update(etf=row[0],entry_frame=row[1])
                            marks.setdefault(row[0],parent_mark(row[0],frame["quotes"].get(row[0]),now))
                live = read_snapshot(conn, ns, LIVE_ETFS) or {}
                recv = live.get("received_at") or live.get("observed_at")
                for code,m in marks.items():
                    raw = live.get("quotes",{}).get(code)
                    if m["etf_missing"] and raw:
                        q=dict(source=raw.get("observed_at"),received=recv,available=recv,payload=raw,
                               quality=raw.get("quality","VALID"),batch=live.get("snapshot_id"))
                        marks[code]=parent_mark(code,q,now,"etf-live")
                conn.execute("SELECT set_config('statement_timeout',%s,true)",(old,))
    except (psycopg.Error, ValueError, KeyError, TypeError, AttributeError) as exc:
        summary["parent_error"] = type(exc).__name__
    for _,e in fills:
        e.update(marks.get(e.get("etf")) or parent_mark(e.get("etf"),None,now))
    summary.update(parent_marks=marks, parent_gaps=sum(bool(m["etf_missing"]) for m in marks.values())
                   + sum(not e.get("etf") for _,e in fills))


def daily_trial(book, day, cap, events):
    counter = book.get("trial")
    if not counter or counter["day"] != day:
        counter = book["trial"] = dict(day=day, submitted=0, fills=[], sells=0, pnl="0", fees="0")
    for e in events:
        if e.get("entry_cap") != cap or e.get("entry_version") != ENTRY_VERSION:
            continue
        if e["kind"]=="SUBMIT" and e["side"]=="BUY":
            counter["submitted"] += 1
        if e["kind"] in ("PARTIAL","FILL"):
            counter["fees"] = str(number(counter["fees"])+number(e["fee"]))
            if e["side"]=="BUY":
                if e["order"] not in counter["fills"]:
                    counter["fills"].append(e["order"])
            else:
                counter["sells"] += 1
                counter["pnl"] = str(number(counter["pnl"])+number(e["pnl"]))
    return dict(submitted=counter["submitted"], filled=len(counter["fills"]),
                sells=counter["sells"], pnl=counter["pnl"], fees=counter["fees"])


def checkpoint(conn, ns, frame, accounts, versions, rows, events, summary):
    key, exp, now = frame["key"], frame["experiment"], frame["now"]
    day = now.date().isoformat()
    fk = frame["report"]["fk"] if frame["report"] else None
    explain_fills(conn, ns, frame, accounts, events, summary)
    conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",(ns+":dual:"+exp,))
    if load_holdings(conn,ns,exp)[1] != versions:
        return False
    if not conn.execute("""INSERT INTO stk_dual_frames VALUES (%s,%s,%s,%s,%s,%s,%s,%s::jsonb,%s::jsonb)
        ON CONFLICT DO NOTHING RETURNING frame_key""",(ns,exp,key,fk,day,now,frame["regime"],
        encode(summary),encode(rows))).fetchone():
        return False
    for t, a in accounts.items():
        if frame["mode"] == "observe" and t not in versions:
            continue
        trials = {}
        if frame["mode"] in ("paper","drain"):
            trials[MAIN_CAP] = daily_trial(a, day, MAIN_CAP, events[t])
            for cap, variant in summary.get("variants",{}).items():
                trials[cap] = daily_trial(a["observers"][cap],day,cap,variant[t]["events"])
        conn.execute("""INSERT INTO stk_dual_accounts VALUES (%s,%s,%s,%s,%s::jsonb,%s)
            ON CONFLICT(ns,experiment,track) DO UPDATE SET revision=excluded.revision,
                body=excluded.body,updated_at=excluded.updated_at""",(ns,exp,t,versions.get(t,0)+1,encode(a),now))
        for i, event in enumerate(events[t]):
            conn.execute("INSERT INTO stk_dual_events VALUES (%s,%s,%s,%s,%s,%s,%s::jsonb)",
                         (ns,exp,t,key,i,now,encode(event)))
        daily = dict(balances(a), trials=trials, closed=now.time()>=time(15), mode=frame["mode"],
                     orders=len(a["orders"]),cash=a["cash"],fees=a["fees"],buys=a["buys"],realized=a["realized"],
                     entry_version=ENTRY_VERSION,positions=len(a["positions"]),regime=frame["regime"],fallback=frame["fallback"],
                     stale=[s for s,p in a["positions"].items() if not p.get("last_at")
                            or (now-moment(p["last_at"])).total_seconds()>60 or s in frame["halt"]])
        conn.execute("""INSERT INTO stk_dual_daily VALUES (%s,%s,%s,%s,%s,%s::jsonb)
            ON CONFLICT(ns,experiment,track,day) DO UPDATE SET observed_at=excluded.observed_at,
            body=excluded.body""",(ns,exp,t,day,now,encode(daily)))
    _emit_outbox(conn,ns,"dual:"+fingerprint([exp,key]),key,now,{"experiment":exp,"frame":key})
    return True


def tick(ledger, collector, days, ids, paused, *, clock=None, settings=None, modules=None):
    """Return True while this lane owns legacy acquisition for the current slot."""
    mode, exp = settings or config()
    if mode=="off" or paused():
        return False
    from modules.strategy_hermes.stage2.dual_collect import FrameBatch
    clock = clock or (lambda: datetime.now(CHINA))
    start, ns = clock(), ledger.ns
    day = start.date().isoformat()
    if day not in days or not (time(9,30) <= start.time() <= time(11,30) or time(13) <= start.time() <= time(15,1)):
        return False
    with ledger._connect() as conn:
        report = latest(conn,ns,day)
        deadline = window(report) if report else None
        active = (mode!="drain" and deadline and moment(report["ranked"]) <= start < deadline)
        accounts, versions = load_holdings(conn,ns,exp)
        observers = observer_accounts(accounts, mode)
        all_books = list(accounts.values()) + [a for group in observers.values() for a in group.values()]
        held = {s for a in all_books for s in (*a["orders"],*a["positions"])}
        # The one-second scheduler normally needs only a watermark. Avoid loading
        # an entire sealed ranking on every idle tick between reports.
        last = conn.execute("""SELECT decision_at,report_fk,frame_key,regime,summary->>'fallback' FROM stk_dual_frames
            WHERE ns=%s AND experiment=%s ORDER BY decision_at DESC LIMIT 1""",(ns,exp)).fetchone()
        daily = bool(last and last[0].astimezone(CHINA).date()==start.date())
        closing = start.time() >= time(15)
        if not active and not held and ((daily and not closing) or mode!="paper"):
            return False
        if closing and daily and last[0].astimezone(CHINA).time() >= time(15):
            return False
        if active:
            seq = int((start-moment(report["seen"])).total_seconds()//5)
            key = "report:%d:%d" % (report["fk"],seq)
            if conn.execute("SELECT 1 FROM stk_dual_frames WHERE ns=%s AND experiment=%s AND frame_key=%s",
                            (ns,exp,key)).fetchone():
                return True
        else:
            key = "monitor:"+str(int(start.timestamp())//5)
            if daily and int(last[0].timestamp())//5 == int(start.timestamp())//5:
                return bool(held)
            report, deadline = None, start+timedelta(seconds=5)
        previous = {}
        if active and last and last[1]==report["fk"]:
            previous = _json(conn.execute("""SELECT ranks FROM stk_dual_frames
                WHERE ns=%s AND experiment=%s AND frame_key=%s""",(ns,exp,last[2])).fetchone()[0])
        stocks = candidates(conn,ns,report["fk"]) if active else {}
        if daily:
            regime, fallback = last[3], last[4]=="true"
        else:
            prior = max((d for d in days if d<day),default="")
            state = market_regime.classify(market_regime.stored_series(conn,at=start),prior,"DUAL")
            regime, fallback = state["market_regime"],bool(state["flags"])
        par = None if accounts["PURE"].get("setup") else conn.execute("""SELECT version,parameters FROM stk_pen_exit_parameter_sets
            WHERE ns=%s AND applied_at<=%s ORDER BY applied_at DESC LIMIT 1""",(ns,start)).fetchone()
    frozen = accounts["PURE"].get("setup") or dict(
        version=str(par[0]) if par else "SIM_TEMPLATE_V1",parameters=_json(par[1]) if par else template(),start=day)
    for a in accounts.values():
        a["setup"] = frozen
    etfs = {s["etf"] for s in stocks.values()}
    universe = set(stocks) | etfs | held
    batch = FrameBatch(collector,start,key,deadline,paused,clock=clock)
    if not closing:
        batch.legacy(ids)
    lower = moment(report["ranked"]) if report else start-timedelta(seconds=10)
    starts = {s:lower for s in universe}
    for r in previous.values():
        if "q_at" in r:
            starts[r["code"]] = max(lower,moment(r["q_at"]))
            starts[r["etf"]] = max(starts.get(r["etf"],lower),moment(r["b_at"]))
    batch.priority = held
    quotes = batch.fetch("QUOTE",universe,starts,etfs)
    now = clock()
    with ledger._connect() as conn:
        status = load_status_as_of(conn,ns,day,sorted(universe),now)["per_symbol"] if universe else {}
    halt = {s:"HALTED" for s,t in status.items() if t["known_halted"] or t["conflict"]}
    for s,q in quotes.items():
        if q["payload"].get("trading_status") in ("HALTED","SUSPENDED","DELISTED") or (
                not closing and q["payload"].get("trading_status")=="CLOSED"):
            halt[s] = "HALTED"
    blocked = {s:("ST" if t["known_st"] else "STATUS_UNKNOWN") for s,t in status.items() if not t["status_known"] or t["known_st"]}
    blocked.update(halt)
    rows = rank(stocks,quotes,now,report,regime,fallback,previous,blocked) if active else {}
    queue = shortlist(rows,accounts,POLICY[BEAR if fallback else regime][4],previous,
                      alternate=bool(active and report["fk"]%2), report_id=report["id"] if active else None)
    selected = set(queue)
    watch_selected = {}
    if active and regime == BEAR:
        for cap, group in observers.items():
            trial = rank(stocks,quotes,now,report,regime,fallback,{},blocked,cap=cap)
            picks = shortlist(trial,group,POLICY[BEAR][4],alternate=bool(report["fk"]%2),report_id=report["id"])
            watch_selected[cap] = set(picks)
            queue.extend(code for code in picks if code not in queue)
    batch.order = {s:i for i,s in enumerate(queue)}
    # Positions need live quotes. Only open orders and the short list need depth.
    pending = {s for a in all_books for s in a["orders"]}
    extra = set(queue) | pending
    for a in all_books:
        for code,o in a["orders"].items():
            starts[code] = max(starts.get(code,lower),moment(o["sent"]))
    books, rules = batch.books_and_rules(extra, held, starts)
    if active and not paused():
        quotes = batch.refresh_quotes(quotes)
        for code,q in quotes.items():
            if q["payload"].get("trading_status") in ("HALTED","SUSPENDED","DELISTED","CLOSED"):
                halt[code] = blocked[code] = "HALTED"
    if paused():
        return True
    with ledger._connect() as conn, conn.transaction():
        if modules:
            from modules.strategy_hermes.module_policies import frame_mode
            mode=frame_mode(conn,ns,modules)
            if mode is None:
                batch.receipts(conn)
                batch.finish(conn)
                return True
        now = clock()
        risk = read_snapshot(conn,ns,"intraday-risk")
        expired = False
        if active:
            rows = rank(stocks,quotes,now,report,regime,fallback,previous,blocked)
            if latest(conn,ns,day) != report or now >= deadline:
                expired = True
                for r in rows.values():
                    r.update(reason="WINDOW_END",base_ok=False)
        frame = dict(now=now,key=key,mode=mode,experiment=exp,regime=regime,fallback=fallback,
                     policy=POLICY[regime],report=report,deadline=deadline,selected=selected,
                     halt=halt,blocked=blocked,quotes=quotes,books=books,risk=risk_reason(risk,now),enabled=mode=="paper",
                     rules={s:x["payload"] for s,x in rules.items() if x["quality"]=="VALID"},
                     parameters=frozen["parameters"],version=frozen["version"],
                     next_day=min((d for d in days if d>day),default=None))
        events = decide(accounts,rows,frame)
        variants = observe_caps(observers, frame, stocks, expired, watch_selected)
        for code,r in rows.items():
            if code in selected and (not r.get("book") or not rules.get(code)):
                r["misses"] = previous.get(code,{}).get("misses",0)+1
            for name,src in (("quote",quotes.get(code)),("parent",quotes.get(r["etf"])),
                             ("depth",books.get(code)),("instrument",rules.get(code))):
                if src:
                    r.setdefault("evidence",{})[name] = {k:v for k,v in src.items() if k!="payload"}
        batch.receipts(conn)
        summary = dict(mode=mode,entry_policy=entry_policy(),variants=variants,config_versions={k:m["version"] for k,m in (modules or {}).items()},
                       regime=regime,fallback=fallback,report=report,risk=frame["risk"],
                       risk_state=(risk or {}).get("state"),version=frame["version"],
                       count=len(rows),valid=sum("E" in r for r in rows.values()),depth=queue,
                       volume_samples=sum(bool(r.get("volume_known")) for r in rows.values()),
                       data=batch.stats,reference=frame.get("reference",{}),initial=sum(len(r["sources"]) for r in rows.values()),
                       leaders={t:a["top"] for t,a in accounts.items()},
                       balances={t:balances(a) for t,a in accounts.items()})
        if report:
            summary.update(probes=frame["probes"],ticks=visible_books(frame))
            summary["reasons"] = {}
            for t in TRACKS:
                counts = summary["reasons"][t] = {}
                for r in rows.values():
                    reason = r.get(t+"_reason") or r.get("reason") or "UNKNOWN"
                    counts[reason] = counts.get(reason,0)+1
        # 第一期最小帧诊断：只增补 summary 元数据，不参与排名、撮合与风控；
        # 诊断组装失败不得影响帧提交。
        try:
            summary["diag_v1"] = batch.diag(conn, now, etfs)
        except (psycopg.Error, ValueError, KeyError, TypeError, AttributeError) as exc:
            summary["diag_v1"] = dict(diag_version="v1", error=type(exc).__name__)
        if checkpoint(conn,ns,frame,accounts,versions,rows,events,summary):
            batch.finish(conn)
    return bool(active or held or ids)
