"""Read-only rotation board: multi-day round matrix, held/opportunity cabins and sector penetration.

Everything here reads already committed rows inside one REPEATABLE READ READ ONLY transaction.
It never calls a provider, never writes, and tolerates tables that an older schema lacks.
"""
from datetime import datetime, timedelta
import json
import os
from urllib.parse import parse_qs

from .rotation_chain import archive_phase
from .simulator import CHINA, moment
from .stage2.worker import SLOTS

WINDOWS = (1, 3, 5)
DEFAULT_WINDOW = 5
MAX_DAYS = 5
LIGHT_SLOTS = ("10:05", "11:05", "13:35", "14:50")
NEWS_SLOTS = (
    ("N0", "08:50"), ("N1", "09:28"), ("N2", "10:28"),
    ("N3", "12:58"), ("N4", "13:58"), ("N5", "14:23"),
)
SLOT_CAPS = {"BEAR_DEFENSE": 2, "RANGE_ROTATION": 3, "BULL_OFFENSE": 5}
CHAR = dict(NEW="新", STRENGTHEN="强", MAINTAIN="维", WEAKEN="弱", RETREAT="退")
KIND = dict(NEW="new", STRENGTHEN="strengthen", MAINTAIN="maintain", WEAKEN="weaken", RETREAT="retreat")
COUNTED = ("STRENGTHEN", "MAINTAIN", "WEAKEN")
MAX_OPPORTUNITIES = 80
MAX_INTRADAY_QUOTES = 60


class QueryError(ValueError):
    pass


def _parse(query, allowed):
    try:
        args = parse_qs(query or "", max_num_fields=6, keep_blank_values=True)
    except ValueError:
        raise QueryError("INVALID_OVERVIEW_QUERY") from None
    if set(args) - allowed or any(len(v) != 1 for v in args.values()):
        raise QueryError("INVALID_OVERVIEW_QUERY")
    return {k: v[0] for k, v in args.items()}


def _window(args):
    raw = args.get("days")
    if raw is None or raw == "":
        return DEFAULT_WINDOW
    if raw not in {str(w) for w in WINDOWS}:
        raise QueryError("INVALID_OVERVIEW_QUERY")
    return int(raw)


def parse_window_days(query):
    """`days` is 1, 3 or 5 and defaults to 5; anything else is rejected."""
    return _window(_parse(query, {"days"}))


def _json(value):
    if value is None:
        return None
    return json.loads(value) if isinstance(value, (str, bytes)) else value


def _exists(conn, name):
    row = conn.execute("SELECT to_regclass(%s)", (name,)).fetchone()
    return bool(row and row[0])


def _num(value):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number == number else None


# ---------------------------------------------------------------- reports and matrix
def _recent_days(conn, ns):
    source = "report_summaries WHERE ns=%s" if _exists(conn, "report_summaries") else "events WHERE ns=%s AND kind='report'"
    rows = conn.execute(
        f"SELECT DISTINCT substring(at::text from 1 for 10) AS d FROM {source} ORDER BY d DESC LIMIT %s",
        (ns, MAX_DAYS),
    ).fetchall()
    return sorted(row[0] for row in rows if row[0])


def _load_entries(conn, ns, days):
    from .workspace_web import _report_rows
    if not days:
        return []
    rows = list(_report_rows(conn, "substring(at::text from 1 for 10) = ANY(%s)", (ns, days)))
    return sorted(rows, key=lambda r: (str(r[1]), r[0]))


def _mark(cell):
    """One cell -> (char, kind, count, carried). `·` means the sector was not an active direction."""
    if not cell:
        return "·", "idle", 0, False
    phase = cell["advanced"] or (cell["phase"] if cell["carried"] else None)
    if phase not in CHAR:
        return "·", "idle", 0, False
    streak = cell["streak"] if phase in COUNTED and cell["streak"] > 1 else 0
    return CHAR[phase], KIND[phase], streak, bool(cell["carried"] and not cell["advanced"])


def _cells(entries):
    from .workspace_web import _sector_names
    sectors = {}
    for rid, at, row, source in entries:
        day, slot = str(at)[:10], row.get("round_slot")
        names = _sector_names(row, source)
        facts = source.get("source_facts")
        facts = facts if isinstance(facts, dict) else {}
        for sid, sec in (row.get("sectors") or {}).items():
            entry = sectors.setdefault(sid, dict(id=sid, name=None, cells={}))
            entry["name"] = names.get(sid) or entry["name"]
            fact = facts.get(sid)
            entry["cells"][(day, slot)] = dict(
                advanced=archive_phase(sec),
                phase=sec.get("phase"),
                judged=sec.get("declared_phase", sec.get("phase")),
                streak=sec.get("streak") or 0,
                carried=bool(sec.get("duplicate_evidence")) and sec.get("state") == "HOLD",
                change=fact.get("board_return_ratio") if isinstance(fact, dict) else None,
                reasons=list(sec.get("reasons") or []),
                report_id=rid,
                data_as_of=row.get("data_as_of"),
            )
    return sectors


