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
from .settings import parse_costs_config


def apply(state, event, calendar, dispatch=None):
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
            event["kind"] not in ("report", "feed", "round_status", "cutoff", "premarket", "sys_risk",
                                  "strategy_revision", "entry_expiry")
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
    if kind == "entry_expiry":
        engine.expire_entry_waits(state, event)
        state["last_event_at"] = max(last, at).isoformat() if last else event["at"]
        return
    if kind in ("report", "snapshot", "quote", "sys_risk", "cutoff"):
        engine.expire_entry_waits(state, event)
    if kind == "report":
        if event.get("published") is not True or event["slot"] not in (
            "09:35",
            "10:35",
            "13:05",
            "14:05",
            "14:30",
        ):
            raise ValueError("entry requires a published five-round report")
        engine.report(state, event, calendar)
    elif kind == "snapshot":
        from .v22_monitor import snapshot_event

        snapshot_event(state, event, calendar, dispatch)
    elif kind == "quote":
        engine.quote(state, event, calendar, dispatch)
    elif kind == "premarket":
        risk.premarket(state, event)
    elif kind == "sys_risk":
        engine.sys_risk(state, event)
    elif kind == "strategy_revision":
        engine.switch_revision(state, event)
    elif kind == "migrate":
        risk.migrate(state, event)
    elif kind == "cutoff":
        if at.time() < time(14, 55):
            raise ValueError("entry cutoff occurs at 14:55")
        engine.cutoff(state, event)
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


def _pending_switch(saved, target):
    """Stored config is an older revision; the requested one is a validated forward upgrade."""
    from .. import ratchet_v22 as exits

    current, wanted = saved.get("strategy_revision"), target.get("strategy_revision")
    if not current or not wanted or current == wanted:
        return False
    try:
        if not exits.revision_upgrade_allowed(current, wanted):
            return False
    except ValueError:
        return False
    strip = lambda d: {k: v for k, v in d.items() if k not in ("strategy_revision", "calendar")}
    return strip(saved) == strip(target)


