"""Per-round candidate ETF records and their T+1 / three-session outcomes (news plan P1).

Records are projected from committed reports and their frozen round inputs after the close, off the
publication path. Daily bars are the TickFlow product batches the ETF history maintenance already
stores (``etf_statistics``); this module issues no provider request. Labels follow the current exit
lines and carry ``LABEL_VERSION`` so a later parameter change starts a new label set instead of
rewriting history.
"""
from collections import defaultdict
from datetime import date, datetime, time, timedelta
from decimal import Decimal, InvalidOperation
import json
import logging
from pathlib import Path

import psycopg

from ..simulator import CHINA, moment
from . import priority_guard
from .inputs import trading_days
from .provider_errors import ProviderFailure
from .research_contract import BUY_PRIORITY_CONTRACT

LOG = logging.getLogger(__name__)
ENGINE = "AI"
VERSION = "candidate-outcomes-v1"
LABEL_VERSION = "touch-2.2-2.0-3d"
TARGET, STOP, SESSIONS = Decimal("0.022"), Decimal("-0.020"), 3
# Product batches collected within this many days hold every session a pending label needs.
BAR_LOOKBACK_DAYS = 10
ROUNDS_PER_TICK = 2
ENTRY_PHASES = priority_guard.ENTRY_PHASES
# Outside the session on trading days; rounds, quotes and maintenance own 09:00-15:10.
ACTIVE_FROM, ACTIVE_UNTIL = time(15, 10), time(23, 30)
MORNING_UNTIL = time(9)
# The ETF history maintenance stores a session's bars at 05:00 on the next trading day.
BARS_READY = time(5)


def _number(value):
    try:
        return Decimal(str(value)) if value is not None and value != "" else None
    except (InvalidOperation, ValueError):
        return None


def _text(value):
    return None if value is None else str(value)


def _json(value):
    """Ledger connections return json/jsonb as text; floats stay exact strings."""
    if value is None:
        return None
    return json.loads(value, parse_float=str) if isinstance(value, (str, bytes)) else value


# ---------------------------------------------------------------- projection

ROUND_SQL = """
SELECT j.report_id, j.trade_date, j.slot, e.at, j.decisions,
  (SELECT jsonb_object_agg(s->>'sector_id', jsonb_build_object(
      'facts', s->'facts', 'prior_active', s->'prior_active', 'held', s->'held',
      'products', s#>'{etf_options,products}'))
     FROM jsonb_array_elements(j.context#>'{analysis,sectors}') s),
  (SELECT jsonb_object_agg(k, jsonb_build_object('phase', v->'phase', 'state', v->'state'))
     FROM jsonb_each(e.payload->'sectors') x(k, v)),
  jsonb_build_object(
      'order', e.payload#>'{input_meta,octop,buy_priority_order}',
      'etfs', e.payload#>'{input_meta,octop,buy_priority_etfs}',
      'warnings', e.payload#>'{input_meta,octop,buy_priority_warnings}',
      'submitted', e.payload#>'{input_meta,octop,buy_priority_submitted}',
      'demoted', e.payload#>'{input_meta,octop,buy_priority_demoted}',
      'guard_version', e.payload#>'{input_meta,octop,buy_priority_guard_version}',
      'choices', e.payload#>'{input_meta,octop,etf_choices}',
      'explanations', (SELECT jsonb_object_agg(k, jsonb_build_object(
            'source', v->'source', 'qualitative_rationale', v->'qualitative_rationale'))
          FROM jsonb_each(e.payload#>'{input_meta,octop,research_explanations}') x(k, v))),
  e.payload#>'{input_meta,octop,discovery}'
FROM native_round_jobs j
JOIN events e ON e.ns = j.ns AND e.kind = 'report' AND e.id = j.report_id
WHERE j.ns = %s AND j.state = 'PUBLISHED'
  AND j.context#>>'{request,buy_priority_contract}' = %s
  AND NOT EXISTS (SELECT 1 FROM candidate_rounds c
                  WHERE c.ns = j.ns AND c.report_id = j.report_id AND c.engine = %s)
ORDER BY j.created_at
LIMIT %s
"""