def _slot_states(entries, days, now):
    """Status of every formal round of every day: PUBLISHED, FAILED, MISSING or still PENDING today."""
    have = {(str(at)[:10], row.get("round_slot")): (rid, at, row) for rid, at, row, _ in entries}
    failed = {}
    for _, _, row, _ in entries:
        for item in (row.get("input_meta") or {}).get("rotation_window") or ():
            if item.get("status") == "FAILED":
                failed[(item.get("trade_date"), item.get("slot"))] = True
    today = now.date().isoformat()
    result = {}
    for day in days:
        slots = []
        for slot in SLOTS:
            found = have.get((day, slot))
            if found:
                rid, at, row = found
                status, report_id, at_ = "PUBLISHED", rid, at
                count = len(row.get("candidates") or {})
            else:
                planned = datetime.fromisoformat(f"{day}T{slot}:00+08:00")
                status = "FAILED" if failed.get((day, slot)) else "PENDING" if day == today and now < planned else "MISSING"
                report_id = at_ = None
                count = 0
            slots.append(dict(slot=slot, status=status, report_id=report_id, at=at_, candidates=count))
        result[day] = slots
    return result


def _sector_payload(sector, days, states):
    matrix, active = {}, set()
    for day in days:
        row = {}
        for node in states[day]:
            slot = node["slot"]
            if node["status"] != "PUBLISHED":
                row[slot] = dict(
                    c="待" if node["status"] == "PENDING" else "缺",
                    k="pending" if node["status"] == "PENDING" else "missing",
                    n=0, carried=False, ch=None, judged=None, reasons=[], report_id=None,
                )
                continue
            cell = sector["cells"].get((day, slot))
            char, kind, count, carried = _mark(cell)
            row[slot] = dict(
                c=char, k=kind, n=count, carried=carried,
                ch=cell["change"] if cell else None,
                judged=cell["judged"] if cell else None,
                reasons=cell["reasons"][:3] if cell else [],
                report_id=cell["report_id"] if cell else None,
            )
            if kind != "idle":
                active.add(day)
        matrix[day] = row
    return matrix, sorted(active)


def _latest_change(matrix, days):
    for day in reversed(days):
        for slot in reversed(SLOTS):
            cell = matrix.get(day, {}).get(slot)
            if cell and cell.get("ch") not in (None, ""):
                return cell["ch"]
    return None


def _trend(matrix, days):
    points = []
    for day in days:
        for slot in SLOTS:
            cell = matrix.get(day, {}).get(slot)
            if cell and cell.get("ch") not in (None, ""):
                val = _num(cell["ch"])
                if val is not None:
                    points.append(dict(day=day, slot=slot, v=val))
    return points


# ---------------------------------------------------------------- supporting rows
def _scan(conn, ns, day):
    if not day or not _exists(conn, "opportunity_scans"):
        return None
    from .stage2.opportunity_scan import latest_scan
    return latest_scan(conn, ns, day)


def _latest_board_batch(conn, day):
    if not day or not _exists(conn, "supplier_market_batches"):
        return None
    row = conn.execute(
        """SELECT scope->>'minute', collected_at::text
           FROM supplier_market_batches
           WHERE provider='kaipanla' AND endpoint='041'
             AND scope->>'purpose'='intraday-boards' AND scope->>'trade_date'=%s
           ORDER BY collected_at DESC, batch_id DESC LIMIT 1""",
        (day,),
    ).fetchone()
    if not row:
        return None
    return dict(source_minute=row[0], source_at=row[1])


def _lights(conn, ns, days):
    if not days or not _exists(conn, "native_light_round_jobs"):
        return []
    rows = conn.execute(
        """SELECT trade_date::text, slot, mode, state, observations, error_code
           FROM native_light_round_jobs
           WHERE ns=%s AND trade_date::text = ANY(%s)
           ORDER BY trade_date, slot""",
        (ns, days),
    ).fetchall()
    return [dict(day=d, slot=s, mode=m, state=st, observations=_json(o) or [], error=e) for d, s, m, st, o, e in rows]


def _news_summary(conn, ns, day):
    if not day or not _exists(conn, "news_windows"):
        return []
    rows = conn.execute(
        """SELECT window_name, state, published_at::text
           FROM news_windows WHERE ns=%s AND trade_date::text=%s
           ORDER BY window_name""",
        (ns, day),
    ).fetchall()
    return [dict(window=w, state=st, published_at=at) for w, st, at in rows]


def _entries_for(conn, ns, day):
    if not day or not _exists(conn, "entry_opportunities"):
        return {}
    rows = conn.execute(
        """SELECT sector_id, etf, final_state, final_reason, slot
           FROM entry_opportunities
           WHERE ns=%s AND trade_date::text=%s
           ORDER BY updated_at""",
        (ns, day),
    ).fetchall()
    return {sid: dict(etf=etf, state=state, reason=reason, slot=slot) for sid, etf, state, reason, slot in rows if sid}


def _carriers(entries):
    found = {}
    for rid, at, row, source in reversed(entries):
        for etf, items in (row.get("candidates") or {}).items():
            for item in items if isinstance(items, list) else ():
                sid = item.get("sector_id")
                if sid and sid not in found:
                    found[sid] = dict(etf=etf, rank=item.get("rank"), report_id=rid)
    return found


