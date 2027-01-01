"""行情与数据采集：统一只读聚合监控（四张状态卡、四层准入、互斥归因、四时钟与快照校验导出）。

第一期边界：仅读取持久库数据，零新增供应商请求；不改调度、交易门槛与风控。
历史帧优先使用 ranks.evidence 与 batch 引用；关联观测严格限制 available_at <= decision_at
且匹配同一 ns、symbol、batch_id，严禁用当前最新报价回填历史原因。
"""
from collections import defaultdict
from contextlib import contextmanager
from datetime import date, datetime, time, timedelta
import csv
from io import StringIO
import os
import shutil
from urllib.parse import parse_qs

from modules.strategy_hermes.ledger import fingerprint
from modules.strategy_hermes.simulator import CHINA, moment
from modules.stock_penetration import board_research
from modules.stock_penetration.board_export import Download, LowDisk
from modules.stock_penetration.dual_rank import number, pool
from modules.stock_penetration.dual_service import config as dual_config
from modules.stock_penetration.sampling import _json
from modules.stock_penetration.universe import load_status_as_of

API_ROOT = "/api/v2/workspace"
RULE_VERSION = "dual-v1.1"          # 与 dual_rank.VERSION 一致；历史规则无法解析时细分结论标待核
FRESH_SECONDS = 10                  # 双账户报价时效（dual_rank.fresh）
SKEW_SECONDS = 5                    # 股基同步阈值（dual_rank.rank PAIR_SKEW）
PAGE_SIZE_DEFAULT = 25
EXPORT_MAX_ROWS = 5000
MEMORY_LIMIT = 4 * 1024 * 1024

# 互斥主因优先级（从高到低，仅用于可加总图表展示，不改变交易判定）。
DIAG_PRIORITY = ("EVIDENCE_INCOMPLETE", "NO_USABLE_QUOTE", "NO_USABLE_PARENT", "QUALITY_INVALID",
                 "TIME_ORDER_INVALID", "BEFORE_RANK", "PARENT_STALE", "STOCK_STALE",
                 "PAIR_SKEW", "PRICE_FIELDS_INVALID")
DIAG_LABELS = {
    "EVIDENCE_INCOMPLETE": ("历史证据待核", "unknown"),
    "NO_USABLE_QUOTE": ("未获得可用个股报价", "danger"),
    "NO_USABLE_PARENT": ("未获得可用母基报价", "danger"),
    "QUALITY_INVALID": ("行情质量不合格", "danger"),
    "TIME_ORDER_INVALID": ("行情时钟异常", "danger"),
    "BEFORE_RANK": ("报价早于有效窗口", "warning"),
    "PARENT_STALE": ("母基报价超时", "warning"),
    "STOCK_STALE": ("个股报价超时", "warning"),
    "PAIR_SKEW": ("股基时间错位", "warning"),
    "BOOK_SKEW": ("盘口时间错位", "warning"),
    "PRICE_FIELDS_INVALID": ("价格字段无效", "danger"),
}
# 卡片联动过滤键（非诊断码）：
CARD_FILTERS = {"QUOTE_GAP", "NOT_READY", "DAILY_REF_MISSING", "REQUEST_FAILED"}
QUOTE_GAP_CODES = {"NO_USABLE_QUOTE", "NO_USABLE_PARENT", "QUALITY_INVALID", "TIME_ORDER_INVALID",
                   "BEFORE_RANK", "PARENT_STALE", "STOCK_STALE", "PAIR_SKEW", "BOOK_SKEW", "PRICE_FIELDS_INVALID"}
PARENT_CODES = {"NO_USABLE_PARENT", "PARENT_STALE"}

# 第 2 层（基础资料齐全）排除码。ADV5_DATA_MISSING 为现行 load_adv5 实际落库码，
# ADV5_INSUFFICIENT_HISTORY / ADV5_MISSING 为方案别名，一并兼容。
LAYER2_CODES = {"STATUS_UNKNOWN", "ADV5_INSUFFICIENT_HISTORY", "ADV5_MISSING", "ADV5_DATA_MISSING",
                "STOCK_QUOTE_MISSING", "STOCK_QUOTE_BAD_TIME", "STOCK_QUOTE_FUTURE", "STOCK_QUOTE_STALE",
                "STOCK_QUOTE_FIELDS_MISSING", "STOCK_QUOTE_INVALID_VALUES", "STOCK_ETF_SKEW_EXCEEDED"}
# 第 3 层（静态准入通过）排除码。ADV5_BELOW_THRESHOLD 为现行实际落库码，ADV5_BELOW_MIN 为方案别名。
LAYER3_CODES = {"OUT_OF_SCOPE", "EXCLUDED_ST", "EXCLUDED_HALTED", "NO_NORMAL_PRICE_LIMIT",
                "ADV5_BELOW_MIN", "ADV5_BELOW_THRESHOLD", "CHASE_GAIN_EXCEEDED", "AT_LIMIT_UP"}
# 正常业务筛选（灰色展示，不属于采集异常）：红灯、分数不足、弱于母基、席位或资金不足等。
BUSINESS_REASONS = {"NOT_RISING", "WEAKER_THAN_ETF", "ETF_CHASE", "DEFENSIVE_GATE", "DRIFT", "CHASE",
                    "LOW_E", "WAIT_SECOND", "LATE", "WINDOW_END", "ST", "HALTED", "RED",
                    "SKIP_INTRADAY_SYS_RISK", "SKIP_NON_BULLISH_DAILY_IN_RANGE", "SKIP_ENTRY_FACTS",
                    "SKIP_CHASE_DAY_HIGH", "SKIP_CHASE_DAY_GAIN", "STOCK_PARENT_HIGH", "STOCK_PARENT_GAIN"}
DATA_REASONS = {"QUOTE_STALE", "PAIR_SKEW", "STATUS_UNKNOWN"}

DROP_TO_DIAG = {"NEVER_SEEN": "NO_USABLE", "OLDER_THAN_10S": "STALE", "NOT_AFTER_START": "BEFORE_RANK",
                "QUALITY_INVALID": "QUALITY_INVALID", "TIME_ORDER_INVALID": "TIME_ORDER_INVALID",
                "WINDOW_CLOSED": "NO_USABLE", "IN_FLIGHT": "NO_USABLE",
                "BUDGET_EXHAUSTED": "NO_USABLE", "PROBE_ERROR": "NO_USABLE"}
FETCH_STATUS_LABELS = {
    "SKIPPED_LIVE_ETF_FEED": ("共享", "母基由 5s 实时流覆盖，跳过直采"),
    "DEFERRED_IN_FLIGHT": ("共享", "共享请求处理中，本帧未重复发起"),
    "DEFERRED_BUDGET": ("直采", "预算等待，留给下一窗口"),
    "DEFERRED_WINDOW": ("直采", "采集窗口截止"),
    "FETCH_FAILED": ("直采", "请求失败"),
    "FETCH_EMPTY": ("直采", "请求成功但来源无数据"),
    "FETCHED_STALE": ("直采", "已采到但时效不足"),
}
KNOWN_CHANNELS = ("tickflow:dual:QUOTE", "tickflow:dual:DEPTH", "tickflow:dual:INSTRUMENT",
                  "tickflow:quotes", "tushare:stock_st", "tushare:suspend_d", "tushare:etf_basic",
                  "tushare:stock_basic", "kaipanla:018", "kaipanla:041")


class SnapshotChanged(Exception):
    pass


class QueryError(Exception):
    pass


def _iso(value):
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.astimezone(CHINA).isoformat()
    return str(value)


