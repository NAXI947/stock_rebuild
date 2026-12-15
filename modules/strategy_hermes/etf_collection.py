"""Workspace collection page: the data behind sector-to-ETF trading, its maintenance runs and the history backfill.

The view reads stored batches, the published mapping, the account and the maintenance jobs; it never
calls a provider. ``submit_backfill`` queues one ETF daily-history job for the worker.
"""
from datetime import date, datetime, time, timedelta
from functools import lru_cache
import json
import os
from pathlib import Path

from .etf_maintenance import GOOD_STATES, MaintenanceQueue
from .maintenance_policy import ACTIVE_MODES, MODES, OPERATOR_MODES, WINDOWS
from .simulator import CHINA, moment
from .stage2.daily_trend import PERIOD
from .stage2.etf_statistics import (MAX_PRODUCTS, account_products, atr_evidence, history_window, listing_date,
                                    select_targets, stored_rows)
from .stage2.intraday_breadth import BOARDS, BREADTH, COLLECT, DATASET as RISK_DATASET
from .stage2.maintenance_store import live_mapping
from .stage2.member_history import usable_members
from .stage2.penetration import missing_strategy_weights, product_entry_reason, research_products

SESSIONS = 20                    # the window ATR20, the daily-trend gate and the 20-day statistics read
JOBS_READ, JOBS_SHOWN = 60, 30
SCHEDULE_DAYS = 5
GRACE = timedelta(minutes=3)     # a scheduled run may be queued this long after its window closes
STALE = timedelta(minutes=3)     # minute samples older than this during collection hours
FAULTS = ("GAP", "NO_DATA")      # collection has to act; the other states are limits of the source
SCOPES = ("HELD", "PENDING", "ENTRY", "ADMITTED", "CATALOG")
CRITICAL = SCOPES[:3]
WINDOW_NAMES = {"eod_history": "日线补采", "market": "主维护", "retry": "缺项复核"}
INTERRUPTIONS = {
    "MAINTENANCE_WINDOW_ENDED": "维护窗口结束，未完成的部分留给下一个窗口",
    "MAINTENANCE_TIME_BUDGET": "达到 12 分钟时间预算",
    "REQUEST_BUDGET_EXHAUSTED": "请求预算用完",
    "EXTERNAL_DISABLED": "外部采集开关关闭",
    "LEASE_LOST_OR_CANCELLED": "任务被取消或租约丢失",
    "MAINTENANCE_PAUSED": "发布暂停",
    "WORKER_LEASE_EXPIRED": "worker 中断，任务租约过期",
}
RISK_STATES = {"NORMAL": "正常", "RED": "红灯", "DATA_STALE_SILENT": "数据静默"}


def _decode(raw):
    return json.loads(raw) if isinstance(raw, (str, bytes)) else raw


def _iso(value):
    return value.astimezone(CHINA).isoformat() if value else None


@lru_cache(maxsize=512)
def _closed(day):
    return datetime.combine(date.fromisoformat(day), time(15), CHINA)


def _compact(row):
    """Drop the empty fields of a product row; the page fills in its defaults."""
    return {key: value for key, value in row.items() if value is not None and value is not False and value != []}


def collection_window(open_days, now):
    """The 20 sessions the next round reads, and whether the newest of them is due to be stored.

    A session's bars are collected at 05:00 on the next trading day. Until that window has ended a
    missing newest bar is pending, not a gap.
    """
    window = history_window(open_days, now, include_closed_today=True, size=SESSIONS)
    if not window:
        return [], False
    today = now.date()
    sessions = {date.fromisoformat(day) if isinstance(day, str) else day for day in open_days}
    collected = WINDOWS["eod_history"][1]
    due = any(window[-1] < day and (day < today or (day == today and now.time() >= collected)) for day in sessions)
    return window, due


