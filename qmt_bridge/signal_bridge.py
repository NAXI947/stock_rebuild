"""Executor-side signal bridge: Hermes target book (Redis) -> order() instructions (SFTP pending).

The bridge is the one NEW component that closes the "full-auto" loop. It is deliberately
small and deterministic:

  1. Subscribe to the executor Redis ``snap:hermes:*`` keys (target positions + board).
  2. Load the authoritative QMT *actual* positions (snapshot echoed back from Windows).
  3. Diff target vs actual per symbol -> BUY / REDUCE / EXIT instructions.
  4. Guard every symbol with a full-direction in-flight lock + snapshot TTL so the
     asynchronous SFTP round-trip can never cause a double-buy or over-sell.
  5. Emit standard ``order()`` messages (the SAME contract ``local.py`` already consumes)
     into the production SFTP ``pending`` queue.

Design principle: "rather miss an order than place a wrong one". When the actual-position
basis is stale or a symbol is locked, the bridge emits nothing for that symbol.
"""
import argparse
import json
import re
import sqlite3
import time
from datetime import datetime, timedelta, time as wall_time
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

from .protocol import SYMBOL, clock, decimal, dump, integer, load, require, scope as proto_scope, token, validate
from .transport import LocalFiles

# Hermes target-position states that participate in the diff.
OPEN = "OPEN"
CLOSED = "CLOSED"
CANCELLED = "CANCELLED"

# Hermes order action -> our order() action_type.
#
# Semantic contract (aligned with native_runner, which must execute the explicit
# quantity and NEVER infer it from a sell ratio):
#   OPEN_BUY  : buy up to ``target_shares`` (target position - current holding).
#   REDUCE_TO : sell the excess so the holding lands exactly at ``target_shares``
#               (qty = held - target). "REDUCE_TO" is unambiguous — the old name
#               "REDUCE_HALF" wrongly implied a 50% haircut that the diff never
#               actually computed.
#   CLOSE_ALL : sell the entire remaining holding (qty = held).
_BUY = "OPEN_BUY"
_REDUCE = "REDUCE_TO"
_EXIT = "CLOSE_ALL"

# Legacy alias kept for any in-flight config/logs that still reference the old
# enum; new emitters must use REDUCE_TO.
_LEGACY_REDUCE_HALF = "REDUCE_HALF"

# Trigger boundary switch (dry_run never emits real instructions).
DRY_RUN = "dry_run"
SEMI_AUTO = "semi_auto"
FULL_AUTO = "full_auto"

_HB_RE = re.compile(r"hb_([0-9]+)\.json$", re.ASCII)


class RedisSnapshotStore:
    """Thin, injectable read-only view over the Hermes Redis snapshots.

    The real implementation uses ``redis-py``; tests inject a plain dict so the
    diff/lock/TTL logic is exercised without a live Redis.
    """

    def __init__(self, url=None, prefix="stock-v4:prod:"):
        self.prefix = prefix
        self._r = None
        if url:
            import redis  # defer import so tests need no redis
            self._r = redis.from_url(url, decode_responses=True)

    def get_json(self, name):
        key = self.prefix + name
        if self._r is not None:
            raw = self._r.get(key)
            return json.loads(raw) if raw else None
        return None

    def target_positions(self):
        doc = self.get_json("snap:hermes:cycle_positions")
        return doc or {}

    def board(self):
        doc = self.get_json("snap:hermes:penetration_board")
        return doc or {}

    def revision(self):
        raw = self.get_json("snap:hermes:account_revision")
        return int(raw) if raw is not None else None


def parse_targets(cycle_doc):
    """Extract per-symbol target state from a ``cycle_positions`` document.

    Returns ``{symbol: {"status": OPEN|CLOSED|CANCELLED, "remaining": int, "etf": str}}``.
    Only ``OPEN`` positions represent a target holding; CLOSED/CANCELLED are ignored
    (they carry no target quantity).
    """
    require(isinstance(cycle_doc, dict), "invalid cycle document")
    targets = {}
    for p in cycle_doc.get("positions", []):
        symbol = p.get("etf")
        if not symbol or not SYMBOL.fullmatch(symbol):
            continue
        status = p.get("status")
        if status == OPEN:
            lots = p.get("book", {}).get("lots", [])
            remaining = sum(integer(l.get("remaining", 0)) for l in lots if isinstance(l, dict))
            # An OPEN position with zero remaining is effectively closed; skip it.
            if remaining <= 0:
                continue
            targets[symbol] = dict(status=OPEN, remaining=remaining, etf=symbol)
    return targets


