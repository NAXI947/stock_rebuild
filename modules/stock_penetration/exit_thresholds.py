"""Stock-only research parameters. All times are China local trading times."""
from datetime import time
from decimal import Decimal, InvalidOperation
import json

from modules.strategy_hermes.exit_thresholds import ThresholdError, effective_date, sha256
from modules.strategy_hermes.ledger import encode
from modules.strategy_hermes.simulator import CHINA
from .exit_replay import ExitParams, exit_params_for_board, compute_protection_line
from .sampling import _emit_outbox

REGIMES = ("BEAR_DEFENSE", "RANGE_ROTATION", "BULL_OFFENSE")
BOARDS = ("MAINBOARD", "CHINEXT", "STAR")
COLUMNS = """version,status,parameters,reason,operator,submitted_at,effective_date,
             applied_at,cancelled_at,sha256"""


def template():
    return {b: {r: exit_params_for_board(b).as_dict() for r in REGIMES} for b in BOARDS}


def params(values):
    if not isinstance(values, dict) or values.keys() != ExitParams.__annotations__.keys():
        raise ValueError
    decimals = {k: Decimal(str(v)) for k, v in values.items()}
    if any(not v.is_finite() or v.as_tuple().exponent < -6 for v in decimals.values()):
        raise ValueError
    return ExitParams(**decimals)


def normalize(raw):
    try:
        if not isinstance(raw, dict) or set(raw) != set(BOARDS):
            raise ValueError
        if any(not isinstance(v, dict) or set(v) != set(REGIMES) for v in raw.values()):
            raise ValueError
        return {b: {r: params(raw[b][r]).as_dict() for r in REGIMES} for b in BOARDS}
    except (ValueError, InvalidOperation):
        raise ThresholdError("INVALID_STOCK_PARAMETERS") from None


def sample_lines(conn, ns, values):
    """Hypothetical protection from stored entry and peak only, never persisted as returns."""
    rows = conn.execute("""WITH latest AS (
        SELECT DISTINCT ON (entry_id,exit_policy_version) entry_id,stock_regime,board_type,
            stock_version,peak,last_mark,last_bar_at,line,exit_status
        FROM stk_pen_sim_exits WHERE ns=%s AND stock_version IS NOT NULL
        ORDER BY entry_id,exit_policy_version,revision DESC)
        SELECT e.symbol,e.entry_price,l.stock_regime,l.board_type,l.stock_version,l.peak,
               l.last_mark,l.last_bar_at,l.line
        FROM latest l JOIN stk_pen_entries e ON e.ns=%s AND e.id=l.entry_id
        WHERE l.exit_status NOT IN ('EXITED_SIM','CENSORED_T3','RELEASE_PRICE_UNKNOWN')
        ORDER BY l.last_bar_at DESC NULLS LAST,l.entry_id DESC LIMIT 30""", (ns,ns)).fetchall()
    samples = []
    for code, price, regime, board, version, peak, mark, at, line in rows:
        cfg = params(values[board][regime])
        new = compute_protection_line(price, price*(1-cfg.sl), peak, cfg)[0] if peak else None
        samples.append(dict(symbol=code, version=version, cost=str(price), peak=str(peak) if peak else None,
                            mark=str(mark) if mark else None, at=at.isoformat() if at else None,
                            before=str(line) if line else None, after=str(new) if new else None))
    return samples


def _lock(conn, ns):
    conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))", (ns + ":stock-exit",))


def _history(conn, ns):
    rows = conn.execute(f"""SELECT {COLUMNS} FROM stk_pen_exit_parameter_sets WHERE ns=%s
        ORDER BY (status IN ('APPLIED','SCHEDULED')) DESC, version DESC LIMIT 52""", (ns,)).fetchall()
    return [dict(zip(COLUMNS.replace(" ", "").replace("\n", "").split(","),
                     [json.loads(v) if i == 2 and isinstance(v, str) else
                      v.isoformat() if hasattr(v, "isoformat") else v for i, v in enumerate(row)])) for row in rows]


def _notify(conn, ns, version, status, now):
    _emit_outbox(conn, ns, f"stock-exit:{version}:{status}", version, now,
                 dict(version=version, status=status))


def apply_due(ledger, calendar, now, *, live_clock=False):
    if now.time() < time(9) or now.date().isoformat() not in calendar:
        return
    with ledger._connect() as conn, conn.transaction():
        _lock(conn, ledger.ns)
        if live_clock:
            now = conn.execute("SELECT clock_timestamp()").fetchone()[0].astimezone(CHINA)
            if now.time() < time(9) or now.date().isoformat() not in calendar:
                return
        row = conn.execute("""SELECT version FROM stk_pen_exit_parameter_sets
            WHERE ns=%s AND status='SCHEDULED' AND effective_date<=%s FOR UPDATE""",
            (ledger.ns, now.date())).fetchone()
        if row:
            conn.execute("""UPDATE stk_pen_exit_parameter_sets SET status='SUPERSEDED'
                WHERE ns=%s AND status='APPLIED'""", (ledger.ns,))
            conn.execute("""UPDATE stk_pen_exit_parameter_sets SET status='APPLIED',applied_at=%s
                WHERE ns=%s AND version=%s""", (now, ledger.ns, row[0]))
            _notify(conn, ledger.ns, row[0], "APPLIED", now)


