"""Scheduled OCTOP inputs and v1 report assembly on the worker side."""
from datetime import datetime
from hashlib import sha256
from time import monotonic
from decimal import Decimal
import json
import logging
import os

from ..adapter import BOARD, unique_object
from ..ledger import encode
from ..simulator import CHINA, moment
from .octop_client import OctopRejected
from .octop_decision import render
from .penetration import number
from .postgres import has_report_summary_columns
from .stock_research import for_sector, breadth
from .discovery import select_directions
from .research_facts import NUMERIC_CONTRACT, ETF_SELECTION_CONTRACT, fact_catalog, market_facts
from .compact_research import buy_order
from . import priority_guard
from .research_contract import BUY_PRIORITY_CONTRACT
from .research_contract import CONTRACT

LOG = logging.getLogger(__name__)
MAX_RESEARCH_SECTORS = 10
ROUND_MX_ENV = "HERMES_ROUND_MX_QUERY"


def round_mx_query_enabled():
    """In-round catalyst search is off by default; the scheduled news windows own MX."""
    return os.environ.get(ROUND_MX_ENV, "off") == "on"


def _entry_capable(row):
    return any(isinstance(product, dict) and product.get("execution_eligibility") == "READY"
               for product in (row.get("etf_options") or {}).get("products", ()))


def research_sector_ids(sectors):
    """Held, pending and entry-capable sectors first, so a buy priority can carry its own rationale."""
    ranked = sorted((row for row in sectors if row["current"]),
                    key=lambda row: (not row["held"], not row.get("pending_orders"), not _entry_capable(row),
                                     not row["prior_active"],
                                     -abs(number(row["facts"].get("board_return_ratio")) or 0), row["sector_id"]))
    return [row["sector_id"] for row in ranked[:MAX_RESEARCH_SECTORS]]


COMPACT_REJECTED_PAIR_KEYS = (
    "sector_id", "etf", "index", "entry_allowed", "explicit_relation",
    "matched_count", "known_exposure", "exposure_upper_bound",
    "upper_bound_status", "representativeness_status", "exposure_tier", "reasons",
)


def _compact_pair_facts(representation, options, mapping, policy):
    taxonomy = mapping.get("etf_taxonomy") or {}
    attributed = (
        {(row["sector_id"], row["index_code"]) for row in taxonomy.get("rows", ())
         if row.get("evidence_refs")}
        if policy.get("taxonomy_version") and taxonomy.get("version") == policy["taxonomy_version"]
        else set()
    )
    compact = {}
    for sid, pairs in representation.items():
        opts = options.get(sid) or {}
        visible = {
            row["etf"]
            for key in ("products", "observation_products")
            for row in opts.get(key, ())
        }
        slim = {}
        for code, fact in pairs.items():
            if fact.get("entry_allowed") or code in visible or (sid, fact.get("index")) in attributed:
                slim[code] = fact
            else:
                slim[code] = {k: fact[k] for k in COMPACT_REJECTED_PAIR_KEYS if k in fact}
        compact[sid] = slim
    return compact
MAX_PRIOR_REPORTS = 8
PROVIDER_ERRORS = frozenset({
    "APIConnectionError", "APITimeoutError", "APIStatusError", "AuthenticationError",
    "BadRequestError", "ConnectError", "ConnectTimeout", "ConnectionError",
    "HTTPStatusError", "InternalServerError", "PermissionDeniedError", "PoolTimeout",
    "RateLimitError", "ReadError", "ReadTimeout", "RemoteProtocolError", "TimeoutError",
    "UnprocessableEntityError", "ValueError", "WriteError", "WriteTimeout",
    "INCOMPLETE_MODEL_OUTPUT", "INVALID_MODEL_JSON", "OCTOP_SKILL_DISABLED", "UNSUPPORTED_MODEL_PROTOCOL",
})


