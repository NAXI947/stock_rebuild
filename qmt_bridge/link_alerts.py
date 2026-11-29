"""Observe immutable Windows panel heartbeats on the execution host and notify via its QQ relay."""
import argparse
import json
import logging
import re
import socket
import sqlite3
import time
from datetime import datetime, time as wall_time
from pathlib import Path
from types import SimpleNamespace

from .protocol import clock, load, validate
from .runner import SHANGHAI

LABELS = {"ACTIVE": "已开启", "EXIT_ONLY": "暂停新开，持仓卖出继续",
          "PAUSED": "买卖已暂停，自动止损止盈已暂停", "STOPPED": "链路已停止并请求撤余单"}
CAUSES = {"OPERATOR": "手动操作", "WINDOW_CLOSED": "确认退出控制台", "WORKER_LOST": "接收程序离线",
          "LEASE_LOST": "面板或接收程序失联", "INTERLOCK": "模型或风控就绪条件失效",
          "REOPENED": "面板重新启动", "ENROLLED": "账户注册"}
HB = re.compile(r"hb_([1-9][0-9]*)\.json\Z")


class Monitor:
    def __init__(self, state, account):
        self.account = account
        self.key = ("test", "dry_run", account)
        self.db = sqlite3.connect(state)
        self.db.executescript("""
            create table if not exists cursor(account text primary key,seq integer,reported real,mode text,seen integer);
            create table if not exists notices(key text primary key,text text,state text,tries integer,due real);
            update notices set state='UNCERTAIN' where state='SENDING';
        """)
        with self.db:
            row = self.db.execute("select account from cursor").fetchone()
            if row and row[0] != account:
                raise ValueError("monitor database belongs to another account")
            self.db.execute("insert or ignore into cursor values(?, -1, 0, 'UNKNOWN', 0)", (account,))
        self.stamp = None

    def notice(self, key, when, level, detail):
        key = f"qmt-link:{self.account}:{key}"
        text = f"【QMT 演练链路 · {level}】{self.account}\n{when:%Y-%m-%d %H:%M:%S} 北京时间\n{detail}"
        self.db.execute("insert or ignore into notices values(?,?,'PENDING',0,0)", (key, text))

    def accept(self, raw, name, now, in_session, baseline=False):
        hb = load(raw)
        if validate("heartbeat", hb, self.key) != name:
            raise ValueError("heartbeat filename mismatch")
        at = clock(hb["reported_at"])
        if at.timestamp() > now.timestamp() + 5:
            raise ValueError("future heartbeat")
        seq, last_at, old_mode, seen = self.db.execute("select seq,reported,mode,seen from cursor").fetchone()
        if hb["sequence"] <= seq:
            return
        mode = hb.get("request_link_state", "UNKNOWN")
        changes = hb.get("link_transitions", [])
        with self.db:
            for event in changes:
                if event["id"] <= seen:
                    continue
                since = clock(event["at"])
                new = event["mode"]
                if not baseline and new != "ACTIVE":
                    level = "高优先级" if new in ("PAUSED","STOPPED") and in_session(since) else "状态提示"
                    self.notice(f"change:{event['id']}", since, level,
                                LABELS[new] + "。原因：" + CAUSES.get(event["source"],event["source"]))
                seen = event["id"]
            self.db.execute("update cursor set seq=?,reported=?,mode=?,seen=?",
                            (hb["sequence"], max(last_at,at.timestamp()), mode, seen))

    def scan(self, queue, now, in_session):
        dirs = [queue/"heartbeat", queue/"heartbeat_archive"]
        seq = self.db.execute("select seq from cursor").fetchone()[0]
        stamp = tuple(d.stat().st_mtime_ns for d in dirs)
        if self.stamp != stamp:
            next_seq = seq+1
            pending = []
            while seq>=0 and any((d/f"hb_{next_seq}.json").is_file() for d in dirs):
                pending.append((next_seq,f"hb_{next_seq}.json"))
                next_seq += 1
            if not pending or now.timestamp() >= getattr(self,"rescan_at",0):
                names = {p.name for d in dirs for p in d.iterdir() if HB.fullmatch(p.name)}
                pending = sorted((int(n[3:-5]),n) for n in names if int(n[3:-5]) > seq)
                self.rescan_at = now.timestamp()+60
            # First installation establishes the current state without replaying historical alerts.
            if seq == -1 and pending:
                pending = pending[-1:]
            for _, name in pending:
                for d in dirs:
                    try:
                        raw = (d/name).read_bytes()
                        break
                    except FileNotFoundError:
                        continue
                else:
                    return
                try:
                    self.accept(raw, name, now, in_session, baseline=seq==-1)
                except (ValueError, KeyError, TypeError, UnicodeError) as exc:
                    logging.warning("invalid heartbeat %s: %s",name,type(exc).__name__)
            if seq == -1:
                with self.db:
                    self.db.execute("update cursor set seq=0 where seq=-1")
            self.stamp = stamp
        self.check_age(now, in_session)

    def check_age(self, now, in_session):
        seq, reported, mode = self.db.execute("select seq,reported,mode from cursor").fetchone()
        if mode in ("ACTIVE","EXIT_ONLY") and now.timestamp()-reported > 30 and in_session(now):
            # One notice for a continuous outage, including after a service restart.
            with self.db:
                self.notice(f"stale:{seq}",now,"高优先级","超过 30 秒未收到有效心跳。请检查 Windows 接收程序和网络，核对持仓退出保护。")

    def flush(self, sender, now):
        from modules.strategy_hermes.stage2.outbox import DeliveryPermanent, DeliveryUncertain
        row = self.db.execute("""select key,text,tries from notices where state='PENDING' and due<=?
                                 order by rowid limit 1""",(now,)).fetchone()
        if not row:
            return
        key, text, tries = row
        with self.db:
            self.db.execute("update notices set state='SENDING',tries=tries+1 where key=?",(key,))
        try:
            sender(key, text)
            state = "ACCEPTED"
        except DeliveryPermanent:
            state = "FAILED"
        except DeliveryUncertain:
            state = "UNCERTAIN"
        except (TimeoutError, ConnectionError, FileNotFoundError, PermissionError):
            state = "PENDING"
        with self.db:
            self.db.execute("update notices set state=?,due=? where key=?",
                            (state,now + min(300, 5 * 2**min(tries,6)),key))
        logging.info("QQ event %s %s",key,state)


