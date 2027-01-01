"""OCTOP v2.2.1 intraday systemic-risk light (INTRADAY_SYS_RISK), section 5.1-5.3.

Kaipanla 018 (market breadth) and every 041 board page are collected once per minute on
trading days within 09:25-11:31 and 12:59-15:01. Batches are saved in supplier_market_batches
under their own ``scope.purpose`` and never enter the frozen round snapshots. A pure state
machine re-derives NORMAL / RED / DATA_STALE_SILENT from the saved samples, so a restart or
a replay reaches the same state. The worker publishes every evaluation to
``<redis_prefix>snap:hermes:intraday_risk`` through snapshot_state and the outbox, and
writes a ``sys_risk`` account event whenever a v221 account's state changes.
"""
from datetime import datetime, time, timedelta
from decimal import Decimal, InvalidOperation
import json
import logging

import psycopg

from ..ledger import encode, fingerprint
from ..ratchet_v22 import SYS_RISK_DEFAULTS, is_v221, trading_seconds
from ..simulator import CHINA, moment
from .market_bootstrap import ProbeError, capture_request, fetch, normalize_kaipanla, save
from .market_panorama import normalize_background
from .provider_errors import ProviderFailure

LOG = logging.getLogger(__name__)
BREADTH = "intraday-breadth"
BOARDS = "intraday-boards"
DATASET = "intraday-risk"
REDIS_KEY = "snap:hermes:intraday_risk"
COLLECT = ((time(9, 25), time(11, 31)), (time(12, 59), time(15, 1)))
PUBLISH = (time(9, 25), time(15, 1))
PAGE_LIMIT = 6
STATES = ("NORMAL", "RED", "DATA_STALE_SILENT")
# A minute's board ratio needs at least this many distinct boards with a known return.
MIN_BOARDS = 200


# ---------- trading clock ----------
# trading_seconds lives in ratchet_v22 (shared with the v221 WEAK quote freshness check).


def _clock(text):
    return time.fromisoformat(text)


def _ratio(value):
    try:
        return Decimal(value) if value is not None else None
    except (InvalidOperation, TypeError, ValueError):
        return None


def _text(value):
    return None if value is None else str(value)


# ---------- samples ----------
def breadth_sample(body, collected_at):
    up, down = body.get("up_count"), body.get("down_count")
    count = (up or 0) + (down or 0) if type(up) is int and type(down) is int else None
    return dict(at=collected_at, up_count=up, down_count=down, count=count,
                limit_down_count=body.get("limit_down_count"),
                up_ratio=Decimal(up) / Decimal(count) if count else None)


def board_ratio(pages):
    """Share of boards with a positive return among boards whose return is known.

    The minute's pages (in collection order) are merged by board id and the last occurrence wins:
    the ranking can move between page requests, so a board may appear on two pages. The ratio
    needs one reported total, one trade day and at least MIN_BOARDS distinct boards with a known
    return; otherwise the minute has no board ratio.
    """
    rows, totals, days = {}, set(), set()
    for body in pages:
        totals.add(body.get("reported_total"))
        days.update(body.get("trade_days") or ())
        for row in body.get("rows") or ():
            if not isinstance(row, list) or len(row) < 4:
                return None
            rows[str(row[0])] = row
    if len(totals) != 1 or len(days) != 1:
        return None
    values = [value for value in (_ratio(row[3]) for row in rows.values()) if value is not None and value.is_finite()]
    if len(values) < MIN_BOARDS:
        return None
    return Decimal(sum(value > 0 for value in values)) / Decimal(len(values))


