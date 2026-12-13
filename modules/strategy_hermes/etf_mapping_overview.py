"""Read-only ETF mapping, whitelist, sector penetration, and manual-review overview."""
from collections import defaultdict
from datetime import datetime
from decimal import Decimal
import json
import os
from pathlib import Path
import re
import threading
from urllib.parse import parse_qs
from weakref import WeakKeyDictionary

from . import qmt_position_sync
from .simulator import CHINA, CODE
from .stage2.etf_representativeness import apply_turnover, evaluate_pair_representativeness, freeze_policy
from .stage2.etf_statistics import OBSERVED_SESSIONS, history_window, observed_turnover
from .stage2.maintenance_store import live_mapping
from .stage2.mapping_maintenance import BOND_REFERENCES
from .stage2.member_history import usable_members
from .stage2.penetration import missing_strategy_weights, product_entry_reason, weights as parse_weights
from .stage2.product_admission import rejection_reason as admission_rejection_reason

EXPORT_DATASETS = ("manual_actions", "sectors", "whitelist", "qmt_whitelist")
_CACHE = WeakKeyDictionary()
_CACHE_LOCK = threading.Lock()

_REASON_LABELS = {
    "RULE_REVIEW_REQUIRED": "产品规则待人工复核",
    "SETTLEMENT_RULE_CONFLICT": "结算规则冲突待核验",
    "PRODUCT_IDENTITY_INVALID": "缺少跟踪指数或代码异常",
    "PRODUCT_IDENTITY_UNVERIFIED": "目录或上市日期未到可用时点",
    "PRODUCT_RULE_UNVERIFIED": "交易规则待核验",
    "TRADE_UNIT_UNVERIFIED": "交易单位待核验",
    "PRODUCT_OUTSIDE_SCOPE": "超出境内被动行业范围",
    "PRODUCT_DELISTED": "已退市",
    "PRODUCT_NOT_LISTED": "未上市或非在市状态",
    "CATALOG_TYPE_UNKNOWN": "目录类型未知",
}

_SECTOR_STATUS_META = (
    ("ENTRY_READY", "已完成穿透（可开仓）", "ok", False),
    ("STATIC_LOW_TURNOVER", "静态达标 · 成交额不足或待补", "brand", False),
    ("BROAD_UNATTRIBUTED", "大板块待人工登记产业归属", "danger", True),
    ("NO_QUALIFIED_ETF", "已覆盖成员 · 尚无达标 ETF", "warning", False),
    ("MEMBERS_UNAVAILABLE", "板块成员待补或不可用", "unknown", True),
)

_NON_INDUSTRY_BROAD_NAMES = frozenset({"超跌", "并购重组", "股权转让", "外贸", "华为概念", "科创板"})
_REVIEWED_CROSS_INDUSTRY_BROAD = {
    "kaipanla:801074": frozenset({
        "000860.SH", "000861.CSI", "000901.SH", "000977.CSI", "399967.SZ",
        "399973.SZ", "399995.SZ", "930598.CSI", "930606.CSI", "931009.CSI",
        "931151.CSI", "931897.CSI", "931994.CSI", "H11054.CSI", "H30199.CSI",
    }),
    "kaipanla:801843": frozenset({
        "000860.SH", "000861.CSI", "000936.CSI", "399019.SZ", "399266.SZ",
        "399285.SZ", "399291.SZ", "399362.SZ", "399389.SZ", "399967.SZ",
        "399973.SZ", "399995.SZ", "930598.CSI", "930721.CSI", "930821.CSI",
        "930851.CSI", "930902.CSI", "930997.CSI", "931079.CSI", "931151.CSI",
        "931160.CSI", "931271.CSI", "931406.CSI", "931469.CSI", "931696.CSI",
        "931994.CSI", "980022.SZ", "980030.SZ", "980092.SZ", "H11054.CSI",
        "H30590.CSI",
    }),
    "kaipanla:801584": frozenset({
        "000042.SH", "000171.CSI", "000300.SH", "000510.SH", "000680.SH",
        "000681.SH", "000682.SH", "000685.SH", "000860.SH", "000861.CSI",
        "000901.SH", "000903.SH", "000905.SH", "000906.SH", "000918.CSI",
        "000936.CSI", "000941.CSI", "000982.SH", "000989.SH", "399012.SZ",
        "399019.SZ", "399102.SZ", "399264.SZ", "399266.SZ", "399276.SZ",
        "399285.SZ", "399291.SZ", "399293.SZ", "399295.SZ", "399296.SZ",
        "399303.SZ", "399324.SZ", "399326.SZ", "399330.SZ", "399348.SZ",
        "399361.SZ", "399362.SZ", "399389.SZ", "399967.SZ", "399971.SZ",
        "399973.SZ", "399975.SZ", "930606.CSI", "930641.CSI", "930651.CSI",
        "930697.CSI", "930713.CSI", "930721.CSI", "930821.CSI", "930851.CSI",
        "930901.CSI", "930902.CSI", "931009.CSI", "931071.CSI", "931079.CSI",
        "931139.CSI", "931151.CSI", "931159.CSI", "931160.CSI", "931165.CSI",
        "931271.CSI", "931406.CSI", "931469.CSI", "931590.CSI", "931591.CSI",
        "931695.CSI", "931696.CSI", "931775.CSI", "931865.CSI", "931994.CSI",
        "932066.CSI", "932456.CSI", "950180.CSI", "980017.SZ", "980022.SZ",
        "980030.SZ", "980092.SZ", "H11054.CSI", "H30007.CSI", "H30184.CSI",
        "H30202.CSI", "H30366.CSI", "H30590.CSI",
    }),
}
_AUM_PENDING_RE = re.compile(r"^aum:(\d{4}-\d{2}-\d{2})$")


def _resolve_index_name(idx, idx_etfs, products, catalog_names):
    for code in idx_etfs:
        name = (products.get(code) or {}).get("index_name")
        if isinstance(name, str) and name.strip():
            return name.strip()
    if idx_etfs:
        first = idx_etfs[0]
        etf_name = (products.get(first) or {}).get("name") or catalog_names.get(first)
        if isinstance(etf_name, str) and etf_name.strip():
            cleaned = etf_name.strip()
            return cleaned if not cleaned.endswith("ETF") else f"{cleaned}跟踪指数"
    return idx


def _decode(raw):
    if raw is None:
        return None
    return json.loads(raw) if isinstance(raw, (str, bytes)) else raw


def _regclass(conn, table):
    row = conn.execute("SELECT to_regclass(%s)", (table,)).fetchone()
    return bool(row and row[0])


