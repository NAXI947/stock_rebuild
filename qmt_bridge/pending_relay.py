"""Windows relay: SFTP pending/control -> shared memory -> QMT; QMT log -> receipts/heartbeat.

The relay never decides to trade or to cancel. It forwards server parents and server CANCEL
controls, applies local checks that can only tighten (scope, day, expiry, session, link state,
fuses), and reports broker facts read from the QMT FormulaOutput log:
  * HSHM lines from SHM_READER_MODEL (order/cancel calls, rejects, liveness)
  * HERMES_POS frames from QMT_POSITION_READONLY_MODEL (orders and deals with remark = userOrderId)
Receipts are qmt_bridge_v2 ORDER_STATE messages, stored in SQLite before upload.
"""
import argparse
import json
import os
import re
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D, ROUND_HALF_UP
from pathlib import Path

from .protocol import FINAL, clock, dump, load, require, scope as proto_scope, validate
from .chain_log import ChainLog
from .shm_protocol import user_order_id

SH = timezone(timedelta(hours=8))
HB_NAME = re.compile(r"hb_([0-9]+)\.json$")


def machine_source():
    """state_source token identifying this PC (protocol token: [A-Za-z0-9_-])."""
    name = re.sub(r"[^A-Za-z0-9_-]", "-", os.environ.get("COMPUTERNAME") or "pc")[:40] or "pc"
    return "relay-" + name
HSHM = re.compile(r"HSHM (ALIVE|ORDER|DRYRUN|REJECT|CANCEL_SKIP|CANCEL|INIT|ALIGN|CRC_FAIL)((?: [a-z_]+=\S*)*)")
MODEL_NAME = re.compile(r"([^\\/\s]+)\.py_[0-9]+")      # QMT log: ...\\SHM_READER_MODEL_ACTION.py_00030044, output = ...
LINE_TS = re.compile(r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})")
FRAME = re.compile(r"HERMES_POS_SNAP_BEGIN ([0-9a-f]{8}) (\{.*?\}) HERMES_POS_SNAP_END")
QMT_FINAL = {56: "FILLED", 53: "PARTIAL_CANCELLED", 54: "CANCELLED", 57: "REJECTED"}
QMT_PARTIAL = {55, 52}
LINK_FILE_STATES = ("ACTIVE", "EXIT_ONLY", "STOPPED")

DEFAULTS = dict(
    poll_seconds=1.0,
    heartbeat_seconds=5,
    heartbeat_keep=5,
    model_alive_ttl=15,
    frame_ttl=30,
    publish_ack_seconds=15,
    max_order_ratio="0.26",
    hard_max_order_cny=30000,
    max_daily_buys=10,
    cancel_ack_window_seconds=45,
)

DDL = """
create table if not exists meta(k text primary key, v text not null);
create table if not exists parent(id text primary key, sid text not null unique, raw blob not null,
    side text not null, symbol text not null, qty integer not null, trade_date text not null,
    received_at text not null, published_at text, state text not null, rev integer not null default 0,
    filled integer not null default 0, final integer not null default 0, reason text, sysid text,
    last_digest text);
create table if not exists control(id text primary key, parent text not null, raw blob not null,
    received_at text not null, relayed_at text, cancel_sysid text);
create table if not exists outbox(name text primary key, raw blob not null, created_at text not null,
    sent_at text);
create table if not exists hb_sent(seq integer primary key, name text not null, sent_at text not null,
    removed integer not null default 0);
"""


def money(v):
    return D(v).quantize(D(".01"), ROUND_HALF_UP)


class LogTail:
    """Incremental reader of XtClient_FormulaOutput_<day>.log (GB18030)."""

    def __init__(self, log_dir):
        self.log_dir = Path(log_dir)
        self.path = None
        self.offset = 0
        self.rest = b""

    def current(self, now):
        return self.log_dir / ("XtClient_FormulaOutput_%s.log" % now.strftime("%Y%m%d"))

    def read(self, now):
        path = self.current(now)
        if path != self.path:
            self.path, self.offset, self.rest = path, 0, b""
        if not path.is_file():
            return []
        size = path.stat().st_size
        if size < self.offset:
            self.offset, self.rest = 0, b""
        with open(path, "rb") as fp:
            fp.seek(self.offset)
            chunk = fp.read(size - self.offset)
        self.offset = size
        data = self.rest + chunk
        lines = data.split(b"\n")
        self.rest = lines.pop()
        return [l.decode("gb18030", errors="replace") for l in lines]


