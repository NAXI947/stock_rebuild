"""Run the v2.2 simulation on a test namespace with frozen, timestamped events."""

import argparse
from dataclasses import replace
from datetime import time
import json
from pathlib import Path

from .. import account_v22 as engine, risk_v22 as risk
from ..ledger import encode, fingerprint
from ..manual_actions import action_schedule
from ..simulator import Calendar, moment
from .postgres import PostgresLedger
from .settings import Settings


def apply(state, event, calendar):
    at = moment(event["at"])
    data_at = moment(event["data_at"])
    if data_at > at or not event["id"]:
        raise ValueError("invalid event time or identity")
    last = moment(state["last_event_at"]) if state.get("last_event_at") else None
    if last and at < last:
        if event["kind"] in ("snapshot", "quote"):
            engine.record(state, event, "SKIP_LATE_MARKET_EVENT", event.get("etf"))
            return
        if event["kind"] == "action":
            raise ValueError(
                f"missing historical corporate action {event['id']} effective {at.isoformat()}; "
                f"restore and replay the account from before this step (ledger at {last.isoformat()})"
            )
        if (
            event["kind"] not in ("report", "feed", "round_status", "cutoff", "premarket")
            or at.date() != last.date()
        ):
            raise ValueError("out-of-order event")
    if event["kind"] == "report":
        if state.get("last_report_at") and at < moment(state["last_report_at"]):
            engine.record(state, event, "SKIP_STALE_REPORT")
            return
        state["last_report_at"] = event["at"]
    kind = event["kind"]
    if kind != "action" and at.date() not in calendar.days:
        raise ValueError("event outside the trading calendar")
    if kind == "report":
        if event.get("published") is not True or event["slot"] not in (
            "09:35",
            "10:35",
            "13:05",
            "14:05",
            "14:30",
        ):
            raise ValueError("entry requires a published five-round report")
        engine.report(state, event)
    elif kind == "snapshot":
        from .v22_monitor import snapshot_event

        snapshot_event(state, event, calendar)
    elif kind == "quote":
        engine.quote(state, event, calendar)
    elif kind == "premarket":
        risk.premarket(state, event)
    elif kind == "migrate":
        risk.migrate(state, event)
    elif kind == "cutoff":
        if at.time() < time(14, 55):
            raise ValueError("entry cutoff occurs at 14:55")
        for o in state["orders"]:
            if o["action"] == "BUY" and o["state"] == "PENDING":
                engine.cancel(state, event, o, "SKIP_ENTRY_CUTOFF")
        for row in state["queue"]:
            engine.record(state, event, "SKIP_ENTRY_CUTOFF", row["etf"])
        state["queue"].clear()
    elif kind == "feed":
        if (
            type(event["threshold"]) is not int
            or event["threshold"] < 1
            or type(event["success"]) is not bool
        ):
            raise ValueError("invalid feed status")
        risk.health(state, event)
    elif kind == "round_status":
        risk.failed_round(state, event)
    elif kind == "action":
        row = event["action"]
        expected = action_schedule([row], {row["etf"]}, calendar)
        if not any(when == at and step == event["step"] for when, _, _, (step, _) in expected):
            raise ValueError("action clock does not match the published schedule")
        if any(a["id"] == row["id"] and a["step"] == event["step"] for a in state["actions"]):
            raise ValueError("action step was already applied")
        risk.action(state, event)
    else:
        raise ValueError("unknown event kind")
    state["last_event_at"] = max(last, at).isoformat() if last else event["at"]