def _etf_to_sector_from_mapping(conn, ns, at):
    if not _exists(conn, "maintained_mappings"):
        return {}
    row = conn.execute(
        """SELECT body->'taxonomy' FROM maintained_mappings
           WHERE ns=%s AND available_at<=%s
           ORDER BY available_at DESC, version DESC LIMIT 1""",
        (ns, at),
    ).fetchone()
    if not row or not row[0]:
        return {}
    tax = _json(row[0]) or {}
    out = {}
    if isinstance(tax, dict):
        for sid, info in tax.items():
            if not isinstance(info, dict):
                continue
            for code in info.get("etfs") or info.get("products") or ():
                if isinstance(code, str) and code not in out:
                    out[code] = sid
    return out


def _risk(ledger):
    try:
        from .stage2.intraday_breadth import load
        snap = load(ledger) or {}
    except Exception:  # display-only risk light
        snap = {}
    metrics = snap.get("metrics") if isinstance(snap.get("metrics"), dict) else {}
    return dict(
        state=snap.get("state") or "UNAVAILABLE",
        trigger=snap.get("trigger"),
        evaluated_at=snap.get("evaluated_at"),
        metrics=metrics,
    )


def _chase_limits(regime):
    try:
        cfg = json.loads(os.environ.get("MODEL_STRATEGY_REVISION_CONFIG") or "{}")
        guard = cfg.get("chase_guard") or {}
        return guard.get("max_day_gain", {}).get(regime), guard.get("max_day_high_gain", {}).get(regime)
    except (ValueError, AttributeError):
        return None, None


def _intraday_timeline(latest_day, day_slots, day_lights, news_rows):
    """Build the 9-node interleaved latest-day timeline (+ release marker and lunch fold)."""
    if not latest_day:
        return []
    formal_map = {s["slot"]: s for s in (day_slots or ())}
    light_map = {l["slot"]: l for l in (day_lights or ())}
    nodes = []
    for i, slot in enumerate(SLOTS, 1):
        st = formal_map.get(slot) or dict(slot=slot, status="MISSING", candidates=0, report_id=None, at=None)
        nodes.append(dict(type="FORMAL", label=f"R{i}", slot=slot, status=st["status"], candidates=st.get("candidates", 0), report_id=st.get("report_id"), at=st.get("at")))
    nodes.append(dict(type="RELEASE", label="早盘放行", slot="09:41:15", status="MARKER"))
    for i, slot in enumerate(LIGHT_SLOTS, 1):
        lt = light_map.get(slot)
        nodes.append(dict(
            type="LIGHT",
            label="退出观察" if slot == "14:50" else f"轻{i}",
            slot=slot,
            mode="EXIT_SIGNAL_WATCH" if slot == "14:50" else "INTER_ROUND_WATCH",
            status=lt["state"] if lt else "PENDING",
            error=lt.get("error") if lt else None,
        ))
    nodes.append(dict(type="LUNCH", label="午休折叠", slot="11:30", status="FOLD", range="11:30–13:00"))
    nodes.sort(key=lambda n: n["slot"])
    return nodes


