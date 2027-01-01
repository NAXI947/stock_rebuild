"""Read-only published report intake, multi-sector grouping, and account-revision attribution.

Only projects required JSON sub-paths from events.payload to avoid TOAST blow-up
on the multi-megabyte etf_recommendations subtree. Never acquires mapping
publication locks or account locks, and never reads entry_admission.read_states.
"""
from datetime import date, datetime, time, timedelta
import json

from modules.strategy_hermes.ledger import fingerprint
from modules.strategy_hermes.simulator import CHINA, moment
from modules.strategy_hermes.stage2.penetration import product_entry_reason
from . import CONTRACT_ELIGIBLE_ENTRIES, ENTRY_PHASES, SLOTS

EXPECTED_REPORT_FIELDS_SQL = """
SELECT j.ns,
       j.report_id,
       j.run_id::text AS source_run_id,
       j.trade_date,
       j.slot,
       j.updated_at,
       e.at AS report_at,
       e.payload->>'round_slot' AS payload_slot,
       e.payload->>'data_as_of' AS data_as_of,
       e.payload->'sectors' AS payload_sectors,
       e.payload#>>'{input_meta,mapping_version}' AS payload_mapping_version,
       (e.payload#>'{input_meta,octop}') - 'research_explanations'::text - 'market_evidence'::text AS payload_octop,
       e.payload#>'{input_meta,entry_admission}' AS payload_entry_admission,
       e.payload#>'{input_meta,manual_recovery}' AS payload_manual_recovery,
       j.context->>'cutoff' AS ctx_cutoff,
       j.context->'calendar' AS ctx_calendar,
       j.context#>>'{mapping,version}' AS ctx_mapping_version,
       j.context#>'{mapping,products}' AS ctx_mapping_products,
       j.context#>'{mapping,weights}' AS ctx_mapping_weights,
       j.context#>'{mapping,sectors}' AS ctx_mapping_sectors,
       j.context#>>'{request,market_snapshot_id}' AS ctx_market_snapshot_id,
       j.context#>>'{request,buy_priority_contract}' AS ctx_contract,
       j.context#>>'{request,trade_date}' AS ctx_request_trade_date,
       j.context#>>'{request,round_slot}' AS ctx_request_slot,
       j.context#>>'{request,planned_at}' AS ctx_planned_at,
       j.context#>'{request,etf_pair_facts}' AS ctx_pair_facts,
       j.context#>'{request,evidence}' AS ctx_evidence,
       j.context#>'{analysis,sectors}' AS ctx_analysis_sectors,
       j.context#>'{market,stock_research}' AS ctx_stock_research,
       j.context#>'{market,quotes}' AS ctx_parent_quotes
FROM native_round_attempts j
JOIN events e
  ON e.ns = j.ns AND e.kind = 'report' AND e.id = j.report_id
WHERE j.ns = %s AND j.report_id = %s AND j.state = 'PUBLISHED'
ORDER BY (j.retry_of IS NOT NULL) DESC, j.updated_at DESC
LIMIT 1
"""


def _decode(value):
    if value is None:
        return None
    if isinstance(value, (str, bytes)):
        return json.loads(value, parse_float=str)
    return value


def _safe_moment(value):
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        if value.utcoffset() is None:
            raise ValueError("timestamp requires timezone")
        return value.astimezone(CHINA)
    return moment(str(value))


def _planned_at(trade_date_str, slot, raw_planned=None):
    if raw_planned:
        try:
            return _safe_moment(raw_planned)
        except (ValueError, TypeError):
            pass
    if slot in SLOTS:
        return datetime.combine(date.fromisoformat(trade_date_str), time.fromisoformat(slot), tzinfo=CHINA)
    return None


