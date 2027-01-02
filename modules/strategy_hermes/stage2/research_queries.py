"""Paged, namespace-bound research read model. No collection or projection on GET."""
from datetime import datetime, timedelta, date
from decimal import Decimal
import os

from ..simulator import CHINA
from .research_validation import VERSION, decode, HORIZONS, SLOTS, trading_minutes


def execution_trace(account, live, report, code):
    """Join by strategy order ID. Same-day manual buys are never inferred as fills."""
    from ..v22_views import _belongs_to_report, position_id
    link = dict(sim_status=None, follow_status=None, report_id=report)
    orders = {o["id"]:o for o in account.get("orders",[]) if o.get("etf")==code}
    ids = {o["id"] for o in orders.values() if o.get("action")=="BUY" and _belongs_to_report(o,report)}
    ids.add(f"{report}:{code}:BUY")
    for row in account.get("audit",[]):
        if row.get("event")==report and row.get("etf")==code:
            link.update(sim_status="BLOCKED",reason=row.get("reason"))
    for order in orders.values():
        if order["id"] in ids:
            link.update(sim_status=order.get("state"), order_id=order["id"],
                        reason=order.get("last_block") or order.get("close_reason"), ordered_at=order.get("at"))
    for cycle in [account.get("positions",{}).get(code),*account.get("closed_cycles",[])]:
        if not cycle:
            continue
        book = cycle.get("book") or {}
        fills = book.get("fills",[])
        buys = [f for f in fills if f.get("action")=="BUY" and f.get("order_id") in ids]
        if not buys:
            continue
        key = position_id(code,cycle)
        link.update(sim_status="FILLED",first_fill=buys[0].get("at") or buys[0].get("filled_at"),
                    order_id=buys[0]["order_id"],cycle_id=key,closed_at=cycle.get("closed_at"),
                    buy_quantity=sum(f["quantity"] for f in buys),
                    cycle_fees=str(sum(Decimal(str(f.get("fee") or 0)) for f in fills)),
                    cycle_realized=book.get("realized"),
                    exit_reasons=[orders[f["order_id"]].get("reason") for f in fills
                                  if f.get("action")!="BUY" and f.get("order_id") in orders])
        if live:
            if key in live["skipped"]:
                link["follow_status"] = (live["skipped"][key] or {}).get("reason") or "SKIPPED"
            elif key in live["followed"]:
                link["follow_status"] = "FOLLOWED"
        break
    return link


def spreadsheet(view, data, filters):
    from io import BytesIO
    from modules.stock_penetration.board_export import Download, workbook, XLSX
    fields = list(dict.fromkeys(key for row in data["rows"] for key in row))
    labels = {"slot":"时点","trade_date":"交易日","regime":"市场","name":"板块","run_id":"任务",
              "target_key":"对象","gain":"收益率","direction":"方向","horizon":"期限","state":"状态",
              "valid":"有效样本","samples":"样本","accuracy":"命中率","positive":"正收益比例",
              "median_return":"收益中位数","report_id":"报告","coverage":"覆盖","revision":"修订"}
    title = [labels.get(k,k) for k in fields] or ["暂无样本"]
    meta = [["视图",view],["评价版本",data["evaluation_version"]],["截至",data["as_of"]],
            ["分页偏移",data["offset"]],["后续页",data["more"]],["筛选",filters],["比率单位","小数"]]
    output = BytesIO()
    workbook(output,[("研判验证",title,[[r.get(k) for k in fields] for r in data["rows"]]),
                     ("查询口径",["字段","值"],meta)])
    return Download(output.getvalue(),XLSX,"research-"+view+".xlsx")


