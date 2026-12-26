"""Universe construction: top-15 index constituents, eligibility funnel, ADV5, and T-1 RIGHT priors."""
from datetime import date, datetime, time
from decimal import Decimal, InvalidOperation, localcontext
import re

from modules.strategy_hermes.ledger import fingerprint
from modules.strategy_hermes.simulator import CHINA, PRECISION, decimal, moment
from modules.strategy_hermes.stage2.member_history import usable_members
from modules.strategy_hermes.stage2.penetration import weights as validate_weights

from . import (
    ADV5_MIN_CNY,
    BUCKET_HIGH_LOWER,
    BUCKET_LOW_UPPER,
    GROWTH_CHASE_GAIN,
    MAINBOARD_CHASE_GAIN,
    MAX_QUOTE_AGE_SECONDS,
    MAX_STOCK_ETF_SKEW_SECONDS,
    TOP_N_CONSTITUENTS,
)

MAINBOARD_SH = re.compile(r"60[0135][0-9]{3}\.SH\Z")
MAINBOARD_SZ = re.compile(r"00[0123][0-9]{3}\.SZ\Z")
CHINEXT_RE = re.compile(r"30[01][0-9]{3}\.SZ\Z")
STAR_RE = re.compile(r"688[0-9]{3}\.SH\Z")
A_SHARE_RE = re.compile(r"[0-9]{6}\.(?:SH|SZ)\Z")


def _dec(value):
    if value is None or value == "" or isinstance(value, bool):
        return None
    try:
        d = Decimal(str(value))
        return d if d.is_finite() else None
    except (InvalidOperation, ValueError, TypeError):
        return None


def _safe_moment(value):
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        if value.utcoffset() is None:
            raise ValueError("timezone required")
        return value.astimezone(CHINA)
    return moment(str(value))


def classify_board(code, catalog_row=None):
    """Classify ordinary A-share board; reject HK, BSE, B-shares, CDRs, etc."""
    if not isinstance(code, str) or not A_SHARE_RE.fullmatch(code):
        return "OUT_OF_SCOPE"
    if isinstance(catalog_row, dict):
        market = str(catalog_row.get("market") or "").strip()
        if market in ("北交所", "BSE"):
            return "OUT_OF_SCOPE"
        if market == "CDR":
            return "OUT_OF_SCOPE"
    if MAINBOARD_SH.fullmatch(code) or MAINBOARD_SZ.fullmatch(code):
        return "MAINBOARD"
    if CHINEXT_RE.fullmatch(code):
        return "CHINEXT"
    if STAR_RE.fullmatch(code):
        return "STAR"
    return "OUT_OF_SCOPE"


def board_rule_defaults(board_type):
    if board_type == "MAINBOARD":
        return {"min_order_qty": 100, "qty_unit": 100, "chase_gain": MAINBOARD_CHASE_GAIN, "tick_size": Decimal("0.01")}
    if board_type == "CHINEXT":
        return {"min_order_qty": 100, "qty_unit": 100, "chase_gain": GROWTH_CHASE_GAIN, "tick_size": Decimal("0.01")}
    if board_type == "STAR":
        return {"min_order_qty": 200, "qty_unit": 1, "chase_gain": GROWTH_CHASE_GAIN, "tick_size": Decimal("0.01")}
    return None


def gain_bucket(g):
    """Frozen T-day gain bucket per spec §7.3 (A05): LOW (<1%), MID ([1%,3%]), HIGH (>3%), UNKNOWN."""
    val = _dec(g)
    if val is None:
        return "UNKNOWN"
    if val < BUCKET_LOW_UPPER:
        return "LOW"
    if val <= BUCKET_HIGH_LOWER:
        return "MID"
    return "HIGH"


def prev_open_days(calendar_days, trade_date_str, count):
    ordered = sorted({d.isoformat() if isinstance(d, date) else str(d) for d in calendar_days})
    prior = [d for d in ordered if d < trade_date_str]
    return prior[-count:] if len(prior) >= count else []


