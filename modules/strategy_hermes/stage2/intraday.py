"""Refresh the shared research snapshot with bounded, batched intraday requests."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

import psycopg


from ..ledger import fingerprint
from ..simulator import CHINA, moment
from .build_sources import board_snapshot
from .market_snapshots import publish_snapshot, uses_live_etf_feed
from .bulk_collect import RequestLog, board_page, quote_pool
from .inputs import SharedMarket, committed_market, document
from .market_bootstrap import ProbeError

BOARD_PAGE_LIMIT = 5


def collect_boards(store, budget, captures, day):
    pages = []
    offset = 0
    for _ in range(BOARD_PAGE_LIMIT):
        try:
            page = budget.call("kaipanla:041", [day, offset],
                               lambda: board_page(store, captures, offset, day), limit=BOARD_PAGE_LIMIT)
        except (ProbeError, OSError, ValueError, KeyError, TypeError):
            break
        pages.append(page)
        offset += page["rows"]
        if offset >= page["total"] or page["rows"] < page["page_size"]:
            break
    return pages


def assemble(store, day, previous, tick, pages):
    prior = previous.body if previous and previous.body["trade_date"] == day else {}
    quotes = dict(prior.get("quotes", {}))
    boards = {row["sector_id"]: row for row in prior.get("sectors", [])}
    board_ids = set()
    quote_count = 0
    with store._connect() as conn:
        if tick:
            raw, = conn.execute("SELECT body FROM supplier_market_batches WHERE batch_id=%s",
                                (tick["batch"],)).fetchone()
            for row in document(raw)["quotes"]:
                at = moment(row["observed_at"])
                code = row["code"]
                if at.date().isoformat() != day:
                    continue
                existing = quotes.get(code)
                if not existing or moment(existing["observed_at"]) < at:
                    quotes[code] = {key: value for key, value in row.items() if key != "code"} | {
                        "source": "tickflow", "trade_date": day,
                    }
                quote_count += 1
        for page in pages:
            if page["source_clock"] is None or moment(page["source_clock"]).date().isoformat() != day:
                continue
            rows, _, _, _ = board_snapshot(conn, [page])
            for sid, row in rows.items():
                existing = boards.get(sid)
                if not existing or moment(existing["observed_at"]) < moment(row["observed_at"]):
                    boards[sid] = row
            board_ids.update(rows)
    if not quotes and not boards:
        return None
    times = [row["observed_at"] for row in (*quotes.values(), *boards.values())]
    snapshot_id = "intraday-" + fingerprint([day, sorted(quotes.items()), sorted(boards.items())])[:24]
    return dict(schema_version="hotspot_market_snapshot_v1", snapshot_id=snapshot_id,
                trade_date=day, observed_at=max(times, key=moment), mode="PARTIAL_REALTIME",
                source="tickflow+kaipanla", quotes=quotes, sectors=list(boards.values()),
                quality=dict(etf_quote_count=len(quotes), board_count=len(boards), fresh_etf_count=quote_count,
                             fresh_board_count=len(board_ids), board_reported_total=pages[0]["total"] if pages else None,
                             stock_quotes="NOT_COLLECTED", iopv="NOT_COLLECTED"),
                provenance=dict(previous_snapshot=prior.get("snapshot_id"), tickflow=tick["batch"] if tick else None,
                                kaipanla=[page["batch"] for page in pages]))


def _preheat_priority_codes(ledger, mapping, now):
    """Prioritize held, pending, scanned watch and light-observed ETFs within the 100-code book cap."""
    if not hasattr(ledger, "_connect") or getattr(ledger, "origin", None) != "LIVE":
        return set()
    priority = set()
    day = now.date().isoformat()
    try:
        import json
        from .opportunity_scan import latest_scan

        sectors = set()
        with ledger._connect() as conn:
            if (conn.execute("SELECT to_regclass('v22_accounts')").fetchone() or [None])[0]:
                acct = conn.execute("SELECT body FROM v22_accounts WHERE ns=%s", (ledger.ns,)).fetchone()
                if acct and acct[0]:
                    st = json.loads(acct[0]) if isinstance(acct[0], (str, bytes)) else acct[0]
                    priority.update((st.get("positions") or {}).keys())
                    for order in (st.get("orders") or ()):
                        if order.get("state") == "PENDING" and order.get("etf"):
                            priority.add(order["etf"])
            if (conn.execute("SELECT to_regclass('opportunity_scans')").fetchone() or [None])[0]:
                scan = latest_scan(conn, ledger.ns, day, as_of=now)
                if scan and moment(scan["source_at"]) <= now:
                    for item in (scan.get("items") or ()):
                        if item.get("category") in ("MUST_KEEP", "FORMAL_DISCOVERY", "SLOPE_WATCH"):
                            sectors.add(item["sector_id"])
            if (conn.execute("SELECT to_regclass('native_light_round_jobs')").fetchone() or [None])[0]:
                rows = conn.execute(
                    """SELECT observations FROM native_light_round_jobs
                       WHERE ns=%s AND trade_date=%s AND state='RECORDED' AND updated_at<=%s
                       ORDER BY updated_at DESC LIMIT 4""",
                    (ledger.ns, day, now),
                ).fetchall()
                for (raw_obs,) in rows:
                    obs = json.loads(raw_obs) if isinstance(raw_obs, (str, bytes)) else (raw_obs or [])
                    for row in obs:
                        if isinstance(row, dict) and row.get("watch_etf"):
                            priority.add(row["watch_etf"])
        if sectors and isinstance(mapping, dict):
            idx_to_codes = {}
            for code, prod in (mapping.get("products") or {}).items():
                if isinstance(prod, dict) and prod.get("index_code"):
                    idx_to_codes.setdefault(prod["index_code"], set()).add(code)
            for row in ((mapping.get("etf_taxonomy") or {}).get("rows") or ()):
                if row.get("sector_id") in sectors and row.get("index_code") in idx_to_codes:
                    priority.update(idx_to_codes[row["index_code"]])
            for sid, rels in (mapping.get("explicit_relations") or {}).items():
                if sid in sectors and isinstance(rels, (list, tuple)):
                    for item in rels:
                        code = item.get("etf") if isinstance(item, dict) else item
                        if isinstance(code, str):
                            priority.add(code)
    except Exception:
        return set()
    return priority


def collect_books(ledger, budget, config, mapping, market, now):
    """Optional depth evidence; a missing book never removes a usable quote."""
    from .market_bootstrap import depth_batch
    from .penetration import instrument_units
    from .momentum import MAX_SKEW_SECONDS

    eligible = set(instrument_units(mapping, now)) & market.get("quotes", {}).keys()
    priority = _preheat_priority_codes(ledger, mapping, now)
    codes = sorted(eligible, key=lambda c: (c not in priority, c))[:100]
    if not codes:
        return dict(status="EMPTY_SCOPE", requested=0, valid=0)
    # Clear any previous round's independently timed books for this requested scope.
    for code in codes:
        if code in market.get("quotes", {}):
            market["quotes"][code] = {key: value for key, value in market["quotes"][code].items()
                                     if key not in ("bid1_cny", "ask1_cny", "book_observed_at", "book_source")}
    result = budget.call("tickflow:depth", {"codes": codes, "trade_date": now.date().isoformat()},
                         lambda: depth_batch(ledger, config, codes), limit=1)
    valid, issues = 0, dict(result.get("issues", {}))
    for book in result.get("books", []):
        code = book["code"]
        quote = market.get("quotes", {}).get(code)
        if quote is None:
            continue
        try:
            clock, quote_clock = moment(book["book_observed_at"]), moment(quote["observed_at"])
            if (clock.date() != now.date() or clock > now
                    or (now-clock).total_seconds() > MAX_SKEW_SECONDS
                    or abs((clock-quote_clock).total_seconds()) > MAX_SKEW_SECONDS):
                issues[code] = "BOOK_TIME_UNALIGNED"
                continue
        except (ValueError, KeyError, TypeError):
            issues[code] = "BOOK_TIME_UNVERIFIED"
            continue
        quote.update({key: value for key, value in book.items() if key != "code"})
        quote["book_source"] = "tickflow"
        valid += 1
    market.setdefault("provenance", {})["tickflow_depth"] = result["batch"]
    market["snapshot_id"] = "intraday-" + fingerprint([market["snapshot_id"], result["batch"],
                                                       market.get("quotes", {})])[:24]
    return dict(status="AVAILABLE" if valid else "UNAVAILABLE", requested=len(codes), valid=valid,
                batch=result["batch"], issues=issues, omitted=max(0, len(eligible)-len(codes)))


def collect_research_books(codes, fetch_fn, *, chunk_size=100):
    """Collect preheat/research depth books in <=100 chunks without enlarging order requests."""
    from .v22_monitor import batch_research_codes
    merged, issues = {}, {}
    chunks = batch_research_codes(codes, chunk_size=chunk_size)
    for chunk in chunks:
        res = fetch_fn(chunk) or {}
        if isinstance(res, dict):
            books = res.get("books") if "books" in res else res
            if isinstance(books, list):
                for b in books:
                    if isinstance(b, dict) and b.get("code"):
                        merged[b["code"]] = b
            elif isinstance(books, dict):
                merged.update(books)
            if isinstance(res.get("issues"), dict):
                issues.update(res["issues"])
    return {"batches": len(chunks), "requested": sum(len(c) for c in chunks), "books": merged, "issues": issues}


def refresh(ledger, cache, key, due, previous, config, captures, *, stock_mapping=None, findesk=None):
    # Separate from request-budget locks. One collector assembles the whole slot.
    with ledger._connect() as conn:
        acquired, = conn.execute(
            "SELECT pg_try_advisory_lock(hashtextextended(%s,0))",
            (ledger.ns + ":intraday-collector",),
        ).fetchone()
        if not acquired:
            return None
        return _refresh(ledger, cache, key, due, previous, config, captures,
                        stock_mapping=stock_mapping, findesk=findesk)


def _refresh(ledger, cache, key, due, previous, config, captures, *, stock_mapping=None, findesk=None):
    from .inputs import shared_market

    live = uses_live_etf_feed(ledger)
    committed = committed_market(ledger) if live else shared_market(ledger, cache, key=key)
    previous = committed or previous
    day, slot, _ = due
    # Preserve development trial audit keys and bound custom production namespaces.
    scope = ("prod:" + fingerprint(ledger.ns)[:24]
             if ledger.settings.env == "production" else ledger.ns)
    budget = RequestLog(ledger, f"{scope}:feed:{day}:{slot.replace(':', '')}")
    def _fetch_quotes():
        try:
            if live:
                return quote_pool(ledger, config)
            return budget.call("tickflow:quotes", ["CN_ETF"], lambda: quote_pool(ledger, config), limit=1)
        except (ProbeError, OSError, ValueError, KeyError, TypeError):
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        tick_future = pool.submit(_fetch_quotes)
        boards_future = pool.submit(collect_boards, ledger, budget, captures, day)
        tick = tick_future.result()
        pages = boards_future.result()
    market = assemble(ledger, day, previous, tick, pages)
    stocks = {"status": "DISABLED", "new_requests": 0}
    iopv = {"status": "DISABLED"}
    if stock_mapping is not None and not market:
        stocks = {"status": "NO_SHARED_SNAPSHOT", "new_requests": 0}
    if findesk is not None and not market:
        iopv = {"status": "NO_SHARED_SNAPSHOT"}
    if market and (stock_mapping is not None or findesk is not None):
        from .stock_research import attach as attach_stocks, collect as collect_stocks, read_batch as read_stock_batch
        from .findesk_iopv import collect as collect_iopv, mark_quality

        def _fetch_stocks():
            try:
                return collect_stocks(ledger, config, stock_mapping, SharedMarket.read(market),
                                      datetime.now(CHINA), budget.run_key, enabled=True)
            except (ProbeError, psycopg.Error, OSError, ValueError, KeyError, TypeError) as exc:
                return {"status": "UNAVAILABLE", "error_type": type(exc).__name__}

        def _fetch_iopv():
            findesk_config, mapping = findesk
            try:
                return collect_iopv(ledger, budget, findesk_config, mapping, market, datetime.now(CHINA))
            except (ProbeError, psycopg.Error, OSError, ValueError, KeyError, TypeError) as exc:
                return {"status": "UNAVAILABLE", "error_type": type(exc).__name__}

        if stock_mapping is not None and findesk is not None:
            with ThreadPoolExecutor(max_workers=2) as pool:
                stocks_future = pool.submit(_fetch_stocks)
                iopv_future = pool.submit(_fetch_iopv)
                stocks = stocks_future.result()
                iopv = iopv_future.result()
        elif stock_mapping is not None:
            stocks = _fetch_stocks()
        elif findesk is not None:
            iopv = _fetch_iopv()

        if stock_mapping is not None:
            if stocks.get("batch"):
                try:
                    data = read_stock_batch(ledger, stocks["batch"])
                    attach_stocks(market, data, stocks["batch"], slot)
                except (ProbeError, psycopg.Error, OSError, ValueError, KeyError, TypeError) as exc:
                    stocks = {"status": "UNAVAILABLE", "error_type": type(exc).__name__}
                    market["quality"]["stock_quotes"] = "UNAVAILABLE"
            elif stocks.get("status") == "UNAVAILABLE":
                market["quality"]["stock_quotes"] = "UNAVAILABLE"
        if findesk is not None:
            mark_quality(market, iopv)
    books = {"status": "DISABLED", "requested": 0, "valid": 0}
    depth_mapping = stock_mapping if stock_mapping is not None else findesk[1] if findesk else None
    if market and depth_mapping is not None:
        try:
            books = collect_books(ledger, budget, config, depth_mapping, market, datetime.now(CHINA))
        except (ProbeError, psycopg.Error, OSError, ValueError, KeyError, TypeError) as exc:
            books = {"status": "UNAVAILABLE", "error_type": type(exc).__name__, "valid": 0}
        market["quality"].update(book=books["status"], book_count=books["valid"])
    queued = publish_snapshot(ledger, market, key=key)[1] if market else False
    return dict(physical_requests=budget.new_calls, publication_queued=queued, tickflow_available=tick is not None,
                kaipanla_pages=len(pages), stock_collection=stocks, findesk_iopv=iopv, order_book=books,
                snapshot_id=market["snapshot_id"] if market else None,
                completed_at=datetime.now(CHINA).isoformat(timespec="seconds"))