def list_pending_reports(conn, ns, trade_date, *, strategy_version, mode, limit=50):
    """Lightweight index scan of PUBLISHED reports not yet finalized in stk_pen_reports."""
    rows = conn.execute(
        """SELECT j.report_id, j.run_id::text, j.trade_date, j.slot, j.updated_at
           FROM native_round_attempts j
           WHERE j.ns = %s
             AND j.trade_date = %s::date
             AND j.state = 'PUBLISHED'
             AND j.report_id IS NOT NULL
             AND NOT EXISTS (
                 SELECT 1 FROM stk_pen_reports r
                 WHERE r.ns = j.ns
                   AND r.report_id = j.report_id
                   AND r.strategy_version = %s
                   AND r.mode = %s
             )
           ORDER BY j.updated_at ASC, j.report_id ASC
           LIMIT %s""",
        (ns, trade_date, strategy_version, mode, limit),
    ).fetchall()
    seen = {}
    for report_id, source_run_id, day, slot, updated_at in rows:
        seen[report_id] = {
            "report_id": report_id,
            "source_run_id": source_run_id,
            "trade_date": day.isoformat() if isinstance(day, date) else str(day),
            "slot": slot,
            "updated_at": _safe_moment(updated_at),
        }
    return list(seen.values())


def list_unprocessed_historical_reports(conn, ns, before_date_str, min_date_str, *, strategy_version, limit=15):
    """Bounded scan of historical PUBLISHED reports (< before_date_str) missing from stk_pen_reports."""
    rows = conn.execute(
        """SELECT j.report_id, j.run_id::text, j.trade_date, j.slot, j.updated_at
           FROM native_round_attempts j
           WHERE j.ns = %s
             AND j.trade_date >= %s::date
             AND j.trade_date < %s::date
             AND j.state = 'PUBLISHED'
             AND j.report_id IS NOT NULL
             AND NOT EXISTS (
                 SELECT 1 FROM stk_pen_reports r
                 WHERE r.ns = j.ns
                   AND r.report_id = j.report_id
                   AND r.strategy_version = %s
             )
           ORDER BY j.trade_date DESC, j.updated_at DESC, j.report_id ASC
           LIMIT %s""",
        (ns, min_date_str, before_date_str, strategy_version, limit),
    ).fetchall()
    seen = {}
    for report_id, source_run_id, day, slot, updated_at in rows:
        seen[report_id] = {
            "report_id": report_id,
            "source_run_id": source_run_id,
            "trade_date": day.isoformat() if isinstance(day, date) else str(day),
            "slot": slot,
            "updated_at": _safe_moment(updated_at),
        }
    return list(seen.values())


def fetch_report_bundle(conn, ns, report_id):
    """Fetch a single published report with only the JSON subtrees needed by v1.4."""
    row = conn.execute(EXPECTED_REPORT_FIELDS_SQL, (ns, report_id)).fetchone()
    if row is None:
        return None
    columns = [
        "ns", "report_id", "source_run_id", "trade_date", "slot", "updated_at",
        "report_at", "payload_slot", "data_as_of", "payload_sectors",
        "payload_mapping_version", "payload_octop", "payload_entry_admission",
        "payload_manual_recovery", "ctx_cutoff", "ctx_calendar",
        "ctx_mapping_version", "ctx_mapping_products", "ctx_mapping_weights",
        "ctx_mapping_sectors", "ctx_market_snapshot_id", "ctx_contract",
        "ctx_request_trade_date", "ctx_request_slot", "ctx_planned_at",
        "ctx_pair_facts", "ctx_evidence", "ctx_analysis_sectors",
        "ctx_stock_research", "ctx_parent_quotes",
    ]
    data = dict(zip(columns, row, strict=True))
    trade_date_str = data["trade_date"].isoformat() if isinstance(data["trade_date"], date) else str(data["trade_date"])
    return {
        "ns": data["ns"],
        "report_id": data["report_id"],
        "source_run_id": data["source_run_id"],
        "trade_date": trade_date_str,
        "slot": data["slot"],
        "updated_at": _safe_moment(data["updated_at"]),
        "report_at": _safe_moment(data["report_at"]),
        "payload_slot": data["payload_slot"],
        "data_as_of": _safe_moment(data["data_as_of"]),
        "payload_sectors": _decode(data["payload_sectors"]) or {},
        "payload_mapping_version": data["payload_mapping_version"],
        "payload_octop": _decode(data["payload_octop"]) or {},
        "payload_entry_admission": _decode(data["payload_entry_admission"]) or {},
        "payload_manual_recovery": _decode(data["payload_manual_recovery"]),
        "cutoff": _safe_moment(data["ctx_cutoff"]),
        "calendar": _decode(data["ctx_calendar"]) or [],
        "mapping_version": data["ctx_mapping_version"],
        "mapping_products": _decode(data["ctx_mapping_products"]) or {},
        "mapping_weights": _decode(data["ctx_mapping_weights"]) or {},
        "mapping_sectors": _decode(data["ctx_mapping_sectors"]) or {},
        "market_snapshot_id": data["ctx_market_snapshot_id"],
        "contract": data["ctx_contract"],
        "request_trade_date": data["ctx_request_trade_date"],
        "request_slot": data["ctx_request_slot"],
        "planned_at": _planned_at(trade_date_str, data["slot"], data["ctx_planned_at"]),
        "pair_facts": _decode(data["ctx_pair_facts"]) or {},
        "evidence": _decode(data["ctx_evidence"]) or {},
        "analysis_sectors": _decode(data["ctx_analysis_sectors"]) or [],
        "stock_research": _decode(data["ctx_stock_research"]) or {},
        "parent_quotes": _decode(data["ctx_parent_quotes"]) or {},
    }


