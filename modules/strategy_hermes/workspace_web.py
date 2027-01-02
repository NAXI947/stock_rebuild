"""Authenticated self-hosted workspace using committed local data."""
import argparse
from dataclasses import replace
from datetime import datetime
from http import HTTPStatus
import json
from pathlib import Path
import sys
from urllib.parse import parse_qs

import psycopg
from . import rule_dimensions
from shared_kernel.diagnostics import record as record_error

from . import actual_trades, qmt_position_sync
from .ledger import encode
from .manual_api import (
    APIError, BASE, TOKEN, _body, application as manual_application,
    authorized, read_token,
)
from .manual_cases import copy_auto, v22_quote_history
from .manual_queue import ManualQueue
from .market_stream import make_workspace_server, market_application, read_market
from .rotation_chain import COUNTED_PHASES, archive_phase
from .simulator import CHINA, CODE, moment
from .temp_maintenance import TempMaintenance
from .workspace_readiness import eod_body, eod_reference, qq_brief, recent_evaluation, runtime_status
from .stage2.inputs import read_file, trading_days
from .stage2.left_right_refresh import load_archive
from .stage2.macro_background import read_background
from .stage2.penetration import number
from .stage2.postgres import PostgresLedger
from .stage2.settings import Settings
from .stage2.worker import SLOTS

API = "/api/v2/workspace"
ASSETS = {"":("index.html","text/html"), "/":("index.html","text/html"),
          "/strategy-policy.js":("strategy-policy.js","text/javascript"),
          "/rule-configuration.js":("rule-configuration.js","text/javascript"),
          "/app.js":("app.js","text/javascript"), "/style.css":("style.css","text/css"),
          "/data-updates.js":("data-updates.js","text/javascript"),
          "/data-updates.css":("data-updates.css","text/css"),
          "/etf-mapping.js":("etf-mapping.js","text/javascript"),
          "/etf-mapping.css":("etf-mapping.css","text/css"),
          "/etf-collection.js":("etf-collection.js","text/javascript"),
          "/etf-collection.css":("etf-collection.css","text/css"),
          "/admin-charts.js":("admin-charts.js","text/javascript"),
          "/market-collection.js":("market-collection.js","text/javascript"),
          "/market-collection.css":("market-collection.css","text/css"),
          "/stock-exit-thresholds.js":("stock-exit-thresholds.js","text/javascript"),
          "/exit-thresholds.js":("exit-thresholds.js","text/javascript"),
          "/research-validation.js":("research-validation.js","text/javascript"),
          "/stock-penetration.js":("stock-penetration.js","text/javascript"),
          "/stock-penetration.css":("stock-penetration.css","text/css"),
          "/template-layout.js":("template-layout.js","text/javascript"),
          "/template-layout.css":("template-layout.css","text/css"),
          "/rotation-overview.css":("rotation-overview.css","text/css")}
WEB = Path(__file__).resolve().parents[2] / "web"
SECURITY = [
    ("X-Content-Type-Options","nosniff"), ("Referrer-Policy","no-referrer"),
    ("Content-Security-Policy","default-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'"),
    ("Cache-Control","no-store"),
]


def _background(market):
    if not market:
        return None
    counts = dict(up=0,down=0,flat=0,unknown=0)
    leaders = []
    for row in market.get("sectors",[]):
        change = number(row.get("return_ratio"))
        bucket = "unknown" if change is None else "up" if change>0 else "down" if change<0 else "flat"
        counts[bucket] += 1
        if change is not None:
            leaders.append((change,dict(name=row.get("sector_name"),id=row.get("sector_id"),
                                        return_ratio=str(change),observed_at=row.get("observed_at"))))
    leaders.sort(key=lambda item:item[0],reverse=True)
    observed_amounts = [number(row.get("amount_cny")) for row in market.get("quotes", {}).values()
                        if isinstance(row, dict)]
    amounts = [amount for amount in observed_amounts if amount is not None and amount >= 0]
    return dict(snapshot_id=market.get("snapshot_id"),trade_date=market.get("trade_date"),
                observed_at=market.get("observed_at"),mode=market.get("mode"),source=market.get("source"),
                quality=market.get("quality") or {},counts=counts,
                etf_amount_cny=str(sum(amounts)) if amounts else None, etf_amount_count=len(amounts),
                leaders=[item[1] for item in leaders[:8]])


def _has_report_summaries(conn):
    if not hasattr(conn, "pgconn"):
        return False
    row = conn.execute("SELECT to_regclass('report_summaries')").fetchone()
    return bool(row and row[0])


def _report_rows(conn, where, params):
    """Read stored reports without input_meta, which holds tens of megabytes of ETF evaluation per report."""
    if _has_report_summaries(conn):
        rows = conn.execute(
            f"""SELECT id,at,body,rotation_window
                FROM report_summaries WHERE ns=%s AND {where}""", params,
        ).fetchall()
    else:
        rows = conn.execute(
            f"""WITH picked AS MATERIALIZED (
                    SELECT ctid, row_number() OVER () AS ord
                    FROM events WHERE ns=%s AND kind='report' AND {where}
                )
                SELECT e.id,e.at,e.payload-'input_meta'::text,e.payload#>'{{input_meta,rotation_window}}'
                FROM picked p JOIN events e ON e.ctid = p.ctid
                ORDER BY p.ord""", params,
        ).fetchall()
    for rid, at, raw, window in rows:
        row = json.loads(raw)
        if window is not None:
            row["input_meta"] = dict(rotation_window=json.loads(window))
        yield rid, at, row, json.loads(row["raw"])


