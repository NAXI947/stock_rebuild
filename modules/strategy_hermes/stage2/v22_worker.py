"""Optional frozen-account execution in the existing test worker."""

from contextlib import ExitStack, contextmanager
from dataclasses import replace
from datetime import datetime, time
import json
import logging
import math
import os
from pathlib import Path
from threading import Lock
from urllib.parse import urlencode
from urllib.request import Request

import psycopg

from ..ledger import encode
from ..manual_actions import action_schedule
from ..simulator import Calendar, CHINA, CODE, moment, session
from .http_json import ProviderSession
from .inputs import CLOSED_STATUS, SharedMarket, document, read_file
from .market_snapshots import publish_live_etfs, uses_live_etf_feed
from .market_bootstrap import (
    TICKFLOW_URL,
    fetch,
    normalize_tickflow,
    normalize_tickflow_depth,
    tickflow_config,
)
from .market_regime import classify
from .postgres import BoundConnection, PostgresLedger
from .reference_runtime import runtime_calendar
from .settings import parse_costs_config
from .v22_inputs import published_event
from .v22_monitor import QuoteMonitor
from .v22_replay import FrozenAccount, LiveAccount
from ..ratchet_v22 import is_v221


LOG = logging.getLogger(__name__)


def stored_daily_closes(conn, codes, days, at, *, cutoff=None, limits=None):
    """20 unadjusted closes per ETF from saved etf_statistics_daily batches known at ``at``.

    A missing T-1 close may be replaced by the frozen round's TickFlow ``pre_close_cny``: the
    same-day observations up to ``cutoff`` must agree on it, and a known T adjustment-factor change
    (etf_statistics_adj) refuses it (``daily_trend.stored_closes``).
    """
    from .daily_trend import stored_closes
    from .etf_statistics import ADJUSTMENT, DAILY, PROVIDER
    from .inputs import document

    cutoff = at if not cutoff else moment(cutoff) if isinstance(cutoff, str) else cutoff
    day = at.astimezone(CHINA).date()
    start = datetime.combine(day, time(0), CHINA)
    result = {}
    for code in codes:
        rows = conn.execute("""SELECT body,collected_at FROM supplier_market_batches
            WHERE provider=%s AND endpoint=%s AND scope->>'ts_code'=%s AND collected_at<=%s
            ORDER BY collected_at DESC,batch_id DESC LIMIT 3""", (PROVIDER, DAILY, code, at)).fetchall()
        daily = [row | dict(available_at=available.isoformat())
                 for body, available in rows for row in document(body)["rows"]]
        low, high = conn.execute("""SELECT min(pre_close_cny),max(pre_close_cny) FROM supplier_etf_quote_observations
            WHERE provider='tickflow' AND code=%s AND observed_at>=%s AND observed_at<=%s AND pre_close_cny>0""",
            (code, start, cutoff)).fetchone()
        pre_close = str(low) if low is not None and low == high else None
        adjustments = conn.execute("""SELECT body FROM supplier_market_batches
            WHERE provider=%s AND endpoint=%s AND scope->>'ts_code'=%s AND collected_at<=%s
            ORDER BY collected_at DESC,batch_id DESC LIMIT 1""", (PROVIDER, ADJUSTMENT, code, at)).fetchone()
        factors = {row.get("trade_date"): row.get("adj_factor")
                   for row in (document(adjustments[0])["rows"] if adjustments else ()) if row.get("code") == code}
        earlier = [d for d in sorted(factors) if d < day.isoformat()]
        ex_rights = day.isoformat() in factors and bool(earlier) and factors[day.isoformat()] != factors[earlier[-1]]
        result[code] = stored_closes(code, daily, days, at, pre_close=pre_close,
                                     limit_ratio=(limits or {}).get(code), ex_rights=ex_rights)
    return result


def _require_sim_backend():
    # Live orders are placed by the separate hermes-live-follow service (docs/qmt-live-shm.md);
    # the worker only runs the simulated account.
    if os.environ.get("HERMES_EXECUTION_BACKEND", "sim") != "sim":
        raise ValueError("HERMES_EXECUTION_BACKEND only supports sim")


