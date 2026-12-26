"""Database transactions T0-T3 for stk_pen_* (acceptance, lock-in, settlement, independent R2)."""
from datetime import date, datetime
import json

from modules.strategy_hermes.ledger import encode, fingerprint
from modules.strategy_hermes.simulator import CHINA, moment

from . import (
    DATASET_NAME,
    LABEL_VERSION,
    STRATEGY_VERSION,
    TOPIC_DATASETS,
    frozen_parameters,
)
from .entry import (
    check_first_seen_timing,
    compute_deadline,
    evaluate_entry,
    r2_window_id,
    select_first_valid_pair,
    should_trigger_r2,
)
from .scoring import score_and_rank
from .sources import (
    extract_gates,
    extract_signals_and_runs,
    fetch_report_bundle,
    list_pending_reports,
    resolve_account_revision,
    validate_report_bundle,
)
from .universe import (
    classify_board,
    evaluate_candidate,
    extract_top15_constituents,
    gain_bucket,
    load_adv5,
    load_instrument_rules,
    load_priors,
    load_status_as_of,
    membership_labels,
    next_open_day,
    validate_frozen_etf_quote,
)


def _json(val):
    if val is None:
        return None
    if isinstance(val, (str, bytes)):
        return json.loads(val, parse_float=str)
    return val


def _emit_outbox(conn, ns, event_key, aggregate_id, observed_at, payload):
    conn.execute(
        """INSERT INTO stk_pen_outbox (ns, event_key, topic, dataset, aggregate_id, observed_at, payload)
           VALUES (%s, %s, %s, %s, %s, %s, %s::jsonb)
           ON CONFLICT (ns, event_key) DO NOTHING""",
        (ns, event_key, TOPIC_DATASETS, DATASET_NAME, str(aggregate_id), observed_at, encode(payload)),
    )


def _load_account_body(conn, ns):
    if conn.execute("SELECT to_regclass('v22_accounts')").fetchone()[0] is None:
        return None
    row = conn.execute("SELECT body FROM v22_accounts WHERE ns = %s", (ns,)).fetchone()
    return _json(row[0]) if row else None


def _load_live_snapshot(conn, ns):
    if conn.execute("SELECT to_regclass('qmt_live_snapshots')").fetchone()[0] is None:
        return None
    row = conn.execute(
        "SELECT body FROM qmt_live_snapshots WHERE ns = %s ORDER BY snapshot_at DESC LIMIT 1",
        (ns,),
    ).fetchone()
    return _json(row[0]) if row else None


def _load_catalog_rows(conn, codes):
    if not codes:
        return {}
    if conn.execute("SELECT to_regclass('supplier_stock_catalog')").fetchone()[0] is None:
        return {}
    rows = conn.execute(
        "SELECT code, symbol, exchange, market, batch_id FROM supplier_stock_catalog WHERE code = ANY(%s::text[])",
        (sorted(set(codes)),),
    ).fetchall()
    return {
        code: {"code": code, "symbol": sym, "exchange": ex, "market": mkt, "batch_id": bid}
        for code, sym, ex, mkt, bid in rows
    }


def _load_calendar(conn, fallback_days):
    if conn.execute("SELECT to_regclass('supplier_trade_calendar')").fetchone()[0] is not None:
        rows = conn.execute(
            "SELECT DISTINCT cal_date FROM supplier_trade_calendar WHERE exchange='SSE' AND is_open ORDER BY cal_date"
        ).fetchall()
        if rows:
            return [r[0].isoformat() for r in rows]
    return sorted({str(d) for d in (fallback_days or ())})