class _BaseAccount:
    """The locked account row serializes all positions, reservations and event receipts."""

    accounts_table = "v22_test_accounts"
    receipts_table = "v22_test_receipts"
    quotes_table = "v22_test_quotes"
    lock_id = 224102
    allow_calendar_refresh = False
    allow_revision_switch = False
    pending_revision = None

    def __init__(self, ledger, *, qq_enabled=False):
        self.ledger = ledger
        self.qq_enabled = qq_enabled

    def initialize(self, capital, calendar, parameters=None, costs=None, *, strategy_revision=None, opening=None):
        extra = {"strategy_revision": strategy_revision} if strategy_revision is not None else {}
        initial = engine.account(capital, parameters, costs=costs, **extra)
        Calendar(calendar)
        config_dict = dict(capital=initial["capital"], calendar=list(calendar), parameters=initial["parameters"])
        if "execution_rules" in initial:
            config_dict["execution_rules"] = initial["execution_rules"]
        if "strategy_revision" in initial:
            config_dict["strategy_revision"] = initial["strategy_revision"]
        if opening is not None:
            if not isinstance(self, FrozenAccount) or opening["config"] != config_dict:
                raise ValueError("opening account must match the frozen replay configuration")
            state = opening["body"]
            if (state["version"] != initial["version"] or state["capital"] != initial["capital"]
                    or any(state.get(k) != initial.get(k) for k in ("parameters", "execution_rules", "strategy_revision"))):
                raise ValueError("inconsistent opening account")
            config_dict["opening_sha256"] = fingerprint(opening)
            initial = state
        config = encode(config_dict)
        with self.ledger._connect() as conn, conn.transaction():
            conn.execute("SELECT pg_advisory_xact_lock(%s)", (self.lock_id,))
            conn.execute(f"""CREATE TABLE IF NOT EXISTS {self.accounts_table}
                (ns text PRIMARY KEY, config jsonb NOT NULL, body jsonb NOT NULL)""")
            conn.execute(f"""CREATE TABLE IF NOT EXISTS {self.receipts_table}
                (ns text NOT NULL REFERENCES {self.accounts_table}, event_id text NOT NULL, digest text NOT NULL,
                 PRIMARY KEY(ns,event_id))""")
            conn.execute(f"""CREATE TABLE IF NOT EXISTS {self.quotes_table}
                (ns text NOT NULL REFERENCES {self.accounts_table} ON DELETE CASCADE,
                 etf text NOT NULL, event_id text NOT NULL, observed_at timestamptz NOT NULL,
                 quote jsonb NOT NULL, PRIMARY KEY(ns,event_id,etf))""")
            conn.execute(
                f"INSERT INTO {self.accounts_table} VALUES (%s,%s,%s) ON CONFLICT DO NOTHING",
                (self.ledger.ns, config, encode(initial)),
            )
            saved, stored_costs, stored_revision = conn.execute(
                f"SELECT config,body->'execution_rules',body->'strategy_revision' FROM {self.accounts_table} WHERE ns=%s",
                (self.ledger.ns,)
            ).fetchone()
            saved_dict = json.loads(saved)
            if (saved_dict.get("execution_rules") != (json.loads(stored_costs) if stored_costs else None)
                    or saved_dict.get("strategy_revision") != (json.loads(stored_revision) if stored_revision else None)):
                raise ValueError("account rule snapshots disagree with configuration")
            target_dict = json.loads(config)
            self.pending_revision = None
            if saved_dict != target_dict and self.allow_revision_switch and _pending_switch(saved_dict, target_dict):
                # Start on the stored revision; the worker switches before the next premarket.
                self.pending_revision = target_dict["strategy_revision"]
                target_dict = dict(target_dict, strategy_revision=saved_dict["strategy_revision"])
                config = encode(target_dict)
            if saved_dict != target_dict:
                if self.allow_calendar_refresh and (
                    {k: v for k, v in saved_dict.items() if k != "calendar"}
                    == {k: v for k, v in target_dict.items() if k != "calendar"}
                ):
                    conn.execute(
                        f"UPDATE {self.accounts_table} SET config=%s WHERE ns=%s",
                        (config, self.ledger.ns),
                    )
                else:
                    raise ValueError("account configuration changed")

    def _annotate_admission(self, conn, state, event):
        return event

    def read_locked(self, conn):
        row = conn.execute(
            f"SELECT body FROM {self.accounts_table} WHERE ns=%s", (self.ledger.ns,)
        ).fetchone()
        return json.loads(row[0]) if row else None

    def read(self):
        with self.ledger._connect() as conn:
            return self.read_locked(conn)

    def process(self, event):
        with self.ledger._connect() as conn, conn.transaction():
            return self.process_locked(conn, event)

    def _acquire_locks(self, conn):
        pass

    def _refresh_views(self, conn, state, event):
        pass

    def _apply_event(self, conn, state, event, calendar):
        apply(state, event, calendar)

    def process_locked(self, conn, event, *, deferred_notices=None):
        ns = self.ledger.ns
        digest = fingerprint(event)
        self._acquire_locks(conn)
        raw, config = conn.execute(
            f"SELECT body,config FROM {self.accounts_table} WHERE ns=%s FOR UPDATE", (ns,)
        ).fetchone()
        saved = conn.execute(
            f"SELECT digest FROM {self.receipts_table} WHERE ns=%s AND event_id=%s", (ns, event["id"])
        ).fetchone()
        if saved:
            if saved[0] != digest:
                raise ValueError("conflicting event identity")
            return json.loads(raw)
        state = json.loads(raw)
        before = state["quotes"].copy()
        effective = self._annotate_admission(conn, state, event)
        changes = []
        from ..module_policies import qq_on
        if qq_on(self.ledger,self.qq_enabled,conn):
            effective = dict(effective, _execution_changes=changes)
        self._apply_event(conn, state, effective, Calendar(json.loads(config)["calendar"]))
        for code, row in state["quotes"].items():
            if before.get(code) != row:
                conn.execute(
                    f"INSERT INTO {self.quotes_table} VALUES (%s,%s,%s,%s,%s)",
                    (ns, code, event["id"], row["observed_at"], encode(dict(row, received_at=event["at"]))),
                )
        self._refresh_views(conn, state, event)
        if event["kind"] == "strategy_revision":
            # Body and configuration switch together, in this transaction (section 4.1).
            saved_config = json.loads(config)
            saved_config["strategy_revision"] = state["strategy_revision"]
            conn.execute(f"UPDATE {self.accounts_table} SET config=%s WHERE ns=%s", (encode(saved_config), ns))
            if self.pending_revision == state["strategy_revision"]:
                self.pending_revision = None
        conn.execute(f"UPDATE {self.accounts_table} SET body=%s WHERE ns=%s", (encode(state), ns))
        conn.execute(f"INSERT INTO {self.receipts_table} VALUES (%s,%s,%s)", (ns, event["id"], digest))
        if changes:
            from .v22_execution_notices import enqueue_execution_notices, pending_execution_notices

            notices = pending_execution_notices(conn, ns, event, changes)
            if deferred_notices is None:
                enqueue_execution_notices(conn, ns, notices)
            else:
                deferred_notices.extend(notices)
        return state


class FrozenAccount(_BaseAccount):
    """Isolated frozen v2.2 test account."""

    def __init__(self, ledger):
        if (
            ledger.settings.env != "test"
            or ledger.origin != "FROZEN"
            or not ledger.ns.startswith("stock-v4:test:v22:")
        ):
            raise ValueError("dedicated frozen v2.2 test namespace required")
        super().__init__(ledger)