def product_history(code, product, rows, window, due, trading, calendar, now, receipt=None, *, measure=True):
    """One product's stored daily coverage of ``window`` and what a round reads from it now.

    ``window`` and ``due`` come from ``collection_window``; ``trading`` is the 20 sessions before
    today. States: READY, NEW_LISTING (listed inside the window), SHORT (the source has fewer bars
    than the window, a suspension for example), SOURCE_EMPTY (the provider returned nothing), and the
    two collection faults GAP (stored rows are behind the window) and NO_DATA (never stored).
    ``measure`` computes ATR20 as an entry would; the page asks for it where an entry can happen.
    """
    days = [day.isoformat() for day in window]
    known, collected, stamps = set(), None, {}
    for row in rows:
        day = row.get("trade_date")
        if row.get("code") != code or not isinstance(day, str):
            continue
        try:
            stamp = row["available_at"]             # one batch stamps all of its rows alike
            available = stamps[stamp] if stamp in stamps else stamps.setdefault(stamp, moment(stamp))
            closed = _closed(day)
        except (KeyError, TypeError, ValueError):
            continue
        collected = available if collected is None or available > collected else collected
        if closed <= available <= now and row.get("close_cny") is not None:
            known.add(day)
    listed = listing_date(product)
    expected = [day.isoformat() for day in window if listed is None or day > listed]
    required = [day for day in days if due or day != days[-1]]
    missing = [day for day in expected if day in required and day not in known]
    if not missing:
        state = "READY" if len(expected) == len(days) else "NEW_LISTING"
    elif collected is None:
        state = "SOURCE_EMPTY" if (receipt or {}).get("status") == "EMPTY" else "NO_DATA"
    else:
        # A batch collected after the newest required session closed asked for the whole window.
        state = "SHORT" if collected >= _closed(required[-1]) else "GAP"
    atr = atr_evidence(code, rows, calendar, now) if measure else {}
    covered = sum(day in known for day in trading)
    trend = ("UNKNOWN" if len(trading) != PERIOD else "READY" if covered == PERIOD
             else "PRE_CLOSE" if covered == PERIOD - 1 and trading[-1] not in known else "UNKNOWN")
    return dict(code=code, state=state, days=sum(day in known for day in days), expected=len(expected),
                missing=missing[:6], missing_count=len(missing),
                pending_last=bool(days) and not due and days[-1] in expected and days[-1] not in known,
                latest=max(known) if known else None, collected_at=_iso(collected),
                list_date=listed.isoformat() if listed else None,
                atr20=atr.get("atr20"), atr_as_of=atr.get("atr_as_of"), atr_lag=atr.get("atr_lag_sessions"),
                atr_days=atr.get("atr_coverage_days"), trend=trend,
                receipt=(receipt or {}).get("status"), receipt_at=(receipt or {}).get("at"),
                receipt_mode=(receipt or {}).get("mode"), receipt_error=(receipt or {}).get("error"))


def _open_days(ledger, calendar):
    """Trading days of the deployed calendar and the stored exchange calendar, past and future."""
    days = {str(day) for day in calendar or ()}
    with ledger._connect() as conn:
        days.update(row[0].isoformat() for row in conn.execute(
            "SELECT cal_date FROM supplier_trade_calendar WHERE exchange='SSE' AND is_open").fetchall())
    return sorted(days)


def _receipts(conn, ns, since):
    """Each product's newest history receipt in the recent maintenance jobs."""
    rows = conn.execute("""SELECT body->>'mode',coalesce(finished_at,started_at,created_at),result->'history_plan'
        FROM left_right_backfill_jobs WHERE ns=%s AND body->>'task'='etf_maintenance' AND created_at>=%s
          AND jsonb_typeof(result->'history_plan')='object' ORDER BY created_at DESC LIMIT 9""",
        (ns, since)).fetchall()
    result = {}
    for mode, at, plan in reversed(rows):
        for code, receipt in (_decode(plan) or {}).items():
            if isinstance(receipt, dict) and receipt.get("status") not in (None, "PENDING"):
                result[code] = dict(status=receipt["status"], mode=mode, at=_iso(at), error=receipt.get(
                    "error_kind") or receipt.get("error_code") or receipt.get("reason"))
    return result


