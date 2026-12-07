"""Collect ETF review evidence and export one ledger per Shanghai calendar month."""
import argparse
from contextlib import closing, contextmanager
from datetime import date, datetime, time, timedelta
import fcntl
import json
import os
from pathlib import Path
import re
import signal
import sqlite3
import sys
import threading
from time import monotonic
from zoneinfo import ZoneInfo

import psycopg

from tools import monthly_book, monthly_daily, monthly_quotes


SH = ZoneInfo("Asia/Shanghai")
OBSERVATION_START = date(2026, 11, 30)
STOP = threading.Event()
SAMPLE_SECONDS = 5


def month_start(value):
    if not re.fullmatch(r"[0-9]{4}-(0[1-9]|1[0-2])", value):
        raise ValueError("month must be YYYY-MM")
    return date.fromisoformat(value + "-01")


def next_month(day):
    return (day.replace(day=28) + timedelta(days=4)).replace(day=1)


def emit(action, **fields):
    print(json.dumps(dict(at=datetime.now(SH).isoformat(timespec="seconds"),
                          action=action, **fields), ensure_ascii=False, default=str), flush=True)


def error_code(exc):
    # Connection exception strings may contain a DSN; logs retain only typed diagnostics.
    state = getattr(exc, "sqlstate", None)
    return type(exc).__name__ + ("/" + state if isinstance(state, str) and re.fullmatch(r"[0-9A-Z]{5}", state) else "")


def pg_connect():
    dsn = os.environ["DATABASE_URL"].replace("postgresql+asyncpg://", "postgresql://", 1)
    return psycopg.connect(dsn, autocommit=True, connect_timeout=5, application_name="etf-monthly-review",
                           options="-c default_transaction_read_only=on -c statement_timeout=25000 "
                                   "-c lock_timeout=2500 -c search_path=stock_v4_stage2,pg_catalog "
                                   "-c timezone=Asia/Shanghai")


@contextmanager
def review_db(root):
    root.mkdir(mode=0o750, parents=True, exist_ok=True)
    with closing(sqlite3.connect(root / "review.sqlite3", timeout=10)) as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("PRAGMA temp_store=MEMORY")
        db.execute("CREATE TABLE IF NOT EXISTS review_tasks (task TEXT PRIMARY KEY, stamp TEXT NOT NULL)")
        monthly_daily.init(db)
        monthly_quotes.init(db)
        db.commit()
        yield db


def task_value(db, key):
    row = db.execute("SELECT stamp FROM review_tasks WHERE task=?", (key,)).fetchone()
    return row[0] if row else None


def record(db, key, stamp):
    db.execute("INSERT INTO review_tasks VALUES(?,?) ON CONFLICT(task) DO UPDATE SET stamp=excluded.stamp",
               (key, stamp))
    db.commit()


def calendar(pg, ns):
    row = pg.execute("SELECT config->'calendar' FROM v22_accounts WHERE ns=%s", (ns,)).fetchone()
    if not row or not row[0]:
        raise ValueError("account calendar unavailable")
    return {date.fromisoformat(v) for v in row[0]}


def in_capture_window(now):
    clock = now.time()
    return time(9, 30) <= clock <= time(11, 31) or time(13) <= clock <= time(15, 10)


def export_month(pg, db, ns, root, month, *, start, output=None):
    month_start(month)
    output = output or root / "months" / (month + ".xlsx")
    output.parent.mkdir(mode=0o750, parents=True, exist_ok=True)
    # The register and month-end reports must reconcile against a single account state.
    with pg.transaction():
        pg.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        result = monthly_book.export_month(pg, db, ns, month, output, start_day=start.isoformat())
    db.commit()
    summarize(db, ns, result.pop("observation", None), month)
    return dict(month=month, file=str(output), result=result)