def parse_line(line):
    """-> ("HSHM", kind, fields) | ("FRAME", frame) | None"""
    m = HSHM.search(line)
    if m:
        fields = dict(p.split("=", 1) for p in m.group(2).split() if "=" in p)
        return ("HSHM", m.group(1), fields)
    m = FRAME.search(line)
    if m:
        import zlib
        body = m.group(2)
        if "%08x" % (zlib.crc32(body.encode("utf-8")) & 0xFFFFFFFF) == m.group(1):
            try:
                return ("FRAME", json.loads(body))
            except ValueError:
                return None
    return None


def deal_time(deal):
    day, t = str(deal.get("day") or ""), str(deal.get("time") or "").replace(":", "")
    try:
        return datetime.strptime(day + t.zfill(6)[:6], "%Y%m%d%H%M%S").replace(tzinfo=SH).isoformat()
    except ValueError:
        return datetime.now(SH).replace(microsecond=0).isoformat()


class Relay:
    def __init__(self, cfg, files, publisher, db_path, *, now_fn=None, log_tail=None):
        self.cfg = dict(DEFAULTS)
        self.cfg.update(cfg)
        self.scope = proto_scope(self.cfg)
        self.files = files
        self.pub = publisher
        self.db = sqlite3.connect(str(db_path))
        self.db.row_factory = sqlite3.Row
        self.db.executescript(DDL)
        cols = {r[1] for r in self.db.execute("pragma table_info(control)")}
        if "cancel_attempt" not in cols:
            self.db.execute("alter table control add column cancel_attempt integer not null default 0")
        if "cancel_sysid" not in cols:
            self.db.execute("alter table control add column cancel_sysid text")
        self.db.commit()
        self.now_fn = now_fn or (lambda: datetime.now(SH))
        self.tail = log_tail or LogTail(self.cfg["qmt_log_dir"])
        self.model_alive_at = None
        self.model_dry = None
        self.models = {}          # QMT model name -> (last ALIVE, dry flag)
        self._line_ts = None      # timestamp / model of the last prefixed QMT log line (continuation lines inherit)
        self._line_model = None
        self.frame = None
        self.frame_at = None
        self.last_hb = 0.0
        self.last_error = None
        self.hb_synced = False
        self.server_status = None
        log_dir = self.cfg.get("log_dir") or (Path(self.cfg.get("state_dir") or Path(db_path).parent).parent / "logs")
        self.chain = ChainLog(log_dir, "PC", keep_days=self.cfg.get("log_keep_days", 90), now_fn=lambda: self.now_fn())
        self.source = self.cfg.get("state_source") or machine_source()

    # ---------- local state ----------
    def meta(self, k, default=None):
        row = self.db.execute("select v from meta where k=?", (k,)).fetchone()
        return json.loads(row[0]) if row else default

    def set_meta(self, k, v):
        self.db.execute("insert or replace into meta values(?,?)", (k, json.dumps(v)))

    def link_state(self):
        try:
            doc = json.loads(Path(self.cfg["link_file"]).read_text(encoding="utf-8"))
            state = doc.get("state")
            return state if state in LINK_FILE_STATES else "STOPPED"
        except (OSError, ValueError, KeyError):
            return "STOPPED"

    def kill_active(self):
        return bool(self.cfg.get("kill_file")) and Path(self.cfg["kill_file"]).exists()

    def max_order_cny(self):
        total = D(str((self.frame or {}).get("total_asset") or "0"))
        return int(min(D(self.cfg["hard_max_order_cny"]), total * D(self.cfg["max_order_ratio"])))

    def live_models(self, now):
        ttl = self.cfg["model_alive_ttl"]
        return sorted(name for name, (at, _) in self.models.items() if (now - at).total_seconds() <= ttl)

    def model_alive(self, now):
        """Exactly one order model must be running; two would handle every signal twice."""
        return self.model_alive_at is not None and \
            (now - self.model_alive_at).total_seconds() <= self.cfg["model_alive_ttl"] and len(self.live_models(now)) <= 1

    def frame_fresh(self, now):
        return self.frame_at is not None and (now - self.frame_at).total_seconds() <= self.cfg["frame_ttl"]

    # ---------- receipts ----------
    def emit(self, par, status, now, *, reason=None, fills=(), fee=None, child_state=None):
        filled = sum(f["shares"] for f in fills)
        amount = sum((D(f["amount_cny"]) for f in fills), D(0))
        final = status in FINAL
        digest = json.dumps([status, filled, str(amount), reason, str(fee)], sort_keys=True)
        if digest == par["last_digest"] or par["final"]:
            return None
        rev = par["rev"] + 1
        children = []
        if child_state:
            children = [dict(attempt_id="a1", submitted_shares=par["qty"], state=child_state)]
        msg = dict(schema_version="qmt_bridge_v2", environment=self.scope[0], bridge_mode=self.scope[1],
                   account_alias=self.scope[2], client_order_id=par["id"], trade_date=par["trade_date"],
                   symbol=par["symbol"], side=par["side"], event_type="ORDER_STATE", revision=rev, is_final=final,
                   status=status, reason_code=reason, requested_shares=par["qty"], filled_shares=filled,
                   filled_amount_cny=str(money(amount)),
                   filled_avg_price=str((amount / filled).quantize(D(".000000001"))) if filled else None,
                   fee_cny=str(money(fee if fee is not None else 0)),
                   fee_source="BROKER" if fee is not None else "ESTIMATED",
                   children=children, fills=list(fills), reported_at=now.replace(microsecond=0).isoformat())
        name = validate("receipts", msg, self.scope)
        self.db.execute("insert or ignore into outbox(name,raw,created_at) values(?,?,?)",
                        (name, dump(msg), now.isoformat()))
        self.chain.write("RECEIPT", now, cid=par["id"], sid=par["sid"], status=status, rev=rev, filled=filled,
                         amount=str(money(amount)) if filled else None, reason=reason,
                         fee=str(money(fee)) if fee is not None else None)
        self.db.execute("update parent set state=?, rev=?, filled=?, final=?, reason=coalesce(?,reason), last_digest=?"
                        " where id=?", (status, rev, filled, int(final), reason, digest, par["id"]))
        self.db.commit()
        return name

    def _parent(self, pid):
        return self.db.execute("select * from parent where id=?", (pid,)).fetchone()

    def _known_sysid(self, par):
        sysid = str(par["sysid"] or "").strip() if par is not None else ""
        if sysid:
            return sysid
        if par is None:
            return ""
        for o in (self.frame or {}).get("orders", []):
            if o.get("remark") == par["sid"]:
                s = str(o.get("sysid") or "").strip()
                if s:
                    return s
        return ""

    # ---------- inbound ----------
    def pull(self, now):
        for queue in ("control", "pending"):
            try:
                names = self.files.list(queue)
            except (OSError, ValueError) as exc:
                self.last_error = "LIST_%s:%s" % (queue, exc)
                raise
            for name in names:
                table, key = ("control", name[:-5]) if queue == "control" else ("parent", name[:-5])
                if self.db.execute(f"select 1 from {table} where id=?", (key,)).fetchone():
                    continue
                raw = self.files.read(queue, name)
                try:
                    msg = load(raw)
                    require(validate(queue, msg, self.scope) == name, "filename mismatch")
                    sid = user_order_id(msg["client_order_id"]) if queue == "pending" else None
                except (ValueError, KeyError, TypeError) as exc:
                    self.last_error = "BAD_%s:%s:%s" % (queue, name, str(exc)[:80])
                    self.chain.change("bad:" + queue + name, "BAD_MESSAGE", str(exc)[:120], now, queue=queue, file=name)
                    continue
                if queue == "control":
                    self.db.execute("insert or ignore into control(id,parent,raw,received_at,relayed_at) values(?,?,?,?,NULL)",
                                    (msg["control_id"], msg["client_order_id"], raw, now.isoformat()))
                    self.chain.write("RECV_CANCEL", now, cid=msg["client_order_id"], control=msg["control_id"],
                                     reason=msg.get("reason_code"))
                else:
                    self.db.execute("""insert or ignore into parent(id,sid,raw,side,symbol,qty,trade_date,received_at,state)
                                       values(?,?,?,?,?,?,?,?,'RECEIVED')""",
                                    (msg["client_order_id"], sid, raw, msg["side"],
                                     msg["symbol"], msg["target_shares"], msg["trade_date"], now.isoformat()))
                    self.chain.write("RECV_ORDER", now, cid=msg["client_order_id"], sid=sid, side=msg["side"],
                                     action=msg["action_type"], sym=msg["symbol"], qty=msg["target_shares"],
                                     px=msg["limit_price"], expire=msg["expire_at"][11:19], cycle=msg["cycle_id"])
                self.db.commit()

    def _gate(self, msg, now, link):
        if self.kill_active():
            return "LOCAL_KILL"
        if msg["trade_date"] != now.date().isoformat():
            return "WRONG_DAY"
        if now >= clock(msg["expire_at"]):
            return "EXPIRED"
        if link == "STOPPED" or (msg["side"] == "BUY" and link != "ACTIVE"):
            return "LINK_" + link
        if len(self.live_models(now)) > 1:
            return "QMT_MULTIPLE_ORDER_MODELS"
        if not self.model_alive(now):
            return "QMT_MODEL_OFFLINE"
        tail = self.cfg.get("account_tail")
        if tail and (self.frame or {}).get("account_tail") not in ("", None, tail):
            return "ACCOUNT_TAIL"
        if msg["side"] == "BUY":
            notional = D(msg["limit_price"]) * msg["target_shares"]
            if notional > self.max_order_cny():
                return "LOCAL_FUSE_NOTIONAL"
            day = now.date().isoformat()
            n = self.db.execute("select count(*) from parent where side='BUY' and trade_date=? and published_at is not null",
                                (day,)).fetchone()[0]
            if n >= int(self.cfg["max_daily_buys"]):
                return "LOCAL_FUSE_DAILY_BUYS"
        return None

    def _healthy_frame(self, now, par, *queries):
        frame = self.frame or {}
        tail = self.cfg.get("account_tail")
        statuses = frame.get("statuses")
        try:
            stamp = clock(frame["at"])
        except (KeyError, ValueError, TypeError):
            return False
        return (self.frame_fresh(now) and 0 <= (now - stamp).total_seconds() <= self.cfg["frame_ttl"]
                and stamp.date().isoformat() == par["trade_date"] == now.date().isoformat()
                and bool(tail) and frame.get("account_tail") == tail
                and isinstance(statuses, dict) and all(statuses.get(q) == "OK" for q in queries))

    def _retry_cancels(self, now):
        # Lunch does not consume the broker observation interval.
        if now.weekday() >= 5:
            return
        windows = [(now.replace(hour=h, minute=m, second=0, microsecond=0),
                    now.replace(hour=x, minute=y, second=0, microsecond=0))
                   for h, m, x, y in ((9, 30, 11, 30), (13, 0, 15, 0))]
        if not any(start <= now <= end for start, end in windows):
            return
        rows = self.db.execute("""select c.* from control c join parent p on p.id=c.parent
                                  where p.final=0 and c.relayed_at is not null and p.trade_date=?""",
                               (now.date().isoformat(),)).fetchall()
        for ctl in rows:
            last = clock(ctl["relayed_at"])
            elapsed = sum(max(0, (min(now, end) - max(last, start)).total_seconds())
                          for start, end in windows)
            if elapsed < 20:
                continue
            par = self._parent(ctl["parent"])
            healthy = self._healthy_frame(now, par, "ORDER") and clock(self.frame["at"]) > last
            if not healthy:
                if ctl["cancel_attempt"] >= 2:
                    self.chain.change("exhaust:" + par["id"], "CRITICAL", "CANCEL_ATTEMPTS_EXHAUSTED",
                                      now, cid=par["id"], sym=par["symbol"])
                else:
                    self.chain.change("retry:" + par["id"], "CANCEL_WAIT", "UNHEALTHY_FRAME", now, cid=par["id"])
                continue
            matches = [o for o in self.frame.get("orders") or []
                       if isinstance(o, dict) and o.get("remark") == par["sid"]]
            order = matches[0] if len(matches) == 1 else {}
            status = order.get("status")
            if status in QMT_FINAL:
                continue
            attempt = ctl["cancel_attempt"]
            if attempt >= 2:
                self.chain.change("exhaust:" + par["id"], "CRITICAL", "CANCEL_ATTEMPTS_EXHAUSTED",
                                  now, cid=par["id"], sym=par["symbol"])
                continue
            sysid = str(order.get("sysid") or "").strip()
            if (status not in (50, 55) or not sysid or sysid != ctl["cancel_sysid"]
                    or order.get("volume") != par["qty"]
                    or order.get("symbol", par["symbol"]) != par["symbol"]
                    or order.get("side", par["side"]) != par["side"]):
                continue
            attempt += 1
            seq = self.pub.publish(dict(t="CANCEL", sid=par["sid"], cid=par["id"], sysid=sysid,
                                        day=par["trade_date"], acct=self.cfg["account_tail"],
                                        exp=int(now.timestamp()) + 60, cancel_attempt=attempt))
            with self.db:
                self.db.execute("update control set relayed_at=?, cancel_attempt=? where id=?",
                                (now.isoformat(), attempt, ctl["id"]))
            self.chain.write("PUBLISH_CANCEL", now, cid=par["id"], sid=par["sid"],
                             sysid=sysid, shm_seq=seq, attempt=attempt)

    def dispatch(self, now, link):
        # cancels first
        for c in self.db.execute("select * from control where relayed_at is null").fetchall():
            par = self._parent(c["parent"])
            if par is None:
                continue        # the parent may arrive later; keep the control
            sysid = ""
            if par["final"]:
                pass
            elif par["published_at"] is None:
                self.emit(par, "CANCELLED", now, reason="CANCELLED_BEFORE_SEND")
            else:
                sysid = self._known_sysid(par)
                sig = dict(t="CANCEL", sid=par["sid"], cid=par["id"], cancel_attempt=0, day=par["trade_date"],
                           acct=self.cfg.get("account_tail", ""), exp=int(now.timestamp()) + 60)
                if sysid:
                    sig["sysid"] = sysid
                seq = self.pub.publish(sig)
                self.chain.write("PUBLISH_CANCEL", now, cid=par["id"], sid=par["sid"],
                                 sysid=sysid or None, shm_seq=seq)
            self.db.execute("update control set relayed_at=?, cancel_sysid=? where id=?",
                            (now.isoformat(), sysid or None, c["id"]))
            self.db.commit()
        # follow-up CANCEL with sysid once HERMES_POS reports the broker order id
        for c in self.db.execute(
            "select * from control where relayed_at is not null and (cancel_sysid is null or cancel_sysid='')"
        ).fetchall():
            par = self._parent(c["parent"])
            if par is None or par["final"] or par["published_at"] is None:
                continue
            sysid = self._known_sysid(par)
            if not sysid:
                continue
            sig = dict(t="CANCEL", sid=par["sid"], cid=par["id"], sysid=sysid, cancel_attempt=0, day=par["trade_date"],
                       acct=self.cfg.get("account_tail", ""), exp=int(now.timestamp()) + 60)
            seq = self.pub.publish(sig)
            self.chain.write("PUBLISH_CANCEL", now, cid=par["id"], sid=par["sid"], sysid=sysid, shm_seq=seq)
            self.db.execute("update control set cancel_sysid=?, relayed_at=? where id=?",
                            (sysid, now.isoformat(), c["id"]))
            self.db.commit()
        self._retry_cancels(now)
        # new parents
        for par in self.db.execute("select * from parent where published_at is null and final=0").fetchall():
            msg = load(bytes(par["raw"]))
            reason = self._gate(msg, now, link)
            if reason:
                self.chain.write("LOCAL_REJECT", now, cid=par["id"], sid=par["sid"], reason=reason)
                self.emit(par, "EXPIRED" if reason == "EXPIRED" else "REJECTED", now, reason=reason)
                continue
            exp = int(min(clock(msg["expire_at"]), now + timedelta(seconds=30)).timestamp())
            # ledger first: a crash after this commit never re-publishes (QMT may already hold the order)
            self.db.execute("update parent set published_at=?, state='PUBLISHED' where id=?", (now.isoformat(), par["id"]))
            self.db.commit()
            seq = self.pub.publish(dict(t="ORDER", sid=par["sid"], cid=par["id"], sym=msg["symbol"], side=msg["side"],
                                        qty=msg["target_shares"], px=msg["limit_price"], exp=exp, day=msg["trade_date"],
                                        acct=self.cfg.get("account_tail", "")))
            self.chain.write("PUBLISH_ORDER", now, cid=par["id"], sid=par["sid"], side=msg["side"], sym=msg["symbol"],
                             qty=msg["target_shares"], px=msg["limit_price"], shm_seq=seq)
            self.emit(self._parent(par["id"]), "ACKED", now)

    # ---------- broker facts ----------
    def _line_context(self, line, now):
        """Event time and QMT model of a log line; continuation lines inherit the previous prefixed line."""
        ts = LINE_TS.match(line)
        m = MODEL_NAME.search(line)
        if ts:
            try:
                self._line_ts = datetime.strptime(ts.group(1), "%Y-%m-%d %H:%M:%S").replace(tzinfo=SH)
            except ValueError:
                self._line_ts = None
        if ts or m:
            self._line_model = m.group(1) if m else None
        return (self._line_ts or now), (self._line_model or "SHM_MODEL")

    def read_log(self, now):
        for line in self.tail.read(now):
            at, model = self._line_context(line, now)
            parsed = parse_line(line)
            if not parsed:
                continue
            if parsed[0] == "FRAME":
                self.frame = parsed[1]
                try:
                    self.frame_at = min(now, clock(self.frame.get("at")))
                except (ValueError, TypeError):
                    self.frame_at = at
                continue
            _, kind, f = parsed
            if kind == "ALIVE":
                at = min(at, now)
                if self.model_alive_at is None or at >= self.model_alive_at:
                    self.model_alive_at = at
                    self.model_dry = f.get("dry") == "1"
                self.models[model] = (max(at, self.models.get(model, (at, None))[0]), f.get("dry") == "1")
                continue
            sid = f.get("sid")
            par = self.db.execute("select * from parent where sid=?", (sid,)).fetchone() if sid else None
            if kind in ("ORDER", "DRYRUN", "REJECT", "CANCEL", "CANCEL_SKIP", "CRC_FAIL", "ALIGN", "INIT") and \
                    (now - at).total_seconds() <= 120:
                self.chain.write("QMT_" + kind, now, cid=par["id"] if par else None, model=model,
                                 qmt_time=at.strftime("%H:%M:%S"), **{k: v for k, v in f.items()})
            if kind == "CANCEL" and par is not None:
                self.db.execute("update control set relayed_at=? where parent=?", (now.isoformat(), par["id"]))
                self.db.commit()
            if par is None or par["final"]:
                continue
            if kind == "ORDER":
                rc = f.get("rc")
                if rc not in ("0", "None", ""):
                    self.emit(par, "REJECTED", now, reason="PASSORDER_RC_" + str(rc)[:20])
                else:
                    self.emit(par, "SUBMITTED", now, child_state="SUBMITTED")
            elif kind == "DRYRUN":
                self.emit(par, "REJECTED", now, reason="QMT_DRY_RUN")
            elif kind == "REJECT":
                self.emit(par, "REJECTED", now, reason="QMT_" + f.get("reason", "REJECT")[:40])

    def reconcile(self, now):
        frame = self.frame or {}
        if not isinstance(frame.get("orders"), list) or not isinstance(frame.get("deals"), list):
            if frame:
                self.chain.change("invalid_frame", "QMT_QUERY_WAIT", "BAD_ORDER_OR_DEAL_LIST", now)
            return
        orders = {o.get("remark"): o for o in frame["orders"] if isinstance(o, dict) and o.get("remark")}
        deals = {}
        for d in frame.get("deals", []):
            if isinstance(d, dict) and d.get("remark"):
                deals.setdefault(d["remark"], []).append(d)
        for par in self.db.execute("select * from parent where published_at is not null and final=0").fetchall():
            if not self._healthy_frame(now, par, "ORDER", "DEAL"):
                self.chain.change("query:" + par["id"], "QMT_QUERY_WAIT", "UNHEALTHY_FRAME",
                                  now, cid=par["id"])
                continue
            order = orders.get(par["sid"])
            fills, fee = [], D(0)
            seen = set()
            for d in deals.get(par["sid"], []):
                if not d.get("id") or d["id"] in seen:
                    continue
                seen.add(d["id"])
                qty, px = int(d.get("quantity") or 0), D(str(d.get("price") or "0"))
                if qty <= 0 or px <= 0:
                    continue
                fills.append(dict(attempt_id="a1", market=par["symbol"][-2:], traded_id=str(d["id"]), shares=qty,
                                  price=str(px), amount_cny=str(money(px * qty)), traded_at=deal_time(d)))
                fee += D(str(d.get("fees_cny") or "0"))
            filled = sum(f["shares"] for f in fills)
            fee_value = money(fee) if fee > 0 else None
            if order is not None:
                sysid = str(order.get("sysid") or "").strip()
                if sysid and sysid != (par["sysid"] or ""):
                    self.db.execute("update parent set sysid=? where id=?", (sysid, par["id"]))
                    self.db.commit()
                self.chain.change("order:" + par["id"], "QMT_ORDER_STATE",
                                  "%s/%s/%s" % (order.get("status"), order.get("traded"), order.get("volume")), now,
                                  cid=par["id"], sysid=order.get("sysid"), msg=order.get("msg") or None)
            if order is None:
                published = clock(par["published_at"])
                if filled == 0 and par["state"] in ("ACKED", "PUBLISHED") and self.frame_fresh(now) \
                        and (now - published).total_seconds() > self.cfg["publish_ack_seconds"] \
                        and now > clock(load(bytes(par["raw"]))["expire_at"]):
                    if clock(frame["at"]) <= clock(load(bytes(par["raw"]))["expire_at"]):
                        continue
                    self.emit(par, "EXPIRED", now, reason="QMT_NO_ORDER")
                continue
            status = int(order.get("status", -1))
            traded = int(order.get("traded") or 0)
            if status in QMT_FINAL and traded == filled:
                final = QMT_FINAL[status]
                if final in ("CANCELLED", "REJECTED") and filled:
                    final = "PARTIAL_CANCELLED"
                if final == "FILLED" and filled != par["qty"]:
                    final = "PARTIAL_CANCELLED" if filled else "CANCELLED"
                if final == "FILLED":
                    reason = None
                elif final in ("CANCELLED", "PARTIAL_CANCELLED"):
                    ctl = self.db.execute(
                        "select relayed_at from control where parent=? order by received_at desc limit 1",
                        (par["id"],),
                    ).fetchone()
                    ack_win = int(self.cfg.get("cancel_ack_window_seconds", 45))
                    is_ext = (
                        ctl is None
                        or not ctl["relayed_at"]
                        or (now - clock(ctl["relayed_at"])).total_seconds() > ack_win
                    )
                    reason = "EXTERNAL_CANCEL" if is_ext else "SERVER_CANCEL"
                else:
                    reason = order.get("msg") or None
                self.emit(par, final, now, reason=reason,
                          fills=fills, fee=fee_value, child_state=final)
            elif filled:
                self.emit(par, "PARTIAL_FILLED", now, fills=fills, fee=fee_value, child_state="PARTIAL_FILLED")

    # ---------- outbound ----------
    def flush(self, now):
        for row in self.db.execute("select name, raw from outbox where sent_at is null order by created_at, name").fetchall():
            self.files.publish("receipts", row["name"], bytes(row["raw"]))
            self.db.execute("update outbox set sent_at=? where name=?", (now.isoformat(), row["name"]))
            self.db.commit()
            self.chain.write("RECEIPT_SENT", now, file=row["name"])

    def heartbeat(self, now, link, force=False):
        mono = time.monotonic()
        if not force and mono - self.last_hb < self.cfg["heartbeat_seconds"]:
            return None
        self.last_hb = mono
        if not self.hb_synced:
            # continue after the highest sequence already on the server (another PC or a reinstall)
            remote = [int(m.group(1)) for m in (HB_NAME.fullmatch(n) for n in self.files.list("heartbeat")) if m]
            if remote and max(remote) > int(self.meta("hb_seq", 0)):
                self.set_meta("hb_seq", max(remote))
            self.hb_synced = True
        seq = int(self.meta("hb_seq", 0)) + 1
        self.set_meta("hb_seq", seq)
        self.db.commit()
        stamp = now.replace(microsecond=0).isoformat()
        doc = dict(schema_version="qmt_bridge_v2", environment=self.scope[0], bridge_mode=self.scope[1],
                   account_alias=self.scope[2], sequence=seq, reported_at=stamp, executor_progress_at=stamp,
                   account_query_ok=False, qmt_connected=bool(self.model_alive(now) and self.frame_fresh(now)),
                   kill_switch_active=self.kill_active(), position_versions={}, snapshot_at=None,
                   request_link_state=link, state_source=self.source)
        name = validate("heartbeat", doc, self.scope)
        try:
            self.files.publish("heartbeat", name, dump(doc))
        except ValueError:
            self.hb_synced = False      # someone else used this sequence: resync next beat
            raise
        self.db.execute("insert or replace into hb_sent(seq,name,sent_at) values(?,?,?)", (seq, name, stamp))
        self.db.commit()
        keep = int(self.cfg["heartbeat_keep"])
        for row in self.db.execute("select seq,name from hb_sent where removed=0 and seq<=? order by seq",
                                   (seq - keep,)).fetchall():
            try:
                self.files.remove("heartbeat", row["name"])
            except (OSError, ValueError, AttributeError):
                pass
            self.db.execute("update hb_sent set removed=1 where seq=?", (row["seq"],))
        self.db.commit()
        return name

    def step(self):
        now = self.now_fn()
        link = "STOPPED" if self.kill_active() else self.link_state()
        self.chain.change("link", "LINK_STATE", link, now)
        self.pub.set_status(link, self.max_order_cny(), self.cfg["max_daily_buys"], now.timestamp())
        self.read_log(now)
        self.pull(now)
        self.dispatch(now, link)
        self.read_log(now)
        self.reconcile(now)
        self.flush(now)
        if self.heartbeat(now, link):
            try:
                self.server_status = json.loads(self.files.read("status", "live_follow.json").decode("utf-8"))
            except (OSError, ValueError, KeyError):
                pass
        models = self.live_models(now)
        self.chain.change("models", "QMT_MODELS", ",".join(models) or "NONE", now,
                          dry=self.model_dry if models else None)
        self.chain.change("frame", "QMT_FRAME", "FRESH" if self.frame_fresh(now) else "STALE", now,
                          total_asset=(self.frame or {}).get("total_asset"))
        if self.server_status:
            srv = self.server_status
            self.chain.change("server", "SERVER_STATE",
                              ("CAN_TRADE" if srv.get("can_trade") else "BLOCKED") + ":" + ",".join(srv.get("blocked") or []),
                              now, mode=srv.get("trigger_boundary"), capital=srv.get("capital"))
        return self.status(now, link)

    def status(self, now, link):
        counts = {r[0]: r[1] for r in self.db.execute("select state, count(*) from parent where trade_date=? group by state",
                                                       (now.date().isoformat(),))}
        open_n = self.db.execute("select count(*) from parent where final=0 and published_at is not null").fetchone()[0]
        return dict(at=now.isoformat(), link=link, model_alive=self.model_alive(now), model_dry=self.model_dry,
                    models=self.live_models(now),
                    frame_fresh=self.frame_fresh(now), total_asset=(self.frame or {}).get("total_asset"),
                    max_order_cny=self.max_order_cny(), open_orders=open_n, today=counts,
                    kill=self.kill_active(), last_error=self.last_error, server=self.server_status)