def read(ledger, view, qs):
    if view not in ("matrix", "samples", "outcomes", "reviews", "performance","execution"):
        raise ValueError("view")
    now = datetime.now(CHINA)
    def field(k, default=""):
        return qs.get(k,[default])[0]
    start = date.fromisoformat(field("start",(now.date()-timedelta(days=30)).isoformat()))
    end = date.fromisoformat(field("end",now.date().isoformat()))
    window = field("window","M30")
    daypart = field("time_group")=="period"
    slot, group, target = field("slot"), field("regime"), field("target","sector")
    if view=="execution":
        target="etf"
    offset = min(1000000,max(0,int(field("offset","0"))))
    schema, first_only = field("schema"), field("cohort")=="first"
    run_id = field("run_id")
    if (window not in HORIZONS or slot and slot not in SLOTS or target not in ("sector","etf","control")
            or (end-start).days not in range(367)):
        raise ValueError("filters")
    result = dict(as_of=now.isoformat(),evaluation_version=VERSION,offset=offset,rows=[],more=False,
                  enabled=os.getenv("HERMES_RESEARCH_VALIDATION")=="on")
    if not result["enabled"]:
        return result
    params = (ledger.ns,start,end,slot,slot)
    with ledger._connect() as conn, conn.transaction():
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        if view=="performance":
            cursor = conn.execute("""SELECT trade_date,slot,kind,run_id,body FROM research_round_metrics
                WHERE ns=%s AND trade_date BETWEEN %s AND %s AND (%s='' OR slot=%s)
                ORDER BY trade_date DESC,slot DESC,run_id LIMIT 101 OFFSET %s""",(*params,offset))
        elif view=="reviews":
            cursor = conn.execute("""SELECT m.trade_date,m.slot,l.sector_id,l.light_run_id,l.formal_run_id,l.body,
                    first_seen.submitted_at AS discovered, confirmed.submitted_at AS confirmed_at,
                    confirmed.body->>'report_id' AS report_id
                FROM research_review_links l JOIN research_round_metrics m ON l.ns=m.ns AND l.formal_run_id=m.run_id
                LEFT JOIN LATERAL (SELECT min(f.submitted_at) AS submitted_at FROM research_forecasts f
                    WHERE f.ns=l.ns AND f.trade_date=m.trade_date AND f.sector_id=l.sector_id
                    AND f.kind='light' AND f.target_kind='sector' AND f.body->>'direction'='STRENGTHENING') first_seen ON true
                LEFT JOIN LATERAL (SELECT f.body,f.submitted_at FROM research_forecasts f
                    WHERE f.ns=l.ns AND f.trade_date=m.trade_date AND f.sector_id=l.sector_id
                    AND f.kind='formal' AND f.target_kind='sector' AND f.body->>'confirmed'='true'
                    ORDER BY f.submitted_at LIMIT 1) confirmed ON true
                WHERE l.ns=%s AND m.trade_date BETWEEN %s AND %s AND (%s='' OR m.slot=%s)
                ORDER BY m.trade_date DESC,m.slot DESC,l.sector_id,l.formal_run_id LIMIT 101 OFFSET %s""",(*params,offset))
        else:
            base = """ FROM research_forecasts f LEFT JOIN research_outcomes o
                ON f.id=o.forecast_id AND o.evaluation_version=%s AND o.window_code=%s
                WHERE f.ns=%s AND f.trade_date BETWEEN %s AND %s AND (%s='' OR f.slot=%s)
                AND (%s='' OR f.regime=%s) AND f.target_kind=%s"""
            values = (VERSION,window,*params,group,group,target)
            if view=="execution":
                base += " AND f.kind='formal' AND f.body->>'report_id' IS NOT NULL"
            if schema:
                base += " AND f.schema_version=%s"
                values += (schema,)
            if run_id:
                base += " AND f.run_id::text=%s"
                values += (run_id,)
            if first_only:
                base += """ AND NOT EXISTS (SELECT 1 FROM research_forecasts prev WHERE prev.ns=f.ns
                    AND prev.trade_date=f.trade_date AND prev.sector_id=f.sector_id
                    AND prev.target_kind=f.target_kind AND prev.target_key=f.target_key
                    AND prev.schema_version=f.schema_version AND prev.submitted_at<f.submitted_at)"""
            if view=="matrix":
                slot_key = """CASE WHEN f.slot<'11:00' THEN '早盘' WHEN f.slot<'13:30' THEN '午间'
                              WHEN f.slot<'14:30' THEN '午后' ELSE '尾盘' END""" if daypart else "f.slot"
                # First weight each sector within a round once, then compute one value per trading day.
                daily = {}
                for t,g,version,tier,baseline,mean,n,avg,sd in conn.execute(f"""
                    WITH sectors AS (
                        SELECT {slot_key} AS moment,f.regime,f.schema_version,
                            CASE WHEN f.slot='14:50' THEN f.body->>'risk_tier' END AS tier,
                            CASE WHEN f.slot='14:50' THEN f.body->>'risk_baseline' END AS baseline,
                            f.trade_date,f.run_id,f.sector_id,avg((o.body->>'gain')::numeric) AS gain
                        """+base+""" AND o.state='FINAL' GROUP BY 1,2,3,4,5,6,7,8
                    ), sessions AS (
                        SELECT moment,regime,schema_version,tier,baseline,trade_date,
                               avg(gain) AS day_gain,sum(gain) AS total,count(gain) AS n
                        FROM sectors GROUP BY 1,2,3,4,5,6
                    )
                    SELECT moment,regime,schema_version,tier,baseline,sum(total)/nullif(sum(n),0),
                           count(day_gain),avg(day_gain),stddev_samp(day_gain)
                    FROM sessions GROUP BY 1,2,3,4,5""",values):
                    if mean is not None:
                        band = Decimal("1.96")*sd/Decimal(n).sqrt() if sd is not None and n>=2 else None
                        daily[t,g,version,tier,baseline] = dict(equal_sector=str(mean),valid_days=n,
                            day_mean=str(avg),day_ci95=[str(avg-band),str(avg+band)] if band is not None else None)
                directions = ("STRENGTHENING","RANGE","WEAKENING")
                cells = ", ".join(
                    f"count(*) FILTER(WHERE o.state='FINAL' AND f.slot<>'14:50' AND f.body->>'direction'='{p}' "
                    f"AND o.body->>'actual'='{a}') AS cm_{i}_{j}"
                    for i,p in enumerate(directions) for j,a in enumerate(directions))
                cursor = conn.execute(f"""SELECT {slot_key} AS slot,f.regime,f.schema_version,count(*) AS samples,
                    {cells}, count(DISTINCT f.trade_date) AS days,count(*) FILTER(WHERE o.state='FINAL') AS valid,
                    count(*) FILTER(WHERE o.state='PROVISIONAL') AS provisional,
                    count(*) FILTER(WHERE o.state='MISSING') AS missing,
                    count(*) FILTER(WHERE o.state='PENDING_SOURCE') AS waiting,
                    count(*) FILTER(WHERE o.state='PENDING' OR o.state IS NULL) AS pending,
                    count(*) FILTER(WHERE o.state='NO_VALID_WINDOW') AS excluded,
                    avg(((o.body->>'gain')::numeric>0)::int) FILTER(WHERE o.state='FINAL')::text AS positive,
                    avg(((o.body->>'gain')::numeric<0)::int) FILTER(WHERE o.state='FINAL')::text AS negative,
                    avg((o.body->>'continued')::boolean::int) FILTER(WHERE o.state='FINAL')::text AS continuation,
                    min((o.body->>'mae')::numeric) FILTER(WHERE o.state='FINAL')::text AS worst,
                    percentile_cont(0.25) WITHIN GROUP(ORDER BY (o.body->>'gain')::double precision)
                       FILTER(WHERE o.state='FINAL')::text AS q25,
                    percentile_cont(0.75) WITHIN GROUP(ORDER BY (o.body->>'gain')::double precision)
                       FILTER(WHERE o.state='FINAL')::text AS q75,
                    avg((o.body->>'best')::boolean::int) FILTER(WHERE o.state='FINAL')::text AS best_rate,
                    avg((o.body->>'beat_market')::boolean::int) FILTER(WHERE o.state='FINAL')::text AS beat_rate,
                    avg((o.body->>'tracking_gap')::numeric) FILTER(WHERE o.state='FINAL')::text AS tracking_mean,
                    avg((o.body->>'pool_excess')::numeric) FILTER(WHERE o.state='FINAL')::text AS selection_mean,
                    count(*) FILTER(WHERE o.state='FINAL' AND o.body->>'classification'='TN') AS tn,
                    count(*) FILTER(WHERE f.body->>'direction' IN ('UNKNOWN','UNMAPPED')) AS unknown,
                    count(o.body->>'hit') FILTER(WHERE o.state='FINAL') AS scored,
                    avg((o.body->>'hit')::boolean::int) FILTER(WHERE o.state='FINAL')::text AS accuracy,
                    avg((o.body->>'gain')::numeric) FILTER(WHERE o.state='FINAL')::text AS mean_return,
                    percentile_cont(0.5) WITHIN GROUP(ORDER BY (o.body->>'gain')::double precision)
                       FILTER(WHERE o.state='FINAL')::text AS median_return,
                    count(*) FILTER(WHERE o.state='FINAL' AND o.body->>'classification'='TP') AS tp,
                    count(*) FILTER(WHERE o.state='FINAL' AND o.body->>'classification'='FP') AS fp,
                    count(*) FILTER(WHERE o.state='FINAL' AND o.body->>'classification'='FN') AS fn,
                    CASE WHEN f.slot='14:50' THEN f.body->>'risk_tier' END AS tier,
                    CASE WHEN f.slot='14:50' THEN f.body->>'risk_baseline' END AS baseline
                    """+base+" GROUP BY 1,2,3,tier,baseline ORDER BY 1,2,3,tier,baseline",values)
            else:
                cursor = conn.execute("""SELECT f.trade_date,f.slot,f.regime,f.sector_id,f.target_key,f.run_id,
                    f.submitted_at,f.body,o.due_at,o.state,o.body AS outcome,o.revision"""+base+
                    " ORDER BY f.trade_date DESC,f.slot DESC,f.id LIMIT 101 OFFSET %s",(*values,offset))
        for row in cursor:
            if view!="matrix" and len(result["rows"])==100:
                result["more"]=True
                break
            record = {}
            for col, val in zip(cursor.description,row):
                if col.name in ("body","outcome"):
                    record.update(decode(val) or {})
                else:
                    record[col.name] = val if val is None or isinstance(val,int) else str(val)
            if view=="reviews" and record["discovered"] and record["confirmed_at"]:
                start_ts, end_ts = (datetime.fromisoformat(record[k]).astimezone(CHINA)
                                    for k in ("discovered","confirmed_at"))
                if start_ts < end_ts:
                    record["lead_minutes"] = trading_minutes(start_ts,end_ts,[record["trade_date"]])
            if view=="matrix":
                tp, fp, fn = (record[k] for k in ("tp","fp","fn"))
                key = tuple(record[k] for k in ("slot","regime","schema_version","tier","baseline"))
                record.update(daily.get(key,{}))
                record["confusion"] = {p:{a:record.pop(f"cm_{i}_{j}") for j,a in enumerate(directions)}
                                       for i,p in enumerate(directions)}
                due = record["samples"]-record["pending"]-record["excluded"]
                record.update(coverage=record["valid"]/due if due else None,
                              participation=1-record["unknown"]/record["samples"],
                              false_alarm=fp/(fp+record["tn"]) if fp+record["tn"] else None,
                              precision=tp/(tp+fp) if tp+fp else None, recall=tp/(tp+fn) if tp+fn else None)
            result["rows"].append(record)
        if view in ("samples","outcomes","execution") and target=="etf" and result["rows"]:
            from ..v22_views import read_live_account
            from .candidate_outcomes import _live_context
            account = read_live_account(conn,ledger.ns) or {}
            live = _live_context(conn,ledger.ns) if account else None
            for r in result["rows"]:
                if r.get("report_id"):
                    r.update(execution_trace(account,live,r["report_id"],r["target_key"]))
    return result