class FrozenAccount:
    """The locked account row serializes all positions, reservations and event receipts."""

    def __init__(self, ledger):
        if (
            ledger.settings.env != "test"
            or ledger.origin != "FROZEN"
            or not ledger.ns.startswith("stock-v4:test:v22:")
        ):
            raise ValueError("dedicated frozen v2.2 test namespace required")
        self.ledger = ledger

    def initialize(self, capital, calendar, parameters=None):
        initial = engine.account(capital, parameters)
        Calendar(calendar)
        config = encode(dict(capital=initial["capital"], calendar=calendar, parameters=initial["parameters"]))
        with self.ledger._connect() as conn, conn.transaction():
            conn.execute("SELECT pg_advisory_xact_lock(224102)")
            conn.execute("""CREATE TABLE IF NOT EXISTS v22_test_accounts
                (ns text PRIMARY KEY, config jsonb NOT NULL, body jsonb NOT NULL)""")
            conn.execute("""CREATE TABLE IF NOT EXISTS v22_test_receipts
                (ns text NOT NULL REFERENCES v22_test_accounts, event_id text NOT NULL, digest text NOT NULL,
                 PRIMARY KEY(ns,event_id))""")
            conn.execute("""CREATE TABLE IF NOT EXISTS v22_test_quotes
                (ns text NOT NULL REFERENCES v22_test_accounts ON DELETE CASCADE,
                 etf text NOT NULL, event_id text NOT NULL, observed_at timestamptz NOT NULL,
                 quote jsonb NOT NULL, PRIMARY KEY(ns,event_id,etf))""")
            conn.execute(
                "INSERT INTO v22_test_accounts VALUES (%s,%s,%s) ON CONFLICT DO NOTHING",
                (self.ledger.ns, config, encode(initial)),
            )
            (saved,) = conn.execute(
                "SELECT config FROM v22_test_accounts WHERE ns=%s", (self.ledger.ns,)
            ).fetchone()
            if json.loads(saved) != json.loads(config):
                raise ValueError("account configuration changed")

    def read(self):
        with self.ledger._connect() as conn:
            row = conn.execute("SELECT body FROM v22_test_accounts WHERE ns=%s", (self.ledger.ns,)).fetchone()
            return json.loads(row[0])

    def process(self, event):
        with self.ledger._connect() as conn, conn.transaction():
            self.process_locked(conn, event)

    def process_locked(self, conn, event):
        ns = self.ledger.ns
        digest = fingerprint(event)
        raw, config = conn.execute(
            "SELECT body,config FROM v22_test_accounts WHERE ns=%s FOR UPDATE", (ns,)
        ).fetchone()
        saved = conn.execute(
            "SELECT digest FROM v22_test_receipts WHERE ns=%s AND event_id=%s", (ns, event["id"])
        ).fetchone()
        if saved:
            if saved[0] != digest:
                raise ValueError("conflicting event identity")
            return
        state = json.loads(raw)
        before = state["quotes"].copy()
        apply(state, event, Calendar(json.loads(config)["calendar"]))
        for code, row in state["quotes"].items():
            if before.get(code) != row:
                conn.execute(
                    "INSERT INTO v22_test_quotes VALUES (%s,%s,%s,%s,%s)",
                    (ns, code, event["id"], row["observed_at"], encode(row)),
                )
        conn.execute("UPDATE v22_test_accounts SET body=%s WHERE ns=%s", (encode(state), ns))
        conn.execute("INSERT INTO v22_test_receipts VALUES (%s,%s,%s)", (ns, event["id"], digest))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--env-file", required=True, type=Path)
    parser.add_argument("--namespace", required=True)
    parser.add_argument("bundle", type=Path)
    args = parser.parse_args()
    settings = replace(Settings.read(args.env_file), namespace=args.namespace)
    ledger = PostgresLedger(settings, "FROZEN")
    store = FrozenAccount(ledger)
    bundle = json.loads(args.bundle.read_text(encoding="utf-8-sig"))
    if bundle["input_kind"] != "FROZEN":
        raise ValueError("frozen data required")
    ledger.migrate()
    store.initialize(bundle["capital"], bundle["calendar"], bundle.get("ratchet_parameters"))
    for event in bundle["events"]:
        if event["kind"] == "publication":
            from .v22_inputs import published_event

            event = published_event(event["report"], event["context"], event["regime"], event["atr_by_code"])
        store.process(event)
    print(encode(store.read()))


if __name__ == "__main__":
    main()
