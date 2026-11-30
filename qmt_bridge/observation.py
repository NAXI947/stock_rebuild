"""Receipt-only rehearsal. This module has no order execution or matching adapter."""
import argparse
from contextlib import closing, contextmanager
import hmac
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
import sqlite3
import threading
import time

from .protocol import clock, digest, dump, integer, load, require, scope, token, validate
from .transport import SftpFiles
from . import observation_panel, operator_link


def micros():
    return time.time_ns() // 1000


def expected(raw):
    m = load(raw)
    return dict(client_order_id=m["client_order_id"], symbol=m["symbol"], side=m["side"],
                op_type={"BUY": 23, "SELL": 24}[m["side"]], target_shares=m["target_shares"],
                volume=m["target_shares"], sha256=digest(raw))


def check_model(raw, receipt, key, session):
    require(scope(receipt) == key and receipt["session"] == session, "model scope/session")
    require(integer(receipt["read_us"], 1) and integer(receipt["op_type"], 1)
            and integer(receipt["volume"], 1) and integer(receipt["target_shares"], 1), "model types")
    for field, value in expected(raw).items():
        require(receipt[field] == value, "model mismatch " + field)


class Inbox:
    def __init__(self, config):
        self.cfg = config
        self.panel = config.get("observation_panel") is True
        self.key = scope(config)
        require(self.key[:2] == ("test","dry_run") and self.key[2].startswith("observe-"),
                "isolated observation scope required")
        # Convert the frozen server clock to a conservative Windows deadline.
        self.clock_offset = config["server_minus_windows_us"]
        require(type(self.clock_offset) is int, "signed clock offset required")
        self.clock_uncertainty = integer(config["clock_uncertainty_us"])
        self.session = token(config["session"])
        self.path = Path(config["ledger"]).resolve()
        self.identity = dump([*self.key, self.session, config["sftp"]["host"], config["sftp"]["root"]])

        if self.panel:
            self.identity = dump([self.identity.hex(),"panel_v1",
                config["opening_position"],config["windows_start_us"],config["business_start"],
                str(Path(config["stop_file"]).resolve()),bool(config.get("hold_submit_check"))])

        if config.get("continuous_observation"):
            require(self.panel,"continuous observation requires managed panel")
            self.identity=dump([self.identity.hex(),"continuous_v1"])

    def progress(self, status):
        if self.panel:
            with closing(sqlite3.connect(self.path.as_uri()+"?mode=rw",uri=True)) as db:
                operator_link.worker_event(db,status)

    def enroll(self, files):
        for queue in ("pending","control","model_receipts","model_receipts_archive","pending_archive"):
            require(not files.list(queue), "new empty observation queue required")
        with self.path.open("xb"):
            pass
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("pragma journal_mode=WAL")
            db.executescript("""
                create table identity(binding blob not null);
                create table inbox(id text primary key, raw blob not null, received integer not null,
                    deadline integer not null, first_read integer, receipt blob, posted integer,
                    uploaded integer, blocked text);
                create table health(singleton integer primary key, last_get integer);
                create table controls(id text primary key,parent text not null,raw blob not null);
                create table faults(id text,reason text,raw blob, primary key(id,reason));
            """)
            db.execute("insert into identity values(?)", (self.identity,))
            if self.panel:
                observation_panel.enroll(db,self.cfg)
            if self.cfg.get("continuous_observation"):
                db.execute("create table delivery_count(id text primary key, gets integer not null)")
                db.execute("create table visibility(id text primary key, after_seq integer not null)")

    @contextmanager
    def transaction(self):
        with closing(sqlite3.connect(self.path.as_uri()+"?mode=rw",uri=True)) as db, db:
            db.execute("pragma synchronous=FULL")
            db.execute("begin immediate")
            require(db.execute("select binding from identity").fetchone() == (self.identity,), "ledger binding")
            yield db

    def ingest(self, queue, name, raw, anchor):
        msg = load(raw)
        require(validate(queue,msg,self.key) == name, "invalid file identity")
        parent = msg["client_order_id"]
        with self.transaction() as db:
            if queue == "control":
                db.execute("insert or ignore into controls values(?,?,?)",(msg["control_id"],parent,raw))
                saved = db.execute("select raw from controls where id=?",(msg["control_id"],)).fetchone()[0]
                require(saved == raw, "control conflict")
                db.execute("update inbox set blocked='CANCEL' where id=? and receipt is null",(parent,))
                return
            require(queue == "pending" and scope(anchor)==self.key and anchor["session"]==self.session,
                    "invalid replay clock")
            remain = (clock(msg["expire_at"])-clock(anchor["business_at"])).total_seconds()
            end = integer(anchor["wall_us"],1) + int(remain*1000000) - self.clock_offset - self.clock_uncertainty
            blocked = "CANCEL" if db.execute("select 1 from controls where parent=?",(parent,)).fetchone() else None
            db.execute("insert or ignore into inbox(id,raw,received,deadline,blocked) values(?,?,?,?,?)",
                       (parent,raw,micros(),end,blocked))
            if db.execute("select raw from inbox where id=?",(parent,)).fetchone()[0] != raw:
                db.execute("insert or ignore into faults values(?,?,?)",(parent,"ID_CONFLICT",raw))
                db.execute("update inbox set blocked='ID_CONFLICT' where id=?",(parent,))

    def next(self):
        with self.transaction() as db:
            now = micros()
            db.execute("insert or replace into health values(1,?)",(now,))
            db.execute("update inbox set blocked='EXPIRED' where receipt is null and blocked is null and deadline<=?",(now,))
            row = db.execute("""select id,raw,deadline from inbox where receipt is null and blocked is null
                                order by received,id limit 1""").fetchone()
            if row:
                if self.panel:
                    denied=observation_panel.claim(db,self.cfg,load(row[1]),row[2])
                    if denied:
                        db.execute("update inbox set blocked=? where id=?",(denied,row[0]))
                        return None
                db.execute("update inbox set first_read=coalesce(first_read,?) where id=?",(now,row[0]))
                if self.cfg.get("continuous_observation"):
                    db.execute("""insert into delivery_count values(?,1) on conflict(id)
                                  do update set gets=delivery_count.gets+1""",(row[0],))
                return row[1]

    def confirm(self, body):
        receipt = load(body)
        parent = token(receipt["client_order_id"])
        with self.transaction() as db:
            row = db.execute("select raw,first_read,receipt,blocked,deadline from inbox where id=?",(parent,)).fetchone()
            require(row and row[1] and not row[3],"no available delivery")
            try:
                check_model(row[0],receipt,self.key,self.session)
            except (KeyError,TypeError,ValueError) as exc:
                db.execute("insert or ignore into faults values(?,?,?)",(parent,"MODEL_MISMATCH",body))
                db.execute("update inbox set blocked='MODEL_MISMATCH' where id=?",(parent,))
                error = str(exc)
            else:
                if row[2] is None:
                    db.execute("update inbox set receipt=?,posted=? where id=?",(dump(receipt),micros(),parent))
                if self.panel:
                    db.execute("insert or replace into health values(1,?)",(micros(),))
                    return observation_panel.final_check(db,self.cfg,load(row[0]),row[4],self.path)
                return None
        raise ValueError(error)

    def flush(self, files):
        with self.transaction() as db:
            rows=db.execute("""select id,raw,receipt,received,first_read,posted from inbox
                               where receipt is not null and uploaded is null and blocked is null limit 16""").fetchall()
        for parent,raw,body,received,first_read,posted in rows:
            record=dict(kind="QMT_MODEL_OBSERVED",model=load(body),windows=expected(raw),
                        received_us=received,first_read_us=first_read,posted_us=posted)
            terminal="OBSERVE_ONLY"
            if self.panel:
                with self.transaction() as db:
                    gate=db.execute("select mode,first_check,final_mode,final_reason,final_us from claims where id=?",
                                    (parent,)).fetchone()
                if not gate or not gate[3]:
                    continue
                record["panel"]=dict(zip(("claim_mode","claim","final_mode","decision","final_us"),gate))
                if gate[3]!="WOULD_ALLOW":
                    terminal=gate[3]
            if self.cfg.get("continuous_observation"):
                with self.transaction() as db:
                    db.execute("insert or ignore into visibility select ?,seq from panel_heartbeat",(parent,))
                    record["visible_after_seq"]=db.execute("select after_seq from visibility where id=?",(parent,)).fetchone()[0]
            proof=dump(record)
            order=load(raw)
            for revision,status,reason in [(1,"ACKED",None),(2,"REJECTED",terminal)]:
                report={k:order[k] for k in ("environment","bridge_mode","account_alias","schema_version",
                                            "client_order_id","trade_date","symbol","side")}
                report.update(event_type="ORDER_STATE",revision=revision,status=status,is_final=revision==2,
                              reason_code=reason,requested_shares=0,filled_shares=0,filled_amount_cny="0.00",
                              filled_avg_price=None,fee_cny="0.00",fee_source="ESTIMATED",children=[],fills=[],
                              reported_at=order["created_at"])
                filename=validate("receipts",report,self.key)
                raw_report=dump(report)
                try:
                    old=files.read("receipts_archive",filename)
                except FileNotFoundError:
                    files.publish("receipts",filename,raw_report)
                else:
                    require(old==raw_report,"archived order receipt conflict")
            name=parent+".json"
            try:
                archived=files.read("model_receipts_archive",name)
            except FileNotFoundError:
                files.publish("model_receipts",name,proof)
            else:
                require(archived==proof,"archived proof conflict")
            with self.transaction() as db:
                db.execute("update inbox set uploaded=? where id=?",(micros(),parent))