def read_samples(conn, day, cache=None):
    """Saved minute samples of one trading day, keyed by minute; parsed bodies are cached by batch."""
    cache = {} if cache is None else cache
    start = datetime.fromisoformat(day + "T00:00:00+08:00")
    rows = conn.execute("""SELECT batch_id,endpoint,scope,collected_at FROM supplier_market_batches
        WHERE provider='kaipanla' AND endpoint IN ('018','041') AND collected_at>=%s AND collected_at<%s
          AND scope->>'purpose' IN (%s,%s) AND scope->>'trade_date'=%s ORDER BY collected_at,batch_id""",
        (start, start + timedelta(days=1), BREADTH, BOARDS, day)).fetchall()
    missing = [row[0] for row in rows if row[0] not in cache]
    if missing:
        for batch, body in conn.execute("SELECT batch_id,body FROM supplier_market_batches WHERE batch_id=ANY(%s)",
                                        (missing,)).fetchall():
            cache[batch] = json.loads(body) if isinstance(body, str) else body
    minutes = {}
    for batch, endpoint, scope, collected in rows:
        scope = json.loads(scope) if isinstance(scope, str) else scope
        item = minutes.setdefault(scope["minute"], dict(minute=scope["minute"], breadth=None, pages=[], boards_at=None))
        collected = collected.astimezone(CHINA)
        if endpoint == "018":
            if item["breadth"] is None or item["breadth"]["at"] < collected:
                item["breadth"] = breadth_sample(cache[batch], collected)
        else:
            item["pages"].append(cache[batch])
            item["boards_at"] = max(item["boards_at"] or collected, collected)
    samples = []
    for minute in sorted(minutes):
        item = minutes[minute]
        if item["breadth"] is None and not item["pages"]:
            continue
        sample = dict(item["breadth"] or dict(at=None, up_ratio=None, count=None), minute=minute,
                      board_up_ratio=board_ratio(item["pages"]) if item["pages"] else None,
                      boards_at=item["boards_at"])
        samples.append(sample)
    return samples


# ---------- pure state machine ----------
def evaluate(samples, now, params=None):
    """Return the light at ``now`` from the day's saved samples (pure; section 5.2)."""
    p = params or SYS_RISK_DEFAULTS
    now = now.astimezone(CHINA)
    start, a_from, b_from = (_clock(p[k]) for k in ("sample_from", "a_from", "b_from"))
    ratio = lambda key: Decimal(p[key])
    window = p["b_board_window_minutes"] * 60
    lock = p["lock_minutes"] * 60
    risk = dict(state="NORMAL", trigger=None, lit_at=None, lit_ts=None, trough=None)
    # After each RED -> NORMAL release, condition B is re-anchored: the up_ratio peak restarts from
    # the release sample and the board window never reaches back into the previous red episode.
    peak, streak, boards, released_ts, released_at = None, 0, [], None, None
    for s in samples:
        at = s.get("at")
        if at is None or at > now or at.time() < start:
            continue
        clock = at.time()
        if time(11, 30) <= clock < time(13, 0) or clock >= time(15, 0):
            continue  # lunch and after close: no trigger/release decision, lock paused
        up, board = s["up_ratio"], s.get("board_up_ratio")
        if up is None or (s.get("count") or 0) < p["min_breadth_count"]:
            streak = 0
            continue
        ts = trading_seconds(at)
        if board is not None:
            boards.append((ts, board))
        if clock >= b_from:
            peak = up if peak is None else max(peak, up)
        streak = streak + 1 if board is not None and up < ratio("a_up_ratio") and board < ratio("a_board_up_ratio") else 0
        a = clock >= a_from and (streak >= p["a_samples"] or (
            (s.get("limit_down_count") or 0) >= p["a_panic_limit_down"] and up < ratio("a_panic_up_ratio")))
        since = ts - window if released_ts is None else max(ts - window, released_ts)
        recent = [value for when, value in boards if when >= since]
        b = clock >= b_from and (
            (peak is not None and peak - up >= ratio("b_drop"))
            or (board is not None and board < ratio("b_board_ceiling") and max(recent) - board >= ratio("b_board_drop")))
        if risk["state"] == "NORMAL":
            if a or b:
                risk = dict(state="RED", trigger="AB" if a and b else "A" if a else "B",
                            lit_at=at.isoformat(), lit_ts=ts, trough=up)
            continue
        risk["trough"] = min(risk["trough"], up)
        if (risk["trigger"] == "A" and b) or (risk["trigger"] == "B" and a):
            risk["trigger"] = "AB"
        if ts - risk["lit_ts"] >= lock:
            release_a = up > ratio("release_a_up_ratio")
            release_b = up >= risk["trough"] + ratio("release_b_rebound")
            done = {"A": release_a, "B": release_b, "AB": release_a and release_b}[risk["trigger"]]
            if done:
                risk = dict(state="NORMAL", trigger=None, lit_at=None, lit_ts=None, trough=None)
                peak, released_ts, released_at = up, ts, at.isoformat()
    breadth = [s for s in samples if s.get("at") is not None and s["at"] <= now]
    boards_seen = [s for s in samples if s.get("boards_at") is not None and s["boards_at"] <= now
                   and s.get("board_up_ratio") is not None]
    latest = breadth[-1] if breadth else None
    latest_board = boards_seen[-1] if boards_seen else None
    clock_now = trading_seconds(now)
    reasons = []
    if latest is None:
        reasons.append("NO_BREADTH")
    else:
        if clock_now - trading_seconds(latest["at"]) > p["fresh_seconds"]:
            reasons.append("BREADTH_STALE")
        if (latest.get("count") or 0) < p["min_breadth_count"]:
            reasons.append("BREADTH_COUNT_LOW")
    if latest_board is None:
        reasons.append("NO_BOARDS")
    elif clock_now - trading_seconds(latest_board["boards_at"]) > p["fresh_seconds"]:
        reasons.append("BOARDS_STALE")
    # Trading seconds since the data last satisfied every freshness rule (for the low-frequency alert).
    good = [s["at"] for s in breadth if (s.get("count") or 0) >= p["min_breadth_count"]]
    stale_seconds = None
    if reasons:
        ends = [trading_seconds(good[-1]) if good else None,
                trading_seconds(latest_board["boards_at"]) if latest_board else None]
        fresh_until = min(ends) + p["fresh_seconds"] if None not in ends else 0
        stale_seconds = max(0, clock_now - fresh_until)
    state = "DATA_STALE_SILENT" if reasons else risk["state"]
    current = latest or {}
    metrics = dict(up_ratio=_text(current.get("up_ratio")), up_count=current.get("up_count"),
                   down_count=current.get("down_count"), limit_down_count=current.get("limit_down_count"),
                   board_up_ratio=_text(latest_board["board_up_ratio"]) if latest_board else None,
                   peak_up_ratio=_text(peak), trough_up_ratio=_text(risk["trough"]), released_at=released_at,
                   breadth_at=latest["at"].isoformat() if latest else None,
                   boards_at=latest_board["boards_at"].isoformat() if latest_board else None,
                   samples=len(breadth))
    return dict(state=state, trigger=risk["trigger"] if state == "RED" else None,
                lit_at=risk["lit_at"] if state == "RED" else None, underlying=risk["state"],
                underlying_trigger=risk["trigger"], underlying_lit_at=risk["lit_at"],
                stale_reasons=reasons, stale_seconds=stale_seconds,
                trade_date=now.date().isoformat(), evaluated_at=now.isoformat(),
                data_at=max([v for v in (latest and latest["at"], latest_board and latest_board["boards_at"]) if v],
                            default=None),
                metrics=metrics)