def validate_report_bundle(bundle):
    """Return (status, error_code) per spec §2.1.1."""
    if bundle.get("contract") != CONTRACT_ELIGIBLE_ENTRIES:
        return "ISOLATED", "UNSUPPORTED_CONTRACT"
    trade_date = bundle.get("trade_date")
    slot = bundle.get("slot")
    if not trade_date or slot not in SLOTS:
        return "ISOLATED", "INVALID_ROUND_IDENTITY"
    if not bundle.get("mapping_version") or bundle.get("payload_mapping_version") != bundle.get("mapping_version"):
        return "ISOLATED", "MAPPING_VERSION_CONFLICT"
    octop = bundle.get("payload_octop") or {}
    if not bundle.get("market_snapshot_id") or octop.get("market_snapshot_id") != bundle.get("market_snapshot_id"):
        return "ISOLATED", "SNAPSHOT_ID_CONFLICT"
    try:
        input_cutoff = _safe_moment(octop.get("input_cutoff"))
    except (ValueError, TypeError):
        input_cutoff = None
    cutoff = bundle.get("cutoff")
    if cutoff is None or input_cutoff is None or input_cutoff != cutoff:
        return "ISOLATED", "CUTOFF_CONFLICT"
    report_at = bundle.get("report_at")
    if report_at is None or report_at.date().isoformat() != trade_date:
        return "ISOLATED", "REPORT_DATE_CONFLICT"
    if bundle.get("request_trade_date") and bundle["request_trade_date"] != trade_date:
        return "ISOLATED", "REQUEST_DATE_CONFLICT"
    if bundle.get("request_slot") and bundle["request_slot"] != slot:
        return "ISOLATED", "REQUEST_SLOT_CONFLICT"
    if bundle.get("payload_slot") and bundle["payload_slot"] != slot:
        return "ISOLATED", "PAYLOAD_SLOT_CONFLICT"
    return "OK", None


def _option_map(evidence_sectors, analysis_sectors):
    """Build (sid, etf) -> product option from request.evidence, cross-checked against analysis.sectors."""
    ev_map = {}
    for sid, ev in (evidence_sectors or {}).items():
        if not isinstance(ev, dict):
            continue
        for product in ((ev.get("etf_options") or {}).get("products") or ()):
            if isinstance(product, dict) and isinstance(product.get("etf"), str):
                ev_map[(sid, product["etf"])] = product
    an_map = {}
    for sec in (analysis_sectors or ()):
        if not isinstance(sec, dict) or not isinstance(sec.get("sector_id"), str):
            continue
        sid = sec["sector_id"]
        for product in ((sec.get("etf_options") or {}).get("products") or ()):
            if isinstance(product, dict) and isinstance(product.get("etf"), str):
                an_map[(sid, product["etf"])] = product
    return ev_map, an_map


def _quote_signature(option, product_meta):
    quote = (option or {}).get("quote") or {}
    return (
        None if quote.get("price_cny") is None else str(quote.get("price_cny")),
        None if quote.get("prev_close") is None else str(quote.get("prev_close")),
        None if quote.get("observed_at") is None else str(quote.get("observed_at")),
        (option or {}).get("index") or (product_meta or {}).get("index_code"),
    )


