"""Live follower: Hermes v2.2 simulated decisions -> live broker parents and cancels (SFTP).

Architecture (docs/qmt-live-shm.md):
  * The executor strategy decides everything (admission, regime, budget, exits). This module
    only scales the simulated position to live capital and owns the live order lifecycle.
  * Only cycles opened after ``live_start_at`` are followed. Live holdings that this module did
    not buy are never sold.
  * k = live strategy capital / simulated capital, frozen at the first live buy of a cycle.
    live target = floor(simulated remaining * k / 100) * 100.
  * Cancels are always issued here (server side) and travel to Windows via control/.
  * New orders require a fresh Windows heartbeat whose link state allows them, a fresh
    snapshot, and a passed opening check against the previous close snapshot.

Rather miss an order than place a wrong one: any unknown state blocks new risk while
cancels and receipts keep flowing.
"""
import argparse
import hashlib
import json
import os
import sqlite3
import tempfile
import time
from datetime import date, datetime, timedelta, time as wall_time
from decimal import Decimal as D, ROUND_CEILING, ROUND_FLOOR
from pathlib import Path

from .chain_log import ChainLog
from .protocol import SYMBOL, clock, dump, load, require, scope as proto_scope, token, validate
from .shm_protocol import user_order_id

BUY_OPEN = (wall_time(9, 30), wall_time(11, 30), wall_time(13, 0), wall_time(14, 55))
SELL_OPEN = (wall_time(9, 30), wall_time(11, 30), wall_time(13, 0), wall_time(14, 56, 30))
SWEEP_AT = wall_time(14, 57)
MIN_VALIDITY_SECONDS = 5

DEFAULTS = dict(
    sim_capital_cny="50000.00",
    capital_ratio="1.0",            # D-E option A: the strategy itself caps exposure by regime
    single_cap_ratio="0.255",       # fuse: C * 25% * 1.02
    daily_buy_ratio="0.90",         # fuse: daily buy total <= C * 90%
    max_daily_buys=10,
    fee_rate="0.0003",
    validity_seconds=30,
    buy_cancel_seconds=10,
    sell_cancel_seconds=8,
    force_exit_attempts=6,
    force_exit_floor_ratio="0.98",
    force_exit_retry_step="0.005",
    force_exit_min_floor_ratio="0.90",
    normal_sell_floor_ratio="0.995",
    max_buy_ratio="1.005",
    cancel_ack_window_seconds=45,
    unfreeze_wait_seconds=15,
    heartbeat_ttl_seconds=15,
    snapshot_ttl_seconds=30,
    sys_risk_ttl_seconds=180,       # v2.2.1: older intraday-risk snapshots count as unknown (fail-closed)
    opening_asset_tolerance="0.05",
    trade_unit=100,
)

class RedisSnapshotStore:
    """Read-only view over the executor's Redis snapshots (target positions, board, revision).

    Without a URL every read returns nothing, so tests can inject their own store.
    """

    def __init__(self, url=None, prefix="stock-v4:prod:"):
        self.prefix = prefix
        self._r = None
        if url:
            import redis  # deferred so tests need no redis
            from redis.backoff import NoBackoff
            from redis.retry import Retry
            self._r = redis.from_url(url, decode_responses=True, socket_connect_timeout=0.5,
                                     socket_timeout=0.5, retry=Retry(NoBackoff(), 0))

    def get_json(self, name):
        if self._r is None:
            return None
        raw = self._r.get(self.prefix + name)
        return json.loads(raw) if raw else None

    def target_positions(self):
        return self.get_json("snap:hermes:cycle_positions") or {}

    def board(self):
        return self.get_json("snap:hermes:penetration_board") or {}

    def revision(self):
        raw = self.get_json("snap:hermes:account_revision")
        return int(raw) if raw is not None else None

    def intraday_risk(self):
        return self.get_json("snap:hermes:intraday_risk")


SCHEMA = """
create table if not exists meta(k text primary key, v text not null);
create table if not exists live_cycle(cycle_key text primary key, symbol text not null, opened_at text not null,
    sim_initial integer not null, k text not null, owned integer not null default 0,
    buy_done integer not null default 0, created_at text not null);
create table if not exists parent(id text primary key, cycle_key text not null, symbol text not null,
    side text not null, action text not null, urgency text not null, shares integer not null,
    amount text, trade_date text not null, attempt integer not null, sell_key text,
    emitted_at text not null, submitted_at text, terminated_at text, status text not null default 'EMITTED',
    is_final integer not null default 0, filled integer not null default 0, last_rev integer not null default 0,
    cancel_sent_at text, cancel_reason text, raw blob not null);
create table if not exists cancel_outbox(parent text primary key, id text unique, raw blob not null);
create table if not exists receipt(name text primary key, parent text not null, rev integer not null,
    status text not null, processed_at text not null);
create table if not exists event(id integer primary key autoincrement, at text not null, kind text not null,
    detail text not null);
create table if not exists skipped_cycle(cycle_key text primary key, symbol text not null, reason text not null,
    created_at text not null);
create table if not exists manual_lock(cycle_key text primary key, symbol text not null,
    trade_date text not null, reason text not null, parent_id text, locked_at text not null);
create table if not exists external_fill(deal_id text primary key, cycle_key text not null,
    symbol text not null, shares integer not null, price text, trade_date text not null,
    traded_at text not null, recorded_at text not null);
create table if not exists add_intent(cycle_key text primary key, symbol text not null,
    trade_date text not null, sim_add_shares integer not null, ref_price text not null,
    state text not null, reason text, first_seen_at text not null, updated_at text not null);
"""


def dec(v):
    return D(str(v))


