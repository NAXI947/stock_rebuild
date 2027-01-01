"""D4: Asynchronous report enrichment decoupled from trading publication.

When enabled (`HERMES_ASYNC_REPORT_ENRICHMENT=on`), `PostgresLedger.publish` commits
the formal decision event (`input_meta.detail_status="PENDING"`), account mutations,
execution notices, Redis trading projections and one durable `report_enrichments`
job inside the same atomic transaction, while deferring expensive support-facts
aggregation and QQ research-brief rendering to `enrichment_tick`.

The background lane reads strictly from `frozen_snapshot` and the immutable
`events` row committed at publication time. Retries and terminal failures never
invoke `publish_round`, `account_v22.report`, `allocate` or live-follow emitters.
"""
from contextlib import contextmanager
from datetime import datetime
import json
import logging
import os
from uuid import uuid4

import psycopg

from ..background import periodic
from ..ledger import encode
from ..qq_templates import MESSAGE_FORMAT
from ..simulator import CHINA, Calendar, moment

LOG = logging.getLogger(__name__)
RENDER_VERSION = "report-enrichment-v1"
ENV_FLAG = "HERMES_ASYNC_REPORT_ENRICHMENT"
DETAIL_BANNER_PENDING = "详细报告生成中"
DETAIL_BANNER_FAILED = "详细报告生成失败，当前展示简版"
DEFAULT_LEASE_SECONDS = 60
DEFAULT_MAX_RETRIES = 3


def async_enrichment_enabled(explicit=None):
    """Feature flag: defaults off in test/unset so existing synchronous tests stay green."""
    if explicit is not None:
        return bool(explicit)
    raw = os.environ.get(ENV_FLAG)
    if raw is None or raw.strip() == "":
        return False
    return raw.strip().lower() in ("1", "true", "on", "yes")


def _table_exists(conn):
    row = conn.execute("SELECT to_regclass('report_enrichments')").fetchone()
    return bool(row and row[0])


def _decode(raw):
    if raw is None:
        return None
    return json.loads(raw) if isinstance(raw, (str, bytes)) else raw


def _names_from_mapping(mapping):
    products = (mapping or {}).get("products") if isinstance(mapping, dict) else None
    if not isinstance(products, dict):
        return {}
    return {
        code: prod["name"]
        for code, prod in products.items()
        if isinstance(prod, dict) and isinstance(prod.get("name"), str) and prod["name"].strip()
    }


def build_frozen_snapshot(
    *,
    origin,
    slot,
    trade_date,
    published_at,
    execution_days,
    targets,
    prev_at=None,
    regime=None,
    live_v22=False,
    v22_state=None,
    legacy_orders=None,
    legacy_holdings=None,
    etf_names=None,
    etf_projection=None,
):
    """Capture immutable publication-time inputs for later enrichment rendering."""
    frozen_v22 = None
    if live_v22 and isinstance(v22_state, dict):
        frozen_v22 = {
            "orders": list(v22_state.get("orders") or ()),
            "positions": dict(v22_state.get("positions") or {}),
            "last_event_at": v22_state.get("last_event_at") or published_at,
        }
    names = dict(etf_names or {})
    if not names and isinstance(etf_projection, dict):
        names = _names_from_mapping(etf_projection.get("mapping"))
    return {
        "render_version": RENDER_VERSION,
        "origin": origin,
        "slot": slot,
        "trade_date": trade_date,
        "published_at": published_at,
        "execution_days": list(execution_days),
        "targets": list(targets),
        "prev_at": prev_at,
        "regime": dict(regime or {}),
        "live_v22": bool(live_v22),
        "v22_state": frozen_v22,
        "legacy_orders": [list(o) for o in (legacy_orders or ())],
        "legacy_holdings": list(legacy_holdings or ()),
        "etf_names": names,
        "etf_projection": etf_projection,
    }


def enqueue_enrichment(conn, ns, report_id, snapshot, *, max_retries=DEFAULT_MAX_RETRIES):
    """Insert a PENDING enrichment job inside the publication transaction."""
    conn.execute(
        """INSERT INTO report_enrichments
           (ns, report_id, render_version, status, max_retries, frozen_snapshot, updated_at)
           VALUES (%s, %s, %s, 'PENDING', %s, %s, clock_timestamp())
           ON CONFLICT (ns, report_id, render_version) DO NOTHING""",
        (ns, report_id, RENDER_VERSION, int(max_retries), encode(snapshot)),
    )