# ---------------------------------------------------------------- held cabin
def _held(cycles, account, qmt, quotes, names, sectors, scan_items, lights, days, states, carriers, etf_to_sector):
    regime = (account or {}).get("regime")
    qmt_positions = {p.get("etf"): p for p in (qmt or {}).get("top_positions") or () if p.get("etf")}
    capital = (account or {}).get("capital")
    rows, closed_rows, seen_etfs = [], [], set()
    for cycle in cycles or ():
        status = cycle.get("status")
        if status == "CLOSED":
            closed_rows.append(dict(
                etf=cycle.get("etf"),
                name=cycle.get("display_name") or names.get(cycle.get("etf")),
                sector_id=cycle.get("primary_sector"),
                closed_at=cycle.get("closed_at"),
                return_pct=(cycle.get("valuation") or {}).get("return_pct"),
            ))
            continue
        if status not in ("OPEN", "WAIT_EXIT", "WAIT_BUY"):
            continue
        sid, code = cycle.get("primary_sector"), cycle.get("etf")
        seen_etfs.add(code)
        exit_view = cycle.get("exit_view") or {}
        valuation = cycle.get("valuation") or {}
        pending = [o for o in cycle.get("orders") or () if o.get("status") == "PENDING"]
        action = pending[-1]["action"] if pending else None
        block = pending[-1].get("last_block") if pending else cycle.get("pending_reason")
        quote = quotes.get(code) or {}
        price = _num(quote.get("price_cny"))
        stop = _num(exit_view.get("stop_loss_price"))
        trail = _num(exit_view.get("trailing_price"))
        scan = scan_items.get(sid) or {}
        slope = (scan.get("deltas") or {}).get("3m")
        matrix, active = _sector_payload(sectors[sid], days, states) if sid in sectors else ({}, [])
        weak = (
            action in ("REDUCE", "EXIT", "SELL")
            or status == "WAIT_EXIT"
            or (_num(slope) is not None and _num(slope) < 0)
            or bool(exit_view.get("weak_days"))
        )
        tier = "ALERT" if weak else "INFLIGHT" if status == "WAIT_BUY" or action in ("BUY", "ADD") else "NORMAL"
        qp = qmt_positions.get(code) or {}
        weight = qp.get("weight_pct")
        if weight is None and valuation.get("market_value") and capital and _num(capital):
            weight = str(round(float(valuation["market_value"]) / float(capital) * 100, 2))
        rows.append(dict(
            sector_id=sid,
            name=sectors[sid]["name"] if sid in sectors else sid,
            etf=code,
            etf_name=cycle.get("display_name") or qp.get("name") or names.get(code),
            status=status,
            tier=tier,
            action=action,
            block=block,
            weight_pct=weight,
            return_pct=valuation.get("return_pct") if status != "WAIT_BUY" else None,
            budget=(pending[-1].get("budget") if pending and status == "WAIT_BUY" else None),
            elapsed_days=cycle.get("elapsed_trade_days"),
            max_days=exit_view.get("max_days"),
            stop_gap_pct=str(round((price - stop) / price * 100, 2)) if price and stop else None,
            trail_gap_pct=str(round((price - trail) / price * 100, 2)) if price and trail else None,
            weak_days=len(exit_view.get("weak_days") or []),
            slope_3m=slope,
            latest_change=_latest_change(matrix, days),
            matrix=matrix,
            active_days=active,
            t1_locked=(block == "WAIT_T1") or (qp.get("status") == "T1_LOCKED"),
            regime=exit_view.get("regime") or regime,
            light_notes=_light_notes(lights, sid),
        ))

    # Include any QMT live strategy position that is not yet represented in cycles.
    carrier_rev = {info["etf"]: sid for sid, info in carriers.items() if info.get("etf")}
    for code, qp in sorted(qmt_positions.items()):
        if code in seen_etfs:
            continue
        sid = carrier_rev.get(code) or etf_to_sector.get(code)
        matrix, active = _sector_payload(sectors[sid], days, states) if sid in sectors else ({}, [])
        scan = scan_items.get(sid) or {}
        slope = (scan.get("deltas") or {}).get("3m")
        tier = "ALERT" if (_num(slope) is not None and _num(slope) < 0) else "NORMAL"
        rows.append(dict(
            sector_id=sid,
            name=sectors[sid]["name"] if sid in sectors else (qp.get("name") or code),
            etf=code,
            etf_name=qp.get("name") or names.get(code),
            status="OPEN",
            tier=tier,
            action=None,
            block="T1_LOCKED" if qp.get("status") == "T1_LOCKED" else None,
            weight_pct=qp.get("weight_pct"),
            return_pct=None,
            qmt_float_profit=qp.get("qmt_float_profit"),
            budget=None,
            elapsed_days=None,
            max_days=None,
            stop_gap_pct=None,
            trail_gap_pct=None,
            weak_days=0,
            slope_3m=slope,
            latest_change=_latest_change(matrix, days),
            matrix=matrix,
            active_days=active,
            t1_locked=qp.get("status") == "T1_LOCKED",
            regime=regime,
            light_notes=_light_notes(lights, sid) if sid else [],
        ))

    order = {"ALERT": 0, "INFLIGHT": 1, "NORMAL": 2}
    rows.sort(key=lambda r: (order[r["tier"]], -(_num(r["weight_pct"]) or 0), r["sector_id"] or r["etf"] or ""))
    holding = sum(1 for r in rows if r["status"] in ("OPEN", "WAIT_EXIT"))
    pending = sum(1 for r in rows if r["status"] == "WAIT_BUY")
    ratio = (qmt or {}).get("strategy_position_ratio_pct") or (account or {}).get("invested_ratio_pct")
    count = len(rows)
    return dict(
        items=rows,
        count=count,
        holding_count=holding,
        pending_count=pending,
        alert_count=sum(1 for r in rows if r["tier"] == "ALERT"),
        inflight_count=sum(1 for r in rows if r["tier"] == "INFLIGHT"),
        normal_count=sum(1 for r in rows if r["tier"] == "NORMAL"),
        slot_cap=SLOT_CAPS.get(regime),
        ratio_pct=ratio,
        recent_closed_count=len(closed_rows),
        recent_closed=list(reversed(closed_rows[-8:])),
        regime=regime,
        recommended_layout="empty" if not count else "cards" if count <= 2 else "table",
    )


def _light_notes(lights, sid):
    if not sid:
        return []
    notes = []
    for job in lights:
        for obs in job["observations"]:
            if obs.get("sector_id") == sid:
                notes.append(dict(
                    day=job["day"], slot=job["slot"], mode=job["mode"],
                    note=obs.get("signal_note"), risk=obs.get("risk_flag"), watch_etf=obs.get("watch_etf"),
                ))
    return notes[-4:]


