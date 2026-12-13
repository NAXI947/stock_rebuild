"""Database-backed delivery, with an independent lease and retry budget."""
from dataclasses import dataclass
import json
from random import uniform
from uuid import uuid4

from ..ledger import encode
from ..simulator import V2_2, moment
from ..v22_views import project_cycles, project_totals
from .market_notices import NOTICE_LUA, notice_body, notice_keys


class DeliveryPermanent(RuntimeError):
    def __init__(self, message, *, receipt=None):
        super().__init__(message)
        self.receipt = receipt


class DeliveryUncertain(RuntimeError):
    def __init__(self, message, *, receipt=None):
        super().__init__(message)
        self.receipt = receipt


@dataclass(frozen=True)
class Delivery:
    id: int
    target: str
    event_key: str
    payload: dict
    token: str
    attempt: int


def claim(ledger, target, *, max_attempts=3, lease_seconds=45):
    token=str(uuid4())
    # An expired QQ lease can conceal an accepted proactive message.
    if target == "octop":
        with ledger._connect() as conn:
            conn.execute(
                """UPDATE outbox SET state='FAILED',error_code='DeliveryUncertain',
                     lease_token=NULL,lease_until=NULL
                   WHERE ns=%s AND target=%s AND state='SENDING'
                     AND lease_until<=clock_timestamp()
                     AND (payload ? 'text' OR coalesce(payload->>'format','') NOT IN ('octop-markdown-v1','qq-template-v2'))""",
                (ledger.ns,target))
    with ledger._connect() as conn, conn.transaction():
        conn.execute(
            """UPDATE outbox SET state='FAILED',error_code='DELIVERY_LEASE_EXPIRED'
               WHERE ns=%s AND target=%s AND state='SENDING'
                 AND lease_until<=clock_timestamp() AND attempts >= %s""",
            (ledger.ns,target,max_attempts),
        )
        row=conn.execute(
            """WITH due AS (
                   SELECT id FROM outbox AS candidate WHERE ns=%s AND target=%s AND attempts<%s
                     AND ((state='PENDING' AND next_attempt<=clock_timestamp()) OR
                          (state='SENDING' AND lease_until<=clock_timestamp()
                           AND (target<>'octop' OR (payload->>'format' IN ('octop-markdown-v1','qq-template-v2') AND NOT (payload ? 'text')))))
                     AND (target<>'octop' OR NOT (starts_with(event_key,'report:') OR starts_with(event_key,'v22-execution:'))
                          OR candidate.id = (
                            SELECT first.id FROM outbox AS first
                             WHERE first.ns=%s AND first.target='octop' AND first.state IN ('PENDING','SENDING')
                               AND (starts_with(first.event_key,'report:') OR starts_with(first.event_key,'v22-execution:'))
                             ORDER BY first.id LIMIT 1))
                   ORDER BY next_attempt,id FOR UPDATE SKIP LOCKED LIMIT 1
               )
               UPDATE outbox SET state='SENDING',attempts=attempts+1,lease_token=%s,
                    lease_until=clock_timestamp()+%s*interval '1 second'
               FROM due WHERE outbox.id=due.id
               RETURNING outbox.id,target,event_key,payload,attempts""",
            (ledger.ns,target,max_attempts,ledger.ns,token,lease_seconds),
        ).fetchone()
    if not row:
        return None
    id,target,key,payload,attempt=row
    return Delivery(id,target,key,json.loads(payload),token,attempt)


def save_qq_text(ledger, event, text, template, *, fallback=False):
    """Freeze the rendered body under the current send lease before the first QQ POST."""
    with ledger._connect() as conn:
        row = conn.execute(
            """UPDATE outbox SET payload=payload || %s::jsonb
               WHERE ns=%s AND id=%s AND target='octop' AND state='SENDING'
                 AND lease_token=%s AND lease_until>clock_timestamp() AND NOT (payload ? 'text')
               RETURNING id""",
            (encode({"text": text, "template": template, "workspace_template_invalid": fallback,
                     "template_fallback": fallback}), ledger.ns, event.id, event.token),
        ).fetchone()
    return row is not None