def _options_consistent(ev_opt, an_opt):
    if ev_opt is None or an_opt is None:
        return True
    q1 = ev_opt.get("quote") or {}
    q2 = an_opt.get("quote") or {}
    return (
        str(q1.get("price_cny")) == str(q2.get("price_cny"))
        and str(q1.get("prev_close")) == str(q2.get("prev_close"))
        and str(q1.get("observed_at")) == str(q2.get("observed_at"))
        and ev_opt.get("execution_eligibility") == an_opt.get("execution_eligibility")
    )


def extract_signals_and_runs(bundle):
    """Group explicit AI ETF choices into one run per (report_id, etf), keeping all sector signals.

    Deterministic regardless of sector key ordering (spec §2.2, P0-4, A06).
    """
    octop = bundle.get("payload_octop") or {}
    choices = octop.get("etf_choices") or {}
    sectors_payload = bundle.get("payload_sectors") or {}
    pair_facts = bundle.get("pair_facts") or {}
    mapping_products = bundle.get("mapping_products") or {}
    cutoff = bundle.get("cutoff")
    ev_map, an_map = _option_map(bundle.get("evidence"), bundle.get("analysis_sectors"))

    order = octop.get("buy_priority_order") or []
    submitted = octop.get("buy_priority_submitted") or {}
    queued_map = octop.get("buy_priority_etfs") or {}
    warnings = octop.get("buy_priority_warnings") or {}
    demoted = octop.get("buy_priority_demoted") or {}

    grouped = {}
    for sid in sorted(choices):
        etf_list = choices.get(sid) or []
        if not isinstance(etf_list, list):
            continue
        sec_info = sectors_payload.get(sid) or {}
        phase = sec_info.get("phase")
        dup_ev = bool(sec_info.get("duplicate_evidence"))
        evidence_key = sec_info.get("evidence_key")
        queued_for_sec = set(queued_map.get(sid) or ())
        eff_priority = (order.index(sid) + 1) if sid in order else None
        raw_priority = submitted.get(sid) if type(submitted.get(sid)) is int else None
        warning = warnings.get(sid)
        demotion = demoted.get(sid)

        for etf in dict.fromkeys(code for code in etf_list if isinstance(code, str) and code):
            product_meta = mapping_products.get(etf)
            adm_reason = product_entry_reason(product_meta, cutoff) if (isinstance(product_meta, dict) and cutoff) else "PRODUCT_MISSING"
            product_admitted = adm_reason is None
            pair = ((pair_facts.get(sid) or {}).get(etf)) or {}
            entry_allowed = pair.get("entry_allowed") if "entry_allowed" in pair else None
            ev_opt = ev_map.get((sid, etf))
            an_opt = an_map.get((sid, etf))
            option = ev_opt or an_opt
            eligibility = (option or {}).get("execution_eligibility")
            consistent = _options_consistent(ev_opt, an_opt)

            reasons = []
            if phase not in ENTRY_PHASES:
                reasons.append(f"PHASE_{phase or 'UNKNOWN'}")
            if dup_ev:
                reasons.append("REUSED")
            if not consistent:
                reasons.append("OPTION_ANALYSIS_CONFLICT")
            if not product_admitted:
                reasons.append(adm_reason or "PRODUCT_NOT_ADMITTED")
            if entry_allowed is not True:
                reasons.append("PAIR_NOT_ALLOWED")
            if eligibility != "READY":
                reasons.append(f"ELIGIBILITY_{eligibility or 'MISSING'}")

            is_primary_signal = not reasons
            primary_reason = None if is_primary_signal else reasons[0]
            sig = {
                "sector_id": sid,
                "phase": phase,
                "selected": True,
                "product_admitted": product_admitted,
                "entry_allowed": bool(entry_allowed) if entry_allowed is not None else None,
                "eligibility": eligibility,
                "queued": etf in queued_for_sec,
                "raw_priority": raw_priority,
                "priority": eff_priority,
                "demotion": demotion,
                "warning": warning,
                "evidence_key": evidence_key,
                "reuse_ref": evidence_key if dup_ev else None,
                "is_primary": is_primary_signal,
                "reason": primary_reason,
                "source_ref": {
                    "sector_id": sid,
                    "phase": phase,
                    "reasons": reasons,
                    "duplicate_evidence": dup_ev,
                    "option_consistent": consistent,
                    "quote": (option or {}).get("quote"),
                    "index_code": (option or {}).get("index") or (product_meta or {}).get("index_code"),
                },
                "_option": option,
                "_signature": _quote_signature(option, product_meta),
            }
            grouped.setdefault(etf, []).append(sig)

    runs = []
    for etf in sorted(grouped):
        sigs = sorted(grouped[etf], key=lambda item: item["sector_id"])
        signatures = {s["_signature"] for s in sigs if s["_option"] is not None}
        conflict = len(signatures) > 1 or any(not s["source_ref"]["option_consistent"] for s in sigs)
        any_primary = any(s["is_primary"] for s in sigs)
        chosen_opt = next((s["_option"] for s in sigs if s["is_primary"] and s["_option"] is not None), None)
        if chosen_opt is None:
            chosen_opt = next((s["_option"] for s in sigs if s["_option"] is not None), None)
        product_meta = mapping_products.get(etf) or {}
        index_code = (chosen_opt or {}).get("index") or product_meta.get("index_code")
        etf_quote = (chosen_opt or {}).get("quote") if chosen_opt else None
        if etf_quote and "parent_quotes" in bundle:
            # Only the high from the exact option snapshot is admissible.
            from modules.strategy_hermes.stage2.v22_inputs import _day_high
            high = _day_high(bundle["parent_quotes"].get(etf), etf_quote, cutoff)
            etf_quote = dict(etf_quote, stock_day_high=high)
        for s in sigs:
            s.pop("_option", None)
            s.pop("_signature", None)
        if conflict:
            run_status = "ISOLATED"
            error_code = "INPUT_CONFLICT"
            sample_quality = "INPUT_CONFLICT"
            is_primary = False
        elif any_primary:
            run_status = "PENDING"
            error_code = None
            sample_quality = "PENDING"
            is_primary = True
        else:
            run_status = "NOT_READY"
            error_code = sigs[0]["reason"] or "NOT_READY"
            sample_quality = "NOT_READY"
            is_primary = False

        runs.append({
            "etf": etf,
            "index_code": index_code,
            "etf_frozen_quote": etf_quote,
            "etf_quote_ref": f"option:{bundle['report_id']}:{etf}:{bundle['market_snapshot_id']}" if etf_quote else None,
            "is_primary": is_primary,
            "status": run_status,
            "error_code": error_code,
            "sample_quality": sample_quality,
            "signals": sigs,
            "conflict_signatures": [list(sig) for sig in sorted(signatures)] if conflict else [],
        })
    return runs