def _reason_group(reason):
    if not reason:
        return "ADMITTED", "准入白名单"
    if reason in ("RULE_REVIEW_REQUIRED", "SETTLEMENT_RULE_CONFLICT"):
        return reason, _REASON_LABELS[reason]
    if reason.startswith("NAME_EXCLUDED:"):
        kw = reason.split(":", 1)[1]
        if kw in ("QDII", "跨境", "港股", "沪港深", "沪深港", "港深", "恒生"):
            return "NAME_CROSS_BORDER", "跨境 / 港股类剔除"
        if kw in ("债", "货币"):
            return "NAME_BOND_MONEY", "债券 / 货币类剔除"
        if kw in ("增强", "主动", "量化"):
            return "NAME_ACTIVE_ENHANCED", "增强 / 主动 / 量化剔除"
        if kw in ("黄金", "白银", "原油", "期货", "商品"):
            return "NAME_COMMODITY", "商品 / 期货类剔除"
        if kw in ("北证", "北交"):
            return "NAME_BSE", "北交所类剔除"
        return "NAME_EXCLUDED_OTHER", f"名称规则剔除（{kw}）"
    if reason.startswith("CATALOG_TYPE_"):
        kind = reason.split("CATALOG_TYPE_", 1)[1]
        return reason, f"目录分类非纯境内（{kind}）"
    return reason, _REASON_LABELS.get(reason, reason)


def _merge_open_days(conn, calendar, now):
    days = {str(d) for d in (calendar or ()) if d}
    cutoff = now.astimezone(CHINA).date()
    if _regclass(conn, "supplier_trade_calendar"):
        rows = conn.execute(
            "SELECT cal_date FROM supplier_trade_calendar WHERE exchange='SSE' AND is_open AND cal_date<=%s",
            (cutoff,),
        ).fetchall()
        days.update(row[0].isoformat() for row in rows if row and row[0])
    return sorted(days)


def _read_db_state(ledger, calendar, now, *, include_catalog=True):
    with ledger._connect() as conn, conn.transaction():
        conn.execute("SET TRANSACTION READ ONLY")
        open_days = _merge_open_days(conn, calendar, now)
        mapping_meta = (None, None)
        if _regclass(conn, "maintained_mappings"):
            row = conn.execute(
                "SELECT version,available_at FROM maintained_mappings WHERE ns=%s AND available_at<=%s "
                "ORDER BY available_at DESC,version DESC LIMIT 1",
                (ledger.ns, now),
            ).fetchone()
            if row:
                mapping_meta = (row[0], row[1].astimezone(CHINA).isoformat() if row[1] else None)

        catalog_names = {}
        if include_catalog and _regclass(conn, "supplier_etf_catalog"):
            catalog_names = dict(conn.execute(
                "SELECT code,display_name FROM supplier_etf_catalog WHERE display_name IS NOT NULL"
            ).fetchall())

        held_etfs, pending_buy_etfs, v22_last_event_at = set(), set(), None
        if _regclass(conn, "v22_accounts"):
            row = conn.execute("SELECT body FROM v22_accounts WHERE ns=%s", (ledger.ns,)).fetchone()
            if row:
                body = _decode(row[0]) or {}
                held_etfs = {c for c in (body.get("positions") or {}) if CODE.fullmatch(str(c))}
                for order in body.get("orders") or ():
                    if isinstance(order, dict) and order.get("state") == "PENDING" and order.get("action") == "BUY":
                        if CODE.fullmatch(str(order.get("etf") or "")):
                            pending_buy_etfs.add(order["etf"])
                for item in body.get("queue") or ():
                    if isinstance(item, dict) and CODE.fullmatch(str(item.get("etf") or "")):
                        pending_buy_etfs.add(item["etf"])
                v22_last_event_at = body.get("last_event_at")
        elif _regclass(conn, "cycles"):
            rows = conn.execute(
                "SELECT etf,status FROM cycles WHERE ns=%s AND status=ANY(%s)",
                (ledger.ns, ["OPEN", "WAIT_BUY"]),
            ).fetchall()
            for code, status in rows:
                if CODE.fullmatch(str(code or "")):
                    (held_etfs if status == "OPEN" else pending_buy_etfs).add(code)

        latest_maint = None
        if _regclass(conn, "left_right_backfill_jobs"):
            row = conn.execute(
                """SELECT job_id,status,body->>'mode',body->>'business_date',body->>'scheduled_date',
                          requests_used,request_budget,created_at,finished_at,error_code
                   FROM left_right_backfill_jobs WHERE ns=%s AND body->>'task'='etf_maintenance'
                   ORDER BY created_at DESC LIMIT 1""",
                (ledger.ns,),
            ).fetchone()
            if row:
                latest_maint = dict(
                    job_id=row[0], status=row[1], mode=row[2], business_date=row[3], scheduled_date=row[4],
                    requests_used=row[5], request_budget=row[6],
                    created_at=row[7].astimezone(CHINA).isoformat() if row[7] else None,
                    finished_at=row[8].astimezone(CHINA).isoformat() if row[8] else None,
                    error_code=row[9],
                )

        latest_quote_batch = None
        if _regclass(conn, "supplier_etf_quote_observations"):
            row = conn.execute("SELECT max(batch_id) FROM supplier_etf_quote_observations").fetchone()
            latest_quote_batch = row[0] if row else None

        qmt_snap = None
        if _regclass(conn, "qmt_live_snapshots"):
            row = conn.execute(
                "SELECT body FROM qmt_live_snapshots WHERE ns=%s ORDER BY snapshot_at DESC LIMIT 1",
                (ledger.ns,),
            ).fetchone()
            if row:
                qmt_snap = _decode(row[0])

    qmt_sync_state, _, _ = qmt_position_sync._classify_sync_state(qmt_snap, open_days, now, 60)
    return dict(
        open_days=open_days,
        mapping_meta=mapping_meta,
        catalog_names=catalog_names,
        held_etfs=held_etfs,
        pending_buy_etfs=pending_buy_etfs,
        v22_last_event_at=v22_last_event_at,
        latest_maint=latest_maint,
        latest_quote_batch=latest_quote_batch,
        qmt_snap=qmt_snap,
        qmt_sync_state=qmt_sync_state,
    )


def _format_pct(value):
    if value is None:
        return None
    return round(float(Decimal(str(value)) * Decimal("100")), 2)


def _turnover_summary(sessions, min_sessions, min_amount):
    if not sessions:
        return 0, None, "TURNOVER_UNAVAILABLE"
    amounts = []
    for row in sessions[-OBSERVED_SESSIONS:]:
        try:
            amt = Decimal(str(row["amount_cny"]))
            if amt.is_finite() and amt >= 0:
                amounts.append(amt)
        except (KeyError, TypeError, ValueError, ArithmeticError):
            continue
    if not amounts:
        return 0, None, "TURNOVER_UNAVAILABLE"
    mean = sum(amounts, Decimal(0)) / Decimal(len(amounts))
    mean_str = str(mean.quantize(Decimal("0.01")))
    if len(amounts) < min_sessions:
        return len(amounts), mean_str, "TURNOVER_UNAVAILABLE"
    if mean < min_amount:
        return len(amounts), mean_str, "LOW_TURNOVER_REJECTED"
    return len(amounts), mean_str, "READY"


