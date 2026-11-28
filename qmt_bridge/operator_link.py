"""Local operator authority. The ledger's write lock orders switches and submission calls."""
import json
import sqlite3
import time
from contextlib import closing
from pathlib import Path

from .protocol import clock, dump, require, scope

MODES = ("ACTIVE", "PAUSED", "STOPPED")
LEASE = 6.0
WORKER_FRESH = 5.0
SCHEMA = """
create table if not exists operator_link(
    id integer primary key check(id=1), mode text not null check(mode in ('ACTIVE','PAUSED','STOPPED')),
    armed_after real not null, lease_until real not null, worker text not null, progress real not null);
create table if not exists operator_history(
    id integer primary key, at real not null, mode text not null, reason text not null);
create table if not exists operator_cancel(remark text primary key);
"""


def enroll(db):
    db.execute("insert into operator_link values(1,'STOPPED',0,0,'OFFLINE',0)")
    db.execute("insert into operator_history(at,mode,reason) values(?,'STOPPED','ENROLLED')",(time.time(),))
    db.execute("insert or ignore into operator_cancel select remark from children where confirmed=0")


def managed(db):
    return bool(db.execute("select 1 from operator_link where id=1").fetchone())


def read(db):
    row = db.execute("select mode,armed_after,lease_until,worker,progress from operator_link where id=1").fetchone()
    if row is None:
        return None
    mode, armed, lease, worker, progress = row
    now = time.time()
    if mode == "ACTIVE" and not (0 < lease-now <= LEASE+0.1 and worker=="ONLINE" and 0 <= now-progress <= WORKER_FRESH):
        mode = "PAUSED"
    return mode, armed, worker, progress


def reason(db, order):
    row = read(db)
    if row is None:
        return None
    mode, armed, _, _ = row
    if mode != "ACTIVE":
        return "LINK_" + mode
    if clock(order["created_at"]).timestamp() <= armed:
        return "BEFORE_LINK_OPEN"
    return None


def change(db, mode, cause, *, armed_after=None):
    """Caller holds BEGIN IMMEDIATE. Only the panel may request ACTIVE."""
    require(mode in MODES, "invalid operator mode")
    now = time.time()
    if mode == "STOPPED":
        db.execute("insert or ignore into operator_cancel select remark from children where confirmed=0")
    previous = db.execute("select mode from operator_link where id=1").fetchone()
    require(previous is not None,"operator control is not enrolled")
    if previous[0] == mode:
        return
    db.execute("""update operator_link set mode=?, armed_after=?, lease_until=? where id=1""",
               (mode, now if armed_after is None else armed_after, now+LEASE if mode=="ACTIVE" else 0))
    db.execute("insert into operator_history(at,mode,reason) values(?,?,?)",(now,mode,cause))


def worker_event(db, status):
    with db:
        db.execute("begin immediate")
        if status != "ONLINE" and db.execute("select 1 from operator_link where id=1 and mode='ACTIVE'").fetchone():
            change(db,"PAUSED","WORKER_LOST")
        db.execute("update operator_link set worker=?,progress=? where id=1",(status,time.time()))


def model_available(db):
    if not db.execute("select 1 from model_binding").fetchone():
        return True
    return bool(db.execute("""select 1 from model_health where singleton=1
        and (julianday('now')-julianday(seen_utc))*86400 between 0 and 30""").fetchone())


class Operator:
    def __init__(self, config):
        from .runner import owner
        self.key = scope(config)
        require(self.key[:2]==("test","dry_run"),"当前执行器仅支持已注册的隔离演练账户")
        self.path = Path(config["ledger"]).resolve()
        self.stop_file = Path(config["stop_file"])
        require(Path(str(self.path)+".paper.sqlite").is_file(),"缺少演练账本")
        require(json.loads(Path(str(self.path)+".enrolled").read_text("utf8"))==list(self.key),"注册账户不匹配")
        self.uri = self.path.as_uri()+"?mode=rw"
        with closing(self.connect()) as db:
            require(db.execute("select scope from identity").fetchone()==(dump(self.key),),"账本账户不匹配")
            require(bool(db.execute("select 1 from model_binding").fetchone()) == config.get("require_qmt_model",False),
                    "模型绑定与注册设置不一致")
            exists = db.execute("select 1 from sqlite_master where name='operator_link'").fetchone()
            if exists and managed(db):
                return
            # Taking ownership prevents adopting an old runner that never checks this gate.
            with owner(self.path), db:
                db.executescript(SCHEMA)
                db.execute("begin immediate")
                enroll(db)

    def connect(self):
        return sqlite3.connect(self.uri,uri=True,timeout=1.5)

    def set(self,mode,cause="OPERATOR"):
        with closing(self.connect()) as db, db:
            db.execute("begin immediate")
            row = read(db)
            require(row is not None,"找不到本地控制状态")
            if mode == "ACTIVE":
                require(not self.stop_file.exists(),"外部停止开关已生效")
                require(row[2]=="ONLINE" and 0 <= time.time()-row[3] <= WORKER_FRESH,"等待接收程序连通")
                require(model_available(db),"等待 QMT 模型就绪")
                if row[0] == "PAUSED" and db.execute("select mode from operator_link").fetchone()[0]=="ACTIVE":
                    change(db,"PAUSED","LEASE_LOST")
            change(db,mode,cause)

    def pulse(self):
        with closing(self.connect()) as db, db:
            db.execute("begin immediate")
            if db.execute("select mode from operator_link").fetchone()==("ACTIVE",):
                if read(db)[0] != "ACTIVE" or self.stop_file.exists() or not model_available(db):
                    change(db,"PAUSED","INTERLOCK")
                else:
                    db.execute("update operator_link set lease_until=? where id=1",(time.time()+LEASE,))

    def snapshot(self):
        with closing(self.connect()) as db:
            db.execute("begin")
            mode, _, worker, progress = read(db)
            required = bool(db.execute("select 1 from model_binding").fetchone())
            outstanding = db.execute("select count(*) from children where confirmed=0").fetchone()[0]
            history = db.execute("select at,mode,reason from operator_history order by id desc limit 3").fetchall()
            return dict(mode=mode,worker=worker,online=worker=="ONLINE" and 0<=time.time()-progress<=WORKER_FRESH,
                        required=required,model_ok=model_available(db),brake=self.stop_file.exists(),
                        outstanding=outstanding,history=history)
