"""Read-only API queries for /api/v2/workspace/stock-penetration/* (zero external calls)."""
from collections import defaultdict
from datetime import date, datetime
from decimal import Decimal
import json
from urllib.parse import parse_qs

from modules.strategy_hermes.simulator import CHINA, moment

from . import PenetrationSwitches, TRACKS
from .metrics import (
    _str_dec,
    _summarize_values,
    compute_bucket_metrics,
    compute_paired_comparisons,
    group_red_light_by_revision,
)


def _dec_str(val):
    return None if val is None else format(Decimal(str(val)), "f")


def _ts_str(val):
    if val is None:
        return None
    if isinstance(val, datetime):
        return val.astimezone(CHINA).isoformat()
    return str(val)


def _date_str(val):
    if val is None:
        return None
    return val.isoformat() if isinstance(val, date) else str(val)


def _json(val):
    if val is None:
        return None
    if isinstance(val, (str, bytes)):
        return json.loads(val, parse_float=str)
    return val


def _table_ready(conn):
    return conn.execute("SELECT to_regclass('stk_pen_runs')").fetchone()[0] is not None


def _parse_params(query_string, allowed):
    params = parse_qs(query_string or "", keep_blank_values=False, max_num_fields=16)
    unknown = set(params) - set(allowed)
    if unknown:
        raise ValueError(f"unsupported query parameter: {sorted(unknown)[0]}")
    out = {}
    for k, vals in params.items():
        if len(vals) != 1:
            raise ValueError(f"duplicate query parameter: {k}")
        out[k] = vals[0]
    if "trade_date" in out:
        date.fromisoformat(out["trade_date"])
    if "start" in out:
        date.fromisoformat(out["start"])
    if "end" in out:
        date.fromisoformat(out["end"])
    if "mode" in out and out["mode"] not in ("FORWARD", "REPLAY"):
        raise ValueError("invalid mode")
    if "as_of" in out:
        moment(out["as_of"])
    if "limit" in out:
        lim = int(out["limit"])
        if not 1 <= lim <= 200:
            raise ValueError("limit out of bounds")
        out["limit"] = lim
    if "cursor" in out:
        out["cursor"] = int(out["cursor"])
    return out


