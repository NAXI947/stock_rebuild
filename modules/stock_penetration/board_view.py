"""One repeatable read for the dashboard or its version-checked download."""
from datetime import date
from decimal import Decimal as D
from urllib.parse import parse_qs

from modules.strategy_hermes import module_policies as mp
from modules.strategy_hermes.ledger import fingerprint
from modules.strategy_hermes.simulator import CHINA, moment
from . import MODES, TRACKS
from . import board_ledger as book, board_research as research, board_export
from .dual_account import balances, money
from .dual_rank import TRACKS as ACCOUNTS, entry_policy
from .dual_service import config
from .sampling import _json


class BoardError(Exception):
    def __init__(self, status, code):
        self.status, self.code = status, code


def filters(query, days, today, default, experiments, versions, download):
    options = dict(mode=(*MODES, "ALL"), account_id=("FUSED", "PURE"), track=("ALL", *TRACKS),
                   consensus_only=("0", "1"), status=("ALL", "SUBMIT", "FILL", "PARTIAL", "CANCEL", "BUY", "SELL"),
                   sort=("desc", "asc"), closed_scope=("range", "20", "all"), span=("20", "5", "custom"))
    f = {k: v[0] for k, v in options.items()}
    f.update(experiment=default, strategy_version="ALL", account_revision="ALL", search="",
             focus_date=today, end=today, start="")
    q = parse_qs(query, keep_blank_values=True, max_num_fields=22, strict_parsing=True)
    extra = {"kind", "format", "version"} if download else set()
    if set(q) - set(f) - extra or any(len(v) != 1 for v in q.values()) or (download and set(q) != set(f) | extra):
        raise ValueError("filters")
    export = {k: q.pop(k)[0] for k in extra}
    f.update({k: v[0] for k, v in q.items()})
    if any(f[k] not in opts for k, opts in options.items()) or f["experiment"] not in experiments:
        raise ValueError("selection")
    if "start" in q and "span" not in q:
        f["span"] = "custom"
    prior = [d for d in days if d <= f["end"]]
    if f["span"] != "custom" and not f["start"]:
        f["start"] = (prior[-int(f["span"]):] or [f["end"]])[0]
    if f["span"] == "custom" and not f["start"]:
        raise ValueError("custom range")
    for k in ("start", "end", "focus_date"):
        if date.fromisoformat(f[k]).isoformat() != f[k]:
            raise ValueError("date")
    if not 0 <= (date.fromisoformat(f["end"]) - date.fromisoformat(f["start"])).days < 400 or len(f["search"]) > 80:
        raise ValueError("range")
    if (f["strategy_version"], f["account_revision"]) != ("ALL", "ALL") and not any(
            all(f[k] in ("ALL", v[k]) for k in ("mode", "strategy_version", "account_revision")) for v in versions):
        raise ValueError("version")
    return f, export


def accounts(c, ns, f, days, today, mode):
    exp = f["experiment"]
    states = {t: (rev, _json(raw), research.stamp(at)) for t, rev, raw, at in c.execute(
        "SELECT track,revision,body,updated_at FROM stk_dual_accounts WHERE ns=%s AND experiment=%s", (ns, exp))}
    daily = {t: {} for t in ACCOUNTS}
    for t, d, body in c.execute("SELECT track,day::text,body FROM stk_dual_daily WHERE ns=%s AND experiment=%s", (ns, exp)):
        daily[t][d] = _json(body)
    result = {}
    for t in ACCOUNTS:
        rev, a, at = states.get(t, (None, {}, None))
        series, metrics = book.timeline(days, daily[t], a.get("setup", {}), f["start"], f["end"], today)
        status = (dict(off="停止运行", observe="仅观察 · 保留历史", paper="模拟验证", drain="停止新增买入")
                  if a else dict(off="模块已关闭", observe="仅观察，尚未建账", paper="等待首次建账", drain="无存量账户"))
        result[t] = dict(revision=rev, ledger_time=at, state=status[mode], timeline=series, kpis={})
        if not a:
            continue
        values = balances(a)
        latest = daily[t].get(a["day"], {})
        historical = mode in ("off", "observe") or a["day"] != today
        if historical or latest.get("stale"):
            metrics["today"] = book.returns(None, None)
        result[t]["kpis"] = dict(values, **metrics, cash=a["cash"], positions=len(a["positions"]), orders=len(a["orders"]),
                                 exposure=book.ratio(D(values["gross"]), D(values["nav"])), historical=historical,
                                 stale=latest.get("stale", []), setup=a.get("setup", {}).get("version"), day=a["day"], fees=a["fees"],
                                 mismatch=latest.get("nav") is not None and D(latest["nav"]) != D(values["nav"]))
    return result, states.get(f["account_id"], (None, {}, None))[1]


def matches(row, f):
    query = f["search"].strip().casefold()
    return any(query in (row.get(k) or "").casefold() for k in ("code", "name"))