class FrozenWorker:
    is_live = False

    def __init__(self, ledger, config):
        self.source = ledger
        if ledger.settings.env != "test" or ledger.origin != "FROZEN":
            raise ValueError("v2.2 worker configuration requires the frozen test service")
        account_ledger = PostgresLedger(replace(ledger.settings, namespace=config["namespace"]), "FROZEN")
        _require_sim_backend()
        self.store = FrozenAccount(account_ledger)
        self.calendar = Calendar(config["calendar"])
        self.strategy_revision = config.get("strategy_revision")
        self.store.initialize(config["capital"], config["calendar"], config.get("ratchet_parameters"),
                              costs=parse_costs_config(config.get("costs")), strategy_revision=self.strategy_revision)
        self.sessions = {}
        for day, session in config["sessions"].items():
            session = dict(session)
            if "index_bars" in session:
                prior = [d.isoformat() for d in self.calendar.days if d.isoformat() < day]
                if not prior:
                    raise ValueError("previous trading day required for dual-index regime")
                classified = classify(session.pop("index_bars"), prior[-1], "DUAL")
                session.update(
                    regime=classified["market_regime"],
                    regime_evidence=classified,
                    regime_as_of=prior[-1] + "T15:00:00+08:00",
                )
            self.sessions[day] = session
        self.threshold = config["failure_threshold"]
        self.actions = action_schedule(
            config.get("corporate_actions", []),
            {r["etf"] for r in config.get("corporate_actions", [])},
            self.calendar,
        )

        self.actions.sort(key=lambda item: item[:3])
        self.next_action = 0

    def due_actions(self, now):
        # Only committed maintenance transactions advance this cursor.
        # On restart, durable event receipts discard already-applied steps.
        for index in range(self.next_action, len(self.actions)):
            at, _, key, (step, row) = self.actions[index]
            if at > now:
                break
            yield dict(id=f"action:{key}:{step}", kind="action", at=at.isoformat(),
                       data_at=at.isoformat(), action=row, step=step)

    def maintenance(self, now):
        day = now.date().isoformat()
        due = list(self.due_actions(now))
        if now.date() in self.calendar.days:
            if now.time() >= time(9, 0):
                due.append(
                    dict(
                        id="regime:" + day,
                        kind="premarket",
                        at=day + "T09:00:00+08:00",
                        data_at=self.sessions[day]["regime_as_of"],
                        regime=self.sessions[day]["regime"],
                    )
                )
            if now.time() >= time(14, 55):
                due.append(
                    dict(
                        id="cutoff:" + day,
                        kind="cutoff",
                        at=day + "T14:55:00+08:00",
                        data_at=day + "T14:55:00+08:00",
                    )
                )
        for event in sorted(due, key=lambda e: moment(e["at"])):
            self.store.process(event)
            if event["kind"] == "action":
                self.next_action += 1
        if time(14, 45) <= now.time() < time(15, 1) and self.store.read().get("review_day") != day:
            with self.source._connect() as conn:
                row = conn.execute(
                    "SELECT state FROM round_tasks WHERE ns=%s AND trade_date=%s AND slot='14:30'",
                    (self.source.ns, day),
                ).fetchone()
            if row and row[0] == "FAILED":
                self.store.process(
                    dict(
                        id="failed1430:" + day,
                        kind="round_status",
                        at=now.isoformat(),
                        data_at=now.isoformat(),
                        slot="14:30",
                        status="FAILED",
                    )
                )

    def published(self, conn, report, context):
        day = moment(report["at"]).date().isoformat()
        session = self.sessions[day]
        # The account's effective revision, not the configured target of a pending switch.
        revision = (self.store.read_locked(conn) or {}).get("strategy_revision")
        event = published_event(report, context, session["regime"], session["atr_by_code"],
                                strategy_revision=revision, daily_by_code=session.get("daily_by_code"))
        for action in self.due_actions(moment(report["at"])):
            self.store.process_locked(conn, action)
        self.store.process_locked(conn, event)


ALERT_TITLES = {
    "MARKET_FEED_UNAVAILABLE": "⚠️ v2.2 实时行情连续异常，已暂停新开仓",
    "ROUND_1430_FAILED_RISK": "⚠️ 14:30 研判失败，请核查持仓风险",
}


_LIVE_QUOTE_CACHE_LOCK = Lock()
_LIVE_QUOTE_CACHE = {"rows": None, "issues": None, "fetched_at": None}


def record_live_etf_quotes(rows, issues, fetched_at):
    """Cache the latest 5s monitor CN_ETF quote batch with its fetch timestamp."""
    if not rows:
        return
    with _LIVE_QUOTE_CACHE_LOCK:
        _LIVE_QUOTE_CACHE["rows"] = [dict(row) for row in rows]
        _LIVE_QUOTE_CACHE["issues"] = dict(issues) if isinstance(issues, dict) else {}
        _LIVE_QUOTE_CACHE["fetched_at"] = fetched_at


