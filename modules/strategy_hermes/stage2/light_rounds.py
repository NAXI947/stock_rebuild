"""D5: Isolated OCTOP inter-round light observations (10:05 / 11:05 / 13:35 / 14:50).

Scheduled on OCTOP (visible in Web UI and switchable per model without code edits),
served by independent MCP tools (`stock_hermes_light_prepare/submit/status`) and
stored strictly in `native_light_round_jobs`.

Hard isolation guarantees:
- NEVER writes `round_tasks`, `events(kind='report')`, `rotation` or `cycles`.
- NEVER calls `account_v22.report`, trend-confirmation adds or formal 5-round counters.
- `14:50` is permanently `EXIT_SIGNAL_WATCH` (exit/risk signal observation only; buy
  authorization fields are rejected).
"""
from datetime import date, datetime, time, timedelta
import json
from uuid import UUID, uuid4

from ..ledger import encode, fingerprint
from ..simulator import CHINA, moment
from .opportunity_scan import latest_scan, trading_minutes_between
from .reference_runtime import runtime_calendar

LIGHT_SLOTS = ("10:05", "11:05", "13:35", "14:50")
NEXT_FORMAL_SLOT = {
    "10:05": "10:35",
    "11:05": "13:05",
    "13:35": "14:05",
    "14:50": None,
}
TERMINAL = {"READY", "RECORDED", "FAILED", "SKIPPED", "PAUSED"}
LIGHT_GRACE_MINUTES = 8
FORBIDDEN_AUTH_KEYS = frozenset(("buy_priority", "etf_choices", "order_action", "buy_authorized", "allocate"))


def slot_mode(slot):
    if slot not in LIGHT_SLOTS:
        raise ValueError("UNKNOWN_LIGHT_SLOT")
    return "EXIT_SIGNAL_WATCH" if slot == "14:50" else "INTER_ROUND_WATCH"


def planned_light_at(day, slot):
    if slot not in LIGHT_SLOTS:
        raise ValueError("UNKNOWN_LIGHT_SLOT")
    return datetime.combine(date.fromisoformat(day), time.fromisoformat(slot), tzinfo=CHINA)


def lead_minutes_to_next_formal(day, slot):
    """Continuous trading minutes to the next formal round (11:05 -> 13:05 = 30 min)."""
    nxt = NEXT_FORMAL_SLOT.get(slot)
    if nxt is None:
        return None
    nxt_dt = datetime.combine(date.fromisoformat(day), time.fromisoformat(nxt), tzinfo=CHINA)
    return float(trading_minutes_between(planned_light_at(day, slot), nxt_dt))


def _run_id(value):
    try:
        return str(UUID(str(value)))
    except (TypeError, ValueError):
        raise ValueError("LIGHT_RUN_NOT_FOUND") from None


def _decode(raw):
    if raw is None:
        return None
    return json.loads(raw) if isinstance(raw, (str, bytes)) else raw


def _validate_observations(mode, observations):
    if not isinstance(observations, list) or len(observations) > 60:
        raise ValueError("INVALID_LIGHT_OBSERVATIONS")
    cleaned = []
    for idx, row in enumerate(observations):
        if not isinstance(row, dict):
            raise ValueError(f"INVALID_LIGHT_ROW:{idx}")
        bad = FORBIDDEN_AUTH_KEYS.intersection(row.keys())
        if bad:
            raise ValueError(
                "LIGHT_EXIT_WATCH_CANNOT_AUTHORIZE_BUY"
                if mode == "EXIT_SIGNAL_WATCH"
                else "LIGHT_WATCH_CANNOT_AUTHORIZE_BUY"
            )
        sid = row.get("sector_id")
        if not isinstance(sid, str) or not sid.strip():
            raise ValueError(f"INVALID_LIGHT_SECTOR:{idx}")
        item = {
            "sector_id": sid.strip(),
            "signal_note": str(row.get("signal_note") or "")[:300],
            "has_tradeable_etf": row.get("has_tradeable_etf") if isinstance(row.get("has_tradeable_etf"), bool) else None,
            "watch_etf": str(row["watch_etf"])[:16] if isinstance(row.get("watch_etf"), str) and row["watch_etf"].strip() else None,
            "risk_flag": str(row.get("risk_flag") or "NONE")[:32],
        }
        cleaned.append(item)
    return cleaned