def finish(ledger, event, error, *, max_attempts=3, retry_delay=10, terminal=False, receipt=None):
    state="SENT" if error is None else "FAILED" if terminal or event.attempt>=max_attempts else "PENDING"
    with ledger._connect() as conn:
        row=conn.execute(
            """UPDATE outbox SET state=%s,lease_token=NULL,lease_until=NULL,error_code=%s,
                 delivered_at=CASE WHEN %s='SENT' THEN clock_timestamp() ELSE NULL END,
                 next_attempt=clock_timestamp()+%s*interval '1 second',delivery_receipt=%s
               WHERE ns=%s AND id=%s AND state='SENDING' AND lease_token=%s
                   AND lease_until>clock_timestamp() RETURNING id""",
            (state,error,state,retry_delay,encode(receipt) if receipt is not None else None,ledger.ns,event.id,event.token),
        ).fetchone()
    return state if row else "LEASE_LOST"


def dispatch(ledger, target, deliver, *, max_attempts=3, retry_delay=10):
    event=claim(ledger,target,max_attempts=max_attempts)
    if not event:
        return "EMPTY"
    receipt = None
    terminal = False
    try:
        receipt = deliver(event)
    except Exception as exc:
        error=type(exc).__name__[:80]
        terminal=isinstance(exc, (DeliveryPermanent, DeliveryUncertain))
        receipt=getattr(exc, "receipt", None)
    else:
        error=None
    return finish(ledger,event,error,max_attempts=max_attempts,
                   retry_delay=uniform(.5, 1.5) * min(60, retry_delay * 2**(event.attempt-1)),terminal=terminal,receipt=receipt)


REDIS_PUBLISH = NOTICE_LUA + """
local old = redis.call('GET', KEYS[1])
if old and old > ARGV[1] then return 0 end
local views = #KEYS - 2
for index=2,views do redis.call('SET',KEYS[index],ARGV[index],'EX',ARGV[views+1]) end
redis.call('SET',KEYS[1],ARGV[1],'EX',ARGV[views+1])
notice(KEYS[views+1],KEYS[views+2],ARGV[views+2],ARGV[views+3])
return 1
"""


ACCOUNT_PUBLISH = """
local old = redis.call('GET',KEYS[1])
if old and tonumber(old) > tonumber(ARGV[1]) then return 0 end
for i=1,3 do redis.call('SET',KEYS[i],ARGV[i],'EX',86400) end
return 1
"""


def _publish_report(cache, ns, prefix, metadata, views):
    keys = [prefix + "snap:hermes:watermark", *(prefix + name for name in views), *notice_keys(ns, "report")]
    values = [metadata["version"], *(encode(dict(metadata=metadata, **body)) for body in views.values()), 86400]
    rid = metadata["report_id"]
    notice = notice_body("report", "etf.rotation.results.v1", rid, metadata["publication_at"])
    cache.eval(REDIS_PUBLISH, len(keys), *keys, *values, rid, notice)


