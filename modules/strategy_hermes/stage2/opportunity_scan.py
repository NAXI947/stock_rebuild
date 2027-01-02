"""D5: Minute-level market opportunity scan over committed 018/041 batches.

Consumes only already-committed intraday breadth/board batches (no second market
poller and no Redis quote broadcast bus). Uses `ratchet_v22.trading_seconds` so
lunch break (11:30-13:00) is strictly excluded (11:05 -> 13:05 = 30 trading min).

Pure read/research output: never allocates capital or creates trading orders.
"""
from datetime import datetime, time, timedelta
from decimal import Decimal, InvalidOperation
import json
import os

from ..ledger import encode, fingerprint
from ..ratchet_v22 import trading_seconds
from ..simulator import CHINA, moment
from .discovery import etf_mapped_sectors, select_directions

WINDOW_MINUTES = (1, 3, 5)
SCAN_ENV = "HERMES_OPPORTUNITY_SCAN"
STATUS_NOT_COLLECTED = "NOT_COLLECTED"
STATUS_NOT_DETAILED = "NOT_DETAILED"
STATUS_WEAKENING = "WEAKENING"
STATUS_PENDING_EVIDENCE = "PENDING_EVIDENCE"


def opportunity_scan_enabled():
    """Feature flag: defaults off so legacy tests and mocks never run unexpected SQL."""
    return os.environ.get(SCAN_ENV, "off").strip().lower() in ("1", "true", "on", "yes")


def _dec(val):
    if val is None or val == "":
        return None
    try:
        d = Decimal(str(val))
        return d if d.is_finite() else None
    except (InvalidOperation, ValueError, TypeError):
        return None


def _median(values):
    clean = sorted(v for v in values if v is not None)
    if not clean:
        return None
    mid = len(clean) // 2
    return clean[mid] if len(clean) % 2 else (clean[mid - 1] + clean[mid]) / Decimal(2)


def trading_minutes_between(start_at, end_at):
    """Continuous trading minutes strictly excluding 11:30-13:00 lunch break."""
    a = moment(start_at) if isinstance(start_at, str) else start_at.astimezone(CHINA)
    b = moment(end_at) if isinstance(end_at, str) else end_at.astimezone(CHINA)
    if b <= a:
        return Decimal(0)
    return Decimal(trading_seconds(b) - trading_seconds(a)) / Decimal(60)


def _board_snapshot_from_rows(boards):
    """Normalize board dict keyed by sector_id (`kaipanla:xxxx`)."""
    out = {}
    for sid, row in (boards or {}).items():
        if not isinstance(row, dict):
            continue
        ret = _dec(row.get("return_ratio"))
        breadth = _dec(row.get("up_ratio"))
        if breadth is None and row.get("up_count") is not None and row.get("down_count") is not None:
            up, down = row.get("up_count"), row.get("down_count")
            total = (up or 0) + (down or 0)
            breadth = Decimal(up) / Decimal(total) if total > 0 else None
        out[sid] = {
            "sector_id": sid,
            "sector_name": row.get("sector_name"),
            "observed_at": row.get("observed_at"),
            "return_ratio": ret,
            "strength": _dec(row.get("strength")),
            "speed_ratio": _dec(row.get("speed_ratio")),
            "turnover_cny": _dec(row.get("turnover_cny")),
            "up_ratio": breadth,
            "member_count": row.get("member_count"),
            "net_inflow_cny": _dec(row.get("net_inflow_cny")),
            "fund_flow_status": "KNOWN" if _dec(row.get("net_inflow_cny")) is not None else "UNKNOWN",
            "rank": row.get("rank"),
        }
    return out


def _pick_historical_frame(history_frames, current_at, lookback_minutes):
    """Select the frame closest to `lookback_minutes` continuous trading minutes prior."""
    if not history_frames:
        return None, "NO_HISTORY"
    elapsed_since_open = trading_minutes_between(
        current_at.replace(hour=9, minute=30, second=0, microsecond=0),
        current_at,
    )
    if elapsed_since_open < Decimal(lookback_minutes):
        return None, f"INSUFFICIENT_OPEN_MINUTES_{lookback_minutes}M"
    target_ts = trading_seconds(current_at) - int(lookback_minutes) * 60
    cur_ts = trading_seconds(current_at)
    best = None
    best_gap = None
    for frame in history_frames:
        fat = moment(frame["source_at"]) if isinstance(frame["source_at"], str) else frame["source_at"].astimezone(CHINA)
        fts = trading_seconds(fat)
        if fts >= cur_ts:
            continue
        gap = abs(fts - target_ts)
        if gap <= 90 and (best_gap is None or gap < best_gap):
            best = frame
            best_gap = gap
    if best is None:
        return None, f"MISSING_FRAME_{lookback_minutes}M"
    return best, None