# ---------------------------------------------------------------- the board
def build_rotation_board(ledger, calendar, *, view=None, qmt=None, market=None, window_days=DEFAULT_WINDOW, now=None):
    from .v22_views import read_etf_names
    now = now or datetime.now(CHINA)
    view = view or {}
    with ledger._connect() as conn, conn.transaction():
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        days = _recent_days(conn, ledger.ns)
        entries = _load_entries(conn, ledger.ns, days)
        states = _slot_states(entries, days, now)
        sectors = _cells(entries)
        latest = days[-1] if days else None
        scan = _scan(conn, ledger.ns, latest)
        board_fallback = None if scan else _latest_board_batch(conn, latest)
        scan_items = {i["sector_id"]: i for i in (scan or {}).get("items") or ()}
        lights = _lights(conn, ledger.ns, days)
        news_rows = _news_summary(conn, ledger.ns, latest)
        gates = _entries_for(conn, ledger.ns, latest)
        names = read_etf_names(conn, ledger.ns, now)
        etf_to_sector = _etf_to_sector_from_mapping(conn, ledger.ns, now)
    quotes = (market or {}).get("quotes") or {}
    risk = _risk(ledger)
    account = view.get("v22_account")
    regime = (account or {}).get("regime")
    day_cap, high_cap = _chase_limits(regime)
    carriers = _carriers(entries)
    held = _held(view.get("cycles"), account, qmt, quotes, names, sectors, scan_items, lights, days, states, carriers, etf_to_sector)
    held_ids = {r["sector_id"] for r in held["items"] if r.get("sector_id")}
    held_etfs = {r["etf"] for r in held["items"] if r.get("etf")}

    opportunities = []
    seen_sids = set(sectors) | {sid for sid, i in scan_items.items() if i.get("category") in ("FORMAL_DISCOVERY", "SLOPE_WATCH")}
    for sid in seen_sids:
        if sid in held_ids:
            continue
        sector = sectors.get(sid) or dict(id=sid, name=(scan_items.get(sid) or {}).get("sector_name") or sid, cells={})
        matrix, active = _sector_payload(sector, days, states)
        item = scan_items.get(sid) or {}
        watching = item.get("category") in ("FORMAL_DISCOVERY", "SLOPE_WATCH")
        if not active and not watching:
            continue
        carrier = carriers.get(sid)
        gate = gates.get(sid)
        if gate:
            gate = dict(state=gate["state"], reason=gate["reason"], source="ENTRY_OPPORTUNITY")
        elif carrier and carrier["etf"] in held_etfs:
            gate = dict(state="SECTOR_OCCUPIED", reason=None, source="HELD")
        elif risk["state"] == "RED":
            gate = dict(state="SYS_RISK_RED", reason=None, source="RISK_LIGHT")
        else:
            code = carrier["etf"] if carrier else None
            q = quotes.get(code) or {} if code else {}
            price, pre, high = _num(q.get("price_cny")), _num(q.get("pre_close_cny") or q.get("prev_close")), _num(q.get("high_cny"))
            gain = (price / pre - 1) if price and pre else None
            high_gain = (max(high or price, price) / pre - 1) if price and pre else None
            if gain is not None and day_cap is not None:
                blocked = gain >= float(day_cap) or (high_cap is not None and high_gain is not None and high_gain >= float(high_cap))
                gate = dict(state="SKIP_CHASE" if blocked else "READY_CHECK", reason=f"{gain*100:+.2f}%", source="CHASE_GUARD")
            else:
                gate = dict(state="UNEVALUATED", reason=None, source="NONE")
        opportunities.append(dict(
            sector_id=sid,
            name=sector["name"] or sid,
            active_days=active,
            latest_change=_latest_change(matrix, days),
            slope={k: (item.get("deltas") or {}).get(k) for k in ("1m", "3m", "5m")},
            scan_category=item.get("category"),
            scan_state=item.get("data_state"),
            slope_basis=item.get("slope_basis"),
            matrix=matrix,
            trend=_trend(matrix, days),
            carrier=dict(etf=carrier["etf"], name=names.get(carrier["etf"]), rank=carrier["rank"]) if carrier else None,
            gate=gate,
            light_notes=_light_notes(lights, sid),
        ))
    opportunities.sort(key=lambda o: (-len(o["active_days"]), -(_num(o["latest_change"]) or -9), o["sector_id"]))

    published = sum(1 for d in days for n in states[d] if n["status"] == "PUBLISHED")
    expected = sum(1 for d in days for n in states[d] if n["status"] != "PENDING")
    missing = [dict(day=d, slot=n["slot"], status=n["status"]) for d in days for n in states[d] if n["status"] in ("MISSING", "FAILED")]
    day_lights = [l for l in lights if l["day"] == latest]
    return dict(
        window_days=window_days,
        default_window=DEFAULT_WINDOW,
        all_trade_dates=days,
        trade_dates=days[-window_days:],
        slots=list(SLOTS),
        light_slots=list(LIGHT_SLOTS),
        cadence=dict(
            regime=held["regime"],
            slot_cap=held["slot_cap"],
            risk=risk,
            depth=dict(
                fast_depth=os.environ.get("HERMES_FAST_DEPTH_ENABLED", "").lower() in ("1", "on", "true", "yes"),
                etf_quote_count=((market or {}).get("quality") or {}).get("etf_quote_count") if isinstance((market or {}).get("quality"), dict) else None,
                observed_at=(market or {}).get("observed_at"),
                sync_state=(qmt or {}).get("sync_state"),
                sync_age_seconds=(qmt or {}).get("age_seconds"),
            ),
            scan=dict(
                status="READY" if scan else "HISTORY_BOARDS_ONLY" if board_fallback else "NONE",
                source_minute=(scan or {}).get("source_minute") or (board_fallback or {}).get("source_minute"),
                source_at=(scan or {}).get("source_at") or (board_fallback or {}).get("source_at"),
                boards_with_return=((scan or {}).get("coverage") or {}).get("boards_with_return"),
                slope_watch_count=((scan or {}).get("coverage") or {}).get("slope_watch_count"),
                diff={k: len(v) for k, v in ((scan or {}).get("diff_summary") or {}).items()},
            ),
            rounds=dict(
                published=published,
                expected=expected,
                missing=missing,
                light_recorded=sum(1 for l in day_lights if l["state"] == "RECORDED"),
                light_total=len(LIGHT_SLOTS),
                light_quota_skipped=sum(1 for l in day_lights if l.get("error") == "STOCK_NATIVE_QUOTA_FUSE_SKIP"),
                news_published=sum(1 for n in news_rows if n["state"] == "PUBLISHED"),
                news_total=len(NEWS_SLOTS),
            ),
            active_sectors=len(opportunities),
            persistent_sectors=sum(1 for o in opportunities if len(o["active_days"]) >= 3),
        ),
        timelines=dict(
            days=[dict(day=d, slots=states[d]) for d in days],
            lights=[dict(slot=l["slot"], mode=l["mode"], state=l["state"], error=l["error"]) for l in day_lights],
            news=news_rows,
            intraday_timeline=_intraday_timeline(latest, states.get(latest), day_lights, news_rows),
            latest=latest,
        ),
        held=held,
        opportunities=opportunities[:MAX_OPPORTUNITIES],
        opportunity_total=len(opportunities),
    )