def _sector_names(row, source):
    """Map the sector ids of one stored report to the names its raw rows carry."""
    named, names = source.get("sectors"), {}
    for sid, sector in row.get("sectors", {}).items():
        index = sector.get("row")
        raw = named[index] if isinstance(named, list) and type(index) is int and 0 <= index < len(named) else None
        names[sid] = raw.get("sector_name") if isinstance(raw, dict) else None
    return names


def _named_rotation(conn, ns, rotation, loaded):
    """Add each active direction's name, from the report window or the report that last moved it."""
    names = {}

    def learn(row, source):
        for sid, name in _sector_names(row, source).items():
            names[sid] = names.get(sid) or name

    for _, row, source in loaded:
        learn(row, source)
    wanted = sorted({state["report_id"] for sid, state in rotation.items()
                     if not names.get(sid) and state.get("report_id")})
    if wanted:
        for _, _, row, source in _report_rows(conn, "id=ANY(%s)", (ns, wanted)):
            learn(row, source)
    return {sid: dict(state, name=names.get(sid)) for sid, state in rotation.items()}


def _round_sectors(loaded, rotation):
    """Follow each sector of the latest report day through that day's rounds.

    `loaded` is the overview's report window, newest first. Phases and streaks are the
    ones the ledger committed with each report; a round that did not advance a direction
    keeps the state it had, and `active` is None where the window cannot tell.
    """
    if not loaded:
        return []
    outside = dict(active=False, phase=None, streak=0)

    def member(row):
        return dict(active=True, phase=archive_phase(row) or row["phase"], streak=row.get("streak", 0))

    def carried(row):
        return bool(row.get("duplicate_evidence")) and row.get("state") == "HOLD"

    day, states, sectors = loaded[0][0]["at"][:10], {}, {}
    for entry, row, source in loaded:
        if entry["at"][:10] != day:
            continue
        for sid, name in _sector_names(row, source).items():
            sectors.setdefault(sid, dict(id=sid, name=name, rounds={}))
    for _, row, _ in reversed(loaded):
        for sid, sector in row.get("sectors", {}).items():
            if sid in states:
                continue
            phase = archive_phase(sector)
            if carried(sector):
                states[sid] = member(sector)
            elif phase == "NEW":
                states[sid] = outside
            elif phase in COUNTED_PHASES and sector.get("streak", 0) > 1:
                states[sid] = dict(member(sector), streak=sector["streak"] - 1)
            elif phase in COUNTED_PHASES:
                states[sid] = dict(active=True, phase=None, streak=0)
            elif phase:
                states[sid] = None
    for sid in sectors:
        if sid not in states:
            held = rotation.get(sid)
            states[sid] = dict(active=True, phase=held["phase"], streak=held["streak"]) if held else outside
    for entry, row, source in reversed(loaded):
        before = dict(states)
        for sid, sector in row.get("sectors", {}).items():
            phase = archive_phase(sector)
            if phase == "RETREAT":
                states[sid] = outside
            elif phase or carried(sector):
                states[sid] = member(sector)
        if entry["at"][:10] != day or not entry["slot"]:
            continue
        facts = source.get("source_facts")
        for sid, shown in sectors.items():
            sector, fact = row.get("sectors", {}).get(sid), facts.get(sid) if isinstance(facts, dict) else None
            was, now = before.get(sid), states.get(sid)
            cell = dict(now or dict(active=None, phase=None, streak=0), covered=sector is not None,
                        was_active=was["active"] if was else None)
            if sector is not None:
                cell.update(judged=sector.get("declared_phase", sector["phase"]), advanced=archive_phase(sector),
                            skipped="DUPLICATE_EVIDENCE" if sector.get("duplicate_evidence") else sector.get("reason"),
                            reasons=sector.get("reasons", []),
                            change=fact.get("board_return_ratio") if isinstance(fact, dict) else None)
            shown["rounds"][entry["slot"]] = cell
    return list(sectors.values())


def _overview(ledger, fallback, calendar, window_days=5):
    from .workspace_archive import snapshot
    try:
        view = snapshot(ledger, calendar)
    except ValueError as exc:
        if str(exc) != "unknown replay namespace":
            raise
        view = {}
    with ledger._connect() as conn:
        reports,window,loaded = [],[],[]
        for rid,at,row,source in _report_rows(conn, "true ORDER BY at DESC,id DESC LIMIT 8", (ledger.ns,)):
            if not reports:
                window = row.get("input_meta",{}).get("rotation_window",[])
            reports.append(dict(id=rid,at=at,status=row["status"],summary=source.get("summary"),
                                data_as_of=row.get("data_as_of"),slot=row.get("round_slot")))
            loaded.append((reports[-1],row,source))
        rotation = _named_rotation(conn,ledger.ns,view.get("rotation",{}),loaded)
    market_raw = read_market(ledger,fallback)
    result = dict(environment=ledger.settings.env,input_kind=ledger.origin,slots=SLOTS,
                reports=reports,round_sectors=_round_sectors(loaded,rotation),
                rotation_window=window,rotation=rotation,cycles=view.get("cycles",[]),
                evaluation=view.get("evaluation",{}), evaluation_recent=view.get("evaluation_recent"),
                new_cycle_rule=ledger._rules().snapshot(),
                v22_account=view.get("v22_account"),
                qmt_summary=qmt_position_sync.read_sync_summary(ledger,calendar,datetime.now(CHINA),snapshot_view=view),
                market=_background(market_raw))
    try:
        from .rotation_overview import build_rotation_board
        result["rotation_board"] = build_rotation_board(ledger, calendar, view=result, qmt=result.get("qmt_summary"),
                                                        market=market_raw, window_days=window_days)
    except (psycopg.Error, ValueError, KeyError, TypeError, AttributeError) as exc:
        record_error("rotation_board", exc)
        result["rotation_board"] = dict(error="ROTATION_BOARD_UNAVAILABLE", window_days=window_days)
    return result