def compute_scan(
    *,
    ns,
    trade_date,
    source_minute,
    source_at,
    boards,
    history_frames=(),
    must_keep=(),
    active=(),
    tracked=(),
    mapping=None,
    prior_scan=None,
    research_capacity=12,
):
    """Build one immutable minute opportunity scan and incremental diff vs `prior_scan`."""
    cutoff = moment(source_at) if isinstance(source_at, str) else source_at.astimezone(CHINA)
    norm_boards = _board_snapshot_from_rows(boards)
    valid_returns = [b["return_ratio"] for b in norm_boards.values() if b["return_ratio"] is not None]
    median = _median(valid_returns)
    etf_mapped = etf_mapped_sectors(mapping) if mapping else frozenset()
    mapping_version = (mapping or {}).get("version") if isinstance(mapping, dict) else None

    # Formal discovery reuse (never overwrites formal round selection).
    formal_input = {
        sid: {
            "observed_at": b["observed_at"] or cutoff.isoformat(),
            "return_ratio": str(b["return_ratio"]) if b["return_ratio"] is not None else None,
            "strength": str(b["strength"]) if b["strength"] is not None else None,
        }
        for sid, b in norm_boards.items()
        if b["return_ratio"] is not None
    }
    formal_selected, formal_meta = select_directions(
        formal_input, list(active), list(tracked), cutoff, etf_mapped=etf_mapped if mapping else None
    )
    formal_set = set(formal_selected)
    must_keep_set = set(must_keep) | set(active) | set(tracked)

    # Resolve 1m / 3m / 5m historical frames strictly by trading minutes (lunch excluded).
    frames_by_win = {}
    window_gaps = {}
    for w in WINDOW_MINUTES:
        frame, gap = _pick_historical_frame(history_frames, cutoff, w)
        if frame is not None:
            f_boards = _board_snapshot_from_rows(frame.get("boards") or {})
            f_med = _median([x["return_ratio"] for x in f_boards.values() if x["return_ratio"] is not None])
            frames_by_win[w] = (f_boards, f_med, frame.get("source_at"))
        else:
            window_gaps[f"{w}m"] = gap

    all_sids = sorted(set(norm_boards) | must_keep_set)
    items_by_sid = {}
    slope_candidates = []
    must_keep_missing_quotes = []

    for sid in all_sids:
        b = norm_boards.get(sid)
        is_must = sid in must_keep_set
        is_formal = sid in formal_set
        has_etf = sid in etf_mapped
        reasons = []
        if is_must:
            reasons.append("MUST_KEEP")
        if is_formal:
            reasons.append("FORMAL_DISCOVERY")

        if b is None or b["return_ratio"] is None:
            if is_must:
                must_keep_missing_quotes.append(sid)
            items_by_sid[sid] = {
                "sector_id": sid,
                "category": "MUST_KEEP" if is_must else "OBSERVE",
                "reasons": reasons or ["QUOTE_MISSING"],
                "data_state": STATUS_NOT_COLLECTED,
                "has_etf_mapping": has_etf,
                "return_ratio": None,
                "excess_return": None,
                "deltas": {},
                "breadth_delta_3m": None,
                "fund_flow_status": "UNKNOWN",
                "net_inflow_cny": None,
                "evidence_at": cutoff.isoformat(),
                "window_gaps": dict(window_gaps) if window_gaps else {},
                "needs_backfill": is_must,
            }
            continue

        excess = (b["return_ratio"] - median) if median is not None else None
        deltas = {}
        breadth_delta_3m = None
        strength_delta_3m = None
        inflow_delta_3m = None
        for w in WINDOW_MINUTES:
            if w not in frames_by_win or excess is None:
                continue
            f_boards, f_med, _ = frames_by_win[w]
            fb = f_boards.get(sid)
            if fb is None or fb["return_ratio"] is None or f_med is None:
                continue
            old_excess = fb["return_ratio"] - f_med
            deltas[f"{w}m"] = str((excess - old_excess).quantize(Decimal("0.000001")))
            if w == 3:
                if (
                    b["up_ratio"] is not None
                    and fb["up_ratio"] is not None
                    and (b.get("member_count") is None or fb.get("member_count") is None or b["member_count"] == fb["member_count"])
                ):
                    breadth_delta_3m = b["up_ratio"] - fb["up_ratio"]
                if b["strength"] is not None and fb["strength"] is not None:
                    strength_delta_3m = b["strength"] - fb["strength"]
                if b["net_inflow_cny"] is not None and fb["net_inflow_cny"] is not None:
                    inflow_delta_3m = b["net_inflow_cny"] - fb["net_inflow_cny"]

        d3 = _dec(deltas.get("3m"))
        if breadth_delta_3m is not None:
            slope_basis = "BREADTH_3M"
            diffusion_ok = breadth_delta_3m > 0
        elif strength_delta_3m is not None:
            slope_basis = "STRENGTH_FLOW_3M"
            inflow_ok = (
                inflow_delta_3m is None
                or inflow_delta_3m >= 0
                or (b["net_inflow_cny"] is not None and b["net_inflow_cny"] > 0)
            )
            diffusion_ok = strength_delta_3m > 0 and inflow_ok
        else:
            slope_basis = None
            diffusion_ok = False
        slope_hit = d3 is not None and d3 > 0 and diffusion_ok
        pending_evidence = d3 is None or slope_basis is None
        data_state = (
            STATUS_WEAKENING
            if (d3 is not None and d3 < 0)
            else STATUS_PENDING_EVIDENCE
            if (not is_must and not is_formal and pending_evidence)
            else STATUS_NOT_DETAILED
        )
        if slope_hit and not is_must and not is_formal:
            slope_candidates.append((sid, d3, breadth_delta_3m if breadth_delta_3m is not None else strength_delta_3m))
            reasons.append("SLOPE_WATCH")
        elif is_must:
            data_state = "TRACKED" if d3 is None or d3 >= 0 else STATUS_WEAKENING

        items_by_sid[sid] = {
            "sector_id": sid,
            "sector_name": b.get("sector_name"),
            "category": "MUST_KEEP" if is_must else "FORMAL_DISCOVERY" if is_formal else "OBSERVE",
            "reasons": reasons,
            "data_state": data_state,
            "has_etf_mapping": has_etf,
            "return_ratio": str(b["return_ratio"]),
            "excess_return": str(excess) if excess is not None else None,
            "deltas": deltas,
            "up_ratio": str(b["up_ratio"]) if b["up_ratio"] is not None else None,
            "breadth_delta_3m": str(breadth_delta_3m) if breadth_delta_3m is not None else None,
            "strength_delta_3m": str(strength_delta_3m) if strength_delta_3m is not None else None,
            "inflow_delta_3m": str(inflow_delta_3m) if inflow_delta_3m is not None else None,
            "slope_basis": slope_basis,
            "fund_flow_status": b["fund_flow_status"],
            "net_inflow_cny": str(b["net_inflow_cny"]) if b["net_inflow_cny"] is not None else None,
            "rank": b.get("rank"),
            "evidence_at": b["observed_at"] or cutoff.isoformat(),
            "window_gaps": dict(window_gaps) if window_gaps else {},
            "needs_backfill": False,
        }

    # Assign remaining research capacity to positive 3m-excess + improving breadth directions.
    slope_candidates.sort(key=lambda row: (-row[1], row[0]))
    reserved_used = sum(1 for item in items_by_sid.values() if item["category"] in ("MUST_KEEP", "FORMAL_DISCOVERY"))
    watch_cap = max(0, int(research_capacity) - reserved_used)
    for sid, _d3, _bd in slope_candidates[:watch_cap]:
        items_by_sid[sid]["category"] = "SLOPE_WATCH"
        items_by_sid[sid]["data_state"] = STATUS_NOT_DETAILED

    # Guarantee 0 omission of MUST_KEEP.
    missing_must = [sid for sid in must_keep_set if sid not in items_by_sid]
    assert not missing_must, f"MUST_KEEP omitted: {missing_must}"

    items = [items_by_sid[sid] for sid in sorted(items_by_sid)]
    # Incremental diff vs prior committed scan.
    prior_map = {row["sector_id"]: row for row in (prior_scan or {}).get("items", ())} if prior_scan else {}
    diff = {"NEW": [], "WARMING": [], "WEAKENING": [], "STALE": []}
    for item in items:
        sid = item["sector_id"]
        old = prior_map.get(sid)
        if item["category"] in ("MUST_KEEP", "FORMAL_DISCOVERY", "SLOPE_WATCH"):
            if old is None or old.get("category") == "OBSERVE":
                diff["NEW"].append(sid)
            elif item["data_state"] == STATUS_NOT_COLLECTED:
                diff["STALE"].append(sid)
            else:
                d_new = _dec(item.get("excess_return"))
                d_old = _dec(old.get("excess_return"))
                if d_new is not None and d_old is not None:
                    if d_new > d_old:
                        diff["WARMING"].append(sid)
                    elif d_new < d_old:
                        diff["WEAKENING"].append(sid)
        elif old is not None and old.get("category") in ("FORMAL_DISCOVERY", "SLOPE_WATCH"):
            diff["WEAKENING"].append(sid)

    content_digest = fingerprint(
        {
            "minute": source_minute,
            "mapping_version": mapping_version,
            "median": str(median) if median is not None else None,
            "items": [
                (i["sector_id"], i["category"], i["data_state"], i["return_ratio"], i["deltas"], i.get("slope_basis"), i["fund_flow_status"])
                for i in items
            ],
        }
    )
    scan_id = f"scan-{trade_date}-{source_minute.replace(':', '')}-{content_digest[:12]}"
    slope_basis_counts = {}
    for i in items:
        basis = i.get("slope_basis")
        if basis:
            slope_basis_counts[basis] = slope_basis_counts.get(basis, 0) + 1
    coverage = {
        "boards_total": len(norm_boards),
        "boards_with_return": len(valid_returns),
        "must_keep_total": len(must_keep_set),
        "must_keep_omitted": 0,
        "must_keep_missing_quotes": sorted(must_keep_missing_quotes),
        "slope_watch_count": sum(1 for i in items if i["category"] == "SLOPE_WATCH"),
        "slope_basis_counts": slope_basis_counts,
        "not_collected_count": sum(1 for i in items if i["data_state"] == STATUS_NOT_COLLECTED),
        "not_detailed_count": sum(1 for i in items if i["data_state"] == STATUS_NOT_DETAILED),
        "weakening_count": sum(1 for i in items if i["data_state"] == STATUS_WEAKENING),
        "window_gaps": window_gaps,
        "formal_discovery_meta": {
            "analyzed_count": formal_meta.get("analyzed_count"),
            "market_median_return": formal_meta.get("market_median_return"),
        },
    }
    return {
        "ns": ns,
        "scan_id": scan_id,
        "trade_date": trade_date,
        "source_minute": source_minute,
        "source_at": cutoff.isoformat(),
        "content_digest": content_digest,
        "mapping_version": mapping_version,
        "market_median_return": str(median) if median is not None else None,
        "coverage": coverage,
        "items": items,
        "diff_summary": diff,
    }