# ---------- collection ----------
def _bucket(now):
    return now.strftime("%Y-%m-%d"), now.strftime("%H:%M")


def _wall():
    return datetime.now(CHINA)


def collect_breadth(ledger, captures, now, *, fetcher=fetch, clock=_wall):
    from .bulk_collect import RequestLog

    day, minute = _bucket(now)
    log = RequestLog(ledger, f"{BREADTH}:{day}:{minute.replace(':', '')}")

    def operation():
        request, _ = capture_request(captures, "018")
        body = fetcher(request, timeout=8)
        received = clock().astimezone(CHINA)
        result = normalize_background(body, received.isoformat())
        saved = save(ledger, "kaipanla", "018", dict(purpose=BREADTH, trade_date=day, minute=minute),
                     result, 1, None, received)
        return dict(state="STORED", batch=saved["batch"], collected_at=received.isoformat(),
                    up_count=result["up_count"], down_count=result["down_count"])

    return log.call("kaipanla:018:intraday", dict(endpoint="018", minute=minute), operation, limit=1), log


def collect_boards(ledger, captures, now, *, fetcher=fetch, clock=_wall):
    from .bulk_collect import RequestLog

    day, minute = _bucket(now)
    log = RequestLog(ledger, f"{BOARDS}:{day}:{minute.replace(':', '')}")
    pages, offset, total = [], 0, None
    for _ in range(PAGE_LIMIT):
        def operation(offset=offset):
            request, scope = capture_request(captures, "041", {"Index": str(offset)})
            received = clock().astimezone(CHINA)
            body, count, source = normalize_kaipanla(fetcher(request, timeout=8), "041", scope, received)
            if body.get("trade_days") != [day] or type(body.get("reported_total")) is not int:
                raise ProbeError("Kaipanla board page date or count changed")
            saved = save(ledger, "kaipanla", "041", dict(scope, purpose=BOARDS, trade_date=day, minute=minute),
                         body, count, source, received)
            return dict(batch=saved["batch"], rows=count, total=body["reported_total"], page_size=int(scope["st"]))

        page = log.call("kaipanla:041:intraday", [day, offset], operation, limit=PAGE_LIMIT)
        pages.append(page)
        total = page["total"] if total is None else total
        offset += page["rows"]
        if offset >= total or page["rows"] < page["page_size"]:
            break
    return dict(pages=len(pages), rows=offset, total=total, complete=offset == total), log