class LightRounds:
    def __init__(self, ledger, calendar, paused=lambda: False):
        self.ledger = ledger
        self.calendar = calendar
        self.paused = paused

    def clock(self, now=None):
        if now is not None and self.ledger.origin != "FROZEN":
            raise ValueError("explicit clock requires frozen inputs")
        return moment(now) if isinstance(now, str) else (now or datetime.now(CHINA)).astimezone(CHINA)

    def prepare(self, slot, now=None):
        mode = slot_mode(slot)
        if self.paused():
            return {"state": "PAUSED", "slot": slot, "mode": mode, "error": "RELEASE_PAUSED"}
        clock = self.clock(now)
        day = clock.date().isoformat()
        days = runtime_calendar(self.ledger, self.calendar, clock)
        if day not in days:
            return {"state": "SKIPPED", "trade_date": day, "slot": slot, "mode": mode, "reason": "NON_TRADING_DAY"}
        with self.ledger._connect() as conn:
            found = conn.execute(
                "SELECT run_id FROM native_light_round_jobs WHERE ns=%s AND trade_date=%s AND slot=%s",
                (self.ledger.ns, day, slot),
            ).fetchone()
        if found:
            return self.status(str(found[0]))
        planned = planned_light_at(day, slot)
        if not (planned <= clock < planned + timedelta(minutes=LIGHT_GRACE_MINUTES)):
            return {"state": "SKIPPED", "trade_date": day, "slot": slot, "mode": mode, "reason": "OUTSIDE_LIGHT_WINDOW"}
        run_id = str(uuid4())
        with self.ledger._connect() as conn, conn.transaction():
            row = conn.execute(
                """INSERT INTO native_light_round_jobs
                   (ns, run_id, trade_date, slot, mode, state, expires_at)
                   VALUES (%s,%s,%s,%s,%s,'QUEUED',clock_timestamp() + interval '5 minutes')
                   ON CONFLICT (ns, trade_date, slot) DO NOTHING
                   RETURNING run_id""",
                (self.ledger.ns, run_id, day, slot, mode),
            ).fetchone()
            if row is None:
                run_id = str(
                    conn.execute(
                        "SELECT run_id FROM native_light_round_jobs WHERE ns=%s AND trade_date=%s AND slot=%s",
                        (self.ledger.ns, day, slot),
                    ).fetchone()[0]
                )
        return self.status(run_id)

    def submit(self, run_id, observations):
        run_id = _run_id(run_id)
        if self.paused():
            return {"run_id": run_id, "state": "PAUSED", "error": "RELEASE_PAUSED"}
        with self.ledger._connect() as conn, conn.transaction():
            row = conn.execute(
                """SELECT trade_date, slot, mode, state, observation_hash, expires_at > clock_timestamp()
                   FROM native_light_round_jobs
                   WHERE ns=%s AND run_id=%s FOR UPDATE""",
                (self.ledger.ns, run_id),
            ).fetchone()
            if row is None:
                raise ValueError("LIGHT_RUN_NOT_FOUND")
            day, slot, mode, state, prev_hash, valid = row
            if state in ("QUEUED", "PREPARING"):
                raise ValueError("LIGHT_INPUTS_NOT_READY")
            cleaned = _validate_observations(mode, observations)
            digest = fingerprint(cleaned)
            if prev_hash and prev_hash != digest:
                raise ValueError("LIGHT_OBSERVATIONS_CONFLICT")
            if state == "READY" and valid:
                lead = lead_minutes_to_next_formal(day.isoformat(), slot)
                enriched = [
                    {
                        **item,
                        "lead_trading_minutes": lead,
                        "mode": mode,
                        "trade_authorized": False,
                    }
                    for item in cleaned
                ]
                conn.execute(
                    """UPDATE native_light_round_jobs
                       SET state='RECORDED', observations=%s, observation_hash=%s, updated_at=clock_timestamp()
                       WHERE ns=%s AND run_id=%s""",
                    (encode(enriched), digest, self.ledger.ns, run_id),
                )
        return self.status(run_id)

    def status(self, run_id):
        run_id = _run_id(run_id)
        with self.ledger._connect() as conn:
            row = conn.execute(
                """SELECT trade_date, slot, mode, state, expires_at, expires_at <= clock_timestamp(),
                          scan_id, context, observations, error_code
                   FROM native_light_round_jobs
                   WHERE ns=%s AND run_id=%s""",
                (self.ledger.ns, run_id),
            ).fetchone()
        if row is None:
            raise ValueError("LIGHT_RUN_NOT_FOUND")
        day, slot, mode, state, expires, expired, scan_id, ctx, obs, err = row
        if state in ("QUEUED", "PREPARING", "READY") and expired:
            state, err = "FAILED", "LIGHT_ROUND_DEADLINE"
        out = {
            "run_id": run_id,
            "trade_date": day.isoformat(),
            "slot": slot,
            "mode": mode,
            "state": state,
            "expires_at": expires.astimezone(CHINA).isoformat(),
            "scan_id": scan_id,
            "trade_authorized": False,
            "error": err,
        }
        if state == "READY":
            out["context"] = _decode(ctx)
        if state == "RECORDED":
            out["observations"] = _decode(obs) or []
        return out