class LiveAccount(_BaseAccount):
    """Formal LIVE v2.2 account stored on its own production/development tables."""

    accounts_table = "v22_accounts"
    receipts_table = "v22_receipts"
    quotes_table = "v22_quotes"
    lock_id = 224103
    allow_calendar_refresh = True
    allow_revision_switch = True

    def __init__(self, ledger, *, qq_enabled=False):
        if ledger.origin != "LIVE" or ledger.settings.evaluation_rule != "hermes_signal_cycle_v2_2":
            raise ValueError("live v2.2 account requires LIVE origin and hermes_signal_cycle_v2_2")
        super().__init__(ledger, qq_enabled=qq_enabled)

    def _acquire_locks(self, conn):
        # Match PostgresLedger.publish lock order (namespace lock before account row) to prevent deadlocks.
        conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))", (self.ledger.ns,))

    def _apply_event(self, conn, state, event, calendar):
        from .. import policy_events
        policy_events.process(conn,self.ledger.ns,state,event,calendar,apply)

    def _refresh_views(self, conn, state, event):
        # The account row lock orders even same-clock and late receipts.
        state["view_revision"] = state.get("view_revision", 0) + 1
        if event["kind"] == "report":
            if state["last_report_at"] == event["at"]:
                state["view_report"] = dict(report_id=event["id"], publication_at=event["at"],
                                            source_observed_at=event["data_at"])
            return  # The report outbox item also publishes its account view.
        # A pending delivery will read the latest committed account. Lock it to
        # ensure it cannot be claimed before this state commits.
        pending = conn.execute(
            """SELECT id FROM outbox WHERE ns=%s AND target='redis' AND state='PENDING'
               AND attempts=0 AND starts_with(event_key,'v22-account:')
               ORDER BY id LIMIT 1 FOR UPDATE""", (self.ledger.ns,)
        ).fetchone()
        if not pending:
            conn.execute("""INSERT INTO outbox(ns,report_id,event_key,target,payload)
                            VALUES (%s,%s,%s,'redis',%s)""",
                         (self.ledger.ns, event["id"], "v22-account:" + event["id"], encode({"dataset": "v22-account"})))

    def _annotate_admission(self, conn, state, event):
        if event.get("kind") not in ("quote", "snapshot"):
            return event
        pending_orders = {
            o["etf"]: o
            for o in state.get("orders", [])
            if o["action"] in ("BUY", "ADD") and o["state"] == "PENDING"
        }
        if not pending_orders:
            return event
        from .entry_admission import read_states
        states = read_states(conn, self.ledger.ns, sorted(pending_orders))

        def maybe_pause(code, q):
            adm = states.get(code)
            if not adm:
                return q
            if adm.get("status") != "READY":
                return dict(q, entry_paused=True, entry_pause_reason=adm.get("reason") or "PRODUCT_REVIEW_REQUIRED")
            eligible_after = adm.get("eligible_after")
            if (
                pending_orders[code].get("was_paused")
                and eligible_after
                and q.get("observed_at")
                and moment(q["observed_at"]) < moment(eligible_after)
            ):
                return dict(q, entry_paused=True, entry_pause_reason="PRE_APPROVAL_QUOTE")
            return q

        if event["kind"] == "quote":
            code = event.get("etf")
            if code in states and isinstance(event.get("quote"), dict):
                return dict(event, quote=maybe_pause(code, event["quote"]))
            return event
        quotes = event.get("quotes")
        if not isinstance(quotes, dict):
            return event
        updated = {code: (maybe_pause(code, q) if code in states else q) for code, q in quotes.items()}
        return dict(event, quotes=updated)

    def refresh_calendar(self, calendar):
        Calendar(calendar)
        target = list(calendar)
        with self.ledger._connect() as conn, conn.transaction():
            row = conn.execute(
                f"SELECT config FROM {self.accounts_table} WHERE ns=%s FOR UPDATE", (self.ledger.ns,)
            ).fetchone()
            if not row:
                return
            cfg = json.loads(row[0])
            if cfg.get("calendar") != target:
                cfg["calendar"] = target
                conn.execute(
                    f"UPDATE {self.accounts_table} SET config=%s WHERE ns=%s",
                    (encode(cfg), self.ledger.ns),
                )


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
    opening = bundle.get("opening_account")
    if opening is not None and fingerprint(opening) != bundle.get("opening_sha256"):
        raise ValueError("opening account digest mismatch")
    revision = bundle.get("strategy_revision")
    store.initialize(bundle["capital"], bundle["calendar"], bundle.get("ratchet_parameters"),
                     costs=parse_costs_config(bundle.get("costs")), strategy_revision=revision, opening=opening)
    for event in bundle["events"]:
        if event["kind"] == "publication":
            from .v22_inputs import published_event

            event = published_event(event["report"], event["context"], event["regime"], event["atr_by_code"],
                                    strategy_revision=revision)
        store.process(event)
    print(encode(store.read()))


if __name__ == "__main__":
    main()