def _build(ledger, calendar, mapping_file, now):
    db = _read_db_state(ledger, calendar, now)
    path = Path(mapping_file) if mapping_file else Path(os.environ.get("APP_MAPPING_FILE", "/app/data/etf-mapping.json"))
    mapping = live_mapping(ledger, path, now)
    open_days = db["open_days"]
    catalog_names = db["catalog_names"]
    held_etfs = db["held_etfs"]
    pending_buy_etfs = db["pending_buy_etfs"]
    active_sim = held_etfs | pending_buy_etfs

    qmt_snap = db["qmt_snap"] or {}
    qmt_sync_state = db["qmt_sync_state"]
    qmt_allowed = list(qmt_snap.get("allowed_etfs") or [])
    qmt_allowed_set = set(qmt_allowed)
    qmt_strategy_pos = {p["symbol"]: p for p in qmt_snap.get("strategy_positions") or [] if p.get("symbol")}
    qmt_non_strategy_pos = {p["symbol"]: p for p in qmt_snap.get("non_strategy_positions") or [] if p.get("symbol")}

    policy_warning = None
    try:
        policy = freeze_policy(mapping, now, mode=os.environ.get("ETF_REPRESENTATIVENESS_MODE", "V3_ENFORCE"))
    except ValueError as exc:
        policy_warning = str(exc)
        policy = freeze_policy(
            {**mapping, "candidate_pool": None},
            now,
            mode=os.environ.get("ETF_REPRESENTATIVENESS_MODE", "V3_ENFORCE"),
            require_candidate_pool=True,
        )

    params = policy["parameters"]
    min_turn_sessions = int(params.get("observed_turnover_min_sessions", 3))
    min_turn_amount = Decimal(str(params.get("min_observed_turnover_cny", "5000000")))

    products = mapping.get("products") or {}
    sectors = mapping.get("sectors") or {}
    weights_map = mapping.get("weights") or {}
    pending_weights_map = mapping.get("pending_weights") or {}
    taxonomy = mapping.get("etf_taxonomy") or {}
    taxonomy_rows = [r for r in (taxonomy.get("rows") or []) if isinstance(r, dict)]
    tax_pairs = {(r.get("sector_id"), r.get("index_code")): r for r in taxonomy_rows if r.get("sector_id") and r.get("index_code")}
    tax_sectors = {sid for sid, _ in tax_pairs}

    # 1. Classify products (strategy admission whitelist vs rejected)
    admitted_codes = set()
    admitted_by_index = defaultdict(list)
    all_products_by_index = defaultdict(list)
    product_reasons = {}
    rejection_counts = defaultdict(lambda: {"label": "", "stage": "ADMISSION", "count": 0, "tone": "unknown"})
    rule_review_etfs = []

    for code, product in sorted(products.items()):
        if not isinstance(product, dict):
            continue
        idx = product.get("index_code")
        if isinstance(idx, str) and idx.strip():
            all_products_by_index[idx].append(code)
        reason = product_entry_reason(product, now)
        if reason is None:
            admitted_codes.add(code)
            if isinstance(idx, str) and idx.strip():
                admitted_by_index[idx].append(code)
        else:
            fallback_reason = admission_rejection_reason(product) if reason == "PRODUCT_RULE_UNVERIFIED" else reason
            final_reason = fallback_reason or reason
            product_reasons[code] = final_reason
            rkey, rlabel = _reason_group(final_reason)
            bucket = rejection_counts[rkey]
            bucket["label"] = rlabel
            bucket["count"] += 1
            bucket["tone"] = "danger" if rkey in ("RULE_REVIEW_REQUIRED", "SETTLEMENT_RULE_CONFLICT") else "unknown"
            if rkey in ("RULE_REVIEW_REQUIRED", "SETTLEMENT_RULE_CONFLICT") or (product.get("rule") or {}).get("review_required") is True:
                rule_review_etfs.append((code, product.get("name") or catalog_names.get(code), final_reason))

    # 2. Index weights readiness
    parsed_weights = {}
    weight_states = {}
    weight_counts = dict(total=len(weights_map), complete=0, partial=0, invalid_or_future=0,
                         pending_new_evidence=len(pending_weights_map))
    for idx, basis in weights_map.items():
        parsed = parse_weights(basis, now.date())
        if parsed is None:
            weight_counts["invalid_or_future"] += 1
            weight_states[idx] = ("INVALID_OR_FUTURE", None)
        else:
            as_of, _, wdict = parsed
            is_complete = isinstance(basis, dict) and basis.get("complete") is True
            weight_counts["complete" if is_complete else "partial"] += 1
            weight_states[idx] = ("COMPLETE" if is_complete else "PARTIAL", as_of.isoformat())
            parsed_weights[idx] = (as_of, is_complete, wdict)

    admitted_with_weights = {c for c in admitted_codes if products[c].get("index_code") in parsed_weights}

    # 3. Usable sector members + inverted index for fast penetration matching
    usable_sector_info = {}
    stock_to_sectors = defaultdict(set)
    for sid, sec in sectors.items():
        if not isinstance(sec, dict):
            continue
        if usable_members(sec, now):
            mem = frozenset(sec["members"])
            comp = bool(sec.get("verified_complete") is True or sec.get("complete") is True or sec.get("reported_count") == len(mem))
            usable_sector_info[sid] = (mem, comp, len(mem) >= 300)
            for stock in mem:
                stock_to_sectors[stock].add(sid)

    # 4. Evaluate static penetration pairs using inverted index
    sector_static_pairs = defaultdict(list)  # sid -> list[(idx, pair_dict)]
    raw_broad_overlaps = defaultdict(list)   # sid -> list[(idx, pair_dict, idx_etfs)]
    broad_candidate_etfs = set()
    etf_static_sectors = defaultdict(list)   # code -> list[(sid, idx, exposure_decimal, pair_dict)]
    static_pool_etfs = set()

    for idx, (as_of, w_complete, wdict) in parsed_weights.items():
        idx_etfs = admitted_by_index.get(idx)
        if not idx_etfs:
            continue
        candidate_sids = set()
        for stock in wdict:
            candidate_sids.update(stock_to_sectors.get(stock, ()))
        for (sid, tax_idx) in tax_pairs:
            if tax_idx == idx and sid in usable_sector_info:
                candidate_sids.add(sid)

        for sid in candidate_sids:
            mem, s_comp, _ = usable_sector_info[sid]
            pair = evaluate_pair_representativeness(
                mem,
                wdict,
                sector_members_complete=s_comp,
                weights_complete_and_valid=w_complete,
                attributed=(sid, idx) in tax_pairs,
                policy=policy,
            )
            if pair["entry_allowed"]:
                sector_static_pairs[sid].append((idx, pair))
                exp = Decimal(pair["known_exposure"] or "0")
                for code in idx_etfs:
                    static_pool_etfs.add(code)
                    etf_static_sectors[code].append((sid, idx, exp, pair))
            elif pair["representativeness_status"] == "BROAD_SECTOR_UNATTRIBUTED":
                exp = Decimal(pair["known_exposure"] or "0")
                if exp >= Decimal("0.15"):
                    raw_broad_overlaps[sid].append((idx, pair, idx_etfs))
                    broad_candidate_etfs.update(idx_etfs)

    # 5. Bounded 5-day turnover check for static pool + broad candidates + QMT + active sim ETFs
    turnover_targets = sorted(static_pool_etfs | broad_candidate_etfs | qmt_allowed_set | active_sim)
    turnover_map = observed_turnover(ledger, turnover_targets, open_days, now) if turnover_targets and open_days else {}
    turnover_days_window = [d.isoformat() if hasattr(d, "isoformat") else str(d) for d in history_window(open_days, now, size=OBSERVED_SESSIONS)] if open_days else []

    etf_turnover_info = {}
    for code in turnover_targets:
        etf_turnover_info[code] = _turnover_summary(turnover_map.get(code), min_turn_sessions, min_turn_amount)

    sector_blocked_broad = defaultdict(list)
    for sid, overlaps in raw_broad_overlaps.items():
        for idx, pair, idx_etfs in overlaps:
            liquid_etfs = [c for c in idx_etfs if etf_turnover_info.get(c, (0, None, ""))[2] == "READY"]
            if not liquid_etfs:
                continue
            sector_blocked_broad[sid].append(dict(
                index_code=idx,
                index_name=_resolve_index_name(idx, liquid_etfs, products, catalog_names),
                known_exposure=pair["known_exposure"],
                matched_count=pair["matched_count"],
                etf_count=len(liquid_etfs),
                sample_etfs=liquid_etfs[:4],
                sample_etf_labels=[
                    f"{c}({(products.get(c) or {}).get('name') or catalog_names.get(c) or c})"
                    for c in liquid_etfs[:4]
                ],
            ))

    entry_ready_etfs = set()
    static_only_etfs = set()
    for code in static_pool_etfs:
        # Check apply_turnover using the first static pair (turnover depends only on ETF sessions & policy)
        _, _, _, sample_pair = etf_static_sectors[code][0]
        checked = apply_turnover(sample_pair, turnover_map.get(code), policy)
        if checked["entry_allowed"]:
            entry_ready_etfs.add(code)
        else:
            static_only_etfs.add(code)
            rkey = checked["representativeness_status"]
            rlabel = "近5日成交额不足500万（准入后受限）" if rkey == "LOW_TURNOVER_REJECTED" else "近5日有效成交额日数不足（准入后受限）"
            bucket = rejection_counts[rkey]
            bucket["label"] = rlabel
            bucket["stage"] = "TURNOVER"
            bucket["count"] += 1
            bucket["tone"] = "warning"

    # 6. Build sector rows (93 sectors)
    sector_rows = []
    sector_status_counts = defaultdict(int)
    for sid, sec in sorted(sectors.items()):
        if not isinstance(sec, dict):
            continue
        name = sec.get("sector_name") or sid
        members = sec.get("members") if isinstance(sec.get("members"), list) else []
        member_count = len(members)
        is_broad = member_count >= 300
        usable = sid in usable_sector_info
        tax_reg = sid in tax_sectors
        static_pairs = sector_static_pairs.get(sid, [])
        blocked_broad = sorted(sector_blocked_broad.get(sid, []), key=lambda item: Decimal(item["known_exposure"] or "0"), reverse=True)

        static_etfs = []
        ready_etfs = []
        max_exp = Decimal(0)
        for idx, pair in static_pairs:
            exp = Decimal(pair["known_exposure"] or "0")
            if exp > max_exp:
                max_exp = exp
            for code in admitted_by_index.get(idx, []):
                static_etfs.append((code, exp))
                if code in entry_ready_etfs:
                    ready_etfs.append((code, exp))

        static_etfs = sorted(dict.fromkeys(static_etfs), key=lambda x: (-x[1], x[0]))
        ready_etfs = sorted(dict.fromkeys(ready_etfs), key=lambda x: (-x[1], x[0]))
        rule_excluded_reason = None
        if is_broad and not tax_reg and name in _NON_INDUSTRY_BROAD_NAMES:
            rule_excluded_reason = "状态/综合标签或宽基板块，按归属规则不登记单一行业指数"
        elif (is_broad and not tax_reg and sid in _REVIEWED_CROSS_INDUSTRY_BROAD
              and blocked_broad and all(b["index_code"] in _REVIEWED_CROSS_INDUSTRY_BROAD[sid] for b in blocked_broad)):
            rule_excluded_reason = "已审阅无同口径行业ETF（仅跨行业或单一环节指数重合），按规则不归属"

        actionable_blocked = [] if (ready_etfs or rule_excluded_reason) else blocked_broad
        blocked_max_exp = max((Decimal(b["known_exposure"] or "0") for b in actionable_blocked), default=Decimal(0))

        if not usable:
            status = "MEMBERS_UNAVAILABLE"
        elif ready_etfs:
            status = "ENTRY_READY"
        elif static_etfs:
            status = "STATIC_LOW_TURNOVER"
        elif is_broad and actionable_blocked:
            status = "BROAD_UNATTRIBUTED"
        else:
            status = "NO_QUALIFIED_ETF"

        sector_status_counts[status] += 1
        needs_manual = status in ("BROAD_UNATTRIBUTED", "MEMBERS_UNAVAILABLE")
        sector_rows.append(dict(
            sector_id=sid,
            name=name,
            member_count=member_count,
            as_of_date=sec.get("as_of_date"),
            usable_members=usable,
            is_broad=is_broad,
            taxonomy_registered=tax_reg,
            status=status,
            needs_manual=needs_manual,
            ready_etf_count=len(ready_etfs),
            static_etf_count=len(static_etfs),
            max_exposure_pct=_format_pct(max_exp if max_exp > 0 else blocked_max_exp if actionable_blocked else None),
            top_etfs=[c for c, _ in (ready_etfs or static_etfs)[:5]],
            blocked_candidates=actionable_blocked[:5],
            blocked_count=len(actionable_blocked),
            governance_note=rule_excluded_reason,
        ))

    sector_rows.sort(key=lambda r: (not r["needs_manual"], r["status"] != "BROAD_UNATTRIBUTED", -r["ready_etf_count"], -(r["max_exposure_pct"] or 0), r["sector_id"]))

    # 7. Build ETF whitelist rows (all products)
    sector_name_map = {r["sector_id"]: r["name"] for r in sector_rows}
    whitelist_rows = []
    for code, product in sorted(products.items()):
        if not isinstance(product, dict):
            continue
        name = product.get("name") or catalog_names.get(code) or code
        idx = product.get("index_code")
        idx_name = product.get("index_name")
        admitted = code in admitted_codes
        reject_reason = product_reasons.get(code)
        w_state, w_as_of = weight_states.get(idx, ("MISSING", None)) if idx else ("MISSING", None)
        static_matches = sorted(etf_static_sectors.get(code, []), key=lambda item: (-item[2], item[0]))
        t_days, t_mean, t_status = etf_turnover_info.get(code, (0, None, "NOT_CHECKED"))

        if code in entry_ready_etfs:
            tier = "ENTRY_READY"
        elif code in static_only_etfs:
            tier = "STATIC_LOW_TURNOVER"
        elif code in admitted_with_weights:
            tier = "ADMITTED_WITH_WEIGHTS"
        elif admitted:
            tier = "ADMITTED_NO_WEIGHTS"
        else:
            tier = "REJECTED"

        rule = product.get("rule") if isinstance(product.get("rule"), dict) else {}
        manual_flag = bool(
            rule.get("review_required") is True
            or reject_reason in ("RULE_REVIEW_REQUIRED", "SETTLEMENT_RULE_CONFLICT")
            or (code in active_sim and qmt_snap and code not in qmt_allowed_set)
        )
        top_sid = static_matches[0][0] if static_matches else None
        whitelist_rows.append(dict(
            code=code,
            name=name,
            index_code=idx,
            index_name=idx_name,
            list_status=product.get("list_status"),
            etf_type=product.get("source_classification"),
            price_limit_ratio=rule.get("price_limit_ratio"),
            admitted=admitted,
            reject_reason=_reason_group(reject_reason)[1] if reject_reason else None,
            reject_code=reject_reason,
            weight_state=w_state,
            weight_as_of=w_as_of,
            tier=tier,
            matched_sector_count=len(static_matches),
            top_sector=sector_name_map.get(top_sid, top_sid) if top_sid else None,
            top_exposure_pct=_format_pct(static_matches[0][2]) if static_matches else None,
            turnover_days=t_days,
            mean_amount_cny=t_mean,
            turnover_status=t_status,
            in_sim_active=code in active_sim,
            in_qmt_allowed=code in qmt_allowed_set,
            needs_manual=manual_flag,
        ))

    whitelist_rows.sort(key=lambda r: (
        not r["needs_manual"],
        not r["in_qmt_allowed"],
        not r["in_sim_active"],
        {"ENTRY_READY": 0, "STATIC_LOW_TURNOVER": 1, "ADMITTED_WITH_WEIGHTS": 2, "ADMITTED_NO_WEIGHTS": 3, "REJECTED": 4}[r["tier"]],
        r["code"],
    ))

    # 8. Build QMT whitelist comparison table
    qmt_union = sorted(qmt_allowed_set | active_sim | set(qmt_strategy_pos) | set(qmt_non_strategy_pos))
    qmt_comparison = []
    active_missing_qmt = 0
    non_strategy_overlap = 0
    for code in qmt_union:
        prod = products.get(code) or {}
        name = prod.get("name") or catalog_names.get(code) or (qmt_strategy_pos.get(code) or qmt_non_strategy_pos.get(code) or {}).get("name") or code
        in_qmt = code in qmt_allowed_set
        in_adm = code in admitted_codes
        in_ready = code in entry_ready_etfs
        sim_state = "持仓中" if code in held_etfs else "待买/排队" if code in pending_buy_etfs else "—"
        if code in qmt_strategy_pos:
            pos_bucket, qmt_shares = "策略持仓", qmt_strategy_pos[code].get("total_shares")
        elif code in qmt_non_strategy_pos:
            pos_bucket, qmt_shares = "非策略持仓", qmt_non_strategy_pos[code].get("total_shares")
        else:
            pos_bucket, qmt_shares = "无持仓", 0

        manual = False
        note = "白名单一致"
        if code in active_sim and qmt_snap and not in_qmt:
            status = "ACTIVE_NOT_IN_QMT"
            note = "模拟盘活跃标的未加入 QMT allowed_etfs，实盘将错划为非策略持仓"
            manual = True
            active_missing_qmt += 1
        elif code in qmt_non_strategy_pos and in_ready:
            status = "NON_STRATEGY_OVERLAP"
            note = "QMT 归类为非策略持仓，但该标的在当前策略可开仓白名单内"
            manual = True
            non_strategy_overlap += 1
        elif in_qmt and not in_adm:
            status = "QMT_NOT_ADMITTED"
            note = f"在 QMT 白名单内，但当前策略未准入（{product_reasons.get(code, '未登记')}）"
            manual = True
        elif in_qmt and not in_ready:
            status = "QMT_NOT_ENTRY_READY"
            note = "已准入并在 QMT 白名单内，但当前板块穿透或近5日成交额未达可开仓门槛"
        else:
            status = "ALIGNED"

        qmt_comparison.append(dict(
            code=code,
            name=name,
            in_qmt_allowed=in_qmt,
            in_strategy_admitted=in_adm,
            in_entry_ready=in_ready,
            sim_state=sim_state,
            qmt_position_bucket=pos_bucket,
            qmt_shares=qmt_shares,
            status=status,
            needs_manual=manual,
            note=note,
        ))

    qmt_comparison.sort(key=lambda r: (not r["needs_manual"], r["status"] == "ALIGNED", r["code"]))

    # 9. Build prioritized Manual Actions list
    manual_actions = []
    # 9a. Product rule reviews
    for code, cname, reason in rule_review_etfs:
        manual_actions.append(dict(
            id=f"rule:{code}",
            category="PRODUCT_RULE_REVIEW",
            category_label="产品规则待人工复核",
            severity="HIGH",
            target_code=code,
            target_name=cname or code,
            metric_text=reason,
            detail_text="产品交易规则标记为需人工复核或结算周期冲突，暂停新入场。",
            action_hint="核对 product_admission.py 规则表并执行 python -B -m modules.strategy_hermes.stage2.product_admission --apply",
        ))

    # 9b. QMT whitelist mismatches
    for row in qmt_comparison:
        if row["needs_manual"]:
            manual_actions.append(dict(
                id=f"qmt:{row['code']}",
                category="QMT_ACTIVE_NOT_ALLOWED",
                category_label="QMT 实盘白名单冲突",
                severity="HIGH",
                target_code=row["code"],
                target_name=row["name"],
                metric_text=f"模拟:{row['sim_state']} / 实盘:{row['qmt_position_bucket']}",
                detail_text=row["note"],
                action_hint="核对本机 pos-sync.config.json 的 allowed_etfs 配置并同步至最新实盘快照",
            ))

    has_qmt_not_admitted = any(r["status"] == "QMT_NOT_ADMITTED" for r in qmt_comparison)
    if qmt_snap and len(qmt_allowed_set) < len(entry_ready_etfs) and (active_missing_qmt > 0 or non_strategy_overlap > 0 or has_qmt_not_admitted):
        manual_actions.append(dict(
            id="qmt:scope-diff",
            category="QMT_WHITELIST_SCOPE_DIFF",
            category_label="QMT 同步白名单覆盖差异",
            severity="HIGH",
            target_code=f"{len(qmt_allowed_set)} / {len(entry_ready_etfs)}",
            target_name="QMT allowed_etfs 与策略可开仓池对照",
            metric_text=f"实盘仅配置 {len(qmt_allowed_set)} 只 · 策略可开仓 {len(entry_ready_etfs)} 只",
            detail_text="本机持仓同步配置中的 allowed_etfs 数量少于策略动态可开仓池，且存在活跃/非策略持仓冲突。",
            action_hint="对比「QMT 实盘白名单对照」或下载策略可开仓白名单 CSV 更新 pos-sync.config.json",
        ))

    # 9c. Broad sectors >= 300 unattributed with >=15% exposure & liquid >=500w ETFs
    for row in sector_rows:
        if row["status"] == "BROAD_UNATTRIBUTED" and row["blocked_candidates"]:
            top = row["blocked_candidates"][0]
            etf_list_text = ", ".join(top.get("sample_etf_labels") or top["sample_etfs"])
            manual_actions.append(dict(
                id=f"taxonomy:{row['sector_id']}",
                category="BROAD_SECTOR_TAXONOMY",
                category_label="大板块待人工登记产业归属",
                severity="HIGH",
                target_code=row["sector_id"],
                target_name=row["name"],
                metric_text=f"成员 {row['member_count']} · 最高暴露 {_format_pct(top['known_exposure'])}%（{top['index_code']}）",
                detail_text=f"共 {row['blocked_count']} 个达标流动性指数被 BROAD_SECTOR_UNATTRIBUTED 拦截，代表指数 {top['index_code']}（{top.get('index_name') or top['index_code']}），关联 ETF：{etf_list_text}。",
                action_hint="人工审阅指数官方编制方案后，通过 tools.publish_etf_taxonomy 登记产业归属",
            ))

    # 9d. Reference maintenance retries >= 4 (HIGH) and < 4 (MEDIUM), filtering superseded/non-admitted noise
    aum_dates = [
        stats.get("aum_as_of")
        for product in products.values()
        if isinstance(product, dict)
        for stats in [product.get("stats") or {}]
        if isinstance(stats, dict) and stats.get("aum_verified") and isinstance(stats.get("aum_as_of"), str)
    ]
    latest_aum_as_of = max(aum_dates) if aum_dates else None
    ref_pending = (mapping.get("reference_maintenance") or {}).get("pending") or {}
    for key, info in sorted(ref_pending.items()):
        if not isinstance(info, dict):
            continue
        m_aum = _AUM_PENDING_RE.fullmatch(key)
        if m_aum and latest_aum_as_of and m_aum.group(1) < latest_aum_as_of:
            continue
        if key.startswith("weights:"):
            w_idx = key.split(":", 1)[1]
            if weight_states.get(w_idx, (None,))[0] == "COMPLETE" and w_idx not in pending_weights_map:
                continue
            if w_idx in all_products_by_index and w_idx not in admitted_by_index and w_idx not in BOND_REFERENCES:
                continue
        attempts = int(info.get("attempts") or 0)
        high = attempts >= 4
        err = info.get("error_kind") or info.get("error_code") or info.get("reason") or "PENDING"
        since = info.get("source_missing_since") or info.get("attempted_at") or "—"
        manual_actions.append(dict(
            id=f"maint:{key}",
            category="MAINT_RETRY_EXCEEDED" if high else "MAINT_PENDING_AUTO",
            category_label="维护达重试上限待处理" if high else "维护队列自动重试中",
            severity="HIGH" if high else "MEDIUM",
            target_code=key,
            target_name=key,
            metric_text=f"重试 {attempts} 次 · {err}",
            detail_text=f"最近异常：{err}；首次记录/尝试时间：{since}。",
            action_hint="核查 Tushare 接口或权重数据源；指数权重项可使用 etf_maintenance repair_failed_weights 补跑" if high else "等待下一维护窗口自动重试",
        ))

    # 9e. Member maintenance pending / overflow / unusable sectors
    mem_maint = mapping.get("member_maintenance") or {}
    for sid in mem_maint.get("pending") or []:
        manual_actions.append(dict(
            id=f"member-pending:{sid}",
            category="MAINT_PENDING_AUTO",
            category_label="板块成员待补采",
            severity="MEDIUM",
            target_code=sid,
            target_name=sector_name_map.get(sid, sid),
            metric_text="成员待补队列",
            detail_text="该板块在最近维护窗口未完成完整成员采集，保留在待补游标中。",
            action_hint="等待下一维护/复核窗口自动补采",
        ))

    if (mem_maint.get("pending_overflow_count") or 0) > 0:
        manual_actions.append(dict(
            id="member-overflow",
            category="MAINT_RETRY_EXCEEDED",
            category_label="板块待补队列溢出",
            severity="HIGH",
            target_code="member_maintenance",
            target_name="板块成员待补队列",
            metric_text=f"溢出 {mem_maint['pending_overflow_count']} 个板块",
            detail_text="超出 MAX_PENDING_MEMBERS=256 上限的板块未能纳入待补队列。",
            action_hint="人工核查板块维护积压原因",
        ))

    for row in sector_rows:
        if not row["usable_members"]:
            manual_actions.append(dict(
                id=f"sector-unusable:{row['sector_id']}",
                category="MAINT_PENDING_AUTO",
                category_label="板块成员不可用",
                severity="MEDIUM",
                target_code=row["sector_id"],
                target_name=row["name"],
                metric_text=f"成员 {row['member_count']} · 日期 {row['as_of_date'] or '—'}",
                detail_text="已保存成员未通过完整性/可用性校验（如 unresolved_count > 0 或缺失批次）。",
                action_hint="等待下一维护窗口重采或核查开盘啦 046 成员映射",
            ))

    for idx, pbasis in sorted(pending_weights_map.items()):
        as_of = pbasis.get("as_of_date") if isinstance(pbasis, dict) else None
        manual_actions.append(dict(
            id=f"pending-weight:{idx}",
            category="MAINT_PENDING_AUTO",
            category_label="新期指数权重待核验",
            severity="MEDIUM",
            target_code=idx,
            target_name=idx,
            metric_text=f"新期日期 {as_of or '—'}",
            detail_text="新采集权重和不在 100%±0.5% 内，系统保留旧版完整权重供研判使用。",
            action_hint="复核槽将自动重验，必要时人工核查 Tushare index_weight",
        ))

    manual_actions.sort(key=lambda item: (item["severity"] != "HIGH", item["category"], item["target_code"]))

    # 10. Aggregate KPIs & Chart Series
    total_products = len(products)
    total_sectors = len(sector_rows)
    high_manual_count = sum(1 for a in manual_actions if a["severity"] == "HIGH")
    medium_manual_count = len(manual_actions) - high_manual_count

    manual_cat_counts = defaultdict(lambda: {"label": "", "severity": "MEDIUM", "count": 0})
    for item in manual_actions:
        b = manual_cat_counts[item["category"]]
        b["label"] = item["category_label"]
        if item["severity"] == "HIGH":
            b["severity"] = "HIGH"
        b["count"] += 1

    qmt_in_admitted = len(qmt_allowed_set & admitted_codes)
    qmt_in_entry_ready = len(qmt_allowed_set & entry_ready_etfs)
    missing_sw = missing_strategy_weights(mapping, now)

    def pct_of(n, d):
        return round(n * 100.0 / d, 1) if d else 0.0

    funnel = [
        dict(key="total", label="全目录 ETF", count=total_products, pct_of_total=pct_of(total_products, total_products), tone="unknown", note="Tushare etf_basic 已登记"),
        dict(key="admitted", label="策略准入白名单", count=len(admitted_codes), pct_of_total=pct_of(len(admitted_codes), total_products), tone="brand", note="纯境内被动行业/主题"),
        dict(key="with_weights", label="已有可用指数权重", count=len(admitted_with_weights), pct_of_total=pct_of(len(admitted_with_weights), total_products), tone="info", note=f"缺权重 {missing_sw} 只"),
        dict(key="static_ready", label="板块静态穿透达标", count=len(static_pool_etfs), pct_of_total=pct_of(len(static_pool_etfs), total_products), tone="brand", note="暴露 ≥15% 且满足大板块归属"),
        dict(key="entry_ready", label="动态成交额达标（可开仓）", count=len(entry_ready_etfs), pct_of_total=pct_of(len(entry_ready_etfs), total_products), tone="ok", note="近5日有效 ≥3日且均额 ≥500万"),
        dict(key="qmt_allowed", label="QMT 实盘同步白名单", count=len(qmt_allowed_set), pct_of_total=pct_of(len(qmt_allowed_set), total_products), tone="warning" if (active_missing_qmt > 0 or non_strategy_overlap > 0 or has_qmt_not_admitted) else "ok", note=f"动态按实盘周期同步 · 在可开仓池内 {qmt_in_entry_ready} 只"),
    ]

    rejection_breakdown = sorted(
        [dict(key=k, **v) for k, v in rejection_counts.items()],
        key=lambda x: (-x["count"], x["key"]),
    )[:10]

    sector_status_breakdown = [
        dict(
            key=key,
            label=label,
            count=sector_status_counts.get(key, 0),
            pct=pct_of(sector_status_counts.get(key, 0), total_sectors),
            tone=tone,
            needs_manual=needs_manual,
        )
        for key, label, tone, needs_manual in _SECTOR_STATUS_META
    ]

    manual_breakdown = sorted(
        [dict(category=k, **v) for k, v in manual_cat_counts.items()],
        key=lambda x: (x["severity"] != "HIGH", -x["count"], x["category"]),
    )

    overview = dict(
        meta=dict(
            environment=ledger.settings.env,
            namespace=ledger.ns,
            generated_at=now.astimezone(CHINA).isoformat(),
            mapping_version=mapping.get("version"),
            mapping_available_at=db["mapping_meta"][1],
            taxonomy_version=taxonomy.get("version"),
            taxonomy_pair_count=len(taxonomy_rows),
            taxonomy_sector_count=len(tax_sectors),
            candidate_pool_version=(mapping.get("candidate_pool") or {}).get("version"),
            entry_exposure_floor=params.get("entry_exposure_floor"),
            turnover_window_days=turnover_days_window,
            policy_warning=policy_warning,
            latest_maintenance=db["latest_maint"],
        ),
        kpis=dict(
            products=dict(
                total=total_products,
                admitted=len(admitted_codes),
                rejected=total_products - len(admitted_codes),
                with_weights=len(admitted_with_weights),
                missing_strategy_weights=missing_sw,
                static_ready=len(static_pool_etfs),
                entry_ready=len(entry_ready_etfs),
                held_count=len(held_etfs),
                pending_buy_count=len(pending_buy_etfs),
            ),
            sectors=dict(
                total=total_sectors,
                usable_members=len(usable_sector_info),
                invalid_members=total_sectors - len(usable_sector_info),
                entry_ready=sector_status_counts.get("ENTRY_READY", 0),
                static_only_low_turnover=sector_status_counts.get("STATIC_LOW_TURNOVER", 0),
                broad_total=sum(1 for r in sector_rows if r["is_broad"]),
                broad_attributed=sum(1 for r in sector_rows if r["is_broad"] and r["taxonomy_registered"]),
                broad_blocked_ge15=sum(1 for r in sector_rows if r["is_broad"] and r["blocked_candidates"]),
                low_exposure_or_no_weight=sector_status_counts.get("NO_QUALIFIED_ETF", 0),
            ),
            weights=weight_counts,
            qmt_whitelist=dict(
                sync_state=qmt_sync_state,
                snapshot_at=qmt_snap.get("snapshot_at"),
                account_alias=qmt_snap.get("account_alias"),
                allowed_count=len(qmt_allowed_set),
                in_admitted_count=qmt_in_admitted,
                in_entry_ready_count=qmt_in_entry_ready,
                missing_active_strategy_count=active_missing_qmt,
                non_strategy_overlap_count=non_strategy_overlap,
            ),
            manual=dict(
                high_count=high_manual_count,
                medium_count=medium_manual_count,
                total_count=len(manual_actions),
                by_category=manual_breakdown,
            ),
        ),
        charts=dict(
            whitelist_funnel=funnel,
            rejection_breakdown=rejection_breakdown,
            sector_status_breakdown=sector_status_breakdown,
            manual_breakdown=manual_breakdown,
        ),
        tables=dict(
            manual_actions=manual_actions,
            sectors=sector_rows,
            whitelist=whitelist_rows,
            qmt_comparison=qmt_comparison,
        ),
    )
    stamp = (
        ledger.ns,
        mapping.get("version"),
        db["mapping_meta"][1],
        open_days[-1] if open_days else None,
        db["latest_quote_batch"],
        (db["latest_maint"] or {}).get("job_id"),
        (db["latest_maint"] or {}).get("status"),
        (db["latest_maint"] or {}).get("finished_at"),
        qmt_snap.get("snapshot_at"),
        db["v22_last_event_at"],
    )
    return stamp, overview


