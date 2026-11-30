"""Local operator authority. The ledger's write lock orders switches and submission calls."""
import json
import sqlite3
import time
from contextlib import closing
from pathlib import Path

from .protocol import clock, dump, require, scope

ARMED = ("ACTIVE", "EXIT_ONLY")
MODES = (*ARMED, "PAUSED", "STOPPED")
LEASE = 6.0
WORKER_FRESH = 5.0
LINK_TABLE = """create table if not exists operator_link(
    id integer primary key check(id=1), mode text not null check(mode in ('ACTIVE','EXIT_ONLY','PAUSED','STOPPED')),
    armed_after real not null, lease_until real not null, worker text not null, progress real not null,
    buy_after real not null default 0);"""
SCHEMA = LINK_TABLE + """
create table if not exists operator_history(
    id integer primary key, at real not null, mode text not null, reason text not null);
create table if not exists operator_cancel(remark text primary key);
"""


def schema_current(db):
    return any(col[1] == "buy_after" for col in db.execute("pragma table_info(operator_link)"))


def upgrade(db):
    """Caller holds a write transaction. Preserve the old all-orders PAUSED gate."""
    if not schema_current(db):
        db.execute("alter table operator_link rename to operator_link_v1")
        db.execute(LINK_TABLE)
        db.execute("""insert into operator_link
            select id,mode,armed_after,lease_until,worker,progress,armed_after from operator_link_v1""")
        db.execute("drop table operator_link_v1")
    db.execute("create table if not exists operator_delivery(id integer primary key, published integer not null)")
    db.execute("insert or ignore into operator_delivery select 1,coalesce(max(id),0) from operator_history")


def enroll(db):
    db.execute("insert into operator_link values(1,'STOPPED',0,0,'OFFLINE',0,0)")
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
    if mode in ARMED and not (0 < lease-now <= LEASE+0.1 and worker=="ONLINE" and 0 <= now-progress <= WORKER_FRESH):
        mode = "PAUSED"
    return mode, armed, worker, progress


def reason(db, order):
    row = read(db)
    if row is None:
        return None
    mode, armed, _, _ = row
    if mode == "EXIT_ONLY" and order["side"] == "BUY":
        return "LOCAL_PAUSED_NEW_BUY"
    if mode not in ARMED:
        return "LINK_" + mode
    if order["side"] == "BUY":
        armed = db.execute("select buy_after from operator_link where id=1").fetchone()[0]
    created = order.get("signal_at", order["created_at"]) if order["side"] == "BUY" else order["created_at"]
    if clock(created).timestamp() <= armed:
        return "BEFORE_LINK_OPEN"
    return None


def change(db, mode, cause, *, armed_after=None):
    """Caller holds BEGIN IMMEDIATE. Only the panel may request ACTIVE."""
    require(mode in MODES, "invalid operator mode")
    now = time.time()
    if mode == "STOPPED":
        db.execute("insert or ignore into operator_cancel select remark from children where confirmed=0")
    previous = db.execute("select mode,armed_after,buy_after from operator_link where id=1").fetchone()
    require(previous is not None,"operator control is not enrolled")
    if previous[0] == mode:
        return
    boundary = now if armed_after is None else armed_after
    sell_after = previous[1] if previous[0] in ARMED and mode in ARMED else boundary
    buy_after = boundary if mode == "ACTIVE" else previous[2]
    db.execute("""update operator_link set mode=?, armed_after=?, buy_after=?, lease_until=? where id=1""",
               (mode, sell_after, buy_after, now+LEASE if mode in ARMED else 0))
    db.execute("insert into operator_history(at,mode,reason) values(?,?,?)",(now,mode,cause))