def read_runs(ledger, query_string=""):
    params = _parse_params(
        query_string,
        {"trade_date", "start", "end", "mode", "strategy_version", "account_revision", "as_of", "cursor", "limit"},
    )
    limit = params.get("limit", 50)
    where = ["r.ns = %s"]
    args = [ledger.ns]
    if "trade_date" in params:
        where.append("r.trade_date = %s::date")
        args.append(params["trade_date"])
    if "start" in params:
        where.append("r.trade_date >= %s::date")
        args.append(params["start"])
    if "end" in params:
        where.append("r.trade_date <= %s::date")
        args.append(params["end"])
    if "mode" in params:
        where.append("r.mode = %s")
        args.append(params["mode"])
    if "strategy_version" in params:
        where.append("r.strategy_version = %s")
        args.append(params["strategy_version"])
    if "account_revision" in params:
        where.append("r.account_revision = %s")
        args.append(params["account_revision"])
    if "cursor" in params:
        where.append("r.id < %s")
        args.append(params["cursor"])

    with ledger._connect() as conn:
        if not _table_ready(conn):
            return {"status": "NOT_ENABLED", "items": [], "next_cursor": None}
        rows = conn.execute(
            f"""SELECT r.id, r.report_id, r.etf, r.strategy_version, r.mode, r.trade_date, r.slot,
                       r.account_revision, r.index_code, r.weight_as_of, r.is_primary, r.sample_quality,
                       r.expected_count, r.checked_count, r.eligible_count, r.priced_weight_ratio,
                       r.status, r.error_code
                FROM stk_pen_runs r
                WHERE {' AND '.join(where)}
                ORDER BY r.id DESC
                LIMIT %s""",
            (*args, limit + 1),
        ).fetchall()
        has_more = len(rows) > limit
        rows = rows[:limit]
        run_ids = [r[0] for r in rows]
        sectors_by_run = {}
        picks_by_run = {}
        if run_ids:
            for rid, sid, phase, is_p, rsn in conn.execute(
                "SELECT run_id, sector_id, phase, is_primary, reason FROM stk_pen_signals WHERE ns=%s AND run_id=ANY(%s) ORDER BY sector_id",
                (ledger.ns, run_ids),
            ).fetchall():
                sectors_by_run.setdefault(rid, []).append(
                    {"sector_id": sid, "phase": phase, "is_primary": is_p, "reason": rsn}
                )
            for rid, track, sym, r2_sym, e_id, emp_rsn in conn.execute(
                "SELECT run_id, track, symbol, r2_symbol, entry_id, empty_reason FROM stk_pen_picks WHERE ns=%s AND run_id=ANY(%s)",
                (ledger.ns, run_ids),
            ).fetchall():
                picks_by_run.setdefault(rid, {})[track] = {
                    "symbol": sym, "r2_symbol": r2_sym, "entry_id": e_id, "empty_reason": emp_rsn,
                }

    items = []
    for r in rows:
        rid = r[0]
        sigs = sectors_by_run.get(rid, [])
        items.append({
            "id": rid,
            "report_id": r[1],
            "etf": r[2],
            "strategy_version": r[3],
            "mode": r[4],
            "trade_date": _date_str(r[5]),
            "slot": r[6],
            "account_revision": r[7],
            "index_code": r[8],
            "weight_as_of": _date_str(r[9]),
            "is_primary": r[10],
            "sample_quality": r[11],
            "expected_count": r[12],
            "checked_count": r[13],
            "eligible_count": r[14],
            "priced_weight_ratio": _dec_str(r[15]),
            "status": r[16],
            "error_code": r[17],
            "sectors": [s["sector_id"] for s in sigs],
            "ready_signals": sum(1 for s in sigs if s["is_primary"]),
            "picks": picks_by_run.get(rid, {}),
        })
    return {
        "status": "OK",
        "items": items,
        "next_cursor": items[-1]["id"] if has_more and items else None,
    }