def handle(ledger, calendar, action, body, now=None):
    ns = ledger.ns
    with ledger._connect() as conn, conn.transaction():
        if action in ("schedule", "cancel"):
            _lock(conn, ns)
        now = (now or conn.execute("SELECT clock_timestamp()").fetchone()[0]).astimezone(CHINA)
        history = _history(conn, ns)
        current = next((v for v in history if v["status"] == "APPLIED"), None)
        pending = next((v for v in history if v["status"] == "SCHEDULED"), None)
        top = max((v["version"] for v in history), default=0)
        if action == "read":
            rows = conn.execute("""WITH latest AS (
                SELECT DISTINCT ON (entry_id,exit_policy_version) run_id,stock_version,stock_regime,
                    board_type,exit_status,exit_ret_net
                FROM stk_pen_sim_exits WHERE ns=%s AND stock_version IS NOT NULL
                ORDER BY entry_id,exit_policy_version,revision DESC)
                SELECT stock_version,r.mode,board_type,stock_regime,
                    count(*) FILTER (WHERE exit_status='EXITED_SIM'),
                    avg((exit_ret_net>0)::int) FILTER (WHERE exit_status='EXITED_SIM'),
                    avg(exit_ret_net) FILTER (WHERE exit_status='EXITED_SIM'),
                    count(*) FILTER (WHERE exit_status<>'EXITED_SIM')
                FROM latest JOIN stk_pen_runs r ON r.ns=%s AND r.id=latest.run_id
                GROUP BY 1,2,3,4 ORDER BY 1 DESC,2,3,4""", (ns, ns)).fetchall()
            stats = [dict(version=v, mode=m, board=b, regime=r, closed=c, win=str(w), mean=str(a), pending=p)
                     for v,m,b,r,c,w,a,p in rows]
            return dict(current=current, pending=pending, history=history, template=template(), stats=stats)
        if action == "cancel":
            version = body.get("version")
            if type(version) is not int or not pending or pending["version"] != version:
                raise ThresholdError("STALE_STOCK_VERSION", 409)
        else:
            values = normalize(body.get("parameters"))
            digest = sha256(values)
            effective = effective_date(calendar, now)
            token = sha256([ns, digest, effective, top, current and current["version"], pending and pending["version"]])
            if action == "preview":
                previous = (pending or current or {"parameters": template()})["parameters"]
                changes = []
                for b in BOARDS:
                    for r in REGIMES:
                        old, new = previous[b][r], values[b][r]
                        if params(old) != params(new):
                            def line(v):
                                cfg = params(v)
                                return str(compute_protection_line(Decimal(100), 100*(1-cfg.sl), Decimal(106), cfg)[0])
                            changes.append(dict(board=b, regime=r, old=old, new=new, before=line(old), after=line(new)))
                return dict(preview_id=token, effective_date=effective, changes=changes,
                            replacing=pending and pending["version"], samples=sample_lines(conn, ns, values))
            reason = body.get("reason")
            if not isinstance(reason, str) or not 1 <= len(reason.strip()) <= 300:
                raise ThresholdError("INVALID_REASON")
            key = body.get("preview_id")
            if not isinstance(key, str) or action != "schedule":
                raise ThresholdError("PREVIEW_REQUIRED")
            prior = conn.execute("""SELECT version FROM stk_pen_exit_parameter_sets
                WHERE ns=%s AND preview_id=%s AND sha256=%s AND reason=%s""",
                (ns, key, digest, reason.strip())).fetchone()
            if prior:
                return dict(version=prior[0])
            if key != token:
                raise ThresholdError("STALE_STOCK_PREVIEW", 409)
        if pending:
            conn.execute("""UPDATE stk_pen_exit_parameter_sets SET status='CANCELLED',cancelled_at=%s
                WHERE ns=%s AND status='SCHEDULED'""", (now, ns))
            _notify(conn, ns, pending["version"], "CANCELLED", now)
        if action == "cancel":
            return dict(cancelled=version)
        conn.execute("""INSERT INTO stk_pen_exit_parameter_sets
            (ns,version,status,parameters,sha256,reason,operator,submitted_at,effective_date,preview_id)
            VALUES (%s,%s,'SCHEDULED',%s::jsonb,%s,%s,'workspace',%s,%s,%s)""",
            (ns, top+1, encode(values), digest, reason.strip(), now, effective, token))
        _notify(conn, ns, top+1, "SCHEDULED", now)
        return dict(version=top+1)