def serve(cfg, stop, ready=None):
    box=Inbox(cfg)
    with box.transaction():
        pass
    secret=cfg["token"]
    require(isinstance(secret,str) and len(secret)>=32,"session credential required")
    class Handler(BaseHTTPRequestHandler):
        timeout=2
        def log_message(self,*args):
            pass
        def reply(self,status,body=b"",original=False):
            self.send_response(status)
            self.send_header("Content-Type","application/json")
            self.send_header("Cache-Control","no-store")
            if original:
                self.send_header("X-Content-SHA256",digest(body))
            self.send_header("Content-Length",str(len(body)))
            self.end_headers()
            if body:
                self.wfile.write(body)

        def authorized(self):
            return hmac.compare_digest(self.headers.get("Authorization","").encode(),("Bearer "+secret).encode())

        def do_GET(self):
            if not self.authorized():
                return self.reply(403)
            if self.path!="/v1/instructions/next":
                return self.reply(404)
            body=box.next()
            if body is None:
                return self.reply(204)
            self.reply(200,body,original=True)

        def do_POST(self):
            if not self.authorized():
                return self.reply(403)
            if self.path!="/v1/model-receipts":
                return self.reply(404)
            try:
                size=int(self.headers.get("Content-Length","0"))
                require(0<size<=8192,"invalid receipt size")
                decision=box.confirm(self.rfile.read(size))
            except (KeyError,TypeError,ValueError):
                return self.reply(409)
            self.reply(200,dump(dict(stored=True,submit_check=decision)) if decision else b'{"stored":true}')

    with HTTPServer(("127.0.0.1",cfg["port"]),Handler) as http:
        http.timeout=.2
        if ready:
            ready(http.server_port)
        while not stop.is_set():
            http.handle_request()


