"""Shared collector adapter fulfilling stk_pen_demands and status observations.

All external HTTP calls live here (never inside modules/stock_penetration).
Uses the worker credentials and bounded demand attempts. Observations and Outbox
commit atomically.
"""
from datetime import datetime
from decimal import Decimal
import json
import logging
import re
from time import monotonic
from urllib.parse import urlencode
from urllib.request import Request

from ..ledger import encode, fingerprint
from ..simulator import CHINA, moment
from .market_bootstrap import (
    ProbeError,
    TICKFLOW_URL,
    fetch,
    instant,
    normalize_tickflow,
    normalize_tickflow_depth_five,
    tickflow_config,
)
from .market_snapshots import LIVE_ETFS, read_snapshot
from .tushare_transport import post_json as tushare_post_json

# CN Pro published modes: https://backend.tickflow.org/v1/plans-detail
# POST /instruments allows 1000 symbols per the TickFlow OpenAPI.
BATCH_SIZE = {"INSTRUMENT": 1000, "DEPTH": 100, "KLINE_1M": 100}
QUOTE_SYMBOL_LIMIT = 100

LOG = logging.getLogger(__name__)
SYMBOL_RE = re.compile(r"[0-9]{6}\.(?:SH|SZ)\Z")


def _emit_dataset_outbox(conn, ns, event_key, aggregate_id, observed_at, payload):
    conn.execute(
        """INSERT INTO stk_pen_outbox (ns, event_key, topic, dataset, aggregate_id, observed_at, payload)
           VALUES (%s, %s, 'datasets', 'stock-penetration', %s, %s, %s::jsonb)
           ON CONFLICT (ns, event_key) DO NOTHING""",
        (ns, event_key, str(aggregate_id), observed_at, encode(payload)),
    )


def _save_observation(conn, ns, obs):
    return conn.execute(
        """INSERT INTO stk_pen_observations (
               ns, batch_id, dataset, symbol, trade_date, source_at, received_at, available_at,
               provider, unit, lot_multiplier, quality, payload_hash, payload
           ) VALUES (%s,%s,%s,%s,%s::date,%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb)
           ON CONFLICT (ns, batch_id, dataset, symbol) DO NOTHING
           RETURNING id""",
        (
            ns, obs["batch_id"], obs["dataset"], obs["symbol"], obs["trade_date"],
            obs["source_at"], obs["received_at"], obs["available_at"], obs["provider"],
            obs["unit"], obs.get("lot_multiplier"), obs["quality"],
            obs["payload_hash"], encode(obs["payload"]),
        ),
    ).fetchone()