def _cached_overview(ledger, calendar, mapping_file, now):
    now = (now or datetime.now(CHINA)).astimezone(CHINA)
    with _CACHE_LOCK:
        cached = _CACHE.get(ledger)
    if cached is not None:
        cached_stamp, cached_calendar, cached_file, cached_overview = cached
        if cached_calendar == tuple(calendar or ()) and cached_file == mapping_file:
            db = _read_db_state(ledger, calendar, now, include_catalog=False)
            qmt_snap = db["qmt_snap"] or {}
            current_mapping_ver = db["mapping_meta"][0]
            if current_mapping_ver is not None:
                live_stamp = (
                    ledger.ns,
                    current_mapping_ver,
                    db["mapping_meta"][1],
                    db["open_days"][-1] if db["open_days"] else None,
                    db["latest_quote_batch"],
                    (db["latest_maint"] or {}).get("job_id"),
                    (db["latest_maint"] or {}).get("status"),
                    (db["latest_maint"] or {}).get("finished_at"),
                    qmt_snap.get("snapshot_at"),
                    db["v22_last_event_at"],
                )
                if live_stamp == cached_stamp:
                    return cached_overview
    stamp, overview = _build(ledger, calendar, mapping_file, now)
    with _CACHE_LOCK:
        _CACHE[ledger] = (stamp, tuple(calendar or ()), mapping_file, overview)
    return overview