def resolve_account_revision(account_body, report_at):
    """Resolve the exact account_revision active at report_at from revision_history[].

    Validates the previous-id chain and monotonic effective_at; returns ('UNKNOWN', ref)
    when history is missing, broken, or ambiguous (spec §2.3, A07).
    """
    if not isinstance(account_body, dict) or report_at is None:
        return "UNKNOWN", {"basis": "NO_ACCOUNT_BODY"}
    raw_history = account_body.get("revision_history")
    if not isinstance(raw_history, list) or not raw_history:
        return "UNKNOWN", {"basis": "MISSING_REVISION_HISTORY"}
    entries = []
    for item in raw_history:
        if not isinstance(item, dict) or not item.get("id") or not item.get("effective_at"):
            return "UNKNOWN", {"basis": "MALFORMED_REVISION_HISTORY"}
        try:
            eff = _safe_moment(item["effective_at"])
        except (ValueError, TypeError):
            return "UNKNOWN", {"basis": "INVALID_REVISION_TIMESTAMP"}
        entries.append({
            "id": str(item["id"]),
            "previous": None if item.get("previous") is None else str(item["previous"]),
            "effective_at": eff,
            "sha256": item.get("sha256"),
        })
    entries.sort(key=lambda x: x["effective_at"])
    for idx in range(1, len(entries)):
        if entries[idx]["effective_at"] < entries[idx - 1]["effective_at"]:
            return "UNKNOWN", {"basis": "NON_MONOTONIC_HISTORY"}
        if entries[idx]["previous"] != entries[idx - 1]["id"]:
            return "UNKNOWN", {"basis": "BROKEN_REVISION_CHAIN", "at": entries[idx]["id"]}

    if report_at < entries[0]["effective_at"]:
        prev = entries[0]["previous"]
        if prev:
            return prev, {"basis": "BEFORE_FIRST_SWITCH", "first_effective_at": entries[0]["effective_at"].isoformat()}
        return "UNKNOWN", {"basis": "BEFORE_FIRST_SWITCH_NO_PREVIOUS"}

    chosen = [e for e in entries if e["effective_at"] <= report_at][-1]
    return chosen["id"], {
        "basis": "REVISION_HISTORY",
        "effective_at": chosen["effective_at"].isoformat(),
        "previous": chosen["previous"],
        "sha256": chosen["sha256"],
    }


