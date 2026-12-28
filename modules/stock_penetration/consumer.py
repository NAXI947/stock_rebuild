"""Bounded, pausable research consumer lane invoked by the single worker."""
import logging
from datetime import datetime, time, timedelta
from time import monotonic

from modules.strategy_hermes.simulator import CHINA

from . import PenetrationSwitches, STRATEGY_VERSION
from .exit_replay import replay_due_exits
from .outcomes import backfill_fixed_outcomes
from .sampling import accept_and_lock_report, settle_demand
from .sources import list_pending_reports, list_unprocessed_historical_reports


class StockPenetrationConsumer:
    """Strictly respects the four STK_PEN_* switches; zero supplier HTTP calls inside."""

    def __init__(self, ledger, calendar_days, *, switches=None, collector=None, paused=lambda: False):
        self.ledger = ledger
        self.calendar_days = sorted({str(d) for d in (calendar_days or ())})
        self.switches = switches or PenetrationSwitches.from_env()
        self.collector = collector
        self.paused = paused
        self.last_status = {"enabled": self.switches.enabled, "state": "IDLE"}
        self._p3_next_due_mono = 0.0

    def _fulfill_due_klines(self, now_dt):
        if self.collector is None:
            return
        with self.ledger._connect() as conn:
            k_ids = [
                r[0]
                for r in conn.execute(
                    """SELECT id FROM stk_pen_demands
                       WHERE ns=%s AND purpose='KLINE_T1' AND status='PENDING'
                         AND not_before <= %s AND attempts < 3
                       ORDER BY not_before ASC, id ASC LIMIT 10""",
                    (self.ledger.ns, now_dt),
                ).fetchall()
            ]
        if k_ids and not self.paused():
            self.collector.fulfill_klines(k_ids, paused=self.paused)


    def tick(self, *, now=None, mode="FORWARD", max_reports=5):
        sw = self.switches
        if not sw.p1_active or self.paused():
            self.last_status = {
                "enabled": sw.enabled,
                "switches": sw.as_dict(),
                "state": "PAUSED" if self.paused() else "DISABLED",
                "reports_claimed": 0,
                "demands_processed": 0,
                "fixed_updated": 0,
                "exits_replayed": 0,
            }
            return self.last_status

        now_dt = (now or datetime.now(CHINA)).astimezone(CHINA)
        today_str = now_dt.date().isoformat()
        forward = mode == "FORWARD"
        reports_locked = 0
        demands_settled = 0
        fixed_result = {"outcomes_updated": 0, "reference_returns_updated": 0}
        exit_result = {"sim_exits_written": 0}

        # Ensure daily Tushare stock_st + suspend_d coverage is present before locking today's reports.
        if forward and self.collector is not None and today_str in self.calendar_days and now_dt.time() >= time(9, 10):
            self.collector.ensure_daily_status(today_str)

        # P1: scan and lock pending PUBLISHED reports.
        with self.ledger._connect() as conn:
            pending = list_pending_reports(conn, self.ledger.ns, today_str, strategy_version=STRATEGY_VERSION, mode=mode, limit=max_reports)
        for item in pending:
            if self.paused():
                break
            res = accept_and_lock_report(
                self.ledger, item["report_id"], mode=mode, enable_sampling=forward and sw.p2_active,
                calendar_override=self.calendar_days,
            )
            if res.get("status") in ("LOCKED", "ISOLATED"):
                reports_locked += 1

        frame_owned = False
        frame_error = None
        # P2: fulfill pending demands via injected shared collector, then settle entries.
        if forward and sw.p2_active and not self.paused():
            with self.ledger._connect() as conn:
                due_demands = conn.execute(
                    """SELECT id, purpose, status, deadline_at FROM stk_pen_demands
                       WHERE ns=%s AND status IN ('PENDING', 'LATE') AND purpose IN ('MAIN', 'R2') AND not_before <= %s
                       ORDER BY deadline_at ASC, id ASC LIMIT 20""",
                    (self.ledger.ns, now_dt),
                ).fetchall()
            open_ids = [key for key, _, state, end in due_demands if state=="PENDING" and end>now_dt]
            if self.collector is not None and not self.paused():
                from .dual_service import config, tick
                from modules.strategy_hermes import module_policies as mp
                modules=getattr(self,"module_frame",None)
                settings=mp.dual_settings(modules[mp.DUAL]["current"]) if modules else config()
                if settings[0] != "off" and (not modules or modules[mp.DUAL]["lane_state"]=="ACTIVE"):
                    try:
                        frame_owned = tick(self.ledger, self.collector, self.calendar_days, open_ids, self.paused,
                                           settings=settings,modules=modules)
                    except Exception as exc:
                        # Do not replay HTTP after a partially submitted shared batch.
                        frame_owned, frame_error = True, type(exc).__name__
                        logging.getLogger(__name__).exception("Shadow frame aborted")
            if open_ids and not frame_owned and self.collector is not None and not self.paused():
                self.collector.fulfill_intraday(open_ids, paused=self.paused)
            for demand_id, purpose, d_status, deadline_at in due_demands:
                if self.paused():
                    break
                res = settle_demand(self.ledger, demand_id, decision_at=now_dt if now else None)
                if res.get("status") == "SETTLED":
                    demands_settled += 1

        run_p3 = (now is not None) or (monotonic() >= self._p3_next_due_mono)
        if run_p3 and (not frame_owned or now_dt.time() >= time(15)):
            if now is None:
                self._p3_next_due_mono = monotonic() + 60.0
            # P3-A: historical REPLAY backfill (last 30 days) + fixed T+1 outcomes & reference returns.
            if sw.p3_fixed_active and not self.paused():
                min_day_str = (now_dt.date() - timedelta(days=30)).isoformat()
                with self.ledger._connect() as conn:
                    hist_pending = list_unprocessed_historical_reports(
                        conn, self.ledger.ns, today_str, min_day_str,
                        strategy_version=STRATEGY_VERSION, limit=15,
                    )
                for item in hist_pending:
                    if self.paused():
                        break
                    res = accept_and_lock_report(
                        self.ledger, item["report_id"], mode="REPLAY", enable_sampling=False,
                        calendar_override=self.calendar_days,
                    )
                    if res.get("status") in ("LOCKED", "ISOLATED"):
                        reports_locked += 1
                if forward:
                    self._fulfill_due_klines(now_dt)
                fixed_result = backfill_fixed_outcomes(self.ledger, self.calendar_days, now=now_dt, limit=400, enqueue=forward)
                if forward and fixed_result.get("kline_demands", 0) > 0 and self.collector is not None and not self.paused():
                    self._fulfill_due_klines(now_dt)
                    fixed_result = backfill_fixed_outcomes(self.ledger, self.calendar_days, now=now_dt, limit=400, enqueue=forward)

            # P3-B: dynamic exit replay on stored 1m bars (off until STK_PEN_EXIT_REPLAY=true).
            if sw.p3_exit_active and not self.paused():
                exit_result = replay_due_exits(self.ledger, self.calendar_days, now=now_dt)

        self.last_status = {
            "enabled": True,
            "switches": sw.as_dict(),
            "state": "DUAL_ERROR" if frame_error else "OK",
            "dual_error": frame_error,
            "at": now_dt.isoformat(),
            "reports_locked": reports_locked,
            "demands_settled": demands_settled,
            "fixed": fixed_result,
            "exits": exit_result,
        }
        return self.last_status