def accept_and_lock_report(
    ledger,
    report_id,
    *,
    mode="REPLAY",
    strategy_version=STRATEGY_VERSION,
    enable_sampling=False,
    first_seen_override=None,
    ranked_at_override=None,
    calendar_override=None,
):
    """Execute T0 (accept idempotently) + T1 (rank all parent ETFs atomically & register demands).

    External network calls are strictly forbidden inside this function.
    """
    ns = ledger.ns
    params = frozen_parameters()
    with ledger._connect() as conn, conn.transaction():
        bundle = fetch_report_bundle(conn, ns, report_id)
        if bundle is None:
            return {"status": "NOT_FOUND", "report_id": report_id}

        now_db = conn.execute("SELECT clock_timestamp()").fetchone()[0].astimezone(CHINA)
        first_seen = first_seen_override.astimezone(CHINA) if first_seen_override else now_db
        deadline_at = compute_deadline(bundle["trade_date"], first_seen) if mode == "FORWARD" else None
        is_late_fs, timing_flags = (
            check_first_seen_timing(first_seen, bundle.get("planned_at"), bundle.get("updated_at"))
            if mode == "FORWARD" else (False, [])
        )
        input_hash = fingerprint([
            bundle["report_id"], bundle["trade_date"], bundle["slot"],
            bundle["mapping_version"], bundle["market_snapshot_id"],
            bundle["cutoff"].isoformat() if bundle["cutoff"] else None,
            bundle["payload_octop"].get("etf_choices"),
            strategy_version, mode,
        ])

        # Idempotent T0: never reset first_seen_at / deadline_at on replay or duplicate delivery.
        existing = conn.execute(
            """SELECT id, status, first_seen_at, deadline_at, input_hash
               FROM stk_pen_reports
               WHERE ns = %s AND report_id = %s AND strategy_version = %s AND mode = %s
               FOR UPDATE""",
            (ns, report_id, strategy_version, mode),
        ).fetchone()
        if existing:
            ex_id, ex_status, ex_fs, ex_dl, ex_hash = existing
            if ex_hash != input_hash:
                return {"status": "CONFLICT", "report_fk": ex_id, "report_id": report_id, "error_code": "INPUT_HASH_MISMATCH"}
            if ex_status not in ("ACCEPTED", "PENDING"):
                return {"status": "ALREADY_LOCKED", "report_fk": ex_id, "report_id": report_id, "report_status": ex_status}
            report_fk, first_seen, deadline_at = ex_id, ex_fs.astimezone(CHINA), (ex_dl.astimezone(CHINA) if ex_dl else None)
        else:
            report_fk = conn.execute(
                """INSERT INTO stk_pen_reports (
                       ns, report_id, strategy_version, mode, source_run_id, trade_date, slot,
                       planned_at, reported_at, job_updated_at, cutoff, first_seen_at, deadline_at,
                       contract, input_hash, status, details
                   ) VALUES (%s,%s,%s,%s,%s,%s::date,%s,%s,%s,%s,%s,%s,%s,%s,%s,'ACCEPTED',%s::jsonb)
                   RETURNING id""",
                (
                    ns, report_id, strategy_version, mode, bundle["source_run_id"],
                    bundle["trade_date"], bundle["slot"], bundle["planned_at"], bundle["report_at"],
                    bundle["updated_at"], bundle["cutoff"], first_seen, deadline_at,
                    bundle["contract"], input_hash, encode({"timing_flags": timing_flags}),
                ),
            ).fetchone()[0]

        val_status, val_err = validate_report_bundle(bundle)
        if val_status != "OK":
            conn.execute(
                "UPDATE stk_pen_reports SET status='ISOLATED', error_code=%s WHERE ns=%s AND id=%s",
                (val_err, ns, report_fk),
            )
            _emit_outbox(conn, ns, f"report:{report_fk}:ISOLATED", report_fk, now_db,
                         {"report_id": report_id, "status": "ISOLATED", "error_code": val_err})
            return {"status": "ISOLATED", "report_fk": report_fk, "error_code": val_err}

        calendar_days = calendar_override or _load_calendar(conn, bundle.get("calendar"))
        target_day = next_open_day(calendar_days, bundle["trade_date"])
        account_body = _load_account_body(conn, ns)
        live_snap = _load_live_snapshot(conn, ns)
        account_rev, rev_ref = resolve_account_revision(account_body, bundle["report_at"])
        runs_spec = extract_signals_and_runs(bundle)

        # Collect all raw top-15 codes across all primary ETFs to batch prior/ADV5/status loads.
        top15_by_etf = {}
        all_stock_codes = set()
        for rspec in runs_spec:
            if not rspec["is_primary"]:
                continue
            w_as_of, top15, _, w_err = extract_top15_constituents(
                bundle["mapping_weights"], rspec["index_code"], bundle["trade_date"], bundle["cutoff"]
            )
            top15_by_etf[rspec["etf"]] = (w_as_of, top15, w_err)
            all_stock_codes.update(item["code"] for item in top15)

        sr_quotes = (bundle.get("stock_research") or {}).get("quotes") or {}
        sr_batch = (bundle.get("stock_research") or {}).get("batch")
        catalog_map = _load_catalog_rows(conn, all_stock_codes)
        adv5_map = load_adv5(conn, all_stock_codes, bundle["trade_date"], calendar_days, bundle["cutoff"])
        obs_as_of = now_db if mode == "FORWARD" else bundle["cutoff"]
        status_report = load_status_as_of(
            conn, ns, bundle["trade_date"], all_stock_codes | {r["etf"] for r in runs_spec},
            obs_as_of, active_at=bundle["cutoff"],
        )
        rule_map = load_instrument_rules(conn, ns, bundle["trade_date"], all_stock_codes | {r["etf"] for r in runs_spec}, obs_as_of)

        # Load & persist T-1 RIGHT/LEFT priors strictly at T 09:25:00+08.
        snap_ver, prior_records = load_priors(conn, ns, bundle["trade_date"], calendar_days, all_stock_codes, now=now_db)
        prior_ids = {}
        priors_by_code = {}
        for rec in prior_records:
            row_id = conn.execute(
                """INSERT INTO stk_pen_priors (
                       ns, trade_date, stock_code, family, cutoff_at, snapshot_version,
                       assessment_day, raw_score, status, published_at, version_id,
                       evidence_sha256, missing_reason, available_at
                   ) VALUES (%s,%s::date,%s,%s,%s,%s,%s::date,%s,%s,%s,%s,%s,%s,%s)
                   ON CONFLICT (ns, trade_date, stock_code, family, cutoff_at, snapshot_version)
                   DO UPDATE SET available_at = stk_pen_priors.available_at
                   RETURNING id""",
                (
                    ns, rec["trade_date"], rec["stock_code"], rec["family"], rec["cutoff_at"],
                    rec["snapshot_version"], rec["assessment_day"], rec["raw_score"], rec["status"],
                    rec["published_at"], rec["version_id"], rec["evidence_sha256"],
                    rec["missing_reason"], rec["available_at"],
                ),
            ).fetchone()[0]
            prior_ids[(rec["stock_code"], rec["family"])] = row_id
            priors_by_code[(rec["stock_code"], rec["family"])] = rec

        ranked_at = (
            ranked_at_override.astimezone(CHINA)
            if ranked_at_override
            else conn.execute("SELECT clock_timestamp()").fetchone()[0].astimezone(CHINA)
        )
        demand_symbols = set()
        run_ids = []

        for rspec in runs_spec:
            etf = rspec["etf"]
            run_input_hash = fingerprint([input_hash, etf, rspec["index_code"], snap_ver])
            w_as_of, top15, w_err = top15_by_etf.get(etf, (None, [], None))

            etf_info, etf_err = (
                validate_frozen_etf_quote(rspec["etf_frozen_quote"], bundle["trade_date"], bundle["cutoff"])
                if rspec["is_primary"] else (None, None)
            )
            evaluated = []
            scored_rows = []
            picks = []
            score_meta = {"expected_count": 0, "checked_count": 0, "eligible_count": 0, "priced_weight_ratio": None}

            if rspec["status"] == "ISOLATED":
                run_status = "ISOLATED"
                sample_quality = "INPUT_CONFLICT"
                error_code = rspec["error_code"]
            elif not rspec["is_primary"]:
                run_status = "NOT_READY"
                sample_quality = "NOT_READY"
                error_code = rspec["error_code"]
            elif w_err:
                run_status = "MAPPING_GAP"
                sample_quality = "MAPPING_GAP"
                error_code = w_err
            elif etf_err:
                run_status = "ETF_QUOTE_INVALID"
                sample_quality = "ETF_QUOTE_INVALID"
                error_code = etf_err
            else:
                for item in top15:
                    code = item["code"]
                    evaluated.append(evaluate_candidate(
                        item,
                        stock_quote=sr_quotes.get(code),
                        etf_info=etf_info,
                        trade_date_str=bundle["trade_date"],
                        cutoff_at=bundle["cutoff"],
                        catalog_row=catalog_map.get(code),
                        adv5_info=adv5_map.get(code),
                        status_info=status_report["per_symbol"].get(code, {"status_known": False, "refs": {}}),
                        rule_info=rule_map.get(code),
                        sr_batch=sr_batch,
                        weight_as_of=w_as_of,
                    ))
                scored_rows, picks, score_meta = score_and_rank(evaluated, etf, priors_by_code=priors_by_code)
                if not status_report["gate_passed"]:
                    # Status source missing/incomplete -> diagnostic only, NEVER formal entry or FILLABLE.
                    run_status = "DIAGNOSTIC_ONLY"
                    sample_quality = "DIAGNOSTIC_STATUS_GAP"
                    error_code = "STATUS_UNKNOWN"
                else:
                    run_status = "RANKED"
                    sample_quality = score_meta["sample_quality"]
                    error_code = None

            details = {
                "timing_flags": timing_flags,
                "status_gate": {
                    "daily_st_complete": status_report["daily_st_complete"],
                    "daily_suspend_complete": status_report["daily_suspend_complete"],
                    "intraday_complete": status_report["intraday_complete"],
                    "intraday_halt_ignored": status_report.get("intraday_halt_ignored", True),
                    "gate_passed": status_report["gate_passed"],
                    "coverage_refs": status_report["coverage_refs"],
                },
                "right_coverage": score_meta.get("right_coverage"),
                "conflict_signatures": rspec.get("conflict_signatures") or [],
                "prior_snapshot_version": snap_ver,
            }

            run_id = conn.execute(
                """INSERT INTO stk_pen_runs (
                       ns, report_fk, report_id, etf, strategy_version, mode, trade_date, slot,
                       account_revision, revision_ref, mapping_version, index_code, weight_as_of,
                       calendar_version, etf_frozen_quote, etf_quote_ref, parameters, input_hash,
                       is_primary, sample_quality, expected_count, checked_count, eligible_count,
                       priced_weight_ratio, status, error_code, details
                   ) VALUES (%s,%s,%s,%s,%s,%s,%s::date,%s,%s,%s::jsonb,%s,%s,%s::date,%s,%s::jsonb,%s,%s::jsonb,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb)
                   ON CONFLICT (ns, report_id, etf, strategy_version, mode) DO UPDATE
                     SET status = stk_pen_runs.status
                   RETURNING id""",
                (
                    ns, report_fk, report_id, etf, strategy_version, mode, bundle["trade_date"],
                    bundle["slot"], account_rev, encode(rev_ref), bundle["mapping_version"],
                    rspec["index_code"], w_as_of, "sse-stored" if calendar_days else None,
                    encode(rspec["etf_frozen_quote"]) if rspec["etf_frozen_quote"] else None,
                    rspec["etf_quote_ref"], encode(params), run_input_hash, rspec["is_primary"],
                    sample_quality, score_meta["expected_count"], score_meta["checked_count"],
                    score_meta["eligible_count"], score_meta["priced_weight_ratio"],
                    run_status, error_code, encode(details),
                ),
            ).fetchone()[0]
            run_ids.append(run_id)

            # Insert signals (all sectors, preserving multi-sector evidence per P0-4).
            sig_ids = {}
            for sig in rspec["signals"]:
                sid = conn.execute(
                    """INSERT INTO stk_pen_signals (
                           ns, run_id, sector_id, phase, selected, product_admitted, entry_allowed,
                           eligibility, queued, raw_priority, priority, demotion, warning,
                           evidence_key, reuse_ref, is_primary, reason, source_ref
                       ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb)
                       ON CONFLICT (ns, run_id, sector_id) DO UPDATE
                         SET reason = stk_pen_signals.reason
                       RETURNING id""",
                    (
                        ns, run_id, sig["sector_id"], sig["phase"], sig["selected"],
                        sig["product_admitted"], sig["entry_allowed"], sig["eligibility"],
                        sig["queued"], sig["raw_priority"], sig["priority"], sig["demotion"],
                        sig["warning"], sig["evidence_key"], sig["reuse_ref"],
                        sig["is_primary"], sig["reason"], encode(sig["source_ref"]),
                    ),
                ).fetchone()[0]
                sig_ids[sig["sector_id"]] = sid

            # Insert all top-15 candidates (even filtered rows).
            for c in scored_rows:
                conn.execute(
                    """INSERT INTO stk_pen_candidates (
                           ns, run_id, stock_code, board_type, weight_rank, weight, weight_as_of,
                           frozen_quote, quote_ref, status_ref, rule_ref, adv5, daily_refs,
                           prior_ref, left_prior_ref, eligible, primary_filter_reason, filter_reasons,
                           g, relative_gain, w_score, r_score, pen, r_adj, v_score, d_score, vwap,
                           q_score, e_score, l_score, f_score, pure_rank, fused_rank, tags
                       ) VALUES (%s,%s,%s,%s,%s,%s,%s::date,%s::jsonb,%s,%s::jsonb,%s::jsonb,%s,%s::jsonb,
                                 %s,%s,%s,%s,%s::jsonb,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb)
                       ON CONFLICT (ns, run_id, stock_code) DO NOTHING""",
                    (
                        ns, run_id, c["stock_code"], c["board_type"], c["weight_rank"], c["weight"],
                        c["weight_as_of"], encode(c["frozen_quote"]) if c["frozen_quote"] else None,
                        c["quote_ref"], encode(c["status_ref"]) if c["status_ref"] else None,
                        encode(c["rule_ref"]) if c["rule_ref"] else None, c["adv5"],
                        encode(c["daily_refs"]), prior_ids.get((c["stock_code"], "RIGHT")),
                        prior_ids.get((c["stock_code"], "LEFT")), c["eligible"],
                        c["primary_filter_reason"], encode(c["filter_reasons"]),
                        c["g"], c["relative_gain"], c["w_score"], c["r_score"], c["pen"],
                        c["r_adj"], c["v_score"], c["d_score"], c["vwap"], c["q_score"],
                        c["e_score"], c["l_score"], c["f_score"], c["pure_rank"], c["fused_rank"],
                        encode(c["tags"]),
                    ),
                )

            # Insert memberships per signal x candidate (enforces same ns & run via FK).
            if scored_rows:
                labels = membership_labels(
                    bundle["mapping_sectors"],
                    sorted(sig_ids),
                    [c["stock_code"] for c in scored_rows],
                    bundle["cutoff"],
                    bundle["trade_date"],
                )
                for sec_id, sid in sig_ids.items():
                    for code, (mem, ver, sref) in labels[sec_id].items():
                        conn.execute(
                            """INSERT INTO stk_pen_memberships (ns, signal_id, run_id, stock_code, membership, member_version, source_ref)
                               VALUES (%s,%s,%s,%s,%s,%s,%s::jsonb)
                               ON CONFLICT (ns, signal_id, stock_code) DO NOTHING""",
                            (ns, sid, run_id, code, mem, ver, encode(sref)),
                        )

            # Insert four frozen picks (for RANKED runs; also allow DIAGNOSTIC_ONLY empty picks with reason).
            if run_status == "RANKED":
                for p in picks:
                    conn.execute(
                        """INSERT INTO stk_pen_picks (ns, run_id, track, symbol, rank, r2_symbol, window_id, empty_reason)
                           VALUES (%s,%s,%s,%s,%s,%s,'MAIN',%s)
                           ON CONFLICT (ns, run_id, track) DO NOTHING""",
                        (ns, run_id, p["track"], p["symbol"], p["rank"], p["r2_symbol"], p["empty_reason"]),
                    )
                    if p["symbol"] and mode == "FORWARD" and enable_sampling:
                        demand_symbols.add(p["symbol"])
            elif run_status == "DIAGNOSTIC_ONLY":
                for track in ("ETF", "TOP_WEIGHT", "PURE", "FUSED"):
                    conn.execute(
                        """INSERT INTO stk_pen_picks (ns, run_id, track, symbol, rank, r2_symbol, window_id, empty_reason)
                           VALUES (%s,%s,%s,NULL,NULL,NULL,'MAIN','STATUS_UNKNOWN')
                           ON CONFLICT (ns, run_id, track) DO NOTHING""",
                        (ns, run_id, track),
                    )

            # Insert four-layer gate attribution.
            gates = extract_gates(bundle, rspec, account_body, account_rev, live_snapshot=live_snap, observed_at=now_db)
            for g in gates:
                conn.execute(
                    """INSERT INTO stk_pen_gates (
                           ns, run_id, scope_key, layer, evidence_key, revision, account_revision,
                           stage_status, raw_code, reason_group, regime, sys_risk, event_at, observed_at, source_ref
                       ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb)
                       ON CONFLICT (ns, run_id, scope_key, layer, evidence_key, revision) DO NOTHING""",
                    (
                        ns, run_id, g["scope_key"], g["layer"], g["evidence_key"], g["revision"],
                        g["account_revision"], g["stage_status"], g["raw_code"], g["reason_group"],
                        g["regime"], g["sys_risk"], g["event_at"], g["observed_at"], encode(g["source_ref"]),
                    ),
                )

            # Pre-seed PENDING reference_returns rows (revision=0) for all top-15 + parent ETF (spec §7.1, A05).
            if target_day and (scored_rows or rspec["is_primary"]):
                if rspec["etf_frozen_quote"] is not None:
                    eg = etf_info["g_etf"] if etf_info else None
                    efp = etf_info["last"] if etf_info else None
                    conn.execute(
                        """INSERT INTO stk_pen_reference_returns (
                               ns, run_id, trade_date, symbol, asset_type, target_day, label_version,
                               revision, frozen_price, frozen_g, bucket, eligible, filter_reasons,
                               status, available_at
                           ) VALUES (%s,%s,%s::date,%s,'ETF',%s::date,%s,0,%s,%s,%s,true,'[]'::jsonb,'PENDING',%s)
                           ON CONFLICT (ns, run_id, symbol, target_day, label_version, revision) DO NOTHING""",
                        (ns, run_id, bundle["trade_date"], etf, target_day, LABEL_VERSION, efp, eg, gain_bucket(eg), ranked_at),
                    )
                for c in scored_rows:
                    fp = None
                    if c["frozen_quote"] and c["frozen_quote"].get("price_cny") not in (None, ""):
                        fp = c["frozen_quote"]["price_cny"]
                    conn.execute(
                        """INSERT INTO stk_pen_reference_returns (
                               ns, run_id, trade_date, symbol, asset_type, target_day, label_version,
                               revision, frozen_price, frozen_g, bucket, eligible, filter_reasons,
                               status, available_at
                           ) VALUES (%s,%s,%s::date,%s,'STOCK',%s::date,%s,0,%s,%s,%s,%s,%s::jsonb,'PENDING',%s)
                           ON CONFLICT (ns, run_id, symbol, target_day, label_version, revision) DO NOTHING""",
                        (
                            ns, run_id, bundle["trade_date"], c["stock_code"], target_day, LABEL_VERSION,
                            fp, c["g"], c["bucket"], c["eligible"], encode(c["filter_reasons"]), ranked_at,
                        ),
                    )

        # Register deduplicated MAIN demand only in FORWARD mode with sampling enabled.
        demand_id = None
        if mode == "FORWARD" and enable_sampling and demand_symbols and deadline_at is not None:
            demand_status = "LATE" if (is_late_fs or ranked_at >= deadline_at) else "PENDING"
            demand_id = conn.execute(
                """INSERT INTO stk_pen_demands (
                       ns, report_fk, purpose, window_id, trade_date, symbols, fields,
                       not_before, deadline_at, requested_at, status
                   ) VALUES (%s,%s,'MAIN','MAIN',%s::date,%s::jsonb,%s::jsonb,%s,%s,%s,%s)
                   ON CONFLICT (ns, report_fk, purpose, window_id) DO UPDATE
                     SET status = stk_pen_demands.status
                   RETURNING id""",
                (
                    ns, report_fk, bundle["trade_date"], encode(sorted(demand_symbols)),
                    encode(["QUOTE", "DEPTH", "INSTRUMENT"]), ranked_at, deadline_at, ranked_at, demand_status,
                ),
            ).fetchone()[0]

        report_status = "LOCKED"
        conn.execute(
            """UPDATE stk_pen_reports
               SET ranked_at = %s, status = %s, error_code = %s,
                   details = details || %s::jsonb
               WHERE ns = %s AND id = %s""",
            (
                ranked_at, report_status, "LATE" if is_late_fs else None,
                encode({"is_late_first_seen": is_late_fs, "run_count": len(run_ids), "demand_id": demand_id}),
                ns, report_fk,
            ),
        )
        _emit_outbox(
            conn, ns, f"report:{report_fk}:LOCKED", report_fk, ranked_at,
            {"report_id": report_id, "status": report_status, "mode": mode, "run_count": len(run_ids)},
        )
        return {
            "status": report_status,
            "report_fk": report_fk,
            "report_id": report_id,
            "run_ids": run_ids,
            "demand_id": demand_id,
            "demand_symbols": sorted(demand_symbols),
            "ranked_at": ranked_at.isoformat(),
            "deadline_at": deadline_at.isoformat() if deadline_at else None,
        }