# ---------------------------------------------------------------- penetration detail
def _daily_metrics(conn, code, day):
    """Read recent daily closes from supplier_daily_bars to compute real MA20 & ATR20%."""
    if not code or not day or not _exists(conn, "supplier_daily_bars"):
        return dict(status="UNAVAILABLE", ma20=None, ma20_gap_pct=None, atr20_pct=None, coverage=0)
    rows = conn.execute(
        """SELECT trade_date::text, high::text, low::text, close::text, pre_close::text
           FROM supplier_daily_bars
           WHERE code=%s AND trade_date<=%s::date
           ORDER BY trade_date DESC LIMIT 21""",
        (code, day),
    ).fetchall()
    if not rows:
        return dict(status="UNAVAILABLE", ma20=None, ma20_gap_pct=None, atr20_pct=None, coverage=0)
    ordered = list(reversed(rows))
    closes = [_num(r[3]) for r in ordered if _num(r[3])]
    trs = []
    for _, h, l, c, pc in ordered:
        hv, lv, cv, pcv = _num(h), _num(l), _num(c), _num(pc)
        if hv and lv and pcv:
            tr = max(hv - lv, abs(hv - pcv), abs(lv - pcv)) / pcv
            trs.append(tr)
    ma20 = (sum(closes[-20:]) / len(closes[-20:])) if len(closes) >= 20 else None
    last = closes[-1] if closes else None
    atr20 = (sum(trs[-20:]) / len(trs[-20:])) if len(trs) >= 14 else None
    return dict(
        status="READY" if ma20 is not None else "PARTIAL",
        ma20=round(ma20, 4) if ma20 is not None else None,
        ma20_gap_pct=round((last / ma20 - 1) * 100, 2) if (last and ma20) else None,
        atr20_pct=round(atr20 * 100, 2) if atr20 is not None else None,
        coverage=len(closes),
        as_of=ordered[-1][0],
    )