def summarize(db, ns, payload, month):
    """Print the observation-window roll-up merged across stored month exports (not an account read)."""
    db.execute("""CREATE TABLE IF NOT EXISTS monthly_observation_v1(
        ns TEXT NOT NULL, month TEXT NOT NULL, payload TEXT NOT NULL, PRIMARY KEY(ns,month))""")
    if payload is not None:
        db.execute("INSERT INTO monthly_observation_v1 VALUES(?,?,?) ON CONFLICT(ns,month) DO UPDATE SET payload=excluded.payload",
                   (ns, month, json.dumps(payload, ensure_ascii=False, default=str)))
        db.commit()
    cycles, verified, weekly, boards = set(), set(), {}, {}
    for (raw,) in db.execute("SELECT payload FROM monthly_observation_v1 WHERE ns=? ORDER BY month", (ns,)):
        data = json.loads(raw)
        cycles.update(data.get("cycles", []))
        verified.update(data.get("verified", []))
        for scope, period, family, board, sid, count in data.get("grouped", []):
            if scope != "周":
                continue
            if board == "大类去重":
                weekly[(period, family)] = weekly.get((period, family), 0) + count
            else:
                boards[(period, family, board, sid)] = boards.get((period, family, board, sid), 0) + count
    pairs = {}
    for (week, family), count in weekly.items():
        following = (date.fromisoformat(week) + timedelta(days=7)).isoformat()
        pairs.setdefault(family, {})[week] = count + weekly.get((following, family), 0)
    emit("observation_summary", since=OBSERVATION_START, cycles=len(cycles), verified_fee_cycles=len(verified),
         ten_cycles_reached=len(cycles) >= 10,
         family_two_week_hits={f: dict(sorted(v.items())) for f, v in sorted(pairs.items())},
         family_weekly=[[w, f, c] for (w, f), c in sorted(weekly.items())],
         board_weekly=[[w, f, b, s, c] for (w, f, b, s), c in sorted(boards.items())])


def archive(pg, db, args, now):
    first = OBSERVATION_START.replace(day=1)
    start = first
    marker = task_value(db, "last_final_month")
    if marker:
        # Closing months are finalized the next month; missed months are replayed in order.
        start = max(first, next_month(month_start(marker)))
    current = now.date().replace(day=1)
    while start < current:
        key = start.strftime("%Y-%m")
        result = export_month(pg, db, args.namespace, args.data, key, start=OBSERVATION_START)
        record(db, "last_final_month", key)
        emit("finalized", **result)
        start = next_month(start)
    if current >= first:
        return export_month(pg, db, args.namespace, args.data, current.strftime("%Y-%m"), start=OBSERVATION_START)
    return {}


def daily(pg, db, args, now):
    # Register actual PAUSED leaders before backfilling their five completed trading days.
    # Published reports are immutable and the exporter caches the small set of matching rows.
    start = OBSERVATION_START.replace(day=1)
    marker = task_value(db, "last_final_month")
    if marker:
        start = max(start, next_month(month_start(marker)))
    while start <= now.date():
        first = max(start, OBSERVATION_START)
        stop = min(next_month(start), now.date() + timedelta(days=1))
        if first < stop:
            with pg.transaction():
                pg.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
                monthly_book.sector_review(pg, db, args.namespace, first, stop)
            db.commit()
        start = next_month(start)
    source = None if args.saved_only else monthly_daily.tushare_source(args.daily_config)
    result = monthly_daily.collect(pg, db, args.namespace, now, source=source)
    db.commit()
    return result


def recover_saved_exits(pg, db, ns, now):
    """After downtime use only retained quotes for missed sale days, never query a live feed for past days."""
    marker = task_value(db, "replayed_before")
    lower = date.fromisoformat(marker) if marker else OBSERVATION_START
    stop = now.date()
    if lower >= stop:
        return 0
    rows = pg.execute("""WITH a AS (SELECT body FROM v22_accounts WHERE ns=%s),
       eligible AS (SELECT o->>'id' AS id FROM a,jsonb_array_elements(body->'orders') o
                    WHERE o->>'reason'=ANY(%s))
       SELECT DISTINCT ((f->>'at')::timestamptz AT TIME ZONE 'Asia/Shanghai')::date AS day
       FROM a,jsonb_array_elements(body->'fills') f JOIN eligible ON id=f->>'order_id'
       WHERE (f->>'at')::timestamptz >= %s AND (f->>'at')::timestamptz < %s ORDER BY day""",
       (ns, list(monthly_quotes.REASONS), datetime.combine(lower,time.min,SH), datetime.combine(stop,time.min,SH))).fetchall()
    for (day,) in rows:
        monthly_quotes.collect(pg, db, ns, datetime.combine(day,time(23,59,59),SH), source=None)
        db.commit()
    record(db,"replayed_before",stop.isoformat())
    return len(rows)


def routine(now, trading, db):
    day = now.date().isoformat()
    if trading and in_capture_window(now):
        return "quotes"
    if now.time() >= time(18, 10):
        slot = "evening"
    elif now.time() >= time(16, 10):
        slot = "close"
    else:
        slot = "catchup"
    current = now.strftime("%Y-%m")
    previous = (now.date().replace(day=1) - timedelta(days=1)).strftime("%Y-%m")
    month_due = previous >= OBSERVATION_START.strftime("%Y-%m") and (
        (task_value(db, "last_final_month") or "") < previous)
    if slot == "catchup" and not (month_due or trading and now.time() < time(9, 15)):
        return None
    if not trading and not month_due:
        return None
    if current >= OBSERVATION_START.strftime("%Y-%m") and task_value(db, "run_" + slot) != day:
        return slot
    return None