def _fetch_obs_for_window(conn, ns, trade_date, symbol, not_before, deadline_at):
    rows = conn.execute(
        """SELECT id, batch_id, dataset, symbol, source_at, received_at, available_at,
                  provider, unit, lot_multiplier, quality, payload_hash, payload
           FROM stk_pen_observations
           WHERE ns = %s AND trade_date = %s::date AND symbol = %s
             AND dataset IN ('QUOTE', 'DEPTH')
             AND available_at <= %s
           ORDER BY available_at ASC, batch_id ASC""",
        (ns, trade_date, symbol, deadline_at),
    ).fetchall()
    quotes, books = [], []
    for row in rows:
        item = {
            "id": row[0], "batch_id": row[1], "dataset": row[2], "symbol": row[3],
            "source_at": row[4].astimezone(CHINA), "received_at": row[5].astimezone(CHINA),
            "available_at": row[6].astimezone(CHINA), "provider": row[7], "unit": row[8],
            "lot_multiplier": row[9], "quality": row[10], "payload_hash": row[11],
            "payload": _json(row[12]) or {},
        }
        if item["dataset"] == "QUOTE":
            quotes.append(item)
        else:
            books.append(item)
    return quotes, books


def settle_demand(ledger, demand_id, *, decision_at=None, force_finalize=False):
    """Execute T3: evaluate entries for one demand, bind picks, and spawn independent R2 demands.

    Only seals when valid post-window evidence exists or deadline has passed (or force_finalize=True).
    """
    ns = ledger.ns
    with ledger._connect() as conn, conn.transaction():
        row = conn.execute(
            """SELECT d.id, d.report_fk, d.purpose, d.window_id, d.trade_date, d.symbols,
                      d.not_before, d.deadline_at, d.status,
                      r.cutoff, r.first_seen_at, r.ranked_at, r.error_code
               FROM stk_pen_demands d
               JOIN stk_pen_reports r ON r.ns = d.ns AND r.id = d.report_fk
               WHERE d.ns = %s AND d.id = %s
               FOR UPDATE OF d""",
            (ns, demand_id),
        ).fetchone()
        if row is None:
            return {"status": "NOT_FOUND"}
        (d_id, report_fk, purpose, window_id, trade_date, raw_syms, not_before,
         deadline_at, d_status, cutoff, first_seen_at, ranked_at, rep_err) = row
        if d_status in ("SETTLED", "DONE"):
            return {"status": "ALREADY_SETTLED", "demand_id": d_id}

        now_db = decision_at.astimezone(CHINA) if decision_at else conn.execute("SELECT clock_timestamp()").fetchone()[0].astimezone(CHINA)
        trade_date_str = trade_date.isoformat() if isinstance(trade_date, date) else str(trade_date)
        not_before_dt = not_before.astimezone(CHINA)
        deadline_dt = deadline_at.astimezone(CHINA)
        if now_db < not_before_dt:
            return {"status": "WAITING", "demand_id": d_id}
        symbols = _json(raw_syms) or []
        expired = now_db >= deadline_dt or force_finalize or d_status == "LATE"

        # Determine which (run_id, symbol, asset_type, board_type, frozen_last) belong to this demand.
        targets = []
        if purpose == "MAIN":
            pick_rows = conn.execute(
                """SELECT p.id, p.run_id, p.track, p.symbol, r.etf, r.etf_frozen_quote
                   FROM stk_pen_picks p
                   JOIN stk_pen_runs r ON r.ns = p.ns AND r.id = p.run_id
                   WHERE p.ns = %s AND r.report_fk = %s AND p.symbol IS NOT NULL
                   ORDER BY p.run_id, p.track""",
                (ns, report_fk),
            ).fetchall()
            cand_meta = {}
            run_ids = sorted({r[1] for r in pick_rows})
            if run_ids:
                for rid, code, btype, fq in conn.execute(
                    "SELECT run_id, stock_code, board_type, frozen_quote FROM stk_pen_candidates WHERE ns=%s AND run_id=ANY(%s)",
                    (ns, run_ids),
                ).fetchall():
                    cand_meta[(rid, code)] = (btype, _json(fq) or {})
            seen_rs = set()
            for pick_id, run_id, track, sym, etf, efq in pick_rows:
                if (run_id, sym) in seen_rs:
                    continue
                seen_rs.add((run_id, sym))
                is_etf = (sym == etf)
                if is_etf:
                    fq = _json(efq) or {}
                    targets.append((run_id, sym, "ETF", None, fq.get("price_cny")))
                else:
                    btype, fq = cand_meta.get((run_id, sym), (classify_board(sym), {}))
                    targets.append((run_id, sym, "STOCK", btype, fq.get("price_cny")))
        elif purpose == "R2":
            fb_rows = conn.execute(
                """SELECT f.id, f.run_id, f.track, f.r2_symbol, f.etf_symbol, r.etf_frozen_quote
                   FROM stk_pen_fallbacks f
                   JOIN stk_pen_runs r ON r.ns = f.ns AND r.id = f.run_id
                   WHERE f.ns = %s AND f.window_id = %s""",
                (ns, window_id),
            ).fetchall()
            for fb_id, run_id, track, r2_sym, etf_sym, efq in fb_rows:
                if r2_sym:
                    crow = conn.execute(
                        "SELECT board_type, frozen_quote FROM stk_pen_candidates WHERE ns=%s AND run_id=%s AND stock_code=%s",
                        (ns, run_id, r2_sym),
                    ).fetchone()
                    btype = crow[0] if crow else classify_board(r2_sym)
                    fq = _json(crow[1]) if (crow and crow[1]) else {}
                    targets.append((run_id, r2_sym, "STOCK", btype, fq.get("price_cny")))
                efq_obj = _json(efq) or {}
                targets.append((run_id, etf_sym, "ETF", None, efq_obj.get("price_cny")))

        # Check evidence availability before finalizing.
        eval_results = {}
        still_waiting = False
        status_report = load_status_as_of(conn, ns, trade_date_str, symbols, min(now_db, deadline_dt))
        rule_map = load_instrument_rules(conn, ns, trade_date_str, symbols, min(now_db, deadline_dt))

        for sym in symbols:
            quotes, books = _fetch_obs_for_window(conn, ns, trade_date_str, sym, not_before_dt, min(now_db, deadline_dt))
            q_obs, b_obs, p_err = select_first_valid_pair(quotes, books, not_before_dt, deadline_dt)
            if p_err is not None and not expired:
                still_waiting = True
            eval_results[sym] = (q_obs, b_obs, p_err)

        if still_waiting and not expired:
            return {"status": "WAITING", "demand_id": d_id}

        entries_written = {}
        r2_candidates = []
        for run_id, sym, asset_type, board_type, frozen_last in targets:
            q_obs, b_obs, p_err = eval_results.get(sym, (None, None, "DATA_MISSING"))
            entry_data = evaluate_entry(
                asset_type=asset_type,
                board_type=board_type,
                symbol=sym,
                frozen_last=frozen_last,
                cutoff_at=cutoff.astimezone(CHINA) if cutoff else None,
                ranked_at=ranked_at.astimezone(CHINA) if ranked_at else not_before_dt,
                decision_at=now_db,
                status_info=status_report["per_symbol"].get(sym, {"status_known": False, "refs": {}}),
                rule_info=rule_map.get(sym),
                quote_obs=q_obs,
                depth_obs=b_obs,
                pair_error=p_err,
                first_seen_at=first_seen_at.astimezone(CHINA) if first_seen_at else None,
                late_flag=(d_status == "LATE" or rep_err == "LATE"),
            )
            entry_id = conn.execute(
                """INSERT INTO stk_pen_entries (
                       ns, run_id, window_id, symbol, purpose, asset_type, demand_id,
                       sample_qty, rule_ref, status_ref, quote_ref, depth_ref,
                       quote_source_at, book_source_at, source_at, received_at, decision_at,
                       ask1, ask_qty, bid1, live_last, frozen_last, status, reason, aux_codes,
                       entry_price, roundtrip_bps, signal_delay_ms, ranking_ms, sampling_ms,
                       delay_bps, spread_cost_bps, slippage_bps
                   ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb,%s::jsonb,%s,%s,%s,%s,%s,%s,%s,
                             %s,%s,%s,%s,%s,%s,%s,%s::jsonb,%s,%s,%s,%s,%s,%s,%s,%s)
                   ON CONFLICT (ns, run_id, window_id, symbol) DO UPDATE
                     SET status = stk_pen_entries.status
                   RETURNING id""",
                (
                    ns, run_id, window_id, sym, purpose, asset_type, d_id,
                    entry_data["sample_qty"],
                    encode(entry_data["rule_ref"]) if entry_data["rule_ref"] is not None else None,
                    encode(entry_data["status_ref"]) if entry_data["status_ref"] is not None else None,
                    entry_data["quote_ref"], entry_data["depth_ref"],
                    entry_data["quote_source_at"], entry_data["book_source_at"],
                    entry_data["source_at"], entry_data["received_at"], entry_data["decision_at"],
                    entry_data["ask1"], entry_data["ask_qty"], entry_data["bid1"],
                    entry_data["live_last"], entry_data["frozen_last"],
                    entry_data["status"], entry_data["reason"], encode(entry_data["aux_codes"]),
                    entry_data["entry_price"], entry_data["roundtrip_bps"],
                    entry_data["signal_delay_ms"], entry_data["ranking_ms"], entry_data["sampling_ms"],
                    entry_data["delay_bps"], entry_data["spread_cost_bps"], entry_data["slippage_bps"],
                ),
            ).fetchone()[0]
            entries_written[(run_id, sym)] = (entry_id, entry_data)

        if purpose == "MAIN":
            pick_rows = conn.execute(
                """SELECT p.id, p.run_id, p.track, p.symbol, p.r2_symbol, r.etf
                   FROM stk_pen_picks p
                   JOIN stk_pen_runs r ON r.ns = p.ns AND r.id = p.run_id
                   WHERE p.ns = %s AND r.report_fk = %s AND p.symbol IS NOT NULL""",
                (ns, report_fk),
            ).fetchall()
            for pick_id, run_id, track, sym, r2_sym, etf in pick_rows:
                pair = entries_written.get((run_id, sym))
                if not pair:
                    continue
                e_id, e_data = pair
                conn.execute(
                    "UPDATE stk_pen_picks SET entry_id = %s WHERE ns = %s AND id = %s AND entry_id IS NULL",
                    (e_id, ns, pick_id),
                )
                if should_trigger_r2(track, e_data["asset_type"], e_data["reason"]):
                    r2_candidates.append({
                        "run_id": run_id,
                        "track": track,
                        "parent_pick_id": pick_id,
                        "trigger_entry_id": e_id,
                        "trigger_reason": e_data["reason"],
                        "r2_symbol": r2_sym,
                        "etf_symbol": etf,
                    })
        elif purpose == "R2":
            fb_rows = conn.execute(
                "SELECT id, run_id, r2_symbol, etf_symbol FROM stk_pen_fallbacks WHERE ns=%s AND window_id=%s",
                (ns, window_id),
            ).fetchall()
            for fb_id, run_id, r2_sym, etf_sym in fb_rows:
                r2_pair = entries_written.get((run_id, r2_sym)) if r2_sym else None
                etf_pair = entries_written.get((run_id, etf_sym))
                fb_status = "SETTLED" if (r2_pair and r2_pair[1]["reason"] != "LATE") else "LATE"
                conn.execute(
                    """UPDATE stk_pen_fallbacks
                       SET r2_entry_id = %s, paired_etf_entry_id = %s, status = %s
                       WHERE ns = %s AND id = %s""",
                    (
                        r2_pair[0] if r2_pair else None,
                        etf_pair[0] if etf_pair else None,
                        fb_status, ns, fb_id,
                    ),
                )

        per_sym_out = {
            sym: {"entry_id": e_id, "status": ed["status"], "reason": ed["reason"]}
            for (_, sym), (e_id, ed) in entries_written.items()
        }
        conn.execute(
            "UPDATE stk_pen_demands SET status='SETTLED', per_symbol_result=%s::jsonb WHERE ns=%s AND id=%s",
            (encode(per_sym_out), ns, d_id),
        )
        _emit_outbox(
            conn, ns, f"demand:{d_id}:SETTLED", report_fk, now_db,
            {"demand_id": d_id, "purpose": purpose, "window_id": window_id, "entries": len(entries_written)},
        )

    # Separate short transaction to activate independent R2 windows after MAIN commits (spec §4.4, §5.2 T3).
    r2_created = []
    if purpose == "MAIN" and r2_candidates:
        r2_created = activate_r2_fallbacks(ledger, report_fk, r2_candidates, trade_date_str, deadline_dt, activated_override=decision_at)
    return {
        "status": "SETTLED",
        "demand_id": d_id,
        "entries": len(entries_written),
        "r2_activated": r2_created,
    }