def _report_detail(ledger, report_id):
    with ledger._connect() as conn, conn.transaction():
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        row = conn.execute(
            """SELECT e.payload,o.state,o.attempts,o.delivered_at,o.error_code,o.delivery_receipt,o.payload
               FROM events e LEFT JOIN outbox o ON o.ns=e.ns AND o.report_id=e.id
                 AND o.event_key=%s AND o.target='octop'
               WHERE e.ns=%s AND e.kind='report' AND e.id=%s""",
            ("report:" + report_id, ledger.ns, report_id),
        ).fetchone()
        if row is None:
            raise APIError(404, "REPORT_NOT_FOUND")
        payload, state, *_ = row
        detail = json.loads(payload) | {"qq_brief": qq_brief(row[1:] if state is not None else None)}
        from .stage2.report_enrichment import merge_detail_enrichment
        detail = merge_detail_enrichment(conn, ledger.ns, report_id, detail)
        if ledger.origin == "LIVE" and conn.execute("SELECT to_regclass('v22_receipts')").fetchone()[0]:
            account = conn.execute(
                """SELECT jsonb_build_object('orders',a.body->'orders','positions',a.body->'positions',
                                             'last_event_at',a.body->>'last_event_at')
                   FROM v22_accounts a JOIN v22_receipts r ON r.ns=a.ns
                   WHERE a.ns=%s AND r.event_id=%s""",
                (ledger.ns, report_id),
            ).fetchone()
            if account:
                from .v22_views import report_order_statistics
                body = json.loads(account[0])
                detail["account_orders"] = {
                    **report_order_statistics(body, report_id),
                    "source": "v22_accounts", "scope": "CURRENT_ACCOUNT", "as_of": body["last_event_at"],
                }
        return detail


def _drafts(ledger):
    with ledger._connect() as conn:
        rows=conn.execute(
            """SELECT d.id,d.parent_id,d.created_at,j.status
               FROM manual_drafts d LEFT JOIN manual_jobs j ON (j.ns,j.draft_id)=(d.ns,d.id)
               WHERE d.ns=%s ORDER BY d.created_at DESC LIMIT 50""", (ledger.ns,),
        ).fetchall()
    return [dict(id=rid,parent_id=parent,created_at=at.isoformat(),status=status or "DRAFT")
            for rid,parent,at,status in rows]


def _history(ledger, body):
    code = body["etf"]
    first, cutoff = moment(body["from"]),moment(body["cutoff"])
    if not CODE.fullmatch(code) or first >= cutoff:
        raise ValueError("invalid saved quote range")
    with ledger._connect() as conn, conn.transaction():
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        if ledger.origin == "LIVE":
            from .v22_views import read_live_account
            if read_live_account(conn, ledger.ns) is not None:
                quotes = v22_quote_history(conn, ledger.ns, code, first, cutoff, 4000)
                if quotes is None:
                    raise APIError(413,"HISTORY_RANGE_TOO_LARGE")
                if quotes:
                    row = conn.execute("SELECT config FROM v22_accounts WHERE ns=%s",(ledger.ns,)).fetchone()
                    return dict(schema_version="stock-v4-manual-v1", calendar=json.loads(row[0])["calendar"],
                                cutoff=cutoff.isoformat(), instruments={code:100}, price_mode="HISTORICAL",
                                initial_cash="10000.00", nodes=[], quotes=quotes,
                                source=dict(kind="V22_ARCHIVED_QUOTES", origin=ledger.origin, namespace=ledger.ns))
        row = conn.execute("SELECT config FROM runs WHERE ns=%s",(ledger.ns,)).fetchone()
        if row is None:
            raise APIError(404,"NO_LOCAL_HISTORY")
        config = json.loads(row[0])
        unit = config["instruments"].get(code)
        if unit is None:
            raise APIError(404,"NO_LOCAL_HISTORY")
        quotes = conn.execute(
            """SELECT payload FROM events WHERE ns=%s AND kind='quote' AND payload->>'etf'=%s
               AND at BETWEEN %s AND %s ORDER BY at,id LIMIT 4001""",
            (ledger.ns,code,first.isoformat(),cutoff.isoformat()),
        ).fetchall()
    if not quotes:
        raise APIError(404,"NO_LOCAL_HISTORY")
    if len(quotes) > 4000:
        raise APIError(413,"HISTORY_RANGE_TOO_LARGE")
    observed = [json.loads(row[0]) for row in quotes]
    price_mode = "HISTORICAL" if ledger.origin == "LIVE" else "ASSUMPTION"
    if price_mode == "ASSUMPTION":
        for quote in observed:
            quote["price_kind"] = "ASSUMED"
    return dict(schema_version="stock-v4-manual-v1",calendar=config["calendar"],cutoff=cutoff.isoformat(),
                instruments={code:unit},price_mode=price_mode,initial_cash="10000.00",nodes=[],quotes=observed,
                source=dict(kind="STAGE2_ARCHIVED_QUOTES",origin=ledger.origin,namespace=ledger.ns))


