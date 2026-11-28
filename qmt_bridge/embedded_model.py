# coding: gbk
"""QMT embedded dry-run receipt. Uses local SQLite only; compatible with Python 3.6."""
import datetime
import hashlib
import json
import os
from pathlib import Path
from contextlib import closing


def observe(config):
    import sqlite3
    alias = config["account_alias"]
    if (config["environment"], config["bridge_mode"], config["require_qmt_model"]) != ("test", "dry_run", True):
        raise ValueError("embedded model requires enrolled test/dry_run")
    uri = Path(config["ledger"]).resolve().as_uri() + "?mode=rw"
    # Limit time spent in the QMT callback. SQLite retries contention on the next tick.
    with closing(sqlite3.connect(uri, uri=True, timeout=0.05)) as db, db:
        db.execute("begin immediate")
        identity = db.execute("select scope from identity").fetchone()
        if not identity or json.loads(identity[0].decode("utf8")) != ["test", "dry_run", alias]:
            raise ValueError("embedded model scope mismatch")
        if not db.execute("select 1 from model_binding where singleton=1").fetchone():
            raise ValueError("model participation not enrolled")
        db.execute("""insert or replace into model_health(singleton,seen_utc)
            values(1,strftime('%Y-%m-%dT%H:%M:%fZ','now'))""")
        rows = db.execute("""select m.parent,m.content_hash,p.raw from model_inbox m
            join parents p on m.parent=p.id where m.model_seen_utc is null
            and not exists(select 1 from quarantine q where q.queue='pending' and q.name=m.parent||'.json')
            order by m.rowid limit 8""").fetchall()
        for parent, expected, raw in rows:
            message = json.loads(raw.decode("utf8"))
            actual = hashlib.sha256(raw).hexdigest()
            if (actual != expected or parent != message["client_order_id"] or
                    [message[k] for k in ("environment","bridge_mode","account_alias")] != ["test","dry_run",alias]):
                raise ValueError("model instruction identity mismatch")
            db.execute("""update model_inbox set model_seen_hash=?,
                model_seen_utc=strftime('%Y-%m-%dT%H:%M:%fZ','now') where parent=? and model_seen_utc is null""",
                (actual,parent))
    return len(rows)


def hermes_poll(ctx):
    path = Path(os.environ["LOCALAPPDATA"]) / "HermesQmtBridge" / "model-binding.json"
    try:
        with open(str(path), encoding="utf8") as stream:
            binding = json.load(stream)
    except PermissionError as exc:
        print("HERMES_QMT_DRY binding denied", type(exc).__name__, str(exc))
        return False
    import sqlite3
    try:
        count = observe(binding)
        if count:
            print("HERMES_QMT_DRY received", count)
    except sqlite3.OperationalError as exc:
        if "locked" not in str(exc).lower():
            raise
    return True


def init(ctx):
    if ctx.do_back_test:
        print("HERMES_QMT_DRY requires ordinary model run")
        return
    if not hermes_poll(ctx):
        return
    ctx.schedule_run(hermes_poll, datetime.datetime.now(), -1, datetime.timedelta(seconds=1), "hermes_dry_model")
    print("HERMES_QMT_DRY started timer")


def handlebar(ctx):
    pass