# Isolate full CN_ETF snapshot streaming from latency-sensitive 5-level depth requests.
TICKFLOW_SESSION = ProviderSession()
TICKFLOW_DEPTH_SESSION = ProviderSession()


def _bounded_timeout(env_name, default, low, high):
    raw = os.environ.get(env_name)
    if raw is None or not str(raw).strip():
        return float(default)
    try:
        value = float(str(raw).strip())
    except (TypeError, ValueError):
        return float(default)
    if not math.isfinite(value):
        return float(default)
    return max(float(low), min(float(high), value))


def cached_live_etf_quotes(now, max_age_seconds=10):
    """Return cached (rows, issues) if fetched within [0, max_age_seconds] of now."""
    with _LIVE_QUOTE_CACHE_LOCK:
        rows = _LIVE_QUOTE_CACHE["rows"]
        issues = _LIVE_QUOTE_CACHE["issues"]
        fetched_at = _LIVE_QUOTE_CACHE["fetched_at"]
    if not rows or fetched_at is None:
        return None
    age = (now - fetched_at).total_seconds()
    if age < 0 or age > max_age_seconds:
        return None
    return [dict(row) for row in rows], dict(issues or {})


def clear_live_etf_quote_cache():
    with _LIVE_QUOTE_CACHE_LOCK:
        _LIVE_QUOTE_CACHE["rows"] = None
        _LIVE_QUOTE_CACHE["issues"] = None
        _LIVE_QUOTE_CACHE["fetched_at"] = None


def fetch_live_etf_quotes(config_path, now, *, publish=None):
    """Fetch full CN_ETF universe snapshot from TickFlow Pro (/v1/quotes)."""
    request = Request(
        TICKFLOW_URL,
        data=encode({"universes": ["CN_ETF"]}).encode(),
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "stock-v4-tickflow-client/1.0",
            "x-api-key": tickflow_config(config_path),
        },
    )
    from .feed_reuse import observe
    timeout = _bounded_timeout("HERMES_LIVE_QUOTE_TIMEOUT_SECONDS", 15.0, 5.0, 30.0)
    body = observe(config_path, "ETF", lambda: fetch(request, timeout=timeout, session=TICKFLOW_SESSION))
    rows, issues = normalize_tickflow(body, None, now)
    result = {}
    for row in rows:
        observed = moment(row["observed_at"])
        status = str(row.get("trading_status") or "").upper()
        result[row["code"]] = dict(
            row,
            tradeable=session(observed) and status not in CLOSED_STATUS | {"HALTED", "DELISTED"},
        )
    if publish is not None:
        publish(result, issues)
    record_live_etf_quotes(rows, issues, now)
    return result


def fetch_live_etf_depth(config_path, codes, now):
    """Fetch bounded on-demand five-level depth from TickFlow Pro (/v1/depth/batch)."""
    codes = sorted({c for c in codes if isinstance(c, str) and CODE.fullmatch(c)})
    if not codes:
        return {}
    if len(codes) > 100:
        raise ValueError("depth scope exceeds 100 ETF codes")
    url = TICKFLOW_URL.removesuffix("/quotes") + "/depth/batch?" + urlencode({"symbols": ",".join(codes)}, safe=",")
    request = Request(
        url,
        headers={
            "Accept": "application/json",
            "User-Agent": "stock-v4-tickflow-client/1.0",
            "x-api-key": tickflow_config(config_path),
        },
    )
    from .feed_reuse import observe
    timeout = _bounded_timeout("HERMES_LIVE_DEPTH_TIMEOUT_SECONDS", 10.0, 2.0, 20.0)
    raw = observe(config_path, "DEPTH", lambda: fetch(request, timeout=timeout, session=TICKFLOW_DEPTH_SESSION))
    books, _ = normalize_tickflow_depth(raw, codes, now)
    return {row["code"]: row for row in books}


def collect_live_etfs(ledger, config, now):
    return fetch_live_etf_quotes(
        config, now, publish=lambda rows, issues: publish_live_etfs(ledger, rows, now, issues=issues)
    )