def candidate_rows(round_):
    """Candidate rows of one committed round: every chosen or READY ETF of its entry sectors."""
    phases = round_.get("phases") or {}
    meta = round_.get("octop") or {}
    sectors = round_.get("sectors") or {}
    decisions = {item.get("sector_id"): item for item in (round_.get("decisions") or []) if isinstance(item, dict)}
    order = meta.get("order") or []
    queued_codes = meta.get("etfs") or {}
    warnings = meta.get("warnings") or {}
    submitted = meta.get("submitted") or {}
    choices = meta.get("choices") or {}
    explanations = meta.get("explanations") or {}
    guarded = meta.get("guard_version") is not None
    valid = [sid for sid in order if sid not in warnings]
    rows = []
    for sid in sorted(sectors):
        info = sectors[sid] or {}
        phase = (phases.get(sid) or {}).get("phase")
        if phase not in ENTRY_PHASES:
            continue
        products = [row for row in (info.get("products") or []) if isinstance(row, dict)]
        chosen = list(choices.get(sid) or [])
        queued = list(queued_codes.get(sid) or [])
        if guarded:
            demotion, source = (meta.get("demoted") or {}).get(sid), "RECORDED"
        else:
            flagged = priority_guard.evaluate(phase, decisions.get(sid, {}), explanations.get(sid),
                                              {"facts": info.get("facts"), "etf_options": {"products": products}},
                                              queued)
            demotion = priority_guard.demotion({sid: flagged} if flagged else {}, sid, queued)[0]
            source = "SHADOW"
        facts = info.get("facts") or {}
        breadth = facts.get("breadth") or {}
        for product in products:
            code = product.get("etf")
            if not isinstance(code, str) or not (product.get("execution_eligibility") == "READY" or code in chosen):
                continue
            in_queue = code in queued
            quote = product.get("quote") or {}
            representation = product.get("representativeness") or {}
            turnover = product.get("observed_turnover") or {}
            rows.append(dict(
                sector_id=sid, etf=code, phase=phase, selected=code in chosen, queued=in_queue,
                queue_position=order.index(sid) + 1 if in_queue and sid in order else None,
                valid_rank=valid.index(sid) + 1 if in_queue and sid in valid else None,
                submitted_rank=submitted.get(sid) if type(submitted.get(sid)) is int else None,
                warning=warnings.get(sid) if in_queue else None,
                demotion=demotion if in_queue else None,
                demotion_source=source if in_queue and demotion else None,
                reference_price=_text(quote.get("price_cny")), quote_observed_at=quote.get("observed_at"),
                features=dict(
                    board_return_ratio=_text(facts.get("board_return_ratio")),
                    board_return_change_ratio=_text(facts.get("board_return_change_ratio")),
                    up_ratio=_text(breadth.get("up_ratio")), median_return=_text(breadth.get("median_return")),
                    etf_pct_chg=_text(quote.get("etf_pct_chg")),
                    matched_weighted_ret=_text(product.get("matched_weighted_ret")),
                    rising_exposure_share=_text(product.get("rising_exposure_share")),
                    known_exposure=_text(representation.get("known_exposure")),
                    exposure_tier=representation.get("exposure_tier"),
                    mean_amount_cny=_text(turnover.get("mean_amount_cny")),
                    price_limit_ratio=_text((product.get("rule") or {}).get("price_limit_ratio")),
                    execution_eligibility=product.get("execution_eligibility"),
                    prior_active=info.get("prior_active"), held=info.get("held")),
            ))
    return rows