def worker_event(db, status):
    with db:
        db.execute("begin immediate")
        armed = db.execute("select 1 from operator_link where mode in ('ACTIVE','EXIT_ONLY')").fetchone()
        if armed and status != "ONLINE":
            change(db, "PAUSED", "WORKER_LOST")
        elif armed and read(db)[0] == "PAUSED":
            change(db, "PAUSED", "LEASE_LOST")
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
        self.native_mode=config.get("native_mode")
        if self.native_mode:
            from .native import binding
            self.path=Path(config["ledger"]).resolve()
            self.uri=self.path.as_uri()+"?mode=rw"
            self.stop_file=Path(config["stop_file"])
            self.observation_only=False
            with closing(self.connect()) as db:
                require(db.execute("select binding from native_identity").fetchone()==(binding(config),)
                        and managed(db),"本机 QMT 执行账本不匹配")
            return
        require(self.key[:2]==("test","dry_run"),"当前执行器仅支持已注册的隔离演练账户")
        self.path = Path(config["ledger"]).resolve()
        self.stop_file = Path(config["stop_file"])
        self.observation_only=config.get("observation_panel") is True
        if self.observation_only:
            from .observation import Inbox
            self.uri=self.path.as_uri()+"?mode=rw"
            with Inbox(config).transaction() as db:
                require(managed(db),"未注册隔离收件面板")
            return
        require(Path(str(self.path)+".paper.sqlite").is_file(),"缺少演练账本")
        require(json.loads(Path(str(self.path)+".enrolled").read_text("utf8"))==list(self.key),"注册账户不匹配")
        self.uri = self.path.as_uri()+"?mode=rw"
        with closing(self.connect()) as db:
            require(db.execute("select scope from identity").fetchone()==(dump(self.key),),"账本账户不匹配")
            require(bool(db.execute("select 1 from model_binding").fetchone()) == config.get("require_qmt_model",False),
                    "模型绑定与注册设置不一致")
            exists = db.execute("select 1 from sqlite_master where name='operator_link'").fetchone()
            if exists and managed(db) and schema_current(db):
                return
            # Taking ownership prevents adopting an old runner that never checks this gate.
            with owner(self.path), db:
                db.executescript(SCHEMA)
                db.execute("begin immediate")
                upgrade(db)
                if not managed(db):
                    enroll(db)

    def connect(self):
        return sqlite3.connect(self.uri,uri=True,timeout=1.5)

    def set(self,mode,cause="OPERATOR"):
        with closing(self.connect()) as db, db:
            db.execute("begin immediate")
            row = read(db)
            require(row is not None,"找不到本地控制状态")
            require(mode in MODES, "未知链路状态")
            if mode in ARMED:
                require(not self.stop_file.exists(),"外部停止开关已生效")
                require(row[2]=="ONLINE" and 0 <= time.time()-row[3] <= WORKER_FRESH,"等待接收程序连通")
                require(model_available(db),"等待 QMT 模型就绪")
                if getattr(self,"native_mode",None):
                    native=db.execute("select seen from native_status where id=1").fetchone()
                    require(native and 0<=time.time()-native[0]<=5 and not db.execute("select 1 from native_fault").fetchone(),
                            "等待常驻模型新心跳或处理柜台差异")
                if row[0] == "PAUSED" and db.execute("select mode from operator_link").fetchone()[0] in ARMED:
                    change(db,"PAUSED","LEASE_LOST")
            change(db,mode,cause)

    def pulse(self):
        with closing(self.connect()) as db, db:
            db.execute("begin immediate")
            if db.execute("select mode from operator_link").fetchone()[0] in ARMED:
                if read(db)[0] == "PAUSED":
                    change(db, "PAUSED", "LEASE_LOST")
                elif self.stop_file.exists() or not model_available(db):
                    change(db, "PAUSED", "INTERLOCK")
                else:
                    db.execute("update operator_link set lease_until=? where id=1",(time.time()+LEASE,))

    def snapshot(self):
        with closing(self.connect()) as db:
            db.execute("begin")
            mode, _, worker, progress = read(db)
            required = bool(db.execute("select 1 from model_binding").fetchone())
            outstanding = db.execute("select count(*) from children where confirmed=0").fetchone()[0]
            history = db.execute("select at,mode,reason from operator_history order by id desc limit 3").fetchall()
            positions = db.execute("select count(*) from holdings where total>0").fetchone()[0]
            return dict(mode=mode,positions=positions,worker=worker,online=worker=="ONLINE" and 0<=time.time()-progress<=WORKER_FRESH,
                        required=required,model_ok=model_available(db),brake=self.stop_file.exists(),
                        outstanding=outstanding,history=history)