def light_tick(light_queue):
    """Prepare one queued light round strictly from latest committed opportunity_scan."""
    ledger = light_queue.ledger
    if light_queue.paused():
        return {"state": "PAUSED"}
    with ledger._connect() as conn, conn.transaction():
        acquired, = conn.execute(
            "SELECT pg_try_advisory_lock(hashtextextended(%s,0))",
            (ledger.ns + ":light-round-worker",),
        ).fetchone()
        if not acquired:
            return {"state": "BUSY"}
        row = conn.execute(
            """SELECT run_id, trade_date, slot, mode
               FROM native_light_round_jobs
               WHERE ns=%s AND state='QUEUED' AND expires_at > clock_timestamp()
               ORDER BY created_at LIMIT 1""",
            (ledger.ns,),
        ).fetchone()
        if row is None:
            return {"state": "IDLE"}
        run_id, day, slot, mode = row
        as_of = (
            datetime.now(CHINA)
            if ledger.origin == "LIVE"
            else planned_light_at(day.isoformat(), slot) + timedelta(minutes=LIGHT_GRACE_MINUTES)
        )
        scan = latest_scan(conn, ledger.ns, day.isoformat(), as_of=as_of)
        lead = lead_minutes_to_next_formal(day.isoformat(), slot)
        items = (scan or {}).get("items") or []
        focus = [
            i for i in items
            if i.get("category") in ("MUST_KEEP", "FORMAL_DISCOVERY", "SLOPE_WATCH")
        ][:30]
        context = {
            "trade_date": day.isoformat(),
            "slot": slot,
            "mode": mode,
            "lead_trading_minutes_to_next_formal": lead,
            "trade_authorized": False,
            "scan_id": (scan or {}).get("scan_id"),
            "scan_minute": (scan or {}).get("source_minute"),
            "diff_summary": (scan or {}).get("diff_summary") or {},
            "focus_sectors": focus,
            "instructions": (
                "14:50 尾盘退出信号观察：仅报告持仓转弱或风险信号，严禁输出买卖授权。"
                if mode == "EXIT_SIGNAL_WATCH"
                else "轮间机会观察：结合 focus_sectors 输出研究预热与可交易 ETF 对照，不占用正式五轮计数且不产生买卖授权。"
            ),
        }
        conn.execute(
            """UPDATE native_light_round_jobs
               SET state='READY', scan_id=%s, context=%s, updated_at=clock_timestamp()
               WHERE ns=%s AND run_id=%s AND state='QUEUED'""",
            ((scan or {}).get("scan_id"), encode(context), ledger.ns, run_id),
        )
    return light_queue.status(str(run_id))