def read_run_detail(ledger, run_id, query_string=""):
    _parse_params(query_string, {"as_of"})
    with ledger._connect() as conn:
        if not _table_ready(conn):
            return None
        row = conn.execute(
            """SELECT r.id, r.report_fk, r.report_id, r.etf, r.strategy_version, r.mode,
                      r.trade_date, r.slot, r.account_revision, r.revision_ref, r.mapping_version,
                      r.index_code, r.weight_as_of, r.calendar_version, r.etf_frozen_quote,
                      r.etf_quote_ref, r.parameters, r.input_hash, r.is_primary, r.sample_quality,
                      r.expected_count, r.checked_count, r.eligible_count, r.priced_weight_ratio,
                      r.status, r.error_code, r.details,
                      rep.planned_at, rep.reported_at, rep.job_updated_at, rep.cutoff,
                      rep.first_seen_at, rep.ranked_at, rep.deadline_at
               FROM stk_pen_runs r
               JOIN stk_pen_reports rep ON rep.ns = r.ns AND rep.id = r.report_fk
               WHERE r.ns = %s AND r.id = %s""",
            (ledger.ns, run_id),
        ).fetchone()
        if row is None:
            return None
        signals = conn.execute(
            """SELECT id, sector_id, phase, selected, product_admitted, entry_allowed, eligibility,
                      queued, raw_priority, priority, demotion, warning, evidence_key, reuse_ref,
                      is_primary, reason, source_ref
               FROM stk_pen_signals WHERE ns=%s AND run_id=%s ORDER BY sector_id""",
            (ledger.ns, run_id),
        ).fetchall()
        candidates = conn.execute(
            """SELECT stock_code, board_type, weight_rank, weight, weight_as_of, frozen_quote,
                      adv5, eligible, primary_filter_reason, filter_reasons, g, relative_gain,
                      w_score, r_score, pen, r_adj, v_score, d_score, vwap, q_score, e_score,
                      l_score, f_score, pure_rank, fused_rank, tags
               FROM stk_pen_candidates WHERE ns=%s AND run_id=%s ORDER BY weight_rank""",
            (ledger.ns, run_id),
        ).fetchall()
        memberships = conn.execute(
            "SELECT signal_id, stock_code, membership, member_version FROM stk_pen_memberships WHERE ns=%s AND run_id=%s",
            (ledger.ns, run_id),
        ).fetchall()
        sig_id_to_sector = {s[0]: s[1] for s in signals}
        mem_by_stock = {}
        for sig_id, code, mem, mver in memberships:
            mem_by_stock.setdefault(code, {})[sig_id_to_sector.get(sig_id, str(sig_id))] = mem

        gates = conn.execute(
            """SELECT scope_key, layer, account_revision, stage_status, raw_code, reason_group,
                      regime, sys_risk, event_at, observed_at, source_ref
               FROM stk_pen_gates WHERE ns=%s AND run_id=%s ORDER BY layer, scope_key, id""",
            (ledger.ns, run_id),
        ).fetchall()
        picks = conn.execute(
            "SELECT id, track, symbol, rank, r2_symbol, window_id, entry_id, empty_reason FROM stk_pen_picks WHERE ns=%s AND run_id=%s ORDER BY track",
            (ledger.ns, run_id),
        ).fetchall()
        entries = conn.execute(
            """SELECT id, window_id, symbol, purpose, asset_type, sample_qty, quote_ref, depth_ref,
                      quote_source_at, book_source_at, source_at, received_at, decision_at,
                      ask1, ask_qty, bid1, live_last, frozen_last, status, reason, aux_codes,
                      entry_price, roundtrip_bps, signal_delay_ms, ranking_ms, sampling_ms,
                      delay_bps, spread_cost_bps, slippage_bps
               FROM stk_pen_entries WHERE ns=%s AND run_id=%s ORDER BY window_id, symbol""",
            (ledger.ns, run_id),
        ).fetchall()
        obs_ids = sorted({oid for e in entries for oid in (e[6], e[7]) if oid is not None})
        obs_map = {}
        if obs_ids:
            for oid, bid, ds, sym, sat, rat, aat, prov, unit, mult, qual, payload in conn.execute(
                """SELECT id, batch_id, dataset, symbol, source_at, received_at, available_at,
                          provider, unit, lot_multiplier, quality, payload
                   FROM stk_pen_observations WHERE ns=%s AND id=ANY(%s)""",
                (ledger.ns, obs_ids),
            ).fetchall():
                obs_map[oid] = {
                    "id": oid, "batch_id": bid, "dataset": ds, "symbol": sym,
                    "source_at": _ts_str(sat), "received_at": _ts_str(rat), "available_at": _ts_str(aat),
                    "provider": prov, "unit": unit, "lot_multiplier": mult, "quality": qual,
                    "payload": _json(payload),
                }
        fallbacks = conn.execute(
            """SELECT track, trigger_entry_id, trigger_reason, activated_at, r2_symbol,
                      etf_symbol, window_id, r2_entry_id, paired_etf_entry_id, status
               FROM stk_pen_fallbacks WHERE ns=%s AND run_id=%s ORDER BY track""",
            (ledger.ns, run_id),
        ).fetchall()

    return {
        "id": row[0],
        "report_fk": row[1],
        "report_id": row[2],
        "etf": row[3],
        "strategy_version": row[4],
        "mode": row[5],
        "trade_date": _date_str(row[6]),
        "slot": row[7],
        "account_revision": row[8],
        "revision_ref": _json(row[9]),
        "mapping_version": row[10],
        "index_code": row[11],
        "weight_as_of": _date_str(row[12]),
        "calendar_version": row[13],
        "etf_frozen_quote": _json(row[14]),
        "etf_quote_ref": row[15],
        "parameters": _json(row[16]),
        "input_hash": row[17],
        "is_primary": row[18],
        "sample_quality": row[19],
        "expected_count": row[20],
        "checked_count": row[21],
        "eligible_count": row[22],
        "priced_weight_ratio": _dec_str(row[23]),
        "status": row[24],
        "error_code": row[25],
        "details": _json(row[26]),
        "clocks": {
            "planned_at": _ts_str(row[27]),
            "reported_at": _ts_str(row[28]),
            "job_updated_at": _ts_str(row[29]),
            "cutoff": _ts_str(row[30]),
            "first_seen_at": _ts_str(row[31]),
            "ranked_at": _ts_str(row[32]),
            "deadline_at": _ts_str(row[33]),
        },
        "signals": [
            {
                "id": s[0], "sector_id": s[1], "phase": s[2], "selected": s[3],
                "product_admitted": s[4], "entry_allowed": s[5], "eligibility": s[6],
                "queued": s[7], "raw_priority": s[8], "priority": s[9],
                "demotion": s[10], "warning": s[11], "evidence_key": s[12],
                "reuse_ref": s[13], "is_primary": s[14], "reason": s[15], "source_ref": _json(s[16]),
            }
            for s in signals
        ],
        "candidates": [
            {
                "stock_code": c[0], "board_type": c[1], "weight_rank": c[2],
                "weight": _dec_str(c[3]), "weight_as_of": _date_str(c[4]),
                "frozen_quote": _json(c[5]), "adv5": _dec_str(c[6]),
                "eligible": c[7], "primary_filter_reason": c[8],
                "filter_reasons": _json(c[9]) or [],
                "g": _dec_str(c[10]), "relative_gain": _dec_str(c[11]),
                "w_score": _dec_str(c[12]), "r_score": _dec_str(c[13]),
                "pen": _dec_str(c[14]), "r_adj": _dec_str(c[15]),
                "v_score": _dec_str(c[16]), "d_score": _dec_str(c[17]),
                "vwap": _dec_str(c[18]), "q_score": _dec_str(c[19]),
                "e_score": _dec_str(c[20]), "l_score": _dec_str(c[21]),
                "f_score": _dec_str(c[22]), "pure_rank": c[23], "fused_rank": c[24],
                "tags": _json(c[25]) or [],
                "memberships": mem_by_stock.get(c[0], {}),
            }
            for c in candidates
        ],
        "gates": [
            {
                "scope_key": g[0], "layer": g[1], "account_revision": g[2],
                "stage_status": g[3], "raw_code": g[4], "reason_group": g[5],
                "regime": g[6], "sys_risk": g[7], "event_at": _ts_str(g[8]),
                "observed_at": _ts_str(g[9]), "source_ref": _json(g[10]),
            }
            for g in gates
        ],
        "picks": [
            {
                "id": p[0], "track": p[1], "symbol": p[2], "rank": p[3],
                "r2_symbol": p[4], "window_id": p[5], "entry_id": p[6], "empty_reason": p[7],
            }
            for p in picks
        ],
        "entries": [
            {
                "id": e[0], "window_id": e[1], "symbol": e[2], "purpose": e[3],
                "asset_type": e[4], "sample_qty": e[5],
                "quote_obs": obs_map.get(e[6]), "depth_obs": obs_map.get(e[7]),
                "quote_source_at": _ts_str(e[8]), "book_source_at": _ts_str(e[9]),
                "source_at": _ts_str(e[10]), "received_at": _ts_str(e[11]), "decision_at": _ts_str(e[12]),
                "ask1": _dec_str(e[13]), "ask_qty": e[14], "bid1": _dec_str(e[15]),
                "live_last": _dec_str(e[16]), "frozen_last": _dec_str(e[17]),
                "status": e[18], "reason": e[19], "aux_codes": _json(e[20]) or [],
                "entry_price": _dec_str(e[21]), "roundtrip_bps": _dec_str(e[22]),
                "signal_delay_ms": e[23], "ranking_ms": e[24], "sampling_ms": e[25],
                "delay_bps": _dec_str(e[26]), "spread_cost_bps": _dec_str(e[27]), "slippage_bps": _dec_str(e[28]),
            }
            for e in entries
        ],
        "fallbacks": [
            {
                "track": f[0], "trigger_entry_id": f[1], "trigger_reason": f[2],
                "activated_at": _ts_str(f[3]), "r2_symbol": f[4], "etf_symbol": f[5],
                "window_id": f[6], "r2_entry_id": f[7], "paired_etf_entry_id": f[8], "status": f[9],
            }
            for f in fallbacks
        ],
    }