def collect_daily_status(store, tushare_config_path, trade_date_str, *, timeout=15):
    """Collect Tushare Pro stock_st and suspend_d daily status lists into stk_pen_status_observations.

    Note: suspend_d is day-level only and NEVER marks intraday halt coverage COMPLETE.
    """
    from pathlib import Path
    cfg = json.loads(Path(tushare_config_path).read_text(encoding="utf-8"))
    t_compact = trade_date_str.replace("-", "")
    results = {}
    received = datetime.now(CHINA)

    def _call(api_name, fields):
        override = (cfg.get("api_overrides") or {}).get(api_name) or {}
        url = override.get("base_url", cfg.get("base_url", "https://api.tushare.pro"))
        token = override.get("token", cfg.get("token"))
        payload = {"api_name": api_name, "token": token, "params": {"trade_date": t_compact}, "fields": fields}
        return tushare_post_json(url, payload, config=cfg, store=store, timeout=timeout, protocols="=http,https")

    for api_name, fields, mapper in (
        ("stock_st", "ts_code,name,trade_date,type,type_name", "ST"),
        ("suspend_d", "ts_code,trade_date,suspend_timing,suspend_type", "SUSPEND"),
    ):
        source = f"tushare:{api_name}"
        try:
            body = _call(api_name, fields)
            if type(body.get("code")) is not int or body["code"] != 0:
                raise ProbeError(f"{api_name} rejected: code={body.get('code')}")
            data = body.get("data") or {}
            cols = data.get("fields") or []
            items = data.get("items") or []
            batch_id = fingerprint([source, t_compact, cols, items])
            now_avail = datetime.now(CHINA)
            day_start = moment(f"{trade_date_str}T00:00:00+08:00")
            day_end = moment(f"{trade_date_str}T23:59:59+08:00")
            with store._connect() as conn, conn.transaction():
                # Coverage marker row.
                conn.execute(
                    """INSERT INTO stk_pen_status_observations (
                           ns, trade_date, symbol, source, valid_from, valid_to, revision,
                           status_type, status_value, source_at, received_at, available_at,
                           coverage_batch_id, completeness, source_revision, raw_ref
                       ) VALUES (%s,%s::date,'*',%s,%s,%s,0,'COVERAGE','COMPLETE',%s,%s,%s,%s,'COMPLETE',%s,%s::jsonb)
                       ON CONFLICT (ns, trade_date, symbol, source, valid_from, revision) DO NOTHING""",
                    (
                        store.ns, trade_date_str, source, day_start, day_end,
                        received, received, now_avail, batch_id, batch_id[:16],
                        encode({"row_count": len(items), "fields": cols}),
                    ),
                )
                for values in items:
                    row = dict(zip(cols, values, strict=True))
                    sym = row.get("ts_code")
                    if not isinstance(sym, str) or not SYMBOL_RE.fullmatch(sym):
                        continue
                    if mapper == "ST":
                        stype, sval = "ST", str(row.get("type") or "ST").upper()
                    else:
                        sus_t = str(row.get("suspend_type") or "S").upper()
                        stype = "RESUME" if sus_t == "R" else "SUSPEND"
                        sval = sus_t
                    conn.execute(
                        """INSERT INTO stk_pen_status_observations (
                               ns, trade_date, symbol, source, valid_from, valid_to, revision,
                               status_type, status_value, source_at, received_at, available_at,
                               coverage_batch_id, completeness, source_revision, raw_ref
                           ) VALUES (%s,%s::date,%s,%s,%s,%s,0,%s,%s,%s,%s,%s,%s,'COMPLETE',%s,%s::jsonb)
                           ON CONFLICT (ns, trade_date, symbol, source, valid_from, revision) DO NOTHING""",
                        (
                            store.ns, trade_date_str, sym, source, day_start, day_end,
                            stype, sval, received, received, now_avail, batch_id, batch_id[:16],
                            encode(row),
                        ),
                    )
            results[api_name] = {"status": "COMPLETE", "rows": len(items), "batch_id": batch_id}
        except Exception as exc:
            LOG.warning("Daily status collection failed for %s: %s", api_name, type(exc).__name__)
            results[api_name] = {"status": "FAILED", "error": type(exc).__name__}
    return results


def ingest_shared_intraday_status(store, trade_date_str, *, source, valid_from, valid_to,
                                  completeness="COMPLETE", events=(), raw_ref=None, available_at=None):
    """Persist an authorized shared intraday halt/resume coverage batch (spec §4.2.1)."""
    if not source.startswith("intraday:"):
        raise ValueError("intraday status source must start with 'intraday:'")
    now = available_at or datetime.now(CHINA)
    serial_events = [
        {k: (v.isoformat() if isinstance(v, datetime) else v) for k, v in ev.items()}
        for ev in events
    ]
    batch_id = fingerprint([source, trade_date_str, valid_from.isoformat(), valid_to.isoformat(), serial_events])
    with store._connect() as conn, conn.transaction():
        conn.execute(
            """INSERT INTO stk_pen_status_observations (
                   ns, trade_date, symbol, source, valid_from, valid_to, revision,
                   status_type, status_value, source_at, received_at, available_at,
                   coverage_batch_id, completeness, source_revision, raw_ref
               ) VALUES (%s,%s::date,'*',%s,%s,%s,0,'COVERAGE',%s,%s,%s,%s,%s,%s,%s,%s::jsonb)
               ON CONFLICT (ns, trade_date, symbol, source, valid_from, revision) DO NOTHING""",
            (
                store.ns, trade_date_str, source, valid_from, valid_to,
                completeness, now, now, now, batch_id, completeness, batch_id[:16],
                encode(raw_ref or {"event_count": len(events)}),
            ),
        )
        for ev in events:
            conn.execute(
                """INSERT INTO stk_pen_status_observations (
                       ns, trade_date, symbol, source, valid_from, valid_to, revision,
                       status_type, status_value, source_at, received_at, available_at,
                       coverage_batch_id, completeness, source_revision, raw_ref
                   ) VALUES (%s,%s::date,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb)
                   ON CONFLICT (ns, trade_date, symbol, source, valid_from, revision) DO NOTHING""",
                (
                    store.ns, trade_date_str, ev["symbol"], source, ev["valid_from"],
                    ev.get("valid_to"), int(ev.get("revision", 0)), ev["status_type"],
                    ev["status_value"], ev.get("source_at", now), now, now, batch_id,
                    completeness, ev.get("source_revision"), encode(ev.get("raw_ref") or {}),
                ),
            )
    return batch_id