def project(ledger, *, limit=ROUNDS_PER_TICK):
    """Project committed rounds not yet recorded; returns the number of rounds stored."""
    with ledger._connect() as conn:
        fetched = conn.execute(ROUND_SQL, (ledger.ns, BUY_PRIORITY_CONTRACT, ENGINE, limit)).fetchall()
    stored = 0
    for report_id, day, slot, at, decisions, sectors, phases, octop, discovery in fetched:
        rows = candidate_rows(dict(decisions=_json(decisions) or [], sectors=_json(sectors) or {},
                                   phases=_json(phases) or {}, octop=_json(octop) or {}))
        published = moment(at)
        with ledger._connect() as conn, conn.transaction():
            inserted = conn.execute(
                """INSERT INTO candidate_rounds (ns, report_id, engine, trade_date, slot, published_at, version, candidates,
                       discovery)
                   VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb) ON CONFLICT DO NOTHING RETURNING report_id""",
                (ledger.ns, report_id, ENGINE, day, slot, published, VERSION, len(rows),
                 None if discovery is None else json.dumps(_json(discovery), ensure_ascii=False))).fetchone()
            if not inserted:
                continue
            for row in rows:
                conn.execute(
                    """INSERT INTO candidate_scores (ns, report_id, engine, sector_id, etf, trade_date, slot, published_at,
                           phase, selected, queued, queue_position, valid_rank, submitted_rank, warning, demotion,
                           demotion_source, reference_price, quote_observed_at, features)
                       VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                       ON CONFLICT DO NOTHING""",
                    (ledger.ns, report_id, ENGINE, row["sector_id"], row["etf"], day, slot, published, row["phase"],
                     row["selected"], row["queued"], row["queue_position"], row["valid_rank"], row["submitted_rank"],
                     row["warning"], row["demotion"], row["demotion_source"], _number(row["reference_price"]),
                     moment(row["quote_observed_at"]) if row["quote_observed_at"] else None,
                     json.dumps(row["features"], ensure_ascii=False)))
            stored += 1
    return stored


# ---------------------------------------------------------------- daily bars

def load_bars(ledger, days, codes, *, as_of=None):
    """Stored TickFlow daily bars of the candidate ETFs as ``{day: {etf: bar}}``.

    A session is present once the latest product batch covers it. An ETF without a row on such a
    session has no bar that day (suspended, or not served by the provider).
    """
    from .etf_statistics import DAILY, PROVIDER
    days, codes = sorted(set(days)), sorted(set(codes))
    if not days or not codes:
        return {}
    with ledger._connect() as conn:
        latest = conn.execute(
            """SELECT scope->>'end_date', collected_at FROM supplier_market_batches
               WHERE provider=%s AND endpoint=%s AND (%s::timestamptz IS NULL OR collected_at<=%s)
               ORDER BY collected_at DESC, batch_id DESC LIMIT 1""",
            (PROVIDER, DAILY, as_of, as_of)).fetchone()
        if not latest or not latest[0] or len(latest[0]) != 8:
            return {}
        rows = conn.execute(
            """SELECT DISTINCT ON (scope->>'ts_code') scope->>'ts_code', body FROM supplier_market_batches
               WHERE provider=%s AND endpoint=%s AND collected_at>=%s AND collected_at<=%s AND scope->>'ts_code'=ANY(%s)
               ORDER BY scope->>'ts_code', collected_at DESC, batch_id DESC""",
            (PROVIDER, DAILY, latest[1] - timedelta(days=BAR_LOOKBACK_DAYS), latest[1], codes)).fetchall()
    covered = f"{latest[0][:4]}-{latest[0][4:6]}-{latest[0][6:]}"
    result = {day: {} for day in days if day <= covered}
    for code, body in rows:
        for row in _json(body).get("rows") or ():
            day = row.get("trade_date")
            values = [_number(row.get(key)) for key in ("open_cny", "high_cny", "low_cny", "close_cny")]
            if day not in result or row.get("code") != code or any(value is None for value in values):
                continue
            opening, high, low, close = values
            if not 0 < low <= min(opening, close) <= max(opening, close) <= high:
                continue
            result[day][code] = dict(open=str(opening), high=str(high), low=str(low), close=str(close),
                                     pre_close=_text(row.get("pre_close_cny")), amount=_text(row.get("amount_cny")))
    return result


# ---------------------------------------------------------------- labels