def read_coverage(ledger, query_string=""):
    params = _parse_params(query_string, {"trade_date", "start", "end", "mode", "strategy_version", "as_of"})
    from modules.strategy_hermes import module_policies as mp
    switches = PenetrationSwitches(**mp.read_config(ledger,mp.PEN)) if mp.managed(ledger) else PenetrationSwitches.from_env()
    where_r = ["ns = %s"]
    args = [ledger.ns]
    if "trade_date" in params:
        where_r.append("trade_date = %s::date")
        args.append(params["trade_date"])
    if "start" in params:
        where_r.append("trade_date >= %s::date")
        args.append(params["start"])
    if "end" in params:
        where_r.append("trade_date <= %s::date")
        args.append(params["end"])
    if "mode" in params:
        where_r.append("mode = %s")
        args.append(params["mode"])
    if "strategy_version" in params:
        where_r.append("strategy_version = %s")
        args.append(params["strategy_version"])

    with ledger._connect() as conn:
        if not _table_ready(conn):
            return {"status": "NOT_ENABLED", "switches": switches.as_dict(), "direct_supplier_requests": 0}
        rep_cnt = conn.execute(
            f"SELECT count(*), count(*) FILTER (WHERE status='LOCKED'), count(*) FILTER (WHERE status='ISOLATED') FROM stk_pen_reports WHERE {' AND '.join(where_r)}",
            tuple(args),
        ).fetchone()
        run_cnt = conn.execute(
            f"""SELECT count(*),
                       count(*) FILTER (WHERE is_primary),
                       count(*) FILTER (WHERE status='RANKED'),
                       count(*) FILTER (WHERE status='DIAGNOSTIC_ONLY'),
                       count(*) FILTER (WHERE status='ISOLATED'),
                       count(*) FILTER (WHERE status='NOT_READY')
                FROM stk_pen_runs WHERE {' AND '.join(where_r)}""",
            tuple(args),
        ).fetchone()
        sig_cnt = conn.execute(
            f"""SELECT count(*), count(*) FILTER (WHERE s.is_primary)
                FROM stk_pen_signals s JOIN stk_pen_runs r ON r.ns=s.ns AND r.id=s.run_id
                WHERE {' AND '.join('r.' + w for w in where_r)}""",
            tuple(args),
        ).fetchone()
        reason_rows = conn.execute(
            f"""SELECT e.status, e.reason, count(*)
                FROM stk_pen_entries e JOIN stk_pen_runs r ON r.ns=e.ns AND r.id=e.run_id
                WHERE {' AND '.join('r.' + w for w in where_r)}
                GROUP BY e.status, e.reason ORDER BY count(*) DESC""",
            tuple(args),
        ).fetchall()
        r2_rows = conn.execute(
            f"""SELECT f.status, count(*)
                FROM stk_pen_fallbacks f JOIN stk_pen_runs r ON r.ns=f.ns AND r.id=f.run_id
                WHERE {' AND '.join('r.' + w for w in where_r)}
                GROUP BY f.status""",
            tuple(args),
        ).fetchall()
        outbox_rows = conn.execute(
            "SELECT state, count(*), max(delivered_at) FROM stk_pen_outbox WHERE ns=%s GROUP BY state",
            (ledger.ns,),
        ).fetchall()
        status_cov_rows = conn.execute(
            f"""WITH days AS (SELECT DISTINCT trade_date FROM stk_pen_reports WHERE {' AND '.join(where_r)}),
                latest AS (SELECT DISTINCT ON (s.trade_date, s.source) s.source,s.completeness
                    FROM stk_pen_status_observations s JOIN days USING(trade_date)
                    WHERE s.ns=%s AND s.status_type='COVERAGE' AND s.symbol='*'
                    ORDER BY s.trade_date,s.source,s.available_at DESC,s.revision DESC,s.id DESC)
                SELECT source,completeness,count(*),(SELECT count(*) FROM days)
                FROM latest GROUP BY source,completeness""",
            (*args, ledger.ns),
        ).fetchall()

    r2_map = {st: cnt for st, cnt in r2_rows}
    r2_triggered = sum(r2_map.values())
    r2_settled = r2_map.get("SETTLED", 0)
    r2_late = r2_map.get("LATE", 0)
    outbox_map = {st: {"count": cnt, "last_delivered_at": _ts_str(ts)} for st, cnt, ts in outbox_rows}
    cov_summary = [{"source": src, "completeness": comp, "batches": cnt} for src, comp, cnt, total in status_cov_rows]
    day_count = status_cov_rows[0][3] if status_cov_rows else 0
    daily_st_ok = any(x["source"] == "tushare:stock_st" and x["completeness"] == "COMPLETE" and x["batches"] == day_count for x in cov_summary)
    daily_sus_ok = any(x["source"] == "tushare:suspend_d" and x["completeness"] == "COMPLETE" and x["batches"] == day_count for x in cov_summary)
    intraday_ok = any(x["source"].startswith("intraday:") and x["completeness"] == "COMPLETE" and x["batches"] == day_count for x in cov_summary)

    return {
        "status": "OK",
        "switches": switches.as_dict(),
        "direct_supplier_requests": 0,
        "funnel": {
            "reports_total": rep_cnt[0],
            "reports_locked": rep_cnt[1],
            "reports_isolated": rep_cnt[2],
            "signals_total": sig_cnt[0],
            "signals_ready": sig_cnt[1],
            "runs_total": run_cnt[0],
            "runs_primary": run_cnt[1],
            "runs_ranked": run_cnt[2],
            "runs_diagnostic_only": run_cnt[3],
            "runs_isolated": run_cnt[4],
            "runs_not_ready": run_cnt[5],
        },
        "status_source_gate": {
            "daily_st_complete": daily_st_ok,
            "daily_suspend_complete": daily_sus_ok,
            "intraday_halt_complete": intraday_ok,
            "intraday_halt_ignored": True,
            "gate_passed": daily_st_ok and daily_sus_ok,
            "observations": cov_summary,
        },
        "entry_reasons": [{"status": st, "reason": rsn, "count": cnt} for st, rsn, cnt in reason_rows],
        "r2": {
            "triggered": r2_triggered,
            "settled": r2_settled,
            "late": r2_late,
            "no_r2": r2_map.get("NO_R2", 0),
            "completion_rate": _str_dec(Decimal(r2_settled) / Decimal(r2_triggered), "0.000001") if r2_triggered else None,
            "late_rate": _str_dec(Decimal(r2_late) / Decimal(r2_triggered), "0.000001") if r2_triggered else None,
        },
        "outbox": outbox_map,
    }