def _log_attempt_failure(request, *, reply=None, transport_error=None):
    if reply is None:
        code = "BRIDGE_TIMEOUT" if isinstance(transport_error, TimeoutError) else "BRIDGE_CONNECTION"
        requests, status, retryable = None, None, True
    else:
        reported = reply.get("error_type")
        code = reported if isinstance(reported, str) and reported in PROVIDER_ERRORS else "UNCLASSIFIED_REPLY"
        requests = reply.get("requests")
        if type(requests) is not int or requests not in (0, 1):
            requests = None
        statuses = reply.get("http_status")
        status = statuses[0] if isinstance(statuses, list) and len(statuses) == 1 else None
        if type(status) is not int or not 100 <= status <= 599:
            status = None
        retryable = reply.get("retryable") is True
    usage = (reply or {}).get("usage")
    usage = usage if isinstance(usage, dict) else {}
    LOG.warning("OCTOP analysis attempt failed %s", encode(dict(
        trade_date=request["trade_date"], slot=request["round_slot"], error=code,
        http_requests=requests, http_status=status, retryable=retryable,
        usage={key: value for key, value in usage.items()
               if key in ("input_tokens", "output_tokens", "total_tokens", "reasoning_tokens")
               and type(value) is int and 0 <= value <= 100000000},
        finish_reason=(reply or {}).get("finish_reason")
            if (reply or {}).get("finish_reason") in ("stop", "length", "content_filter", "tool_calls") else None,
    )))


def board_observation(row, cutoff):
    try:
        at = moment(row["observed_at"])
        sid, batch = row["sector_id"], row["source_batch"]
        change = number(row["return_ratio"])
        if (not BOARD.fullmatch(sid) or not isinstance(batch, str) or not 1 <= len(batch) <= 256 or change is None
                or at.date() != cutoff.date() or at > cutoff):
            return None
    except (KeyError, TypeError, ValueError):
        return None
    return dict(ref=f"{sid}@{at.isoformat()}#{batch}", observed_at=at.isoformat(),
                board_return_ratio=str(change), relative_strength=row.get("strength"))


def mx_items(reply, cutoff):
    if (reply.get("status") != "READY" or reply.get("requests") != 1
            or reply.get("http_status") != 200 or reply.get("source") != "octop:mx-search"):
        return []
    items = []
    for row in reply["items"]:
        try:
            original = row["published_at"]
            published = datetime.fromisoformat(original)
            if published.tzinfo is None:
                published = published.replace(tzinfo=CHINA)
            published = published.astimezone(CHINA)
            title = row["title"]
            if published > cutoff or not isinstance(title, str) or not title.strip():
                continue
        except (ValueError, TypeError, KeyError):
            continue
        digest = sha256(encode([title, original, row.get("url")]).encode()).hexdigest()
        items.append(dict(ref="mx:"+digest, observed_at=published.isoformat(), original_published_at=original,
                          title=title, source=row.get("source"), url=row.get("url")))
    return items


class Laps:
    """Wall-clock seconds per named step of one preparation, reported on the worker's round line."""

    def __init__(self):
        self.steps, self._at = {}, monotonic()

    def mark(self, name):
        now = monotonic()
        self.steps[name] = round(self.steps.get(name, 0) + now - self._at, 1)
        self._at = now