def _intraday_vwap_series(conn, ns, code, day):
    """Build bounded intraday price + running VWAP proxy from saved v22_quotes."""
    if not code or not day or not _exists(conn, "v22_quotes"):
        return []
    start = f"{day}T09:25:00+08:00"
    end = f"{day}T15:05:00+08:00"
    rows = conn.execute(
        """SELECT observed_at, quote FROM v22_quotes
           WHERE ns=%s AND etf=%s AND observed_at>=%s AND observed_at<=%s
           ORDER BY observed_at ASC LIMIT 400""",
        (ns, code, start, end),
    ).fetchall()
    if not rows:
        return []
    step = max(1, len(rows) // MAX_INTRADAY_QUOTES)
    sampled = rows[::step]
    if rows[-1] not in sampled:
        sampled.append(rows[-1])
    series = []
    cum_pv, cum_v, running = 0.0, 0.0, []
    for seen, raw in sampled:
        q = _json(raw) or {}
        p = _num(q.get("price_cny"))
        if p is None:
            continue
        vol = _num(q.get("volume_shares")) or _num(q.get("amount_cny"))
        amt = _num(q.get("amount_cny"))
        if amt and vol and q.get("volume_shares"):
            vwap = amt / vol
        elif vol and vol > 0:
            cum_pv += p * vol
            cum_v += vol
            vwap = cum_pv / cum_v
        else:
            running.append(p)
            vwap = sum(running) / len(running)
        series.append(dict(
            at=seen.astimezone(CHINA).strftime("%H:%M:%S"),
            price=round(p, 4),
            vwap=round(vwap, 4),
        ))
    return series


def read_sector_penetration(ledger, calendar, query, *, market=None, now=None):
    from .v22_views import read_etf_names
    from .workspace_archive import snapshot
    args = _parse(query, {"sector_id", "days"})
    sid = args.get("sector_id")
    if not sid or len(sid) > 64:
        raise QueryError("INVALID_OVERVIEW_QUERY")
    window = _window(args)
    now = now or datetime.now(CHINA)
    view = snapshot(ledger, calendar) or {}
    with ledger._connect() as conn, conn.transaction():
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        days = _recent_days(conn, ledger.ns)
        entries = _load_entries(conn, ledger.ns, days)
        states = _slot_states(entries, days, now)
        sectors = _cells(entries)
        lights = _lights(conn, ledger.ns, days)
        names = read_etf_names(conn, ledger.ns, now)
        scan = _scan(conn, ledger.ns, days[-1] if days else None)
        shown = days[-window:]
        if sid not in sectors:
            raise LookupError("SECTOR_NOT_FOUND")
        carriers = _carriers(entries)
        cycles = [c for c in view.get("cycles") or () if c.get("status") in ("OPEN", "WAIT_EXIT", "WAIT_BUY")]
        mine = next((c for c in cycles if c.get("primary_sector") == sid), None)
        code = (mine or {}).get("etf") or (carriers.get(sid) or {}).get("etf")
        latest_day = days[-1] if days else None
        daily = _daily_metrics(conn, code, latest_day)
        vwap_series = _intraday_vwap_series(conn, ledger.ns, code, latest_day)
    sector = sectors[sid]
    matrix, active = _sector_payload(sector, shown, states)
    quotes = (market or {}).get("quotes") or {}
    risk = _risk(ledger)
    account = view.get("v22_account") or {}
    regime = account.get("regime")
    held_items = [dict(sector_id=c.get("primary_sector"), etf=c.get("etf"), status=c.get("status")) for c in cycles]
    held_ids = {c["sector_id"] for c in held_items if c.get("sector_id")}

    series = []
    for day in shown:
        for node in states[day]:
            slot = node["slot"]
            vals = []
            for other in sectors.values():
                cell = other["cells"].get((day, slot))
                if cell and _mark(cell)[1] != "idle" and _num(cell["change"]) is not None:
                    vals.append(_num(cell["change"]))
            cell = matrix[day][slot]
            ordered = sorted(vals)
            middle = (
                (ordered[len(ordered) // 2] if len(ordered) % 2 else (ordered[len(ordered) // 2 - 1] + ordered[len(ordered) // 2]) / 2)
                if ordered else None
            )
            ch_val = _num(cell.get("ch"))
            series.append(dict(
                day=day, slot=slot, status=node["status"], change=ch_val,
                excess=(ch_val - middle) if (ch_val is not None and middle is not None) else None,
                char=cell["c"], kind=cell["k"], n=cell.get("n", 0),
                median=middle, low=min(ordered) if ordered else None, high=max(ordered) if ordered else None,
            ))
    notes = {}
    for day in shown:
        items = []
        for node in states[day]:
            cell = matrix[day][node["slot"]]
            items.append(dict(
                slot=node["slot"], type="FORMAL", status=node["status"],
                char=cell["c"], kind=cell["k"], count=cell.get("n", 0),
                change=cell.get("ch"), reasons=cell.get("reasons") or [],
                at=node["at"], report_id=node["report_id"],
            ))
        for job in lights:
            if job["day"] != day:
                continue
            obs = next((o for o in job["observations"] if o.get("sector_id") == sid), None)
            items.append(dict(
                slot=job["slot"], type="LIGHT", mode=job["mode"], status=job["state"],
                note=(obs or {}).get("signal_note"), risk=(obs or {}).get("risk_flag"),
                watch_etf=(obs or {}).get("watch_etf"),
            ))
        items.sort(key=lambda i: i["slot"])
        notes[day] = items

    quote = quotes.get(code) or {} if code else {}
    price = _num(quote.get("price_cny")) or (vwap_series[-1]["price"] if vwap_series else None)
    pre = _num(quote.get("pre_close_cny") or quote.get("prev_close"))
    high = _num(quote.get("high_cny"))
    bid1, ask1 = _num(quote.get("bid1_cny")), _num(quote.get("ask1_cny"))
    spread_pct = round((ask1 - bid1) / ((ask1 + bid1) / 2) * 100, 3) if (bid1 and ask1 and ask1 >= bid1) else None
    etf = dict(
        code=code,
        name=(mine or {}).get("display_name") or names.get(code),
        role="HELD" if mine else "CANDIDATE" if code else None,
        price=price,
        pre_close=pre,
        high=high,
        day_gain=(price / pre - 1) if price and pre else None,
        day_high_gain=(max(high or price, price) / pre - 1) if price and pre else None,
        observed_at=quote.get("observed_at"),
        bid1=quote.get("bid1_cny"),
        ask1=quote.get("ask1_cny"),
        bid1_depth=quote.get("bid1_depth_cny"),
        ask1_depth=quote.get("ask1_depth_cny"),
        spread_pct=spread_pct,
        daily=daily,
        vwap_series=vwap_series,
        latest_vwap=vwap_series[-1]["vwap"] if vwap_series else None,
    )
    checks = _gates(mine, sid, etf, risk, regime, held_ids, cycles, entries)
    return dict(
        sector_id=sid,
        name=sector["name"] or sid,
        window_days=window,
        all_trade_dates=days,
        trade_dates=shown,
        slots=list(SLOTS),
        light_slots=list(LIGHT_SLOTS),
        active_days=active,
        held=bool(mine),
        regime=regime,
        risk=risk,
        matrix=matrix,
        series=series,
        notes=notes,
        carrier=etf,
        checks=checks,
        held_shortcuts=[dict(
            sector_id=h["sector_id"],
            name=(sectors.get(h["sector_id"]) or {}).get("name") or h["sector_id"],
            etf=h["etf"],
            status=h["status"],
        ) for h in held_items if h.get("sector_id")],
        opportunity_shortcuts=[dict(sector_id=o, name=sectors[o]["name"] or o) for o in _top_opportunities(sectors, shown, states, held_ids, scan)],
        position=dict(
            status=mine.get("status"),
            elapsed_days=mine.get("elapsed_trade_days"),
            max_days=(mine.get("exit_view") or {}).get("max_days"),
            weak_days=len((mine.get("exit_view") or {}).get("weak_days") or []),
        ) if mine else None,
    )


def _top_opportunities(sectors, days, states, held_ids, scan):
    ranked = []
    for sid, sector in sectors.items():
        if sid in held_ids:
            continue
        matrix, active = _sector_payload(sector, days, states)
        if active:
            ranked.append((-len(active), -(_num(_latest_change(matrix, days)) or -9), sid))
    return [sid for _, _, sid in sorted(ranked)[:8]]


def _gates(mine, sid, etf, risk, regime, held_ids, cycles, entries):
    def row(name, threshold, actual, verdict):
        return dict(rule=name, threshold=threshold, actual=actual, verdict=verdict)

    def pct(x):
        return "—" if x is None else f"{x * 100:+.2f}%"

    if mine:
        ev = mine.get("exit_view") or {}
        price = etf["price"]
        stop, trail = _num(ev.get("stop_loss_price")), _num(ev.get("trailing_price"))
        pending = [o for o in mine.get("orders") or () if o.get("status") == "PENDING"]
        weak = len(ev.get("weak_days") or [])
        max_days, elapsed = ev.get("max_days"), mine.get("elapsed_trade_days")
        return [
            row("硬止损安全垫", f"现价 > 止损线 {ev.get('stop_loss_price') or '—'}",
                f"现价 {price if price is not None else '—'}" + (f" · 距止损 {(price - stop) / price * 100:+.2f}%" if price and stop else ""),
                "WATCH" if not (price and stop) else "PASS" if price > stop else "BLOCK"),
            row("移动止盈线", f"启动 {ev.get('arm_ratio') or '—'} · 回撤 {ev.get('drawdown_ratio') or '—'}",
                f"高点 {ev.get('peak_price') or '—'} · 移动价 {ev.get('trailing_price') or '未启动'}",
                "WATCH" if not (price and trail) else "PASS" if price > trail else "BLOCK"),
            row("在途委托与 T+1", "无在途减仓/清仓，未受 T+1 锁定",
                ("在途 " + "/".join(o["action"] for o in pending)) if pending else ("T+1 锁仓" if mine.get("pending_reason") == "WAIT_T1" else "无在途委托"),
                "WATCH" if pending else "PASS"),
            row("转弱天数与尾盘观察", "跨日转弱 < 2 次", f"已转弱 {weak} 次", "BLOCK" if weak >= 2 else "WATCH" if weak else "PASS"),
            row("持仓天数上限", f"持有 ≤ {max_days or '—'} 个交易日", f"已持有 {elapsed if elapsed is not None else '—'} 个交易日",
                "WATCH" if max_days is None or elapsed is None else "BLOCK" if elapsed >= max_days else "PASS"),
        ]

    cap = SLOT_CAPS.get(regime)
    occupied = sid in held_ids
    day_cap, high_cap = _chase_limits(regime)
    gain, high_gain = etf["day_gain"], etf["day_high_gain"]
    chase = "WATCH"
    if gain is not None and day_cap is not None:
        chase = "BLOCK" if gain >= float(day_cap) or (high_cap is not None and high_gain is not None and high_gain >= float(high_cap)) else "PASS"
    latest_at = str(entries[-1][1]) if entries else None
    morning = latest_at[11:19] if latest_at else None
    held_count = len(cycles)
    daily = etf.get("daily") or {}
    if daily.get("ma20_gap_pct") is not None:
        ma_actual = f"MA20 偏离 {daily['ma20_gap_pct']:+.2f}% · ATR20 {daily.get('atr20_pct') or '—'}%"
        ma_verdict = "PASS" if daily["ma20_gap_pct"] > 0 else "BLOCK"
    else:
        ma_actual = f"日线覆盖 {daily.get('coverage', 0)}/20（待补齐或见报告 daily_trend）"
        ma_verdict = "WATCH"
    return [
        row("系统性风险红灯", "红灯时全部禁买",
            f"{risk['state']}" + (f" · 上涨比 {risk['metrics'].get('up_ratio')}" if risk["metrics"].get("up_ratio") else ""),
            "BLOCK" if risk["state"] == "RED" else "PASS" if risk["state"] == "NORMAL" else "WATCH"),
        row("早盘 09:41:15 放行", "09:35 轮买单成交延迟至 09:41:15",
            f"最近报告 {morning or '—'}", "WATCH" if morning is None else "PASS" if morning >= "09:41:15" else "WATCH"),
        row("禁追高上限", f"当日 < {day_cap or '—'} 且最高 < {high_cap or '—'}（{regime or '档位未知'}）",
            f"当日 {pct(gain)} · 最高 {pct(high_gain)}", chase),
        row("MA20 趋势与 ATR20 过滤", "站上 MA20 且波动在带内", ma_actual, ma_verdict),
        row("同板块占席与席位容量", f"同板块无持仓且席位 < {cap or '—'}",
            ("该板块已有持仓/待买" if occupied else "该板块未占席") + f" · 席位 {held_count}/{cap or '—'}",
            "BLOCK" if occupied or (cap is not None and held_count >= cap) else "PASS"),
    ]