def _write_status(path, doc):
    if not path:
        return
    tmp = "%s.tmp.%d" % (path, os.getpid())
    with open(tmp, "w", encoding="utf-8") as fp:
        json.dump(doc, fp, ensure_ascii=False, default=str)
    for attempt in range(3):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            if attempt < 2:
                time.sleep(0.02)
    try:
        os.unlink(tmp)
    except OSError:
        pass


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--config", required=True)
    ap.add_argument("--once", action="store_true")
    args = ap.parse_args()
    cfg = json.loads(Path(args.config).read_text(encoding="utf-8"))
    from .shm_publisher import SignalPublisher
    from .transport import SftpFiles
    import ctypes
    mutex = ctypes.windll.kernel32.CreateMutexW(None, False, "Local\\HermesQmtRelaySingleInstance")
    if ctypes.windll.kernel32.GetLastError() == 183:
        print("RELAY_ALREADY_RUNNING", flush=True)
        return 2
    state_dir = Path(cfg["state_dir"])
    state_dir.mkdir(parents=True, exist_ok=True)
    publisher = SignalPublisher()
    files = None
    relay = None
    backoff = 1.0
    try:
        while True:
            try:
                if files is None:
                    files = SftpFiles(cfg["sftp_host"], int(cfg.get("sftp_port", 22)), cfg["sftp_user"],
                                      cfg["sftp_key"], cfg["known_hosts"], cfg.get("sftp_root", "."))
                    if relay is None:
                        relay = Relay(cfg, files, publisher, state_dir / "relay.sqlite")
                    relay.files = files
                    backoff = 1.0
                doc = relay.step()
                doc["sftp"] = "OK"
                _write_status(cfg.get("status_file"), doc)
            except Exception as exc:
                msg = "%s: %s" % (type(exc).__name__, str(exc)[:160])
                print("RELAY_ERROR", msg, flush=True)
                if relay is not None:
                    relay.last_error = msg
                    relay.chain.write("ERROR", error=msg)
                    publisher.set_status("STOPPED" if relay.kill_active() else relay.link_state(),
                                         relay.max_order_cny(), relay.cfg["max_daily_buys"])
                _write_status(cfg.get("status_file"), dict(at=datetime.now(SH).isoformat(), sftp="ERROR",
                                                           last_error=msg))
                if files is not None:
                    try:
                        files.close()
                    except Exception:
                        pass
                    files = None
                time.sleep(backoff)
                backoff = min(backoff * 2, 15.0)
                continue
            if args.once:
                break
            time.sleep(float(cfg.get("poll_seconds", 1.0)))
    finally:
        publisher.close()
        if files is not None:
            files.close()
        ctypes.windll.kernel32.CloseHandle(mutex)


if __name__ == "__main__":
    raise SystemExit(main() or 0)