def send(socket_path, key, text):
    from modules.strategy_hermes.stage2.notifications import deliver_qq
    from modules.strategy_hermes.stage2.octop_client import OctopClient
    with socket.socket(socket.AF_UNIX) as sock:
        sock.settimeout(3)
        try:
            sock.connect(str(socket_path))
        except OSError as exc:
            raise ConnectionError("QQ relay connection failed") from exc
        sock.setblocking(True)
        client = OctopClient(sock.fileno(), sock.fileno())
        deliver_qq(None, client, SimpleNamespace(event_key=key,payload={"text":text}))


def market_open(calendar, at):
    day = at.date().isoformat()
    # Outside the published calendar horizon, err on the side of notifying on weekdays.
    return calendar.get(day, at.weekday()<5) and (wall_time(9,15)<=at.time()<=wall_time(11,30)
                              or wall_time(13)<=at.time()<=wall_time(15))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("queue","state","calendar"):
        parser.add_argument("--"+name,type=Path,required=True)
    parser.add_argument("--socket",type=Path,help="QQ relay of this environment; omit to retain notices locally")
    parser.add_argument("--account", required=True)
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO)
    monitor = Monitor(args.state,args.account)
    days = {}
    version = None
    while True:
        now = datetime.now(SHANGHAI)
        try:
            stamp = args.calendar.stat().st_mtime_ns
            if stamp != version:
                updated = json.loads(args.calendar.read_text())["days"]
                if not isinstance(updated,dict) or not all(type(opened) is bool for opened in updated.values()):
                    raise ValueError("invalid trading calendar")
                days, version = updated, stamp
        except (OSError,KeyError,ValueError) as exc:
            logging.error("calendar read failed: %s",type(exc).__name__)
        try:
            monitor.scan(args.queue,now,lambda at:market_open(days,at))
        except (OSError,KeyError,ValueError) as exc:
            logging.error("heartbeat scan failed: %s",type(exc).__name__)
            monitor.check_age(now,lambda at:market_open(days,at))
        if args.socket is not None:
            monitor.flush(lambda key,text:send(args.socket,key,text),now.timestamp())
        time.sleep(1.25)


if __name__=="__main__":
    main()
