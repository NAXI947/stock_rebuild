"""One bounded acquisition plan for the legacy windows and both stock simulations."""
from concurrent.futures import ThreadPoolExecutor
import json
import logging
from datetime import datetime, timedelta

from ..ledger import fingerprint
from ..simulator import moment, CHINA
from .bulk_collect import RequestLog
from .feed_reuse import recent, in_flight
from .market_bootstrap import normalize_tickflow, normalize_tickflow_depth_five, ProbeError
from .market_snapshots import read_snapshot, LIVE_ETFS, uses_live_etf_feed
from .penetration_collect import BATCH_SIZE, QUOTE_SYMBOL_LIMIT, _save_observation, _emit_dataset_outbox

LOG = logging.getLogger(__name__)


def missing(codes, data, starts, now, static=False):
    return sorted(code for code in codes if code not in data or data[code]["quality"] != "VALID"
                  or (static and not all(data[code]["payload"].get(k) for k in ("tick_size", "limit_up", "limit_down")))
                  or (not static and (moment(data[code]["source"]) <= starts[code] or
                      now-moment(data[code]["source"]) >= timedelta(seconds=5))))


def observation(s, dataset, item, at, day, batch):
    src = moment(item["source_at"] if dataset == "DEPTH" else item["observed_at"])
    if src.date().isoformat() != day or not 0 <= (at-src).total_seconds() <= 10:
        return None
    return dict(symbol=s, dataset=dataset, trade_date=day, source_at=src, received_at=at, available_at=at,
                payload=item, batch_id=batch, payload_hash=fingerprint(item), provider="tickflow:shared",
                quality=item.get("quality", "VALID"), unit=item.get("unit","CNY_SHARES"),
                lot_multiplier=item.get("lot_multiplier", 1))


def read_data(conn, ns, day, wanted, now):
    result = {k:{} for k in ("QUOTE", "DEPTH", "INSTRUMENT")}
    if not wanted:
        return result
    rows = conn.execute("""SELECT DISTINCT ON(dataset,symbol) dataset,symbol,batch_id,source_at,
        received_at,available_at,quality,payload FROM stk_pen_observations
        WHERE ns=%s AND trade_date=%s AND symbol=ANY(%s) AND available_at<=%s
        AND source_at<=received_at AND received_at<=available_at AND
        ((dataset IN ('QUOTE','DEPTH') AND source_at >= %s) OR dataset='INSTRUMENT')
        ORDER BY dataset,symbol,source_at DESC,available_at DESC,id DESC""",
        (ns,day,sorted(wanted),now,now-timedelta(seconds=10))).fetchall()
    for dataset,s,batch,src,rec,at,quality,payload in rows:
        result[dataset][s] = dict(batch=batch,source=src.isoformat(),received=rec.isoformat(),
                                  available=at.isoformat(),quality=quality,payload=json.loads(payload) if isinstance(payload,str) else payload)
    return result