# ---------- publication ----------
def redis_key(ledger):
    prefix = ledger.settings.redis_prefix
    if ledger.origin == "FROZEN" or ledger.ns != prefix + "baseline":
        prefix += ledger.ns.removeprefix(prefix) + ":"
    return prefix + REDIS_KEY


def snapshot(result):
    body = {k: result[k] for k in ("trade_date", "state", "trigger", "lit_at", "evaluated_at", "metrics",
                                   "stale_reasons")}
    body.update(schema_version="intraday_sys_risk_v1", observed_at=result["evaluated_at"],
                data_at=result["data_at"].isoformat() if result["data_at"] else None)
    body["snapshot_id"] = "sys-risk-" + fingerprint(body)[:24]
    return body


def publish(ledger, result):
    """Save the snapshot and its outbox notice in one transaction; the Redis child delivers it."""
    from .market_snapshots import _save_snapshot

    with ledger._connect() as conn, conn.transaction():
        return _save_snapshot(conn, ledger.ns, DATASET, redis_key(ledger), snapshot(result))


def load(ledger):
    from .market_snapshots import read_snapshot

    with ledger._connect() as conn:
        return read_snapshot(conn, ledger.ns, DATASET)


def account_event(result):
    at = result["evaluated_at"]
    data_at = min(result["data_at"], moment(at)).isoformat() if result["data_at"] else at
    return dict(id=f"sys_risk:{result['trade_date']}:{at}", kind="sys_risk", at=at, data_at=data_at,
                trade_date=result["trade_date"], state=result["state"], trigger=result["trigger"],
                lit_at=result["lit_at"], metrics=result["metrics"])


def changed(account, result):
    saved = (account or {}).get("sys_risk") or {}
    return (saved.get("trade_date"), saved.get("state"), saved.get("trigger"), saved.get("lit_at")) != (
        result["trade_date"], result["state"], result["trigger"], result["lit_at"])