def _job(row):
    job_id, status, body, budget, used, error, created, started, finished, elapsed, result, planned = row
    body, result = _decode(body) or {}, _decode(result) or {}
    mode = body.get("mode")
    notes, issues, history = [], [], None
    for item in result.get("items") or ():
        if not isinstance(item, dict):
            continue
        message = str(item.get("message") or item.get("status") or "")
        text = str(item.get("label") or item.get("dataset") or "资料") + "：" + INTERRUPTIONS.get(message, message)[:120]
        if item.get("dataset") == "etf_history" and isinstance(item.get("details"), dict):
            history = item["details"]
        # A PARTIAL mapping item is the reference rotation: what it left over is queued for later windows.
        rotation = item.get("dataset") == "mapping" and item.get("status") == "PARTIAL"
        (notes if item.get("status") in GOOD_STATES or rotation else issues).append(text)
    if error:
        issues.append(INTERRUPTIONS.get(error, error))
    return dict(job_id=job_id, mode=mode, mode_label=MODES.get(mode, mode), operator=mode in OPERATOR_MODES,
                status=status, scheduled_date=body.get("scheduled_date"), business_date=body.get("business_date"),
                requests_used=used, request_budget=budget, error_code=error, created_at=_iso(created),
                started_at=_iso(started), finished_at=_iso(finished), elapsed_seconds=round(elapsed or 0),
                phase=(result.get("progress") or {}).get("phase"), planned=planned, history=history,
                notes=notes[:6], issues=issues[:8], issue_count=len(issues),
                attention=status in ("FAILED", "CANCELLED") or bool(issues))


def _read_state(ledger, now, risk_day):
    """Maintenance jobs, history receipts and the minute samples of ``risk_day`` in one read-only transaction."""
    start = datetime.fromisoformat(risk_day + "T00:00:00+08:00") if risk_day else None
    with ledger._connect() as conn, conn.transaction():
        conn.execute("SET TRANSACTION READ ONLY")
        jobs = [_job(row) for row in conn.execute("""SELECT job_id,status,body,request_budget,requests_used,error_code,
                created_at,started_at,finished_at,elapsed_seconds,
                result - '{history_plan,mapping_details,feedback,calendar}'::text[],
                (SELECT count(*) FROM jsonb_object_keys(CASE WHEN jsonb_typeof(result->'history_plan')='object'
                                                             THEN result->'history_plan' ELSE '{}'::jsonb END))
            FROM left_right_backfill_jobs WHERE ns=%s AND body->>'task'='etf_maintenance'
            ORDER BY created_at DESC,job_id DESC LIMIT %s""", (ledger.ns, JOBS_READ)).fetchall()]
        # Long enough to keep the receipts of the last run before a holiday week.
        receipts = _receipts(conn, ledger.ns, now - timedelta(days=14))
        minutes = {}
        if start:
            minutes = {endpoint: (count, latest) for endpoint, count, latest in conn.execute(
                """SELECT endpoint,count(DISTINCT scope->>'minute'),max(collected_at) FROM supplier_market_batches
                   WHERE provider='kaipanla' AND endpoint IN ('018','041') AND collected_at>=%s AND collected_at<%s
                     AND scope->>'purpose' IN (%s,%s) AND scope->>'trade_date'=%s GROUP BY endpoint""",
                (start, start + timedelta(days=1), BREADTH, BOARDS, risk_day)).fetchall()}
        row = conn.execute("SELECT body FROM snapshot_state WHERE ns=%s AND dataset=%s",
                           (ledger.ns, RISK_DATASET)).fetchone()
    return dict(jobs=jobs, receipts=receipts, minutes=minutes, risk=_decode(row[0]) if row else None)


def _dataset(key, label, source, cadence, status, summary, *, complete=None, total=None, latest=None,
             collected_at=None, details=()):
    return dict(key=key, label=label, source=source, cadence=cadence, status=status, summary=summary,
                complete=complete, total=total, latest=latest, collected_at=collected_at, details=list(details))


