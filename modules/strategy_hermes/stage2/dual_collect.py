"""One bounded acquisition plan for the legacy windows and both stock simulations."""
import json
import logging
from datetime import datetime, timedelta

from ..ledger import fingerprint
from ..simulator import moment, CHINA
from .bulk_collect import RequestLog
from .feed_reuse import recent, in_flight
from .market_bootstrap import normalize_tickflow, normalize_tickflow_depth_five, ProbeError
from .market_snapshots import read_snapshot, LIVE_ETFS, uses_live_etf_feed
from .penetration_collect import BATCH_SIZE, _save_observation, _emit_dataset_outbox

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

    def _share(self, dataset, codes):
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
            recv, raw = recent(self.collector.tickflow_config_path,feed,now)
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
        data = self.read(symbols)[dataset]
        needs = missing(symbols,data,self.starts,self.clock(),static)
        self.stats["cached"][dataset] = len(symbols)-len(needs)
        shared = self._share(dataset,needs)
        if shared:
            self._save(shared)
            data = self.read(symbols)[dataset]
            needs = missing(symbols,data,self.starts,self.clock(),static)
        self.stats["shared"][dataset] = max(0,len(symbols)-len(needs)-self.stats["cached"][dataset])
        if dataset == "QUOTE" and uses_live_etf_feed(self.ledger):
            # The existing 5s monitor owns the live ETF universe. Never race it.
            needs = [s for s in needs if s not in etfs]
        # A timed-out wait defers missing symbols, without racing an unfinished producer.
        config = self.collector.tickflow_config_path
        for feed in (("ETF","STOCK") if dataset=="QUOTE" else ("DEPTH",) if dataset=="DEPTH" else ()):
            if in_flight(config,feed):
                before = len(needs)
                needs = [s for s in needs if (feed=="ETF" and s not in etfs) or (feed=="STOCK" and s in etfs)]
                if len(needs)<before:
                    self.stats["errors"].append(feed+":IN_FLIGHT")
        if dataset!="QUOTE":
            needs.sort(key=lambda x: (x not in self.priority,x not in self.old,self.order.get(x,9999),x))
        fn = {"QUOTE": self.collector._fetch_quotes, "DEPTH":self.collector._fetch_depth,
              "INSTRUMENT":self.collector._fetch_instruments}[dataset]
        size = BATCH_SIZE.get(dataset,len(needs) or 1)
        for pos in range(0,len(needs),size):
            batch = needs[pos:pos+size]
            timeout = min(3., (self.end-self.clock()).total_seconds())
            if timeout < .25 or self.paused():
                self.stats["errors"].append(dataset+":WINDOW_CLOSED")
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
                LOG.warning("Dynamic batch %s failed (%s)", dataset,type(exc).__name__)
        return self.read(symbols)[dataset]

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