def _classify_reason_group(raw_code, layer):
    if raw_code in ("SKIP_INTRADAY_SYS_RISK", "RED_LIGHT_SKIPPED"):
        return "BLOCKED_RED_LIGHT"
    if raw_code in ("DAILY_TREND_UNKNOWN", "CHASE_GAIN_UNKNOWN", "CHASE_HIGH_UNKNOWN", "BUY_PRIORITY_FALLBACK"):
        return "WARNING_ONLY"
    if raw_code in ("SKIP_CHASE_DAY_GAIN", "SKIP_CHASE_DAY_HIGH"):
        return "BLOCKED_CHASE"
    if raw_code == "SKIP_NON_BULLISH_DAILY_IN_RANGE":
        return "BLOCKED_DAILY_TREND"
    if raw_code in ("SKIP_ACCOUNT_LIMIT", "SECTOR_OCCUPIED", "SECTOR_LOWER_RANK"):
        return "BLOCKED_CAPACITY"
    if raw_code == "SKIP_ACTIVE":
        return "BLOCKED_ACTIVE"
    if raw_code in ("SKIP_UNVERIFIED", "SKIP_ENTRY_FACTS", "TRADE_UNIT_CHANGED", "RULE_REVIEW_REQUIRED"):
        return "BLOCKED_ADMISSION"
    if raw_code in ("FILLED", "PARTIAL_FILL", "BUY_ORDERED", "PENDING"):
        return "PASSED_ETF"
    if raw_code == "CANCELLED":
        return "CANCELLED"
    if layer == "LIVE_FOLLOW" and raw_code == "NOT_APPLICABLE":
        return "NOT_APPLICABLE"
    return "UNRESOLVED"