class LiveV22Worker:
    """Production/development LIVE v2.2 worker wired to real TickFlow 5s quotes and depth."""

    is_live = True

    def __init__(self, ledger, calendar_path, *, capital=None, costs=None, failure_threshold=None, qq_enabled=False,
                 strategy_revision=None):
        self.source = ledger
        self.calendar_path = calendar_path
        self.qq_enabled = bool(qq_enabled)
        self.capital = capital or os.environ.get("AUTO_CYCLE_REFERENCE_CAPITAL") or "50000.00"
        self.costs = costs if costs is not None else parse_costs_config(os.environ.get("MODEL_COSTS_CONFIG"))
        self.strategy_revision = strategy_revision
        if getattr(ledger,"module_managed",False) is True and getattr(ledger,"modules",None):
            self.strategy_revision=ledger.modules.revision
        elif strategy_revision is None and os.environ.get("MODEL_STRATEGY_REVISION_CONFIG"):
            self.strategy_revision = json.loads(os.environ["MODEL_STRATEGY_REVISION_CONFIG"])
        raw_threshold = failure_threshold or int(os.environ.get("HERMES_V22_FAILURE_THRESHOLD") or "6")
        if not 1 <= raw_threshold <= 100:
            raise ValueError("HERMES_V22_FAILURE_THRESHOLD must be within 1-100")
        self.threshold = raw_threshold
        days = runtime_calendar(ledger, calendar_path, datetime.now(CHINA))
        self.calendar = Calendar(days)
        _require_sim_backend()
        self.store = LiveAccount(ledger, qq_enabled=self.qq_enabled)
        self.store.initialize(self.capital, days, costs=self.costs, strategy_revision=self.strategy_revision)
        self._maintenance_day = None
        self._done = set()

    def _regime(self, conn, at, cal):
        info = self.source._stored_regime(conn, at, cal.days, self.source._rules())
        regime = info.get("market_regime") or "RANGE_ROTATION"
        prior = [d.isoformat() for d in cal.days if d < at.date()]
        data_at = (prior[-1] + "T15:00:00+08:00") if prior else at.isoformat()
        return regime, data_at

    def _enqueue_alerts(self, state):
        from ..module_policies import qq_on
        if not state or not qq_on(self.source,self.qq_enabled):
            return
        alerts = state.get("alerts") or []
        if not alerts:
            return
        with self.source._connect() as conn, conn.transaction():
            since=None
            if getattr(self.source,"modules",None):
                since=conn.execute("SELECT qq_changed FROM module_bootstrap WHERE ns=%s",(self.source.ns,)).fetchone()[0]
            for item in alerts:
                if since and moment(item["at"])<since:
                    continue
                day, reason, code = item["key"]
                event_key = f"v22-alert:{day}:{reason}:{code or 'ACCOUNT'}"
                title = ALERT_TITLES.get(reason, f"⚠️ v2.2 风控提醒：{reason}")
                detail = f"标的：{code}｜" if code else ""
                text = f"{title}\n{detail}时间：{item['at']}（北京时间）"
                payload = dict(kind="v22_alert", reason=reason, etf=code, text=text, at=item["at"])
                conn.execute(
                    """INSERT INTO outbox(ns,report_id,event_key,target,payload)
                       VALUES(%s,%s,%s,'octop',%s) ON CONFLICT DO NOTHING""",
                    (self.source.ns, event_key, event_key, encode(payload)),
                )

    def maintenance(self, now):
        days = runtime_calendar(self.source, self.calendar_path, now)
        if [d.isoformat() for d in self.calendar.days] != list(days):
            self.store.refresh_calendar(days)
            self.calendar = Calendar(days)
        day = now.date().isoformat()
        if self._maintenance_day != day:
            ids = ["regime:" + day, "cutoff:" + day, "failed1430:" + day]
            with self.source._connect() as conn:
                rows = conn.execute("SELECT event_id FROM v22_receipts WHERE ns=%s AND event_id=ANY(%s)",
                                    (self.source.ns, ids)).fetchall()
            self._done = {row[0] for row in rows}
            self._maintenance_day = day
        due = []
        if now.date() in self.calendar.days:
            if now.time() >= time(9, 0) and "regime:" + day not in self._done:
                with self.source._connect() as conn:
                    regime, data_at = self._regime(conn, now, self.calendar)
                due.append(
                    dict(
                        id="regime:" + day,
                        kind="premarket",
                        at=day + "T09:00:00+08:00",
                        data_at=min(data_at, day + "T09:00:00+08:00"),
                        regime=regime,
                    )
                )
            if now.time() >= time(14, 55) and "cutoff:" + day not in self._done:
                due.append(
                    dict(
                        id="cutoff:" + day,
                        kind="cutoff",
                        at=day + "T14:55:00+08:00",
                        data_at=day + "T14:55:00+08:00",
                    )
                )
        state = None
        for event in sorted(due, key=lambda e: moment(e["at"])):
            if event["kind"] == "premarket":
                if getattr(self.source,"modules",None):
                    self.source.modules.applier.ensure(now)
                    if self.source.modules.applier.day!=day:
                        return
                self._switch_revision(day)
            state = self._premarket(event) if event["kind"] == "premarket" else self.store.process(event)
            self._done.add(event["id"])
        if time(14, 45) <= now.time() < time(15, 1) and "failed1430:" + day not in self._done:
            current = state if state is not None else self.store.read()
            if current and current.get("review_day") != day:
                with self.source._connect() as conn:
                    row = conn.execute(
                        "SELECT state FROM round_tasks WHERE ns=%s AND trade_date=%s AND slot='14:30'",
                        (self.source.ns, day),
                    ).fetchone()
                if row and row[0] == "FAILED":
                    state = self.store.process(
                        dict(
                            id="failed1430:" + day,
                            kind="round_status",
                            at=now.isoformat(),
                            data_at=now.isoformat(),
                            slot="14:30",
                            status="FAILED",
                        )
                    )
                    self._done.add("failed1430:" + day)

    def _switch_revision(self, day):
        """Apply a pending configured revision just before this day's premarket (section 4.1)."""
        target = getattr(self.store, "pending_revision", None)
        if not target:
            return
        current = self.store.read() or {}
        if current.get("strategy_revision") == target:
            self.store.pending_revision = None
            return
        from ..strategy_policy import pending_buy
        if pending_buy(current):
            LOG.warning("strategy revision %s waits: pending buys remain", target["id"])
            return
        stamp = day + "T09:00:00+08:00"
        self.store.process(dict(id=f"revision:{day}:{target['id']}", kind="strategy_revision",
                                at=stamp, data_at=stamp, revision=target))
        self.strategy_revision = target

    def _premarket(self, event):
        """Apply the day's regime and, when one is due, the scheduled exit thresholds in one transaction."""
        from ..exit_thresholds import due as due_thresholds, mark_applied

        with self.source._connect() as conn, conn.transaction():
            from .. import strategy_policy as policies
            ns = self.source.ns
            state, _ = policies.lock(conn, ns)
            if conn.execute("SELECT 1 FROM v22_receipts WHERE ns=%s AND event_id=%s",
                            (ns, event["id"])).fetchone():
                previous = conn.execute("SELECT event FROM strategy_journal WHERE ns=%s AND event_id=%s",
                                        (ns,event["id"])).fetchone()
                if previous and any(policies._json(previous[0]).get(k)!=v for k,v in event.items()):
                    raise ValueError("conflicting premarket retry")
                return state
            change = due_thresholds(conn, ns, event["at"][:10])
            policy = policies.due(conn,ns,event["at"][:10],state)
            if policy:
                event = dict(event, strategy_policy=policy)
            if change:
                event = dict(event, exit_parameters=change)
            state = self.store.process_locked(conn, event)
            if policy:
                policies.mark_applied(conn, ns, policy["version"],event["at"])
            if change and state.get("parameters_version") == change["version"]:
                mark_applied(conn, self.source.ns, change["version"], datetime.now(CHINA))
            return state

    def deliver_alerts(self):
        from ..module_policies import qq_on
        if qq_on(self.source,self.qq_enabled):
            self._enqueue_alerts(self.store.read())

    def published(self, conn, report, context, *, deferred_notices=None):
        at = moment(report["at"])
        days = runtime_calendar(self.source, self.calendar_path, at)
        cal = Calendar(days)
        regime, _ = self._regime(conn, at, cal)
        octop = report.get("input_meta", {}).get("octop", {})
        codes = sorted({code for group in octop.get("etf_choices", {}).values() for code in group})
        db = BoundConnection(conn)
        rule = self.source._rules()
        atr_by_code = {}
        for code in codes:
            inputs = self.source._exit_inputs(db, code, at, cal, rule)
            atr_by_code[code] = {k: v for k, v in inputs.items() if k == "atr20" or k.startswith("atr_")}
        # Use the revision in force on the account; a configured target waits for its premarket switch.
        account = self.store.read_locked(conn) or {}
        revision = account.get("strategy_revision")
        contract = bool(account.get("policy_version"))
        daily_by_code = None
        if contract or is_v221(revision):
            products = context["mapping"]["products"]
            limits = {code: ((products.get(code) or {}).get("rule") or {}).get("price_limit_ratio") for code in codes}
            daily_by_code = stored_daily_closes(conn, codes, cal.days, at, cutoff=context.get("cutoff"), limits=limits)
        event = published_event(report, context, regime, atr_by_code, strategy_revision=revision,
                                daily_by_code=daily_by_code, policy_contract=contract)
        return self.store.process_locked(conn, event, deferred_notices=deferred_notices)