class FrameBatch:
    def __init__(self, collector, now, key, end, paused, *, clock=None):
        self.collector, self.paused, self.end = collector, paused, end
        self.ledger = collector.ledger
        self.clock = clock or (lambda: datetime.now(CHINA))
        self.day, self.ns = now.date().isoformat(), self.ledger.ns
        self.key = key
        # A retry can cross a wall-clock boundary. Keep the original decision slot.
        self.log = RequestLog(self.ledger, "dual:"+fingerprint([self.ns, self.day, key]))
        self.stats = dict(calls={}, errors=[], requests=[], cached={}, shared={}, old=[])
        self.old = {}
        self.starts = {}
        self.instruments = set()
        self.priority = set()
        self.order = {}
        # 第一期最小帧诊断：记录各数据集需求、最终输入与延迟归属，随帧事务写入 diag_v1。
        self.diag_required = {}
        self.diag_data = {}
        self.diag_deferred = {}
        self.live_etf_feed = False

    def legacy(self, ids):
        if not ids:
            return
        from modules.stock_penetration.entry import select_first_valid_pair
        from modules.stock_penetration.sampling import _fetch_obs_for_window
        now = self.clock()
        with self.ledger._connect() as conn:
            for i,syms,fields,start in conn.execute("""SELECT id,symbols,fields,not_before
                FROM stk_pen_demands WHERE ns=%s AND id=ANY(%s) AND purpose IN ('MAIN','R2')
                AND trade_date=%s AND status='PENDING' AND attempts<6 AND not_before<%s
                AND deadline_at>%s AND (next_retry_at IS NULL OR next_retry_at<=%s)""",
                (self.ns,ids,self.day,now,now,now)).fetchall():
                syms = json.loads(syms) if isinstance(syms,str) else syms
                self.stats["old"].append(i)
                if "INSTRUMENT" in fields:
                    self.instruments.update(syms)
                for sym in syms:
                    q,b = _fetch_obs_for_window(conn,self.ns,self.day,sym,start,now)
                    if select_first_valid_pair(q,b,start,now)[2]:
                        self.old[sym] = max(start, self.old.get(sym,start))

    def _share(self, dataset, codes, *, wait=0.4):
        if not codes or dataset == "INSTRUMENT":
            return []
        now = self.clock()
        new = []
        if dataset == "QUOTE":
            with self.ledger._connect() as conn:
                live = read_snapshot(conn,self.ns,LIVE_ETFS)
                if getattr(self.ledger,"origin",None)=="LIVE":
                    # The research producer may already have committed the same
                    # snapshot before this process (re)started.
                    batch = conn.execute("""SELECT batch_id,collected_at,body->'quotes'
                        FROM supplier_market_batches WHERE provider='tickflow' AND endpoint='stock_quotes'
                        AND scope->>'trade_date'=%s AND collected_at BETWEEN %s AND %s
                        ORDER BY collected_at DESC LIMIT 1""",(self.day,now-timedelta(seconds=5),now)).fetchone()
                    if batch and batch[2]:
                        stored=json.loads(batch[2]) if isinstance(batch[2],str) else batch[2]
                        for sym in set(codes).intersection(stored):
                            q=stored[sym]
                            if q and q.get("observed_at"):
                                new.append(observation(sym,dataset,dict(q,code=sym),batch[1],self.day,batch[0]))
            if live and live.get("trade_date")==self.day:
                recv = moment(live.get("received_at") or live["observed_at"])
                for s in set(codes).intersection(live["quotes"]):
                    q = dict(live["quotes"][s],code=s)
                    new.append(observation(s,dataset,q,recv,self.day,live["snapshot_id"]))
        # Do not duplicate the persisted observation with a different in-memory ID.
        ready={o["symbol"] for o in new if o and o["source_at"]>self.starts[o["symbol"]]
               and now-o["source_at"]<timedelta(seconds=5)}
        codes=[s for s in codes if s not in ready]
        for feed in (("ETF","STOCK") if dataset == "QUOTE" else ("DEPTH",)):
            if not codes:
                break
            recv, raw = recent(self.collector.tickflow_config_path,feed,now,wait=wait)
            if not raw:
                continue
            try:
                if feed == "DEPTH":
                    items = normalize_tickflow_depth_five(raw, codes, recv)[0]
                else:
                    wanted = set(codes)
                    body = {"data":[r for r in raw["data"] if r.get("symbol") in wanted]}
                    if not body["data"]:
                        continue
                    items = {r["code"]:r for r in normalize_tickflow(body,codes,recv,stock_universe=True)[0]}
                for s,item in items.items():
                    new.append(observation(s,dataset,item,recv,self.day,fingerprint([feed,recv.isoformat(),s,item])))
            except (ProbeError, ValueError, KeyError, TypeError):
                LOG.warning("Rejected shared %s observation", feed)
        return [o for o in new if o and o["source_at"]>self.starts[o["symbol"]]]

    def _save(self, obs):
        if not obs:
            return
        at = self.clock()
        with self.ledger._connect() as conn, conn.transaction():
            refs = []
            for o in obs:
                if o["received_at"]>at:
                    continue
                o["available_at"] = at
                row = _save_observation(conn,self.ns,o)
                if row:
                    refs.append(row[0])
            if refs:
                _emit_dataset_outbox(conn,self.ns,"dual-obs:"+fingerprint(refs),self.key,at,{"stored":len(refs)})

    def read(self, wanted):
        with self.ledger._connect() as conn:
            return read_data(conn,self.ns,self.day,wanted,self.clock())

    def fetch(self, dataset, wanted, starts, etfs=()):
        static = dataset == "INSTRUMENT"
        symbols = set(wanted) | (self.instruments if static else set(self.old))
        # Each demand owns its lower bound. A deadline cannot stand in for an
        # absent demand (e.g. a fresh quote already waiting at frame start).
        self.starts = {} if static else {
            s:max(source[s] for source in (starts,self.old) if s in source) for s in symbols
        }
        self.stats.setdefault("bounds",{})[dataset] = dict(deadline=self.end.isoformat(),
            starts={s:self.starts[s].isoformat() for s in symbols} if not static else {})
        self.diag_required[dataset] = sorted(symbols)
        data = self.read(symbols)[dataset]
        needs = missing(symbols,data,self.starts,self.clock(),static)
        self.stats["cached"][dataset] = len(symbols)-len(needs)
        shared = self._share(dataset,needs)
        if shared:
            self._save(shared)
            data = self.read(symbols)[dataset]
            needs = missing(symbols,data,self.starts,self.clock(),static)
        self.stats["shared"][dataset] = max(0,len(symbols)-len(needs)-self.stats["cached"][dataset])
        if dataset == "QUOTE":
            self.live_etf_feed = uses_live_etf_feed(self.ledger)
            if self.live_etf_feed:
                # Never start a second ETF feed. Piggyback missing parents on a
                # stock request only if the request stays in the same price tier.
                stocks = [s for s in needs if s not in etfs]
                parents = [s for s in needs if s in etfs]
                if not stocks or len(stocks) <= QUOTE_SYMBOL_LIMIT < len(needs):
                    needs = stocks
                elif parents:
                    self.stats["parent_piggyback"] = parents
        # A timed-out wait defers missing symbols, without racing an unfinished producer.
        config = self.collector.tickflow_config_path
        for feed in (("ETF","STOCK") if dataset=="QUOTE" else ("DEPTH",) if dataset=="DEPTH" else ()):
            if in_flight(config,feed):
                before = len(needs)
                kept = [s for s in needs if (feed=="ETF" and s not in etfs) or (feed=="STOCK" and s in etfs)]
                self.diag_deferred.setdefault(dataset,{}).update({s:"IN_FLIGHT" for s in needs if s not in set(kept)})
                needs = kept
                if len(needs)<before:
                    self.stats["errors"].append(feed+":IN_FLIGHT")
        if dataset!="QUOTE":
            needs.sort(key=lambda x: (x not in self.priority,x not in self.old,self.order.get(x,9999),x))
        if dataset=="QUOTE" and self.live_etf_feed and not any(s not in etfs for s in needs):
            needs = []
        fn = {"QUOTE": self.collector._fetch_quotes, "DEPTH":self.collector._fetch_depth,
              "INSTRUMENT":self.collector._fetch_instruments}[dataset]
        size = BATCH_SIZE.get(dataset,len(needs) or 1)
        for pos in range(0,len(needs),size):
            batch = needs[pos:pos+size]
            timeout = min(3., (self.end-self.clock()).total_seconds())
            if timeout < .25 or self.paused():
                self.stats["errors"].append(dataset+":WINDOW_CLOSED")
                self.diag_deferred.setdefault(dataset,{}).update({s:"WINDOW_CLOSED" for s in needs[pos:]})
                break
            scope = {"dataset":dataset,"codes":batch}
            if dataset=="DEPTH":
                # Reserve twelve ETF monitor slots plus two for concurrent maintenance.
                with self.ledger._connect() as conn:
                    used = conn.execute("""SELECT count(*) FROM collection_requests
                        WHERE source='tickflow:dual:DEPTH' AND started_at>=clock_timestamp()-interval '60 seconds'""").fetchone()[0]
                if used>=16:
                    self.stats["errors"].append("DEPTH:BUDGET_EXHAUSTED")
                    self.stats.setdefault("deferred",[]).extend(needs[pos:])
                    self.diag_deferred.setdefault(dataset,{}).update({s:"BUDGET_EXHAUSTED" for s in needs[pos:]})
                    break
            def call():
                ref, obs = fn(batch,self.day,timeout=timeout)
                self._save(obs)
                return dict(scope,batch=ref,count=len(obs))
            try:
                self.log.call("tickflow:dual:"+dataset,scope,call,
                              limit={"QUOTE":1,"DEPTH":2,"INSTRUMENT":1}[dataset], audit=scope)
            except Exception as exc:
                self.stats["errors"].append(dataset+":"+type(exc).__name__)
                self.stats.setdefault("deferred",[]).extend(batch)
                self.diag_deferred.setdefault(dataset,{}).update({s:"PROBE_ERROR" for s in batch})
                details = getattr(exc, "details", None)
                diag = details.get("diagnostics") if isinstance(details, dict) else None
                if isinstance(diag, dict):
                    LOG.warning("Dynamic batch %s failed (%s phase=%s elapsed_ms=%s fresh=%s err=%s)",
                                dataset, type(exc).__name__, diag.get("phase"),
                                diag.get("elapsed_ms"), diag.get("fresh_connection"),
                                diag.get("error_class"))
                else:
                    LOG.warning("Dynamic batch %s failed (%s)", dataset, type(exc).__name__)
        data = self.read(symbols)[dataset]
        self.diag_data[dataset] = data
        return data

    def books_and_rules(self, extra, held, starts):
        # Each lane owns its bounds and diagnostics. One durable per-frame
        # RequestLog budget covers retries regardless of thread scheduling.
        if not (extra or self.old) or not (extra or held or self.instruments):
            return self.fetch("DEPTH", extra, starts), self.fetch("INSTRUMENT", extra | held, starts)
        other = FrameBatch(self.collector, self.clock(), self.key, self.end, self.paused, clock=self.clock)
        other.day, other.log = self.day, self.log
        other.instruments, other.priority = self.instruments, self.priority
        other.order, other.old = self.order, self.old
        with ThreadPoolExecutor(max_workers=1, thread_name_prefix="dual-rules") as pool:
            pending = pool.submit(other.fetch, "INSTRUMENT", extra | held, starts)
            books = self.fetch("DEPTH", extra, starts)
            rules = pending.result()
        for field in ("bounds", "cached", "shared"):
            self.stats[field].update(other.stats[field])
        for field in ("errors", "deferred"):
            if other.stats.get(field):
                self.stats.setdefault(field, []).extend(other.stats[field])
        for field in ("diag_required", "diag_data", "diag_deferred"):
            getattr(self,field).update(getattr(other,field))
        return books, rules

    def refresh_quotes(self, quotes):
        """Recheck shared results after book latency without another supplier call."""
        bounds = self.stats["bounds"]["QUOTE"]["starts"]
        if not bounds or self.paused() or self.clock() >= self.end:
            return quotes
        self.starts = {s:moment(t) for s,t in bounds.items()}
        wanted = missing(bounds, quotes, self.starts, self.clock())
        if not wanted:
            return quotes
        self._save(self._share("QUOTE", wanted, wait=0))
        latest = self.read(set(bounds))["QUOTE"]
        merged = dict(quotes)
        for code, q in latest.items():
            if q["quality"] == "VALID" and (code not in quotes or moment(q["source"]) > moment(quotes[code]["source"])):
                merged[code] = q
        self.stats["refreshed"] = sum(merged[s] is not quotes.get(s) for s in merged)
        self.diag_data["QUOTE"] = merged
        return merged

    def _usable(self, obs, start, now, static):
        """与 read_data/missing 同口径：决策时点该证券的输入是否可用。"""
        if not obs or obs.get("quality") != "VALID":
            return False
        if static:
            return all(obs["payload"].get(k) for k in ("tick_size", "limit_up", "limit_down"))
        src, rec, at = moment(obs["source"]), moment(obs["received"]), moment(obs["available"])
        return (src.date() == now.date() and src <= rec <= at <= now
                and now - src <= timedelta(seconds=10) and (start is None or src > start))

    def _drop_code(self, o, start, now, static):
        if not o:
            return "NEVER_SEEN"
        if o["quality"] != "VALID":
            return "QUALITY_INVALID"
        src, rec, at = o["source"], o["received"], o["available"]
        if src.date() != now.date() or not src <= rec <= at <= now:
            return "TIME_ORDER_INVALID"
        if static:
            return "QUALITY_INVALID"  # 静态资料齐全性由 _usable 判定，缺失即质量不合格
        if start is not None and src <= start:
            return "NOT_AFTER_START"
        if now - src > timedelta(seconds=10):
            return "OLDER_THAN_10S"
        return "QUALITY_INVALID"

    def _fetch_status(self, dataset, s, etfs, request, o):
        if dataset == "QUOTE" and self.live_etf_feed and s in etfs and not request and not self.diag_deferred.get(dataset, {}).get(s):
            return "SKIPPED_LIVE_ETF_FEED"
        deferred = self.diag_deferred.get(dataset, {}).get(s)
        if deferred == "IN_FLIGHT":
            return "DEFERRED_IN_FLIGHT"
        if deferred == "BUDGET_EXHAUSTED":
            return "DEFERRED_BUDGET"
        if deferred == "WINDOW_CLOSED":
            return "DEFERRED_WINDOW"
        if request:
            if request.get("status") == "FAILED":
                return "FETCH_FAILED"
            return "FETCHED_STALE" if o else "FETCH_EMPTY"
        if deferred == "PROBE_ERROR":
            return "FETCH_FAILED"
        return None

    def diag(self, conn, now, etfs):
        """随帧事务组装最小输入诊断 diag_v1：仅记录缺失或被过滤的证券，无缺失时为空字典。"""
        datasets = {}
        for dataset in ("QUOTE", "DEPTH", "INSTRUMENT"):
            required = self.diag_required.get(dataset)
            if required is None:
                continue
            static = dataset == "INSTRUMENT"
            data = self.diag_data.get(dataset, {})
            bounds = self.stats.get("bounds", {}).get(dataset, {})
            starts = {s: moment(v) for s, v in (bounds.get("starts") or {}).items()}
            usable, missing = 0, []
            for s in required:
                if self._usable(data.get(s), starts.get(s), now, static):
                    usable += 1
                else:
                    missing.append(s)
            last = {}
            if missing:
                for s, batch, src, rec, at, quality in conn.execute("""SELECT DISTINCT ON(symbol)
                        symbol,batch_id,source_at,received_at,available_at,quality
                        FROM stk_pen_observations
                        WHERE ns=%s AND trade_date=%s AND dataset=%s AND symbol=ANY(%s) AND available_at<=%s
                        ORDER BY symbol,source_at DESC,available_at DESC,id DESC""",
                        (self.ns, self.day, dataset, missing, now)).fetchall():
                    last[s] = dict(batch=batch, source=src, received=rec, available=at, quality=quality)
            requests = {}
            for item in self.stats.get("requests", []):
                if item.get("dataset") == dataset:
                    for s in item.get("codes") or []:
                        requests[s] = item
            entries = {}
            for s in missing:
                o, start = last.get(s), starts.get(s)
                entry = dict(role="PARENT" if dataset == "QUOTE" and s in etfs else "STOCK",
                             start_bound=start.isoformat() if start else None,
                             drop_code=self._drop_code(o, start, now, static),
                             last_source_at=None, last_received_at=None, last_available_at=None,
                             last_batch_id=None, quality=None,
                             fetch_status=self._fetch_status(dataset, s, etfs, requests.get(s), o))
                if o:
                    entry.update(last_source_at=o["source"].isoformat(), last_received_at=o["received"].isoformat(),
                                 last_available_at=o["available"].isoformat(), last_batch_id=o["batch"], quality=o["quality"])
                entries[s] = entry
            datasets[dataset] = dict(deadline=bounds.get("deadline"), required_count=len(required),
                                     usable_count=usable, missing_symbols=entries)
        return dict(diag_version="v1", live_etf_feed_enabled=self.live_etf_feed, datasets=datasets)

    def receipts(self,conn):
        """Count the durable supplier attempts, even if an earlier ledger transaction rolled back."""
        self.stats.update(run_key=self.log.run_key,calls={},requests=[])
        for source,key,status,body,started,finished in conn.execute("""SELECT source,request_key,status,result,
                started_at,finished_at FROM collection_requests WHERE run_key=%s ORDER BY started_at,request_key""",
                (self.log.run_key,)):
            dataset=source.rsplit(":",1)[-1]
            data=json.loads(body) if isinstance(body,str) else body or {}
            self.stats["calls"][dataset]=self.stats["calls"].get(dataset,0)+1
            item=dict(dataset=dataset,codes=[],batch=None,count=0)
            item.update(data)
            item.update(request_id=key,status=status,started_at=started.isoformat(),
                        finished_at=finished.isoformat() if finished else None)
            self.stats["requests"].append(item)

    def finish(self, conn):
        if self.stats["old"]:
            conn.execute("""UPDATE stk_pen_demands SET attempts=attempts+1,shared_demand_ref=%s,
                next_retry_at=%s WHERE ns=%s AND id=ANY(%s) AND status='PENDING' AND attempts<6""",
                (self.key,self.clock()+timedelta(seconds=3),self.ns,self.stats["old"]))