def next_open_day(calendar_days, trade_date_str):
    ordered = sorted({d.isoformat() if isinstance(d, date) else str(d) for d in calendar_days})
    return next((d for d in ordered if d > trade_date_str), None)


def right_cutoff_at(trade_date_str):
    """Frozen RIGHT publication cutoff: T day 09:25:00+08 inclusive (spec §3.2, P0-1)."""
    return datetime.combine(date.fromisoformat(trade_date_str), time(9, 25, 0), tzinfo=CHINA)


def build_prior_snapshot_version(trade_date_str, cutoff_at, assessment_day, rows):
    """Deterministic snapshot_version (no random UUID per spec §5.1)."""
    canonical = sorted(
        (
            r["stock_code"],
            r["family"],
            r["status"],
            None if r["raw_score"] is None else str(r["raw_score"]),
            r["version_id"],
            r["evidence_sha256"],
            None if r["published_at"] is None else r["published_at"].isoformat(),
            r["missing_reason"],
        )
        for r in rows
    )
    return "prior-" + fingerprint([trade_date_str, cutoff_at.isoformat(), assessment_day, canonical])[:24]


def load_priors(conn, ns, trade_date_str, calendar_days, codes, *, now=None):
    """Load T-1 RIGHT/LEFT priors strictly visible at T 09:25:00+08 (spec §3.2, A08)."""
    codes = sorted(set(codes))
    cutoff = right_cutoff_at(trade_date_str)
    prev_list = prev_open_days(calendar_days, trade_date_str, 1)
    assessment_day = prev_list[0] if prev_list else None
    available_at = now or cutoff

    by_code_family = {}
    if assessment_day and codes:
        rows = conn.execute(
            """SELECT code, family, status, setup_score, version_id, evidence_sha256, published_at
               FROM left_right_assessments
               WHERE ns = %s AND trade_date = %s::date AND code = ANY(%s::text[])
                 AND family IN ('RIGHT', 'LEFT')""",
            (ns, assessment_day, codes),
        ).fetchall()
        for code, family, status, score, version_id, sha, pub_at in rows:
            by_code_family.setdefault((code, family), []).append({
                "code": code,
                "family": family,
                "status": status,
                "raw_score": _dec(score),
                "version_id": version_id,
                "evidence_sha256": sha,
                "published_at": _safe_moment(pub_at) if pub_at is not None else None,
            })

    records = []
    for code in codes:
        for family in ("RIGHT", "LEFT"):
            matches = by_code_family.get((code, family), [])
            if not assessment_day:
                records.append(_missing_prior(trade_date_str, code, family, cutoff, trade_date_str, "NO_CALENDAR", available_at))
                continue
            if not matches:
                records.append(_missing_prior(trade_date_str, code, family, cutoff, assessment_day, "NO_ROW", available_at))
                continue
            visible = [m for m in matches if m["published_at"] is not None and m["published_at"] <= cutoff]
            if not visible:
                records.append(_missing_prior(trade_date_str, code, family, cutoff, assessment_day, "LATE_PUBLISHED", available_at))
                continue
            # Multiple distinct versions/scores visible at cutoff with no tiebreaker -> conflict.
            distinct = {(m["status"], m["raw_score"], m["evidence_sha256"]) for m in visible}
            if len(distinct) > 1:
                records.append(_missing_prior(trade_date_str, code, family, cutoff, assessment_day, "VERSION_CONFLICT", available_at))
                continue
            chosen = sorted(visible, key=lambda m: (m["published_at"], str(m["version_id"] or "")))[-1]
            if chosen["status"] != "READY":
                records.append({
                    "trade_date": trade_date_str,
                    "stock_code": code,
                    "family": family,
                    "cutoff_at": cutoff,
                    "assessment_day": assessment_day,
                    "raw_score": chosen["raw_score"],
                    "status": chosen["status"],
                    "published_at": chosen["published_at"],
                    "version_id": chosen["version_id"],
                    "evidence_sha256": chosen["evidence_sha256"],
                    "missing_reason": "NOT_READY",
                    "available_at": available_at,
                })
                continue
            if chosen["raw_score"] is None or not (Decimal("0") <= chosen["raw_score"] <= Decimal("100")):
                records.append({
                    "trade_date": trade_date_str,
                    "stock_code": code,
                    "family": family,
                    "cutoff_at": cutoff,
                    "assessment_day": assessment_day,
                    "raw_score": chosen["raw_score"],
                    "status": "INVALID",
                    "published_at": chosen["published_at"],
                    "version_id": chosen["version_id"],
                    "evidence_sha256": chosen["evidence_sha256"],
                    "missing_reason": "SCORE_OUT_OF_RANGE",
                    "available_at": available_at,
                })
                continue
            records.append({
                "trade_date": trade_date_str,
                "stock_code": code,
                "family": family,
                "cutoff_at": cutoff,
                "assessment_day": assessment_day,
                "raw_score": chosen["raw_score"],
                "status": "READY",
                "published_at": chosen["published_at"],
                "version_id": chosen["version_id"],
                "evidence_sha256": chosen["evidence_sha256"],
                "missing_reason": None,
                "available_at": available_at,
            })

    snap_ver = build_prior_snapshot_version(trade_date_str, cutoff, assessment_day or trade_date_str, records)
    for rec in records:
        rec["snapshot_version"] = snap_ver
    return snap_ver, records