def read_overview(ledger, calendar=(), *, mapping_file=None, now=None):
    """Return full read-only ETF mapping, whitelist, penetration, and manual-review overview."""
    return _cached_overview(ledger, calendar, mapping_file, now)


def _parse_export_query(query):
    if not isinstance(query, str) or len(query) > 256:
        raise ValueError("INVALID_ETF_MAPPING_QUERY")
    args = parse_qs(query, keep_blank_values=False, strict_parsing=True, max_num_fields=2, errors="strict")
    if set(args) != {"dataset"} or len(args["dataset"]) != 1:
        raise ValueError("INVALID_ETF_MAPPING_QUERY")
    dataset = args["dataset"][0]
    if dataset not in EXPORT_DATASETS:
        raise ValueError("INVALID_ETF_MAPPING_QUERY")
    return dataset


def export_dataset(ledger, calendar=(), query="", *, mapping_file=None, now=None):
    """Return tabular columns and rows for one of the four downloadable CSV views."""
    dataset = _parse_export_query(query)
    overview = _cached_overview(ledger, calendar, mapping_file, now)
    meta = overview["meta"]
    tables = overview["tables"]

    if dataset == "manual_actions":
        columns = ["优先级", "类别", "目标代码", "目标名称", "关键指标", "详细说明", "建议人工处理方式"]
        rows = [
            [
                "重点人工核验" if r["severity"] == "HIGH" else "待关注",
                r["category_label"],
                r["target_code"],
                r["target_name"],
                r["metric_text"],
                r["detail_text"],
                r["action_hint"],
            ]
            for r in tables["manual_actions"]
        ]
    elif dataset == "sectors":
        columns = [
            "板块ID", "板块名称", "成员数", "成员日期", "是否大板块(>=300)",
            "已登记产业归属", "穿透状态", "需人工核验", "可开仓ETF数", "静态达标ETF数",
            "最高已知暴露(%)", "候选ETF示例", "被拦大板块代表指数",
        ]
        status_text = {k: label for k, label, _, _ in _SECTOR_STATUS_META}
        rows = [
            [
                r["sector_id"],
                r["name"],
                r["member_count"],
                r["as_of_date"] or "",
                "是" if r["is_broad"] else "否",
                "是" if r["taxonomy_registered"] else "否",
                status_text.get(r["status"], r["status"]),
                "是" if r["needs_manual"] else "否",
                r["ready_etf_count"],
                r["static_etf_count"],
                "" if r["max_exposure_pct"] is None else r["max_exposure_pct"],
                "、".join(r["top_etfs"]),
                "；".join(f"{b['index_code']}({round(float(b['known_exposure'])*100,1)}%)" for b in r["blocked_candidates"]),
            ]
            for r in tables["sectors"]
        ]
    elif dataset == "whitelist":
        tier_text = {
            "ENTRY_READY": "可开仓白名单",
            "STATIC_LOW_TURNOVER": "静态达标(成交额受限)",
            "ADMITTED_WITH_WEIGHTS": "已准入(有权重未穿透)",
            "ADMITTED_NO_WEIGHTS": "已准入(缺权重)",
            "REJECTED": "未准入",
        }
        columns = [
            "ETF代码", "ETF名称", "跟踪指数代码", "跟踪指数名称", "上市状态", "目录类型",
            "涨跌幅", "策略准入", "未准入原因", "指数权重状态", "权重日期",
            "白名单层级", "达标板块数", "最高暴露板块", "最高暴露(%)",
            "近5日有效成交天数", "近5日均额(元)", "模拟活跃", "QMT实盘白名单", "需人工核验",
        ]
        rows = [
            [
                r["code"], r["name"], r["index_code"] or "", r["index_name"] or "",
                r["list_status"] or "", r["etf_type"] or "", r["price_limit_ratio"] or "",
                "是" if r["admitted"] else "否", r["reject_reason"] or "",
                r["weight_state"], r["weight_as_of"] or "",
                tier_text.get(r["tier"], r["tier"]), r["matched_sector_count"],
                r["top_sector"] or "", "" if r["top_exposure_pct"] is None else r["top_exposure_pct"],
                r["turnover_days"], r["mean_amount_cny"] or "",
                "是" if r["in_sim_active"] else "否",
                "是" if r["in_qmt_allowed"] else "否",
                "是" if r["needs_manual"] else "否",
            ]
            for r in tables["whitelist"]
        ]
    else:
        columns = [
            "ETF代码", "ETF名称", "QMT实盘白名单", "策略准入", "动态可开仓池",
            "模拟盘状态", "QMT持仓归类", "QMT持仓股数", "核对状态", "需人工核验", "说明",
        ]
        rows = [
            [
                r["code"], r["name"],
                "是" if r["in_qmt_allowed"] else "否",
                "是" if r["in_strategy_admitted"] else "否",
                "是" if r["in_entry_ready"] else "否",
                r["sim_state"], r["qmt_position_bucket"], r["qmt_shares"],
                r["status"], "是" if r["needs_manual"] else "否", r["note"],
            ]
            for r in tables["qmt_comparison"]
        ]

    return dict(
        dataset=dataset,
        mapping_version=meta["mapping_version"],
        taxonomy_version=meta["taxonomy_version"],
        generated_at=meta["generated_at"],
        columns=columns,
        rows=rows,
    )