def portfolio(c, ns, f, a, selected, days, today):
    positions = a.get("positions", {})
    pending = a.get("orders", {})
    events = book.journals(c, ns, f["experiment"], f["account_id"])
    marks = c.execute("""SELECT summary->'parent_marks' FROM stk_dual_frames
        WHERE ns=%s AND experiment=%s ORDER BY decision_at DESC,frame_key DESC LIMIT 1""",
                      (ns, f["experiment"])).fetchone()
    latest = _json(marks[0]) if marks else {}
    for code, p in positions.items():
        qty = p["qty"]
        stale = code in selected["kpis"].get("stale", []) or not p.get("last_at")
        last, stop = D(p["last"]), D(p["stop"])
        floating = money(last * qty) - D(p["invested"])
        p.update((latest or {}).get(p.get("etf"), {}))
        p.update(floating=str(floating), floating_rate=book.ratio(floating, D(p["invested"])), stale=stale,
                 distance=book.ratio(last - stop, last), pending=pending.get(code),
                 sellable=qty if a["day"] >= p["next_day"] and pending.get(code, {}).get("side") != "SELL" else 0)

    def daily_price(code, day):
        row = c.execute("SELECT close FROM supplier_daily_bars WHERE code=%s AND trade_date=%s", (code, day)).fetchone()
        return str(row[0]) if row and row[0] else None
    cycles, gaps = book.reconstruct((ns, f["experiment"], f["account_id"]), events, positions,
                                    lambda e, at: book.endpoint(c, ns, e, at), daily_price)
    cash = book.CAPITAL
    fees = realized = D(0)
    for e in events:
        if e["kind"] in ("FILL", "PARTIAL"):
            fee = D(e["fee"])
            fees += fee
            cash += (1 if e["side"] == "SELL" else -1) * D(e["price"]) * e["quantity"] - fee
            realized += D(e.get("pnl") or "0")
    if cash != D(a["cash"]) or fees != D(a["fees"]) or realized != D(a["realized"]):
        gaps.append("现金、累计费用或已实现与成交流水有差异")
    for code, p in positions.items():
        p["cycle"] = next((cy for cy in cycles if cy["code"] == code and not cy["closed"]), None)
        if not p["cycle"] or not p["cycle"]["entry_frame"] or not p["cycle"]["sources"]:
            gaps.append(code + " 来源待核")
        p["alert"] = bool(p["stale"] or p.get("exit") or not p["cycle"] or D(p["distance"] or "0") <= 0)
    research.names(c, ns, events + cycles + list(positions.values()) + list(pending.values()), moment(selected["ledger_time"]))
    orders = research.order_groups(events)
    for o in orders:
        o["name"] = o["events"][0].get("name")
    recent = [d for d in days if d <= today][-20:]
    bounds = dict(range=(f["start"], f["end"]), all=("0001-01-01", today),
                  **{"20": ((recent or [today])[0], today)})[f["closed_scope"]]
    filtered = [e for e in events if f["start"] <= e["day"] <= f["end"] and matches(e, f)
                and f["status"] in ("ALL", e["side"], e["kind"])]
    closed = [cy for cy in cycles if cy["closed"] and bounds[0] <= cy["closed"][:10] <= bounds[1] and matches(cy, f)]
    closed.sort(key=lambda cy: cy["closed"], reverse=f["sort"] == "desc")
    if f["sort"] == "desc":
        filtered.reverse()
    trades = dict(events=filtered, closed=closed, stats=book.stats(closed), scope=bounds)
    return sorted(positions.values(), key=lambda p: (not p["alert"], D(p["distance"] or 0), p["code"])), orders, cycles, trades, gaps