def save_scan(conn, scan):
    """Idempotently persist one scan; supplier revision at same minute yields a new scan_id."""
    dup = conn.execute(
        """SELECT scan_id FROM opportunity_scans
           WHERE ns=%s AND trade_date=%s AND source_minute=%s AND content_digest=%s
           LIMIT 1""",
        (scan["ns"], scan["trade_date"], scan["source_minute"], scan["content_digest"]),
    ).fetchone()
    if dup:
        return {"scan_id": dup[0], "inserted": False}
    conn.execute(
        """INSERT INTO opportunity_scans
           (ns, scan_id, trade_date, source_minute, source_at, content_digest,
            mapping_version, market_median_return, coverage, items, diff_summary)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
           ON CONFLICT (ns, scan_id) DO NOTHING""",
        (
            scan["ns"],
            scan["scan_id"],
            scan["trade_date"],
            scan["source_minute"],
            scan["source_at"],
            scan["content_digest"],
            scan["mapping_version"],
            scan["market_median_return"],
            encode(scan["coverage"]),
            encode(scan["items"]),
            encode(scan["diff_summary"]),
        ),
    )
    return {"scan_id": scan["scan_id"], "inserted": True}


def latest_scan(conn, ns, trade_date, *, as_of=None, committed=False):
    if as_of is not None:
        cutoff = moment(as_of) if isinstance(as_of, str) else as_of.astimezone(CHINA)
        row = conn.execute(
            """SELECT scan_id, trade_date::text, source_minute, source_at, content_digest,
                      mapping_version, market_median_return, coverage, items, diff_summary
               FROM opportunity_scans
               WHERE ns=%s AND trade_date=%s AND source_at <= %s AND (NOT %s OR created_at <= %s)
               ORDER BY source_minute DESC, source_at DESC, created_at DESC
               LIMIT 1""",
            (ns, trade_date, cutoff, committed, cutoff),
        ).fetchone()
    else:
        row = conn.execute(
            """SELECT scan_id, trade_date::text, source_minute, source_at, content_digest,
                      mapping_version, market_median_return, coverage, items, diff_summary
               FROM opportunity_scans
               WHERE ns=%s AND trade_date=%s
               ORDER BY source_minute DESC, source_at DESC, created_at DESC
               LIMIT 1""",
            (ns, trade_date),
        ).fetchone()
    if row is None:
        return None
    dec = lambda v: json.loads(v) if isinstance(v, (str, bytes)) else v
    return {
        "scan_id": row[0],
        "trade_date": row[1],
        "source_minute": row[2],
        "source_at": row[3].astimezone(CHINA).isoformat(),
        "content_digest": row[4],
        "mapping_version": row[5],
        "market_median_return": row[6],
        "coverage": dec(row[7]),
        "items": dec(row[8]),
        "diff_summary": dec(row[9]),
    }


