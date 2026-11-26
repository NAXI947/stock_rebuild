"""Read a published Hermes round and its v2.2 simulated executions in one snapshot."""
from datetime import date, datetime
import json
import re

from .simulator import CHINA


def query_round(ledger, args):
    if not isinstance(args, dict) or set(args) - {"trade_date", "clock", "report_id"}:
        raise ValueError("invalid ledger query")
    now = datetime.now(CHINA)
    day = date.fromisoformat(args.get("trade_date") or now.date().isoformat())
    clock = args.get("clock") or (now.strftime("%H:%M") if day == now.date() else "23:59")
    report_id = args.get("report_id") or ""
    if not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", clock):
        raise ValueError("invalid Shanghai clock")
    if report_id and not re.fullmatch(r"[a-zA-Z0-9:_-]{1,128}", report_id):
        raise ValueError("invalid report id")
    with ledger._connect() as conn, conn.transaction():
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        conn.execute("SET LOCAL statement_timeout='6s'")
        if report_id:
            clause, params = "report_id=%s", (report_id,)
        else:
            clause, params = "trade_date=%s AND slot<=%s", (day, clock)
        row = conn.execute(f"""SELECT trade_date,slot,state,report_id FROM round_tasks
            WHERE ns=%s AND {clause} ORDER BY slot DESC LIMIT 1""", (ledger.ns, *params)).fetchone()
        if not row or row[2] != "PUBLISHED" or not row[3]:
            return dict(state=row[2] if row else "ROUND_NOT_FOUND", trade_date=str(row[0] if row else day),
                        slot=row[1] if row else None)
        day, slot, _, rid = row
        saved = conn.execute("""SELECT at,payload#>'{input_meta,octop,buy_priority_order}',
            payload#>'{input_meta,octop,etf_choices}',payload#>'{input_meta,octop,etf_selection_review}'
            FROM events WHERE ns=%s AND kind='report' AND id=%s""", (ledger.ns, rid)).fetchone()
        if not saved:
            return dict(state="REPORT_UNAVAILABLE", report_id=rid)
        at, priority, choices, review = saved
        choices = json.loads(choices or "{}")
        push = conn.execute("""SELECT state,delivered_at,payload->>'text' FROM outbox
            WHERE ns=%s AND target='octop' AND report_id=%s AND event_key=%s""",
            (ledger.ns, rid, "report:" + rid)).fetchone()
        text = (push[2] or "") if push else ""
        account = conn.execute("""SELECT body->>'last_event_at' FROM v22_accounts WHERE ns=%s""",
                               (ledger.ns,)).fetchone()
        result = dict(state="PUBLISHED", report_id=rid, trade_date=str(day), slot=slot,
                      published_at=str(at), model_priority=[dict(sector=s, etfs=choices.get(s, []))
                      for s in json.loads(priority or "[]")], selection_review=json.loads(review or "{}"),
                      qq_state=push[0] if push else "UNAVAILABLE",
                      qq_sent_at=push[1].astimezone(CHINA).isoformat() if push and push[1] else None, qq_text=text,
                      account_state="AVAILABLE" if account else "UNAVAILABLE",
                      ledger_as_of=account[0] if account else None)
        if not account:
            return result
        rows = conn.execute("""WITH orders AS MATERIALIZED (
            SELECT o, (o->>'report_id'=%s OR o#>>'{candidate,report_id}'=%s
                OR starts_with(o->>'id',%s)) IS TRUE AS linked
            FROM v22_accounts a CROSS JOIN LATERAL jsonb_array_elements(a.body->'orders') o WHERE ns=%s
        ), relevant AS (
            SELECT * FROM orders WHERE linked OR (o->>'etf'=ANY(%s)
              AND (o->>'at')::timestamptz<=%s::timestamptz
              AND (o->>'closed_at' IS NULL OR (o->>'closed_at')::timestamptz>%s::timestamptz))
            ORDER BY linked DESC,o->>'at',o->>'id' LIMIT 65
        ) SELECT linked, o-'candidate', COALESCE((SELECT jsonb_agg(f ORDER BY f->>'at')
            FROM v22_accounts a CROSS JOIN LATERAL jsonb_array_elements(a.body->'fills') f
            WHERE ns=%s AND f->>'order_id'=o->>'id'),'[]'::jsonb)
            FROM relevant ORDER BY linked DESC,o->>'at',o->>'id'""",
            (rid, rid, rid+":", ledger.ns, re.findall(r"(?<![0-9])[0-9]{6}\.(?:SH|SZ)", text),
             at, at, ledger.ns)).fetchall()
        result["truncated"] = len(rows) > 64
        result["orders"] = [dict(origin="THIS_REPORT" if linked else "OPEN_AT_REPORT",
                                  order=json.loads(order), fills=json.loads(fills))
                            for linked, order, fills in rows[:64]]
        return result