def _backfill_route(env, ledger, calendar):
    from .left_right_backfill import BackfillQueue, JobNotFound, QueueFull, RequestConflict
    queue = BackfillQueue(ledger, calendar)
    method, path = env["REQUEST_METHOD"], env["PATH_INFO"]
    if env.get("QUERY_STRING"):
        raise ValueError("backfill routes do not accept query parameters")
    try:
        if path == API + "/left-right-backfill":
            if method == "GET":
                return 200, queue.listing()
            if method == "POST":
                return 202, queue.submit(_body(env, allowed={"request_id", "mode", "date_from", "date_to", "scope", "codes"}))
        if path == API + "/left-right-backfill/cancel" and method == "POST":
            return 200, queue.cancel(_body(env, allowed={"job_id"})["job_id"])
    except RequestConflict:
        raise APIError(409, "BACKFILL_REQUEST_CONFLICT") from None
    except QueueFull:
        raise APIError(429, "BACKFILL_QUEUE_FULL") from None
    except JobNotFound:
        raise APIError(404, "BACKFILL_JOB_NOT_FOUND") from None
    raise APIError(404, "NOT_FOUND")


def _route(env, ledger, queue, calendar, fallback, touch_file, eod_file, paused, maintenance, macro_file, mapping_file=None,
           lr_history_file=None, hot_history_file=None):
    method,path=env["REQUEST_METHOD"],env["PATH_INFO"]
    if path.startswith(API+"/research-validation/"):
        if method != "GET":
            raise APIError(405, "METHOD_NOT_ALLOWED")
        from .stage2.research_queries import read, spreadsheet
        try:
            view = path.split("/")[-1]
            filters = parse_qs(env.get("QUERY_STRING",""))
            data = read(ledger, view, filters)
            if filters.get("format")==["xlsx"] and data["enabled"]:
                return 200, spreadsheet(view,data,filters)
            return 200, data
        except ValueError:
            raise APIError(400, "INVALID_RESEARCH_QUERY") from None
    if path == API+"/rule-configuration":
        if method != "GET":
            raise APIError(405, "METHOD_NOT_ALLOWED")
        from .rule_configuration import catalog
        try:
            return 200, catalog(parse_qs(env.get("QUERY_STRING", "")).get("scope", ["etf"])[0])
        except ValueError:
            raise APIError(400, "INVALID_RULE_SCOPE") from None
    base = API+"/module-policies"
    if path==base or path.startswith(base+"/"):
        from . import module_policies as mp
        routes = {("GET",base):("read",set()),("POST",base+"/preview"):("preview",{"module_key","config"}),
                  ("POST",base):("schedule",{"module_key","config","reason","preview_id"}),
                  ("POST",base+"/cancel"):("cancel",{"module_key","version"})}
        if (method,path) not in routes:
            raise APIError(405,"METHOD_NOT_ALLOWED")
        action,fields=routes[method,path]
        body=_body(env,allowed=fields) if fields else {}
        try:
            days=calendar
            return (201 if action=="schedule" else 200),mp.handle(ledger,days,action,body)
        except mp.Error as exc:
            raise APIError(exc.status,exc.code) from None
    base = API+"/strategy-policy"
    if path==base or path.startswith(base+"/"):
        from . import strategy_policy as policies, policy_simulations as jobs
        from hashlib import sha256
        owner = sha256(env["HTTP_AUTHORIZATION"].encode()).hexdigest()
        routes = {("GET",base):("read",set()),("POST",base+"/preview"):("preview",{"policy"}),
                  ("POST",base):("schedule",{"policy","reason","preview_id"}),
                  ("POST",base+"/cancel"):("cancel",{"version"})}
        try:
            if (method,path) in routes:
                action,fields=routes[method,path]
                body=_body(env,allowed=fields) if fields else {}
                return (201 if action=="schedule" else 200),policies.handle(ledger,action,body)
            if method=="POST" and path==base+"/simulate":
                body=_body(env,allowed={"start","end","policy","mode"})
                return 202,jobs.submit(ledger,owner,body)
            if path.startswith(base+"/simulations/"):
                tail=path[len(base+"/simulations/"):].split("/")
                if len(tail)==1 and method=="GET":
                    page=int(parse_qs(env.get("QUERY_STRING","")).get("page",["1"])[0])
                    return 200,jobs.status(ledger,owner,tail[0],page=page)
                if tail[1:]==["cancel"] and method=="POST":
                    return 202,jobs.status(ledger,owner,tail[0],cancel=True)
            raise APIError(405,"METHOD_NOT_ALLOWED")
        except policies.Error as exc:
            raise APIError(exc.status,exc.code) from None
    if path == API+"/candidate-validation/export":
        if method != "GET":
            raise APIError(404, "NOT_FOUND")
        from .stage2.candidate_outcomes import export_validation
        try:
            return 200, export_validation(ledger, env.get("QUERY_STRING", ""))
        except ValueError:
            raise APIError(400, "INVALID_VALIDATION_QUERY") from None
    if path in (API+"/stock-penetration/board",API+"/stock-penetration/export"):
        if method != "GET":
            raise APIError(405,"METHOD_NOT_ALLOWED")
        from modules.stock_penetration import board_view
        try:
            return 200,board_view.read(ledger,calendar,env.get("QUERY_STRING",""),path.endswith("/export"))
        except board_view.BoardError as exc:
            raise APIError(exc.status,exc.code) from None
        except ValueError:
            raise APIError(400,"INVALID_STOCK_PEN_QUERY") from None
    if path == API+"/stock-penetration/runs" or path.startswith(API+"/stock-penetration/runs/") or path in (
        API+"/stock-penetration/coverage", API+"/stock-penetration/metrics", API+"/stock-penetration/dual",
        API+"/stock-penetration/rule-tracking", API+"/stock-penetration/rule-tracking/export",
    ):
        if method != "GET":
            raise APIError(405, "METHOD_NOT_ALLOWED")
        from modules.stock_penetration import queries as sp_queries
        from modules.stock_penetration import rule_tracking as sp_tracking
        qs = env.get("QUERY_STRING", "")
        try:
            if path == API+"/stock-penetration/runs":
                return 200, sp_queries.read_runs(ledger, qs)
            if path.startswith(API+"/stock-penetration/runs/"):
                run_id_str = path[len(API+"/stock-penetration/runs/"):]
                if not run_id_str.isdigit():
                    raise APIError(400, "INVALID_STOCK_PEN_QUERY")
                detail = sp_queries.read_run_detail(ledger, int(run_id_str), qs)
                if detail is None:
                    raise APIError(404, "RUN_NOT_FOUND")
                return 200, detail
            if path == API+"/stock-penetration/dual":
                from modules.stock_penetration.dual_view import read
                return 200, read(ledger, qs)
            if path == API+"/stock-penetration/coverage":
                from modules.stock_penetration.dual_view import read
                return 200, dict(sp_queries.read_coverage(ledger, qs), dual=read(ledger, qs))
            if path == API+"/stock-penetration/rule-tracking":
                from modules.stock_penetration.dual_view import read
                data = sp_tracking.read_rule_tracking(ledger, calendar, qs)
                return 200, dict(status=data["status"],range=data["range"],impacts=data.get("impacts",{}),
                                 dual=read(ledger,qs,tracking=True,replay=False),direct_supplier_requests=0)
            if path == API+"/stock-penetration/rule-tracking/export":
                from modules.stock_penetration.dual_view import read
                data = read(ledger,qs,tracking=True,replay=False)
                return 200, dict(status="OK",range=dict(start=data.get("start"),end=data.get("end")),
                                 events=data["events"],realized_series=data.get("realized_series",[]),
                                 trials=data.get("trials",[]))
            return 200, sp_queries.read_metrics(ledger, qs)
        except ValueError:
            raise APIError(400, "INVALID_STOCK_PEN_QUERY") from None
    if path == API+"/candidate-validation":
        if method != "GET":
            raise APIError(404, "NOT_FOUND")
        from .stage2.candidate_outcomes import read_validation
        try:
            return 200, read_validation(ledger, env.get("QUERY_STRING", ""))
        except ValueError:
            raise APIError(400, "INVALID_VALIDATION_QUERY") from None
    if path == API+"/restriction-impacts":
        if method != "GET":
            raise APIError(404, "NOT_FOUND")
        from . import restriction_impacts
        try:
            return 200, restriction_impacts.read(ledger, calendar, env.get("QUERY_STRING", ""))
        except ValueError:
            raise APIError(400, "INVALID_VALIDATION_QUERY") from None
    if path == API+"/red-light-skips":
        if method != "GET" or env.get("QUERY_STRING"):
            raise APIError(404, "NOT_FOUND")
        from . import red_light_skips
        return 200, red_light_skips.read(ledger, calendar, datetime.now(CHINA))
    if path == API+"/news-windows":
        if method != "GET":
            raise APIError(404, "NOT_FOUND")
        from .stage2.news_rounds import read_news
        try:
            return 200, read_news(ledger, env.get("QUERY_STRING", ""))
        except ValueError:
            raise APIError(400, "INVALID_NEWS_QUERY") from None
    if path == API+"/data-coverage":
        if method != "GET":
            raise APIError(404, "NOT_FOUND")
        from .data_coverage import read_calendar
        try:
            return 200, read_calendar(ledger, calendar, env.get("QUERY_STRING", ""))
        except ValueError as exc:
            if str(exc) == "INVALID_COVERAGE_QUERY":
                raise APIError(400, "INVALID_COVERAGE_QUERY") from None
            raise
    if path == API+"/etf-mapping":
        if method != "GET":
            raise APIError(404, "NOT_FOUND")
        if env.get("QUERY_STRING"):
            raise APIError(400, "INVALID_ETF_MAPPING_QUERY")
        from .etf_mapping_overview import read_overview
        return 200, read_overview(ledger, calendar, mapping_file=mapping_file)
    if path == API+"/etf-mapping/export":
        if method != "GET":
            raise APIError(404, "NOT_FOUND")
        from .etf_mapping_overview import export_dataset
        try:
            return 200, export_dataset(ledger, calendar, env.get("QUERY_STRING", ""), mapping_file=mapping_file)
        except ValueError:
            raise APIError(400, "INVALID_ETF_MAPPING_QUERY") from None
    base = API+"/market-collection"
    if path == base or path in (base+"/items", base+"/export"):
        if method != "GET":
            raise APIError(405, "METHOD_NOT_ALLOWED")
        from . import market_collection as mc
        from modules.stock_penetration.board_export import LowDisk
        qs = env.get("QUERY_STRING", "")
        try:
            if path == base:
                return 200, mc.read(ledger, calendar, qs)
            if path == base+"/items":
                return 200, mc.items(ledger, calendar, qs)
            return 200, mc.export(ledger, calendar, qs)
        except mc.SnapshotChanged:
            raise APIError(409, "SNAPSHOT_CHANGED") from None
        except mc.QueryError:
            raise APIError(400, "INVALID_MARKET_COLLECTION_QUERY") from None
        except LowDisk:
            raise APIError(503, "LOW_DISK_EXPORT_PAUSED") from None
        except ValueError:
            raise APIError(400, "INVALID_MARKET_COLLECTION_QUERY") from None
    if path in (API+"/etf-collection", API+"/etf-collection/backfill"):
        from . import etf_collection
        from .etf_maintenance import BackfillRefused
        from .left_right_backfill import QueueFull, RequestConflict
        if env.get("QUERY_STRING"):
            raise APIError(400, "INVALID_ETF_COLLECTION_QUERY")
        if method == "GET" and path == API+"/etf-collection":
            return 200, etf_collection.read_overview(ledger, calendar, mapping_file=mapping_file, paused=paused)
        if method == "POST" and path == API+"/etf-collection/backfill":
            try:
                return 202, etf_collection.submit_backfill(ledger, calendar, _body(env, allowed={"request_id"}),
                                                           paused=paused)
            except BackfillRefused as exc:
                raise APIError(409, exc.code) from None
            except RequestConflict:
                raise APIError(409, "BACKFILL_REQUEST_CONFLICT") from None
            except QueueFull:
                raise APIError(429, "BACKFILL_QUEUE_FULL") from None
        raise APIError(404, "NOT_FOUND")
    if path in (API+"/data-updates", API+"/data-update-jobs"):
        from . import data_updates
        from .left_right_backfill import QueueFull, RequestConflict
        try:
            if method == "GET" and path.endswith("/data-update-jobs"):
                return 200, data_updates.jobs(ledger, env.get("QUERY_STRING", ""))
            if env.get("QUERY_STRING"):
                raise data_updates.UpdateError("INVALID_UPDATE_REQUEST")
            if path.endswith("/data-updates"):
                if method == "GET":
                    return 200, data_updates.snapshot(ledger, calendar)
                if method == "POST":
                    return 202, data_updates.submit(ledger, calendar, _body(env,
                        allowed={"request_id", "mode", "date_from", "date_to", "month", "year"}))
        except data_updates.UpdateError as exc:
            raise APIError(400, str(exc)) from None
        except RequestConflict:
            raise APIError(409, "BACKFILL_REQUEST_CONFLICT") from None
        except QueueFull:
            raise APIError(429, "BACKFILL_QUEUE_FULL") from None
        raise APIError(404, "NOT_FOUND")
    if path in (API+"/left-right-backfill", API+"/left-right-backfill/cancel"):
        return _backfill_route(env, ledger, calendar)
    if path==API+"/rotation-sector":
        if method!="GET":
            raise APIError(405,"METHOD_NOT_ALLOWED")
        from . import rotation_overview
        try:
            return 200,rotation_overview.read_sector_penetration(ledger,calendar,env.get("QUERY_STRING",""),
                                                                 market=read_market(ledger,fallback))
        except rotation_overview.QueryError:
            raise APIError(400,"INVALID_OVERVIEW_QUERY") from None
        except LookupError:
            raise APIError(404,"SECTOR_NOT_FOUND") from None
    if method=="GET" and path==API+"/overview":
        from .review_report import status as review_report_status
        from . import rotation_overview
        try:
            window = rotation_overview.parse_window_days(env.get("QUERY_STRING",""))
        except rotation_overview.QueryError:
            raise APIError(400,"INVALID_OVERVIEW_QUERY") from None
        view = _overview(ledger,fallback,calendar,window)
        view["review_report"] = review_report_status(maintenance.manager if maintenance else None,
                                                     ledger if maintenance else None)
        return 200,view
    if method=="POST" and path==API+"/review-report":
        from .review_report import request_report
        if maintenance is None:
            raise APIError(409,"REVIEW_REPORT_UNAVAILABLE")
        _body(env,allowed=set())
        body,created=request_report(ledger)
        return (202 if created else 200),{"request":body}
    stock_base = API + "/stock-exit-thresholds"
    if path in (stock_base, stock_base+"/preview", stock_base+"/cancel"):
        from modules.stock_penetration import exit_thresholds as stock
        routes = {
            ("GET", stock_base): ("read", set()),
            ("POST", stock_base+"/preview"): ("preview", {"parameters"}),
            ("POST", stock_base): ("schedule", {"parameters", "reason", "preview_id"}),
            ("POST", stock_base+"/cancel"): ("cancel", {"version"}),
        }
        if (method, path) not in routes:
            raise APIError(405, "METHOD_NOT_ALLOWED")
        action, fields = routes[method, path]
        try:
            body = _body(env, allowed=fields) if fields else {}
            return 201 if action == "schedule" else 200, stock.handle(ledger, calendar, action, body)
        except stock.ThresholdError as exc:
            raise APIError(exc.status, exc.code) from None
    if path in (API+"/exit-thresholds",API+"/exit-thresholds/preview",API+"/exit-thresholds/cancel"):
        from . import exit_thresholds
        try:
            if method=="GET" and path==API+"/exit-thresholds":
                return 200,exit_thresholds.read(ledger)
            if method=="POST" and path==API+"/exit-thresholds/preview":
                return 200,exit_thresholds.preview(ledger,_body(env,allowed={"parameters"})["parameters"])
            if method=="POST" and path==API+"/exit-thresholds":
                body=_body(env,allowed={"parameters","reason"})
                return 201,{"scheduled":exit_thresholds.schedule(ledger,body["parameters"],body.get("reason"))}
            if method=="POST" and path==API+"/exit-thresholds/cancel":
                return 200,{"cancelled":exit_thresholds.cancel(ledger,_body(env,allowed={"version"}).get("version"))}
        except exit_thresholds.ThresholdError as exc:
            raise APIError(exc.status,exc.code) from None
        raise APIError(405,"METHOD_NOT_ALLOWED")
    if method=="GET" and path==API+"/status":
        return 200,runtime_status(ledger,paused(),calendar,maintenance=maintenance)
    if method=="GET" and path==API+"/macro-background":
        from .stage2.macro_refresh import load
        return 200,{"background":load(ledger) or read_background(macro_file)}
    if method=="GET" and path==API+"/market-panorama":
        from .stage2.market_panorama import read_panorama
        return 200,read_panorama(ledger,macro_file)
    if method=="GET" and path==API+"/sector-etf-info":
        from .sector_etf_info import read_info
        return 200,read_info(ledger,env.get("QUERY_STRING",""),fallback,mapping_file)
    if method=="GET" and path==API+"/left-right-info":
        from .left_right_info import _query, read_info
        query=env.get("QUERY_STRING","")
        if "stock.screen_reader" in env and _query(query)[5]!="ALL":
            return 200,env["stock.screen_reader"].read(ledger,query,eod_file,lr_history_file)
        return 200,read_info(ledger,query,eod_file,lr_history_file)
    if method=="GET" and path==API+"/left-right-history":
        from .left_right_views import read_score_history
        return 200,read_score_history(ledger,env.get("QUERY_STRING",""),eod_file,lr_history_file)
    if method=="GET" and path==API+"/hot-sectors-info":
        from .hot_sectors_info import read_info
        return 200,read_info(ledger,env.get("QUERY_STRING",""),eod_file=eod_file,
                             lr_history_file=lr_history_file,hot_history_file=hot_history_file)
    if method=="GET" and path==API+"/left-right":
        saved=load_archive(ledger)
        current=eod_body(saved,calendar) if saved else None
        archived=eod_reference(eod_file,calendar)
        if current and (not archived or current["trade_date"]>=archived["trade_date"]):
            return 200,{"reference":current}
        return 200,{"reference":archived}
    if method=="GET" and path==API+"/report":
        report_id,=parse_qs(env.get("QUERY_STRING",""),max_num_fields=4)["id"]
        return 200,_report_detail(ledger,report_id)
    if method=="GET" and path==API+"/drafts":
        return 200,{"drafts":_drafts(ledger)}
    if method=="GET" and path==API+"/archive":
        from .workspace_archive import archive
        return 200,archive(ledger,env.get("QUERY_STRING",""))
    if method=="GET" and path==API+"/cycle":
        from .workspace_archive import cycle_detail
        identifier,=parse_qs(env.get("QUERY_STRING",""),max_num_fields=1)["id"]
        return 200,cycle_detail(ledger,identifier)
    if method=="GET" and path==API+"/touch":
        if not touch_file:
            return 200,{"result":None}
        try:
            artifact=read_file(touch_file)
        except FileNotFoundError:
            return 200,{"result":None}
        prices=artifact["input"].get("prices",[])
        frozen=any(str(row.get("source","")).startswith("frozen:") for row in prices)
        return 200,{"result":artifact["result"],"frozen":frozen}
    if method=="POST" and path==API+"/history":
        return 200,_history(ledger,_body(env,allowed={"etf","from","cutoff"}))
    if method=="POST" and path==API+"/preview":
        from .manual_executor import preview
        return 200,preview(_body(env,allowed={"bundle"})["bundle"])
    if method=="POST" and path==API+"/copy-auto":
        body=_body(env,allowed={"cycle_id"})
        return 201,{"id":queue.create(copy_auto(ledger,body["cycle_id"]))}
    if path==API+"/trades":
        if method=="GET":
            return 200,actual_trades.read(ledger,calendar,datetime.now(CHINA))
        if method=="POST":
            body=_body(env,allowed={"request_id","etf","side","price_cny","quantity","fees_cny","executed_at","fee_note"})
            record,created=actual_trades.record(ledger,body)
            return (201 if created else 200),{"record":record}
    if path==API+"/trades/fee-rules":
        if method=="GET":
            return 200,actual_trades.read_fee_rules(ledger)
        if method=="POST":
            body=_body(env,allowed={"etf_commission_rate","etf_min_fee_cny","transfer_fee_rate","stamp_duty_sell_rate"})
            return 200,actual_trades.save_fee_rules(ledger,body)
    if path==API+"/trades/fee-adjust" and method=="POST":
        body=_body(env,allowed={"request_id","fees_cny","fee_note"})
        updated=actual_trades.adjust_fee(ledger,body)
        return 200,{"record":updated}
    if path==API+"/qmt-sync":
        if method=="GET":
            return 200,qmt_position_sync.read_sync_view(ledger,calendar,datetime.now(CHINA))
        if method=="POST":
            body=_body(env,allowed={
                "account_alias","account_tail","snapshot_at","at","reported_at",
                "cash_available","cash_frozen","total_asset","positions","deals",
                "orders_count","deals_count","statuses","allowed_etfs","sync_actual_trades","follow_cycles",
                "skipped_cycles",
            })
            allowed_etfs=body.get("allowed_etfs")
            if not isinstance(allowed_etfs,list) or not allowed_etfs:
                raise ValueError("allowed_etfs list required")
            sync_trades=body.get("sync_actual_trades",True)
            if not isinstance(sync_trades,bool):
                raise ValueError("sync_actual_trades must be bool")
            result=qmt_position_sync.ingest_snapshot(
                ledger,body,allowed_etfs=allowed_etfs,
                account_alias=body.get("account_alias"),
                sync_actual_trades=sync_trades,
            )
            return 200,result
    raise APIError(404,"NOT_FOUND")