def _render_enrichment(published, snapshot):
    """Pure enrichment renderer consuming only immutable publication-time data."""
    from .etf_support_facts import coverage_statistics, support_facts
    from .notifications import visual_brief_sections
    from ..v22_views import qq_buy_plan, qq_orders_and_holdings, report_order_statistics

    at = moment(published["at"])
    trade_days = Calendar(snapshot["execution_days"]).days
    v22_state = snapshot.get("v22_state") if snapshot.get("live_v22") else None
    buy_plan = None
    if v22_state is not None:
        prev_at = moment(snapshot["prev_at"]) if snapshot.get("prev_at") else None
        orders, holdings = qq_orders_and_holdings(
            v22_state,
            published["id"],
            prev_at,
            at,
            trade_days,
            names=snapshot.get("etf_names") or {},
        )
        buy_plan = qq_buy_plan(v22_state, published["id"])
    else:
        orders = [tuple(o) for o in (snapshot.get("legacy_orders") or ())]
        holdings = list(snapshot.get("legacy_holdings") or ())

    representation = None
    proj = snapshot.get("etf_projection")
    input_meta = published.get("input_meta") or {}
    recommendations = input_meta.get("etf_recommendations") or {}
    if isinstance(proj, dict) and proj.get("mapping") and proj.get("policy") is not None:
        order_stats = None
        if v22_state is not None:
            order_stats = dict(
                report_order_statistics(v22_state, published["id"]),
                source="v22_accounts",
                scope="AT_PUBLICATION",
                as_of=v22_state.get("last_event_at") or published["at"],
            )
        legacy_stat_rows = ()
        representation = dict(
            policy=proj["policy"],
            pairs=proj["pairs"],
            current_support=support_facts(
                proj["mapping"],
                proj["pairs"],
                proj["policy"],
                published=published,
                recommendations=recommendations,
            ),
            statistics=coverage_statistics(
                proj["mapping"],
                proj["pairs"],
                published,
                recommendations,
                legacy_stat_rows,
                moment(proj["policy"]["data_cutoff"]),
                proj.get("quote_sectors", ()),
                order_stats=order_stats,
            ),
        )

    regime = snapshot.get("regime") or {}
    sections = visual_brief_sections(
        snapshot["slot"],
        published,
        orders,
        cycles=holdings,
        buy_plan=buy_plan,
        regime=regime.get("market_regime") if not regime.get("flags") else None,
    )
    outbox_payload = {
        "input_kind": snapshot["origin"],
        "report_id": published["id"],
        "published_at": published["at"],
        "trade_date": snapshot["trade_date"],
        "round_slot": snapshot["slot"],
        "format": MESSAGE_FORMAT,
        "template_kind": "research",
        "sections": sections,
        "render_version": RENDER_VERSION,
    }
    return {
        "render_version": RENDER_VERSION,
        "representation": representation,
        "sections": sections,
        "outbox_payload": outbox_payload,
    }


def _enqueue_failure_notice(conn, ns, report_id, slot, error_code):
    from ..qq_message_fields import status_fields

    fields = status_fields(
        "板块轮动·ETF穿透 " + str(slot or ""),
        "FAILED",
        at=datetime.now(CHINA),
        task_id=report_id,
        result="完整报告异步补全失败，已保留简版决策与全部交易记录",
        reason=f"异步增强异常（{error_code}）",
        next_action="交易与风控不受影响；可重试 report_enrichments 补全详情",
        qq="本条为异步报告告警",
    )
    payload = {
        "format": MESSAGE_FORMAT,
        "template_kind": "status",
        "sections": fields,
        "kind": "report_enrichment_failed",
        "report_id": report_id,
    }
    conn.execute(
        """INSERT INTO outbox(ns, report_id, event_key, target, payload)
           VALUES (%s, %s, %s, 'octop', %s)
           ON CONFLICT DO NOTHING""",
        (ns, "enrich-fail:" + report_id, "enrich-fail:" + report_id, encode(payload)),
    )