def label(reference, sessions):
    """Outcome of buying at ``reference`` and following the exit lines over the next sessions.

    ``sessions`` are T+1, T+2, ... daily bars. A bar whose range covers both lines is ``BOTH``
    (order unknown from daily data). Fewer than ``SESSIONS`` bars without a touch is ``None``.
    """
    ref = _number(reference)
    if ref is None or ref <= 0:
        return None
    up, down = ref * (1 + TARGET), ref * (1 + STOP)
    bars = [{key: Decimal(bar[key]) for key in ("open", "high", "low", "close")} for bar in sessions[:SESSIONS]]
    result = dict(sessions=len(bars), touch_first=None, touch_session=None)
    if bars:
        result.update(r_t1_open=bars[0]["open"] / ref - 1, r_t1_close=bars[0]["close"] / ref - 1)
        result.update(r_3d_max=max(bar["high"] for bar in bars) / ref - 1,
                      r_3d_min=min(bar["low"] for bar in bars) / ref - 1,
                      r_last_close=bars[-1]["close"] / ref - 1)
    for index, bar in enumerate(bars, 1):
        if bar["open"] >= up:
            outcome = "TARGET"
        elif bar["open"] <= down:
            outcome = "STOP"
        elif bar["high"] >= up and bar["low"] <= down:
            outcome = "BOTH"
        elif bar["high"] >= up:
            outcome = "TARGET"
        elif bar["low"] <= down:
            outcome = "STOP"
        else:
            continue
        result.update(touch_first=outcome, touch_session=index)
        return result
    if len(bars) >= SESSIONS:
        result["touch_first"] = "TIMEOUT"
    return result


def sessions_after(days, day, count=SESSIONS):
    later = [item for item in days if item > day]
    return later[:count]


def closed_days(days, now):
    """Sessions whose bars may be requested: before today, and before yesterday until 05:00."""
    today = now.date().isoformat()
    ready = [day for day in days if day < today]
    if now.time() < BARS_READY:
        yesterday = (now.date() - timedelta(days=1)).isoformat()
        ready = [day for day in ready if day < yesterday]
    return ready


ACCOUNT_SQL = """
SELECT
  (SELECT jsonb_agg(jsonb_build_object('id', o->>'id', 'state', o->>'state'))
     FROM jsonb_array_elements(body->'orders') o WHERE o->>'action' = 'BUY'),
  (SELECT jsonb_agg(jsonb_build_object('order_id', f->>'order_id', 'day', v->>'day', 'red', v->'sys_risk_at_open'))
     FROM jsonb_each(body->'positions') p(k, v), jsonb_array_elements(v#>'{book,fills}') f WHERE f->>'action' = 'BUY'),
  (SELECT jsonb_agg(jsonb_build_object('order_id', f->>'order_id', 'day', c->>'day', 'red', c->'sys_risk_at_open'))
     FROM jsonb_array_elements(body->'closed_cycles') c, jsonb_array_elements(c#>'{book,fills}') f WHERE f->>'action' = 'BUY'),
  (SELECT jsonb_agg(jsonb_build_object('event', a->>'event', 'etf', a->>'etf', 'reason', a->>'reason'))
     FROM jsonb_array_elements(body->'audit') a WHERE a->>'etf' IS NOT NULL)
FROM v22_accounts WHERE ns = %s
"""

# The live follower started on this day; earlier cycles have no live counterpart to compare with.
LIVE_START = "2026-12-07"


def _live_context(conn, ns):
    """Live follow facts of the namespace, or None when no QMT sync has been stored for it."""
    skipped, followed, held, buy_days, seen = {}, set(), set(), defaultdict(set), False
    if conn.execute("SELECT to_regclass('qmt_live_snapshots')").fetchone()[0] is not None:
        row = conn.execute("SELECT body FROM qmt_live_snapshots WHERE ns=%s ORDER BY snapshot_at DESC LIMIT 1",
                           (ns,)).fetchone()
        if row:
            seen = True
            body = _json(row[0]) or {}
            skipped = body.get("skipped_cycles") if isinstance(body.get("skipped_cycles"), dict) else {}
            followed = set(body.get("follow_cycles") if isinstance(body.get("follow_cycles"), dict) else ())
            held = {p.get("symbol") for p in body.get("strategy_positions") or () if isinstance(p, dict)}
    if conn.execute("SELECT to_regclass('actual_trades')").fetchone()[0] is not None:
        for (raw,) in conn.execute("SELECT body FROM actual_trades WHERE ns=%s", (ns,)).fetchall():
            body = _json(raw) or {}
            if body.get("side") == "BUY":
                seen = True
                buy_days[body.get("etf")].add(str(body.get("executed_at") or "")[:10])
    return dict(skipped=skipped, followed=followed, held=held, buy_days=buy_days) if seen else None