class OctopAnalyst:
    laps = None  # set by the native preparation to time the steps of prepare()

    def __init__(self, ledger, mapping, market, client, cutoff):
        self.ledger, self.mapping, self.market = ledger, mapping, market
        self.client, self.cutoff = client, cutoff.astimezone(CHINA)

    def _prior(self, current):
        """Read bounded observation history independently of active trade signals."""
        if not current:
            return {}
        with self.ledger._connect() as conn:
            if has_report_summary_columns(conn, "market_evidence"):
                rows = conn.execute(
                    """SELECT at, market_evidence FROM report_summaries
                       WHERE ns=%s AND at<%s
                       ORDER BY at DESC, id DESC LIMIT %s""",
                    (self.ledger.ns, self.cutoff.isoformat(), MAX_PRIOR_REPORTS),
                ).fetchall()
                direct_evidence = True
            elif hasattr(conn, "pgconn"):
                rows = conn.execute(
                    """SELECT at, payload#>'{input_meta,octop,market_evidence}' FROM events
                       WHERE ns=%s AND kind='report' AND at<%s
                       ORDER BY at DESC, id DESC LIMIT %s""",
                    (self.ledger.ns, self.cutoff.isoformat(), MAX_PRIOR_REPORTS),
                ).fetchall()
                direct_evidence = True
            else:
                rows = conn.execute(
                    """SELECT at,payload FROM events WHERE ns=%s AND kind='report' AND at<%s
                       ORDER BY at DESC,id DESC LIMIT %s""",
                    (self.ledger.ns, self.cutoff.isoformat(), MAX_PRIOR_REPORTS),
                )
                direct_evidence = False
            prior = {}
            for published_at, payload in rows:
                parsed = json.loads(payload) if isinstance(payload, str) else payload
                if direct_evidence:
                    history = parsed if isinstance(parsed, dict) else {}
                else:
                    history = (parsed or {}).get("input_meta", {}).get("octop", {}).get("market_evidence", {})
                for sid, latest in current.items():
                    before = history.get(sid)
                    if not isinstance(before, dict):
                        continue
                    try:
                        observed = moment(before["observed_at"])
                        ref = before["ref"]
                        if (not isinstance(ref, str) or not ref or number(before.get("board_return_ratio")) is None
                                or observed >= self.cutoff or observed > moment(published_at)
                                or (latest and (ref == latest["ref"]
                                                or observed >= moment(latest["observed_at"])))):
                            continue
                    except (KeyError, TypeError, ValueError):
                        continue
                    if sid not in prior or observed > moment(prior[sid]["observed_at"]):
                        prior[sid] = before
            return prior

    def _news(self):
        """Latest published news-heat snapshot of the day before the cutoff; None when news is off or absent."""
        from .discovery import news_discovery_mode
        policy=getattr(self,"news_policy",None)
        if not policy:
            from .. import module_policies as mp
            if mp.managed(self.ledger):
                with self.ledger._connect() as c:
                    row=c.execute("SELECT version,mode FROM round_news_policy WHERE ns=%s AND trade_date=%s",
                                  (self.ledger.ns,self.cutoff.date())).fetchone()
                    if not row:
                        version,cfg=mp.current(c,self.ledger.ns,mp.NEWS)
                        row=(version,cfg["mode"])
                    self.news_policy=policy=dict(news_policy_version=row[0],news_mode=row[1])
        mode = policy["news_mode"] if policy else news_discovery_mode()
        if mode == "off" or not hasattr(self.ledger, "_connect"):
            return None
        try:
            with self.ledger._connect() as conn:
                if conn.execute("SELECT to_regclass('news_windows')").fetchone()[0] is None:
                    return None
                window = conn.execute("""SELECT window_id, window_name FROM news_windows WHERE ns=%s AND trade_date=%s
                    AND state='PUBLISHED' AND published_at<=%s ORDER BY published_at DESC LIMIT 1""",
                    (self.ledger.ns, self.cutoff.date(), self.cutoff)).fetchone()
                if window is None:
                    return dict(mode=mode, window=None, heat=[])
                heat = conn.execute("""SELECT sector_id, heat_pos FROM sector_news_heat WHERE ns=%s AND window_id=%s
                    AND heat_rank IS NOT NULL ORDER BY heat_rank LIMIT 20""", (self.ledger.ns, window[0])).fetchall()
        except Exception as exc:  # news never blocks a round
            LOG.warning("news heat unavailable for discovery: %s", type(exc).__name__)
            return dict(mode=mode, window=None, heat=[], error=type(exc).__name__)
        return dict(mode=mode, window=window[1], heat=[dict(sector_id=sid, heat_pos=float(pos)) for sid, pos in heat])

    def prepare(self, request, budget, *, require_candidate_pool=False, retain=False):
        """Freeze one round's evidence. ``retain`` applies the native strength retention to the sectors."""
        account_at = request.get("account_last_event_at")
        if account_at and moment(account_at) > self.cutoff:
            raise ValueError("live v2.2 research account is newer than cutoff")
        lap = self.laps.mark if self.laps else lambda name: None
        boards = {row["sector_id"]: row for row in (self.market.body.get("sectors") or [])
                  if isinstance(row, dict) and isinstance(row.get("sector_id"), str)} if self.market else {}
        active = request["active_directions"]
        tracked = set(request["tracked_sectors"])
        account = request.get("account_by_sector")
        mapped = self.mapping["sectors"]
        etf_mapped = None
        if retain:
            from .discovery import etf_mapped_sectors
            etf_mapped = etf_mapped_sectors(self.mapping)
        ids, discovery = select_directions(boards, active, tracked, self.cutoff, news=self._news(),
                                           etf_mapped=etf_mapped)
        discovery.update(getattr(self,"news_policy",None) or {})
        mode = getattr(self, "review_mode", "off")
        extra = set()
        reasons = {}
        base_ids = set(ids)
        if mode in ("on", "shadow"):
            for obs in self.review_items:
                sid = obs.get("sector_id")
                if obs.get("direction") != "STRENGTHENING" or obs.get("risk_flag") != "NONE":
                    reasons[sid] = "REFERENCE_ONLY"
                    continue
                if sid in base_ids:
                    reasons[sid] = "ALREADY_PRESENT"
                elif not retain or discovery.get("market_median_return") is None:
                    reasons[sid] = "RETENTION_DISABLED" if not retain else "MEDIAN_UNAVAILABLE"
                elif sid not in mapped or not board_observation(boards.get(sid, {}), self.cutoff):
                    reasons[sid] = "NOT_OBSERVED"
                else:
                    extra.add(sid)
        if mode in ("on", "shadow"):
            self.review_audit = dict(mode=mode, reasons=reasons, original=list(ids),
                                     fresh=discovery.get("fresh", []), news_led=discovery.get("news_led", []))
        ids = [*ids, *sorted(extra)]
        lap("directions")
        current_by_sector = {sid: board_observation(boards.get(sid, {}), self.cutoff) for sid in ids}
        prior = self._prior(current_by_sector)
        lap("prior_reports")
        evidence = {}
        for sid in ids:
            row = boards.get(sid, {})
            current = current_by_sector[sid]
            before = prior.get(sid)
            previous = [before] if before else []
            name = row.get("sector_name") or mapped.get(sid, {}).get("sector_name") or sid
            quality = self.market.body.get("quality") or {} if self.market else {}
            flags = []
            if quality.get("stock_quotes") == "NOT_COLLECTED":
                flags.append("STOCK_QUOTES_MISSING")
            stocks = for_sector(self.market, sid, request["round_slot"], self.cutoff) if current else []
            if not stocks and quality.get("stock_quotes") in ("AVAILABLE", "UNAVAILABLE"):
                flags.append("STOCK_QUOTES_MISSING")
            if sid not in mapped:
                flags.append("SECTOR_MEMBERS_UNAVAILABLE")
            participation = breadth(self.market, self.mapping, sid, request["round_slot"], self.cutoff)
            facts = dict(board_return_ratio=current["board_return_ratio"] if current else None,
                         breadth=participation, quality=flags)
            if current and before and moment(before["observed_at"]).date() == moment(current["observed_at"]).date():
                facts.update(previous_board_return_ratio=before["board_return_ratio"],
                             board_return_change_ratio=str(number(current["board_return_ratio"])
                                                           - number(before["board_return_ratio"])),
                             comparison_observed_at=before["observed_at"], comparison_ref=before["ref"])
            context = account.get(sid, {}) if account is not None else {}
            held = bool(context.get("account_positions")) if account is not None else sid in tracked
            evidence[sid] = dict(sector_id=sid, sector_name=name, trade_date=request["trade_date"],
                                 data_as_of=self.market.observed_at if self.market else None,
                                 prior_active=sid in active, held=held,
                                 previous=previous, current=[current] if current else [], facts=facts, **context)
            if stocks:
                evidence[sid]["stock_evidence"] = stocks

        lap("sector_evidence")
        # One targeted catalyst query on follow-up or on a held direction reversal.
        slot = request["round_slot"]
        eligible = []
        for sid, row in evidence.items():
            if sid in extra or not row["current"] or row["sector_name"] == sid:
                continue
            previous = row["previous"]
            reversed_direction = (
                row["held"] and previous
                and (number(previous[0]["board_return_ratio"]) > 0)
                != (number(row["current"][0]["board_return_ratio"]) > 0)
            )
            if slot == "10:35" or reversed_direction:
                eligible.append(sid)
        selected = min(eligible, key=lambda sid: (not evidence[sid]["held"], sid not in tracked,
                                                  sid not in active, sid), default=None)
        mx = {"status": "NOT_NEEDED", "items": []}
        if selected and not round_mx_query_enabled():
            # Catalyst search runs in the scheduled news windows; a round only reads published results.
            mx = {"status": "NOT_NEEDED", "items": [], "reason": "MOVED_TO_NEWS_WINDOWS"}
            selected = None
        if selected:
            name = evidence[selected]["sector_name"][:100]
            query = f"{request['trade_date']} 截至{slot}北京时间，A股{name}板块相关公开公告和产业事件，提供标题、来源和原始发布时间"
            try:
                response = budget.call("mx", lambda timeout: self.client.call("mx", {"query": query}, timeout=timeout),
                                       attempts=1, timeout=18)
                items = mx_items(response, self.cutoff)
                mx = {**response, "items": items, "query": query, "sector_id": selected}
                if response.get("status") == "READY" and not items:
                    mx["status"] = "NO_ITEMS_BEFORE_CUTOFF"
                evidence[selected]["current"].extend(items)
            except (TimeoutError, ConnectionError, ValueError, KeyError, TypeError) as exc:
                mx = {"status": "UNAVAILABLE", "error_type": type(exc).__name__, "items": [], "sector_id": selected}
        from .etf_representativeness import freeze_policy
        from .penetration import freeze_pair_facts, prepare_etf_facts
        lap("catalyst_query")
        policy = freeze_policy(self.mapping, self.cutoff, require_candidate_pool=require_candidate_pool)
        lap("etf_policy")
        representation = freeze_pair_facts(self.mapping, self.cutoff, evidence, policy)
        lap("pair_facts")
        options = prepare_etf_facts(self.mapping, self.market, self.cutoff, evidence,
                                    held_codes=request.get("held_etfs", ()),
                                    representation=representation)
        lap("etf_facts")
        if policy["taxonomy_version"]:
            from .etf_support_facts import attach_static_support
            attach_static_support(options, self.mapping, representation, policy)
        lap("static_support")
        common = market_facts(self.market, self.cutoff)
        for sid, row in evidence.items():
            row["etf_options"] = {**options.get(sid, {}), "mapping_version": self.mapping["version"]}
            if policy["parameters"].get("entry_block"):
                row["etf_options"]["entry_block"] = policy["parameters"]["entry_block"]
            row.update(numeric_contract=NUMERIC_CONTRACT, etf_selection_contract=ETF_SELECTION_CONTRACT,
                       fact_catalog=fact_catalog(row, common))
        lap("fact_catalog")
        if retain:
            from .discovery import retain_directions
            median = discovery.get("market_median_return")
            fresh = set(discovery.get("fresh", ()))
            if discovery.get("news_mode") == "on":
                fresh.update(discovery.get("news_led", ()))
            from .forecast_contract import review_selection
            params = dict(fresh=fresh, median=None if median is None else Decimal(median), mapped=etf_mapped)
            if extra:
                base, trial, removed = review_selection(evidence, active, extra, **params)
                rejected = {r["sector_id"]: r["reason"] for r in trial[1]["dropped"]}
                for sid in extra:
                    reasons[sid] = "ACTIVE_PROTECTED" if sid in removed else rejected.get(sid, "KEPT")
                self.review_audit.update(baseline=base[0], trial=trial[0], withdrawn=removed)
                kept, retention = trial if mode == "on" else base
            else:
                kept, retention = retain_directions(evidence, active, **params)
            if mode in ("on","shadow"):
                self.review_audit.setdefault("baseline",kept)
                self.review_audit.setdefault("trial",kept)
                self.review_audit.update(applied=kept)
            evidence = {sid: evidence[sid] for sid in kept}
            options = {sid: row for sid, row in options.items() if sid in evidence}
            representation = {sid: row for sid, row in representation.items() if sid in evidence}
            discovery = {**discovery, "retention": retention}
        lap("retention")
        compact_pairs = _compact_pair_facts(representation, options, self.mapping, policy)
        lap("compact_pairs")
        return {**request, "evidence": evidence, "mx": mx, "discovery": discovery,
                "etf_policy": policy, "etf_pair_facts": compact_pairs,
                "numeric_contract": NUMERIC_CONTRACT, "etf_selection_contract": ETF_SELECTION_CONTRACT}

    def _analyze(self, request, budget):
        inputs = list(request["evidence"].values())
        if not any(row["current"] for row in inputs):
            return dict(status="NOT_NEEDED", requests=0, generated_at=datetime.now(CHINA).isoformat()), {}, set()

        research_ids = research_sector_ids(inputs)

        def call(timeout):
            try:
                reply = self.client.call("analyze", {
                    "trade_date": request["trade_date"], "round_slot": request["round_slot"],
                    "planned_at": request["planned_at"], "input_kind": self.ledger.origin, "sectors": inputs,
                    "research_explanations": True, "research_sector_ids": research_ids,
                    "numeric_contract": request.get("numeric_contract"),
                    "etf_selection_contract": request.get("etf_selection_contract"),
                    "etf_policy_version": request["etf_policy"]["policy_version"],
                }, timeout=timeout)
            except (TimeoutError, ConnectionError) as exc:
                _log_attempt_failure(request, transport_error=exc)
                raise
            if reply.get("status") != "READY":
                _log_attempt_failure(request, reply=reply)
                if reply.get("retryable") is True:
                    raise ConnectionError("OCTOP analysis temporarily unavailable")
                raise OctopRejected("OCTOP analysis rejected")
            return reply

        receipt = budget.call("hermes", call, attempts=2, timeout=70)
        if (receipt.get("requests") != 1 or receipt.get("http_status") != [200]
                or receipt.get("tool_calls") != 0 or receipt.get("finish_reason") != "stop"):
            raise ValueError("incomplete OCTOP round response")
        raw = json.loads(receipt["output"], object_pairs_hook=unique_object)
        if not isinstance(raw, dict) or set(raw) != {"decisions"} or not isinstance(raw["decisions"], list):
            raise ValueError("invalid OCTOP round response")
        decisions = {}
        duplicates = set()
        for item in raw["decisions"]:
            if not isinstance(item, dict) or not isinstance(item.get("sector_id"), str):
                continue
            sid = item["sector_id"]
            if "research" in item and sid not in research_ids:
                item = {key: value for key, value in item.items() if key != "research"}
            if sid in decisions:
                duplicates.add(sid)
            decisions[sid] = item
        return receipt, decisions, duplicates

    def __call__(self, request, budget):
        evidence, mx = request["evidence"], request["mx"]
        receipt, decisions, duplicates = self._analyze(request, budget)
        # Original forecasts remain in native_round_jobs.decisions only.
        from .forecast_contract import trading_decision
        decisions = {sid: trading_decision(item, request) for sid, item in decisions.items()}
        generated = moment(receipt["generated_at"])
        if generated < self.cutoff or generated.date().isoformat() != request["trade_date"]:
            raise ValueError("OCTOP response generation does not belong to this round")
        report_id = "octop-" + sha256(encode([self.ledger.ns, request["planned_at"]]).encode()).hexdigest()[:28]
        sectors, judgments, warnings, times, summaries = [], [], [], [], []
        market_evidence, source_facts, stock_evidence, core_leaders = {}, {}, {}, {}
        explanations, research_evidence, unconfirmed = {}, {}, []
        judgment_reviews, etf_choices, etf_reviews, etf_audits = {}, {}, {}, {}
        guarded = request.get("buy_priority_contract") == BUY_PRIORITY_CONTRACT
        guard = {}
        for sid, context in evidence.items():
            current = context["current"]
            item = decisions.get(sid)
            try:
                if receipt["status"] == "NOT_NEEDED":
                    item = dict(sector_id=sid, phase="NOT_COVERED", evidence_refs=[])
                if item is None or sid in duplicates:
                    raise ValueError("missing or duplicate sector decision")
                direction = item["phase"]
                if direction not in ("UNKNOWN", "NOT_COVERED", "EVENT_ONLY") and (
                        not current or current[0]["ref"] not in item["evidence_refs"]):
                    raise ValueError("confirmed phase requires a current market reference")
                result = render({**receipt, "finish_reason": "stop", "report_id": report_id, "output": encode(item)}, context)
                decided = item
            except (ValueError, KeyError, TypeError) as exc:
                warnings.append(f"{sid}:OCTOP_DECISION_UNCONFIRMED:{type(exc).__name__}")
                fallback = dict(sector_id=sid, phase="UNKNOWN" if current else "NOT_COVERED",
                                evidence_refs=[row["ref"] for row in current])
                result = render({**receipt, "finish_reason": "stop", "report_id": report_id, "output": encode(fallback)}, context)
                decided = fallback
            explanation = result["research"]
            if guarded and result["etf_choices"]:
                blocked = priority_guard.evaluate(decided.get("phase"), decided, explanation, context,
                                                  result["etf_choices"])
                if blocked:
                    guard[sid] = blocked
            if result["judgment_review"]:
                judgment_reviews[sid] = result["judgment_review"]
            if result["etf_choices"] is not None:
                etf_choices[sid] = result["etf_choices"]
            if result["etf_selection_review"]:
                etf_reviews[sid] = result["etf_selection_review"]
            if result.get("etf_selection_audit"):
                etf_audits[sid] = result["etf_selection_audit"]
            if explanation:
                explanations[sid] = explanation
                refs = set(explanation["counter_evidence_refs"])
                if refs:
                    research_evidence[sid] = {row["ref"]: row for key in ("current", "previous", "stock_evidence")
                                              for row in context.get(key, ()) if row["ref"] in refs}
            if item and "research" in item and (not explanation or explanation.get("source") == "PROGRAM_FACTS"):
                unconfirmed.append(sid)
            core_leaders[sid] = result["core_leaders"]
            section = result["report"]
            sectors.extend(section["sectors"])
            summaries.append(section["summary"])
            source_facts[sid] = section["source_facts"]
            if context.get("stock_evidence"):
                stock_evidence[sid] = context["stock_evidence"]
            judgments.extend(result["judgments"])
            warnings.extend(section["warnings"])
            if section["data_as_of"]:
                times.append(section["data_as_of"])
            if current:
                market_evidence[sid] = current[0]
        if mx["status"] not in ("NOT_NEEDED", "READY"):
            warnings.append("MX_"+mx["status"])
        priority = {}
        if request.get("buy_priority_contract") == BUY_PRIORITY_CONTRACT:
            priority = dict(buy_priority_contract=BUY_PRIORITY_CONTRACT,
                            buy_priority_sector_order=list(decisions),
                            buy_priority_submitted={sid: item["buy_priority"] for sid, item in decisions.items()
                                                    if "buy_priority" in item},
                            buy_priority_guard_version=priority_guard.VERSION, buy_priority_guard=guard)
        elif request.get("numeric_contract") == CONTRACT:
            order, issues = buy_order(decisions, {sid: choices for sid, choices in etf_choices.items()
                                                   if sid not in judgment_reviews and sid not in etf_reviews})
            priority = dict(buy_priority_order=order, buy_priority_warnings=issues)
        if not sectors:
            warnings.append("NO_SECTOR_OBSERVATION")
        partial = warnings or any(row["signal"] == "UNCERTAIN" for row in sectors)
        report = dict(schema_version="hermes_sector_rotation_v1", report_id=report_id,
                      trade_date=request["trade_date"], generated_at=generated.isoformat(),
                      data_as_of=max(times, key=moment, default=None), expires_at=None,
                      status=("PARTIAL" if partial else "READY") if sectors else "UNAVAILABLE",
                      summary=" ".join(summaries) or "本轮缺少可用板块观测。",
                      sectors=sectors, warnings=list(dict.fromkeys(warnings)), source_facts=source_facts)
        return dict(input_kind=self.ledger.origin, published_at=generated.isoformat(), report_json=encode(report),
                    judgments=judgments, analyst_version="octop-scheduled-hybrid-v2",
                    octop=dict(receipt=receipt, market_evidence=market_evidence,
                               stock_research=stock_evidence, core_leaders=core_leaders,
                               tracked_sectors=request.get("tracked_sectors", []),
                               **({"account_last_event_at": request["account_last_event_at"]}
                                  if "account_last_event_at" in request else {}),
                               discovery=request.get("discovery"), research_explanations=explanations,
                               research_explanation_evidence=research_evidence,
                               research_explanations_unconfirmed=unconfirmed, judgment_review=judgment_reviews,
                               **priority,
                               **({"etf_selection_audit": etf_audits} if etf_audits else {}),
                               **(dict(etf_choices=etf_choices, etf_selection_review=etf_reviews,
                                       etf_selection_contract=ETF_SELECTION_CONTRACT)
                                  if request.get("etf_selection_contract") == ETF_SELECTION_CONTRACT else {}),
                               numeric_contract=request.get("numeric_contract"), mx=mx,
                               market_snapshot_id=request["market_snapshot_id"], input_cutoff=self.cutoff.isoformat()))