def build(c, ledger, calendar, query, download):
    ns = ledger.ns
    now = c.execute("SELECT transaction_timestamp()").fetchone()[0].astimezone(CHINA)
    today = now.date().isoformat()
    days = sorted({str(d)[:10] for d in calendar}) or [r[0] for r in c.execute(
        "SELECT DISTINCT cal_date::text FROM supplier_trade_calendar WHERE is_open ORDER BY 1")]
    mode, default = mp.dual_settings(mp.current(c, ns, mp.DUAL)[1]) if mp.managed(ledger) else config()
    experiments = sorted({default} | {r[0] for r in c.execute("""SELECT experiment FROM stk_dual_accounts WHERE ns=%s
        UNION SELECT experiment FROM stk_dual_frames WHERE ns=%s""", (ns, ns))})
    versions = [dict(mode=m, strategy_version=s, account_revision=a) for m, s, a in c.execute(
        "SELECT DISTINCT mode,strategy_version,account_revision FROM stk_pen_runs WHERE ns=%s ORDER BY 1,2,3", (ns,))]
    f, export = filters(query, days, today, default, experiments, versions, download)
    active = f["mode"] == "FORWARD"
    if f["experiment"] != default:
        mode = "off"
    states, a = accounts(c, ns, f, days, today, mode) if active else ({}, {})
    selected = states.get(f["account_id"], {})
    kpis = selected.get("kpis", {})
    positions, orders, cycles, trades, gaps = portfolio(c, ns, f, a, selected, days, today) if a else ([], [], [], {}, [])
    runs = research.load_runs(c, ns, f)
    picks = research.samples(c, ns, runs, now)
    candidates = research.candidates(c, ns, runs, picks, f) if f["mode"] != "ALL" else []
    items, counts, covered = research.opportunities(c, ns, f, runs, picks, orders, cycles) if f["mode"] != "ALL" else ([], {}, set())
    research.names(c, ns, items + candidates, now)
    series = selected.get("timeline", [])
    selected_codes = [code for day, values in counts.items() if f["start"] <= day <= f["end"] for _, code in values]
    for point in series:
        codes = counts.get(point["day"], set())
        point.update(opportunities=len(codes) if point["day"] in covered else None)
    focus = f["focus_date"]
    n = len(counts.get(focus, set()))
    if f["consensus_only"] == "1":
        n = sum(i["selected"] for i in items)
    opportunities = dict(items=items, count=n, stock_days=len(selected_codes), distinct=len(set(selected_codes)),
                         candidates=len(items), filled=sum(bool(i["filled"]) for i in items),
                         blocked=sum(not i["orders"] and not i["research"] and not i["selected"] for i in items),
                         empty="数据未齐" if focus not in covered else ("全部拦截" if items and not n and
                                                                    all(i.get("reason") and not i["orders"] for i in items) else "暂无入选"))
    alerts = []

    def alert(label, count, tab):
        if count:
            alerts.append(dict(label=label, count=count, tab=tab))
    alert("估值待复核", sum(p["stale"] for p in positions), "positions")
    alert("退出待处理", sum(bool(p.get("exit")) for p in positions), "positions")
    alert("来源或成本待核", len(gaps), "trades")
    alert("权益差异", int(bool(kpis.get("mismatch"))), "trades")
    alert("母基报价待核", sum(bool(p["cycle"] and not p["stale"] and p["cycle"]["benchmark"].get("rate") is None)
                        for p in positions), "positions")
    alert("在途委托", len(a.get("orders", {})), "positions")
    alert("缺少期初或日结", sum(p["pnl"] is None and p["day"] >= a.get("setup", {}).get("start", "9999")
                         for p in series), "validation")
    last = c.execute("""SELECT decision_at,summary->>'risk',summary->>'parent_gaps'
        FROM stk_dual_frames WHERE ns=%s AND experiment=%s ORDER BY decision_at DESC,frame_key DESC LIMIT 1""",
                     (ns, f["experiment"])).fetchone() if active else None
    if last and last[1] and mode in ("paper", "drain", "observe"):
        alert("风控红灯" if last[1] == "RED" else "风控快照过期", 1, "opportunities")
    quote_times = [moment(p["last_at"]) for p in positions if p.get("last_at")]
    if active:
        last_quote = c.execute("""SELECT max(value->>'q_at') FROM (
            SELECT ranks FROM stk_dual_frames WHERE ns=%s AND experiment=%s AND report_fk IS NOT NULL
            ORDER BY decision_at DESC,frame_key DESC LIMIT 1) f CROSS JOIN LATERAL jsonb_each(f.ranks)""",
                               (ns, f["experiment"])).fetchone()[0]
        if last_quote:
            quote_times.append(moment(last_quote))
    else:
        quote_times.extend(moment(s["book_at"]) for group in picks.values() for s in group.values() if s.get("book_at"))
    water = dict(as_of=research.stamp(now), quote_time=research.stamp(max(quote_times, default=None)),
                 ledger_time=selected.get("ledger_time"), decision_time=research.stamp(last[0]) if last else None,
                 revision=selected.get("revision"))
    data = dict(namespace=ns, today=today, runtime_mode=f["mode"], module_mode=mode, effective_filters=f,
                experiments=experiments, versions=versions, watermark=water, alerts=alerts, gaps=gaps, accounts=states,
                account_kpis=kpis, daily_timeline=series, positions=positions, pending=list(a.get("orders", {}).values()),
                opportunities=opportunities, trades=trades, validation=research.validation(runs, picks, f))
    if active and f["experiment"] == default:
        data["entry_policy"] = entry_policy()
    tables = board_export.tables(data, candidates)
    revisions = dict(ledger=[kpis, positions, data["pending"]], summary=[series, items], candidates=None)
    water["versions"] = {k: fingerprint([ns, f, k, v, revisions[k]]) for k, v in tables.items()}
    if not download:
        return data
    kind, fmt = export["kind"], export["format"]
    if kind not in tables or fmt not in ("csv", "xlsx") or (kind == "candidates" and fmt != "csv"):
        raise ValueError("format")
    if export["version"] != water["versions"][kind]:
        raise BoardError(409, "SNAPSHOT_CHANGED")
    return data, tables[kind], kind, fmt


def read(ledger, calendar, query="", download=False):
    with ledger._connect() as c, c.transaction():
        c.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        data = build(c, ledger, calendar, query, download)
    if not download:
        return data
    try:
        return board_export.render(*data)
    except board_export.LowDisk:
        raise BoardError(503, "LOW_DISK_EXPORT_PAUSED") from None
