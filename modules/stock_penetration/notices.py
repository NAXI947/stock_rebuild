"""Transactional outbox dispatcher publishing monotonic datasets notices to Redis Stream."""
from datetime import datetime
import json
from uuid import uuid4

from modules.strategy_hermes.ledger import encode
from modules.strategy_hermes.simulator import CHINA
from modules.strategy_hermes.stage2.market_notices import notice_body, stream_key

from . import DATASET_NAME, TOPIC_DATASETS

# Monotonic numeric revision watermark prevents stale retries from overwriting newer revisions.
STK_PEN_NOTICE_LUA = """
local stream = KEYS[1]
local watermark = KEYS[2]
local rev = tonumber(ARGV[1])
local payload = ARGV[2]
redis.call('PERSIST', stream)
local cur = tonumber(redis.call('GET', watermark) or '0')
if rev > cur then
    redis.call('XADD', stream, 'MAXLEN', 512, '*', 'data', payload)
    redis.call('SET', watermark, tostring(rev), 'EX', 86400)
    return 1
end
return 0
"""


def claim_outbox(ledger, *, max_attempts=3, lease_seconds=45):
    token = str(uuid4())
    with ledger._connect() as conn, conn.transaction():
        conn.execute(
            """UPDATE stk_pen_outbox SET state='FAILED', error_code='DELIVERY_LEASE_EXPIRED'
               WHERE ns=%s AND state='SENDING' AND lease_until<=clock_timestamp() AND attempts>=%s""",
            (ledger.ns, max_attempts),
        )
        row = conn.execute(
            """WITH due AS (
                   SELECT id FROM stk_pen_outbox
                   WHERE ns=%s AND attempts<%s
                     AND ((state='PENDING' AND next_retry_at<=clock_timestamp())
                          OR (state='SENDING' AND lease_until<=clock_timestamp()))
                   ORDER BY next_retry_at, id
                   FOR UPDATE SKIP LOCKED LIMIT 1
               )
               UPDATE stk_pen_outbox SET state='SENDING', attempts=attempts+1,
                   lease_token=%s, lease_until=clock_timestamp() + %s * interval '1 second'
               FROM due WHERE stk_pen_outbox.id = due.id
               RETURNING stk_pen_outbox.id, stk_pen_outbox.event_key, stk_pen_outbox.topic,
                         stk_pen_outbox.dataset, stk_pen_outbox.revision, stk_pen_outbox.observed_at,
                         stk_pen_outbox.payload, stk_pen_outbox.attempts""",
            (ledger.ns, max_attempts, token, lease_seconds),
        ).fetchone()
    if not row:
        return None
    oid, event_key, topic, dataset, revision, observed_at, payload, attempts = row
    return {
        "id": oid,
        "event_key": event_key,
        "topic": topic,
        "dataset": dataset,
        "revision": int(revision),
        "observed_at": observed_at.astimezone(CHINA).isoformat() if isinstance(observed_at, datetime) else str(observed_at),
        "payload": json.loads(payload) if isinstance(payload, (str, bytes)) else (payload or {}),
        "attempts": attempts,
        "token": token,
    }


def dispatch_penetration_notices(ledger, cache, *, max_attempts=3, retry_delay=10):
    """Claim and deliver one pending stk_pen_outbox notice to <ns>:market:stream."""
    with ledger._connect() as conn:
        exists = conn.execute("SELECT to_regclass('stk_pen_outbox')").fetchone()[0]
    if exists is None:
        return "EMPTY"
    event = claim_outbox(ledger, max_attempts=max_attempts)
    if not event:
        return "EMPTY"
    error = None
    receipt = None
    try:
        stream = stream_key(ledger.ns)
        wm_key = ledger.ns + ":market:notice:" + DATASET_NAME + ":rev"
        body = notice_body(TOPIC_DATASETS, DATASET_NAME, str(event["revision"]), event["observed_at"])
        published = cache.eval(STK_PEN_NOTICE_LUA, 2, stream, wm_key, str(event["revision"]), body)
        receipt = {"stream": stream, "published": int(published or 0), "revision": event["revision"]}
    except Exception as exc:
        error = type(exc).__name__[:80]
    state = "SENT" if error is None else ("FAILED" if event["attempts"] >= max_attempts else "PENDING")
    with ledger._connect() as conn:
        row = conn.execute(
            """UPDATE stk_pen_outbox
               SET state=%s, lease_token=NULL, lease_until=NULL, error_code=%s,
                   delivered_at=CASE WHEN %s='SENT' THEN clock_timestamp() ELSE NULL END,
                   next_retry_at=clock_timestamp() + %s * interval '1 second',
                   receipt=%s::jsonb
               WHERE ns=%s AND id=%s AND state='SENDING' AND lease_token=%s
                 AND lease_until>clock_timestamp()
               RETURNING id""",
            (
                state, error, state, min(60, retry_delay * (2 ** (event["attempts"] - 1))),
                encode(receipt) if receipt is not None else None, ledger.ns, event["id"], event["token"],
            ),
        ).fetchone()
    return state if row else "LEASE_LOST"