def account_status(conn, ns):
    """Map (report_id, etf) to the live outcome: FILLED, an order state, or the reason the entry did not happen.

    A filled simulated cycle counts as FILLED only when the live account followed it: cycles opened under the
    red light and cycles the follower skipped are reported with their skip reason instead.
    """
    # The live v2.2 account creates its table on initialisation; environments without one have no status.
    if conn.execute("SELECT to_regclass('v22_accounts')").fetchone()[0] is None:
        return {}
    row = conn.execute(ACCOUNT_SQL, (ns,)).fetchone()
    if not row:
        return {}
    orders, held, closed, audit = (_json(value) or [] for value in row)
    live = _live_context(conn, ns)
    status = {}
    for item in audit or []:
        status.setdefault((item.get("event"), item.get("etf")), item.get("reason"))
    for item in orders or []:
        report, _, rest = (item.get("id") or "").partition(":")
        status[(report, rest.rpartition(":")[0])] = item.get("state")
    for item in [*(held or []), *(closed or [])]:
        report, _, rest = (item.get("order_id") or "").partition(":")
        if not rest.endswith(":BUY"):
            continue
        etf, day = rest.rpartition(":")[0], item.get("day") or ""
        key = f"v22:{etf}:{day}"
        if item.get("red") is True:
            outcome = "SKIP_INTRADAY_SYS_RISK"
        elif live is not None and key in live["skipped"]:
            outcome = (live["skipped"][key] or {}).get("reason") or "LIVE_SKIPPED"
        elif live is not None and day >= LIVE_START:
            outcome = ("FILLED" if key in live["followed"] or etf in live["held"] or day in live["buy_days"].get(etf, ())
                       else "LIVE_NOT_FOLLOWED")
        else:
            outcome = "FILLED"
        status[(report, etf)] = outcome
    return status


def refresh_labels(ledger, days, now, report=None):
    """Write outcomes for candidates whose following sessions have stored bars.

    ``report`` optionally receives ``waiting_bars``: the first closed session a pending candidate
    needs that no stored batch covers yet.
    """
    closed = closed_days(days, now)
    with ledger._connect() as conn:
        pending = conn.execute(
            """SELECT s.report_id, s.sector_id, s.etf, s.trade_date::text, s.reference_price, s.engine
               FROM candidate_scores s LEFT JOIN candidate_outcomes o
                 ON o.ns = s.ns AND o.report_id = s.report_id AND o.engine = s.engine
                AND o.sector_id = s.sector_id AND o.etf = s.etf AND o.label_version = %s
               WHERE s.ns = %s AND (o.status IS NULL OR o.status <> 'COMPLETE')""",
            (LABEL_VERSION, ledger.ns)).fetchall()
        accounts = account_status(conn, ledger.ns)
    needed = sorted({day for _, _, _, entry, _, _ in pending for day in sessions_after(days, entry) if day in closed})
    bars = load_bars(ledger, needed, {etf for _, _, etf, _, _, _ in pending})
    if report is not None:
        report["waiting_bars"] = next((day for day in needed if day not in bars), None)
    written = 0
    for report_id, sector_id, etf, entry, reference, engine in pending:
        following = sessions_after(days, entry)
        available = []
        for day in following:
            if day not in bars:
                break
            if etf not in bars[day]:
                available = None
                break
            available.append(bars[day][etf])
        if available is None:
            outcome, status = None, "NO_BAR"
        else:
            outcome = label(reference, available) if available else None
            if not available:
                continue
            status = "COMPLETE" if outcome and outcome["touch_first"] else "PARTIAL"
        with ledger._connect() as conn, conn.transaction():
            values = outcome or {}
            conn.execute(
                """INSERT INTO candidate_outcomes (ns, report_id, engine, sector_id, etf, label_version, status, sessions,
                       r_t1_open, r_t1_close, r_3d_max, r_3d_min, r_last_close, touch_first, touch_session,
                       account_status, labeled_at)
                   VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                   ON CONFLICT (ns, report_id, engine, sector_id, etf, label_version) DO UPDATE SET
                       status=EXCLUDED.status, sessions=EXCLUDED.sessions, r_t1_open=EXCLUDED.r_t1_open,
                       r_t1_close=EXCLUDED.r_t1_close, r_3d_max=EXCLUDED.r_3d_max, r_3d_min=EXCLUDED.r_3d_min,
                       r_last_close=EXCLUDED.r_last_close, touch_first=EXCLUDED.touch_first,
                       touch_session=EXCLUDED.touch_session, account_status=EXCLUDED.account_status,
                       labeled_at=EXCLUDED.labeled_at""",
                (ledger.ns, report_id, engine, sector_id, etf, LABEL_VERSION, status, values.get("sessions", 0),
                 values.get("r_t1_open"), values.get("r_t1_close"), values.get("r_3d_max"), values.get("r_3d_min"),
                 values.get("r_last_close"), values.get("touch_first"), values.get("touch_session"),
                 accounts.get((report_id, etf)), now))
        written += 1
    return written