def application(ledger,token,*,calendar=(),fallback=None,touch_file=None,eod_file=None,paused=lambda: False,
                maintenance=None,macro_file=None,mapping_file=None,lr_history_file=None,hot_history_file=None):
    if not TOKEN.fullmatch(token):
        raise ValueError("invalid API token")
    expected=("Bearer "+token).encode("ascii")
    queue=ManualQueue(ledger)
    backtests=manual_application(queue,token,paused=paused,export_manager=maintenance.manager if maintenance else None)

    def handle(env,start_response):
        path,method=env["PATH_INFO"],env["REQUEST_METHOD"]
        if path.startswith(BASE+"/"):
            return backtests(env,start_response)
        filename=None
        kind="application/json"
        try:
            if method=="GET" and path in ASSETS:
                file,kind=ASSETS[path]
                status,raw=200,(WEB/file).read_bytes()
            elif method=="GET" and path=="/favicon.ico":
                status,raw=204,b""
            elif method=="GET" and path=="/health":
                with ledger._connect() as conn:
                    conn.execute("SELECT 1")
                status,raw=200,b'{"status":"OK"}'
            else:
                if not authorized(env,expected):
                    raise APIError(401,"AUTH_REQUIRED")
                if method=="POST" and path!=API+"/history" and paused():
                    raise APIError(503,"RELEASE_PAUSED")
                status,data=_route(env,ledger,queue,calendar,fallback,touch_file,eod_file,paused,maintenance,macro_file,mapping_file,
                                   lr_history_file,hot_history_file)
                from modules.stock_penetration.board_export import Download
                if isinstance(data,Download):
                    raw,kind,filename=data.payload,data.mime,data.filename
                else:
                    raw=encode(data).encode()
        except rule_dimensions.Busy:
            status,raw=503,encode(dict(error="HTTP_BUSY", retry_after=3)).encode()
        except APIError as exc:
            status,raw=exc.status,encode({"error":exc.code}).encode()
        except actual_trades.FillNotFound:
            status,raw=404,b'{"error":"FILL_NOT_FOUND"}'
        except actual_trades.FillConflict:
            status,raw=409,b'{"error":"FILL_REQUEST_CONFLICT"}'
        except (ValueError,KeyError,TypeError,ArithmeticError,RecursionError):
            status,raw=400,b'{"error":"INVALID_REQUEST"}'
        except (OSError,psycopg.Error) as exc:
            status,raw=503,encode(record_error("workspace", "WORKSPACE_UNAVAILABLE", exc)).encode()
        headers=SECURITY+[("Content-Type",kind+"; charset=utf-8"),("Content-Length",str(len(raw)))]
        if filename:
            headers.append(("Content-Disposition",'attachment; filename="'+filename+'"'))
        if status==401:
            headers=headers+[("WWW-Authenticate","Bearer")]
        elif status==503:
            headers=headers+[("Retry-After","2")]
        start_response(f"{status} {HTTPStatus(status).phrase}",headers)
        return [raw]
    app = market_application(handle,ledger,fallback,expected)
    app.tracking_authorized = lambda env: authorized(env,expected)
    return app


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--env-file",required=True,type=Path)
    parser.add_argument("--token-file",required=True,type=Path)
    parser.add_argument("--namespace")
    parser.add_argument("--calendar",type=Path)
    parser.add_argument("--market-file",type=Path)
    parser.add_argument("--touch-file",type=Path)
    parser.add_argument("--eod-file",type=Path)
    parser.add_argument("--macro-file",type=Path)
    parser.add_argument("--mapping-file",type=Path)
    parser.add_argument("--lr-history-file",type=Path)
    parser.add_argument("--hot-history-file",type=Path)
    parser.add_argument("--port",type=int,default=18084)
    args=parser.parse_args(argv)
    try:
        settings=Settings.read(args.env_file)
        if args.namespace:
            if not args.namespace.startswith(settings.redis_prefix) or len(args.namespace)>120:
                raise ValueError("namespace outside configured environment")
            settings=replace(settings,namespace=args.namespace)
        ledger=PostgresLedger(settings,"FROZEN" if settings.env=="test" else "LIVE")
        maintenance=TempMaintenance.from_environment()
        app=application(ledger,read_token(args.token_file),calendar=trading_days(args.calendar) if args.calendar else (),
                        fallback=args.market_file,touch_file=args.touch_file,eod_file=args.eod_file,
                        maintenance=maintenance,macro_file=args.macro_file,mapping_file=args.mapping_file,
                        lr_history_file=args.lr_history_file,hot_history_file=args.hot_history_file)
        with make_workspace_server("127.0.0.1",args.port,app) as server:
            server.timeout=0.5
            while True:
                if maintenance:
                    maintenance.tick()
                server.handle_request()
    except KeyboardInterrupt:
        return 0
    except (ValueError,KeyError,OSError) as exc:
        print(f"workspace web: {type(exc).__name__}",file=sys.stderr)
        return 1


if __name__=="__main__":
    raise SystemExit(main())