def enrichment_tick(ledger, *, lease_seconds=DEFAULT_LEASE_SECONDS, renderer=None):
    """Claim and process at most one pending/stale-lease report enrichment job.

    Isolated from trading: never writes orders, cycles, rotation or v22_accounts.
    """
    with ledger._connect() as conn, conn.transaction():
        if not _table_exists(conn):
            return {"state": "UNAVAILABLE"}
        token = uuid4()
        row = conn.execute(
            """WITH picked AS (
                   SELECT ns, report_id, render_version
                   FROM report_enrichments
                   WHERE ns = %s
                     AND retries < max_retries
                     AND (status = 'PENDING'
                          OR (status = 'RUNNING' AND lease_until <= clock_timestamp()))
                   ORDER BY created_at, report_id
                   FOR UPDATE SKIP LOCKED
                   LIMIT 1
               )
               UPDATE report_enrichments r
               SET status = 'RUNNING',
                   lease_token = %s,
                   lease_until = clock_timestamp() + %s * interval '1 second',
                   retries = r.retries + 1,
                   updated_at = clock_timestamp()
               FROM picked
               WHERE (r.ns, r.report_id, r.render_version) = (picked.ns, picked.report_id, picked.render_version)
               RETURNING r.report_id, r.render_version, r.retries, r.max_retries, r.frozen_snapshot""",
            (ledger.ns, token, int(lease_seconds)),
        ).fetchone()
        if row is None:
            return {"state": "IDLE"}
        report_id, render_version, retries, max_retries, raw_snapshot = row
        ev_row = conn.execute(
            "SELECT payload FROM events WHERE ns = %s AND kind = 'report' AND id = %s",
            (ledger.ns, report_id),
        ).fetchone()

    snapshot = _decode(raw_snapshot) or {}
    published = _decode(ev_row[0]) if ev_row else None
    try:
        if published is None:
            raise ValueError("REPORT_EVENT_MISSING")
        render_fn = renderer or _render_enrichment
        content = render_fn(published, snapshot)
        outbox_payload = content["outbox_payload"]
        with ledger._connect() as conn, conn.transaction():
            updated = conn.execute(
                """UPDATE report_enrichments
                   SET status = 'READY',
                       content = %s,
                       error_code = NULL,
                       lease_token = NULL,
                       lease_until = NULL,
                       completed_at = clock_timestamp(),
                       updated_at = clock_timestamp()
                   WHERE ns = %s AND report_id = %s AND render_version = %s
                     AND status = 'RUNNING' AND lease_token = %s
                   RETURNING 1""",
                (encode(content), ledger.ns, report_id, render_version, token),
            ).fetchone()
            if not updated:
                return {"state": "LEASE_LOST", "report_id": report_id}
            if "octop" in (snapshot.get("targets") or ()):
                conn.execute(
                    """INSERT INTO outbox(ns, report_id, event_key, target, payload)
                       VALUES (%s, %s, %s, 'octop', %s)
                       ON CONFLICT DO NOTHING""",
                    (ledger.ns, report_id, "report:" + report_id, encode(outbox_payload)),
                )
        return {"state": "READY", "report_id": report_id, "retries": retries}
    except Exception as exc:
        err = type(exc).__name__
        terminal = retries >= max_retries
        next_status = "FAILED" if terminal else "PENDING"
        LOG.warning("report enrichment %s failed (%s, retry %d/%d)", report_id, err, retries, max_retries)
        with ledger._connect() as conn, conn.transaction():
            conn.execute(
                """UPDATE report_enrichments
                   SET status = %s,
                       error_code = %s,
                       lease_token = NULL,
                       lease_until = NULL,
                       updated_at = clock_timestamp()
                   WHERE ns = %s AND report_id = %s AND render_version = %s
                     AND status = 'RUNNING' AND lease_token = %s""",
                (next_status, err[:64], ledger.ns, report_id, render_version, token),
            )
            if terminal:
                _enqueue_failure_notice(conn, ledger.ns, report_id, snapshot.get("slot"), err[:64])
        return {"state": next_status, "report_id": report_id, "error": err[:64], "retries": retries}


def read_enrichment(conn, ns, report_id, *, render_version=RENDER_VERSION):
    """Read enrichment state for display without affecting trading or historical events."""
    if not _table_exists(conn):
        return None
    row = conn.execute(
        """SELECT status, retries, max_retries, error_code, content, completed_at
           FROM report_enrichments
           WHERE ns = %s AND report_id = %s AND render_version = %s""",
        (ns, report_id, render_version),
    ).fetchone()
    if row is None:
        return None
    status, retries, max_retries, error_code, content, completed_at = row
    banner = (
        DETAIL_BANNER_PENDING
        if status in ("PENDING", "RUNNING")
        else DETAIL_BANNER_FAILED
        if status == "FAILED"
        else None
    )
    return {
        "detail_status": status,
        "detail_banner": banner,
        "retries": retries,
        "max_retries": max_retries,
        "error_code": error_code,
        "content": _decode(content) if content is not None else None,
        "completed_at": completed_at.isoformat() if completed_at else None,
    }


def merge_detail_enrichment(conn, ns, report_id, detail):
    """Attach enrichment status and completed representation onto a report detail dict."""
    info = read_enrichment(conn, ns, report_id)
    if info is None:
        return detail
    out = dict(detail)
    out["detail_status"] = info["detail_status"]
    out["detail_banner"] = info["detail_banner"]
    out["detail_retries"] = info["retries"]
    if info["error_code"]:
        out["detail_error"] = info["error_code"]
    if info["detail_status"] == "READY" and isinstance(info.get("content"), dict):
        rep = info["content"].get("representation")
        if rep is not None:
            meta = dict(out.get("input_meta") or {})
            meta["representation"] = rep
            meta["detail_status"] = "READY"
            out["input_meta"] = meta
    return out


@contextmanager
def enrichment_lane(ledger, paused, *, args=None):
    """Background daemon lane inside worker for draining report_enrichments."""
    if (
        ledger.origin != "LIVE"
        or not hasattr(ledger, "_connect")
        or (args is not None and (getattr(args, "once", False) or getattr(args, "octop_stdio", False)))
    ):
        yield lambda: {}
        return

    def tick(stop):
        if stop.is_set() or paused():
            return {}
        try:
            res = enrichment_tick(ledger)
            return {"report_enrichment": res} if res.get("state") not in ("IDLE", "UNAVAILABLE") else {}
        except (psycopg.Error, OSError, ValueError, KeyError, TypeError) as exc:
            return {"report_enrichment": {"state": "UNAVAILABLE", "error": type(exc).__name__}}

    with periodic("report-enrichment", tick, interval=2, drain_seconds=60) as status:
        yield status