def lots(shares, unit=100):
    return int(shares // unit) * unit if shares > 0 else 0


def in_session(now, side):
    """Return the session cutoff datetime when ``side`` may be sent now, else None."""
    if now.weekday() >= 5:
        return None   # weekends; exchange holidays are rejected by the broker
    a, b, c, d = BUY_OPEN if side == "BUY" else SELL_OPEN
    t = now.time()
    if a <= t < b:
        return datetime.combine(now.date(), b, tzinfo=now.tzinfo)
    if c <= t < d:
        return datetime.combine(now.date(), d, tzinfo=now.tzinfo)
    return None


def cycle_token(cycle_key):
    """v22:159253.SZ:2026-12-04 -> c-159253SZ20261204-<hash6> (protocol token)."""
    h = hashlib.sha256(cycle_key.encode()).hexdigest()[:6]
    cleaned = "".join(ch for ch in cycle_key.split(":", 1)[-1] if ch.isalnum())
    return token(("c-" + cleaned)[:60] + "-" + h)


def sim_view(position):
    """Invalid rows remain identifiable so a corrupt view cannot imply an exit."""
    try:
        return _parse_view(position)
    except (KeyError, ValueError, TypeError, ArithmeticError, AttributeError):
        return dict(key=position.get("id"), symbol=position.get("etf"), valid=False,
                    status="DIRTY_SIM_VIEW", opened_at=None, sys_risk_at_open=False)


def _parse_view(position):
    """Normalised simulated cycle: initial shares (BUY fills), remaining (lots), prices."""
    book = position.get("book") or {}
    fills = [f for f in book.get("fills", []) if isinstance(f, dict)]
    buy_fills = [f for f in fills if f.get("action") == "BUY"]
    initial = sum(int(f.get("quantity") or 0) for f in buy_fills)
    raw_tranches = [t for t in (position.get("tranches") or []) if isinstance(t, dict)]
    tranche1_rows = [t for t in raw_tranches if int(t.get("tranche") or 0) == 1]
    tranche2_rows = [t for t in raw_tranches if int(t.get("tranche") or 0) >= 2]
    if tranche1_rows:
        tranche1_shares = sum(int(t.get("quantity") or 0) for t in tranche1_rows)
    elif buy_fills:
        tranche1_shares = int(buy_fills[0].get("quantity") or 0)
    else:
        tranche1_shares = 0
    if tranche2_rows:
        tranche2_shares = sum(int(t.get("quantity") or 0) for t in tranche2_rows)
    elif len(buy_fills) >= 2:
        tranche2_shares = sum(int(f.get("quantity") or 0) for f in buy_fills[1:])
    else:
        tranche2_shares = 0
    tranche_count = int(position.get("tranche_count") or (len(buy_fills) if buy_fills else (1 if initial > 0 else 0)))
    has_multi_tranche = tranche_count >= 2 or len(buy_fills) >= 2 or tranche2_shares > 0
    lots_in = book.get("lots")
    require(isinstance(lots_in, list), "missing lots")
    require(all(type(row["remaining"]) is int and row["remaining"] >= 0 for row in lots_in), "bad lot")
    remaining = sum(row["remaining"] for row in lots_in)
    status = position["status"]
    require(status in ("OPEN", "WAIT_EXIT", "CLOSED", "WAIT_BUY", "CANCELLED"), "bad status")
    if status == "CLOSED":
        require(remaining == 0, "closed position has remaining lots")
    if status in ("OPEN", "WAIT_EXIT"):
        require(0 < remaining <= initial, "invalid active quantity")
    # A cycle has exactly one buy parent. Take the latest release date across
    # lots, never project simulated quantities into the actual ledger.
    dates = [date.fromisoformat(row["sellable_from"]) for row in lots_in if row.get("sellable_from")]
    release = max(dates).isoformat() if dates and len(dates) == len(lots_in) else None
    entry_auth = position.get("entry_auth") if isinstance(position.get("entry_auth"), dict) else {}
    buy_px = (position.get("raw_buy_price") or entry_auth.get("raw_buy_price")
              or next((f.get("raw_price") or f.get("price") for f in buy_fills), None))
    latest_buy_px = (
        position.get("latest_raw_buy_price")
        or entry_auth.get("latest_raw_buy_price")
        or (buy_fills[-1].get("raw_price") if buy_fills and buy_fills[-1].get("raw_price") else None)
        or position.get("latest_buy_price")
        or next((f.get("raw_price") or f.get("price") for f in reversed(buy_fills)), buy_px)
    )
    entry_cap_price = position.get("entry_cap_price") or entry_auth.get("cap_price")
    entry_valid_until = position.get("entry_valid_until") or entry_auth.get("valid_until")
    entry_anchor_price = position.get("entry_anchor_price") or entry_auth.get("anchor_price")
    opportunity_id = position.get("opportunity_id") or entry_auth.get("opportunity_id")
    current_ask1_cny = entry_auth.get("current_ask1_cny") or position.get("current_ask1_cny")
    sell_px = next((f.get("raw_price") or f.get("price") for f in reversed(fills) if f.get("action") != "BUY"), None)
    val = position.get("valuation") or {}
    return dict(valid=True, sellable_from=release, key=position.get("id"), symbol=position.get("etf"),
                status=status,
                opened_at=position.get("opened_at"), initial=initial, remaining=remaining,
                buy_price=buy_px, latest_buy_price=latest_buy_px,
                opportunity_id=opportunity_id,
                entry_anchor_price=entry_anchor_price,
                entry_cap_price=entry_cap_price,
                entry_valid_until=entry_valid_until,
                current_ask1_cny=current_ask1_cny,
                tranches=position.get("tranches"),
                tranche_count=tranche_count,
                tranche1_shares=tranche1_shares,
                tranche2_shares=tranche2_shares,
                has_multi_tranche=has_multi_tranche,
                sell_price=sell_px, last_price=val.get("price_cny"),
                sys_risk_at_open=position.get("sys_risk_at_open") is True)


class LiveLedger:
    def __init__(self, path):
        self.db = sqlite3.connect(str(path))
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)
        pcols = {r[1] for r in self.db.execute("pragma table_info(parent)")}
        if "terminated_at" not in pcols:
            self.db.execute("alter table parent add column terminated_at text")
        cols = {r[1] for r in self.db.execute("pragma table_info(live_cycle)")}
        if "sellable_from" not in cols:
            self.db.execute("alter table live_cycle add column sellable_from text")
        if "add_done" not in cols:
            self.db.execute("alter table live_cycle add column add_done integer not null default 0")
        self.db.commit()

    def close(self):
        self.db.close()

    def meta(self, key, default=None):
        row = self.db.execute("select v from meta where k=?", (key,)).fetchone()
        return json.loads(row[0]) if row else default

    def set_meta(self, key, value):
        self.db.execute("insert or replace into meta values(?,?)", (key, json.dumps(value, ensure_ascii=False)))

    chain = None

    def log(self, now, kind, **detail):
        self.db.execute("insert into event(at,kind,detail) values(?,?,?)",
                        (now.isoformat(), kind, json.dumps(detail, ensure_ascii=False, sort_keys=True)))
        if self.chain is not None:
            fields = dict(detail)
            if "parent" in fields:
                fields["cid"] = fields.pop("parent")
            self.chain.write(kind, now=now, **fields)

    def cycles(self):
        return {r["cycle_key"]: dict(r) for r in self.db.execute("select * from live_cycle")}

    def open_parents(self):
        return [dict(r) for r in self.db.execute("select * from parent where is_final=0")]

    def parents_for(self, cycle_key):
        return [dict(r) for r in self.db.execute("select * from parent where cycle_key=? order by emitted_at",
                                                 (cycle_key,))]

    def owned_by_symbol(self):
        return {r[0]: int(r[1] or 0) for r in self.db.execute("select symbol, sum(owned) from live_cycle group by symbol")}

    def skipped(self):
        return {r[0] for r in self.db.execute("select cycle_key from skipped_cycle")}

    def add_intent(self, cycle_key):
        row = self.db.execute("select * from add_intent where cycle_key=?", (cycle_key,)).fetchone()
        return dict(row) if row else None

    def manual_locks(self, day):
        return {r["cycle_key"]: dict(r)
                for r in self.db.execute("select * from manual_lock where trade_date=?", (day,))}

    def known_sids(self):
        out = set()
        for (pid,) in self.db.execute("select id from parent"):
            try:
                out.add(user_order_id(pid))
            except ValueError:
                continue
        return out

    def day_buys(self, day):
        rows = self.db.execute("select amount from parent where side='BUY' and trade_date=?", (day,)).fetchall()
        return len(rows), sum((dec(r[0]) for r in rows if r[0]), D(0))