class BridgeLedger:
    """Durable bridge state: in-flight locks, last-known targets, and emitted orders.

    Persists across restarts so a crash mid-round-trip cannot re-emit a duplicate order.
    """

    SCHEMA = """
    create table if not exists bridge_meta(id integer primary key check(id=1), mode text, updated_at text);
    create table if not exists bridge_lock(symbol text primary key,
        lock_kind text not null, since text not null, last_terminal_at text, last_snapshot_at text);
    create table if not exists bridge_target(symbol text primary key,
        remaining integer not null, updated_at text not null);
    create table if not exists bridge_emitted(order_id text primary key,
        symbol text not null, action text not null, emitted_at text not null);
    create table if not exists bridge_receipt(name text primary key,
        client_order_id text not null, symbol text not null, status text not null,
        is_final integer not null, reported_at text not null, processed_at text not null);
    create table if not exists bridge_attempt(day text not null, symbol text not null,
        attempt integer not null default 0, primary key(day, symbol));
    """

    def __init__(self, path):
        self.path = Path(path)
        self.db = sqlite3.connect(str(self.path))
        self.db.executescript(self.SCHEMA)
        self.db.commit()

    def close(self):
        try:
            self.db.close()
        except Exception:
            pass

    def __del__(self):
        try:
            self.db.close()
        except Exception:
            pass

    def mode(self):
        row = self.db.execute("select mode from bridge_meta where id=1").fetchone()
        return row[0] if row else None

    def set_mode(self, mode):
        self.db.execute("insert or replace into bridge_meta values(1,?,?)",
                        (mode, datetime.now().astimezone().isoformat()))
        self.db.commit()

    def lock(self, symbol, kind):
        self.db.execute(
            "insert or replace into bridge_lock(symbol,lock_kind,since,last_terminal_at,last_snapshot_at)"
            " values(?,?,?,NULL,NULL)", (symbol, kind, datetime.now().astimezone().isoformat()))
        self.db.commit()

    def unlock(self, symbol):
        self.db.execute("delete from bridge_lock where symbol=?", (symbol,))
        self.db.commit()

    def lock_state(self, symbol):
        row = self.db.execute(
            "select lock_kind,since,last_terminal_at,last_snapshot_at from bridge_lock where symbol=?",
            (symbol,)).fetchone()
        return row

    def record_terminal(self, symbol, terminal_at):
        self.db.execute("update bridge_lock set last_terminal_at=? where symbol=?",
                        (terminal_at, symbol))
        self.db.commit()

    def record_snapshot(self, symbol, snapshot_at):
        self.db.execute("update bridge_lock set last_snapshot_at=? where symbol=?",
                        (snapshot_at, symbol))
        self.db.commit()

    def emitted(self, order_id):
        return self.db.execute("select 1 from bridge_emitted where order_id=?", (order_id,)).fetchone() is not None

    def mark_emitted(self, order_id, symbol, action):
        self.db.execute("insert or ignore into bridge_emitted values(?,?,?,?)",
                        (order_id, symbol, action, datetime.now().astimezone().isoformat()))
        self.db.commit()

    def attempt(self, day, symbol):
        row = self.db.execute(
            "select attempt from bridge_attempt where day=? and symbol=?", (day, symbol)).fetchone()
        return row[0] if row else 0

    def bump_attempt(self, day, symbol):
        self.db.execute(
            "insert into bridge_attempt(day, symbol, attempt) values(?,?,1)"
            " on conflict(day, symbol) do update set attempt=bridge_attempt.attempt+1",
            (day, symbol))
        self.db.commit()
        return self.attempt(day, symbol)

    def receipt_seen(self, name):
        return self.db.execute("select 1 from bridge_receipt where name=?", (name,)).fetchone() is not None

    def record_receipt(self, name, client_order_id, symbol, status, is_final, reported_at):
        self.db.execute(
            "insert or ignore into bridge_receipt values(?,?,?,?,?,?,?)",
            (name, client_order_id, symbol, status, int(bool(is_final)), reported_at,
             datetime.now().astimezone().isoformat()))
        self.db.commit()

    def locked_symbols(self):
        return [r[0] for r in self.db.execute("select symbol from bridge_lock").fetchall()]


def _order_id(symbol, action, day, target_shares, attempt=0):
    """Deterministic-per-attempt client_order_id.

    The identity is ``day|symbol|action|target|attempt``. The first four fields
    keep re-passes idempotent WITHIN one attempt (a crash/restart re-emits the
    same id and the emitted ledger de-dupes it), while the trailing ``attempt``
    counter breaks idempotency ACROSS attempts: if a terminal state (CANCELLED /
    REJECTED / EXPIRED) leaves the position short of target, the next diff gets a
    fresh ``attempt`` and therefore a fresh id, so the order can be retried instead
    of being silently swallowed by ``insert or ignore``.

    native_runner's SQLite ledger keys on ``client_order_id`` (parents.id), so the
    contract is: same id -> never re-execute; different id -> a new, independently
    tracked order.
    """
    import hashlib
    seed = f"{day}|{symbol}|{action}|{target_shares}|{attempt}".encode()
    return token("br-" + hashlib.sha256(seed).hexdigest()[:16])