def extract_gates(bundle, run, account_body, account_revision, *, live_snapshot=None, observed_at=None):
    """Build four-layer attribution rows for one run without ever inferring blocks from prices."""
    observed = observed_at or datetime.now(CHINA)
    report_id = bundle["report_id"]
    etf = run["etf"]
    gates = []

    def add(scope_key, layer, ev_key, stage_status, raw_code, reason_group, *,
            regime=None, sys_risk=None, event_at=None, source_ref=None, rev=0, acct_rev=None):
        gates.append({
            "scope_key": scope_key,
            "layer": layer,
            "evidence_key": ev_key,
            "revision": rev,
            "account_revision": acct_rev or account_revision,
            "stage_status": stage_status,
            "raw_code": raw_code,
            "reason_group": reason_group,
            "regime": regime,
            "sys_risk": sys_risk,
            "event_at": event_at,
            "observed_at": observed,
            "source_ref": source_ref or {},
        })

    # Layer 1: Research signals (per sector).
    for sig in run["signals"]:
        ek = fingerprint([report_id, etf, sig["sector_id"], "RESEARCH", sig.get("evidence_key")])[:24]
        add(
            sig["sector_id"],
            "RESEARCH",
            ek,
            "PRIMARY" if sig["is_primary"] else "DIAGNOSTIC",
            sig.get("reason") or "READY",
            "RESEARCH_READY" if sig["is_primary"] else "RESEARCH_NON_PRIMARY",
            event_at=bundle.get("cutoff"),
            source_ref={"phase": sig.get("phase"), "queued": sig.get("queued"), "priority": sig.get("priority")},
        )

    # Layer 2: Publication entry admission (read-only snapshot in payload.input_meta).
    adm = (bundle.get("payload_entry_admission") or {}).get(etf)
    if isinstance(adm, dict):
        adm_status = adm.get("status")
        adm_reason = adm.get("reason")
        if adm_status == "READY":
            group = "ADMISSION_READY"
        elif adm_status in ("BLOCKED", "PENDING", "REJECTED"):
            group = "BLOCKED_ADMISSION"
        else:
            group = "UNKNOWN"
        checked_at = None
        if adm.get("checked_at"):
            try:
                checked_at = _safe_moment(adm["checked_at"])
            except (ValueError, TypeError):
                checked_at = None
        add(
            etf,
            "PUBLICATION",
            fingerprint([report_id, etf, "PUBLICATION", adm_status, adm_reason])[:24],
            adm_status or "UNKNOWN",
            adm_reason,
            group,
            event_at=checked_at,
            source_ref={"mapping_version": adm.get("mapping_version"), "trade_unit": adm.get("trade_unit")},
        )
    else:
        add(
            etf,
            "PUBLICATION",
            fingerprint([report_id, etf, "PUBLICATION", "MISSING"])[:24],
            "UNKNOWN",
            None,
            "UNKNOWN",
            source_ref={"note": "entry_admission_absent"},
        )

    # Layer 3: Simulated ETF account (read-only JSON projection).
    sim_found = False
    sim_entered = False
    sim_red_open = False
    cycle_day = None
    if isinstance(account_body, dict):
        def check_rev_conflict(item_rev_obj):
            if isinstance(item_rev_obj, dict) and item_rev_obj.get("id"):
                ev_rev = str(item_rev_obj["id"])
                if account_revision != "UNKNOWN" and ev_rev != account_revision:
                    return ev_rev, True
                return ev_rev, False
            return account_revision, False

        for item in account_body.get("audit") or ():
            if not isinstance(item, dict):
                continue
            if item.get("event") == report_id and item.get("etf") == etf:
                sim_found = True
                raw_code = item.get("reason")
                ev_rev, conflict = check_rev_conflict(item.get("strategy_revision"))
                group = "REVISION_CONFLICT" if conflict else _classify_reason_group(raw_code, "SIM_ACCOUNT")
                ev_at = None
                if item.get("published_at") or item.get("data_at"):
                    try:
                        ev_at = _safe_moment(item.get("published_at") or item.get("data_at"))
                    except (ValueError, TypeError):
                        ev_at = None
                add(
                    etf,
                    "SIM_ACCOUNT",
                    fingerprint([report_id, etf, "AUDIT", raw_code, str(ev_at)])[:24],
                    "REVISION_CONFLICT" if conflict else ("WARNING" if group == "WARNING_ONLY" else "RECORDED"),
                    raw_code,
                    group,
                    regime=item.get("regime"),
                    sys_risk=item.get("sys_risk_state"),
                    event_at=ev_at,
                    acct_rev=ev_rev,
                    source_ref={"source": "v22_accounts.audit"},
                )

        order_prefix = f"{report_id}:{etf}:"
        for ord_item in account_body.get("orders") or ():
            if not isinstance(ord_item, dict):
                continue
            oid = str(ord_item.get("id") or "")
            if not oid.startswith(order_prefix) or ord_item.get("action") != "BUY":
                continue
            sim_found = True
            st = ord_item.get("state") or "UNKNOWN"
            ev_rev, conflict = check_rev_conflict(ord_item.get("strategy_revision"))
            if st in ("FILLED", "PENDING"):
                sim_entered = True
            ev_at = None
            if ord_item.get("at"):
                try:
                    ev_at = _safe_moment(ord_item["at"])
                except (ValueError, TypeError):
                    ev_at = None
            raw_code = ord_item.get("close_reason") if st == "CANCELLED" else st
            group = "REVISION_CONFLICT" if conflict else (
                "PASSED_ETF" if st in ("FILLED", "PENDING") else _classify_reason_group(raw_code, "SIM_ACCOUNT")
            )
            add(
                etf,
                "SIM_ACCOUNT",
                fingerprint([report_id, etf, "ORDER", oid, st])[:24],
                st,
                raw_code,
                group,
                event_at=ev_at,
                acct_rev=ev_rev,
                source_ref={"source": "v22_accounts.orders", "order_id": oid},
            )

        held_iter = list((account_body.get("positions") or {}).values()) + list(account_body.get("closed_cycles") or ())
        for cyc in held_iter:
            if not isinstance(cyc, dict) or cyc.get("etf") != etf:
                continue
            fills = (cyc.get("book") or {}).get("fills") or ()
            matched = [f for f in fills if isinstance(f, dict) and str(f.get("order_id") or "").startswith(order_prefix)]
            if not matched:
                continue
            sim_found = True
            sim_entered = True
            if cyc.get("sys_risk_at_open") is True:
                sim_red_open = True
            cycle_day = cyc.get("day")
            ev_rev, conflict = check_rev_conflict(cyc.get("strategy_revision"))
            add(
                etf,
                "SIM_ACCOUNT",
                fingerprint([report_id, etf, "CYCLE", matched[0].get("order_id")])[:24],
                "FILLED",
                "FILLED",
                "REVISION_CONFLICT" if conflict else "PASSED_ETF",
                regime=cyc.get("regime"),
                sys_risk="RED" if cyc.get("sys_risk_at_open") is True else None,
                acct_rev=ev_rev,
                source_ref={
                    "source": "v22_accounts.cycles",
                    "order_id": matched[0].get("order_id"),
                    "sys_risk_at_open": cyc.get("sys_risk_at_open"),
                    "day": cycle_day,
                },
            )

    if not sim_found:
        add(
            etf,
            "SIM_ACCOUNT",
            fingerprint([report_id, etf, "SIM_ACCOUNT", "UNRESOLVED"])[:24],
            "UNKNOWN",
            None,
            "UNRESOLVED",
            source_ref={"note": "no_matching_sim_evidence"},
        )

    # Layer 4: Live follow (strictly read-only committed projection).
    if not sim_entered:
        add(
            etf,
            "LIVE_FOLLOW",
            fingerprint([report_id, etf, "LIVE_FOLLOW", "NA"])[:24],
            "NOT_APPLICABLE",
            "NOT_APPLICABLE",
            "NOT_APPLICABLE",
        )
    elif sim_red_open:
        add(
            etf,
            "LIVE_FOLLOW",
            fingerprint([report_id, etf, "LIVE_FOLLOW", "RED_SKIP"])[:24],
            "SKIPPED",
            "SKIP_INTRADAY_SYS_RISK",
            "BLOCKED_RED_LIGHT",
            sys_risk="RED",
            source_ref={"note": "sys_risk_at_open_true"},
        )
    elif isinstance(live_snapshot, dict) and cycle_day:
        key = f"v22:{etf}:{cycle_day}"
        skipped = live_snapshot.get("skipped_cycles") if isinstance(live_snapshot.get("skipped_cycles"), dict) else {}
        followed = live_snapshot.get("follow_cycles") if isinstance(live_snapshot.get("follow_cycles"), dict) else {}
        if key in skipped:
            raw = str((skipped[key] or {}).get("reason") if isinstance(skipped[key], dict) else skipped[key])
            group = "BLOCKED_RED_LIGHT" if "SYS_RISK" in raw else "LIVE_SKIPPED"
            add(
                etf,
                "LIVE_FOLLOW",
                fingerprint([report_id, etf, "LIVE_FOLLOW", key, raw])[:24],
                "SKIPPED",
                raw,
                group,
                source_ref={"cycle_key": key},
            )
        elif key in followed:
            add(
                etf,
                "LIVE_FOLLOW",
                fingerprint([report_id, etf, "LIVE_FOLLOW", key, "FOLLOWED"])[:24],
                "FOLLOWED",
                "FOLLOWED",
                "PASSED_ETF",
                source_ref={"cycle_key": key},
            )
        else:
            add(
                etf,
                "LIVE_FOLLOW",
                fingerprint([report_id, etf, "LIVE_FOLLOW", key, "UNKNOWN"])[:24],
                "UNKNOWN",
                None,
                "UNKNOWN",
                source_ref={"cycle_key": key},
            )
    else:
        add(
            etf,
            "LIVE_FOLLOW",
            fingerprint([report_id, etf, "LIVE_FOLLOW", "NO_SNAPSHOT"])[:24],
            "UNKNOWN",
            None,
            "UNKNOWN",
        )

    # Mark ambiguity if same-layer SIM_ACCOUNT has both hard block and PASSED_ETF.
    sim_groups = {g["reason_group"] for g in gates if g["layer"] == "SIM_ACCOUNT"}
    if "PASSED_ETF" in sim_groups and any(x.startswith("BLOCKED_") for x in sim_groups):
        for g in gates:
            if g["layer"] == "SIM_ACCOUNT":
                g["source_ref"]["ambiguous_same_layer"] = True
    return gates