def _names(rows, limit=8):
    shown = "、".join(f"{row['code']} {row['name'] or ''}".strip() for row in rows[:limit])
    return shown + (f" 等 {len(rows)} 只" if len(rows) > limit else "")


def _history_dataset(rows, window, due):
    counts = {}
    for row in rows:
        counts[row["state"]] = counts.get(row["state"], 0) + 1
    faults = [row for row in rows if row["state"] in FAULTS]
    critical = [row for row in faults if row["scope"] in CRITICAL]
    admitted = [row for row in faults if row["scope"] == "ADMITTED"]
    last = window[-1].isoformat() if window else None
    newest = max((row["latest"] for row in rows if row["latest"]), default=None)
    stored_last = sum(row["latest"] is not None and row["latest"] >= last for row in rows) if last else 0
    details = []
    if len(window) < SESSIONS:
        status, summary = "BAD", f"交易日历只有 {len(window)} 个已收盘交易日，不足 20 日窗口"
    else:
        parts = [f"20 日齐全 {counts.get('READY', 0)} 只"]
        for state, label in (("NEW_LISTING", "新上市不足 20 日"), ("SHORT", "来源少于窗口（停牌等）"),
                             ("SOURCE_EMPTY", "来源无数据"), ("GAP", "入库落后于窗口"), ("NO_DATA", "从未入库")):
            if counts.get(state):
                parts.append(f"{label} {counts[state]} 只")
        summary = "，".join(parts)
        if due and rows and not stored_last:
            status = "BAD"
            details.append(f"{last} 的日线一只都没有入库，05:00 的日线补采没有完成")
        elif critical:
            status = "BAD"
        elif admitted:
            status = "WARN"
        else:
            status = "OK"
        if critical:
            details.append("持仓、待买或可开仓池内缺日线：" + _names(critical))
        if admitted:
            details.append("策略准入范围内缺日线：" + _names(admitted))
        if not due and last and stored_last < len(rows):
            details.append(f"{last} 的日线在下一个交易日 05:00 采集，目前 {stored_last} 只已入库")
    return _dataset("etf_daily", "ETF 日线与除权因子", "TickFlow", "交易日 05:00，10:00 与 14:15 补缺",
                    status, summary, complete=counts.get("READY", 0), total=len(rows), latest=newest,
                    collected_at=max((row["collected_at"] for row in rows if row["collected_at"]), default=None),
                    details=details)


def _readings_dataset(rows):
    pool = [row for row in rows if row["scope"] in CRITICAL]
    measured = [row for row in pool if row["atr20"] is not None]
    ready = sum(row["trend"] == "READY" for row in pool)
    fallback = sum(row["trend"] == "PRE_CLOSE" for row in pool)
    if not pool:
        return _dataset("readings", "交易读数（ATR20 与日线过滤）", "由已存日线计算", "每轮研判读取", "UNKNOWN",
                        "可开仓池为空，也没有持仓或待买")
    ratio = len(measured) / len(pool)
    without = [row for row in pool if row["atr20"] is None]
    summary = (f"可开仓池、持仓与待买共 {len(pool)} 只：实测 ATR20 {len(measured)} 只，"
               f"日线过滤 20 日收盘齐全 {ready} 只" + (f"，另 {fallback} 只只缺 T-1、盘中用冻结昨收回补" if fallback else ""))
    return _dataset("readings", "交易读数（ATR20 与日线过滤）", "由已存日线计算", "每轮研判读取",
                    "OK" if ratio >= .9 else "WARN" if ratio >= .5 else "BAD", summary,
                    complete=len(measured), total=len(pool),
                    details=["没有实测 ATR20、止损线取档位默认值：" + _names(without)] if without else ())