@contextmanager
def monitor_worker(ledger, cache, args, paused):
    path = os.environ.get("HERMES_V22_TEST_CONFIG")
    if path:
        worker = FrozenWorker(ledger, json.loads(Path(path).read_text(encoding="utf-8")))
        ledger.v22_worker = worker
        clock = (lambda: moment(args.received_at)) if args.received_at else (lambda: datetime.now(CHINA))
        snapshot = {}

        def market():
            if args.snapshot_key:
                raw = cache.get(args.snapshot_key)
                if raw is None:
                    raise ValueError("missing shared market snapshot")
                body = document(raw)
            else:
                body = read_file(args.snapshot_file)
            data = SharedMarket.read(body)
            if not data or data.body["trade_date"] != clock().date().isoformat():
                raise ValueError("missing current frozen snapshot")
            rows = data.body["quotes"]
            normalized, _ = data.quote_events(rows, clock())
            snapshot.clear()
            snapshot.update({q["etf"]: {**rows[q["etf"]], **q} for q in normalized})
            return dict(snapshot)

        def depth(codes):
            return {
                code: snapshot[code]
                for code in codes
                if code in snapshot and snapshot[code].get("book_observed_at")
            }

        monitor = QuoteMonitor(
            worker.store,
            [d.isoformat() for d in worker.calendar.days],
            market,
            depth,
            clock,
            failure_threshold=worker.threshold,
            maintenance=worker.maintenance,
            paused=paused,
        )
        try:
            with monitor:
                yield
        finally:
            del ledger.v22_worker
        return

    if uses_live_etf_feed(ledger) and getattr(args, "tickflow_config", None):
        from .pending_quotes import provider_enabled

        with ExitStack() as ownership:
            owner = None

            def ensure_owner():
                nonlocal owner
                if owner is not None:
                    try:
                        owner.execute("SELECT 1")
                        return
                    except (psycopg.OperationalError, psycopg.InterfaceError):
                        ownership.close()
                        owner = None
                with ExitStack() as attempt:
                    conn = attempt.enter_context(ledger._connect())
                    acquired, = conn.execute("SELECT pg_try_advisory_lock(hashtextextended(%s,0))",
                                             (ledger.ns + ":tickflow-etf-owner",)).fetchone()
                    if not acquired:
                        raise RuntimeError("a worker already owns the TickFlow ETF feed")
                    ownership.enter_context(attempt.pop_all())
                    owner = conn

            ensure_owner()
            worker = LiveV22Worker(ledger, args.calendar, qq_enabled=bool(getattr(args, "qq", False)))
            ledger.v22_worker = worker
            clock = lambda: datetime.now(CHINA)

            def market():
                ensure_owner()
                return collect_live_etfs(ledger, args.tickflow_config, clock())

            monitor = QuoteMonitor(
                worker.store,
                [d.isoformat() for d in worker.calendar.days],
                market,
                lambda codes: fetch_live_etf_depth(args.tickflow_config, codes, clock()),
                clock,
                failure_threshold=worker.threshold,
                maintenance=worker.maintenance,
                paused=paused,
                fetch_enabled=provider_enabled,
                alerts=worker.deliver_alerts if worker.qq_enabled or getattr(ledger,"modules",None) else None,
                independent_feed=True,
                fast_depth_enabled=os.environ.get("HERMES_FAST_DEPTH_ENABLED", "off").strip().lower() in ("1", "true", "on", "yes"),
                fast_depth_seconds=_bounded_timeout("HERMES_FAST_DEPTH_SECONDS", 2.0, 1.0, 5.0),
            )
            worker.quote_monitor = monitor
            try:
                with monitor:
                    yield
            finally:
                del ledger.v22_worker
        return

    yield