def _missing_prior(trade_date_str, code, family, cutoff, assessment_day, reason, available_at):
    return {
        "trade_date": trade_date_str,
        "stock_code": code,
        "family": family,
        "cutoff_at": cutoff,
        "assessment_day": assessment_day,
        "raw_score": None,
        "status": "MISSING",
        "published_at": None,
        "version_id": None,
        "evidence_sha256": None,
        "missing_reason": reason,
        "available_at": available_at,
    }


def load_adv5(conn, codes, trade_date_str, calendar_days, cutoff_at):
    """Exact 5 prior open sessions [T-5..T-1] amount_cny mean; missing day never back-shifts."""
    codes = sorted(set(codes))
    required_days = prev_open_days(calendar_days, trade_date_str, 5)
    if len(required_days) < 5 or not codes:
        return {code: {"adv5": None, "reason": "ADV5_DATA_MISSING", "days": required_days, "batches": []} for code in codes}
    rows = conn.execute(
        """SELECT d.code, d.trade_date, d.amount_cny, d.batch_id, b.collected_at
           FROM supplier_daily_bars d
           JOIN supplier_batches b ON b.batch_id = d.batch_id
           WHERE d.code = ANY(%s::text[])
             AND d.trade_date = ANY(%s::date[])
             AND b.collected_at <= %s""",
        (codes, required_days, cutoff_at),
    ).fetchall()
    by_code_day = {}
    for code, day, amount, batch_id, collected_at in rows:
        day_str = day.isoformat() if isinstance(day, date) else str(day)
        amt = _dec(amount)
        if amt is None or amt < 0:
            continue
        key = (code, day_str)
        prev = by_code_day.get(key)
        if prev is None or _safe_moment(collected_at) >= prev[2]:
            by_code_day[key] = (amt, batch_id, _safe_moment(collected_at))

    out = {}
    for code in codes:
        present = [by_code_day.get((code, d)) for d in required_days]
        if any(item is None for item in present):
            missing = [d for d, item in zip(required_days, present) if item is None]
            out[code] = {"adv5": None, "reason": "ADV5_DATA_MISSING", "days": required_days, "missing_days": missing, "batches": []}
            continue
        with localcontext(PRECISION):
            mean_val = (sum((item[0] for item in present), Decimal(0)) / Decimal(5)).quantize(Decimal("0.01"))
        out[code] = {
            "adv5": mean_val,
            "reason": None if mean_val >= ADV5_MIN_CNY else "ADV5_BELOW_THRESHOLD",
            "days": required_days,
            "batches": sorted({item[1] for item in present}),
        }
    return out


