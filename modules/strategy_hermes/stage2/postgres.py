"""PostgreSQL automatic cycle ledger and publishing transaction."""
from contextlib import contextmanager
from dataclasses import dataclass
from itertools import groupby
import json
from pathlib import Path
from uuid import uuid4

import psycopg
from psycopg.types.json import set_json_loads

from ..ledger import Ledger, encode, event_pair, fingerprint
from ..simulator import CODE, Calendar, Rules, integer, moment
from .execution_calendar import execution_calendar
from .execution_units import apply_candidate_blocks, eligible_report, execution_units
from .entry_admission import candidate_codes, filter_report, read_states, refresh_waiting

MIGRATIONS = Path(__file__).with_name("migrations")


@dataclass(frozen=True)
class RoundClaim:
    day: str
    slot: str
    token: str


class LeaseLost(RuntimeError):
    pass



def has_report_summary_columns(conn, *columns):
    if not hasattr(conn, "pgconn"):
        return False
    row = conn.execute("SELECT to_regclass('report_summaries')").fetchone()
    if not row or not row[0]:
        return False
    if not columns:
        return True
    found = conn.execute(
        """SELECT attname FROM pg_attribute
           WHERE attrelid = %s::regclass AND attnum > 0 AND NOT attisdropped AND attname = ANY(%s)""",
        (row[0], list(columns)),
    ).fetchall()
    return len(found) == len(set(columns))


class BoundConnection:
    """Reuse the Stage 1 SQL calls with Psycopg placeholders."""
    def __init__(self, connection):
        self.connection = connection

    def execute(self, query, args=()):
        if query == "BEGIN":
            return self.connection.execute("BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY")
        return self.connection.execute(query.replace("?", "%s"), args)