def _pool_dataset(overview):
    if overview is None:
        return _dataset("entry_pool", "可开仓池与近 5 日成交额", "TickFlow 五轮冻结报价", "每轮研判冻结", "UNKNOWN",
                        "映射统计读取失败，无法判断可开仓池")
    products = overview["kpis"]["products"]
    sessions = max((row["turnover_days"] or 0 for row in overview["tables"]["whitelist"]), default=0)
    window = overview["meta"].get("turnover_window_days") or []
    status = "BAD" if not products["entry_ready"] else "WARN" if sessions < 3 else "OK"
    return _dataset("entry_pool", "可开仓池与近 5 日成交额", "TickFlow 五轮冻结报价", "每轮研判冻结", status,
                    f"可开仓 {products['entry_ready']} 只，静态达标但成交额受限 "
                    f"{products['static_ready'] - products['entry_ready']} 只；近 5 个交易日里有成交额观测的最多 {sessions} 日",
                    complete=products["entry_ready"], total=products["static_ready"], latest=window[-1] if window else None)


def _members_dataset(mapping, now):
    sectors = {sid: sector for sid, sector in (mapping.get("sectors") or {}).items() if isinstance(sector, dict)}
    usable = {sid for sid, sector in sectors.items() if usable_members(sector, now)}
    dates = sorted(str(sectors[sid]["as_of_date"]) for sid in usable)
    upkeep = mapping.get("member_maintenance") or {}
    pending, overflow = len(upkeep.get("pending") or ()), upkeep.get("pending_overflow_count") or 0
    status = "UNKNOWN" if not sectors else "BAD" if not usable else "WARN" if len(usable) < len(sectors) or overflow else "OK"
    summary = f"成员可用 {len(usable)}/{len(sectors)} 个板块"
    if dates:
        summary += f"，成员日期 {dates[0]} 至 {dates[-1]}"
    summary += f"；待补队列 {pending} 个" + (f"，另有 {overflow} 个超出队列上限" if overflow else "")
    unusable = sorted(str(sector.get("sector_name") or sid) for sid, sector in sectors.items() if sid not in usable)
    return _dataset("members", "板块成员", "开盘啦", "交易日 10:00 与 14:15，每轮最多 8 个板块", status, summary,
                    complete=len(usable), total=len(sectors), latest=dates[-1] if dates else None,
                    collected_at=upkeep.get("last_attempted_at"),
                    details=["成员不可用的板块：" + "、".join(unusable[:10]) + (f" 等 {len(unusable)} 个" if len(unusable) > 10 else "")]
                    if unusable else ())


def _weights_dataset(mapping, now, overview=None):
    weights = {index: basis for index, basis in (mapping.get("weights") or {}).items() if isinstance(basis, dict)}
    complete = sum(basis.get("complete") is True for basis in weights.values())
    dates = sorted(str(basis["as_of_date"]) for basis in weights.values() if basis.get("as_of_date"))
    pending = (mapping.get("reference_maintenance") or {}).get("pending") or {}
    stuck = sorted(key[8:] for key, info in pending.items() if key.startswith("weights:") and isinstance(info, dict)
                   and int(info.get("attempts") or 0) >= 4 and (weights.get(key[8:]) or {}).get("complete") is not True)
    missing = (overview["kpis"]["products"]["missing_strategy_weights"] if overview
               else missing_strategy_weights(mapping, now))
    summary = (f"权重完整 {complete}/{len(weights)} 个指数；准入 ETF 中 {missing} 只的跟踪指数还没有可用权重"
               + (f"；{len(stuck)} 个指数达到自动重试上限" if stuck else ""))
    return _dataset("weights", "指数权重", "Tushare index_weight", "每轮最多 24 个指数，已有权重 28 天复查",
                    "UNKNOWN" if not weights else "WARN" if stuck else "OK", summary, complete=complete,
                    total=len(weights), latest=dates[-1] if dates else None,
                    details=["达到自动重试上限的指数：" + "、".join(stuck[:12])] if stuck else ())