def load_status_as_of(conn, ns, trade_date_str, symbols, as_of, *, active_at=None):
    """Evaluate status gate (daily ST/suspend_d + optional intraday halt events) as-of ``as_of``.

    Per user decision (v1.4 release), intraday temporary-halt coverage is ignored for the
    status-source release gate (gate_passed = daily_complete), while any explicit
    INTRADAY_HALT / RESUME / CONFLICT observations present in the table are still honored.
    """
    symbols = sorted(set(symbols))
    check_dt = active_at or as_of
    rows = conn.execute(
        """SELECT symbol, source, valid_from, valid_to, revision, status_type, status_value,
                  source_at, received_at, available_at, coverage_batch_id, completeness, raw_ref
           FROM stk_pen_status_observations
           WHERE ns = %s AND trade_date = %s::date
             AND available_at <= %s AND received_at <= available_at
             AND (source_at IS NULL OR source_at <= received_at)
             AND (symbol = '*' OR symbol = ANY(%s::text[]))
           ORDER BY available_at ASC, revision ASC, id ASC""",
        (ns, trade_date_str, as_of, symbols),
    ).fetchall()

    daily_st_cov = False
    daily_sus_cov = False
    intraday_cov = False
    coverage_refs = {"daily_st": None, "daily_suspend": None, "intraday_halt": None}
    events_by_sym = {s: [] for s in symbols}

    for row in rows:
        sym, source, v_from, v_to, rev, stype, sval, s_at, r_at, a_at, cov_batch, comp, raw_ref = row
        v_from_dt = _safe_moment(v_from)
        v_to_dt = _safe_moment(v_to) if v_to is not None else None
        active = (v_from_dt <= check_dt) and (v_to_dt is None or check_dt <= v_to_dt)
        if stype == "COVERAGE" and sym == "*":
            if comp == "COMPLETE" and active:
                if source == "tushare:stock_st":
                    daily_st_cov = True
                    coverage_refs["daily_st"] = cov_batch
                elif source == "tushare:suspend_d":
                    daily_sus_cov = True
                    coverage_refs["daily_suspend"] = cov_batch
                elif source.startswith("intraday:") and active:
                    intraday_cov = True
                    coverage_refs["intraday_halt"] = cov_batch
            continue
        if sym in events_by_sym:
            events_by_sym[sym].append({
                "source": source,
                "valid_from": v_from_dt,
                "valid_to": v_to_dt,
                "revision": rev,
                "status_type": stype,
                "status_value": sval,
                "available_at": _safe_moment(a_at),
                "coverage_batch_id": cov_batch,
                "completeness": comp,
                "active": active,
            })

    daily_complete = daily_st_cov and daily_sus_cov
    gate_passed = daily_complete
    per_symbol = {}
    for sym in symbols:
        ev_list = events_by_sym[sym]
        known_st = False
        known_halted = False
        conflict = False
        latest_sus = None
        latest_resume = None
        reasons = []

        for ev in ev_list:
            if ev["completeness"] == "CONFLICT":
                conflict = True
                reasons.append("STATUS_CONFLICT")
            if ev["status_type"] == "ST" and ev["active"] and ev["status_value"] in ("ST", "*ST", "DELISTING", "TRUE", "1"):
                known_st = True
                reasons.append("ST_OR_DELISTING")
            elif ev["status_type"] == "SUSPEND" and ev["active"] and ev["status_value"] in ("S", "HALTED", "TRUE", "1"):
                if latest_sus is None or ev["valid_from"] >= latest_sus:
                    latest_sus = ev["valid_from"]
            elif ev["status_type"] == "INTRADAY_HALT" and ev["active"] and ev["status_value"] in ("HALTED", "S", "TRUE", "1"):
                if latest_sus is None or ev["valid_from"] >= latest_sus:
                    latest_sus = ev["valid_from"]
            elif ev["status_type"] == "RESUME" and ev["active"] and ev["status_value"] in ("R", "RESUMED", "TRUE", "1"):
                if latest_resume is None or ev["valid_from"] >= latest_resume:
                    latest_resume = ev["valid_from"]

        if latest_sus is not None and (latest_resume is None or latest_resume < latest_sus):
            known_halted = True
            reasons.append("HALTED")

        status_known = gate_passed and not conflict
        if not status_known and not known_st and not known_halted:
            reasons.append("STATUS_UNKNOWN")

        per_symbol[sym] = {
            "known_st": known_st,
            "known_halted": known_halted,
            "status_known": status_known,
            "conflict": conflict,
            "reasons": list(dict.fromkeys(reasons)),
            "refs": {
                "daily_st": coverage_refs["daily_st"],
                "daily_suspend": coverage_refs["daily_suspend"],
                "intraday_halt": coverage_refs["intraday_halt"],
                "event_count": len(ev_list),
            },
        }
    return {
        "daily_st_complete": daily_st_cov,
        "daily_suspend_complete": daily_sus_cov,
        "daily_complete": daily_complete,
        "intraday_complete": intraday_cov,
        "intraday_halt_ignored": True,
        "gate_passed": gate_passed,
        "coverage_refs": coverage_refs,
        "per_symbol": per_symbol,
    }