class LiveFollower:
    def __init__(self, cfg, store, ledger, now_fn=None):
        self.cfg = dict(DEFAULTS)
        self.cfg.update(cfg)
        self.store = store
        self.ledger = ledger
        self.now_fn = now_fn or (lambda: datetime.now().astimezone())
        self.scope = proto_scope(self.cfg)
        self.root = Path(self.cfg["queue_root"])
        self.live_start = clock(self.cfg["live_start_at"])
        self.days = self.ledger.meta("trading_days", [])
        if self.cfg.get("chain_log_dir"):
            self.ledger.chain = ChainLog(self.cfg["chain_log_dir"], "SRV", keep_days=self.cfg.get("log_keep_days", 90),
                                         now_fn=self.now_fn)

    # ---------- inputs ----------
    def _read_json(self, path):
        try:
            return load(Path(path).read_bytes())
        except (OSError, ValueError):
            return None

    def heartbeat(self, now):
        hb_dir = self.root / "heartbeat"
        best = None
        if hb_dir.is_dir():
            for name in os.listdir(hb_dir):
                if name.startswith("hb_") and name.endswith(".json") and name[3:-5].isdigit():
                    seq = int(name[3:-5])
                    if best is None or seq > best[0]:
                        best = (seq, hb_dir / name)
        if best is None:
            return dict(state=None, fresh=False, reason="NO_HEARTBEAT")
        doc = self._read_json(best[1])
        try:
            require(doc is not None, "unreadable heartbeat")
            validate("heartbeat", doc, self.scope)
            age = (now - clock(doc["reported_at"])).total_seconds()
        except (ValueError, KeyError, TypeError) as exc:
            return dict(state=None, fresh=False, reason="BAD_HEARTBEAT:" + str(exc)[:60])
        fresh = -2 <= age <= self.cfg["heartbeat_ttl_seconds"]
        state = doc.get("request_link_state") or "STOPPED"
        healthy = fresh and doc["qmt_connected"] and not doc["kill_switch_active"]
        sources = self._recent_sources(hb_dir, now)
        reason = None if healthy else ("STALE_HEARTBEAT" if not fresh else "QMT_OR_KILL")
        if len(sources) > 1:
            healthy, reason = False, "MULTIPLE_PCS:" + ",".join(sorted(sources))[:60]
        return dict(state=state, fresh=healthy, age=age, sequence=best[0], source=doc.get("state_source"),
                    reason=reason)

    def _recent_sources(self, hb_dir, now, window=60):
        """Distinct PCs that sent a heartbeat in the last minute; more than one blocks new orders."""
        sources = set()
        for name in os.listdir(hb_dir):
            if not (name.startswith("hb_") and name.endswith(".json")):
                continue
            doc = self._read_json(hb_dir / name)
            try:
                if doc and abs((now - clock(doc["reported_at"])).total_seconds()) <= window:
                    sources.add(doc.get("state_source") or "unknown")
            except (ValueError, KeyError, TypeError):
                continue
        return sources

    def snapshot(self, now):
        doc = self._read_json(self.cfg["actual_snapshot_path"])
        if not isinstance(doc, dict):
            return None, "NO_SNAPSHOT"
        try:
            at = clock(doc.get("snapshot_at") or doc.get("reported_at"))
        except (ValueError, TypeError):
            return None, "BAD_SNAPSHOT_TIME"
        age = (now - at).total_seconds()
        statuses = doc.get("statuses") or {}
        if not (0 <= age <= self.cfg["snapshot_ttl_seconds"]):
            return None, "STALE_SNAPSHOT"
        if any(statuses.get(k) != "OK" for k in ("ACCOUNT", "POSITION")):
            return None, "SNAPSHOT_STATUS"
        if dec(doc.get("total_asset") or "0") <= 0:
            return None, "ZERO_ASSET_SNAPSHOT"
        tail = self.cfg.get("account_tail")
        if tail and doc.get("account_tail") != tail:
            return None, "ACCOUNT_TAIL_MISMATCH"
        return doc, None

    def sys_risk(self, now):
        """Intraday systemic-risk light (docs/qmt-live-shm.md). Unknown blocks new buys, never cancels."""
        doc = None
        try:
            doc = self.store.intraday_risk()
        except Exception as exc:   # a Redis fault is an unknown light, not a crash
            return dict(state=None, valid=False, reason="SYS_RISK_UNREADABLE:" + type(exc).__name__)
        if not isinstance(doc, dict):
            return dict(state=None, valid=False, reason="SYS_RISK_MISSING")
        state = doc.get("state")
        try:
            age = (now - clock(doc["evaluated_at"])).total_seconds()
        except (KeyError, TypeError, ValueError):
            return dict(state=state, valid=False, reason="SYS_RISK_BAD_CLOCK")
        if doc.get("trade_date") != now.date().isoformat():
            return dict(state=state, valid=False, reason="SYS_RISK_OTHER_DAY", age=age)
        if not -30 <= age <= self.cfg["sys_risk_ttl_seconds"]:
            return dict(state=state, valid=False, reason="SYS_RISK_STALE", age=age)
        if state not in ("NORMAL", "RED", "DATA_STALE_SILENT"):
            return dict(state=state, valid=False, reason="SYS_RISK_BAD_STATE", age=age)
        return dict(state=state, valid=True, reason="INTRADAY_SYS_RISK" if state == "RED" else None, age=age,
                    trigger=doc.get("trigger"), lit_at=doc.get("lit_at"))

    def _mark_skipped(self, now, day, views):
        """Cycles the simulator opened under RED are never followed, even after the light clears."""
        known = self.ledger.skipped()
        cycles = self.ledger.cycles()
        for key, view in views.items():
            if not view.get("sys_risk_at_open") or key in known or key in cycles:
                continue
            try:
                opened = clock(view["opened_at"])
            except (ValueError, TypeError, KeyError):
                continue
            if opened < self.live_start:
                continue
            self.ledger.db.execute("insert or ignore into skipped_cycle values(?,?,?,?)",
                                   (key, view["symbol"], "SKIP_INTRADAY_SYS_RISK", now.isoformat()))
            self.ledger.log(now, "SKIP_CYCLE", cycle=key, symbol=view["symbol"], reason="SKIP_INTRADAY_SYS_RISK")
        self.ledger.db.commit()

    def _risk_cancels(self, now, risk):
        """RED: cancel in-flight initial buys (attempt=0). Tranche-2 dip adds and sells stay untouched."""
        out = []
        if not (risk["valid"] and risk["state"] == "RED"):
            return out
        for par in self.ledger.open_parents():
            if (par["side"] == "BUY" and int(par.get("attempt") or 0) == 0
                    and not par["cancel_sent_at"] and not par["cancel_reason"]):
                out.append(self._cancel(now, par, "INTRADAY_SYS_RISK")["control_id"])
        return out

    def _note_risk(self, now, risk):
        label = "%s/%s" % (risk.get("state"), "VALID" if risk["valid"] else risk.get("reason"))
        if self.ledger.meta("sys_risk_last") != label:
            self.ledger.set_meta("sys_risk_last", label)
            self.ledger.log(now, "SYS_RISK", state=risk.get("state"), valid=risk["valid"], reason=risk.get("reason"),
                            trigger=risk.get("trigger"), lit_at=risk.get("lit_at"))
            self.ledger.db.commit()

    def close_snapshot(self, day):
        """Most recent valid close snapshot strictly before ``day``."""
        close_dir = self.root / "snapshot" / "close"
        if not close_dir.is_dir():
            return None
        names = sorted(n for n in os.listdir(close_dir) if n.endswith(".json") and n[:-5] < day)
        for name in reversed(names):
            doc = self._read_json(close_dir / name)
            if isinstance(doc, dict) and dec(doc.get("total_asset") or "0") > 0:
                doc["_close_day"] = name[:-5]
                return doc
        return None

    @staticmethod
    def positions(doc):
        return {p["symbol"]: p for p in (doc or {}).get("positions", []) if SYMBOL.fullmatch(str(p.get("symbol", "")))}

    def strategy_capital(self, doc):
        """Strategy-available assets = total asset - market value of holdings this module does not own."""
        owned = self.ledger.owned_by_symbol()
        base = dec(doc["total_asset"])
        for sym, p in self.positions(doc).items():
            total = int(p.get("total_shares") or 0)
            if total <= 0:
                continue
            foreign = max(0, total - owned.get(sym, 0))
            base -= dec(p.get("market_value") or "0") * foreign / total
        return max(D(0), base) * dec(self.cfg["capital_ratio"])

    # ---------- opening check and capital ----------
    def day_basis(self, now, snap):
        day = now.date().isoformat()
        saved = self.ledger.meta("basis:" + day)
        if saved:
            return saved
        close = self.close_snapshot(day)
        result = dict(day=day, ok=True, reasons=[])
        if close is None:
            result.update(source="OPENING_SNAPSHOT", capital=str(self.strategy_capital(snap).quantize(D(".01"))))
            result["reasons"].append("NO_CLOSE_SNAPSHOT")
        else:
            result.update(source="CLOSE:" + close["_close_day"],
                          capital=str(self.strategy_capital(close).quantize(D(".01"))))
            tol = dec(self.cfg["opening_asset_tolerance"])
            a0, a1 = dec(close["total_asset"]), dec(snap["total_asset"])
            if abs(a1 - a0) > a0 * tol:
                result["ok"] = False
                result["reasons"].append("ASSET_DEVIATION")
            p0 = {s: int(p.get("total_shares") or 0) for s, p in self.positions(close).items()}
            p1 = {s: int(p.get("total_shares") or 0) for s, p in self.positions(snap).items()}
            if {s: q for s, q in p0.items() if q} != {s: q for s, q in p1.items() if q}:
                result["ok"] = False
                result["reasons"].append("POSITION_MISMATCH")
        if close is None:
            self._alert(now, "NO_CLOSE_SNAPSHOT", day)
        elif close["_close_day"] != self._trading_day(day, -1):
            self._alert(now, "STALE_CLOSE_SNAPSHOT", close["_close_day"])
        self.ledger.set_meta("basis:" + day, result)
        self.ledger.log(now, "DAY_BASIS", **result)
        self.ledger.db.commit()
        return result

    # ---------- receipts ----------
    def ingest_receipts(self, now):
        rdir, adir = self.root / "receipts", self.root / "receipts_archive"
        if not rdir.is_dir():
            return 0
        try:
            adir.mkdir(exist_ok=True)
            names = sorted(os.listdir(rdir))
        except OSError as exc:
            self._alert(now, "RECEIPT_DIRECTORY_ERROR", type(exc).__name__)
            return 0
        count = 0
        for name in names:
            if name.startswith(".") or not name.endswith(".json"):
                continue
            path = rdir / name
            try:
                raw = path.read_bytes()
            except OSError as exc:
                print("RECEIPT_IO", name, type(exc).__name__, flush=True)
                continue
            try:
                msg = load(raw)
                require(validate("receipts", msg, self.scope) == name, "receipt filename mismatch")
                require(msg["event_type"] == "ORDER_STATE", "UNSUPPORTED_RECEIPT")
                if self.ledger.db.execute("select 1 from receipt where name=?", (name,)).fetchone() is None:
                    self._apply_receipt(msg, name, now)
                elif msg["is_final"]:
                    final = self.ledger.db.execute("select is_final from parent where id=?",
                                                   (msg["client_order_id"],)).fetchone()
                    if final and final[0]:
                        self._archive_final(msg["client_order_id"])
                self._archive(path, adir / name, raw)
            except (ValueError, KeyError, TypeError, ArithmeticError, AttributeError, RecursionError) as exc:
                self.ledger.db.rollback()
                reason = "UNSUPPORTED_RECEIPT" if str(exc) == "UNSUPPORTED_RECEIPT" else "BAD_RECEIPT"
                try:
                    self._quarantine(path, raw, now, reason, str(exc))
                except OSError as io:
                    print("QUARANTINE_IO", name, type(io).__name__, flush=True)
                continue
            except (OSError, sqlite3.Error) as exc:
                self.ledger.db.rollback()
                print("RECEIPT_RETRY", name, type(exc).__name__, flush=True)
                continue
            count += 1
        return count

    def _apply_receipt(self, msg, name, now):
        db = self.ledger.db
        par = db.execute("select * from parent where id=?", (msg["client_order_id"],)).fetchone()
        db.execute("insert or ignore into receipt values(?,?,?,?,?)",
                   (name, msg["client_order_id"], msg["revision"], msg["status"], now.isoformat()))
        if par is None:
            self.ledger.log(now, "UNKNOWN_PARENT_RECEIPT", parent=msg["client_order_id"])
            db.commit()
            return
        require(all(msg[k] == par[k] for k in ("symbol", "side", "trade_date"))
                and msg["requested_shares"] == par["shares"]
                and msg["filled_shares"] <= par["shares"], "PARENT_MISMATCH")
        if par["is_final"]:
            if msg["revision"] > par["last_rev"]:
                self.ledger.log(now, "FINAL_STATE_CONFLICT", parent=par["id"], rev=msg["revision"],
                                status=msg["status"], filled=msg["filled_shares"])
            db.commit()
            return
        if msg["revision"] <= par["last_rev"]:
            db.commit()
            return
        filled = int(msg["filled_shares"])
        delta = filled - int(par["filled"])
        require(delta >= 0, "FILL_REGRESSION")
        if delta:
            sign = 1 if par["side"] == "BUY" else -1
            db.execute("update live_cycle set owned=max(0, owned+?) where cycle_key=?", (sign * delta, par["cycle_key"]))
        submitted = par["submitted_at"]
        if submitted is None and (msg["status"] in ("SUBMITTED", "PARTIAL_FILLED") or msg["is_final"]):
            submitted = msg["reported_at"]
        terminated = msg["reported_at"] if msg["is_final"] else par["terminated_at"]
        db.execute("update parent set status=?, is_final=?, filled=?, last_rev=?, submitted_at=?, terminated_at=?"
                   " where id=?",
                   (msg["status"], int(bool(msg["is_final"])), max(filled, par["filled"]), msg["revision"],
                    submitted, terminated, par["id"]))
        if msg["is_final"] and par["side"] == "BUY":
            col = "add_done" if int(par["attempt"] or 0) >= 1 else "buy_done"
            db.execute(f"update live_cycle set {col}=1 where cycle_key=?", (par["cycle_key"],))
        if msg["is_final"] and msg["status"] in ("CANCELLED", "PARTIAL_CANCELLED"):
            ack_win = int(self.cfg.get("cancel_ack_window_seconds", 45))
            is_external = (
                msg.get("reason_code") == "EXTERNAL_CANCEL"
                or not par["cancel_sent_at"]
                or (
                    msg.get("reason_code") != "SERVER_CANCEL"
                    and (clock(msg["reported_at"]) - clock(par["cancel_sent_at"])).total_seconds() > ack_win
                )
            )
            if is_external:
                db.execute(
                    "insert or replace into manual_lock(cycle_key,symbol,trade_date,reason,parent_id,locked_at)"
                    " values(?,?,?,?,?,?)",
                    (par["cycle_key"], par["symbol"], par["trade_date"], "EXTERNAL_CANCEL", par["id"],
                     now.isoformat()),
                )
                self.ledger.log(now, "MANUAL_INTERVENTION", cycle=par["cycle_key"], symbol=par["symbol"],
                                parent=par["id"], side=par["side"], status=msg["status"], reason="EXTERNAL_CANCEL")
        if msg["is_final"]:
            db.execute("delete from cancel_outbox where parent=?", (par["id"],))
        self.ledger.log(now, "RECEIPT", parent=par["id"], status=msg["status"], filled=filled, rev=msg["revision"])
        db.commit()

        if msg["is_final"]:
            self._archive_final(par["id"])

    # ---------- publishing ----------
    def _atomic_write(self, queue, name, raw):
        target_dir = self.root / queue
        target_dir.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".tmp.", dir=str(target_dir))
        try:
            with os.fdopen(fd, "wb") as fp:
                fp.write(raw)
                fp.flush()
                os.fsync(fp.fileno())
            os.chmod(tmp, 0o640)
            os.replace(tmp, str(target_dir / name))
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)

    def _archive(self, src, dst, raw):
        if not dst.exists():
            dst.write_bytes(raw)
        src.unlink()

    def _archive_final(self, parent_id):
        """Move the parent and its cancel out of the live queues once the order is final."""
        moves = [("pending", "pending_archive", parent_id + ".json"),
                 ("control", "control_archive", "cx-" + hashlib.sha256(parent_id.encode()).hexdigest()[:20] + ".json")]
        for src, dst, name in moves:
            path = self.root / src / name
            if path.exists():
                (self.root / dst).mkdir(exist_ok=True)
                os.replace(path, self.root / dst / name)

    def _quarantine(self, src, raw, now, kind, why):
        qdir = self.root / "quarantine"
        qdir.mkdir(exist_ok=True)
        (qdir / src.name).write_bytes(raw)
        src.unlink()
        self.ledger.log(now, kind, name=src.name, error=why[:200])
        self.ledger.db.commit()

    @staticmethod
    def _parent_id(cycle_key, action, shares, day, attempt):
        seed = f"{cycle_key}|{action}|{shares}|{day}|{attempt}".encode()
        return token("lf-" + hashlib.sha256(seed).hexdigest()[:20])

    def _order(self, now, cycle, action, shares, ref_price, attempt, *, urgency="NORMAL", retry_step=0,
               cap_price=None, valid_until=None, tick_size="0.001"):
        cfg = self.cfg
        day = now.date().isoformat()
        side = "BUY" if action == "OPEN_BUY" else "SELL"
        cutoff = in_session(now, side)
        expire = min(now + timedelta(seconds=int(cfg["validity_seconds"])), cutoff)
        if valid_until:
            expire = min(expire, clock(valid_until))
        ref = dec(ref_price).quantize(D("0.001"))
        msg = dict(
            schema_version="qmt_bridge_v2", environment=cfg["environment"], bridge_mode=cfg["bridge_mode"],
            account_alias=cfg["account_alias"], created_at=now.isoformat(), signal_at=now.isoformat(),
            expire_at=expire.isoformat(), trade_date=day,
            client_order_id=self._parent_id(cycle["cycle_key"], action, shares, day, attempt),
            source_order_id="hermes:" + str(cycle["cycle_key"]), cycle_id=cycle_token(cycle["cycle_key"]),
            position_version=0, symbol=cycle["symbol"], reason_code=cfg.get("reason_code", "HERMES_AUTO"),
            side=side, target_shares=int(shares), ref_price=str(ref),
        )
        if side == "BUY":
            tick = dec(tick_size or "0.001")
            max_buy = ((ref * dec(cfg["max_buy_ratio"])) / tick).to_integral_value(rounding=ROUND_FLOOR) * tick
            if cap_price is not None:
                cap_floor = (dec(cap_price) / tick).to_integral_value(rounding=ROUND_FLOOR) * tick
                max_buy = min(max_buy, cap_floor)
            max_buy = max_buy.quantize(tick)
            amount = (max_buy * shares * (1 + dec(cfg["fee_rate"]))).quantize(D(".01"), ROUND_CEILING)
            msg.update(action_type="OPEN_BUY", urgency="NORMAL", sell_ratio=None, min_sell_price=None,
                       limit_price=str(max_buy), max_buy_price=str(max_buy), target_amount_cny=str(amount))
        else:
            if urgency == "FORCE_EXIT":
                ratio = max(
                    dec(cfg.get("force_exit_min_floor_ratio", "0.90")),
                    dec(cfg["force_exit_floor_ratio"]) - dec(int(retry_step)) * dec(cfg.get("force_exit_retry_step", "0.005")),
                )
            else:
                ratio = dec(cfg["normal_sell_floor_ratio"])
            floor = (ref * ratio).quantize(D("0.001"), ROUND_CEILING)
            msg.update(action_type=action, urgency=urgency, sell_ratio="1.0" if action == "CLOSE_ALL" else "0.5",
                       limit_price=str(floor), min_sell_price=str(floor), max_buy_price=None, target_amount_cny=None)
        validate("pending", msg, self.scope)
        return msg

    def _emit(self, now, cycle, msg, attempt, sell_key=None):
        raw = dump(msg)
        db = self.ledger.db
        db.execute("""insert into parent(id,cycle_key,symbol,side,action,urgency,shares,amount,trade_date,attempt,
                      sell_key,emitted_at,raw) values(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                   (msg["client_order_id"], cycle["cycle_key"], msg["symbol"], msg["side"], msg["action_type"],
                    msg["urgency"], msg["target_shares"], msg.get("target_amount_cny"), msg["trade_date"], attempt,
                    sell_key, now.isoformat(), raw))
        self.ledger.log(now, "EMIT", parent=msg["client_order_id"], symbol=msg["symbol"], side=msg["side"],
                        shares=msg["target_shares"], cycle=cycle["cycle_key"])
        db.commit()   # ledger first, then the file; re-publishing the same bytes is idempotent
        self._atomic_write("pending", msg["client_order_id"] + ".json", raw)
        return msg

    def republish_unsent(self):
        """After a crash between commit and file write, re-publish identical bytes for open parents."""
        self._flush_cancels(self.now_fn())
        pdir, adir = self.root / "pending", self.root / "pending_archive"
        for par in self.ledger.open_parents():
            name = par["id"] + ".json"
            if par["last_rev"] == 0 and not (pdir / name).exists() and not (adir / name).exists():
                self._atomic_write("pending", name, bytes(par["raw"]))

    def _cancel(self, now, par, reason):
        cid = token("cx-" + hashlib.sha256(par["id"].encode()).hexdigest()[:20])
        msg = dict(schema_version="qmt_bridge_v2", environment=self.cfg["environment"],
                   bridge_mode=self.cfg["bridge_mode"], account_alias=self.cfg["account_alias"],
                   control_id=cid, control_type="CANCEL", client_order_id=par["id"],
                   created_at=now.isoformat(), trade_date=par["trade_date"], reason_code=reason)
        validate("control", msg, self.scope)
        db = self.ledger.db
        db.execute("insert or ignore into cancel_outbox values(?,?,?)", (par["id"], cid, dump(msg)))
        db.execute("update parent set cancel_reason=? where id=?", (reason, par["id"]))
        db.commit()
        self._flush_cancels(now, par["id"])
        return msg

    def _flush_cancels(self, now, parent=None):
        db = self.ledger.db
        rows = db.execute("""select o.* from cancel_outbox o join parent p on p.id=o.parent
                             where p.is_final=0 and (? is null or o.parent=?)""", (parent, parent)).fetchall()
        for row in rows:
            name = row["id"] + ".json"
            path = self.root / "control" / name
            try:
                if path.exists():
                    if path.read_bytes() != row["raw"]:
                        self._alert(now, "CANCEL_CONTENT_CONFLICT", row["id"])
                        continue
                else:
                    self._atomic_write("control", name, row["raw"])
            except OSError:
                self._alert(now, "CANCEL_WRITE_FAILED", row["id"])
                continue
            with db:
                db.execute("update parent set cancel_sent_at=? where id=?", (now.isoformat(), row["parent"]))
                db.execute("delete from cancel_outbox where parent=?", (row["parent"],))
                self.ledger.log(now, "CANCEL", parent=row["parent"], reason=load(row["raw"])["reason_code"])

    def _alert(self, now, reason, target):
        key = f"alert:{now.date()}:{reason}:{target}"
        if not self.ledger.meta(key):
            self.ledger.set_meta(key, True)
            self.ledger.log(now, "CRITICAL", reason=reason, target=target)
            self.ledger.db.commit()
            print("CRITICAL", reason, target, flush=True)

    def _trading_day(self, day, step):
        eligible = [d for d in self.days if (d > day if step > 0 else d < day)]
        if eligible and self.days[0] <= day <= self.days[-1]:
            return min(eligible) if step > 0 else max(eligible)
        # Legacy snapshots have no calendar. Same-day sale still requires
        # explicit release from the original lot, and broker availability.
        d = date.fromisoformat(day) + timedelta(days=step)
        while d.weekday() >= 5:
            d += timedelta(days=step)
        return d.isoformat()

    def _holiday(self, day):
        return bool(self.days and self.days[0] <= day <= self.days[-1] and day not in self.days)

    def _close_watch(self, now, day):
        if now.time() < wall_time(15, 5) or now.weekday() >= 5 or self._holiday(day):
            return
        if getattr(self, "_checked_close", None) == day:
            return
        doc = self._read_json(self.root / "snapshot" / "close" / (day + ".json"))
        if not isinstance(doc, dict) or not str(doc.get("snapshot_at", "")).startswith(day):
            self._alert(now, "MISSING_CLOSE_1505", day)
        self._checked_close = day

    def _release(self, cyc):
        if cyc["sellable_from"]:
            return cyc["sellable_from"]
        # Pre-upgrade cycles: one live buy parent per cycle, never infer
        # settlement from the simulator's (possibly earlier) opening date.
        row = self.ledger.db.execute(
            "select max(trade_date) from parent where cycle_key=? and side='BUY' and filled>0",
            (cyc["cycle_key"],)).fetchone()
        if not row[0]:
            return None
        release = self._trading_day(row[0], 1)
        with self.ledger.db:
            self.ledger.db.execute("update live_cycle set sellable_from=? where cycle_key=?",
                                   (release, cyc["cycle_key"]))
        return release

    # ---------- one pass ----------
    def run_pass(self):
        now = self.now_fn()
        day = now.date().isoformat()
        self.ingest_receipts(now)
        self._flush_cancels(now)
        hb = self.heartbeat(now)
        try:
            snap, snap_issue = self.snapshot(now)
        except (ValueError, TypeError, AttributeError, ArithmeticError):
            snap, snap_issue = None, "BAD_SNAPSHOT"
        try:
            cycle_doc = self.store.target_positions()
        except Exception as exc:
            cycle_doc = None
            self._alert(now, "TARGETS_UNREADABLE", type(exc).__name__)
        targets_ok = isinstance(cycle_doc, dict) and bool(cycle_doc.get("metadata")) and \
            isinstance(cycle_doc.get("positions"), list)
        views = {}
        dirty = set()
        if targets_ok:
            meta = cycle_doc["metadata"]
            days = meta.get("trading_days") if isinstance(meta, dict) else None
            if isinstance(days, list) and days and days != self.days:
                try:
                    parsed = sorted({date.fromisoformat(d).isoformat() for d in days})
                except (ValueError, TypeError):
                    self._alert(now, "INVALID_CALENDAR", day)
                else:
                    self.days = parsed
                    self.ledger.set_meta("trading_days", parsed)
                    self.ledger.db.commit()
            for pos in cycle_doc["positions"]:
                if not isinstance(pos, dict) or not isinstance(pos.get("id"), str) or not isinstance(pos.get("etf"), str):
                    targets_ok = False
                    self._alert(now, "DIRTY_SIM_VIEW", "unidentified")
                    break
                view = sim_view(pos)
                if not view["valid"] or view["key"] in views:
                    dirty.add(view["symbol"])
                    if view["key"] in views:
                        dirty.add(views[view["key"]]["symbol"])
                views[view["key"]] = view
        risk = self.sys_risk(now)
        report = dict(at=now.isoformat(), link=hb, snapshot_issue=snap_issue, emitted=[], cancels=[], blocked=[],
                      sys_risk=risk)
        for symbol in sorted(dirty):
            self._alert(now, "DIRTY_SIM_VIEW", symbol)
            report["blocked"].append(f"{symbol}: DIRTY_SIM_VIEW")
        self._note_risk(now, risk)
        if targets_ok:
            self._mark_skipped(now, day, views)

        # 1. cancels: never gated by link state or snapshot; RED also withdraws in-flight buys
        report["cancels"] = self._cancels(now, hb, views, targets_ok)
        report["cancels"] += self._risk_cancels(now, risk)
        self._close_watch(now, day)

        # 2. gates for new risk
        gate = []
        if hb["state"] not in ("ACTIVE", "EXIT_ONLY") or not hb["fresh"]:
            gate.append("LINK:" + str(hb.get("reason") or hb["state"]))
        if snap is None:
            gate.append(snap_issue)
        if not targets_ok:
            gate.append("NO_STRATEGY_TARGETS")
        if self.cfg["trigger_boundary"] != "full_auto":
            gate.append("TRIGGER_BOUNDARY:" + self.cfg["trigger_boundary"])
        if (self.root / "control_local" / "KILL").exists():
            gate.append("SERVER_KILL")
        if gate:
            report["blocked"].extend(gate)
            self._log_state(now, report, hb)
            self._write_status(report)
            return report
        basis = self.day_basis(now, snap)
        report["basis"] = basis
        held = self.positions(snap)
        cycles = self.ledger.cycles()
        busy = dirty | {p["symbol"] for p in self.ledger.open_parents()}
        self._sync_external_sells(now, day, views, cycles, busy, snap)
        cycles = self.ledger.cycles()
        locks = self.ledger.manual_locks(day)
        locked_symbols = {r["symbol"] for r in locks.values()}
        report["manual_locks"] = sorted(locked_symbols)

        # 3. exits and reductions of followed cycles
        if in_session(now, "SELL") is not None and now.time() < SWEEP_AT:
            for key, cyc in cycles.items():
                if cyc["owned"] <= 0 or cyc["symbol"] in busy:
                    continue
                if key in locks or cyc["symbol"] in locked_symbols:
                    report["blocked"].append(f"{cyc['symbol']}: MANUAL_INTERVENTION")
                    busy.add(cyc["symbol"])
                    continue
                view = views.get(key)
                sellable = int(held.get(cyc["symbol"], {}).get("sellable_shares") or 0)
                if view is None:
                    report["blocked"].append(f"{cyc['symbol']}: CYCLE_MISSING")
                    continue
                if view["symbol"] != cyc["symbol"] or view["status"] not in ("OPEN", "WAIT_EXIT", "CLOSED"):
                    self._alert(now, "DIRTY_SIM_VIEW", cyc["symbol"])
                    busy.add(cyc["symbol"])
                    continue
                if view["status"] == "CLOSED":
                    self._sell(now, cyc, view, "CLOSE_ALL", cyc["owned"], sellable, report, held, snap=snap)
                    busy.add(cyc["symbol"])
                elif view["status"] == "WAIT_EXIT":
                    report["blocked"].append(f"{cyc['symbol']}: SIM_WAIT_EXIT")
                    busy.add(cyc["symbol"])
                elif cyc["buy_done"]:
                    target = lots(view["remaining"] * dec(cyc["k"]), self.cfg["trade_unit"])
                    if target < cyc["owned"]:
                        self._sell(now, cyc, view, "REDUCE_TO", cyc["owned"] - target, sellable, report, held,
                                   sell_key=f"{key}|{target}|{day}", snap=snap)
                        busy.add(cyc["symbol"])

        # 4. new buys and staged tranche-2 adds (normal RED blocks new buys; adds require valid risk snapshot)
        if not risk["valid"] and hb["state"] == "ACTIVE" and in_session(now, "BUY") is not None:
            report["blocked"].append("BUY:" + risk["reason"])
        elif hb["state"] == "ACTIVE" and basis["ok"] and in_session(now, "BUY") is not None:
            self._adds(now, day, views, cycles, busy, basis, snap, report, locked_symbols=locked_symbols)
            if risk["state"] == "RED":
                report["blocked"].append("BUY:" + risk["reason"])
            else:
                self._buys(now, day, views, cycles, busy, basis, snap, report, locked_symbols=locked_symbols)
        elif hb["state"] == "ACTIVE" and not basis["ok"]:
            report["blocked"].append("OPENING_CHECK:" + ",".join(basis["reasons"]))
        self._log_state(now, report, hb)
        self._write_status(report)
        return report

    def _log_state(self, now, report, hb):
        """Order-chain log: link and gate transitions (only when they change)."""
        chain = self.ledger.chain
        if chain is None:
            return
        chain.change("link", "PC_LINK", "%s/%s" % (hb.get("state"), "FRESH" if hb.get("fresh") else "STALE"), now,
                     source=hb.get("source"), reason=hb.get("reason"))
        per_symbol = [b for b in report["blocked"] if SYMBOL.match(b) and b[9:10] == ":"]
        gates = [b for b in report["blocked"] if b not in per_symbol]
        chain.change("gate", "SERVER_GATE", ",".join(gates) or "OPEN", now, mode=self.cfg["trigger_boundary"])
        for item in per_symbol:
            chain.change("blk:" + item[:9], "SYMBOL_BLOCKED", item, now)

    def _cancels(self, now, hb, views, targets_ok):
        out = []
        sweep = now.time() >= SWEEP_AT
        for par in self.ledger.open_parents():
            if par["cancel_sent_at"] or par["cancel_reason"]:
                continue
            reason = None
            if sweep:
                reason = "SESSION_SWEEP"
            elif hb["state"] == "STOPPED":
                reason = "LINK_STOPPED"
            elif par["submitted_at"]:
                age = (now - clock(par["submitted_at"])).total_seconds()
                limit = self.cfg["buy_cancel_seconds"] if par["side"] == "BUY" else self.cfg["sell_cancel_seconds"]
                if age >= limit:
                    reason = "TIMEOUT"
            elif now > clock(load(bytes(par["raw"]))["expire_at"]) + timedelta(seconds=30):
                reason = "NO_RECEIPT"
            if reason is None and par["side"] == "BUY" and targets_ok:
                view = views.get(par["cycle_key"])
                if view is None or view["status"] != "OPEN":
                    reason = "STRATEGY_WITHDRAWN"
                elif par["submitted_at"] and int(par.get("attempt") or 0) == 0 and view.get("entry_valid_until"):
                    if now >= clock(view["entry_valid_until"]):
                        reason = "AUTH_DEADLINE"
            if reason:
                out.append(self._cancel(now, par, reason)["control_id"])
        return out

    def _sync_external_sells(self, now, day, views, cycles, busy, snap):
        """Reconcile manual APP/broker SELL fills for locked or exiting cycles so ledger stays aligned."""
        deals = snap.get("deals") if isinstance(snap, dict) else None
        if not isinstance(deals, list) or not deals:
            return
        db = self.ledger.db
        locks = self.ledger.manual_locks(day)
        own_sids = self.ledger.known_sids()
        seen_deals = {r[0] for r in db.execute("select deal_id from external_fill")}
        day_compact = day.replace("-", "")
        changed = False
        for key, cyc in cycles.items():
            if cyc["owned"] <= 0 or cyc["symbol"] in busy:
                continue
            view = views.get(key)
            exiting = view is not None and view["status"] == "CLOSED" and view["symbol"] == cyc["symbol"]
            if key not in locks and not exiting:
                continue
            sym = cyc["symbol"]
            try:
                opened = clock(cyc["opened_at"])
            except (ValueError, TypeError):
                opened = None
            for d in deals:
                if not isinstance(d, dict) or d.get("symbol") != sym:
                    continue
                if str(d.get("side") or "").upper() != "SELL":
                    continue
                if str(d.get("day") or "") != day_compact:
                    continue
                deal_id = str(d.get("id") or "").strip()
                if not deal_id or deal_id in seen_deals:
                    continue
                remark = str(d.get("remark") or "").strip()
                if remark and remark in own_sids:
                    continue
                qty = int(d.get("quantity") or 0)
                if qty <= 0:
                    continue
                t_raw = "".join(ch for ch in str(d.get("time") or "") if ch.isdigit())
                if len(t_raw) == 5:
                    t_raw = "0" + t_raw
                if len(t_raw) == 6:
                    try:
                        traded_dt = datetime.strptime(day_compact + t_raw, "%Y%m%d%H%M%S").replace(tzinfo=now.tzinfo)
                    except ValueError:
                        traded_dt = now
                else:
                    traded_dt = now
                if opened is not None and traded_dt < opened:
                    continue
                used = min(int(cyc["owned"]), qty)
                if used <= 0:
                    continue
                db.execute("update live_cycle set owned=max(0, owned-?) where cycle_key=?", (used, key))
                cyc["owned"] -= used
                seen_deals.add(deal_id)
                db.execute(
                    "insert into external_fill(deal_id,cycle_key,symbol,shares,price,trade_date,traded_at,recorded_at)"
                    " values(?,?,?,?,?,?,?,?)",
                    (deal_id, key, sym, used, str(d.get("price") or ""), day, traded_dt.isoformat(), now.isoformat()),
                )
                self.ledger.log(now, "EXTERNAL_SELL_SYNC", cycle=key, symbol=sym, deal_id=deal_id, shares=used,
                                price=str(d.get("price") or ""), remaining_owned=cyc["owned"])
                changed = True
                if cyc["owned"] <= 0:
                    db.execute("delete from manual_lock where cycle_key=?", (key,))
                    break
        if changed:
            db.commit()

    def _sell(self, now, cyc, view, action, qty, sellable, report, held, sell_key=None, snap=None):
        unit = self.cfg["trade_unit"]
        day = now.date().isoformat()
        prior = [p for p in self.ledger.parents_for(cyc["cycle_key"]) if p["side"] == "SELL" and p["trade_date"] == day]
        if action == "REDUCE_TO":
            if any(p["sell_key"] == sell_key for p in prior):
                if qty > 0 and cyc["owned"] > 0:
                    self._alert(now, "REDUCE_ATTEMPTS_EXHAUSTED", f"{cyc['symbol']}:{cyc['owned'] - qty}")
                report["blocked"].append(f"{cyc['symbol']}: NORMAL_SELL_DONE_TODAY")
                return
            urgency = "NORMAL"
        else:
            if len([p for p in prior if p["action"] == "CLOSE_ALL"]) >= int(self.cfg["force_exit_attempts"]):
                if qty > 0 and cyc["owned"] > 0:
                    self._alert(now, "EXIT_ATTEMPTS_EXHAUSTED", cyc["symbol"])
                report["blocked"].append(f"{cyc['symbol']}: FORCE_EXIT_ATTEMPTS")
                return
            urgency = "FORCE_EXIT"
        release = self._release(cyc)
        if not release or release > day or self._holiday(day):
            report["blocked"].append(f"{cyc['symbol']}: WAIT_T1")
            return
        desired = min(qty, cyc["owned"])
        if prior and snap is not None and sellable < desired:
            last_prior = prior[-1]
            if last_prior["status"] in ("CANCELLED", "PARTIAL_CANCELLED", "EXPIRED"):
                done_raw = last_prior.get("terminated_at") or last_prior.get("submitted_at") or last_prior.get("emitted_at")
                snap_raw = snap.get("snapshot_at") or snap.get("reported_at")
                frozen = int((held.get(cyc["symbol"]) or {}).get("frozen_shares") or 0)
                if done_raw and snap_raw:
                    done_at, snap_at = clock(done_raw), clock(snap_raw)
                    wait_s = int(self.cfg.get("unfreeze_wait_seconds", 15))
                    if snap_at < done_at or (frozen > 0 and (now - done_at).total_seconds() < wait_s):
                        report["blocked"].append(f"{cyc['symbol']}: WAIT_UNFREEZE")
                        return
        shares = min(qty, cyc["owned"], sellable)
        if action == "REDUCE_TO" or shares < cyc["owned"]:
            shares = lots(shares, unit)   # odd lots only when the whole owned holding is sellable
        if shares <= 0:
            report["blocked"].append(f"{cyc['symbol']}: WAIT_T1")
            return
        ref = self._sell_ref(cyc, view, prior, held, action=action)
        if ref is None:
            report["blocked"].append(f"{cyc['symbol']}: NO_REF_PRICE")
            return
        attempt = len(prior)
        close_attempt = sum(1 for p in prior if p["action"] == "CLOSE_ALL")
        msg = self._order(now, cyc, action, shares, ref, attempt, urgency=urgency, retry_step=close_attempt)
        report["emitted"].append(self._emit(now, cyc, msg, attempt, sell_key)["client_order_id"])

    def _sell_ref(self, cyc, view, prior, held, *, action="CLOSE_ALL"):
        pos = held.get(cyc["symbol"])
        live_px = None
        if pos and int(pos.get("total_shares") or 0) > 0 and pos.get("market_value"):
            mv = dec(pos["market_value"])
            if mv > 0:
                live_px = mv / int(pos["total_shares"])
        sim_px = None
        if view and view.get("sell_price"):
            sim_px = dec(view["sell_price"])
        elif view and view.get("last_price"):
            sim_px = dec(view["last_price"])
        if action == "CLOSE_ALL":
            close_prior = sum(1 for p in prior if p["action"] == "CLOSE_ALL")
            if close_prior > 0:
                chosen = live_px if live_px is not None else sim_px
            elif live_px is not None and sim_px is not None:
                chosen = min(live_px, sim_px)
            else:
                chosen = live_px if live_px is not None else sim_px
        else:
            chosen = sim_px if sim_px is not None else live_px
        return str(chosen) if chosen is not None else None

    def _set_add_intent(self, now, cycle_key, symbol, day, sim_add_shares, ref_price, state, reason=None):
        existing = self.ledger.add_intent(cycle_key)
        if existing is None:
            self.ledger.db.execute(
                "insert into add_intent(cycle_key,symbol,trade_date,sim_add_shares,ref_price,state,reason,"
                "first_seen_at,updated_at) values(?,?,?,?,?,?,?,?,?)",
                (cycle_key, symbol, day, int(sim_add_shares), str(ref_price), state, reason,
                 now.isoformat(), now.isoformat()),
            )
            return True
        changed = (existing["state"], existing["reason"], int(existing["sim_add_shares"])) != (
            state, reason, int(sim_add_shares))
        if changed:
            self.ledger.db.execute(
                "update add_intent set sim_add_shares=?, ref_price=?, state=?, reason=?, updated_at=? where cycle_key=?",
                (int(sim_add_shares), str(ref_price), state, reason, now.isoformat(), cycle_key),
            )
        return changed

    def _adds(self, now, day, views, cycles, busy, basis, snap, report, *, locked_symbols=()):
        """Follow a simulator tranche-2 staged add with strict base-fill and independent-cap guards."""
        cfg = self.cfg
        unit = cfg["trade_unit"]
        capital = dec(basis["capital"])
        if capital <= 0:
            return
        if (in_session(now, "BUY") - now).total_seconds() < MIN_VALIDITY_SECONDS:
            return
        count, spent = self.ledger.day_buys(day)
        reserved = sum((dec(p["amount"]) for p in self.ledger.open_parents() if p["side"] == "BUY" and p["amount"]),
                       D(0))
        cash = dec(snap.get("cash_available") or "0") - reserved
        locks = self.ledger.manual_locks(day)
        for key, cyc in sorted(cycles.items()):
            if cyc.get("add_done"):
                continue
            sym = cyc["symbol"]
            parents = self.ledger.parents_for(key)
            if any(p["side"] == "BUY" and int(p.get("attempt") or 0) >= 1 for p in parents):
                continue
            view = views.get(key)
            intent = self.ledger.add_intent(key)
            if not view:
                if intent and intent["state"] == "WAIT_BASE_FINAL" and intent["trade_date"] != day:
                    self._set_add_intent(now, key, sym, intent["trade_date"], intent["sim_add_shares"],
                                         intent["ref_price"], "EXPIRED", "EXPIRED_DAY")
                    self.ledger.db.commit()
                continue
            if view["status"] != "OPEN" or any(p["side"] == "SELL" and not p["is_final"] for p in parents):
                if intent and intent["state"] == "WAIT_BASE_FINAL":
                    self._set_add_intent(now, key, sym, day, intent["sim_add_shares"],
                                         intent["ref_price"], "CANCELLED", "CYCLE_EXITING")
                    self.ledger.db.execute("update live_cycle set add_done=1 where cycle_key=?", (key,))
                    self.ledger.log(now, "SKIP_ADD", cycle=key, reason="CYCLE_EXITING", shares=0)
                    self.ledger.db.commit()
                continue
            sim_add = int(view.get("tranche2_shares") or 0)
            has_add = bool(view.get("has_multi_tranche") or view["initial"] > int(cyc["sim_initial"])) and sim_add > 0
            if not has_add:
                continue
            try:
                opened = clock(view["opened_at"])
            except (ValueError, TypeError):
                continue
            if opened.date().isoformat() != day:
                if intent and intent["state"] == "WAIT_BASE_FINAL":
                    self._set_add_intent(now, key, sym, day, sim_add, intent["ref_price"], "EXPIRED", "EXPIRED_DAY")
                    self.ledger.db.commit()
                continue
            ref_raw = view.get("latest_buy_price") or view.get("buy_price") or ""
            base_parents = [p for p in parents if p["side"] == "BUY" and int(p.get("attempt") or 0) == 0]
            base_in_flight = (not cyc.get("buy_done")) or any(not p["is_final"] for p in base_parents)
            # Case A: tranche-1 is still in-flight or CANCEL_PENDING -> record intent, wait for final receipt.
            if base_in_flight:
                cancel_pending = any(not p["is_final"] and p.get("cancel_sent_at") for p in base_parents)
                reason = "BASE_CANCEL_PENDING" if cancel_pending else "BASE_IN_FLIGHT"
                changed = self._set_add_intent(now, key, sym, day, sim_add, ref_raw, "WAIT_BASE_FINAL", reason)
                if changed:
                    self.ledger.log(now, "HOLD_ADD_WAIT_BASE", cycle=key, symbol=sym,
                                    reason=reason, sim_add_shares=sim_add)
                    self.ledger.db.commit()
                continue
            # Case B: tranche-1 is final -> manual lock check first, never auto-unlock.
            if sym in locked_symbols or key in locks:
                report["blocked"].append(f"{sym}: MANUAL_INTERVENTION")
                if intent and intent["state"] == "WAIT_BASE_FINAL":
                    self._set_add_intent(now, key, sym, day, sim_add, ref_raw, "WAIT_BASE_FINAL", "MANUAL_INTERVENTION")
                    self.ledger.db.commit()
                continue
            # Require actual strategy tranche-1 fill (manual/external holdings cannot substitute).
            base_filled = sum(int(p["filled"] or 0) for p in base_parents if p["is_final"])
            if base_filled <= 0 or int(cyc["owned"]) <= 0:
                self._set_add_intent(now, key, sym, day, sim_add, ref_raw, "TERMINATED", "SKIP_NO_BASE_POSITION")
                self.ledger.db.execute("update live_cycle set add_done=1 where cycle_key=?", (key,))
                report["blocked"].append(f"{sym}: ADD_SKIP_NO_BASE_POSITION")
                self.ledger.log(now, "SKIP_ADD", cycle=key, reason="SKIP_NO_BASE_POSITION", shares=0)
                self.ledger.db.commit()
                continue
            if not SYMBOL.fullmatch(str(sym)) or sym in busy:
                continue
            # Section 4.1: independent tranche-2 cap; tranche-1 shortfall is never carried over.
            add_committed = sum(int(p["filled"] if p["is_final"] else p["shares"])
                                for p in parents if p["side"] == "BUY" and int(p.get("attempt") or 0) >= 1)
            tranche2_auth = max(0, lots(sim_add * dec(cyc["k"]), unit) - add_committed)
            open_buy_shares = sum(int(p["shares"]) - int(p["filled"] or 0)
                                  for p in parents if p["side"] == "BUY" and not p["is_final"])
            cycle_gap = max(0, lots(int(view["remaining"]) * dec(cyc["k"]), unit)
                            - int(cyc["owned"]) - open_buy_shares)
            delta = min(tranche2_auth, cycle_gap)
            if delta < unit:
                self._set_add_intent(now, key, sym, day, sim_add, ref_raw, "TERMINATED", "BELOW_UNIT")
                self.ledger.db.execute("update live_cycle set add_done=1 where cycle_key=?", (key,))
                self.ledger.db.commit()
                continue
            if not ref_raw:
                report["blocked"].append(f"{sym}: NO_SIM_FILL")
                continue
            ref = dec(ref_raw)
            per_share = ref * dec(cfg["max_buy_ratio"]) * (1 + dec(cfg["fee_rate"]))
            single_cap = capital * dec(cfg["single_cap_ratio"])
            budget = min(single_cap - int(cyc["owned"]) * per_share,
                         capital * dec(cfg["daily_buy_ratio"]) - spent, cash)
            fit = lots(int(budget / per_share), unit) if budget > 0 else 0
            reason = None
            if count >= int(cfg["max_daily_buys"]):
                reason = "FUSE_DAILY_COUNT"
            elif fit < delta:
                if (int(cyc["owned"]) + delta) * per_share > single_cap:
                    reason = "FUSE_SINGLE_CAP"
                elif fit <= 0:
                    reason = "NO_CASH"
                else:
                    delta = fit
            if reason:
                report["blocked"].append(f"{sym}: ADD_{reason}")
                self._set_add_intent(now, key, sym, day, sim_add, ref_raw, "BLOCKED", reason)
                self.ledger.log(now, "SKIP_ADD", cycle=key, reason=reason, shares=delta)
                self.ledger.db.commit()
                continue
            msg = self._order(now, cyc, "OPEN_BUY", delta, ref, 1)
            self._set_add_intent(now, key, sym, day, sim_add, ref_raw, "EMITTED", None)
            self._emit(now, cyc, msg, 1)
            report["emitted"].append(msg["client_order_id"])
            busy.add(sym)
            count += 1
            spent += dec(msg["target_amount_cny"])
            cash -= dec(msg["target_amount_cny"])

    def _buys(self, now, day, views, cycles, busy, basis, snap, report, *, locked_symbols=()):
        cfg = self.cfg
        unit = cfg["trade_unit"]
        capital = dec(basis["capital"])
        if capital <= 0:
            report["blocked"].append("NO_CAPITAL")
            return
        k = capital / dec(cfg["sim_capital_cny"])
        count, spent = self.ledger.day_buys(day)
        skipped = self.ledger.skipped()
        reserved = sum((dec(p["amount"]) for p in self.ledger.open_parents() if p["side"] == "BUY" and p["amount"]),
                       D(0))
        cash = dec(snap.get("cash_available") or "0") - reserved
        if (in_session(now, "BUY") - now).total_seconds() < MIN_VALIDITY_SECONDS:
            return
        for key, view in sorted(views.items(), key=lambda kv: kv[1].get("opened_at") or ""):
            if view["status"] != "OPEN" or view["remaining"] <= 0 or key in cycles:
                continue
            if key in skipped or view.get("sys_risk_at_open"):
                continue   # opened under the RED light: never followed, not even after it clears
            try:
                opened = clock(view["opened_at"])
            except (ValueError, TypeError):
                report["blocked"].append(f"{view['symbol']}: BAD_OPENED_AT")
                continue
            if opened < self.live_start or opened.date().isoformat() != day:
                continue   # D6: only cycles opened after going live; a missed day is not chased
            sym = view["symbol"]
            if sym in locked_symbols:
                report["blocked"].append(f"{sym}: MANUAL_INTERVENTION")
                continue
            if not SYMBOL.fullmatch(str(sym)) or sym in busy:
                report["blocked"].append(f"{sym}: BUSY")
                continue
            if view["initial"] <= 0 or not view["buy_price"]:
                report["blocked"].append(f"{sym}: NO_SIM_FILL")
                continue
            if view.get("has_multi_tranche"):
                # Scenario 5: never merge tranche-1 and tranche-2 into a single initial buy on late sync.
                self.ledger.db.execute(
                    "insert or ignore into skipped_cycle values(?,?,?,?)",
                    (key, sym, "MULTI_TRANCHE_SYNC_BLOCKED", now.isoformat()),
                )
                report["blocked"].append(f"{sym}: MULTI_TRANCHE_SYNC_BLOCKED")
                self.ledger.log(now, "SKIP_BUY", cycle=key, reason="MULTI_TRANCHE_SYNC_BLOCKED", shares=0)
                self.ledger.db.commit()
                continue
            base_sim = min(int(view.get("tranche1_shares") or view["initial"]), int(view["remaining"]))
            shares = lots(base_sim * k, unit)
            ref = dec(view["buy_price"])
            cap_price = view.get("entry_cap_price")
            valid_until = view.get("entry_valid_until")
            if cap_price is not None:
                # D3b: verify remaining authorization validity and current ask1 against frozen cap.
                if valid_until:
                    eff_exp = min(now + timedelta(seconds=int(cfg["validity_seconds"])),
                                  in_session(now, "BUY"), clock(valid_until))
                    if (eff_exp - now).total_seconds() < MIN_VALIDITY_SECONDS:
                        self.ledger.db.execute(
                            "insert or ignore into skipped_cycle values(?,?,?,?)",
                            (key, sym, "ENTRY_AUTH_EXPIRED", now.isoformat()),
                        )
                        report["blocked"].append(f"{sym}: ENTRY_AUTH_EXPIRED")
                        self.ledger.log(now, "SKIP_BUY", cycle=key, reason="ENTRY_AUTH_EXPIRED", shares=0)
                        self.ledger.db.commit()
                        continue
                cap_dec = dec(cap_price)
                ask_raw = view.get("current_ask1_cny")
                if ref > cap_dec or (ask_raw and dec(ask_raw) > cap_dec):
                    report["blocked"].append(f"{sym}: ASK_ABOVE_ENTRY_CAP")
                    self.ledger.log(now, "SKIP_BUY", cycle=key, reason="ASK_ABOVE_ENTRY_CAP",
                                    ref_price=str(ref), cap_price=str(cap_dec),
                                    ask1_cny=str(ask_raw) if ask_raw else None)
                    self.ledger.db.commit()
                    continue
                eff_max_px = min(ref * dec(cfg["max_buy_ratio"]), cap_dec)
            else:
                eff_max_px = ref * dec(cfg["max_buy_ratio"])
            per_share = eff_max_px * (1 + dec(cfg["fee_rate"]))
            single_cap = capital * dec(cfg["single_cap_ratio"])
            budget = min(single_cap, capital * dec(cfg["daily_buy_ratio"]) - spent, cash)
            fit = lots(int(budget / per_share), unit) if budget > 0 else 0
            reason = None
            if count >= int(cfg["max_daily_buys"]):
                reason = "FUSE_DAILY_COUNT"
            elif shares <= 0:
                reason = "BELOW_UNIT"
            elif fit < shares:
                if shares * per_share > single_cap:
                    reason = "FUSE_SINGLE_CAP"   # the strategy never exceeds 25%: a fault, never trimmed
                elif fit <= 0:
                    reason = "NO_CASH"
                else:
                    shares = fit                 # cash or daily fuse: buy what fits
            if reason:
                report["blocked"].append(f"{sym}: {reason}")
                self.ledger.log(now, "SKIP_BUY", cycle=key, reason=reason, shares=shares)
                self.ledger.db.commit()
                continue
            release = view.get("sellable_from")
            if not release or release < day or self._holiday(release):
                release = self._trading_day(day, 1)
            self.ledger.db.execute(
                "insert into live_cycle(cycle_key,symbol,opened_at,sim_initial,k,owned,buy_done,created_at,sellable_from)"
                " values(?,?,?,?,?,0,0,?,?)",
                (key, sym, view["opened_at"], view["initial"], str(k), now.isoformat(), release))
            cyc = dict(cycle_key=key, symbol=sym)
            msg = self._order(now, cyc, "OPEN_BUY", shares, ref, 0,
                              cap_price=cap_price, valid_until=valid_until)
            self._emit(now, cyc, msg, 0)
            report["emitted"].append(msg["client_order_id"])
            busy.add(sym)
            count += 1
            spent += dec(msg["target_amount_cny"])
            cash -= dec(msg["target_amount_cny"])

    def _publish_server_status(self, report):
        """status/live_follow.json in the SFTP scope so the Windows console can show the server side."""
        try:
            doc = _server_status(report, self.cfg, len(self.ledger.open_parents()))
            self._atomic_write("status", "live_follow.json", json.dumps(doc, ensure_ascii=False).encode("utf-8"))
        except OSError:
            pass

    def _write_status(self, report):
        self._publish_server_status(report)
        path = self.cfg.get("status_path")
        if not path:
            return
        doc = dict(report)
        doc["open_parents"] = len(self.ledger.open_parents())
        doc["cycles"] = [dict(cycle=c["cycle_key"], symbol=c["symbol"], owned=c["owned"], k=c["k"])
                         for c in self.ledger.cycles().values() if c["owned"] > 0]
        tmp = Path(str(path) + ".tmp")
        tmp.write_text(json.dumps(doc, ensure_ascii=False, default=str), encoding="utf-8")
        os.replace(tmp, path)


def _server_status(report, cfg, open_parents):
    blocked = list(report.get("blocked") or [])
    mode = cfg.get("trigger_boundary")
    can_buy = not blocked and mode == "full_auto"
    return dict(at=report["at"], trigger_boundary=mode, live_start_at=cfg.get("live_start_at"),
                can_trade=can_buy, blocked=blocked, link=(report.get("link") or {}).get("state"),
                capital=(report.get("basis") or {}).get("capital"), emitted=len(report.get("emitted") or []),
                cancels=len(report.get("cancels") or []), open_parents=open_parents,
                manual_locks=list(report.get("manual_locks") or []),
                sys_risk={k: (report.get("sys_risk") or {}).get(k) for k in ("state", "valid", "reason", "trigger",
                                                                               "lit_at")})


def load_config(path):
    cfg = load(Path(path).read_bytes())
    proto_scope(cfg)
    require(cfg["trigger_boundary"] in ("dry_run", "full_auto"), "trigger boundary must be dry_run or full_auto")
    clock(cfg["live_start_at"])
    require(0 < int(cfg.get("validity_seconds", 30)) <= 30, "invalid validity")
    require(D(0) < dec(cfg.get("capital_ratio", "1.0")) <= 1, "invalid capital ratio")
    return cfg


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--interval", type=float, default=1.0)
    args = parser.parse_args()
    cfg = load_config(args.config)
    store = RedisSnapshotStore(url=cfg.get("redis_url"), prefix=cfg.get("redis_prefix", "stock-v4:prod:"))
    ledger = LiveLedger(cfg["live_ledger"])
    follower = LiveFollower(cfg, store, ledger)
    follower.republish_unsent()
    try:
        while True:
            try:
                report = follower.run_pass()
                if report["emitted"] or report["cancels"]:
                    print(json.dumps(dict(at=report["at"], emitted=report["emitted"], cancels=report["cancels"]),
                                     ensure_ascii=False), flush=True)
            except Exception as exc:   # keep looping; the next pass re-reads durable state
                ledger.db.rollback()
                print("LIVE_FOLLOW_ERROR", type(exc).__name__, str(exc)[:200], flush=True)
            if args.once:
                break
            time.sleep(args.interval)
    finally:
        ledger.close()


if __name__ == "__main__":
    main()
