"""Build a bounded, after-the-fact ETF ATR evidence bundle in an isolated test database."""
import argparse
import json
from datetime import date, datetime
from pathlib import Path

from modules.strategy_hermes.ledger import fingerprint
from modules.strategy_hermes.simulator import CHINA, CODE, moment
from modules.strategy_hermes.stage2.bulk_collect import RequestLog
from modules.strategy_hermes.stage2.etf_statistics import DAILY, MAX_PRODUCTS, atr_evidence, normalize_daily
from modules.strategy_hermes.stage2.inputs import document
from modules.strategy_hermes.stage2.market_bootstrap import ProbeError, save
from modules.strategy_hermes.stage2.postgres import PostgresLedger
from modules.strategy_hermes.stage2.provider_errors import error_diagnostic
from modules.strategy_hermes.stage2.settings import Settings
from modules.strategy_hermes.stage2.tushare_bootstrap import SourceFailure, Tushare


def stored(ledger, code, days):
    with ledger._connect() as conn, conn.transaction():
        conn.execute("SET TRANSACTION READ ONLY")
        rows = conn.execute("""SELECT b.batch_id,b.collected_at,bar.value FROM supplier_market_batches b,
            LATERAL jsonb_array_elements(b.body->'rows') bar
            WHERE b.provider='tushare' AND b.endpoint=%s AND b.scope->>'ts_code'=%s
            AND bar.value->>'trade_date'=ANY(%s) ORDER BY b.collected_at,b.batch_id""",
            (DAILY, code, days)).fetchall()
    return [document(raw) | dict(batch=batch, available_at=at.astimezone(CHINA).isoformat())
            for batch, at, raw in rows]


def reconstruct(ledger, scope, config):
    calendar = sorted({date.fromisoformat(d).isoformat() for d in scope["calendar"]})
    reports = scope["reports"]
    if not isinstance(reports, dict) or not 1 <= len(reports) <= MAX_PRODUCTS:
        raise ValueError("expected 1-24 frozen ETF report instants")
    items = {}
    for code, stamp in sorted(reports.items()):
        at = moment(stamp)
        if not CODE.fullmatch(code) or at.date().isoformat() not in calendar or at > datetime.now(CHINA):
            raise ValueError("invalid ETF or report instant")
        days = [d for d in calendar if d < at.date().isoformat()][-22:]
        if len(days) < 20:
            raise ValueError("incomplete frozen calendar")
        rows = stored(ledger, code, days)
        known = atr_evidence(code, rows, calendar, at, known_at=datetime.now(CHINA))
        diagnostic = {}
        if known["atr20"] is None or known["atr_lag_sessions"]:
            params = dict(ts_code=code, start_date=days[0].replace("-", ""), end_date=days[-1].replace("-", ""))
            # A restarted collection reuses its original receipt and bounded request allowance.
            run = RequestLog(ledger, "atr-reconstruction:" + fingerprint([ledger.ns, scope])[:48])
            def collect():
                raw = Tushare(config, store=ledger).fetch("fund_daily", params)
                received = datetime.now(CHINA)
                bars = normalize_daily(raw, code, {date.fromisoformat(d) for d in days})
                return save(ledger, "tushare", DAILY, params | {"history_version": "etf-history-v1"},
                            dict(rows=bars, source_api="fund_daily", raw=raw,
                                 units="fund_daily:amount_thousand_cny,vol_100_units"), len(bars), None, received)
            try:
                run.call("tushare:" + DAILY, params, collect, limit=MAX_PRODUCTS)
            except (ProbeError, SourceFailure, OSError, ValueError, TypeError, KeyError) as exc:
                diagnostic = error_diagnostic(exc)
            rows = stored(ledger, code, days)
        checked = datetime.now(CHINA)
        facts = atr_evidence(code, rows, calendar, at, known_at=checked)
        selected = {r["trade_date"]: r for r in rows
                    if r["batch"] in facts["atr_batches"] and r["trade_date"] in facts["atr_window"]}
        items[code] = dict(etf=code, report_at=stamp, available_at=facts["atr_available_at"],
                           atr20=facts["atr20"], atr_as_of=facts["atr_as_of"], coverage_days=facts["atr_coverage_days"],
                           batches=facts["atr_batches"], window=facts["atr_window"], reason=facts["atr_reason"],
                           lag_sessions=facts["atr_lag_sessions"], source="tushare:fund_daily", mode="RECONSTRUCTED",
                           bars=[selected[d] for d in facts["atr_window"]], checked_at=checked.isoformat(),
                           at_report_at=atr_evidence(code, rows, calendar, at)["atr20"], diagnostic=diagnostic)
    return dict(schema_version="atr-reconstruction-v1", scope_sha256=fingerprint(scope), items=items)


def reconstruct_reports(ledger, scope, config):
    """Compare the original available batches with the newly reconstructed window for each publication."""
    rounds = sorted(scope["rounds"], key=lambda r: moment(r["at"]))
    days = {}
    for row in rounds:
        by_code = days.setdefault(row["at"][:10], {})
        for code in row["codes"]:
            by_code.setdefault(code, row["at"])
    frozen = {}
    for day, by_code in days.items():
        frozen[day] = reconstruct(ledger, dict(calendar=scope["calendar"], reports=by_code), config)["items"] if by_code else {}
    historical = [bar | dict(batch=batch["batch"], available_at=batch["available_at"])
                  for batch in scope["original_batches"] for bar in batch["rows"]]
    reports = {}
    for row in rounds:
        at = moment(row["at"])
        items = {}
        for code in row["codes"]:
            item = frozen[row["at"][:10]][code]
            observed = atr_evidence(code, historical, scope["calendar"], at)
            items[code] = dict(item, report_at=row["at"], at_report_at=observed["atr20"], as_known=observed)
        reports[row["id"]] = dict(report_at=row["at"], items=items)
    return dict(schema_version="atr-reconstruction-reports-v1", scope_sha256=fingerprint(scope), reports=reports)


def main():
    args = argparse.ArgumentParser(description=__doc__)
    for option in ("env-file", "scope", "provider-config", "out"):
        args.add_argument("--" + option, type=Path, required=True)
    opts = args.parse_args()
    settings = Settings.read(opts.env_file)
    if settings.env != "test":
        raise ValueError("isolated test database required")
    ledger = PostgresLedger(settings, "FROZEN")
    ledger.migrate()
    scope = json.loads(opts.scope.read_text(encoding="utf-8-sig"))
    result = reconstruct_reports(ledger, scope, opts.provider_config) if "rounds" in scope else reconstruct(ledger, scope, opts.provider_config)
    opts.out.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    items = result.get("items") or {rid + "/" + code: item for rid, r in result["reports"].items() for code, item in r["items"].items()}
    for key, item in items.items():
        print(key, item["atr20"], item["coverage_days"], item["atr_as_of"], item["diagnostic"])
    return int(any(item["atr20"] is None for item in items.values()))


if __name__ == "__main__":
    raise SystemExit(main())