def load_instrument_rules(conn, ns, trade_date_str, symbols, as_of):
    """Read latest instrument rule observations available at or before ``as_of``."""
    symbols = sorted(set(symbols))
    if not symbols:
        return {}
    rows = conn.execute(
        """SELECT DISTINCT ON (symbol) symbol, batch_id, source_at, available_at, payload
           FROM stk_pen_observations
           WHERE ns = %s AND dataset = 'INSTRUMENT' AND trade_date = %s::date
             AND symbol = ANY(%s::text[]) AND available_at <= %s
           ORDER BY symbol, available_at DESC, batch_id DESC""",
        (ns, trade_date_str, symbols, as_of),
    ).fetchall()
    out = {}
    for sym, batch_id, s_at, a_at, raw in rows:
        payload = raw if isinstance(raw, dict) else {}
        if isinstance(raw, (str, bytes)):
            import json
            payload = json.loads(raw, parse_float=str)
        out[sym] = {
            "batch_id": batch_id,
            "source_at": _safe_moment(s_at).isoformat() if s_at else None,
            "available_at": _safe_moment(a_at).isoformat() if a_at else None,
            "tick_size": payload.get("tick_size"),
            "limit_up": payload.get("limit_up"),
            "limit_down": payload.get("limit_down"),
            "min_order_qty": payload.get("min_order_qty"),
            "qty_unit": payload.get("qty_unit"),
            "normal_price_limit": payload.get("normal_price_limit", True),
        }
    return out


def extract_top15_constituents(mapping_weights, index_code, trade_date_str, cutoff_at):
    """Return (as_of_date, top15_rows, normalized_map, error_code) per spec §3.1.1.

    Requires complete=True; never pads past 15 when later filtered.
    """
    if not index_code or not isinstance(mapping_weights, dict):
        return None, [], {}, "MAPPING_GAP"
    basis = mapping_weights.get(index_code)
    if not isinstance(basis, dict) or basis.get("complete") is not True:
        return None, [], {}, "MAPPING_GAP"
    if basis.get("available_at"):
        try:
            if _safe_moment(basis["available_at"]) > cutoff_at:
                return None, [], {}, "MAPPING_GAP"
        except (ValueError, TypeError):
            return None, [], {}, "MAPPING_GAP"
    checked = validate_weights(basis, date.fromisoformat(trade_date_str))
    if checked is None:
        return None, [], {}, "MAPPING_GAP"
    as_of_date, ordered, norm_map = checked
    positive = []
    for row in ordered:
        w = norm_map.get(row["code"], Decimal(0))
        if w > 0:
            positive.append({
                "code": row["code"],
                "weight": w,
                "raw_weight": _dec(row.get("weight")),
                "mainboard_hint": row.get("mainboard"),
            })
    positive.sort(key=lambda r: (-r["weight"], r["code"]))
    top15 = positive[:TOP_N_CONSTITUENTS]
    for idx, item in enumerate(top15, 1):
        item["weight_rank"] = idx
    return as_of_date.isoformat(), top15, {r["code"]: r["weight"] for r in top15}, None