class IntradayBreadth:
    """Worker task: minute collection, evaluation, Redis snapshot and v221 account events."""

    def __init__(self, ledger, captures, calendar, *, clock=None, fetcher=fetch, qq_enabled=False):
        self.ledger, self.captures, self.calendar = ledger, captures, calendar
        self.clock = clock or (lambda: datetime.now(CHINA))
        self.fetcher = fetcher
        self.qq_enabled = qq_enabled
        self._collected = None
        self._evaluated = None
        self._cache = {}
        self._cache_day = None
        self._calendar_day = self._calendar_days = None
        self.requests = 0
        self.status = None

    def _days(self, day):
        if self._calendar_day != day:
            self._calendar_days, self._calendar_day = self._load_days(), day
        return self._calendar_days

    def _load_days(self):
        if isinstance(self.calendar, (list, tuple, set, frozenset)):
            return {d if isinstance(d, str) else d.isoformat() for d in self.calendar}
        from .reference_runtime import runtime_calendar
        return {d if isinstance(d, str) else d.isoformat()
                for d in runtime_calendar(self.ledger, self.calendar, self.clock())}

    def tick(self, _monotonic=None):
        now = self.clock().astimezone(CHINA)
        day, minute = _bucket(now)
        if not PUBLISH[0] <= now.time() < PUBLISH[1] or day not in self._days(day):
            return self.status
        if self._cache_day != day:
            self._cache, self._cache_day = {}, day
        collect = any(a <= now.time() < b for a, b in COLLECT)
        if collect and self._collected != (day, minute):
            self._collected = (day, minute)
            self._collect(now)
        elif self._evaluated == (day, minute):
            return self.status
        self._evaluated = (day, minute)
        self.status = self.evaluate_and_publish(self.clock().astimezone(CHINA))
        return self.status

    def _collect(self, now):
        parts = {}
        for name, job in (("breadth", collect_breadth), ("boards", collect_boards)):
            try:
                result, log = job(self.ledger, self.captures, now, fetcher=self.fetcher, clock=self.clock)
                self.requests += log.new_calls
                parts[name] = result
            except (OSError, ValueError, KeyError, TypeError, ArithmeticError, ProviderFailure,
                    psycopg.Error) as exc:
                parts[name] = dict(state="FAILED", error=type(exc).__name__)
                LOG.warning("intraday %s collection failed: %s", name, type(exc).__name__)
        return parts

    def params(self, account):
        revision = (account or {}).get("strategy_revision")
        return revision["sys_risk"] if is_v221(revision) else SYS_RISK_DEFAULTS

    def evaluate_and_publish(self, now):
        worker = getattr(self.ledger, "v22_worker", None)
        store = getattr(worker, "store", None)
        account = store.read() if store is not None else None
        with self.ledger._connect() as conn:
            samples = read_samples(conn, now.date().isoformat(), self._cache)
        result = evaluate(samples, now, self.params(account))
        publish(self.ledger, result)
        event = None
        if account is not None and is_v221(account.get("strategy_revision")) and changed(account, result):
            event = account_event(result)
            store.process(event)
        alert = self._stale_alert(result)
        scan_info = None
        from .opportunity_scan import opportunity_scan_enabled, run_minute_opportunity_scan
        if opportunity_scan_enabled():
            try:
                scan_info = run_minute_opportunity_scan(self.ledger, now.date().isoformat(), now)
            except Exception as exc:
                LOG.warning("opportunity scan failed: %s", type(exc).__name__)
                scan_info = {"state": "UNAVAILABLE", "error": type(exc).__name__}
        out = dict(state=result["state"], trigger=result["trigger"], lit_at=result["lit_at"],
                   evaluated_at=result["evaluated_at"], samples=result["metrics"]["samples"],
                   stale_reasons=result["stale_reasons"], account_event=event and event["id"],
                   stale_alert=alert, requests=self.requests)
        if scan_info is not None:
            out["opportunity_scan"] = scan_info
        return out

    def _stale_alert(self, result):
        params = SYS_RISK_DEFAULTS
        if result["state"] != "DATA_STALE_SILENT" or (result["stale_seconds"] or 0) <= params["stale_alert_minutes"] * 60:
            return None
        if not PUBLISH[0] <= moment(result["evaluated_at"]).time() < time(15, 0) or \
                moment(result["evaluated_at"]).time() < time(9, 30):
            return None
        LOG.warning("intraday breadth data stale for %ss: %s", int(result["stale_seconds"]),
                    ",".join(result["stale_reasons"]))
        from ..module_policies import qq_on
        if not qq_on(self.ledger,self.qq_enabled):
            return "LOGGED"
        day = result["trade_date"]
        key = f"v22-alert:{day}:INTRADAY_DATA_STALE:ACCOUNT"
        text = ("⚠️ 盘中系统性风险数据静默超过 15 个交易分钟，红灯暂不判定，沿用开盘定档\n"
                f"原因：{','.join(result['stale_reasons'])}｜时间：{result['evaluated_at']}（北京时间）")
        payload = dict(kind="v22_alert", reason="INTRADAY_DATA_STALE", etf=None, text=text, at=result["evaluated_at"])
        with self.ledger._connect() as conn:
            conn.execute("""INSERT INTO outbox(ns,report_id,event_key,target,payload)
                            VALUES(%s,%s,%s,'octop',%s) ON CONFLICT DO NOTHING""",
                         (self.ledger.ns, key, key, encode(payload)))
        return "QUEUED"
