"""Persist current market snapshots and reliably publish their change notices."""

import json

from ..ledger import encode, fingerprint
from ..simulator import V2_2, moment
from .market_notices import NOTICE_LUA, notice_body, stream_key
from .outbox import dispatch

MARKET = "market"
LIVE_ETFS = "etf-live"
TARGET = "market-snapshot"

CACHE_LUA = NOTICE_LUA + """
local before=redis.call('GET',KEYS[2])
local revision=tonumber(redis.call('GET',KEYS[3]) or '0')
if before and (before > ARGV[2] or (before == ARGV[2] and revision > tonumber(ARGV[3]))) then return 0 end
redis.call('SET',KEYS[1],ARGV[1],'EX',86400)
redis.call('SET',KEYS[2],ARGV[2],'EX',86400)
redis.call('SET',KEYS[3],ARGV[3],'EX',86400)
notice(KEYS[4],KEYS[5],ARGV[4],ARGV[5])
return 1
"""


def uses_live_etf_feed(ledger):
    return (getattr(ledger, "origin", None) == "LIVE"
            and getattr(getattr(ledger, "settings", None), "evaluation_rule", None) == V2_2)


def read_snapshot(conn, ns, dataset):
    row = conn.execute("SELECT body FROM snapshot_state WHERE ns=%s AND dataset=%s", (ns, dataset)).fetchone()
    return json.loads(row[0]) if row else None


def _save_snapshot(conn, ns, dataset, key, snapshot):
    changed = conn.execute(
        """INSERT INTO snapshot_state VALUES (%s,%s,%s,0,%s)
           ON CONFLICT(ns,dataset) DO UPDATE SET observed_at=excluded.observed_at,
               revision=CASE WHEN snapshot_state.observed_at=excluded.observed_at
                             THEN snapshot_state.revision+1 ELSE 0 END,
               body=jsonb_set(excluded.body,'{revision_seq}',
                    to_jsonb(CASE WHEN snapshot_state.observed_at=excluded.observed_at
                                  THEN snapshot_state.revision+1 ELSE 0 END))
           WHERE snapshot_state.observed_at<=excluded.observed_at
             AND snapshot_state.body->>'snapshot_id' IS DISTINCT FROM excluded.body->>'snapshot_id'
           RETURNING revision""",
        (ns, dataset, snapshot["observed_at"], encode({**snapshot, "revision_seq": 0})),
    ).fetchone()
    if changed:
        snapshot_id = snapshot["snapshot_id"]
        event_key = f"snapshot:{dataset}:{snapshot_id}:{changed[0]}"
        conn.execute(
            """INSERT INTO outbox(ns,report_id,event_key,target,payload) VALUES (%s,%s,%s,%s,%s)
               ON CONFLICT (ns,event_key,target) DO NOTHING""",
            (ns, snapshot_id, event_key, TARGET, encode(dict(dataset=dataset, key=key))),
        )
        return event_key
    return None


# The intraday risk light is a plain monotonic key for the live follower; no market stream notice.
STATE_LUA = """
local before=redis.call('GET',KEYS[2])
if before and before > ARGV[2] then return 0 end
redis.call('SET',KEYS[1],ARGV[1],'EX',86400)
redis.call('SET',KEYS[2],ARGV[2],'EX',86400)
return 1
"""
STATE_DATASETS = ("intraday-risk",)


def redis_market_delivery(ledger, cache, event):
    dataset, key = event.payload["dataset"], event.payload["key"]
    # Older notifications can be coalesced into the latest committed snapshot.
    with ledger._connect() as conn:
        snapshot = read_snapshot(conn, ledger.ns, dataset)
    if dataset in STATE_DATASETS:
        cache.eval(STATE_LUA, 2, key, key + ":observed_at", encode(snapshot), moment(snapshot["observed_at"]).isoformat())
        return
    snapshot_id = snapshot["snapshot_id"]
    observed = snapshot["observed_at"]
    keys = (key, key + ":observed_at", key + ":revision_seq",
            stream_key(ledger.ns), ledger.ns + ":market:notice:" + dataset)
    notice = notice_body("market", "rt_k" if dataset == MARKET else dataset, snapshot_id, observed)
    cache.eval(CACHE_LUA, len(keys), *keys, encode(snapshot), moment(observed).isoformat(),
               snapshot["revision_seq"], snapshot_id, notice)


def dispatch_market(ledger, cache):
    return dispatch(ledger, TARGET, lambda event: redis_market_delivery(ledger, cache, event))


def publish_snapshot(ledger, market, *, key=None):
    key = key or ledger.settings.redis_prefix + "source:market"
    with ledger._connect() as conn, conn.transaction():
        event_key = _save_snapshot(conn, ledger.ns, MARKET, key, market)
        current = read_snapshot(conn, ledger.ns, MARKET)
    return key, bool(event_key), current["snapshot_id"]


def publish_live_etfs(ledger, rows, now, *, issues=None):
    day = now.date().isoformat()
    incoming = {}
    for code, row in rows.items():
        observed = moment(row["observed_at"])
        if observed.date() == now.date() and observed <= now:
            incoming[code] = dict(row, source="tickflow", trade_date=day)
    if not incoming:
        return
    issues = issues or {}
    key = ledger.ns + ":source:" + LIVE_ETFS
    with ledger._connect() as conn, conn.transaction():
        # One writer owns the feed. The lock also serializes direct snapshot imports.
        conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))", (key,))
        previous = read_snapshot(conn, ledger.ns, LIVE_ETFS)
        quotes = dict(previous["quotes"]) if previous and previous["trade_date"] == day else {}
        for code, row in incoming.items():
            if code not in quotes or moment(row["observed_at"]) >= moment(quotes[code]["observed_at"]):
                quotes[code] = row
        if previous and quotes == previous["quotes"] and issues == previous.get("issues", {}):
            return
        observed = max((q["observed_at"] for q in quotes.values()), key=moment)
        snapshot = dict(schema_version="hotspot_market_snapshot_v1",
                        snapshot_id="etf-live-" + fingerprint([quotes, issues])[:32], observed_at=observed,
                        trade_date=day, source="tickflow", mode="PARTIAL_REALTIME", quotes=quotes,
                        received_at=now.isoformat(), issues=issues,
                        sectors=[], quality=dict(etf_quote_count=len(quotes), fresh_etf_count=len(quotes)))
        _save_snapshot(conn, ledger.ns, LIVE_ETFS, key, snapshot)


def merge_market_view(market, live):
    """Combine independent observation times for boards and the live ETF quotes."""
    if not live or market and market["trade_date"] > live["trade_date"]:
        return market
    if not market or market["trade_date"] < live["trade_date"]:
        return live
    quotes = dict(market["quotes"])
    for code, row in live["quotes"].items():
        prior = quotes.get(code)
        if prior is None or moment(row["observed_at"]) >= moment(prior["observed_at"]):
            quotes[code] = {**(prior or {}), **row}
    return dict(market, quotes=quotes,
                snapshot_id="market-" + fingerprint([market["snapshot_id"], live["snapshot_id"]])[:32],
                observed_at=max(market["observed_at"], live["observed_at"], key=moment),
                quality={**market.get("quality", {}), **live["quality"], "etf_quote_count": len(quotes)})