def membership_labels(mapping_sectors, sector_ids, stock_codes, cutoff_at, trade_date_str):
    """Return {sector_id: {stock_code: (membership, member_version, source_ref)}}."""
    trade_day = date.fromisoformat(trade_date_str)
    labels = {}
    for sid in sector_ids:
        sec = (mapping_sectors or {}).get(sid)
        is_usable = usable_members(sec, cutoff_at, trade_day) if isinstance(sec, dict) else False
        member_set = set(sec.get("members") or ()) if is_usable else set()
        ver = sec.get("as_of_date") if isinstance(sec, dict) else None
        batches = sec.get("source_batches") if isinstance(sec, dict) else []
        labels[sid] = {}
        for code in stock_codes:
            if not is_usable:
                status = "UNKNOWN"
            elif code in member_set:
                status = "IN"
            else:
                status = "OUT"
            labels[sid][code] = (status, ver, {"batches": batches, "usable": is_usable})
    return labels


def validate_frozen_etf_quote(etf_quote, trade_date_str, cutoff_at):
    """Validate parent ETF frozen quote per spec §3.1.5-6 (A11)."""
    if not isinstance(etf_quote, dict):
        return None, "ETF_QUOTE_INVALID"
    obs_raw = etf_quote.get("observed_at")
    try:
        obs = _safe_moment(obs_raw)
    except (ValueError, TypeError):
        return None, "ETF_QUOTE_INVALID"
    if obs is None or obs.date().isoformat() != trade_date_str:
        return None, "ETF_QUOTE_INVALID"
    age = (cutoff_at - obs).total_seconds()
    if age < 0 or age > MAX_QUOTE_AGE_SECONDS:
        return None, "ETF_QUOTE_AGE_EXCEEDED"
    last = _dec(etf_quote.get("price_cny"))
    prev = _dec(etf_quote.get("prev_close") if etf_quote.get("prev_close") is not None else etf_quote.get("pre_close_cny"))
    if last is not None and last > 0 and prev is not None and prev > 0:
        with localcontext(PRECISION):
            g_etf = last / prev - Decimal(1)
        return {"last": last, "prev_close": prev, "observed_at": obs, "g_etf": g_etf, "pct_source": "PRICE_RATIO"}, None
    pct_chg = _dec(etf_quote.get("etf_pct_chg"))
    if last is not None and last > 0 and pct_chg is not None:
        return {"last": last, "prev_close": prev, "observed_at": obs, "g_etf": pct_chg, "pct_source": "ETF_PCT_CHG"}, None
    return None, "ETF_QUOTE_INVALID"