def _catalog_datasets(mapping, past, now, admitted=None):
    products = {code: product for code, product in (mapping.get("products") or {}).items() if isinstance(product, dict)}
    admitted = (sum(product_entry_reason(product, now) is None for product in products.values()) if admitted is None
                else len(admitted & set(products)))
    check = ((mapping.get("reference_maintenance") or {}).get("checks") or {}).get("catalog:L") or {}
    checked = None
    try:
        checked = moment(check["checked_at"]) if check.get("checked_at") else None
    except (TypeError, ValueError):
        pass
    catalog = _dataset("catalog", "ETF 目录与准入", "Tushare etf_basic", "每 7 天核对，准入每次维护重判",
                       "UNKNOWN" if not products else "WARN" if checked is None or now - checked > timedelta(days=9) else "OK",
                       f"目录 {len(products)} 只，策略准入 {admitted} 只" + ("" if checked else "；没有目录核对记录"),
                       complete=admitted, total=len(products), latest=check.get("target"), collected_at=_iso(checked))
    dates = [str(stats["aum_as_of"]) for product in products.values()
             for stats in [product.get("stats") if isinstance(product.get("stats"), dict) else {}]
             if stats.get("aum_verified") and stats.get("aum_as_of")]
    newest = max(dates, default=None)
    current = sum(day == newest for day in dates)
    # The 10:00 run stores the previous session; two sessions behind means a run was missed.
    late = newest is None or (len(past) >= 2 and newest < past[-2])
    aum = _dataset("aum", "ETF 规模与份额", "Tushare etf_share_size", "交易日 10:00",
                   "UNKNOWN" if not products else "WARN" if late else "OK",
                   f"最新规模日期 {newest}，{current} 只已核验" if newest else "没有已核验的规模记录",
                   complete=current, total=len(products), latest=newest)
    return catalog, aum


def _minutes_expected(until=None):
    keys = []
    for start, end in COLLECT:
        cursor, stop = datetime.combine(date.min, start), datetime.combine(date.min, end)
        while cursor < stop:
            keys.append(cursor.time())
            cursor += timedelta(minutes=1)
    return sum(until is None or key < until for key in keys)


def _risk_dataset(state, risk_day, today, now):
    label, source, cadence = "盘中红灯分钟数据", "开盘啦 018 / 041", "交易时段每分钟"
    if not risk_day:
        return _dataset("intraday", label, source, cadence, "UNKNOWN", "交易日历里没有已开始的交易日")
    live = risk_day == today
    expected = _minutes_expected(now.time().replace(second=0, microsecond=0) if live else None)
    breadth, boards = (state["minutes"].get(endpoint, (0, None)) for endpoint in ("018", "041"))
    latest = max((stamp for stamp in (breadth[1], boards[1]) if stamp), default=None)
    collecting = live and any(start <= now.time() < end for start, end in COLLECT)
    risk = state["risk"] if (state["risk"] or {}).get("trade_date") == risk_day else None
    coverage = min(breadth[0], boards[0]) / expected if expected else 1
    details = []
    if collecting and expected >= 3 and (latest is None or now - latest > STALE):
        status = "BAD"
        details.append("交易时段内超过 3 分钟没有新样本")
    elif collecting and risk and risk.get("state") == "DATA_STALE_SILENT":
        status = "BAD"
        details.append("红灯状态为数据静默：" + "、".join(risk.get("stale_reasons") or ()))
    else:
        status = "OK" if coverage >= .95 else "WARN" if coverage >= .8 else "BAD"
    summary = f"{risk_day} 涨跌家数 {breadth[0]}/{expected} 分钟，板块涨跌 {boards[0]}/{expected} 分钟"
    if risk:
        summary += "；红灯状态 " + RISK_STATES.get(risk.get("state"), str(risk.get("state")))
    return _dataset("intraday", label, source, cadence, status, summary, complete=min(breadth[0], boards[0]),
                    total=expected, latest=risk_day, collected_at=_iso(latest), details=details)