def _publish_live_account(ledger, cache, prefix, account_only):
    from .postgres import BoundConnection

    with ledger._connect() as conn, conn.transaction():
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        row = conn.execute(
            """SELECT body - ARRAY['audit','actions','fills','queue'], config->'calendar'
               FROM v22_accounts WHERE ns=%s""", (ledger.ns,)
        ).fetchone()
        if not row:
            raise ValueError("live v2.2 account is not initialized")
        state, days = json.loads(row[0]), json.loads(row[1])
        report_meta = state.get("view_report")
        if not account_only:
            rid, published, data_as_of, board, window, watermark = conn.execute(
                """SELECT id,at,payload->>'data_as_of',
                          COALESCE(payload->'input_meta'->'etf_recommendations', payload->'input_meta'->'penetration'),
                          payload->'input_meta'->'rotation_window',runs.watermark
                   FROM events JOIN runs USING(ns) WHERE ns=%s AND kind='report'
                   ORDER BY at DESC,id DESC LIMIT 1""", (ledger.ns,)
            ).fetchone()
            report_meta = dict(report_id=rid, publication_at=published, source_observed_at=data_as_of)
            rotation = ledger.rotation_view(BoundConnection(conn), ledger.ns)
            report_views = {
                "snap:hermes:penetration_board": dict(board=json.loads(board) if board else None),
                "snap:sector:chain_1_5d": dict(rotation={k:v for k,v in rotation.items() if v["member"]},
                                               retired={k:v for k,v in rotation.items() if not v["member"]},
                                               rounds=json.loads(window) if window else []),
            }
        elif report_meta is None:
            # Accounts created before view revisions lack a saved publication reference.
            from .postgres import has_report_summary_columns
            if has_report_summary_columns(conn):
                latest = conn.execute("""SELECT id,at,body->>'data_as_of' FROM report_summaries
                                         WHERE ns=%s ORDER BY at DESC,id DESC LIMIT 1""",
                                      (ledger.ns,)).fetchone()
            else:
                latest = conn.execute("""SELECT id,at,payload->>'data_as_of' FROM events
                                         WHERE ns=%s AND kind='report' ORDER BY at DESC,id DESC LIMIT 1""",
                                      (ledger.ns,)).fetchone()
            rid, published, data_as_of = latest or (None, None, None)
            report_meta = dict(report_id=rid, publication_at=published, source_observed_at=data_as_of)

    as_of = state.get("last_event_at") or report_meta["publication_at"]
    revision = state.get("view_revision", 0)
    meta = dict(report_meta, input_kind=ledger.origin, version=as_of, source="v22_accounts",
                account_version=state["version"], account_as_of=as_of, account_revision=revision, trading_days=days)
    # Match the workbench: all active rows, the last 50 closures and 20 cancelled
    # buys. Accuracy below always includes the entire account history.
    cycles = project_cycles(state, moment(as_of), days)
    with cache.pipeline(transaction=True) as batch:
        batch.eval(ACCOUNT_PUBLISH, 3, prefix+"snap:hermes:account_revision", prefix+"snap:hermes:cycle_positions",
                   prefix+"snap:hermes:accuracy_stats", revision, encode(dict(metadata=meta, positions=cycles)),
                   encode(dict(metadata=meta, evaluation=project_totals(state))))
        if not account_only:
            _publish_report(batch, ledger.ns, prefix, dict(report_meta, input_kind=ledger.origin, version=watermark),
                            report_views)
        batch.execute()


def redis_delivery(ledger, cache, event):
    """Publish the committed view even when an old notification is retried."""
    prefix=ledger.settings.redis_prefix
    if ledger.origin=="FROZEN" or ledger.ns != prefix+"baseline":
        prefix+=ledger.ns.removeprefix(prefix)+":"
    if ledger.origin == "LIVE" and ledger.settings.evaluation_rule == V2_2:
        return _publish_live_account(ledger, cache, prefix, getattr(event, "event_key", "").startswith("v22-account:"))
    view=ledger.inspect()
    with ledger._connect() as conn:
        row=conn.execute(
            """SELECT payload FROM events WHERE ns=%s AND kind='report'
               ORDER BY at DESC,id DESC LIMIT 1""",(ledger.ns,),
        ).fetchone()
    report=json.loads(row[0])
    version=view["watermark"]
    # A simultaneous newer report may have appeared after the first read.
    # Retrying produces a consistent replacement.
    if report["at"] > version:
        raise RuntimeError("committed view advanced during Redis delivery")
    metadata=dict(input_kind=ledger.origin,version=version,report_id=report["id"],
                  source_observed_at=report["data_as_of"],publication_at=report["at"])
    _publish_report(cache, ledger.ns, prefix, metadata, {
        "snap:hermes:penetration_board": dict(board=report["input_meta"].get("etf_recommendations") or report["input_meta"].get("penetration")),
        "snap:hermes:cycle_positions": dict(positions=view["cycles"]),
        "snap:hermes:accuracy_stats": dict(evaluation=view["evaluation"]),
        "snap:sector:chain_1_5d": dict(rotation=view["rotation"], retired=view["retired_directions"],
                                      rounds=report["input_meta"].get("rotation_window",[])),
    })