def exchange(box,files):
    for name in files.list("control"):
        try:
            raw=files.read("control",name)
        except FileNotFoundError:  # Server archived the entry after the listing.
            continue
        box.ingest("control",name,raw,None)
    names=files.list("pending")
    if names:
        anchor=load(files.read("observation_meta","clock.json"))
        for name in names:
            try:
                raw=files.read("pending",name)
            except FileNotFoundError:
                continue
            box.ingest("pending",name,raw,anchor)
    box.flush(files)
    if box.panel:
        observation_panel.heartbeat(box,files)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action",choices=["enroll","serve"])
    parser.add_argument("--config",type=Path,required=True)
    args=parser.parse_args()
    cfg=load(args.config.read_bytes())
    box=Inbox(cfg)
    from .runner import owner
    with owner(box.path):
        if args.action=="enroll":
            with closing(SftpFiles(**cfg["sftp"])) as files:
                box.enroll(files)
            return
        stop=threading.Event()
        failures=[]
        def sync():
            while not stop.is_set():
                try:
                    with closing(SftpFiles(**cfg["sftp"])) as files:
                        while not stop.is_set():
                            start=time.monotonic()
                            box.progress("ONLINE")
                            exchange(box,files)
                            stop.wait(max(0,1.25-(time.monotonic()-start)))
                except (EOFError,OSError) as exc:
                    box.progress("RECONNECTING")
                    print("SFTP retry",type(exc).__name__,flush=True)
                    stop.wait(1)
                except Exception as exc:
                    failures.append(exc)
                    stop.set()
                    return
        worker=threading.Thread(target=sync)
        worker.start()
        try:
            serve(cfg,stop)
        finally:
            stop.set()
            worker.join()
            box.progress("OFFLINE")
        if failures:
            raise RuntimeError("observation synchronization stopped") from failures[0]

if __name__=="__main__":
    main()