def _calendar_dataset(open_days, today):
    future = [day for day in open_days if day > today]
    end = open_days[-1] if open_days else None
    horizon = (date.fromisoformat(today) + timedelta(days=30)).isoformat()
    status = "BAD" if not future else "WARN" if end < horizon else "OK"
    return _dataset("calendar", "交易日历", "Tushare trade_cal", "每 7 天核对", status,
                    f"覆盖至 {end}，今天{'是' if today in open_days else '不是'}交易日" if end else "没有交易日历",
                    latest=end)


def _schedule(jobs, open_days, now):
    """The three scheduled runs of each recent trading day: the job that ran, or whether it is still to come."""
    today = now.date().isoformat()
    newest = {}
    for job in reversed(jobs):
        newest[(job["scheduled_date"], job["mode"])] = job
    rows = []
    for day in reversed([day for day in open_days if day <= today][-SCHEDULE_DAYS:]):
        cells = []
        for mode, clock in ACTIVE_MODES.items():
            job = newest.get((day, mode))
            start, end = WINDOWS[mode]
            if job:
                state = job["status"]
            elif day == today and now.time() < start:
                state = "UPCOMING"
            elif day == today and now < datetime.combine(now.date(), end, CHINA) + GRACE:
                state = "DUE"
            else:
                state = "MISSED"
            cells.append(dict(mode=mode, label=clock + " " + WINDOW_NAMES[mode], state=state,
                              attention=state in ("MISSED", "FAILED", "CANCELLED") or bool(job and job["attention"]),
                              job_id=job["job_id"] if job else None,
                              text=(job["issues"] or job["notes"] or [""])[0] if job else ""))
        rows.append(dict(day=day, cells=cells,
                         operator_runs=sum(job["operator"] and job["scheduled_date"] == day for job in jobs)))
    return rows


def _maintenance_dataset(schedule, jobs):
    label, source, cadence = "定时维护任务", "worker 维护队列", "交易日 05:00、10:00、14:15"
    if not schedule:
        return _dataset("maintenance", label, source, cadence, "UNKNOWN", "交易日历里没有已开始的交易日")
    day = schedule[0]
    cells = [cell for cell in day["cells"] if cell["state"] not in ("UPCOMING", "DUE")]
    broken = [cell for cell in cells if cell["state"] in ("MISSED", "FAILED", "CANCELLED")]
    flagged = [cell for cell in cells if cell["attention"] and cell not in broken]
    words = {"MISSED": "没有执行", "FAILED": "失败", "CANCELLED": "被取消"}
    details = [f"{cell['label']}{words[cell['state']]}" for cell in broken]
    details += [f"{cell['label']}：{cell['text']}" for cell in flagged]
    finished = [job["finished_at"] for job in jobs if job["finished_at"]]
    return _dataset("maintenance", label, source, cadence, "BAD" if broken else "WARN" if flagged else "OK",
                    f"{day['day']} 已到期的 {len(cells)} 个窗口中 {len(cells) - len(broken) - len(flagged)} 个正常完成"
                    + (f"，手动补采 {day['operator_runs']} 次" if day["operator_runs"] else ""),
                    complete=len(cells) - len(broken) - len(flagged), total=len(cells), latest=day["day"],
                    collected_at=max(finished, default=None), details=details)


def _scope(code, held, pending, tier, admitted):
    if code in held:
        return "HELD"
    if code in pending:
        return "PENDING"
    if tier == "ENTRY_READY":
        return "ENTRY"
    return "ADMITTED" if admitted else "CATALOG"