class SharedPenetrationCollector:
    """Shared TickFlow collector fulfilling stk_pen_demands outside DB transactions."""

    def __init__(self, ledger, tickflow_config_path, *, tushare_config_path=None):
        self.ledger = ledger
        self.tickflow_config_path = tickflow_config_path
        self.tushare_config_path = tushare_config_path
        self.stats = {"physical_requests": 0, "cache_hits": 0, "failures": 0}
        self._daily_status_done_dates = set()
        self._daily_status_retry_after = {}
        self._demand_retry_after = {}

    def ensure_daily_status(self, trade_date_str):
        """Ensure Tushare stock_st + suspend_d COMPLETE coverage exists for trade_date_str."""
        if trade_date_str in self._daily_status_done_dates:
            return {"status": "CACHED"}
        with self.ledger._connect() as conn:
            present = {
                r[0]
                for r in conn.execute(
                    """SELECT source FROM stk_pen_status_observations
                       WHERE ns=%s AND trade_date=%s::date AND symbol='*'
                         AND status_type='COVERAGE' AND completeness='COMPLETE'
                         AND source IN ('tushare:stock_st', 'tushare:suspend_d')""",
                    (self.ledger.ns, trade_date_str),
                ).fetchall()
            }
        if {"tushare:stock_st", "tushare:suspend_d"} <= present:
            self._daily_status_done_dates.add(trade_date_str)
            return {"status": "READY"}
        if not self.tushare_config_path or monotonic() < self._daily_status_retry_after.get(trade_date_str, 0.0):
            return {"status": "BACKOFF"}
        res = collect_daily_status(self.ledger, self.tushare_config_path, trade_date_str)
        if all((res.get(k) or {}).get("status") == "COMPLETE" for k in ("stock_st", "suspend_d")):
            self._daily_status_done_dates.add(trade_date_str)
        else:
            self._daily_status_retry_after[trade_date_str] = monotonic() + 300.0
        return res

    def _headers(self):
        return (
            ("Content-Type", "application/json"),
            ("Accept", "application/json"),
            ("User-Agent", "stock-v4-tickflow-client/1.0"),
            ("x-api-key", tickflow_config(self.tickflow_config_path)),
        )

    def _fetch_instruments(self, symbols, trade_date_str, *, timeout=15):
        req = Request(
            TICKFLOW_URL.removesuffix("/quotes") + "/instruments",
            method="POST",
            data=encode({"symbols": symbols}).encode(),
            headers=dict(self._headers()),
        )
        self.stats["physical_requests"] += 1
        body = fetch(req, timeout=timeout)
        received = datetime.now(CHINA)
        batch_id = fingerprint(["tickflow", "instruments", trade_date_str, body])
        obs_list = []
        for row in body.get("data") or ():
            sym = row.get("symbol")
            if not isinstance(sym, str) or sym not in symbols:
                continue
            ext = row.get("ext") or {}
            payload = {
                "symbol": sym,
                "name": row.get("name"),
                "type": row.get("type"),
                "tick_size": None if ext.get("tick_size") is None else str(ext["tick_size"]),
                "limit_up": None if ext.get("limit_up") is None else str(ext["limit_up"]),
                "limit_down": None if ext.get("limit_down") is None else str(ext["limit_down"]),
                "listing_date": ext.get("listing_date"),
                "normal_price_limit": ext.get("limit_up") is not None and ext.get("limit_down") is not None,
            }
            obs_list.append({
                "batch_id": batch_id,
                "dataset": "INSTRUMENT",
                "symbol": sym,
                "trade_date": trade_date_str,
                "source_at": received,
                "received_at": received,
                "available_at": received,
                "provider": "tickflow",
                "unit": "CNY",
                "lot_multiplier": 1,
                "quality": "VALID" if payload["normal_price_limit"] else "PARTIAL",
                "payload_hash": fingerprint(payload),
                "payload": payload,
            })
        return batch_id, obs_list

    def _fetch_quotes(self, symbols, trade_date_str, *, timeout=15):
        pool = len(symbols) > QUOTE_SYMBOL_LIMIT
        scope = {"universes": ["CN_Equity_A", "CN_ETF"]} if pool else {"symbols": symbols}
        req = Request(
            TICKFLOW_URL,
            method="POST",
            data=encode(scope).encode(),
            headers=dict(self._headers()),
        )
        self.stats["physical_requests"] += 1
        body = fetch(req, timeout=timeout)
        received = datetime.now(CHINA)
        if pool:
            wanted = set(symbols)
            body = {"data": [q for q in body["data"] if q.get("symbol") in wanted]}
        rows, issues = normalize_tickflow(body, symbols, received, stock_universe=True)
        batch_id = fingerprint(["tickflow", "quotes", symbols, body])
        obs_list = []
        for row in rows:
            sym = row["code"]
            s_at = moment(row["observed_at"])
            obs_list.append({
                "batch_id": batch_id,
                "dataset": "QUOTE",
                "symbol": sym,
                "trade_date": trade_date_str,
                "source_at": s_at,
                "received_at": received,
                "available_at": received,
                "provider": "tickflow",
                "unit": "CNY_SHARES",
                "lot_multiplier": 1,
                "quality": "VALID",
                "payload_hash": fingerprint(row),
                "payload": row,
            })
        return batch_id, obs_list

    def _fetch_depth(self, symbols, trade_date_str, *, timeout=15):
        url = TICKFLOW_URL.removesuffix("/quotes") + "/depth/batch?" + urlencode({"symbols": ",".join(symbols)}, safe=",")
        req = Request(url, headers=dict(self._headers()))
        self.stats["physical_requests"] += 1
        body = fetch(req, timeout=timeout)
        received = datetime.now(CHINA)
        accepted, issues = normalize_tickflow_depth_five(body, symbols, received)
        batch_id = fingerprint(["tickflow", "depth5", symbols, body])
        obs_list = []
        for sym, item in accepted.items():
            s_at = moment(item["source_at"])
            obs_list.append({
                "batch_id": batch_id,
                "dataset": "DEPTH",
                "symbol": sym,
                "trade_date": trade_date_str,
                "source_at": s_at,
                "received_at": received,
                "available_at": received,
                "provider": "tickflow",
                "unit": item["unit"],
                "lot_multiplier": item["lot_multiplier"],
                "quality": item["quality"],
                "payload_hash": fingerprint(item),
                "payload": item,
            })
        return batch_id, obs_list

    def _fetch_klines_1m(self, symbols, trade_date_str, *, etf=False, universe=False):
        from .shared_minutes import time_bounds, etf_units
        bounds = time_bounds(trade_date_str)
        base_url = TICKFLOW_URL.removesuffix("/quotes") + "/klines/batch?"
        if universe:
            base_url = TICKFLOW_URL.removesuffix("/quotes") + "/klines/intraday/universe?"
        merged_data = {}
        for i in range(0, 1 if universe else len(symbols), BATCH_SIZE["KLINE_1M"]):
            chunk = symbols[i : i + BATCH_SIZE["KLINE_1M"]]
            url = base_url + urlencode(
                dict(bounds, period="1m", count="245", **(
                    {"universes": "CN_ETF"} if universe else {"symbols": ",".join(chunk), "adjust": "none"})), safe=","
            )
            req = Request(url, headers=dict(self._headers()))
            self.stats["physical_requests"] += 1
            body = fetch(req, timeout=20)
            part = body.get("data") or {}
            if isinstance(part, dict):
                merged_data.update(part)
        received = datetime.now(CHINA)
        batch_id = fingerprint(["tickflow", "klines_1m", trade_date_str, merged_data])
        obs_list = []
        for sym in (sorted(merged_data) if universe else symbols):
            if not SYMBOL_RE.fullmatch(sym):
                continue
            series = merged_data.get(sym)
            if not isinstance(series, dict):
                continue
            ts_list = series.get("timestamp") or []
            if not all(len(series.get(k) or []) == len(ts_list)
                       for k in ("open", "close", "high", "low", "amount", "volume")):
                continue
            bars = []
            for i, ts_ms in enumerate(ts_list):
                try:
                    dt = moment(instant(ts_ms, received, milliseconds=True))
                except ProbeError:
                    continue
                if dt > received or dt.date().isoformat() != trade_date_str:
                    continue
                try:
                    op,hi,lo,cl,vol,amt = [Decimal(str(series[k][i])) for k in
                                             ("open","high","low","close","volume","amount")]
                    if (not all(n.is_finite() for n in (op,hi,lo,cl,vol,amt)) or
                            not (0 < lo <= min(op,cl) <= max(op,cl) <= hi) or min(vol,amt)<0):
                        continue
                except ArithmeticError:
                    continue
                bars.append({
                    "bar_at": dt.isoformat(),
                    "open": str(series["open"][i]),
                    "high": str(series["high"][i]),
                    "low": str(series["low"][i]),
                    "close": str(series["close"][i]),
                    "volume": str(series["volume"][i]),
                    "amount": str(series["amount"][i]),
                })
            if not bars:
                continue
            bars = sorted({b["bar_at"]: b for b in bars}.values(), key=lambda b: b["bar_at"])
            unit, multiplier = etf_units(bars) if etf else ("CNY_LOT_100", 100)
            payload = {"symbol": sym, "trade_date": trade_date_str, "period": "1m", "adjust": "none", "bars": bars}
            obs_list.append({
                "batch_id": batch_id,
                "dataset": "KLINE_1M",
                "symbol": sym,
                "trade_date": trade_date_str,
                "source_at": moment(bars[-1]["bar_at"]),
                "received_at": received,
                "available_at": received,
                "provider": "tickflow",
                "unit": unit,
                "lot_multiplier": multiplier,
                "quality": "VALID",
                "payload_hash": fingerprint(payload),
                "payload": payload,
            })
        return batch_id, obs_list

    def fulfill_klines(self, ids, *, paused):
        """Merge compatible end-of-day requests, retry only missing symbols."""
        ns = self.ledger.ns
        groups = {}
        with self.ledger._connect() as conn:
            rows = conn.execute("""SELECT id,trade_date,symbols FROM stk_pen_demands
                WHERE ns=%s AND id=ANY(%s) AND purpose='KLINE_T1' AND status='PENDING'
                AND attempts<3 AND not_before<=clock_timestamp() ORDER BY id""", (ns, ids)).fetchall()
        for key, day, raw in rows:
            if monotonic() >= self._demand_retry_after.get(key, 0):
                groups.setdefault(day, {})[key] = set(json.loads(raw) if isinstance(raw, str) else raw)
        for day, requests in groups.items():
            if paused():
                return
            symbols = set.union(*requests.values())
            with self.ledger._connect() as conn:
                present = {r[0] for r in conn.execute("""SELECT DISTINCT symbol FROM stk_pen_observations
                    WHERE ns=%s AND trade_date=%s AND dataset='KLINE_1M' AND quality='VALID'
                    AND symbol=ANY(%s) AND available_at<=clock_timestamp()
                    AND source_at<=received_at AND received_at<=available_at
                    AND payload->>'period'='1m' AND payload->>'adjust'='none'""",
                    (ns, day, sorted(symbols))).fetchall()}
            missing = sorted(symbols - present)
            self.stats["cache_hits"] += len(present)
            batches, observations = [], []
            # TickFlow instruments are current-day metadata. Never relabel them for old sessions.
            if day == datetime.now(CHINA).date():
                with self.ledger._connect() as conn:
                    needed = [r[0] for r in conn.execute("""SELECT DISTINCT e.symbol
                        FROM stk_pen_entries e WHERE e.ns=%s AND e.asset_type='STOCK'
                        AND e.status='FILLABLE' AND e.symbol=ANY(%s) AND NOT EXISTS (
                            SELECT 1 FROM stk_pen_observations o WHERE o.ns=e.ns AND o.symbol=e.symbol
                            AND o.trade_date=%s AND o.dataset='INSTRUMENT' AND o.quality='VALID')
                        ORDER BY e.symbol""", (ns,sorted(symbols),day)).fetchall()]
                for start in range(0, len(needed), BATCH_SIZE["INSTRUMENT"]):
                    if paused():
                        return
                    try:
                        batch, items = self._fetch_instruments(needed[start:start+BATCH_SIZE["INSTRUMENT"]], day.isoformat())
                        batches.append(batch)
                        observations.extend(items)
                    except Exception as exc:
                        self.stats["failures"] += 1
                        LOG.warning("Instrument batch failed: %s", type(exc).__name__)
            for start in range(0, len(missing), BATCH_SIZE["KLINE_1M"]):
                if paused():
                    break
                try:
                    batch, items = self._fetch_klines_1m(missing[start:start+BATCH_SIZE["KLINE_1M"]], day.isoformat())
                    batches.append(batch)
                    observations.extend(items)
                except Exception as exc:
                    self.stats["failures"] += 1
                    LOG.warning("Minute batch failed: %s", type(exc).__name__)
            stopped = paused()
            with self.ledger._connect() as conn, conn.transaction():
                for obs in observations:
                    if obs["dataset"] == "KLINE_1M":
                        present.add(obs["symbol"])
                    _save_observation(conn, ns, obs)
                if observations:
                    _emit_dataset_outbox(conn, ns, "minutes:"+fingerprint(batches), min(requests),
                                         datetime.now(CHINA), {"batches": batches, "demands": sorted(requests)})
                for key, wanted in requests.items():
                    if stopped and not wanted <= present:
                        continue
                    conn.execute("""UPDATE stk_pen_demands SET attempts=attempts+1,
                        status=CASE WHEN %s THEN 'DONE' WHEN attempts>=2 THEN 'FAILED' ELSE 'PENDING' END,
                        shared_demand_ref=%s WHERE ns=%s AND id=%s AND status='PENDING'""",
                        (wanted <= present, fingerprint(batches), ns, key))
                    self._demand_retry_after[key] = monotonic()+60

    def fulfill_intraday(self, ids, *, paused):
        """Union only already-open MAIN/R2 windows. Each window is settled separately."""
        from modules.stock_penetration import MAX_RECEIVE_LATENCY_SECONDS, MAX_QUOTE_BOOK_SKEW_SECONDS
        from modules.stock_penetration.entry import select_first_valid_pair
        from modules.stock_penetration.sampling import _fetch_obs_for_window

        ns = self.ledger.ns
        now = datetime.now(CHINA)
        with self.ledger._connect() as conn:
            rows = conn.execute("""SELECT id,report_fk,symbols,fields,not_before,deadline_at
                FROM stk_pen_demands WHERE ns=%s AND id=ANY(%s) AND trade_date=%s
                AND purpose IN ('MAIN','R2') AND status='PENDING' AND attempts<6
                AND not_before<%s AND deadline_at>%s ORDER BY deadline_at,id LIMIT 20""",
                (ns,ids,now.date(),now,now)).fetchall()
            allowed = [r for r in rows if self._demand_retry_after.get(r[0],0)<=monotonic()]
            if not allowed or paused():
                return {"status":"NO_DUE_DEMAND"}
            wanted, instruments = set(), set()
            for key, _, raw, fields, start, end in allowed:
                syms = set(json.loads(raw) if isinstance(raw,str) else raw)
                if "INSTRUMENT" in (json.loads(fields) if isinstance(fields,str) else fields):
                    instruments.update(syms)
                for sym in syms - wanted:
                    quotes, books = _fetch_obs_for_window(conn,ns,now.date().isoformat(),sym,start,now)
                    if select_first_valid_pair(quotes,books,start,now)[2]:
                        wanted.add(sym)
                    else:
                        self.stats["cache_hits"] += 1
            if instruments:
                instruments.difference_update(r[0] for r in conn.execute("""SELECT DISTINCT symbol
                    FROM stk_pen_observations WHERE ns=%s AND dataset='INSTRUMENT' AND trade_date=%s
                    AND symbol=ANY(%s) AND quality='VALID' AND available_at<=%s""",
                    (ns,now.date(),sorted(instruments),now)).fetchall())
        demand_ids = [r[0] for r in allowed]
        for key in demand_ids:
            self._demand_retry_after[key] = monotonic()+3
        d_id, report_fk = allowed[0][:2]
        not_before = max(r[4] for r in allowed)
        deadline_at = min(r[5] for r in allowed)
        trade_date_str = now.date().isoformat()
        symbols = sorted(wanted)
        collected = []
        batches = []
        # Reuse already-committed LIVE_ETFS snapshot quotes if they fall strictly inside (not_before, deadline_at].
        remaining_quote_syms = list(symbols)
        if symbols:
            try:
                with self.ledger._connect() as conn:
                    live = read_snapshot(conn, self.ledger.ns, LIVE_ETFS)
                if live and live.get("trade_date") == trade_date_str:
                    reused = []
                    recv = moment(live.get("received_at") or live["observed_at"])
                    for sym in list(remaining_quote_syms):
                        q = (live.get("quotes") or {}).get(sym)
                        if not q:
                            continue
                        s_at = moment(q["observed_at"])
                        if (not_before < s_at <= recv <= now and (recv-s_at).total_seconds() <= MAX_RECEIVE_LATENCY_SECONDS
                                and (now-s_at).total_seconds() < MAX_QUOTE_BOOK_SKEW_SECONDS):
                            reused.append({
                                "batch_id": live["snapshot_id"],
                                "dataset": "QUOTE",
                                "symbol": sym,
                                "trade_date": trade_date_str,
                                "source_at": s_at,
                                "received_at": recv,
                                "available_at": recv,
                                "provider": "tickflow:live_etf_shared",
                                "unit": "CNY_SHARES",
                                "lot_multiplier": 1,
                                "quality": "VALID",
                                "payload_hash": fingerprint(q),
                                "payload": dict(q, code=sym),
                            })
                            remaining_quote_syms.remove(sym)
                            self.stats["cache_hits"] += 1
                    collected.extend(reused)
                    if reused:
                        batches.append(live["snapshot_id"])
            except (KeyError, ValueError, TypeError):
                LOG.warning("Invalid shared ETF quote snapshot")

        for field_name, fn, syms in (
            ("INSTRUMENT", self._fetch_instruments, sorted(instruments)),
            ("QUOTE", self._fetch_quotes, remaining_quote_syms),
            ("DEPTH", self._fetch_depth, symbols),
        ):
            if not syms:
                continue
            size = len(syms) if field_name == "QUOTE" else BATCH_SIZE[field_name]
            for offset in range(0, len(syms), size):
                if paused() or datetime.now(CHINA) >= deadline_at:
                    break
                try:
                    bid, obs_list = fn(syms[offset:offset+size], trade_date_str)
                    batches.append(bid)
                    collected.extend(obs_list)
                except Exception as exc:
                    self.stats["failures"] += 1
                    LOG.warning("Penetration %s fetch failed: %s", field_name, type(exc).__name__)

        # T2 atomic commit: observations + Outbox together.
        stored = 0
        now_db = datetime.now(CHINA)
        with self.ledger._connect() as conn, conn.transaction():
            for obs in collected:
                res = _save_observation(conn, self.ledger.ns, obs)
                if res:
                    stored += 1
            if stored > 0:
                _emit_dataset_outbox(
                    conn, self.ledger.ns,
                    f"obs:{d_id}:{fingerprint(batches)[:16]}",
                    report_fk, now_db,
                    {"demand_ids": demand_ids, "batches": batches, "stored": stored},
                )
            conn.execute("""UPDATE stk_pen_demands SET shared_demand_ref=%s,attempts=attempts+1
                WHERE ns=%s AND id=ANY(%s) AND status='PENDING'""",
                (fingerprint(batches),ns,demand_ids))
        return {"status": "COLLECTED", "stored": stored, "batches": batches}
