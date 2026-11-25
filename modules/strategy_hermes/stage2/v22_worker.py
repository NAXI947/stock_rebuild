"""Optional frozen-account execution in the existing test worker."""

from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, time
import json
import os
from pathlib import Path

from ..manual_actions import action_schedule
from ..simulator import Calendar, CHINA, moment
from .inputs import SharedMarket, document, read_file
from .postgres import PostgresLedger
from .market_regime import classify
from .v22_inputs import published_event
from .v22_monitor import QuoteMonitor
from .v22_replay import FrozenAccount


class FrozenWorker:
    def __init__(self, ledger, config):
        self.source = ledger
        if ledger.settings.env != "test" or ledger.origin != "FROZEN":
            raise ValueError("v2.2 worker configuration requires the frozen test service")
        self.store = FrozenAccount(
            PostgresLedger(replace(ledger.settings, namespace=config["namespace"]), "FROZEN")
        )
        self.calendar = Calendar(config["calendar"])
        self.store.initialize(config["capital"], config["calendar"], config.get("ratchet_parameters"))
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
        event = published_event(report, context, session["regime"], session["atr_by_code"])
        for action in self.due_actions(moment(report["at"])):
            self.store.process_locked(conn, action)
        self.store.process_locked(conn, event)


@contextmanager
def monitor_worker(ledger, cache, args, paused):
    path = os.environ.get("HERMES_V22_TEST_CONFIG")
    if not path:
        yield
        return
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