def read_committed_minute_boards(conn, trade_date, *, max_minutes=10, cutoff=None):
    """Extract bounded minute board frames strictly from committed 041 batches up to cutoff."""
    start = datetime.fromisoformat(trade_date + "T00:00:00+08:00")
    day_end = start + timedelta(days=1)
    max_rows = max(80, int(max_minutes) * 8)
    cutoff_dt = None
    cutoff_minute = None
    if cutoff is not None:
        cutoff_dt = moment(cutoff) if isinstance(cutoff, str) else cutoff.astimezone(CHINA)
        upper = min(day_end, cutoff_dt + timedelta(microseconds=1))
        cutoff_minute = cutoff_dt.strftime("%H:%M")
        rows = conn.execute(
            """SELECT batch_id, scope, body, collected_at
               FROM supplier_market_batches
               WHERE provider='kaipanla' AND endpoint='041'
                 AND collected_at >= %s AND collected_at < %s
                 AND scope->>'purpose' = 'intraday-boards'
                 AND scope->>'trade_date' = %s
                 AND scope->>'minute' <= %s
               ORDER BY collected_at DESC, batch_id DESC
               LIMIT %s""",
            (start, upper, trade_date, cutoff_minute, max_rows),
        ).fetchall()
    else:
        rows = conn.execute(
            """SELECT batch_id, scope, body, collected_at
               FROM supplier_market_batches
               WHERE provider='kaipanla' AND endpoint='041'
                 AND collected_at >= %s AND collected_at < %s
                 AND scope->>'purpose' = 'intraday-boards'
                 AND scope->>'trade_date' = %s
               ORDER BY collected_at DESC, batch_id DESC
               LIMIT %s""",
            (start, day_end, trade_date, max_rows),
        ).fetchall()
    by_min = {}
    for _batch, scope_raw, body_raw, collected in reversed(rows):
        collected_cn = collected.astimezone(CHINA)
        if cutoff_dt is not None and collected_cn > cutoff_dt:
            continue
        scope = json.loads(scope_raw) if isinstance(scope_raw, str) else scope_raw
        body = json.loads(body_raw) if isinstance(body_raw, str) else body_raw
        minute = scope.get("minute")
        if not minute or (cutoff_minute is not None and minute > cutoff_minute):
            continue
        frame = by_min.setdefault(minute, {"minute": minute, "source_at": collected_cn, "boards": {}})
        frame["source_at"] = max(frame["source_at"], collected_cn)
        for row in (body.get("rows") or ()):
            if not isinstance(row, list) or len(row) < 4:
                continue
            sid = "kaipanla:" + str(row[0])
            ret_raw = _dec(row[3])
            speed_raw = _dec(row[4]) if len(row) > 4 else None
            frame["boards"][sid] = {
                "sector_id": sid,
                "sector_name": row[1] if len(row) > 1 else None,
                "observed_at": frame["source_at"].isoformat(),
                # 041 always reports percentage points, including moves within +/-0.5%.
                "return_ratio": ret_raw / Decimal(100) if ret_raw is not None else None,
                "strength": _dec(row[2]) if len(row) > 2 else None,
                "speed_ratio": speed_raw / Decimal(100) if speed_raw is not None else None,
                "turnover_cny": _dec(row[5]) if len(row) > 5 else None,
                "net_inflow_cny": _dec(row[6]) if len(row) > 6 else None,
            }
    minutes = sorted(by_min)[-max_minutes:]
    return [by_min[m] for m in minutes]