def activate_r2_fallbacks(ledger, report_fk, candidates, trade_date_str, deadline_dt, *, activated_override=None):
    """Short transaction recording activated_at and spawning independent R2 demands inside original 30s deadline."""
    ns = ledger.ns
    created = []
    with ledger._connect() as conn, conn.transaction():
        activated_at = (
            activated_override.astimezone(CHINA)
            if activated_override
            else conn.execute("SELECT clock_timestamp()").fetchone()[0].astimezone(CHINA)
        )
        for item in candidates:
            win_id = r2_window_id(item["run_id"], item["track"], 1)
            if not item["r2_symbol"]:
                status = "NO_R2"
            elif activated_at >= deadline_dt:
                status = "LATE"
            else:
                status = "PENDING"
            inserted = conn.execute(
                """INSERT INTO stk_pen_fallbacks (
                       ns, run_id, track, parent_pick_id, trigger_entry_id, trigger_reason,
                       activated_at, r2_symbol, etf_symbol, window_id, status
                   ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                   ON CONFLICT (ns, run_id, track) DO NOTHING
                   RETURNING id""",
                (
                    ns, item["run_id"], item["track"], item["parent_pick_id"],
                    item["trigger_entry_id"], item["trigger_reason"], activated_at,
                    item["r2_symbol"], item["etf_symbol"], win_id, status,
                ),
            ).fetchone()
            if not inserted:
                continue
            if status == "PENDING":
                syms = sorted({item["r2_symbol"], item["etf_symbol"]})
                demand_id = conn.execute(
                    """INSERT INTO stk_pen_demands (
                           ns, report_fk, purpose, window_id, trade_date, symbols, fields,
                           not_before, deadline_at, requested_at, status
                       ) VALUES (%s,%s,'R2',%s,%s::date,%s::jsonb,%s::jsonb,%s,%s,%s,'PENDING')
                       ON CONFLICT (ns, report_fk, purpose, window_id) DO NOTHING
                       RETURNING id""",
                    (
                        ns, report_fk, win_id, trade_date_str, encode(syms),
                        encode(["QUOTE", "DEPTH"]), activated_at, deadline_dt, activated_at,
                    ),
                ).fetchone()
                created.append({"fallback_id": inserted[0], "window_id": win_id, "demand_id": demand_id[0] if demand_id else None, "status": status})
            else:
                created.append({"fallback_id": inserted[0], "window_id": win_id, "demand_id": None, "status": status})
        if created:
            _emit_outbox(
                conn, ns, f"report:{report_fk}:R2:{len(created)}", report_fk, activated_at,
                {"report_fk": report_fk, "r2_created": created},
            )
    return created