def evaluate_candidate(
    item,
    *,
    stock_quote,
    etf_info,
    trade_date_str,
    cutoff_at,
    catalog_row,
    adv5_info,
    status_info,
    rule_info,
    sr_batch,
    weight_as_of,
):
    """Apply §3.1 rules in strict order while retaining every raw top-15 row."""
    code = item["code"]
    board = classify_board(code, catalog_row)
    reasons = []
    tags = []

    if board == "OUT_OF_SCOPE":
        reasons.append("OUT_OF_SCOPE")

    # Status checks (do not guess ST/halted from name, zero vol, or empty ask).
    if status_info.get("known_st"):
        reasons.append("EXCLUDED_ST")
    if status_info.get("known_halted"):
        reasons.append("EXCLUDED_HALTED")
    if not status_info.get("status_known"):
        reasons.append("STATUS_UNKNOWN")

    # Instrument price-limit validity.
    if rule_info and rule_info.get("normal_price_limit") is False:
        reasons.append("NO_NORMAL_PRICE_LIMIT")

    # Liquidity ADV5.
    adv5_val = (adv5_info or {}).get("adv5")
    adv5_reason = (adv5_info or {}).get("reason")
    if adv5_reason:
        reasons.append(adv5_reason)

    # Quote validation (same source snapshot + age <= 120s + stock/ETF skew <= 60s).
    parsed_quote = None
    g_val = None
    rel_gain = None
    if not isinstance(stock_quote, dict):
        reasons.append("STOCK_QUOTE_MISSING")
    else:
        try:
            obs = _safe_moment(stock_quote.get("observed_at"))
        except (ValueError, TypeError):
            obs = None
        last = _dec(stock_quote.get("price_cny"))
        prev = _dec(stock_quote.get("pre_close_cny") if stock_quote.get("pre_close_cny") is not None else stock_quote.get("prev_close"))
        low = _dec(stock_quote.get("low_cny"))
        high = _dec(stock_quote.get("high_cny"))
        vol = _dec(stock_quote.get("volume_shares"))
        amt = _dec(stock_quote.get("amount_cny"))
        vol_ok = stock_quote.get("volume_unit_verified", True) is not False
        amt_ok = stock_quote.get("amount_unit_verified", True) is not False

        if obs is None or obs.date().isoformat() != trade_date_str:
            reasons.append("STOCK_QUOTE_BAD_TIME")
        else:
            age = (cutoff_at - obs).total_seconds()
            if age < 0:
                reasons.append("STOCK_QUOTE_FUTURE")
            elif age > MAX_QUOTE_AGE_SECONDS:
                reasons.append("STOCK_QUOTE_STALE")
            if etf_info and abs((obs - etf_info["observed_at"]).total_seconds()) > MAX_STOCK_ETF_SKEW_SECONDS:
                reasons.append("STOCK_ETF_SKEW_EXCEEDED")

        if (last is None or prev is None or low is None or high is None or vol is None or amt is None
                or not vol_ok or not amt_ok):
            reasons.append("STOCK_QUOTE_FIELDS_MISSING")
        elif prev <= 0 or low <= 0 or not (low <= last <= high) or vol <= 0 or amt <= 0:
            reasons.append("STOCK_QUOTE_INVALID_VALUES")
        else:
            with localcontext(PRECISION):
                g_val = last / prev - Decimal(1)
                if etf_info is not None:
                    rel_gain = g_val - etf_info["g_etf"]
            parsed_quote = {
                "last": last,
                "prev_close": prev,
                "low": low,
                "high": high,
                "volume_shares": vol,
                "amount_cny": amt,
                "observed_at": obs,
            }
            # Chase guard (> 7% mainboard, > 13% ChiNext/STAR; exact equality stays and takes penalty).
            defaults = board_rule_defaults(board)
            if defaults is not None and g_val > defaults["chase_gain"]:
                reasons.append("CHASE_GAIN_EXCEEDED")
            # Exchange effective limit_up check (independent from research chase guard).
            if rule_info and rule_info.get("limit_up") is not None:
                lim_up = _dec(rule_info["limit_up"])
                if lim_up is not None and lim_up > 0 and last >= lim_up:
                    reasons.append("AT_LIMIT_UP")

    dedup_reasons = list(dict.fromkeys(reasons))
    eligible = len(dedup_reasons) == 0 and etf_info is not None and parsed_quote is not None
    bucket = gain_bucket(g_val)
    tags.append(f"BUCKET_{bucket}")

    frozen_quote_json = None
    if isinstance(stock_quote, dict):
        frozen_quote_json = {
            k: stock_quote.get(k)
            for k in (
                "price_cny", "pre_close_cny", "prev_close", "low_cny", "high_cny",
                "volume_shares", "amount_cny", "observed_at", "source",
                "volume_unit_verified", "amount_unit_verified",
            )
            if k in stock_quote
        }
    return {
        "stock_code": code,
        "board_type": board,
        "weight_rank": item["weight_rank"],
        "weight": item["weight"],
        "weight_as_of": weight_as_of,
        "frozen_quote": frozen_quote_json,
        "quote_ref": f"stock_research:{sr_batch}:{code}" if (sr_batch and frozen_quote_json) else None,
        "status_ref": status_info.get("refs"),
        "rule_ref": rule_info,
        "adv5": adv5_val,
        "daily_refs": {"days": (adv5_info or {}).get("days", []), "batches": (adv5_info or {}).get("batches", [])},
        "eligible": eligible,
        "primary_filter_reason": None if eligible else dedup_reasons[0],
        "filter_reasons": dedup_reasons,
        "g": g_val,
        "relative_gain": rel_gain,
        "bucket": bucket,
        "tags": tags,
        "_parsed_quote": parsed_quote,
    }