def run_minute_opportunity_scan(ledger, trade_date, now):
    """Build and save one minute opportunity scan from committed 041 batches."""
    if not hasattr(ledger, "_connect"):
        return None
    cutoff = moment(now) if isinstance(now, str) else now.astimezone(CHINA)
    with ledger._connect() as conn:
        exists = conn.execute("SELECT to_regclass('opportunity_scans')").fetchone()
        if not exists or not exists[0]:
            return {"state": "UNAVAILABLE"}
        frames = read_committed_minute_boards(conn, trade_date, max_minutes=10, cutoff=cutoff)
        if not frames:
            return {"state": "NO_BOARDS"}
        current, history = frames[-1], frames[:-1]
        prior = latest_scan(conn, ledger.ns, trade_date, as_of=cutoff)
        active = []
        if (conn.execute("SELECT to_regclass('rotation')").fetchone() or [None])[0]:
            for sid, body_raw in conn.execute(
                "SELECT sector_id, body FROM rotation WHERE ns=%s ORDER BY sector_id",
                (ledger.ns,),
            ).fetchall():
                body = json.loads(body_raw) if isinstance(body_raw, (str, bytes)) else (body_raw or {})
                if isinstance(body, dict) and body.get("member"):
                    active.append(sid)
        tracked, must_keep = set(), set(active)
        if (conn.execute("SELECT to_regclass('v22_accounts')").fetchone() or [None])[0]:
            acct_row = conn.execute("SELECT body FROM v22_accounts WHERE ns=%s", (ledger.ns,)).fetchone()
            if acct_row and acct_row[0]:
                state = json.loads(acct_row[0]) if isinstance(acct_row[0], (str, bytes)) else acct_row[0]
                for pos in (state.get("positions") or {}).values():
                    sid = pos.get("sector")
                    if isinstance(sid, str) and sid:
                        tracked.add(sid)
                        must_keep.add(sid)
                for order in (state.get("orders") or ()):
                    if order.get("state") != "PENDING":
                        continue
                    sid = (order.get("candidate") or {}).get("sector")
                    if not sid and order.get("etf") in (state.get("positions") or {}):
                        sid = state["positions"][order["etf"]].get("sector")
                    if isinstance(sid, str) and sid:
                        tracked.add(sid)
                        must_keep.add(sid)
        mapping = None
        if (conn.execute("SELECT to_regclass('maintained_mappings')").fetchone() or [None])[0]:
            mm_row = conn.execute(
                """SELECT body FROM maintained_mappings
                   WHERE ns=%s AND available_at <= %s
                   ORDER BY available_at DESC, version DESC LIMIT 1""",
                (ledger.ns, cutoff),
            ).fetchone()
            if mm_row and mm_row[0]:
                mapping = json.loads(mm_row[0]) if isinstance(mm_row[0], (str, bytes)) else mm_row[0]
        scan = compute_scan(
            ns=ledger.ns,
            trade_date=trade_date,
            source_minute=current["minute"],
            source_at=current["source_at"],
            boards=current["boards"],
            history_frames=history,
            must_keep=sorted(must_keep),
            active=active,
            tracked=sorted(tracked),
            mapping=mapping,
            prior_scan=prior,
        )
        with conn.transaction():
            saved = save_scan(conn, scan)
    return {
        "state": "SAVED" if saved["inserted"] else "DUPLICATE",
        "scan_id": saved["scan_id"],
        "source_minute": current["minute"],
        "slope_watch_count": scan["coverage"]["slope_watch_count"],
        "must_keep_omitted": scan["coverage"]["must_keep_omitted"],
    }