class CandidateOutcomeRefresh:
    """After-close projection and labelling from stored bars. Off the round path, no provider request."""

    def __init__(self, ledger, calendar_path):
        self.ledger = ledger
        self.calendar = Path(calendar_path)
        self.due = 0
        self.status = None

    def tick(self, monotonic, now=None):
        if monotonic < self.due:
            return self.status
        self.due = monotonic + 300
        now = now or datetime.now(CHINA)
        try:
            days = trading_days(self.calendar)
            today = now.date().isoformat()
            trading_today = today in days
            if trading_today and not (now.time() < MORNING_UNTIL or ACTIVE_FROM <= now.time() <= ACTIVE_UNTIL):
                self.status = dict(state="WAITING_CLOSE")
                return self.status
            projected = project(self.ledger)
            from . import rule_engine
            shadow = rule_engine.project(self.ledger)
            report = {}
            labelled = refresh_labels(self.ledger, days, now, report)
            if projected or shadow:
                self.due = monotonic + 5
            self.status = dict(state="UPDATED" if projected or labelled else "UP_TO_DATE",
                               projected_rounds=projected, shadow_rounds=shadow, labelled=labelled,
                               waiting_bars=report.get("waiting_bars"))
        except (OSError, ValueError, KeyError, TypeError, ArithmeticError, ProviderFailure, psycopg.Error) as exc:
            self.status = dict(state="FAILED", error=type(exc).__name__)
            LOG.warning("candidate outcome refresh failed: %s", type(exc).__name__)
        return self.status


# ---------------------------------------------------------------- read model

SUMMARY_SQL = """
SELECT s.trade_date::text, s.slot, s.report_id, s.sector_id, s.etf, s.phase, s.selected, s.queued, s.queue_position,
       s.valid_rank, s.submitted_rank, s.warning, s.demotion, s.demotion_source, s.reference_price,
       o.status, o.sessions, o.r_t1_open, o.r_t1_close, o.r_3d_max, o.r_3d_min, o.r_last_close, o.touch_first,
       o.touch_session, o.account_status
FROM candidate_scores s
LEFT JOIN candidate_outcomes o ON o.ns = s.ns AND o.report_id = s.report_id AND o.engine = s.engine
     AND o.sector_id = s.sector_id AND o.etf = s.etf AND o.label_version = %s
WHERE s.ns = %s AND s.engine = %s AND s.trade_date BETWEEN %s AND %s
ORDER BY s.published_at DESC, s.queue_position NULLS LAST, s.sector_id, s.etf
"""
FIELDS = ("trade_date", "slot", "report_id", "sector_id", "etf", "phase", "selected", "queued", "queue_position",
          "valid_rank", "submitted_rank", "warning", "demotion", "demotion_source", "reference_price", "status",
          "sessions", "r_t1_open", "r_t1_close", "r_3d_max", "r_3d_min", "r_last_close", "touch_first",
          "touch_session", "account_status")