def read_metrics(ledger, query_string=""):
    params = _parse_params(
        query_string,
        {"trade_date", "start", "end", "mode", "strategy_version", "account_revision", "as_of"},
    )
    from modules.strategy_hermes import module_policies as mp
    switches = PenetrationSwitches(**mp.read_config(ledger,mp.PEN)) if mp.managed(ledger) else PenetrationSwitches.from_env()
    cutoff = moment(params["as_of"]) if "as_of" in params else datetime.now(CHINA)
    where = ["r.ns = %s", "r.is_primary = true", """EXISTS (SELECT 1 FROM stk_pen_reports rep
        WHERE rep.ns=r.ns AND rep.id=r.report_fk AND COALESCE(rep.ranked_at,rep.first_seen_at)<=%s)"""]
    args = [ledger.ns,cutoff]
    if "trade_date" in params:
        where.append("r.trade_date = %s::date")
        args.append(params["trade_date"])
    if "start" in params:
        where.append("r.trade_date >= %s::date")
        args.append(params["start"])
    if "end" in params:
        where.append("r.trade_date <= %s::date")
        args.append(params["end"])
    if "mode" in params:
        where.append("r.mode = %s")
        args.append(params["mode"])
    if "strategy_version" in params:
        where.append("r.strategy_version = %s")
        args.append(params["strategy_version"])
    if "account_revision" in params:
        where.append("r.account_revision = %s")
        args.append(params["account_revision"])

    with ledger._connect() as conn:
        if not _table_ready(conn):
            return {
                "status": "NOT_ENABLED",
                "fixed_status": "NOT_ENABLED" if not switches.p3_fixed_active else "PENDING",
                "exit_replay_status": "NOT_ENABLED" if not switches.p3_exit_active else "PENDING",
            }
        runs = conn.execute(
            f"SELECT r.id, r.trade_date, r.account_revision, r.sample_quality, r.status, r.etf FROM stk_pen_runs r WHERE {' AND '.join(where)}",
            tuple(args),
        ).fetchall()
        run_ids = [r[0] for r in runs]
        picks_map = {rid: {} for rid in run_ids}
        outcomes_by_entry = {}
        ref_rows = []
        gate_rows = []
        exit_summary = None

        if run_ids:
            p_rows = conn.execute(
                """SELECT p.run_id, p.track, p.symbol, e.id,
                          e.status, e.reason, e.quote_source_at, e.book_source_at, e.slippage_bps
                   FROM stk_pen_picks p
                   LEFT JOIN stk_pen_entries e ON e.ns=p.ns AND e.id=p.entry_id AND e.decision_at<=%s
                   WHERE p.ns=%s AND p.run_id=ANY(%s)""",
                (cutoff, ledger.ns, run_ids),
            ).fetchall()
            entry_ids = sorted({r[3] for r in p_rows if r[3] is not None})
            if entry_ids:
                for eid, n_open, n_0935, n_1000, n_close, mfe, mae, st in conn.execute(
                    """SELECT DISTINCT ON (entry_id) entry_id, net_open, net_0935, net_1000, net_close, mfe, mae, status
                       FROM stk_pen_outcomes
                       WHERE ns=%s AND entry_id=ANY(%s) AND available_at<=%s
                       ORDER BY entry_id, revision DESC""",
                    (ledger.ns, entry_ids, cutoff),
                ).fetchall():
                    outcomes_by_entry[eid] = {
                        "net_open": n_open, "net_0935": n_0935, "net_1000": n_1000,
                        "net_close": n_close, "mfe": mfe, "mae": mae, "status": st,
                    }
            for rid, track, sym, eid, est, ersn, qsat, bsat, slip in p_rows:
                picks_map[rid][track] = {
                    "symbol": sym,
                    "entry": (
                        {"status": est, "reason": ersn, "quote_source_at": qsat, "book_source_at": bsat, "slippage_bps": slip}
                        if eid is not None else None
                    ),
                    "outcome": outcomes_by_entry.get(eid) if eid is not None else None,
                }

            rr = conn.execute(
                """SELECT DISTINCT ON (run_id, symbol, target_day, label_version)
                          run_id, symbol, asset_type, bucket, eligible, ret_close, ret_low
                   FROM stk_pen_reference_returns
                   WHERE ns=%s AND run_id=ANY(%s) AND available_at<=%s
                   ORDER BY run_id, symbol, target_day, label_version, revision DESC""",
                (ledger.ns, run_ids, cutoff),
            ).fetchall()
            etf_ref = {(r[0], r[1]): r[5] for r in rr if r[2] == "ETF"}
            run_etf = {r[0]: r[5] for r in runs}
            for rid, sym, atype, bkt, elig, rc, rl in rr:
                ref_rows.append({
                    "run_id": rid, "symbol": sym, "asset_type": atype, "bucket": bkt,
                    "eligible": elig, "ret_close": rc, "ret_low": rl,
                    "etf_ret_close": etf_ref.get((rid, run_etf.get(rid))),
                })

            raw_gates = conn.execute(
                """SELECT run_id, layer, account_revision, reason_group
                   FROM stk_pen_gates WHERE ns=%s AND run_id=ANY(%s) AND observed_at<=%s""",
                (ledger.ns, run_ids, cutoff),
            ).fetchall()
            groups_by_run = defaultdict(set)
            for rid, layer, acct_rev, rg in raw_gates:
                if layer == "SIM_ACCOUNT" or (layer == "LIVE_FOLLOW" and rg == "BLOCKED_RED_LIGHT"):
                    groups_by_run[rid].add(rg)
            for rid, tday, acct_rev, sq, st, etf in runs:
                gs = groups_by_run.get(rid, set())
                if "REVISION_CONFLICT" in gs:
                    gg = "REVISION_CONFLICT"
                elif "BLOCKED_RED_LIGHT" in gs and "PASSED_ETF" in gs:
                    gg = "AMBIGUOUS"
                elif "BLOCKED_RED_LIGHT" in gs:
                    gg = "BLOCKED_RED_LIGHT"
                elif "PASSED_ETF" in gs:
                    gg = "PASSED_ETF"
                elif "WARNING_ONLY" in gs:
                    gg = "WARNING_ONLY"
                else:
                    gg = "UNRESOLVED"
                etf_oc = (picks_map.get(rid, {}).get("ETF") or {}).get("outcome") or {}
                gate_rows.append({
                    "run_id": rid,
                    "account_revision": acct_rev,
                    "gate_group": gg,
                    "etf_net_close": etf_oc.get("net_close"),
                    "etf_ref_close": etf_ref.get((rid, etf)),
                })

            if switches.p3_exit_active:
                ex_rows = conn.execute(
                    """SELECT DISTINCT ON (entry_id, exit_policy_version) exit_status, exit_ret_net, blocked_reason
                       FROM stk_pen_sim_exits
                       WHERE ns=%s AND run_id=ANY(%s) AND stock_version IS NOT NULL AND available_at<=%s
                       ORDER BY entry_id, exit_policy_version, revision DESC""",
                    (ledger.ns, run_ids, cutoff),
                ).fetchall()
                counts = defaultdict(int)
                rets = []
                for est, eret, br in ex_rows:
                    counts[est] += 1
                    if est == "EXITED_SIM" and eret is not None:
                        rets.append(eret)
                exit_summary = {
                    "status": "OK" if ex_rows else "PENDING",
                    "counts": dict(counts),
                    "exit_ret_net": _summarize_values(rets),
                }

    run_records = [
        {"run_id": r[0], "trade_date": _date_str(r[1]), "account_revision": r[2],
         "sample_quality": r[3], "status": r[4], "picks": picks_map.get(r[0], {})}
        for r in runs
    ]
    single_tracks = {}
    primary_count = len(run_records)
    for t in TRACKS:
        selected = sum(1 for rec in run_records if ((rec["picks"].get(t) or {}).get("symbol")) is not None)
        fillable = sum(1 for rec in run_records if (((rec["picks"].get(t) or {}).get("entry")) or {}).get("status") == "FILLABLE")
        nets = [
            (((rec["picks"].get(t) or {}).get("outcome")) or {}).get("net_close")
            for rec in run_records
            if (((rec["picks"].get(t) or {}).get("entry")) or {}).get("status") == "FILLABLE"
        ]
        slips = [
            (((rec["picks"].get(t) or {}).get("entry")) or {}).get("slippage_bps")
            for rec in run_records
            if (((rec["picks"].get(t) or {}).get("entry")) or {}).get("status") == "FILLABLE"
        ]
        single_tracks[t] = {
            "selected": selected,
            "fillable": fillable,
            "fill_rate_vs_primary": _str_dec(Decimal(fillable) / Decimal(primary_count), "0.000001") if primary_count else None,
            "fill_rate_vs_selected": _str_dec(Decimal(fillable) / Decimal(selected), "0.000001") if selected else None,
            "slippage_bps": _summarize_values(slips),
            "net_close": _summarize_values(nets) if switches.p3_fixed_active else {"status": "NOT_ENABLED"},
        }

    return {
        "status": "OK",
        "primary_runs": primary_count,
        "tracks": single_tracks,
        "paired": compute_paired_comparisons(run_records) if switches.p3_fixed_active else {"status": "NOT_ENABLED"},
        "buckets": compute_bucket_metrics(ref_rows) if switches.p3_fixed_active else {"status": "NOT_ENABLED"},
        "by_account_revision": group_red_light_by_revision(gate_rows),
        "fixed_status": "OK" if switches.p3_fixed_active else "NOT_ENABLED",
        "exit_replay": exit_summary if switches.p3_exit_active else {"status": "NOT_ENABLED"},
    }