def _session_boundary(now, side):
    """Return the active trading session cutoff time for ``side``, or None if closed."""
    t = now.time()
    if wall_time(9, 30) <= t < wall_time(11, 30):
        return wall_time(11, 30)
    cutoff = wall_time(14, 55) if side == "BUY" else wall_time(14, 56, 30)
    if wall_time(13, 0) <= t < cutoff:
        return cutoff
    return None



def split_actual_positions(actual_map, allowed_etfs, total_asset=None):
    """Isolate non-strategy holdings (read-only) from strategy holdings and asset base.

    Non-strategy holdings (symbols outside ``allowed_etfs``) never participate in
    strategy diffing and their market value is subtracted from ``total_asset`` so
    ``position_pct_of_asset`` sizing only sees the strategy-available asset base.
    """
    allowed = set(allowed_etfs)
    strategy_actual = {}
    non_strategy_actual = {}
    non_strategy_mv = Decimal("0")
    for sym, pos in (actual_map or {}).items():
        if sym in allowed:
            strategy_actual[sym] = pos
        else:
            if pos.get("total_shares", 0) > 0:
                non_strategy_actual[sym] = pos
                mv = pos.get("market_value")
                if mv not in (None, ""):
                    non_strategy_mv += decimal(str(mv))
    strategy_asset_base = None
    if total_asset not in (None, ""):
        base = max(Decimal("0"), decimal(str(total_asset)) - non_strategy_mv)
        s = format(base, "f")
        strategy_asset_base = "0" if base == 0 else (s.rstrip("0").rstrip(".") if "." in s else s)
    non_mv_s = format(non_strategy_mv, "f")
    non_mv_str = "0" if non_strategy_mv == 0 else (non_mv_s.rstrip("0").rstrip(".") if "." in non_mv_s else non_mv_s)
    return strategy_actual, non_strategy_actual, non_mv_str, strategy_asset_base