def bucket(row):
    if row["queued"]:
        position = row["queue_position"] or 0
        return "Q" + str(position) if 1 <= position <= 3 else "Q4+"
    return "SELECTED_NOT_QUEUED" if row["selected"] else "READY_NOT_SELECTED"


def group_stats(rows):
    labelled = [row for row in rows if row["status"] in ("COMPLETE", "PARTIAL") and row["r_t1_close"] is not None]
    decided = [row for row in labelled if row["touch_first"]]

    def share(items, predicate):
        return str((Decimal(sum(1 for item in items if predicate(item))) / len(items)).quantize(Decimal("0.0001"))) \
            if items else None

    def mean(items, key):
        values = [Decimal(str(item[key])) for item in items if item[key] is not None]
        return str((sum(values) / len(values)).quantize(Decimal("0.000001"))) if values else None

    return dict(samples=len(rows), labelled=len(labelled), decided=len(decided),
                target_first=share(decided, lambda r: r["touch_first"] == "TARGET"),
                stop_first=share(decided, lambda r: r["touch_first"] == "STOP"),
                both=share(decided, lambda r: r["touch_first"] == "BOTH"),
                timeout=share(decided, lambda r: r["touch_first"] == "TIMEOUT"),
                t1_up=share(labelled, lambda r: Decimal(str(r["r_t1_close"])) > 0),
                mean_t1_close=mean(labelled, "r_t1_close"), mean_3d_max=mean(labelled, "r_3d_max"),
                mean_3d_min=mean(labelled, "r_3d_min"))


def _leader_rows(rows):
    """Keep at most one representative queued ETF per (report_id, sector_id) for fair AI vs RULE parity."""
    seen, out = set(), []
    for row in rows:
        if not row["queued"]:
            continue
        key = (row["report_id"], row["sector_id"])
        if key in seen:
            continue
        seen.add(key)
        out.append(row)
    return out


def daily_series(rows):
    """Per trade date: mean T+1 close of queued candidates, sector leaders, and queue position 1."""
    days = {}
    leaders = {(r["report_id"], r["sector_id"], r["etf"]) for r in _leader_rows(rows)}
    for row in rows:
        if not row["queued"] or row["r_t1_close"] is None:
            continue
        day = days.setdefault(row["trade_date"], dict(queued=[], leader=[], top=[]))
        value = Decimal(str(row["r_t1_close"]))
        day["queued"].append(value)
        if (row["report_id"], row["sector_id"], row["etf"]) in leaders:
            day["leader"].append(value)
        if row["queue_position"] == 1:
            day["top"].append(value)
    mean = lambda items: str((sum(items) / len(items)).quantize(Decimal("0.000001"))) if items else None
    return [dict(trade_date=day, queued_mean=mean(values["queued"]), queued_n=len(values["queued"]),
                 leader_mean=mean(values["leader"]), leader_n=len(values["leader"]),
                 top_mean=mean(values["top"]), top_n=len(values["top"])) for day, values in sorted(days.items())]