def serve(db, args):
    with (args.data / "collector.lock").open("a+b") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return run_loop(db, args)


def run_loop(db, args):
    feed = None if args.saved_only else monthly_quotes.build_source(args.tickflow_config)
    last_calendar, days, pg, heartbeat = None, set(), None, 0
    emit("started", namespace=args.namespace, observation_start=OBSERVATION_START)
    try:
        while not STOP.is_set():
            tick = monotonic()
            now = datetime.now(SH)
            wait = 25
            try:
                if pg is None or pg.closed:
                    pg = pg_connect()
                if last_calendar != now.date():
                    days = calendar(pg, args.namespace)
                    if max(days) < now.date():
                        raise ValueError("trade calendar expired")
                    last_calendar = now.date()
                task = routine(now, now.date() in days, db)
                if task == "quotes":
                    wait = SAMPLE_SECONDS
                    monthly_quotes.collect(pg, db, args.namespace, now, source=feed)
                    db.commit()
                elif task:
                    recover_saved_exits(pg, db, args.namespace, now)
                    stats = daily(pg, db, args, now)
                    # Import saved evidence even on a restart after market close.
                    monthly_quotes.collect(pg, db, args.namespace, now,
                                           source=feed if now.time() >= time(15) else None)
                    db.commit()
                    report = archive(pg, db, args, now)
                    record(db, "run_" + task, now.date().isoformat())
                    emit(task, daily=stats, export=report)
                elif now.date() in days and (
                        time(9, 28) <= now.time() < time(9, 30) or time(12, 58) <= now.time() < time(13)):
                    wait = SAMPLE_SECONDS
                if tick - heartbeat >= 60:
                    record(db, "last_healthy", now.isoformat(timespec="seconds"))
                    heartbeat = tick
            except Exception as exc:
                db.rollback()
                emit("error", stage=locals().get("task"), code=error_code(exc))
                record(db, "last_error", now.isoformat(timespec="seconds") + " " + error_code(exc))
                if pg is not None:
                    pg.close()
                pg = None
                wait = 20 if in_capture_window(now) else 90
            STOP.wait(max(0.2, wait - (monotonic() - tick)))
    finally:
        if pg is not None:
            pg.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["serve", "collect", "export", "status"])
    parser.add_argument("--data", type=Path, default=Path("/review-data"))
    parser.add_argument("--namespace", default="stock-v4:prod:baseline")
    parser.add_argument("--daily-config", default="/app/automation/etf-statistics.json")
    parser.add_argument("--tickflow-config", default="/app/automation/tickflow.json")
    parser.add_argument("--saved-only", action="store_true", help="use only previously stored inputs")
    parser.add_argument("--month", help="Shanghai closing month, YYYY-MM")
    parser.add_argument("--include-pre-observation", action="store_true",
                        help="export explicitly marked historical validation to a separate --output file")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    if args.include_pre_observation and (args.action != "export" or args.output is None):
        parser.error("validation data requires export --output")
    now = datetime.now(SH)
    with review_db(args.data) as db:
        bound = task_value(db, "source_namespace")
        if bound is None:
            record(db, "source_namespace", args.namespace)
        elif bound != args.namespace:
            raise ValueError("use a dedicated data directory for each account namespace")
        if args.action == "serve":
            for sig in (signal.SIGTERM, signal.SIGINT):
                signal.signal(sig, lambda *_: STOP.set())
            return serve(db, args)
        if args.action == "status":
            emit("status", tasks=dict(db.execute("SELECT task,stamp FROM review_tasks ORDER BY task")),
                 months=sorted(p.name for p in (args.data / "months").glob("*.xlsx")))
            return
        with closing(pg_connect()) as pg:
            if args.action == "collect":
                quotes = monthly_quotes.collect(pg, db, args.namespace, now, source=None if args.saved_only
                                                else monthly_quotes.build_source(args.tickflow_config))
                db.commit()
                emit("collected", quotes=quotes, daily=daily(pg, db, args, now))
            else:
                month = args.month or now.strftime("%Y-%m")
                first = month_start(month)
                if args.include_pre_observation and (args.output.resolve().is_relative_to((args.data / "months").resolve())):
                    parser.error("historical validation must be outside formal months")
                emit("exported", **export_month(pg, db, args.namespace, args.data, month,
                     start=first if args.include_pre_observation else OBSERVATION_START, output=args.output))


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        emit("failed", code=error_code(exc))
        sys.exit(1)