def _scaled_target(cfg, symbol, raw_target_shares, ref_price, *, total_asset=None):
    """Clamp a Hermes simulated target down to a live-tradeable share count.

    When ``position_pct_of_asset`` is configured and a live ``total_asset`` is
    available from QMT, the target value is ``total_asset * position_pct_of_asset``
    (still bounded above by ``max_position_cny``). Otherwise falls back to
    ``raw_target_shares * live_scale_ratio`` capped by ``max_position_cny``.
    Always rounds DOWN to ``trade_unit`` (100 shares).
    """
    pct = cfg.get("position_pct_of_asset")
    if pct is not None and total_asset is not None and ref_price is not None:
        pct_val = float(pct)
        require(0 < pct_val <= 1.0, "position_pct_of_asset must be in (0, 1]")
        asset_val = float(decimal(str(total_asset), True))
        price = float(ref_price)
        if price > 0:
            target_cny = asset_val * pct_val
            cap = cfg.get("max_position_cny")
            if cap is not None:
                cap_val = float(cap)
                require(cap_val > 0, "max_position_cny must be positive")
                target_cny = min(target_cny, cap_val)
            unit = integer(cfg.get("trade_unit", 100), 1)
            return int((target_cny / price) // unit) * unit
    scale = float(cfg.get("live_scale_ratio", 1.0))
    require(scale > 0, "live_scale_ratio must be positive")
    scaled = raw_target_shares * scale
    cap = cfg.get("max_position_cny")
    if cap is not None and ref_price is not None:
        cap_val = float(cap)
        require(cap_val > 0, "max_position_cny must be positive")
        price = float(ref_price)
        if price > 0:
            scaled = min(scaled, cap_val / price)
    # Round DOWN to the trading unit (100 shares for ETFs).
    unit = integer(cfg.get("trade_unit", 100), 1)
    shares = int(scaled // unit) * unit
    return shares


def build_order(cfg, symbol, action_type, target_shares, cycle_doc, day, now, *,
                ref_price, attempt=None, position_version=None, cycle_id=None):
    """Assemble an ``order()`` message compatible with ``protocol.order``.

    Buy orders carry a target amount; sell orders carry a sell ratio. Prices are
    conservatively derived so the downstream ``local.py`` risk gates stay authoritative.
    """
    require(action_type in (_BUY, _REDUCE, _EXIT), "unknown action type")
    require(target_shares > 0, "non-positive target shares")
    att = integer(cfg.get("attempt", 0), 0) if attempt is None else integer(attempt, 0)
    ver = integer(cfg.get("position_version", 0)) if position_version is None else integer(position_version)
    cyc = token(cfg["cycle_id"] if cycle_id is None else cycle_id)
    ref_dec = decimal(str(ref_price), True)
    side = "BUY" if action_type == _BUY else "SELL"
    created = now.isoformat()
    raw_expire = now + timedelta(seconds=cfg["validity_seconds"])
    boundary = _session_boundary(now, side)
    if boundary is not None:
        cutoff_dt = datetime.combine(now.date(), boundary, tzinfo=now.tzinfo)
        expire_dt = min(raw_expire, cutoff_dt)
    else:
        expire_dt = raw_expire
    expire = expire_dt.isoformat()
    base = dict(
        schema_version="qmt_bridge_v2",
        environment=cfg["environment"],
        bridge_mode=cfg["bridge_mode"],
        account_alias=cfg["account_alias"],
        created_at=created,
        signal_at=created,
        expire_at=expire,
        trade_date=day,
        client_order_id=_order_id(symbol, action_type, day, target_shares, att),
        source_order_id="hermes:" + cycle_doc.get("metadata", {}).get("report_id", "report"),
        cycle_id=cyc,
        position_version=ver,
        symbol=symbol,
        reason_code=cfg.get("reason_code", "HERMES_AUTO"),
        side=side,
        target_shares=integer(target_shares, 1),
        limit_price=str(ref_dec),
        ref_price=str(ref_dec),
    )
    if action_type == _BUY:
        budget = decimal(str(cfg["budget_cny"]), True)
        if cfg.get("max_position_cny") is not None:
            budget = min(budget, decimal(str(cfg["max_position_cny"]), True))
        max_buy = str((ref_dec * Decimal("1.005")).quantize(Decimal("0.0001")))
        base.update(
            action_type=_BUY,
            urgency="NORMAL",
            sell_ratio=None,
            min_sell_price=None,
            limit_price=max_buy,
            max_buy_price=max_buy,
            target_amount_cny=str(budget),
        )
    else:
        # REDUCE_TO and CLOSE_ALL both sell an explicit quantity; there is no
        # implied ratio. ``sell_ratio`` is retained ONLY for the protocol schema
        # and is derived from the action for downstream validation, but the
        # authoritative signal is ``target_shares`` (the post-sale target for
        # REDUCE_TO, or 0 for CLOSE_ALL) — native_runner must act on the explicit
        # quantity, never on a percentage.
        ratio = "0.5" if action_type == _REDUCE else "1.0"
        min_sell = str((ref_dec * Decimal("0.995")).quantize(Decimal("0.0001")))
        base.update(
            action_type=action_type,
            urgency="NORMAL" if action_type == _REDUCE else "FORCE_EXIT",
            sell_ratio=ratio,
            limit_price=min_sell,
            min_sell_price=min_sell,
            max_buy_price=None,
            target_amount_cny=None,
        )
    base["bridge_emit"] = dict(
        bridge="signal_bridge",
        trigger_boundary=cfg.get("trigger_boundary", DRY_RUN),
        emitted_at=now.isoformat(),
    )
    return base


class SignalBridge:
    """Orchestrates one diff pass. Pure decision logic; I/O is injected."""

    def __init__(self, cfg, store, ledger, now_fn=None):
        self.cfg = cfg
        self.store = store
        self.ledger = ledger
        self.now_fn = now_fn or (lambda: datetime.now().astimezone())

    def now(self):
        return self.now_fn()

    def actual_snapshot(self):
        """Load QMT *actual* positions and metadata from the latest echoed snapshot.

        The authoritative source is the Windows-echoed snapshot file (path in cfg),
        which carries a ``snapshot_at`` timestamp. Returns (positions_map, snapshot_at, doc).
        """
        path = Path(self.cfg["actual_snapshot_path"])
        if not path.exists():
            return None, None, None
        doc = load(path.read_bytes())
        positions = {p["symbol"]: p for p in doc.get("positions", [])}
        snapshot_at = doc.get("snapshot_at") or doc.get("reported_at")
        return positions, snapshot_at, doc

    def actual_positions(self):
        positions, snapshot_at, _ = self.actual_snapshot()
        return positions, snapshot_at

    def snapshot_fresh(self, snapshot_at):
        """TTL guard: a stale actual snapshot means "position unknown" -> stop diffing."""
        if not snapshot_at:
            return False
        age = (self.now() - clock(snapshot_at)).total_seconds()
        return 0 <= age <= self.cfg["snapshot_ttl_seconds"]

    def _terminal_at_after_snapshot(self, lock_row, snapshot_at):
        """Unlock condition 2: a terminal receipt exists AND a newer snapshot was seen."""
        if lock_row is None or lock_row[2] is None or lock_row[3] is None:
            return False
        return clock(lock_row[3]) > clock(lock_row[2])

    def resolve_locks(self, snapshot_at):
        """Release full-direction locks once both unlock conditions hold."""
        for (symbol,) in self.ledger.db.execute("select symbol from bridge_lock").fetchall():
            row = self.ledger.lock_state(symbol)
            if row is not None and row[2] is not None and row[3] is not None \
                    and clock(row[3]) > clock(row[2]):
                self.ledger.unlock(symbol)

    def diff(self, targets, actual, day):
        """Produce (symbol, action_type, raw_delta) tuples for the diff.

        The delta here is the RAW simulated quantity (target remaining, or the
        excess to shed). Live scaling (``live_scale_ratio`` / ``max_position_cny``)
        is applied later in ``observe()`` once a reference price is known, because
        the money cap needs a price. Returns [] when anything is uncertain.
        """
        instructions = []
        for symbol, t in targets.items():
            if t["status"] != OPEN:
                continue
            held = actual.get(symbol, {}).get("total_shares", 0)
            target_remaining = t["remaining"]
            if held < target_remaining:
                instructions.append((symbol, _BUY, target_remaining - held))
            elif held > target_remaining:
                instructions.append((symbol, _REDUCE, held - target_remaining))
        # Actual holdings whose target is gone/CLOSED -> full exit.
        target_symbols = {s for s, t in targets.items() if t["status"] == OPEN}
        for symbol, pos in actual.items():
            if pos.get("total_shares", 0) > 0 and symbol not in target_symbols:
                instructions.append((symbol, _EXIT, pos["total_shares"]))
        return instructions

    def observe(self):
        """Pure read-only pass: compute the full decision WITHOUT any side effect.

        Returns a dict describing what was read, what was diffed, and what WOULD be
        emitted. This is the dry-run diagnostic surface: it exercises Redis read,
        position diff, lock and TTL checks, but never writes a queue or takes a lock.
        """
        return self._observe(self.actual_snapshot())

    def _observe(self, snap):
        now = self.now()
        day = now.date().isoformat()
        cycle_doc = self.store.target_positions()
        targets = parse_targets(cycle_doc) if cycle_doc else {}
        actual, snapshot_at, snap_doc = snap
        raw_total_asset = snap_doc.get("total_asset") if isinstance(snap_doc, dict) else None
        _, non_strategy_actual, non_strategy_mv, strategy_asset_base = split_actual_positions(
            actual or {}, self.cfg["allowed_etfs"], raw_total_asset
        )

        result = dict(
            at=now.isoformat(),
            day=day,
            trigger_boundary=self.cfg["trigger_boundary"],
            revision=self.store.revision(),
            targets={s: t["remaining"] for s, t in targets.items()},
            actual={s: p.get("total_shares", 0) for s, p in (actual or {}).items()},
            non_strategy_actual={s: p.get("total_shares", 0) for s, p in non_strategy_actual.items()},
            strategy_asset_base=strategy_asset_base,
            non_strategy_market_value=non_strategy_mv,
            snapshot_at=snapshot_at,
            snapshot_fresh=self.snapshot_fresh(snapshot_at),
            locks={s: r[0] for s, r in self._lock_map().items()},
            blocked=[],
            planned=[],
        )

        if self.cfg["trigger_boundary"] == DRY_RUN:
            result["blocked"].append("DRY_RUN: no real order emitted")
            return result
        if not result["snapshot_fresh"]:
            result["blocked"].append("STALE_SNAPSHOT: position basis unknown")
            return result
        if self.cfg.get("enforce_trading_hours") and self.cfg.get("trading_days") and day not in self.cfg["trading_days"]:
            result["blocked"].append("NON_TRADING_DAY")
            return result

        pos_versions = snap_doc.get("position_versions") if isinstance(snap_doc, dict) else None
        pos_cycles = snap_doc.get("position_cycles") if isinstance(snap_doc, dict) else None
        total_asset = strategy_asset_base
        unit = integer(self.cfg.get("trade_unit", 100), 1)
        actual_map = actual or {}
        open_targets = {s: t for s, t in targets.items() if t["status"] == OPEN}
        candidates = []

        # Scale simulated targets to live quantities BEFORE diffing against actual
        # holdings so capped holdings never trigger infinite re-buys or wrong-way diffs.
        for symbol, t in open_targets.items():
            if self.ledger.lock_state(symbol) is not None:
                result["blocked"].append(f"{symbol}: INFLIGHT_LOCK")
                continue
            if symbol not in self.cfg["allowed_etfs"]:
                result["blocked"].append(f"{symbol}: NOT_IN_WHITELIST")
                continue
            held = actual_map.get(symbol, {}).get("total_shares", 0)
            ref_price = self._ref_price(symbol, actual_map, cycle_doc, snap_doc=snap_doc, side="BUY")
            if ref_price is None:
                result["blocked"].append(f"{symbol}: NO_REF_PRICE")
                continue
            live_target = _scaled_target(self.cfg, symbol, t["remaining"], ref_price, total_asset=total_asset)
            if live_target <= 0:
                if held <= 0:
                    result["blocked"].append(f"{symbol}: BELOW_LIVE_UNIT (scaled target 0)")
                    continue
                sell_ref = self._ref_price(symbol, actual_map, cycle_doc, snap_doc=snap_doc, side="SELL") or ref_price
                candidates.append((symbol, _EXIT, held, sell_ref))
            elif held < live_target:
                if held > 0 and not self.cfg.get("allow_scale_in", False):
                    result["blocked"].append(f"{symbol}: ALREADY_HOLDING")
                    continue
                delta = ((live_target - held) // unit) * unit
                if delta <= 0:
                    result["blocked"].append(f"{symbol}: BELOW_LIVE_UNIT (delta < unit)")
                    continue
                candidates.append((symbol, _BUY, delta, ref_price))
            elif held > live_target:
                delta = ((held - live_target) // unit) * unit
                if delta <= 0:
                    result["blocked"].append(f"{symbol}: BELOW_LIVE_UNIT (delta < unit)")
                    continue
                sell_ref = self._ref_price(symbol, actual_map, cycle_doc, snap_doc=snap_doc, side="SELL") or ref_price
                candidates.append((symbol, _REDUCE, delta, sell_ref))

        for symbol, pos in actual_map.items():
            held = pos.get("total_shares", 0)
            if held <= 0 or symbol in open_targets:
                continue
            if self.ledger.lock_state(symbol) is not None:
                result["blocked"].append(f"{symbol}: INFLIGHT_LOCK")
                continue
            if symbol not in self.cfg["allowed_etfs"]:
                result["blocked"].append(f"{symbol}: NOT_IN_WHITELIST")
                continue
            ref_price = self._ref_price(symbol, actual_map, cycle_doc, snap_doc=snap_doc, side="SELL")
            if ref_price is None:
                result["blocked"].append(f"{symbol}: NO_REF_PRICE")
                continue
            candidates.append((symbol, _EXIT, held, ref_price))

        expected_scope = proto_scope(self.cfg)
        for symbol, action, shares, ref_price in candidates:
            side = "BUY" if action == _BUY else "SELL"
            if side == "SELL":
                pos = actual_map.get(symbol, {})
                if "sellable_shares" in pos:
                    sellable = integer(pos["sellable_shares"], 0)
                    if sellable <= 0:
                        result["blocked"].append(f"{symbol}: WAIT_T1")
                        continue
                    if action == _REDUCE:
                        shares = (min(shares, sellable) // unit) * unit
                        if shares <= 0:
                            result["blocked"].append(f"{symbol}: WAIT_T1")
                            continue
            if self.cfg.get("enforce_trading_hours") and _session_boundary(now, side) is None:
                result["blocked"].append(f"{symbol}: OUTSIDE_TRADING_SESSION")
                continue
            attempt = max(integer(self.cfg.get("attempt", 0), 0), self.ledger.attempt(day, symbol))
            if self.cfg.get("max_daily_attempts") is not None and attempt >= integer(self.cfg["max_daily_attempts"], 1):
                result["blocked"].append(f"{symbol}: MAX_DAILY_ATTEMPTS")
                continue
            ver = (integer(pos_versions.get(symbol, 0)) if isinstance(pos_versions, dict)
                   else integer(self.cfg.get("position_version", 0)))
            cyc = (pos_cycles.get(symbol, self.cfg["cycle_id"]) if isinstance(pos_cycles, dict)
                   else self.cfg["cycle_id"])
            order = build_order(
                self.cfg, symbol, action, shares, cycle_doc, day, now,
                ref_price=ref_price, attempt=attempt, position_version=ver, cycle_id=cyc,
            )
            if self.cfg.get("enforce_trading_hours"):
                try:
                    validate("pending", order, expected_scope)
                except ValueError as exc:
                    result["blocked"].append(f"{symbol}: INVALID_ORDER ({exc})")
                    continue
            if self.cfg["trigger_boundary"] == SEMI_AUTO and not self.cfg.get("operator_approve"):
                result["blocked"].append(f"{symbol}: SEMI_AUTO_WAITING_APPROVAL")
                continue
            if self.ledger.emitted(order["client_order_id"]):
                result["blocked"].append(f"{symbol}: ALREADY_EMITTED")
                continue
            result["planned"].append(dict(symbol=symbol, action=action, shares=shares, order=order))
        return result

    def ingest_receipts(self):
        """Consume receipts from the auto queue, archive them, and advance unlock/retry state."""
        qroot_raw = self.cfg.get("queue_root")
        if not qroot_raw:
            return []
        qroot = Path(qroot_raw)
        if not (qroot / "receipts").is_dir():
            return []
        (qroot / "receipts_archive").mkdir(parents=True, exist_ok=True)
        (qroot / "pending_archive").mkdir(parents=True, exist_ok=True)
        files = LocalFiles(qroot)
        expected_scope = proto_scope(self.cfg)
        processed = []
        for name in files.list("receipts"):
            raw = files.read("receipts", name)
            try:
                msg = load(raw)
                require(validate("receipts", msg, expected_scope) == name, "receipt filename mismatch")
            except (ValueError, KeyError, TypeError):
                if (qroot / "quarantine").is_dir():
                    files.quarantine("receipts", name)
                continue
            if not self.ledger.receipt_seen(name):
                self.ledger.record_receipt(
                    name, msg["client_order_id"], msg["symbol"],
                    msg["status"], int(bool(msg.get("is_final"))), msg["reported_at"],
                )
                if msg.get("event_type") == "ORDER_STATE" and msg.get("is_final") is True:
                    self.ledger.record_terminal(msg["symbol"], msg["reported_at"])
                    if msg.get("status") in ("CANCELLED", "REJECTED", "EXPIRED", "PARTIAL_CANCELLED"):
                        self.ledger.bump_attempt(msg["trade_date"], msg["symbol"])
            files.archive("receipts", name, raw)
            pending_name = f"{msg['client_order_id']}.json"
            if (qroot / "pending" / pending_name).is_file():
                try:
                    files.archive("pending", pending_name, files.read("pending", pending_name))
                except FileNotFoundError:
                    pass
            processed.append(msg)
        return processed

    def cleanup_heartbeats(self):
        """Archive older heartbeat files and bound heartbeat_archive growth."""
        qroot_raw = self.cfg.get("queue_root")
        if not qroot_raw:
            return 0
        qroot = Path(qroot_raw)
        hb_dir = qroot / "heartbeat"
        if not hb_dir.is_dir():
            return 0
        keep_active = integer(self.cfg.get("heartbeat_keep", 5), 1)
        keep_archive = integer(self.cfg.get("heartbeat_archive_keep", 200), 0)
        archive_dir = qroot / "heartbeat_archive"
        files = LocalFiles(qroot)

        def _hb_seq(name):
            m = _HB_RE.fullmatch(name)
            return int(m.group(1)) if m else -1

        active = sorted((n for n in files.list("heartbeat") if _HB_RE.fullmatch(n)), key=_hb_seq)
        moved = 0
        if len(active) > keep_active:
            archive_dir.mkdir(parents=True, exist_ok=True)
            for name in active[:-keep_active]:
                try:
                    raw = files.read("heartbeat", name)
                    files.archive("heartbeat", name, raw)
                    moved += 1
                except FileNotFoundError:
                    pass
        if archive_dir.is_dir():
            archived = sorted((n for n in files.list("heartbeat_archive") if _HB_RE.fullmatch(n)), key=_hb_seq)
            if len(archived) > keep_archive:
                excess = archived if keep_archive == 0 else archived[:-keep_archive]
                for name in excess:
                    try:
                        (archive_dir / name).unlink()
                    except FileNotFoundError:
                        pass
        return moved

    def run_pass(self):
        """One full pass with side effects: ingest receipts, unlock, emit orders, lock symbols.

        Returns list of emitted orders. dry_run returns [] (no side effects).
        """
        self.ingest_receipts()
        self.cleanup_heartbeats()
        snap = self.actual_snapshot()
        _, snapshot_at, _ = snap
        if self.snapshot_fresh(snapshot_at):
            for sym in self.ledger.locked_symbols():
                self.ledger.record_snapshot(sym, snapshot_at)
            self.resolve_locks(snapshot_at)
        obs = self._observe(snap)
        if obs["trigger_boundary"] == DRY_RUN or not obs["snapshot_fresh"]:
            return []
        expected_scope = proto_scope(self.cfg)
        emitted = []
        for plan in obs["planned"]:
            order = plan["order"]
            if self.cfg.get("enforce_trading_hours"):
                validate("pending", order, expected_scope)
            if not self.ledger.emitted(order["client_order_id"]):
                self.ledger.mark_emitted(order["client_order_id"], plan["symbol"], plan["action"])
                self.ledger.lock(plan["symbol"], "full")
                self._publish_order(order)
                emitted.append(order)
        return emitted

    def _lock_map(self):
        return {s: r for s, r in
                (self.ledger.db.execute("select symbol,lock_kind from bridge_lock").fetchall())}

    def _publish_order(self, order):
        """Atomically write an order into the production SFTP pending queue.

        Uses write-temp-then-rename so the Windows poller never reads a half-written
        JSON file. The order payload carries a ``bridge_emit`` marker identifying the
        producing bridge and its trigger boundary.
        """
        queue_root = Path(self.cfg["queue_root"])
        pending = queue_root / "pending"
        pending.mkdir(parents=True, exist_ok=True)
        name = order["client_order_id"] + ".json"
        raw = dump(order)
        fd, temp = None, None
        import os
        import tempfile as _tf
        fd, temp = _tf.mkstemp(prefix=".tmp.", dir=str(pending))
        try:
            with os.fdopen(fd, "wb") as fp:
                fp.write(raw)
                fp.flush()
                os.fsync(fp.fileno())
            os.replace(temp, str(pending / name))
        finally:
            if temp and os.path.exists(temp):
                try:
                    os.unlink(temp)
                except OSError:
                    pass

    def _ref_price(self, symbol, actual, cycle_doc, *, snap_doc=None, side=None):
        """Best-effort reference price: live QMT quote -> actual MV -> cycle fill.

        The downstream risk gates re-price against the live book, so this seeds
        limit/max/min fields and live target sizing as accurately as possible.
        """
        if isinstance(snap_doc, dict) and isinstance(snap_doc.get("quotes"), dict):
            q = snap_doc["quotes"].get(symbol)
            if isinstance(q, dict) and q.get("tradeable") is True:
                fresh = True
                if q.get("at"):
                    try:
                        age = (self.now() - clock(q["at"])).total_seconds()
                        fresh = 0 <= age <= self.cfg["snapshot_ttl_seconds"]
                    except (ValueError, TypeError):
                        fresh = False
                if fresh:
                    primary = "ask" if side == "BUY" else "bid"
                    fallback = "bid" if side == "BUY" else "ask"
                    raw_px = q.get(primary) or q.get(fallback)
                    if raw_px is not None:
                        try:
                            return str(decimal(str(raw_px), True))
                        except (ValueError, ArithmeticError):
                            pass
        pos = actual.get(symbol)
        if pos and pos.get("total_shares"):
            mv = pos.get("market_value")
            if mv:
                try:
                    return str((decimal(mv, True) / Decimal(pos["total_shares"])).quantize(Decimal("0.0001")))
                except (ValueError, ArithmeticError):
                    pass
        for p in cycle_doc.get("positions", []):
            if p.get("etf") == symbol and p.get("book", {}).get("fills"):
                f = p["book"]["fills"][-1]
                if f.get("price"):
                    return str(decimal(str(f["price"]), True))
        return None


def load_config(path):
    cfg = load(Path(path).read_bytes())
    require(cfg["trigger_boundary"] in (DRY_RUN, SEMI_AUTO, FULL_AUTO), "invalid trigger boundary")
    require(set(cfg["allowed_etfs"]) and all(SYMBOL.fullmatch(s) for s in cfg["allowed_etfs"]),
            "invalid allowed_etfs")
    require(0 < float(cfg["snapshot_ttl_seconds"]) <= 60, "invalid snapshot TTL")
    require(0 < float(cfg["validity_seconds"]) <= 30, "invalid validity window")
    if "live_scale_ratio" in cfg:
        require(float(cfg["live_scale_ratio"]) > 0, "live_scale_ratio must be positive")
    if "position_pct_of_asset" in cfg:
        require(0 < float(cfg["position_pct_of_asset"]) <= 1.0, "position_pct_of_asset must be in (0, 1]")
    if "max_position_cny" in cfg:
        require(float(cfg["max_position_cny"]) > 0, "max_position_cny must be positive")
    if "trade_unit" in cfg:
        require(integer(cfg["trade_unit"], 1) >= 100, "trade_unit must be >= 100")
    return cfg


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--once", action="store_true", help="run a single pass and exit")
    parser.add_argument("--observe", action="store_true", help="read-only diagnostic pass (no queue write, no lock)")
    parser.add_argument("--interval", type=float, default=3.0, help="poll interval seconds")
    args = parser.parse_args()
    cfg = load_config(args.config)
    store = RedisSnapshotStore(url=cfg.get("redis_url"), prefix=cfg.get("redis_prefix", "stock-v4:prod:"))
    ledger = BridgeLedger(cfg["bridge_ledger"])
    bridge = SignalBridge(cfg, store, ledger)
    try:
        while True:
            if args.observe:
                obs = bridge.observe()
                print(json.dumps(obs, ensure_ascii=False, indent=2), flush=True)
            else:
                emitted = bridge.run_pass()
                for order in emitted:
                    print("EMIT", order["client_order_id"], order["symbol"], order["action_type"],
                          json.dumps(order, ensure_ascii=False), flush=True)
            if args.once:
                break
            time.sleep(args.interval)
    finally:
        ledger.close()


if __name__ == "__main__":
    main()