def summary(ledger, start, end, *, limit=200, engine=ENGINE):
    with ledger._connect() as conn:
        raw = conn.execute(SUMMARY_SQL, (LABEL_VERSION, ledger.ns, engine, start, end)).fetchall()
        live = account_status(conn, ledger.ns) if engine == ENGINE else {}
    rows = []
    for values in raw:
        row = dict(zip(FIELDS, values))
        row["account_status"] = live.get((row["report_id"], row["etf"]), row["account_status"])
        for key in ("reference_price", "r_t1_open", "r_t1_close", "r_3d_max", "r_3d_min", "r_last_close"):
            row[key] = None if row[key] is None else str(row[key])
        rows.append(row)
    order = ("Q1", "Q2", "Q3", "Q4+", "SELECTED_NOT_QUEUED", "READY_NOT_SELECTED")
    by_bucket = {name: group_stats([row for row in rows if bucket(row) == name]) for name in order}
    queued = [row for row in rows if row["queued"]]
    reasons = sorted({(row["demotion"] or "").split(":")[0] for row in queued if row["demotion"]})
    by_demotion = {"NOT_DEMOTED": group_stats([row for row in queued if not row["demotion"]])}
    by_demotion.update({reason: group_stats([row for row in queued if (row["demotion"] or "").split(":")[0] == reason])
                        for reason in reasons})
    by_account = {"FILLED": group_stats([row for row in queued if row["account_status"] == "FILLED"]),
                  "NOT_FILLED": group_stats([row for row in queued if row["account_status"] != "FILLED"])}
    from . import rule_engine
    return dict(engine=engine, version=VERSION if engine == ENGINE else rule_engine.VERSION, label_version=LABEL_VERSION,
                label=dict(target=str(TARGET), stop=str(STOP), sessions=SESSIONS),
                range=dict(start=start, end=end), queued=group_stats(queued),
                leader_queued=group_stats(_leader_rows(rows)), by_queue=by_bucket,
                by_demotion=by_demotion, by_account=by_account, daily=daily_series(rows),
                rows=rows[:limit], total_rows=len(rows))


def _range(query, extra=()):
    from urllib.parse import parse_qs
    params = {key: values[-1] for key, values in parse_qs(query or "", strict_parsing=bool(query)).items()}
    if set(params) - {"start", "end", *extra}:
        raise ValueError("unsupported validation query")
    return params


def _dates(params, today):
    end = date.fromisoformat(params["end"]) if params.get("end") else (today or datetime.now(CHINA).date())
    start = date.fromisoformat(params["start"]) if params.get("start") else end - timedelta(days=30)
    if start > end or (end - start).days > 400:
        raise ValueError("invalid validation range")
    return start.isoformat(), end.isoformat()


def read_validation(ledger, query, *, today=None):
    """Return comparison of the AI queue and the shadow rule draft; ``start``/``end`` default to 30 days."""
    from . import rule_engine
    start, end = _dates(_range(query), today)
    engines = {}
    for engine in (ENGINE, rule_engine.ENGINE):
        result = summary(ledger, start, end, engine=engine, limit=0)
        result.pop("rows")
        engines[engine] = result
    agreement = rule_engine.agreement(ledger, start, end, limit=0)
    agreement.pop("recent")
    return dict(range=dict(start=start, end=end), label=engines[ENGINE]["label"], label_version=LABEL_VERSION,
                engines=engines, agreement=agreement, rule_params=dict(version=rule_engine.VERSION, **rule_engine.PARAMS))


def export_validation(ledger, query, *, today=None):
    """Every candidate of both engines with its outcome and news heat, and the round-by-round queue comparison."""
    from . import rule_engine
    from .news_rounds import COMPARE_SQL, news_group
    start, end = _dates(_range(query), today)
    candidates = []
    with ledger._connect() as conn:
        live = account_status(conn, ledger.ns)
        for engine in (ENGINE, rule_engine.ENGINE):
            sql = COMPARE_SQL + " ORDER BY s.published_at, s.queue_position NULLS LAST, s.sector_id, s.etf"
            for values in conn.execute(sql, (LABEL_VERSION, ledger.ns, engine, start, end)).fetchall():
                row = dict(zip(FIELDS + ("window_name", "heat_rank", "heat_pos"), values))
                row = {key: (str(value) if isinstance(value, Decimal) else value) for key, value in row.items()}
                row.update(engine=engine, news_group=news_group(row))
                if engine == ENGINE:
                    row["account_status"] = live.get((row["report_id"], row["etf"]), row["account_status"])
                candidates.append(row)
    rounds = rule_engine.agreement(ledger, start, end, limit=100000)["recent"]
    return dict(range=dict(start=start, end=end), label_version=LABEL_VERSION, candidates=candidates, rounds=rounds)