class PostgresLedger(Ledger):
    def __init__(self, settings, origin):
        if origin not in ("FROZEN", "LIVE"):
            raise ValueError("unknown Stage 2 input kind")
        if settings.env == "test" and origin != "FROZEN":
            raise ValueError("the test database accepts only frozen inputs")
        self.settings = settings
        self.ns = settings.namespace
        self.origin = origin

    @contextmanager
    def _connect(self):
        with psycopg.connect(self.settings.dsn, connect_timeout=5, autocommit=True) as connection:
            set_json_loads(lambda raw: raw.decode("utf-8"), context=connection)
            connection.execute("SET search_path TO stock_v4_stage2, pg_catalog")
            connection.execute("SET statement_timeout TO '20s'")
            connection.execute("SET lock_timeout TO '5s'")
            yield connection

    @contextmanager
    def connection(self):
        with self._connect() as connection:
            yield BoundConnection(connection)

    def migrate(self):
        with self._connect() as connection, connection.transaction():
            connection.execute("SELECT pg_advisory_xact_lock(548273196)")
            connection.execute("CREATE SCHEMA IF NOT EXISTS stock_v4_stage2")
            connection.execute("""CREATE TABLE IF NOT EXISTS schema_revisions
                (revision text PRIMARY KEY, digest text NOT NULL,
                 applied_at timestamptz NOT NULL DEFAULT clock_timestamp())""")
            for migration in sorted(MIGRATIONS.glob("[0-9][0-9][0-9][0-9].sql")):
                ddl = migration.read_text(encoding="utf-8")
                digest = fingerprint(ddl)
                previous = connection.execute("SELECT digest FROM schema_revisions WHERE revision=%s",
                                              (migration.stem,)).fetchone()
                if previous:
                    if previous[0] != digest:
                        raise ValueError("applied migration was modified")
                    continue
                connection.execute(ddl)
                connection.execute("INSERT INTO schema_revisions(revision,digest) VALUES (%s,%s)",
                                   (migration.stem,digest))

    @staticmethod
    def _save(db, ns, cid, cycle, opened):
        Ledger._save(db, ns, cid, cycle, opened)
        for order in cycle["orders"]:
            db.execute(
                """INSERT INTO simulation_orders VALUES (?,?,?,?,?,?,?,?,?)
                ON CONFLICT (ns,cycle_id,order_id) DO UPDATE SET status=excluded.status,
                target_quantity=excluded.target_quantity, remaining_quantity=excluded.remaining_quantity,
                evidence=excluded.evidence""",
                (ns,cid,order["id"],order["action"],order["requested_at"],order["status"],
                 order["target"],order["remaining"],encode(order)),
            )
        for fill in cycle["book"]["fills"]:
            db.execute(
                """INSERT INTO simulation_fills VALUES (?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT (ns,cycle_id,quote_id) DO NOTHING""",
                (ns,cid,fill["quote_id"],fill["order_id"],fill["filled_at"],fill["quantity"],
                 fill["price"],fill["amount"],fill["fee"],encode(fill)),
            )

    def refresh_entry_admission(self):
        """Update waiting-buy reasons without fetching quotes or changing nodes."""
        if self.origin != "LIVE":
            return 0
        with self._connect() as connection, connection.transaction():
            return refresh_waiting(self, connection)

    def _apply(self, db, ns, events, calendar, units, rules):
        if self.origin != "LIVE":
            return super()._apply(db, ns, events, calendar, units, rules)
        reports = [(kind, event) for kind, event in events if kind == "report"]
        quotes = [(kind, event) for kind, event in events if kind == "quote"]
        if reports:
            states = getattr(db, 'entry_states', None)
            if states is None:
                states = read_states(db.connection, ns, [code for _, event in reports for code in candidate_codes(event)])
            for _, event in reports:
                filtered, _ = filter_report(event, states, units)
                event['candidates'] = filtered['candidates']
            super()._apply(db, ns, reports, calendar, units, rules)
        # A report and a quote can share one input transaction. Newly created
        # WAIT_BUY cycles are checked before the quote can reach fill().
        refresh_waiting(self, db.connection)
        if quotes:
            super()._apply(db, ns, quotes, calendar, units, rules)

    def _rules(self):
        return self.settings.rules()

    @staticmethod
    def _stored_regime(conn, at, days, rules):
        from .market_regime import classify, stored_series
        previous = [day for day in days if day < at.date()]
        if not previous or not rules.regime_mode:
            return {}
        return classify(stored_series(conn, at), previous[-1].isoformat(), rules.regime_mode,
                        bull=rules.regime_bull_volume_ratio, bear=rules.regime_bear_volume_ratio)

    def _exit_inputs(self, db, code, at, calendar, rules):
        """Read only stored 107 bars and ETF statistics as known at the fill; no provider call."""
        if self.origin != "LIVE":
            return {}
        from .etf_statistics import DAILY, PROVIDER, atr_evidence
        from .inputs import document
        result = self._stored_regime(db.connection, at, calendar.days, rules)
        rows = db.connection.execute("""SELECT body,collected_at,batch_id FROM supplier_market_batches
            WHERE provider=%s AND endpoint=%s AND scope->>'ts_code'=%s AND collected_at<=%s
            ORDER BY collected_at DESC,batch_id DESC LIMIT 3""", (PROVIDER, DAILY, code, at)).fetchall()
        daily = [row | dict(available_at=available.isoformat(), batch=batch)
                 for body, available, batch in rows for row in document(body)["rows"]]
        return result | atr_evidence(code, daily, calendar.days, at)

    def _entry_observation(self, db, ns, cycle):
        """Slot, UP streak and board breadth of the entry round, read from saved reports; no order reads them."""
        if self.origin != "LIVE":
            return None
        from .entry_observation import read
        return read(db.connection, ns, cycle)

    def _store(self, db, raw_events, days, instruments, rule):
        calendar = Calendar(days)
        units = {code: integer(unit) for code, unit in instruments.items() if CODE.fullmatch(code)}
        if len(units) != len(instruments):
            raise ValueError("invalid ETF code in instrument registry")
        config = encode(dict(calendar=days, instruments=units))
        frozen_rule = encode(rule.snapshot())
        db.execute("SELECT pg_advisory_xact_lock(hashtextextended(?,0))", (self.ns,))
        db.execute("INSERT INTO runs VALUES (?,?,NULL,?) ON CONFLICT DO NOTHING", (self.ns, config, self.origin))
        saved, watermark, origin = db.execute("SELECT config,watermark,origin FROM runs WHERE ns=?", (self.ns,)).fetchone()
        if origin != self.origin:
            raise ValueError("run namespace belongs to a different input kind")
        if saved != config:
            before = json.loads(saved)
            if any(units.get(code) != unit for code,unit in before["instruments"].items()):
                raise ValueError("previous instrument units must be present and unchanged")
            if not set(before["calendar"]).issubset(days):
                raise ValueError("published calendar days must remain available")
            if watermark and any(d <= moment(watermark).date().isoformat() and d not in before["calendar"] for d in days):
                raise ValueError("calendar update inserts an already processed trading day")
            db.execute("UPDATE runs SET config=? WHERE ns=?", (config,self.ns))
        db.execute("INSERT INTO rule_versions VALUES (?,?,?) ON CONFLICT DO NOTHING", (self.ns,rule.version,frozen_rule))
        saved_rule,=db.execute("SELECT snapshot FROM rule_versions WHERE ns=? AND version=?", (self.ns,rule.version)).fetchone()
        if frozen_rule != saved_rule:
            raise ValueError("changed rules require a new version")

        last_report,=db.execute("SELECT max(at) FROM events WHERE ns=? AND kind='report'", (self.ns,)).fetchone()
        committed_reports = []
        new_quote_ids = []
        pairs = sorted((event_pair(event) for event in raw_events), key=lambda pair:(pair[0], pair[1], pair[2]["id"]))
        for at, group in groupby(pairs, key=lambda pair:pair[0]):
            fresh = []
            for _, kind, event, digest in group:
                if kind == "quote":
                    # Receiver timestamps may differ when the same source observation is retried.
                    digest = fingerprint({k:v for k,v in event.items() if k not in ("at","received_at")})
                old = db.execute("SELECT fingerprint FROM events WHERE ns=? AND kind=? AND id=?", (self.ns,kind,event["id"])).fetchone()
                if old:
                    if old[0] != digest:
                        raise ValueError("event ID collides with different evidence")
                    continue
                if kind == "report" and last_report and at <= last_report:
                    raise ValueError("report publication must advance the run clock")
                if kind == "report":
                    last_report = at
                if kind == "quote":
                    new_quote_ids.append(event["id"])
                    observed = moment(event["observed_at"])
                    if (event["tradeable"] and calendar.legal(observed)
                            and calendar.next(observed.date()) is None):
                        # Keep the quote for audit without opening lots of unknown T+1 eligibility.
                        event["tradeable"] = False
                        event["execution_block"] = "NEXT_TRADING_DAY_UNKNOWN"
                db.execute("INSERT INTO events VALUES (?,?,?,?,?,?)",
                           (self.ns,kind,event["id"],at,digest,encode(event)))
                fresh.append((kind,event))
            if fresh:
                self._apply(db,self.ns,fresh,calendar,units,rule)
                for kind,event in fresh:
                    if kind == "report":
                        db.execute("UPDATE events SET payload=? WHERE ns=? AND kind='report' AND id=?",
                                   (encode(event),self.ns,event["id"]))
                        committed_reports.append(event)
                watermark = max(at, watermark) if watermark else at
        db.execute("UPDATE runs SET watermark=? WHERE ns=?", (watermark,self.ns))
        return committed_reports, new_quote_ids

    def apply_quotes(self, quotes, days, instruments, rule=None):
        if any(event.get("kind") != "quote" for event in quotes):
            raise ValueError("quote intake requires quote events")
        if self.origin=="LIVE" and any(
            moment(event["observed_at"]).date()!=moment(event["received_at"]).date()
            for event in quotes
        ):
            raise ValueError("historical quotes require a frozen replay")
        with self._connect() as connection, connection.transaction():
            execution_days = execution_calendar(connection, self.ns, self.origin, days)
            units = execution_units(connection, self.ns, self.origin, instruments)
            if self.origin == "LIVE":
                refresh_waiting(self, connection)
            _, new_ids=self._store(BoundConnection(connection),quotes,execution_days,units,rule or self._rules())
            if new_ids:
                report=connection.execute(
                    """SELECT id FROM events WHERE ns=%s AND kind='report'
                       ORDER BY at DESC,id DESC LIMIT 1""",(self.ns,),
                ).fetchone()
                if report:
                    payload={"input_kind":self.origin,"report_id":report[0],"quote_events":len(new_ids)}
                    connection.execute(
                        """INSERT INTO outbox(ns,report_id,event_key,target,payload)
                           VALUES (%s,%s,%s,'redis',%s) ON CONFLICT DO NOTHING""",
                        (self.ns,report[0],"quotes:"+fingerprint(sorted(new_ids)),encode(payload)),
                    )

    def claim_round(self, day, slot, planned, *, lease_seconds=120, max_attempts=2):
        with self._connect() as conn, conn.transaction():
            return self._claim_round(conn, day, slot, planned,
                                     lease_seconds=lease_seconds, max_attempts=max_attempts)

    def _claim_round(self, conn, day, slot, planned, *, lease_seconds=120, max_attempts=2):
        """Claim within the caller's transaction without resetting call budgets."""
        token = str(uuid4())
        row = conn.execute(
            """INSERT INTO round_tasks (ns,trade_date,slot,planned_at,state,lease_token,lease_until,attempts)
                   VALUES (%s,%s,%s,%s,'RUNNING',%s,clock_timestamp() + %s * interval '1 second',1)
                   ON CONFLICT (ns,trade_date,slot) DO UPDATE
                     SET state='RUNNING',lease_token=excluded.lease_token,lease_until=excluded.lease_until,
                         attempts=round_tasks.attempts+1,error_code=NULL
                   WHERE round_tasks.attempts < %s AND
                     ((round_tasks.state='FAILED' AND round_tasks.error_code IS DISTINCT FROM 'OctopRejected')
                       OR (round_tasks.state='RUNNING' AND round_tasks.lease_until<=clock_timestamp()))
                   RETURNING attempts""",
            (self.ns,day,slot,planned,token,lease_seconds,max_attempts),
        ).fetchone()
        return RoundClaim(day,slot,token) if row else None

    def take_call(self, claim, service, limit):
        with self._connect() as conn, conn.transaction():
            changed=conn.execute(
                """UPDATE round_tasks SET calls=jsonb_set(calls,ARRAY[%s],
                     to_jsonb(COALESCE((calls->>%s)::integer,0)+1))
                   WHERE ns=%s AND trade_date=%s AND slot=%s AND state='RUNNING' AND lease_token=%s
                     AND lease_until>clock_timestamp() AND COALESCE((calls->>%s)::integer,0)<%s
                   RETURNING attempts""",
                (service,service,self.ns,claim.day,claim.slot,claim.token,service,limit),
            ).fetchone()
        return changed is not None

    def fail_round(self, claim, error_code):
        with self._connect() as conn:
            conn.execute(
                """UPDATE round_tasks SET state='FAILED',error_code=%s,lease_token=NULL,lease_until=NULL
                   WHERE ns=%s AND trade_date=%s AND slot=%s AND state='RUNNING' AND lease_token=%s""",
                (error_code,self.ns,claim.day,claim.slot,claim.token),
            )

    def _qq_holdings(self, conn, at, days):
        from ..signal_cycle import ACTIVE, view
        rows = conn.execute("""
            WITH mapping AS (
                SELECT body FROM maintained_mappings WHERE ns=%s AND available_at<=%s
                ORDER BY available_at DESC,version DESC LIMIT 1
            )
            SELECT c.body, l.quote, (SELECT body->'products'->c.etf->>'name' FROM mapping)
            FROM cycles c LEFT JOIN latest l ON (c.ns,c.etf)=(l.ns,l.etf)
            WHERE c.ns=%s AND c.status=ANY(%s) ORDER BY c.opened_at,c.id
            """, (self.ns, at, self.ns, list(ACTIVE))).fetchall()
        result = []
        for body, saved_quote, name in rows:
            quote = json.loads(saved_quote) if saved_quote else None
            if quote and (moment(quote["observed_at"]) > at or moment(quote["received_at"]) > at):
                quote = None
            cycle = view(json.loads(body), quote, at)
            fills = cycle["book"]["fills"]
            entry = moment(fills[0]["filled_at"]).date() if fills else None
            elapsed = sum(entry < day <= at.date() for day in days) if entry in days else None
            result.append(dict(cycle, display_name=name, elapsed_trade_days=elapsed))
        return result

    def publish(self, claim, report, days, instruments, input_meta, *, targets=("redis",), rule=None,
                etf_projection=None, v22_context=None, timer=None):
        from contextlib import nullcontext
        from time import monotonic
        ctx = timer.span if timer is not None else (lambda _name, **_kw: nullcontext())
        if report.get("kind") != "report" or set(targets) - {"redis","octop"}:
            raise ValueError("invalid report or destination")
        with ctx("ledger_transaction"), self._connect() as conn, conn.transaction():
            t_sub = monotonic() if timer is not None else 0.0
            task=conn.execute(
                """SELECT planned_at FROM round_tasks WHERE ns=%s AND trade_date=%s AND slot=%s
                   AND state='RUNNING' AND lease_token=%s AND lease_until>clock_timestamp() FOR UPDATE""",
                (self.ns,claim.day,claim.slot,claim.token),
            ).fetchone()
            if timer is not None:
                timer.add_sub("ledger_transaction", "lease_check_seconds", monotonic() - t_sub)
            if not task:
                raise LeaseLost("round no longer owns its publishing lease")
            _,_,decoded,_=event_pair(report)
            if moment(decoded["at"]).date().isoformat()!=claim.day or moment(decoded["at"])<task[0]:
                raise ValueError("report publication does not belong to this round")
            db=BoundConnection(conn)
            execution_days = execution_calendar(conn, self.ns, self.origin, days)
            units = execution_units(conn, self.ns, self.origin, instruments)
            if self.origin == "LIVE":
                t_sub = monotonic() if timer is not None else 0.0
                states = read_states(conn, self.ns, candidate_codes(report))
                report, blocked = filter_report(report, states, units)
                report, unit_blocks = eligible_report(report, instruments, units)
                blocked += unit_blocks
                input_meta = apply_candidate_blocks(input_meta, blocked)
                input_meta = {**input_meta, 'entry_admission': states}
                if timer is not None:
                    timer.add_sub("ledger_transaction", "entry_admission_seconds", monotonic() - t_sub)
                # Reuse this transaction's locked admission result for the report
                # projection so a second read failure cannot silently contradict
                # the persisted QQ/workbench candidate explanation.
                db.entry_states = states
            if input_meta.get('manual_recovery'):
                from .native_recovery import validate_publication
                validate_publication(self, conn, claim, input_meta['manual_recovery'])
            if etf_projection is not None:
                if etf_projection["policy"].get("policy_mode") != "V3_ENFORCE":
                    raise ValueError("invalid frozen ETF mode")
                db.etf_anchor = {decoded["id"]: etf_projection["pairs"]}
            live_v22 = v22_context is not None and getattr(getattr(self, "v22_worker", None), "is_live", False)
            if live_v22:
                db.skip_legacy_cycles = True
            rule = rule or self._rules()
            t_sub = monotonic() if timer is not None else 0.0
            committed,_=self._store(db,[report],execution_days,units,rule)
            if timer is not None:
                timer.add_sub("ledger_transaction", "store_events_seconds", monotonic() - t_sub)
            if len(committed)!=1:
                raise ValueError("report ID already belongs to a committed round")
            published=committed[0]
            t_sub = monotonic() if timer is not None else 0.0
            from .compact_research import finalize_buy_priority
            input_meta=finalize_buy_priority(input_meta, published["sectors"], published["candidates"])
            published["input_meta"]=input_meta
            if timer is not None:
                timer.add_sub("ledger_transaction", "finalize_priority_seconds", monotonic() - t_sub)
            # Retire directions the round's frozen retention dropped, in the report's own transaction.
            t_sub = monotonic() if timer is not None else 0.0
            self._retire_directions(db,self.ns,[published])
            if timer is not None:
                timer.add_sub("ledger_transaction", "retire_directions_seconds", monotonic() - t_sub)
            published["planned_at"]=task[0].isoformat()
            published["round_slot"]=claim.slot
            execution_notices = []
            with ctx("account_apply", parent="ledger_transaction"):
                v22_state = self.v22_worker.published(
                    conn, published, v22_context, deferred_notices=execution_notices
                ) if live_v22 else None
            if live_v22 and v22_state is None:
                raise RuntimeError("live v2.2 publication did not return its account state")
            from .report_enrichment import (
                async_enrichment_enabled,
                build_frozen_snapshot,
                enqueue_enrichment,
            )
            async_enrich = async_enrichment_enabled() and ("octop" in targets or etf_projection is not None)
            if async_enrich:
                published["input_meta"] = {**input_meta, "detail_status": "PENDING"}
            elif etf_projection is not None:
                t_sub = monotonic() if timer is not None else 0.0
                from .etf_support_facts import finalize_support_facts
                published["input_meta"] = {**input_meta, "representation": finalize_support_facts(
                    conn, self.ns, etf_projection, published, input_meta["etf_recommendations"], v22_state)}
                if timer is not None:
                    timer.add_sub("ledger_transaction", "support_facts_seconds", monotonic() - t_sub)
            t_sub = monotonic() if timer is not None else 0.0
            db.execute("UPDATE events SET payload=? WHERE ns=? AND kind='report' AND id=?",
                       (encode(published),self.ns,published["id"]))
            payload={"input_kind":self.origin,"report_id":published["id"],"published_at":published["at"],
                     "trade_date":claim.day,"round_slot":claim.slot}
            if async_enrich:
                at, trade_days = moment(published["at"]), Calendar(execution_days).days
                regime = self._stored_regime(conn, at, trade_days, rule) if self.origin == "LIVE" else {}
                prev_at = None
                etf_names = None
                legacy_orders = None
                legacy_holdings = None
                if "octop" in targets:
                    if live_v22 and v22_state is not None:
                        from ..v22_views import read_etf_names
                        prev_row = conn.execute(
                            "SELECT max(at) FROM events WHERE ns=%s AND kind='report' AND id<>%s",
                            (self.ns, published["id"]),
                        ).fetchone()
                        prev_at = prev_row[0] if prev_row and prev_row[0] else None
                        etf_names = read_etf_names(conn, self.ns, at)
                    else:
                        legacy_orders = conn.execute(
                            """SELECT c.etf,o.action,o.remaining_quantity,o.status,o.evidence->>'eligible_at',
                                      (o.evidence->>'report_id'=%s) AS is_new,o.evidence->>'last_block',
                                      o.evidence->>'trigger_reason',o.evidence->>'trigger_price',o.target_quantity
                               FROM simulation_orders o JOIN cycles c ON (c.ns,c.id)=(o.ns,o.cycle_id)
                               WHERE o.ns=%s AND (o.status='PENDING' OR o.evidence->>'report_id'=%s
                                   OR (o.evidence->'evidence'->>'quote_id' IS NOT NULL AND o.status<>'SUPERSEDED'
                                       AND o.requested_at > COALESCE(
                                       (SELECT max(at)::timestamptz FROM events
                                        WHERE ns=%s AND kind='report' AND id<>%s), '-infinity')))
                               ORDER BY is_new DESC NULLS LAST,o.requested_at DESC,c.etf,o.action""",
                            (published["id"],self.ns,published["id"],self.ns,published["id"])).fetchall()
                        legacy_holdings = self._qq_holdings(conn, at, trade_days)
                if "redis" in targets:
                    conn.execute(
                        """INSERT INTO outbox(ns,report_id,event_key,target,payload)
                           VALUES (%s,%s,%s,'redis',%s)""",
                        (self.ns,published["id"],"report:"+published["id"],encode(payload)),
                    )
                snapshot = build_frozen_snapshot(
                    origin=self.origin, slot=claim.slot, trade_date=claim.day,
                    published_at=published["at"], execution_days=execution_days,
                    targets=targets, prev_at=prev_at, regime=regime,
                    live_v22=live_v22, v22_state=v22_state,
                    legacy_orders=legacy_orders, legacy_holdings=legacy_holdings,
                    etf_names=etf_names, etf_projection=etf_projection,
                )
                enqueue_enrichment(conn, self.ns, published["id"], snapshot)
            else:
                for target in targets:
                    target_payload = payload
                    if target == "octop":
                        from ..qq_templates import MESSAGE_FORMAT
                        from .notifications import visual_brief_sections
                        at, trade_days = moment(published["at"]), Calendar(execution_days).days
                        regime = self._stored_regime(conn, at, trade_days, rule) if self.origin == "LIVE" else {}
                        buy_plan = None
                        if live_v22 and v22_state is not None:
                            from ..v22_views import qq_buy_plan, qq_orders_and_holdings, read_etf_names
                            prev_row = conn.execute(
                                "SELECT max(at) FROM events WHERE ns=%s AND kind='report' AND id<>%s",
                                (self.ns, published["id"]),
                            ).fetchone()
                            prev_at = moment(prev_row[0]) if prev_row and prev_row[0] else None
                            names = read_etf_names(conn, self.ns, at)
                            orders, holdings = qq_orders_and_holdings(
                                v22_state, published["id"], prev_at, at, trade_days, names=names
                            )
                            buy_plan = qq_buy_plan(v22_state, published["id"])
                        else:
                            orders = conn.execute(
                                # Exits raised by a quote since the previous report are listed even when already filled;
                                # one that a later exit replaced is not a node any more.
                                """SELECT c.etf,o.action,o.remaining_quantity,o.status,o.evidence->>'eligible_at',
                                          (o.evidence->>'report_id'=%s) AS is_new,o.evidence->>'last_block',
                                          o.evidence->>'trigger_reason',o.evidence->>'trigger_price',o.target_quantity
                                   FROM simulation_orders o JOIN cycles c ON (c.ns,c.id)=(o.ns,o.cycle_id)
                                   WHERE o.ns=%s AND (o.status='PENDING' OR o.evidence->>'report_id'=%s
                                       OR (o.evidence->'evidence'->>'quote_id' IS NOT NULL AND o.status<>'SUPERSEDED'
                                           AND o.requested_at > COALESCE(
                                           (SELECT max(at)::timestamptz FROM events
                                            WHERE ns=%s AND kind='report' AND id<>%s), '-infinity')))
                                   ORDER BY is_new DESC NULLS LAST,o.requested_at DESC,c.etf,o.action""",
                                (published["id"],self.ns,published["id"],self.ns,published["id"])).fetchall()
                            holdings = self._qq_holdings(conn, at, trade_days)
                        target_payload = {**payload, "format":MESSAGE_FORMAT, "template_kind":"research",
                                          "sections":visual_brief_sections(claim.slot, published, orders, cycles=holdings, buy_plan=buy_plan,
                                              regime=regime.get("market_regime") if not regime.get("flags") else None)}
                    conn.execute(
                        """INSERT INTO outbox(ns,report_id,event_key,target,payload)
                           VALUES (%s,%s,%s,%s,%s)""",
                        (self.ns,published["id"],"report:"+published["id"],target,encode(target_payload)),
                    )
            if execution_notices:
                from .v22_execution_notices import enqueue_execution_notices
                enqueue_execution_notices(conn, self.ns, execution_notices)
            if timer is not None:
                timer.add_sub("ledger_transaction", "outbox_seconds", monotonic() - t_sub)
                timer.delivery = {"targets": list(targets), "event_key": "report:" + published["id"],
                                  "execution_notices": len(execution_notices)}
            changed=conn.execute(
                """UPDATE round_tasks SET state='PUBLISHED',report_id=%s,lease_token=NULL,lease_until=NULL
                   WHERE ns=%s AND trade_date=%s AND slot=%s AND state='RUNNING' AND lease_token=%s
                   AND lease_until>clock_timestamp() RETURNING report_id""",
                (published["id"],self.ns,claim.day,claim.slot,claim.token),
            ).fetchone()
            if not changed:
                raise LeaseLost("round publishing lease expired")
            if v22_context is not None and not live_v22:
                with ctx("account_apply", parent="ledger_transaction"):
                    self.v22_worker.published(conn,published,v22_context)
        return published

    def inspect(self, ns=None):
        ns = self.ns if ns is None else ns
        if ns != self.ns:
            raise ValueError("requested namespace outside configured run")
        view=super().inspect(ns)
        with self._connect() as conn:
            origin,=conn.execute("SELECT origin FROM runs WHERE ns=%s",(ns,)).fetchone()
        view["input_kind"]=origin
        return view

    def report(self, rid):
        return super().report(self.ns,rid)