def _pct(values, pct):
    """最近秩百分位，与 dual_view.latency_p95 同口径。"""
    if not values:
        return None
    ordered = sorted(values)
    return ordered[(len(ordered) * pct - 1) // 100]


def _stats(values):
    return dict(p50=_pct(values, 50), p95=_pct(values, 95), max=max(values) if values else None,
                count=len(values))


def parse_params(query, *, for_export=False):
    q = parse_qs(query or "", keep_blank_values=True, max_num_fields=20, strict_parsing=True)
    if any(len(v) != 1 for v in q.values()):
        raise QueryError("duplicate parameter")
    p = {k: v[0] for k, v in q.items()}
    allowed = {"trade_date", "asset_type", "report_id", "only_issues", "q", "frame_key", "issue_code",
               "cursor", "page_size", "snapshot_version", "log_cursor"}
    if set(p) - allowed:
        raise QueryError("unsupported parameter: " + sorted(set(p) - allowed)[0])
    out = dict(trade_date=None, asset_type="all", report_id=None, only_issues=True, q="",
               frame_key=None, issue_code=None, cursor=0, page_size=PAGE_SIZE_DEFAULT,
               snapshot_version=None, log_cursor=None)
    if "trade_date" in p:
        out["trade_date"] = date.fromisoformat(p["trade_date"]).isoformat()
    if p.get("asset_type", "all") not in ("all", "etf", "stock"):
        raise QueryError("asset_type")
    out["asset_type"] = p.get("asset_type", "all")
    for key, limit in (("report_id", 64), ("frame_key", 64), ("q", 40), ("snapshot_version", 64)):
        if key in p:
            if len(p[key]) > limit:
                raise QueryError(key)
            out[key] = p[key] or None
    if "only_issues" in p:
        if p["only_issues"] not in ("true", "false"):
            raise QueryError("only_issues")
        out["only_issues"] = p["only_issues"] == "true"
    if "issue_code" in p and p["issue_code"]:
        if p["issue_code"] not in DIAG_PRIORITY and p["issue_code"] not in CARD_FILTERS and p["issue_code"] != "PARENT_ISSUE":
            raise QueryError("issue_code")
        out["issue_code"] = p["issue_code"]
    for key in ("cursor", "page_size", "log_cursor"):
        if key in p and p[key]:
            try:
                value = int(p[key])
            except ValueError:
                raise QueryError(key) from None
            if key == "page_size" and not 1 <= value <= 100:
                raise QueryError("page_size")
            if key != "page_size" and value < 0:
                raise QueryError(key)
            out[key] = value
    if for_export and out["page_size"] > EXPORT_MAX_ROWS:
        raise QueryError("export rows")
    return out


def _obs_norm(raw):
    """把 evidence（无 payload）或观测行统一为时钟字典。"""
    if not raw:
        return None
    if "source" in raw:
        return dict(source=raw.get("source"), received=raw.get("received"), available=raw.get("available"),
                    quality=raw.get("quality"), batch=raw.get("batch"), payload=raw.get("payload"))
    return dict(source=_iso(raw.get("source_at")), received=_iso(raw.get("received_at")),
                available=_iso(raw.get("available_at")), quality=raw.get("quality"),
                batch=raw.get("batch_id"), payload=_json(raw.get("payload")))


def _clock_ok(obs, decision, ranked):
    """返回 (ok, hits)：时钟单调、同日、晚于锁榜、时效 <=10s。"""
    hits = []
    if not obs or not obs.get("source"):
        return False, hits
    try:
        src, rec, av = moment(obs["source"]), moment(obs["received"]), moment(obs["available"])
    except (ValueError, TypeError, KeyError):
        return False, ["TIME_ORDER_INVALID"]
    if obs.get("quality") not in (None, "VALID"):
        hits.append("QUALITY_INVALID")
    if src.date() != decision.date() or not src <= rec <= av <= decision:
        hits.append("TIME_ORDER_INVALID")
        return False, hits
    if ranked is not None and src <= ranked:
        hits.append("BEFORE_RANK")
    if (decision - src).total_seconds() > FRESH_SECONDS:
        hits.append("STALE")
    return not hits, hits


def _price_ok(payload, side):
    if not isinstance(payload, dict):
        return None
    keys = ("price_cny", "pre_close_cny") if side == "stock" else ("price_cny",)
    values = [number(payload.get(k)) for k in keys]
    if side == "parent":
        values.append(number(payload.get("pre_close_cny") or payload.get("prev_close")))
    return all(v > 0 for v in values)


def classify(row, q, b, decision, ranked, diag_stock, diag_parent, candidate):
    """单证券互斥归因：返回 (diag_codes 全量命中, primary_diag, evidence_status, side_of_primary)。

    保留原始交易 reason 不变；监控层独立输出诊断。历史证据不足时单列待核，
    严禁把缺母基证据的行全部归因为个股自身超时。
    """
    hits = []          # (code, side)
    q_ok, q_hits = _clock_ok(q, decision, ranked)
    b_ok, b_hits = _clock_ok(b, decision, ranked)
    for side, ok, side_hits in (("stock", q_ok, q_hits), ("parent", b_ok, b_hits)):
        for h in side_hits:
            code = ("STOCK_STALE" if side == "stock" else "PARENT_STALE") if h == "STALE" else h
            hits.append((code, side))
    skew = None
    if q and b and q.get("source") and b.get("source"):
        try:
            skew = abs((moment(q["source"]) - moment(b["source"])).total_seconds())
            if skew > SKEW_SECONDS:
                hits.append(("PAIR_SKEW", "pair"))
        except (ValueError, TypeError):
            skew = None
    has_e = "E" in row
    if q is None:
        if diag_stock:
            mapped = DROP_TO_DIAG.get(diag_stock.get("drop_code"), "NO_USABLE")
            code = {"NO_USABLE": "NO_USABLE_QUOTE", "STALE": "STOCK_STALE"}.get(mapped, mapped)
            hits.append((code, "stock"))
        else:
            hits.append(("EVIDENCE_INCOMPLETE", "stock"))
    if b is None:
        if diag_parent:
            mapped = DROP_TO_DIAG.get(diag_parent.get("drop_code"), "NO_USABLE")
            code = {"NO_USABLE": "NO_USABLE_PARENT", "STALE": "PARENT_STALE"}.get(mapped, mapped)
            hits.append((code, "parent"))
        else:
            hits.append(("EVIDENCE_INCOMPLETE", "parent"))
    if not has_e and q is not None and b is not None and q_ok and b_ok and not hits:
        # 时钟全部合格却没有有效 E：价格字段无效（需 payload 证据），否则待核。
        pq = _price_ok(q.get("payload"), "stock")
        pb = _price_ok(b.get("payload"), "parent")
        p0 = number(candidate.get("p0")) if candidate else None
        b0 = number(candidate.get("b0")) if candidate else None
        if pq is False or pb is False or (p0 is not None and p0 <= 0) or (b0 is not None and b0 <= 0):
            hits.append(("PRICE_FIELDS_INVALID", "stock"))
        elif pq is None or pb is None:
            hits.append(("EVIDENCE_INCOMPLETE", None))
    if not hits:
        if has_e:
            return [], None, "FULL", None
        hits.append(("EVIDENCE_INCOMPLETE", None))
    codes = list(dict.fromkeys(code for code, _ in hits))
    primary = min(codes, key=DIAG_PRIORITY.index)
    side = next((s for c, s in hits if c == primary), None)
    if q is not None and b is not None:
        evidence = "FULL"
    elif diag_stock or diag_parent:
        evidence = "DIAG"
    elif q is not None or b is not None:
        evidence = "PARTIAL"
    else:
        evidence = "MISSING"
    return codes, primary, evidence, side


def _segments(q, decision):
    """四时钟三段与总耗时；缺项断段，负值保留并标异常，禁止归零。"""
    if not q or not q.get("source"):
        return None
    try:
        src = moment(q["source"])
        rec = moment(q["received"]) if q.get("received") else None
        av = moment(q["available"]) if q.get("available") else None
    except (ValueError, TypeError):
        return None
    seg = [(rec - src).total_seconds() if rec else None,
           (av - rec).total_seconds() if rec and av else None,
           (decision - av).total_seconds() if av else None]
    total = (decision - src).total_seconds()
    return dict(source=q["source"], received=q.get("received"), available=q.get("available"),
                decision=decision.isoformat(), segments=seg, total=round(total, 6),
                negative=any(s is not None and s < 0 for s in seg) or total < 0,
                missing=[i for i, s in enumerate(seg) if s is None])


def _reuse_label(diag_entry, stats_requests, batch):
    if diag_entry and diag_entry.get("fetch_status"):
        label, note = FETCH_STATUS_LABELS.get(diag_entry["fetch_status"], ("直采", ""))
        return label, note
    if batch and stats_requests:
        for item in stats_requests:
            if item.get("batch") == batch:
                return "直采", "本帧请求回执"
    if batch:
        return "缓存", "复用已存观测"
    return "未记录", ""


def _market_phase(day, today, open_days, now):
    if day != today:
        return "HISTORY"
    if day not in open_days:
        return "HOLIDAY"
    if now.time() < time(9, 30):
        return "PRE_OPEN"
    if time(9, 30) <= now.time() <= time(11, 30) or time(13) <= now.time() <= time(15):
        return "TRADING"
    return "CLOSED"


def _etf_names(conn, codes, now):
    if not codes:
        return {}
    rows = conn.execute("""SELECT DISTINCT ON (entity_key) entity_key, body->>'name'
        FROM supplier_reference_rows WHERE dataset='etf_basic' AND entity_key=ANY(%s) AND observed_at<=%s
        ORDER BY entity_key, observed_at DESC, business_date DESC""", (sorted(codes), now)).fetchall()
    return dict(rows)


def _daily_coverage(conn, codes, window_days):
    """ETF 20 日日线覆盖（只读 supplier_daily_bars）。"""
    if not codes or not window_days:
        return {}
    rows = conn.execute("""SELECT code, count(DISTINCT trade_date), max(trade_date)
        FROM supplier_daily_bars WHERE code=ANY(%s) AND trade_date=ANY(%s::date[]) AND close IS NOT NULL
        GROUP BY code""", (sorted(codes), window_days)).fetchall()
    return {code: dict(days=n, latest=_iso(latest)) for code, n, latest in rows}


def build(conn, ledger, calendar, params, *, now=None):
    """单事务内联聚合：四卡 + 漏斗 + 归因 + 四时钟 + 第 1 页明细 + 日志摘要。"""
    from modules.strategy_hermes import module_policies as mp
    ns = ledger.ns
    now = now or conn.execute("SELECT transaction_timestamp()").fetchone()[0].astimezone(CHINA)
    today = now.date().isoformat()
    open_days = sorted({str(d)[:10] for d in calendar or ()}) or [
        r[0].isoformat() for r in conn.execute(
            "SELECT cal_date FROM supplier_trade_calendar WHERE exchange='SSE' AND is_open ORDER BY 1")]
    reached = [d for d in open_days if d <= today]
    day = params["trade_date"] or (reached[-1] if reached else today)
    phase = _market_phase(day, today, set(open_days), now)
    if params["trade_date"] and day not in open_days:
        phase = "HOLIDAY"

    mode, exp = dual_config()
    scheduled_mode = None
    if mp.managed(ledger):
        try:
            snap = mp.snapshot(conn, ns)
            mode, exp = mp.dual_settings(snap[mp.DUAL]["current"])
            scheduled = snap[mp.DUAL].get("scheduled")
            scheduled_mode = (scheduled or {}).get("config", {}).get("mode")
        except mp.Error:
            pass

    # ---- 报告与帧选择（默认最新已锁榜报告及其最新已保存帧）----
    reports = [dict(fk=r[0], id=r[1], slot=r[2], status=r[3], planned=_iso(r[4]), ranked=_iso(r[5]),
                    seen=_iso(r[6]), updated=_iso(r[7]), cutoff=_iso(r[8]))
               for r in conn.execute("""SELECT id,report_id,slot,status,planned_at,ranked_at,first_seen_at,
                   job_updated_at,cutoff FROM stk_pen_reports
                   WHERE ns=%s AND trade_date=%s AND mode='FORWARD' AND strategy_version='v1.4'
                   ORDER BY planned_at DESC NULLS LAST, id DESC""", (ns, day))]
    report = None
    if params["report_id"]:
        report = next((r for r in reports if r["id"] == params["report_id"]), None)
        if report is None:
            raise QueryError("report_id")
    else:
        report = next((r for r in reports if r["status"] == "LOCKED" and r["ranked"] and r["seen"]
                       and r["updated"] and r["planned"] and r["cutoff"]), None)
    frames = []
    if report:
        frames = [dict(key=r[0], at=_iso(r[1]), count=r[2], valid=r[3])
                  for r in conn.execute("""SELECT frame_key,decision_at,(summary->>'count')::int,
                      (summary->>'valid')::int FROM stk_dual_frames
                      WHERE ns=%s AND experiment=%s AND report_fk=%s
                      ORDER BY decision_at DESC, frame_key DESC""", (ns, exp, report["fk"]))]
    frame = None
    if frames:
        frame = next((f for f in frames if f["key"] == params["frame_key"]), frames[0]) if params["frame_key"] \
            else frames[0]
        if frame is None:
            raise QueryError("frame_key")
    ranks, summary, decision = {}, {}, None
    if frame:
        row = conn.execute("""SELECT ranks,summary,decision_at FROM stk_dual_frames
            WHERE ns=%s AND experiment=%s AND frame_key=%s""", (ns, exp, frame["key"])).fetchone()
        ranks, summary = _json(row[0]), _json(row[1])
        decision = row[2].astimezone(CHINA)
    ranked = moment(report["ranked"]) if report and report["ranked"] else None
    diag = summary.get("diag_v1") or {}
    diag_datasets = diag.get("datasets") or {}
    diag_missing = {ds: (info.get("missing_symbols") or {}) for ds, info in diag_datasets.items()}
    has_diag = diag.get("diag_version") == "v1" and not diag.get("error")
    stats = summary.get("data") or {}

    # ---- 候选四层漏斗（Top-15 全部原始候选，按 pool() 主来源去重）----
    runs = conn.execute("""SELECT id,etf,status,etf_frozen_quote,checked_count,expected_count
        FROM stk_pen_runs WHERE ns=%s AND report_fk=%s AND is_primary ORDER BY id""",
                        (ns, report["fk"])).fetchall() if report else []
    ranked_runs = [r for r in runs if r[2] == "RANKED"]
    unexpanded_runs = len(runs) - len(ranked_runs)
    cand_rows, signals = [], {}
    if ranked_runs:
        run_ids = [r[0] for r in ranked_runs]
        for rid, sid, pri in conn.execute("""SELECT run_id,sector_id,priority FROM stk_pen_signals
            WHERE ns=%s AND run_id=ANY(%s) AND is_primary""", (ns, run_ids)):
            signals[rid] = (sid, pri)
        etf_by_run = {r[0]: r[1] for r in ranked_runs}
        b0_by_run = {r[0]: (_json(r[3]) or {}).get("price_cny") for r in ranked_runs}
        for rid, code, board, weight, wr, eligible, reasons, fq, adv5, pfr in conn.execute("""SELECT run_id,
            stock_code,board_type,weight,weight_rank,eligible,filter_reasons,frozen_quote,adv5,primary_filter_reason
            FROM stk_pen_candidates WHERE ns=%s AND run_id=ANY(%s)""", (ns, run_ids)):
            sid, pri = signals.get(rid, (None, None))
            cand_rows.append(dict(code=code, etf=etf_by_run[rid], sector=sid, priority=pri, weight=str(weight),
                                  weight_rank=wr, board=board, eligible=eligible, reasons=_json(reasons) or [],
                                  p0=(_json(fq) or {}).get("price_cny"), b0=b0_by_run.get(rid), adv5=str(adv5) if adv5 is not None else None,
                                  primary_filter_reason=pfr, run_id=rid))
    pooled = pool(cand_rows) if cand_rows else {}
    layer1 = set(pooled)
    layer2 = {c for c in layer1 if not (set(pooled[c]["reasons"]) & LAYER2_CODES)}
    layer3 = {c for c in layer2 if not (set(pooled[c]["reasons"]) & LAYER3_CODES)
              and pooled[c]["eligible"] and number(pooled[c]["p0"]) > 0 and number(pooled[c]["b0"]) > 0}
    ready = {c for c in layer3 if c in ranks and "E" in ranks[c]}
    unevaluated = len(layer3 - set(ranks)) if frame else len(layer3)
    stored_total = len(cand_rows)
    checked_total = sum(r[4] or 0 for r in ranked_runs)
    source_status = "FULL" if stored_total >= checked_total else "HISTORY_PARTIAL"
    if not cand_rows and ranked_runs:
        source_status = "HISTORY_MISSING"

    # ---- 持仓 / 在途（与候选分离，各自标时点）----
    accounts, account_at = {}, None
    held, pending = set(), set()
    holdings_source, holdings_at = "current_accounts", None
    if day == today:
        for t, rev, body, at in conn.execute("""SELECT track,revision,body,updated_at FROM stk_dual_accounts
            WHERE ns=%s AND experiment=%s""", (ns, exp)):
            accounts[t] = _json(body)
            account_at = max(account_at or at, at)
        held = {s for a in accounts.values() for s in a.get("positions", {})}
        pending = {s for a in accounts.values() for s in a.get("orders", {})}
        holdings_at = _iso(account_at)
    else:
        holdings_source = "historical_events"
        monitor = conn.execute("""SELECT frame_key,decision_at,summary->'parent_marks' FROM stk_dual_frames
            WHERE ns=%s AND experiment=%s AND day=%s AND report_fk IS NULL
            ORDER BY decision_at DESC LIMIT 1""", (ns, exp, day)).fetchone()
        if monitor:
            held |= set((_json(monitor[2]) or {}).keys())
            holdings_at = _iso(monitor[1])
        for code, side, kind in conn.execute("""SELECT DISTINCT body->>'code',body->>'side',body->>'kind'
            FROM stk_dual_events WHERE ns=%s AND experiment=%s AND occurred_at>=%s AND occurred_at<%s
            AND body->>'code' IS NOT NULL""", (ns, exp, day + "T00:00:00+08:00",
                                              (date.fromisoformat(day) + timedelta(days=1)).isoformat() + "T00:00:00+08:00")):
            if kind in ("SUBMIT", "FILL", "PARTIAL") and side == "BUY":
                pending.add(code)
            held.add(code)
        held -= {None}
        pending -= {None}
    parent_etfs = {pooled[c]["etf"] for c in pooled} | {r["etf"] for r in ranks.values() if r.get("etf")}
    parent_etfs |= {item.get("etf") for a in accounts.values() for group in ("positions", "orders")
                    for item in a[group].values() if item.get("etf")}
    parent_etfs.discard(None)
    universe = set(pooled) | parent_etfs | held | pending
    stock_universe = (set(pooled) | held | pending) - parent_etfs

    # ---- 观测回查（严格 available_at <= decision，匹配 ns/symbol/batch_id）----
    obs_map = {}
    if frame:
        batch_ids = sorted({e.get("batch") for r in ranks.values() for e in (r.get("evidence") or {}).values()
                            if isinstance(e, dict) and e.get("batch")} |
                           {d.get("last_batch_id") for ds in diag_missing.values() for d in ds.values()
                            if d.get("last_batch_id")})
        if batch_ids:
            for ds, sym, bid, sat, rat, aat, qual, payload in conn.execute("""SELECT dataset,symbol,batch_id,
                source_at,received_at,available_at,quality,payload FROM stk_pen_observations
                WHERE ns=%s AND batch_id=ANY(%s) AND dataset IN ('QUOTE','DEPTH','INSTRUMENT')
                AND available_at<=%s""", (ns, batch_ids, decision)):
                obs_map[(ds, sym, bid)] = dict(source_at=sat, received_at=rat, available_at=aat,
                                               quality=qual, batch_id=bid, payload=payload)

    def frame_obs(code, side, entry, rank_row=None):
        ev = ((rank_row if rank_row is not None else ranks.get(code, {})).get("evidence") or {}).get(side)
        if ev:
            norm = _obs_norm(ev)
            full = obs_map.get(("QUOTE", code, ev.get("batch")))
            if full:
                norm["payload"] = _json(full["payload"])
                norm["quality"] = full["quality"]
            return norm
        if entry and entry.get("last_source_at"):
            return dict(source=entry["last_source_at"], received=entry.get("last_received_at"),
                        available=entry.get("last_available_at"), quality=entry.get("quality"),
                        batch=entry.get("last_batch_id"), payload=None)
        return None

    # ---- 逐证券归因与明细 ----
    items = []
    primary_counts = defaultdict(int)
    secondary_counts = defaultdict(int)
    parent_issue_stocks, parent_issue_etfs = set(), set()
    parent_pending_stocks, parent_pending_etfs = set(), set()
    parent_side_counts = defaultdict(int)
    parent_issue_rows = 0
    latency_samples = []
    issue_count = pending_review_count = 0
    depth_required = set(summary.get("depth") or []) | {s for s in pending}
    instrument_required = depth_required | held
    depth_usable = {s for s in depth_required if (ranks.get(s, {}).get("evidence") or {}).get("depth")
                    or (has_diag and s not in diag_missing.get("DEPTH", {}))}
    instrument_usable = {s for s in instrument_required if (ranks.get(s, {}).get("evidence") or {}).get("instrument")
                         or (has_diag and s not in diag_missing.get("INSTRUMENT", {}))}
    status_asof = decision or (datetime.combine(date.fromisoformat(day), time(15), CHINA) if day != today else now)
    status = load_status_as_of(conn, ns, day, sorted(universe), status_asof) if universe else {
        "daily_st_complete": False, "daily_suspend_complete": False, "daily_complete": False,
        "intraday_complete": False, "per_symbol": {}}
    per_status = status.get("per_symbol", {})

    # 持仓 / 在途报价与候选帧分离：读同日最新观测（available_at <= decision），各自标时点。
    held_parent = {}
    for a in accounts.values():
        for group in ("positions", "orders"):
            for sym, item in a[group].items():
                if item.get("etf"):
                    held_parent[sym] = item["etf"]
    extra_codes = sorted((held | pending) - set(ranks) - parent_etfs)
    extra_obs = {}
    if extra_codes and decision:
        for sym, bid, sat, rat, aat, qual, payload in conn.execute("""SELECT DISTINCT ON(symbol)
            symbol,batch_id,source_at,received_at,available_at,quality,payload FROM stk_pen_observations
            WHERE ns=%s AND trade_date=%s AND dataset='QUOTE' AND symbol=ANY(%s) AND available_at<=%s
            ORDER BY symbol,source_at DESC,available_at DESC,id DESC""", (ns, day, extra_codes, decision)):
            extra_obs[sym] = dict(source=_iso(sat), received=_iso(rat), available=_iso(aat),
                                  quality=qual, batch=bid, payload=_json(payload))

    eval_codes = sorted((set(ranks) | set(pooled) | held | pending) - parent_etfs)
    for code in eval_codes:
        r = ranks.get(code, {})
        cand = pooled.get(code)
        reason = r.get("reason")
        diag_stock = diag_missing.get("QUOTE", {}).get(code) if has_diag else None
        parent = r.get("etf") or (cand or {}).get("etf") or held_parent.get(code)
        diag_parent = diag_missing.get("QUOTE", {}).get(parent) if has_diag and parent else None
        q = frame_obs(code, "quote", diag_stock, r) or extra_obs.get(code)
        b = frame_obs(parent, "parent", diag_parent, r) if parent else None
        if code in ranks:
            codes, primary, evidence, side = classify(r, q, b, decision, ranked, diag_stock, diag_parent, cand)
        elif code in held or code in pending:
            # 持仓 / 在途只评估报价健康，不要求 E 分数；缺母基证据同样单列待核。
            q_ok, q_hits = _clock_ok(q, decision, None) if q and decision else (False, [])
            b_ok, b_hits = _clock_ok(b, decision, None) if b and decision else (False, [])
            hits = [("STOCK_STALE" if h == "STALE" else h, "stock") for h in q_hits]
            hits += [("PARENT_STALE" if h == "STALE" else h, "parent") for h in b_hits]
            if q is None:
                hits.append(("NO_USABLE_QUOTE" if diag_stock else "EVIDENCE_INCOMPLETE", "stock"))
            if parent and b is None:
                hits.append(("NO_USABLE_PARENT" if diag_parent else "EVIDENCE_INCOMPLETE", "parent"))
            codes = list(dict.fromkeys(c for c, _ in hits))
            primary = min(codes, key=DIAG_PRIORITY.index) if codes else None
            side = next((s for c, s in hits if c == primary), None)
            evidence = "FULL" if q and (b or not parent) else "DIAG" if diag_stock else "PARTIAL" if q else "MISSING"
        else:
            if code in layer3:
                codes, primary, evidence, side = (["EVIDENCE_INCOMPLETE"], "EVIDENCE_INCOMPLETE", "MISSING", None) \
                    if frame else ([], None, "UNEVALUATED", None)
            else:
                # 静态准入或基础资料剔除：正常业务筛选，不属于采集异常。
                codes, primary, evidence, side = [], None, "STATIC", None
        business = reason in BUSINESS_REASONS and "E" in r
        if business:
            codes, primary, side = [], None, None
        if primary == "EVIDENCE_INCOMPLETE":
            pending_review_count += 1
            if b is None and parent:
                parent_pending_stocks.add(code)
                parent_pending_etfs.add(parent)
        elif primary:
            issue_count += 1
            if primary in PARENT_CODES or (side == "parent" and primary in
                                           {"BEFORE_RANK", "TIME_ORDER_INVALID", "QUALITY_INVALID"}):
                parent_issue_stocks.add(code)
                parent_side_counts[primary] += 1
                parent_issue_rows += 1
                if parent:
                    parent_issue_etfs.add(parent)
        if primary:
            primary_counts[primary] += 1
            for c in codes:
                if c != primary:
                    secondary_counts[c] += 1
        latency = _segments(q, decision) if decision else None
        if latency and not latency["missing"]:
            latency_samples.append(latency)
        skew = None
        if q and b and q.get("source") and b.get("source"):
            try:
                skew = round(abs((moment(q["source"]) - moment(b["source"])).total_seconds()), 6)
            except (ValueError, TypeError):
                skew = None
        st = per_status.get(code, {})
        gate = "ST" if st.get("known_st") else "HALTED" if st.get("known_halted") \
            else "STATUS_UNKNOWN" if not st.get("status_known", False) else "PASS"
        intraday_obs = (q or {}).get("payload") or {}
        intraday_state = intraday_obs.get("trading_status") if isinstance(intraday_obs, dict) else None
        reuse, reuse_note = _reuse_label(diag_stock, stats.get("requests"), (q or {}).get("batch"))
        if code in ready or (primary is None and (code in held or code in pending) and q and decision):
            state, label, tone = "READY", "报价数据就绪", "ok"
        elif business:
            state, label, tone = "BUSINESS", "正常业务筛选", "idle"
        elif evidence == "STATIC":
            state, label, tone = "BUSINESS", "静态/资料剔除", "idle"
        elif primary:
            label, tone = DIAG_LABELS.get(primary, (primary, "unknown"))
            state = "PENDING" if primary == "EVIDENCE_INCOMPLETE" else "ISSUE"
        elif not frame:
            state, label, tone = "IDLE", "未评估", "idle"
        else:
            state, label, tone = "IDLE", "待评估", "idle"
        roles = []
        if code in pooled:
            roles.append("候选")
        if code in held:
            roles.append("持仓")
        if code in pending:
            roles.append("在途")
        items.append(dict(
            code=code, name=None, asset_type="stock", role="/".join(roles) or "候选",
            parents=sorted((cand or {}).get("sources", [])) or ([parent] if parent else []),
            parent=parent, state=state, label=label, tone=tone, reason=reason,
            diag_codes=codes, primary_diag=primary, evidence_status=evidence,
            clocks=latency, skew=skew, skew_threshold=SKEW_SECONDS,
            provider="TickFlow", reuse=reuse, reuse_note=reuse_note,
            daily_status="COMPLETE" if status.get("daily_complete") else "MISSING",
            intraday_status=intraday_state or ("COVERED" if status.get("intraday_complete") else "UNOBSERVED"),
            gate_result=gate, report_id=report["id"] if report else None,
            frame_key=frame["key"] if frame else None, batch_id=(q or {}).get("batch"),
            request_id=next((i.get("request_id") for i in stats.get("requests", [])
                             if code in (i.get("codes") or [])), None),
            rule_version=summary.get("version") or RULE_VERSION,
            depth_required=code in depth_required, depth_usable=code in depth_usable,
            instrument_required=code in instrument_required, instrument_usable=code in instrument_usable,
            detail=dict(reasons=(cand or {}).get("reasons", []), primary_filter_reason=(cand or {}).get("primary_filter_reason"),
                        evidence=r.get("evidence") or {}, diag=diag_stock, parent_diag=diag_parent,
                        weight=(cand or {}).get("weight"), adv5=(cand or {}).get("adv5"),
                        E=r.get("E"), floor=r.get("floor"))))

    # ---- 母 ETF 行（实时报价 + 日线覆盖）----
    # 历史帧严禁用当前最新快照回填：优先取决策时点之前的已存批次；仅无帧的当日监控用实时快照。
    etf_live = {}
    if frame:
        row = conn.execute("""SELECT body->'quotes',collected_at FROM supplier_market_batches
            WHERE provider='tickflow' AND endpoint='quotes' AND scope->>'trade_date'=%s AND collected_at<=%s
            ORDER BY collected_at DESC LIMIT 1""", (day, decision)).fetchone()
        if row:
            etf_live = _json(row[0]) or {}
    if not etf_live and day == today and not frame:
        from modules.strategy_hermes.stage2.market_snapshots import LIVE_ETFS, read_snapshot
        live = read_snapshot(conn, ns, LIVE_ETFS) or {}
        if live.get("trade_date") == day:
            etf_live = live.get("quotes") or {}
    window_days = [d for d in open_days if d < day][-20:]
    etf_daily = _daily_coverage(conn, parent_etfs | {c for c in held if c in parent_etfs}, window_days)
    etf_names = _etf_names(conn, parent_etfs | held, now)
    for code in sorted(parent_etfs | {c for c in held if c not in stock_universe}):
        qraw = etf_live.get(code)
        q = dict(source=qraw.get("observed_at"), received=qraw.get("observed_at"),
                 available=qraw.get("observed_at"), quality=qraw.get("quality", "VALID"),
                 batch=None, payload=qraw) if isinstance(qraw, dict) and qraw.get("observed_at") else None
        ok, hits = _clock_ok(q, decision or now, ranked) if q else (False, [])
        cov = etf_daily.get(code, {})
        days_ok = cov.get("days", 0) >= len(window_days) and bool(window_days)
        diag_entry = diag_missing.get("QUOTE", {}).get(code) if has_diag else None
        if q is None and diag_entry:
            mapped = DROP_TO_DIAG.get(diag_entry.get("drop_code"), "NO_USABLE")
            primary = {"NO_USABLE": "NO_USABLE_PARENT", "STALE": "PARENT_STALE"}.get(mapped, mapped)
            codes = [primary]
            evidence = "DIAG"
        elif q is None:
            primary, codes, evidence = ("EVIDENCE_INCOMPLETE" if frame else None), \
                (["EVIDENCE_INCOMPLETE"] if frame else []), "MISSING"
        elif not ok:
            codes = [("PARENT_STALE" if h == "STALE" else h) for h in hits]
            primary = min(codes, key=DIAG_PRIORITY.index) if codes else None
            evidence = "FULL"
        else:
            primary, codes, evidence = None, [], "FULL"
        if primary == "EVIDENCE_INCOMPLETE":
            pending_review_count += 1
        elif primary:
            issue_count += 1
            primary_counts[primary] += 1
            if primary in PARENT_CODES:
                parent_side_counts[primary] += 1
                parent_issue_rows += 1
                parent_issue_etfs.add(code)
        state = "READY" if ok and days_ok else "ISSUE" if primary and primary != "EVIDENCE_INCOMPLETE" \
            else "PENDING" if primary else "ISSUE" if ok and not days_ok else "IDLE"
        if primary:
            label, tone = DIAG_LABELS.get(primary, (primary, "unknown"))
        elif state == "READY":
            label, tone = "日线与报价就绪", "ok"
        elif ok and not days_ok:
            label, tone = "日线覆盖缺口", "warning"
        else:
            label, tone = ("未评估", "idle") if not frame else ("待核", "unknown")
        latency = _segments(q, decision or now) if q else None
        if latency and not latency["missing"]:
            latency_samples.append(latency)
        reuse, reuse_note = _reuse_label(diag_entry, stats.get("requests"), None)
        if code in etf_live:
            reuse, reuse_note = "共享", "ETF 实时流快照"
        items.append(dict(
            code=code, name=etf_names.get(code), asset_type="etf",
            role="持仓" if code in held else "母 ETF", parents=[], parent=None,
            state=state, label=label, tone=tone, reason=None, diag_codes=codes, primary_diag=primary,
            evidence_status=evidence, clocks=latency, skew=None, skew_threshold=SKEW_SECONDS,
            provider="TickFlow", reuse=reuse, reuse_note=reuse_note,
            daily_status="COMPLETE" if days_ok else "GAP",
            intraday_status=((qraw or {}).get("trading_status") if isinstance(qraw, dict) else None) or "UNOBSERVED",
            gate_result="PASS", report_id=report["id"] if report else None,
            frame_key=frame["key"] if frame else None, batch_id=None, request_id=None,
            rule_version=RULE_VERSION, depth_required=False, depth_usable=False,
            instrument_required=False, instrument_usable=False,
            detail=dict(daily_days=cov.get("days", 0), daily_expected=len(window_days),
                        latest_bar=cov.get("latest"), diag=diag_entry)))

    board_research.names(conn, ns, [i for i in items if i["asset_type"] == "stock"], now)
    for i in items:
        if i["asset_type"] == "etf" and not i["name"]:
            i["name"] = etf_names.get(i["code"])

    # ---- 请求回执（选中日及此前两个交易日；ns 归属链路）----
    log_days = [d for d in open_days if d <= day][-3:] or [day]
    log_start = datetime.combine(date.fromisoformat(log_days[0]), time.min, CHINA)
    log_end = datetime.combine(date.fromisoformat(day) + timedelta(days=1), time.min, CHINA)
    frame_run_keys = {r[0] for r in conn.execute("""SELECT DISTINCT summary->'data'->>'run_key'
        FROM stk_dual_frames WHERE ns=%s AND day BETWEEN %s AND %s""", (ns, log_days[0], day)) if r[0]}
    job_keys = {r[0] for r in conn.execute("SELECT job_id FROM left_right_backfill_jobs WHERE ns=%s", (ns,))}
    receipts = []
    for run_key, source, key, st, result, started, finished in conn.execute("""SELECT run_key,source,request_key,
        status,result,started_at,finished_at FROM collection_requests
        WHERE started_at>=%s AND started_at<%s ORDER BY started_at DESC, request_key""", (log_start, log_end)):
        body = _json(result) or {}
        if body.get("ns") == ns:
            attribution = "ns"
        elif run_key in frame_run_keys:
            attribution = "frame"
        elif run_key in job_keys:
            attribution = "job"
        else:
            attribution = "unattributed"
        codes = body.get("codes") or []
        kinds = {("etf" if c in parent_etfs or c in etf_names else "stock" if c in stock_universe or c in pooled
                  else "unknown") for c in codes}
        if not codes:
            if source in ("tickflow:quotes", "tushare:etf_basic"):
                kinds = {"etf"}
            elif source in ("tushare:stock_basic", "tushare:stock_st", "tushare:suspend_d"):
                kinds = {"stock"}
        receipts.append(dict(run_key=run_key, source=source, request_key=key, status=st,
                             started_at=_iso(started), finished_at=_iso(finished),
                             elapsed=round((finished - started).total_seconds(), 3) if finished else None,
                             error=body.get("error"), attribution=attribution, codes=codes,
                             asset_kinds=sorted(kinds), day=_iso(started)[:10]))
    ns_receipts = [r for r in receipts if r["attribution"] != "unattributed"]
    day_receipts = [r for r in ns_receipts if r["day"] == day]
    saved = sum(r["status"] == "SAVED" for r in day_receipts)
    failed = sum(r["status"] == "FAILED" for r in day_receipts)
    started = sum(r["status"] == "STARTED" for r in day_receipts)
    unknown = sum(r["status"] not in ("SAVED", "FAILED", "STARTED") for r in day_receipts)
    shared = sum("etf" in r["asset_kinds"] and "stock" in r["asset_kinds"] for r in day_receipts)
    etf_only = sum(r["asset_kinds"] == ["etf"] for r in day_receipts)
    stock_only = sum(r["asset_kinds"] == ["stock"] for r in day_receipts)
    unknown_type = sum("unknown" in r["asset_kinds"] or not r["asset_kinds"] for r in day_receipts)
    failures = [r for r in ns_receipts if r["status"] == "FAILED"]
    covered_sources = sorted({r["source"] for r in ns_receipts})
    audit_coverage = dict(covered=covered_sources,
                          uncovered=[c for c in KNOWN_CHANNELS if c not in covered_sources],
                          unattributed=sum(r["attribution"] == "unattributed" for r in receipts))

    # ---- 四张状态卡 ----
    catalog_codes = {r[0] for r in conn.execute("""SELECT DISTINCT entity_key FROM supplier_reference_rows
        WHERE dataset IN ('stock_basic','etf_basic') AND entity_key=ANY(%s)""", (sorted(universe),))} if universe else set()
    daily_ok = sum(1 for c in universe if per_status.get(c, {}).get("status_known") and c in catalog_codes)
    quote_demand = universe
    quote_valid = set()
    for code in quote_demand:
        if code in parent_etfs:
            qraw = etf_live.get(code)
            q = dict(source=qraw.get("observed_at"), received=qraw.get("observed_at"),
                     available=qraw.get("observed_at"), quality=qraw.get("quality", "VALID")) \
                if isinstance(qraw, dict) and qraw.get("observed_at") else None
            ok, _ = _clock_ok(q, decision or now, ranked) if q else (False, [])
        else:
            r = ranks.get(code, {})
            entry = diag_missing.get("QUOTE", {}).get(code) if has_diag else None
            q = frame_obs(code, "quote", entry) or extra_obs.get(code)
            ok, _ = _clock_ok(q, decision, ranked) if q and decision else (False, [])
        if ok:
            quote_valid.add(code)
    parent_ok = sum(1 for c in parent_etfs if c in quote_valid)
    channel_state = "BAD" if failed else "IDLE" if not (saved + failed) else "WARN" if started else "OK"
    daily_state = "IDLE" if not universe else "BAD" if not status.get("daily_complete") or daily_ok < len(universe) \
        else "OK"
    intraday_state_card = "IDLE" if not quote_demand else "BAD" if not quote_valid and decision \
        else "WARN" if len(quote_valid) < len(quote_demand) else "OK"
    ready_state = "IDLE" if not layer3 and not ranks else "WARN" if pending_review_count or unevaluated \
        else "OK" if ready == layer3 else "WARN"
    nodes = [
        dict(key="channel", title="已记账通道", numerator=saved, denominator=saved + failed, unit="请求回执数",
             state=channel_state, filter_key="REQUEST_FAILED",
             sub_flags=dict(started=started, unknown=unknown, shared=shared, etf_only=etf_only,
                            stock_only=stock_only, unknown_type=unknown_type,
                            audit_coverage=audit_coverage),
             by_asset=dict(etf=dict(numerator=sum(r["status"] == "SAVED" for r in day_receipts if "etf" in r["asset_kinds"]),
                                    denominator=sum(r["status"] in ("SAVED", "FAILED") for r in day_receipts if "etf" in r["asset_kinds"])),
                           stock=dict(numerator=sum(r["status"] == "SAVED" for r in day_receipts if "stock" in r["asset_kinds"]),
                                      denominator=sum(r["status"] in ("SAVED", "FAILED") for r in day_receipts if "stock" in r["asset_kinds"])))),
        dict(key="daily_ref", title="日级资料", numerator=daily_ok, denominator=len(universe), unit="证券",
             state=daily_state, filter_key="DAILY_REF_MISSING",
             sub_flags=dict(st="COMPLETE" if status.get("daily_st_complete") else "MISSING",
                            suspend="COMPLETE" if status.get("daily_suspend_complete") else "MISSING",
                            catalog=dict(complete=len(catalog_codes & universe), total=len(universe)),
                            suspend_note="Tushare suspend_d 为日级覆盖"),
             by_asset=dict(etf=dict(numerator=sum(1 for c in parent_etfs if per_status.get(c, {}).get("status_known") and c in catalog_codes),
                                    denominator=len(parent_etfs)),
                           stock=dict(numerator=sum(1 for c in stock_universe if per_status.get(c, {}).get("status_known") and c in catalog_codes),
                                      denominator=len(stock_universe)))),
        dict(key="intraday_feed", title="盘中行情", numerator=len(quote_valid), denominator=len(quote_demand),
             unit="有效报价", state=intraday_state_card, filter_key="QUOTE_GAP",
             sub_flags=dict(parent=dict(ok=parent_ok, total=len(parent_etfs)),
                            depth=dict(required=len(depth_required), usable=len(depth_usable),
                                       not_required=len(stock_universe - depth_required)),
                            intraday_status="COVERED" if status.get("intraday_complete") else "UNOBSERVED",
                            shared_hits=dict(cached=stats.get("cached", {}), shared=stats.get("shared", {}))),
             by_asset=dict(etf=dict(numerator=parent_ok, denominator=len(parent_etfs)),
                           stock=dict(numerator=len(quote_valid & stock_universe), denominator=len(stock_universe)))),
        dict(key="ready_pool", title="数据就绪", numerator=len(ready), denominator=len(layer3), unit="已评估证券",
             state=ready_state, filter_key="NOT_READY",
             sub_flags=dict(pending_evaluation=unevaluated, pending_review=pending_review_count,
                            daily_ready=daily_ok, quote_ready=len(quote_valid & stock_universe)),
             by_asset=dict(stock=dict(numerator=len(ready), denominator=len(layer3)),
                           etf=dict(numerator=sum(1 for i in items if i["asset_type"] == "etf" and i["state"] == "READY"),
                                    denominator=sum(1 for i in items if i["asset_type"] == "etf")))),
    ]

    # ---- 互斥主因排行（母基项合并展示受影响个股数与涉及母 ETF 数，避免单母基滞后被误读为多通道故障）----
    ranking = []
    if parent_issue_rows:
        ranking.append(dict(code="PARENT_ISSUE", label="母基问题", count=parent_issue_rows,
                            tone="danger", affected_stocks=len(parent_issue_stocks),
                            parent_etfs=sorted(parent_issue_etfs), merged_codes=sorted(PARENT_CODES)))
    for code in DIAG_PRIORITY:
        if code in PARENT_CODES:
            continue
        count = primary_counts.get(code, 0) - parent_side_counts.get(code, 0)
        if count <= 0:
            continue
        label, tone = DIAG_LABELS[code]
        entry = dict(code=code, label=label, count=count, tone=tone)
        if code == "EVIDENCE_INCOMPLETE" and parent_pending_stocks:
            entry.update(label="历史证据待核 · 母基证据缺失", affected_stocks=len(parent_pending_stocks),
                         parent_etfs=sorted(parent_pending_etfs))
        ranking.append(entry)
    secondary = [dict(code=c, label=DIAG_LABELS.get(c, (c, "unknown"))[0], count=n)
                 for c, n in sorted(secondary_counts.items(), key=lambda kv: -kv[1])]

    # ---- 四时钟统计（同一样本集；总耗时 P95 逐样本直接计算，分段 P95 不相加）----
    totals = [s["total"] for s in latency_samples]
    seg_values = [[s["segments"][i] for s in latency_samples if s["segments"][i] is not None] for i in range(3)]
    latency_breakdown = dict(unit="秒", thresholds=dict(quote=FRESH_SECONDS, skew=SKEW_SECONDS),
                             sample_count=len(latency_samples), total=_stats(totals),
                             segments=dict(source_to_received=_stats(seg_values[0]),
                                           received_to_available=_stats(seg_values[1]),
                                           available_to_decision=_stats(seg_values[2])),
                             negative_count=sum(s["negative"] for s in latency_samples),
                             missing_count=sum(bool(s["missing"]) for s in latency_samples))

    # ---- 明细排序 / 过滤 / 分页 ----
    asset = params["asset_type"]
    scoped = [i for i in items if asset == "all" or i["asset_type"] == asset]
    state_rank = {"ISSUE": 0, "PENDING": 1, "BUSINESS": 2, "IDLE": 3, "READY": 4}
    scoped.sort(key=lambda i: (state_rank.get(i["state"], 9),
                               DIAG_PRIORITY.index(i["primary_diag"]) if i["primary_diag"] in DIAG_PRIORITY else 99,
                               i["code"]))
    filtered = _filter_items(scoped, params)
    page = filtered[params["cursor"]:params["cursor"] + params["page_size"]]
    next_cursor = params["cursor"] + params["page_size"] if params["cursor"] + params["page_size"] < len(filtered) else None

    # ---- 快照版本（关键水位指纹，无状态生成）----
    water = conn.execute("""SELECT (SELECT max(decision_at) FROM stk_dual_frames WHERE ns=%s AND day=%s),
        (SELECT count(*) FROM stk_dual_frames WHERE ns=%s AND day=%s),
        (SELECT max(started_at) FROM collection_requests WHERE started_at>=%s AND started_at<%s),
        (SELECT max(finished_at) FROM collection_requests WHERE started_at>=%s AND started_at<%s),
        (SELECT max(updated_at) FROM stk_dual_accounts WHERE ns=%s AND experiment=%s)""",
                         (ns, day, ns, day, log_start, log_end, log_start, log_end, ns, exp)).fetchone()
    snapshot_version = "mc-" + fingerprint([ns, exp, day, asset, report["id"] if report else None,
                                            frame["key"] if frame else None,
                                            [_iso(w) for w in water]])[:24]

    # ---- 结论（五态）----
    if not reports and not frames and not day_receipts and not held:
        level, empty = "IDLE", "NO_SAMPLES"
        verdict_summary = "所选日期暂无采集或报告样本"
    elif phase == "HOLIDAY" and day == today:
        level, empty = "IDLE", "HOLIDAY"
        verdict_summary = "今日休市，保留历史观测"
    elif not universe and not day_receipts:
        level, empty = "IDLE", "NO_DEMAND"
        verdict_summary = "当前无采集需求"
    elif failed or (universe and daily_ok < len(universe)):
        level, empty = "BAD", None
        verdict_summary = f"通道失败 {failed} · 资料缺 {len(universe) - daily_ok}"[:30]
    elif issue_count:
        level, empty = "WARN", None
        verdict_summary = f"{issue_count} 项异常 · {pending_review_count} 项待核"[:30]
    elif pending_review_count:
        level, empty = "WARN", "PENDING_ONLY"
        verdict_summary = f"{pending_review_count} 项历史证据待核"[:30]
    elif not frame and not day_receipts:
        level, empty = "UNKNOWN", None
        verdict_summary = "证据不足，状态待核"
    else:
        level, empty = "OK", None
        verdict_summary = "采集通道与数据就绪正常"

    funnel = dict(layers=[
        dict(key="raw_candidates", label="原始候选", count=len(layer1)),
        dict(key="data_complete", label="基础资料齐全", count=len(layer2)),
        dict(key="static_admitted", label="静态准入通过", count=len(layer3)),
        dict(key="quote_ready", label="报价数据就绪", count=len(ready)),
    ], unevaluated=unevaluated, source_status=source_status, unexpanded_runs=unexpanded_runs,
        on_demand=dict(
            depth=dict(required=sorted(depth_required), usable=sorted(depth_usable),
                       not_required=sorted(stock_universe - depth_required)),
            instrument=dict(required=sorted(instrument_required), usable=sorted(instrument_usable),
                            not_required=sorted(stock_universe - instrument_required))),
        business_exit=dict(target_page="stock-penetration",
                           params=dict(trade_date=day, report_id=report["id"] if report else None)))

    meta = dict(as_of=now.isoformat(), environment=ledger.settings.env, ns=ns, trade_date=day,
                market_phase=phase, current_mode=mode, scheduled_mode=scheduled_mode,
                experiment=exp, selected_report=report, selected_frame=frame,
                reports=reports, frames=frames,
                windows=dict(cards=day, funnel=frame["key"] if frame else None,
                             logs=log_days, holdings=holdings_at, holdings_source=holdings_source),
                audit_coverage=audit_coverage, rule_version=summary.get("version") or RULE_VERSION,
                diag_available=has_diag, snapshot_version=snapshot_version, empty=empty,
                today=today, trading_day=day in open_days)
    verdict = dict(level=level, summary=verdict_summary, issue_count=issue_count,
                   pending_review_count=pending_review_count)
    request_logs = dict(days=log_days, saved=saved, failed=failed, started=started, unknown=unknown,
                        shared=shared, unattributed_ns=audit_coverage["unattributed"],
                        failure_total=len(failures),
                        failures=failures[:PAGE_SIZE_DEFAULT],
                        failure_next_cursor=PAGE_SIZE_DEFAULT if len(failures) > PAGE_SIZE_DEFAULT else None)
    etf_legacy = dict(endpoint=API_ROOT + "/etf-collection",
                      backfill_endpoint=API_ROOT + "/etf-collection/backfill",
                      available=asset in ("all", "etf"))
    return dict(meta=meta, verdict=verdict, nodes=nodes, funnel=funnel,
                attribution=dict(primary_counts=ranking, secondary_counts=secondary),
                latency_breakdown=latency_breakdown,
                items=dict(rows=page, total=len(filtered), next_cursor=next_cursor,
                           page_size=params["page_size"], cursor=params["cursor"],
                           only_issues=params["only_issues"], issue_code=params["issue_code"], q=params["q"]),
                request_logs=request_logs, etf_legacy=etf_legacy,
                _all_items=filtered, _receipts=receipts)


def _filter_items(scoped, params):
    needle = (params["q"] or "").strip().lower()
    issue = params["issue_code"]
    out = []
    for i in scoped:
        if params["only_issues"] and i["state"] not in ("ISSUE", "PENDING"):
            continue
        if issue:
            if issue == "PARENT_ISSUE":
                if i["primary_diag"] not in PARENT_CODES and not (
                        i["primary_diag"] in ("BEFORE_RANK", "TIME_ORDER_INVALID", "QUALITY_INVALID")
                        and i["asset_type"] == "stock"):
                    continue
            elif issue == "QUOTE_GAP":
                if i["primary_diag"] not in QUOTE_GAP_CODES:
                    continue
            elif issue == "NOT_READY":
                if i["state"] not in ("ISSUE", "PENDING", "IDLE") or i["state"] == "READY":
                    continue
            elif issue == "DAILY_REF_MISSING":
                if i["daily_status"] == "COMPLETE" and i["gate_result"] != "STATUS_UNKNOWN":
                    continue
            elif issue == "REQUEST_FAILED":
                continue  # 卡片联动展开日志区，不过滤明细
            elif i["primary_diag"] != issue:
                continue
        if needle and needle not in i["code"].lower() and needle not in (i["name"] or "").lower():
            continue
        out.append(i)
    return out


@contextmanager
def _readonly(ledger):
    with ledger._connect() as conn, conn.transaction():
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        conn.execute("SET LOCAL statement_timeout='10000ms'")
        yield conn


def read(ledger, calendar=(), query=""):
    params = parse_params(query)
    with _readonly(ledger) as conn:
        if not conn.execute("SELECT to_regclass('stk_dual_frames')").fetchone()[0]:
            return dict(meta=dict(empty="NOT_ENABLED", snapshot_version=None), verdict=dict(level="IDLE",
                        summary="双账户模块未启用", issue_count=0, pending_review_count=0),
                        nodes=[], funnel=None, attribution=dict(primary_counts=[], secondary_counts=[]),
                        latency_breakdown=None, items=dict(rows=[], total=0, next_cursor=None),
                        request_logs=None, etf_legacy=dict(endpoint=API_ROOT + "/etf-collection", available=True))
        data = build(conn, ledger, calendar, params)
    data.pop("_all_items", None)
    data.pop("_receipts", None)
    return data


def items(ledger, calendar=(), query=""):
    params = parse_params(query)
    with _readonly(ledger) as conn:
        data = build(conn, ledger, calendar, params)
        if params["snapshot_version"] and params["snapshot_version"] != data["meta"]["snapshot_version"]:
            raise SnapshotChanged()
        if params["log_cursor"] is not None:
            failures = [r for r in data["_receipts"] if r["status"] == "FAILED"
                        and r["attribution"] != "unattributed"]
            start = params["log_cursor"]
            page = failures[start:start + PAGE_SIZE_DEFAULT]
            return dict(request_logs=dict(failures=page, failure_total=len(failures),
                                          next_cursor=start + PAGE_SIZE_DEFAULT if start + PAGE_SIZE_DEFAULT < len(failures) else None),
                        snapshot_version=data["meta"]["snapshot_version"])
        return dict(items=data["items"], snapshot_version=data["meta"]["snapshot_version"])


CSV_COLUMNS = ["代码", "名称", "类型", "角色", "母基", "状态", "主诊断", "原始原因", "次因", "证据状态",
               "源时间", "接收时间", "可用时间", "决策时间", "总耗时秒", "股基差秒", "供应商", "复用方式",
               "日级资料", "盘中状态", "门禁结果", "报告", "帧", "批次", "规则版本"]


def export(ledger, calendar=(), query=""):
    params = parse_params(query, for_export=True)
    with _readonly(ledger) as conn:
        data = build(conn, ledger, calendar, params)
        if params["snapshot_version"] and params["snapshot_version"] != data["meta"]["snapshot_version"]:
            raise SnapshotChanged()
        rows = data["_all_items"][:EXPORT_MAX_ROWS]
    root = os.environ.get("APP_TMP_ROOT")
    if shutil.disk_usage(root or ".").free < int(os.environ.get("STORAGE_MIN_FREE_BYTES", 5 * 2**30)):
        raise LowDisk()
    buf = StringIO(newline="")
    writer = csv.writer(buf)
    meta = data["meta"]
    writer.writerow(CSV_COLUMNS + ["环境", "运行空间", "交易日", "快照版本"])
    for i in rows:
        clocks = i["clocks"] or {}
        writer.writerow([i["code"], i["name"], i["asset_type"], i["role"], "/".join(i["parents"]),
                         i["label"], i["primary_diag"], i["reason"], "/".join(i["diag_codes"]),
                         i["evidence_status"], clocks.get("source"), clocks.get("received"),
                         clocks.get("available"), clocks.get("decision"), clocks.get("total"),
                         i["skew"], i["provider"], i["reuse"], i["daily_status"], i["intraday_status"],
                         i["gate_result"], i["report_id"], i["frame_key"], i["batch_id"], i["rule_version"],
                         meta["environment"], meta["ns"], meta["trade_date"], meta["snapshot_version"]])
    payload = buf.getvalue().encode("utf-8-sig")
    if len(payload) > MEMORY_LIMIT:
        # 大导出经 temp_manager 落盘再读回，保持临时写入统一受控。
        from shared_kernel.temp_manager import TempManager, BudgetError
        from contextlib import ExitStack
        with ExitStack() as stack:
            try:
                job = stack.enter_context(TempManager(root).task())
                path = job.stage("market-collection.csv", StringIO(buf.getvalue()))
                payload = path.read_bytes()
            except BudgetError:
                raise LowDisk() from None
    return Download(payload, "text/csv", f"market-collection-{meta['trade_date']}.csv")