def read_overview(ledger, calendar=(), *, mapping_file=None, paused=lambda: False, now=None):
    """Everything the collection page shows, from stored data only."""
    now = (now or datetime.now(CHINA)).astimezone(CHINA)
    today = now.date().isoformat()
    path = Path(mapping_file) if mapping_file else Path(os.environ.get("APP_MAPPING_FILE", "/app/data/etf-mapping.json"))
    mapping = live_mapping(ledger, path, now)
    open_days = _open_days(ledger, calendar)
    past = [day for day in open_days if day < today]
    window, due = collection_window(open_days, now)
    try:
        from .etf_mapping_overview import read_overview as mapping_overview
        overview = mapping_overview(ledger, calendar, mapping_file=mapping_file, now=now)
    except (ValueError, KeyError, TypeError, ArithmeticError):
        overview = None
    tiers = {row["code"]: row["tier"] for row in overview["tables"]["whitelist"]} if overview else {}
    research = research_products(mapping, now)
    held, pending = account_products(ledger)
    catalog = mapping.get("products") or {}
    codes = sorted(set(research) | held | pending)
    stored = stored_rows(ledger, codes, now) if codes else ({}, {})
    admitted = {code for code, product in catalog.items()
                if isinstance(product, dict) and product_entry_reason(product, now) is None}
    started = today in open_days and now.time() >= COLLECT[0][0]
    risk_day = today if started else past[-1] if past else None
    state = _read_state(ledger, now, risk_day)
    rows = []
    for code in codes:
        product = catalog.get(code) if isinstance(catalog.get(code), dict) else {}
        scope = _scope(code, held, pending, tiers.get(code), code in admitted)
        row = product_history(code, product, stored[0].get(code, ()), window, due, past[-PERIOD:], past[-40:], now,
                              state["receipts"].get(code), measure=scope in CRITICAL)
        row.update(name=product.get("name"), scope=scope)
        rows.append(row)
    rows.sort(key=lambda row: (row["state"] not in FAULTS, SCOPES.index(row["scope"]), row["state"] == "READY", row["code"]))
    schedule = _schedule(state["jobs"], open_days, now)
    datasets = [_history_dataset(rows, window, due), _readings_dataset(rows), _pool_dataset(overview),
                _members_dataset(mapping, now), _weights_dataset(mapping, now, overview),
                *_catalog_datasets(mapping, past, now, admitted),
                _risk_dataset(state, risk_day, today, now), _maintenance_dataset(schedule, state["jobs"]),
                _calendar_dataset(open_days, today)]
    issues = [dict(level=item["status"], key=item["key"], label=item["label"], text=item["summary"],
                   details=item["details"]) for item in datasets if item["status"] in ("BAD", "WARN")]
    gate = MaintenanceQueue(ledger, open_days, paused=paused).backfill_gate(now=now)
    targets = select_targets(ledger, mapping, open_days, now, stored=stored)
    batches = -(-len(targets) // MAX_PRODUCTS)
    reason = gate["reason"] or (None if targets else "NO_TARGETS")
    return dict(
        meta=dict(environment=ledger.settings.env, namespace=ledger.ns, generated_at=now.isoformat(),
                  mapping_version=mapping.get("version"), today=today, trading_day=today in open_days,
                  window=dict(first=window[0].isoformat() if window else None,
                              last=window[-1].isoformat() if window else None, sessions=len(window), due=due),
                  overview_available=overview is not None),
        verdict=dict(state="BAD" if any(item["level"] == "BAD" for item in issues) else "WARN" if issues else "OK",
                     bad=sum(item["level"] == "BAD" for item in issues),
                     warn=sum(item["level"] == "WARN" for item in issues), issues=issues),
        datasets=datasets, etfs=[_compact(row) for row in rows], schedule=schedule, jobs=state["jobs"][:JOBS_SHOWN],
        backfill=dict(allowed=reason is None, reason=reason, targets=len(targets), batches=batches,
                      requests=2 * batches, used_today=gate["used_today"], daily_limit=gate["daily_limit"],
                      active=gate["active"]))


def submit_backfill(ledger, calendar, body, *, paused=lambda: False, now=None):
    """Queue the operator history backfill; the same request id returns the job it created."""
    if not isinstance(body, dict) or set(body) != {"request_id"}:
        raise ValueError("backfill takes a request id only")
    return MaintenanceQueue(ledger, _open_days(ledger, calendar), paused=paused).history_backfill(
        body["request_id"], now=now)
