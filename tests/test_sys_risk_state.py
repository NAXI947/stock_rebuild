"""OCTOP v2.2.1 intraday systemic-risk state machine (pure; section 5.2)."""
from datetime import datetime, timedelta
from decimal import Decimal as D
from unittest import TestCase

from modules.strategy_hermes.ratchet_v22 import SYS_RISK_DEFAULTS
from modules.strategy_hermes.simulator import CHINA
from modules.strategy_hermes.stage2.intraday_breadth import MIN_BOARDS, board_ratio, evaluate, trading_seconds

DAY = "2026-12-09"


def clock(text):
    return datetime.fromisoformat(f"{DAY}T{text}+08:00").astimezone(CHINA)


def sample(at, up, board=".5", limit_down=0, count=5000):
    up_count = int(D(up) * count)
    return dict(at=clock(at), minute=at[:5], up_count=up_count, down_count=count - up_count, count=count,
                up_ratio=D(up_count) / count, limit_down_count=limit_down,
                board_up_ratio=None if board is None else D(board), boards_at=clock(at))


def series(start, values, step=60):
    """Minute samples from ``start`` with (up, board) pairs."""
    first = clock(start)
    out = []
    for i, (up, board) in enumerate(values):
        when = first + timedelta(seconds=step * i)
        if when.time() >= clock("11:30:00").time() and when.time() < clock("13:00:00").time():
            when += timedelta(minutes=90)
        out.append(sample(when.strftime("%H:%M:%S"), up, board))
    return out


class StateMachine(TestCase):
    def test_a_needs_three_consecutive_samples(self):
        samples = series("10:00:10", [(".15", ".15"), (".15", ".15")])
        self.assertEqual(evaluate(samples, clock("10:01:20"))["state"], "NORMAL")
        samples += series("10:02:10", [(".15", ".15")])
        result = evaluate(samples, clock("10:02:20"))
        self.assertEqual((result["state"], result["trigger"], result["lit_at"]), ("RED", "A", clock("10:02:10").isoformat()))
        broken = series("10:00:10", [(".15", ".15"), (".15", ".25"), (".15", ".15")])
        self.assertEqual(evaluate(broken, clock("10:02:20"))["state"], "NORMAL")

    def test_a_panic_fallback_single_sample(self):
        samples = series("10:00:10", [(".5", ".5")]) + [sample("10:01:10", ".34", ".5", limit_down=25)]
        result = evaluate(samples, clock("10:01:20"))
        self.assertEqual((result["state"], result["trigger"]), ("RED", "A"))
        calm = series("10:00:10", [(".5", ".5")]) + [sample("10:01:10", ".36", ".5", limit_down=40)]
        self.assertEqual(evaluate(calm, clock("10:01:20"))["state"], "NORMAL")

    def test_a_starts_at_0931_and_ignores_samples_before_093005(self):
        samples = [sample("09:29:30", ".1", ".1"), sample("09:30:02", ".1", ".1"), sample("09:30:10", ".1", ".1"),
                   sample("09:30:40", ".1", ".1")]
        self.assertEqual(evaluate(samples, clock("09:30:50"))["state"], "NORMAL")
        samples.append(sample("09:31:10", ".1", ".1"))
        result = evaluate(samples, clock("09:31:20"))
        self.assertEqual((result["state"], result["lit_at"]), ("RED", clock("09:31:10").isoformat()))

    def test_b_peak_drop_counts_peak_from_0940_only(self):
        early = [sample("09:35:00", ".95"), sample("09:39:00", ".90"), sample("09:41:00", ".70"),
                 sample("09:42:00", ".66")]
        result = evaluate(early, clock("09:42:10"))
        self.assertEqual(result["state"], "NORMAL")
        self.assertEqual(D(result["metrics"]["peak_up_ratio"]), D(".7"))
        samples = early + [sample("09:43:00", ".45")]
        result = evaluate(samples, clock("09:43:10"))
        self.assertEqual((result["state"], result["trigger"]), ("RED", "B"))

    def test_b_board_drop_within_thirty_trading_minutes(self):
        samples = [sample("10:00:00", ".5", ".70")] + series("10:01:00", [(".5", ".6")] * 19)
        samples.append(sample("10:20:00", ".5", ".49"))
        self.assertEqual(evaluate(samples, clock("10:20:10"))["trigger"], "B")
        late = [sample("10:00:00", ".5", ".70")] + series("10:01:00", [(".5", ".6")] * 30)
        late.append(sample("10:31:00", ".5", ".45"))
        self.assertEqual(evaluate(late, clock("10:31:10"))["state"], "NORMAL")
        high = [sample("10:00:00", ".5", ".90"), sample("10:01:00", ".5", ".55")]
        self.assertEqual(evaluate(high, clock("10:01:10"))["state"], "NORMAL")   # current not below 50%

    def test_lock_fifteen_minutes_then_release_a(self):
        samples = series("10:00:00", [(".1", ".1")] * 3) + series("10:03:00", [(".5", ".5")] * 20)
        lit = clock("10:02:00").isoformat()
        at_lock = evaluate(samples, clock("10:16:30"))
        self.assertEqual((at_lock["state"], at_lock["lit_at"]), ("RED", lit))
        self.assertEqual(evaluate(samples, clock("10:17:10"))["state"], "NORMAL")

    def test_upgrade_to_ab_keeps_first_lit_at_and_needs_both_releases(self):
        samples = [sample("09:45:00", ".80")] + series("10:00:00", [(".1", ".1")] * 3)
        self.assertEqual(evaluate(samples, clock("10:01:10"))["trigger"], "B")             # B lit at 10:00
        result = evaluate(samples, clock("10:02:10"))                                       # A joins at 10:02
        self.assertEqual((result["trigger"], result["lit_at"]), ("AB", clock("10:00:00").isoformat()))
        samples = [sample("09:45:00", ".80")] + series("10:00:00", [(".15", ".15")] * 3)
        samples += series("10:03:00", [(".24", ".3")] * 20)          # B release (trough .15 + .10 = .25) not met
        samples += series("10:23:00", [(".30", ".3")])               # B release met, A (>35%) not met
        self.assertEqual(evaluate(samples, clock("10:23:10"))["state"], "RED")
        samples += series("10:24:00", [(".36", ".4")])
        self.assertEqual(evaluate(samples, clock("10:24:10"))["state"], "NORMAL")

    def test_b_release_reanchors_peak_and_does_not_flicker(self):
        samples = [sample("09:45:00", ".80"), sample("09:46:00", ".54")]   # B: drop .26
        samples += series("09:47:00", [(".40", ".5")] * 16)               # trough .40
        self.assertEqual(evaluate(samples, clock("10:02:10"))["state"], "RED")
        samples += series("10:03:00", [(".50", ".5")])                    # rebound .10: release
        released = evaluate(samples, clock("10:03:10"))
        self.assertEqual(released["state"], "NORMAL")
        self.assertEqual((D(released["metrics"]["peak_up_ratio"]), released["metrics"]["released_at"]),
                         (D(".5"), clock("10:03:00").isoformat()))
        # Still 26pp+ below the old 80% peak for an hour: no relight, no 15-on / 1-off cycle.
        samples += series("10:04:00", [(".54", ".5")] * 60)
        states = {evaluate(samples, clock("10:04:00") + timedelta(minutes=i, seconds=10))["state"] for i in range(60)}
        self.assertEqual(states, {"NORMAL"})
        # A new fall of 25pp from the post-release peak lights again.
        samples += series("11:04:00", [(".60", ".5"), (".34", ".5")])
        relit = evaluate(samples, clock("11:05:10"))
        self.assertEqual((relit["state"], relit["trigger"], relit["lit_at"]), ("RED", "B", clock("11:05:00").isoformat()))

    def test_board_window_does_not_reach_back_into_the_last_red_episode(self):
        samples = [sample("09:45:00", ".50", ".80")] + series("09:46:00", [(".50", ".45")] * 3)  # B: board -35pp
        self.assertEqual(evaluate(samples, clock("09:46:10"))["trigger"], "B")
        samples += series("09:49:00", [(".62", ".45")] * 13)                                   # release at 10:01
        self.assertEqual(evaluate(samples, clock("10:01:10"))["state"], "NORMAL")
        # Within 30 trading minutes of the 80% board sample, but only 0-5pp below anything after the release.
        samples += series("10:02:00", [(".62", ".42")] * 20)
        states = {evaluate(samples, clock("10:02:00") + timedelta(minutes=i, seconds=10))["state"] for i in range(20)}
        self.assertEqual(states, {"NORMAL"})
        samples += series("10:22:00", [(".62", ".66"), (".62", ".45")])                         # new 21pp board fall
        self.assertEqual(evaluate(samples, clock("10:23:10"))["trigger"], "B")

    def test_lit_day_replay_has_one_red_episode_per_shock(self):
        """A 15-on / 1-off loop would show many episodes; re-anchoring leaves one per shock."""
        samples = series("09:40:00", [(".75", ".6")] * 5)
        samples += series("09:45:00", [(".30", ".3")] * 20)              # shock: AB
        samples += series("10:05:00", [(".45", ".45")] * 120)            # partial recovery, 30pp below the peak
        lights, previous = [], "NORMAL"
        for i in range(140):
            state = evaluate(samples, clock("09:45:00") + timedelta(minutes=i, seconds=10))
            if state["state"] == "RED" and previous != "RED":
                lights.append(state["lit_at"])
            previous = state["state"]
        self.assertEqual(lights, [clock("09:45:00").isoformat()])

    def test_stale_after_150_trading_seconds_and_no_flicker_at_60s(self):
        samples = series("10:00:05", [(".5", ".5")] * 5)
        for second in range(0, 300, 7):
            now = clock("10:00:05") + timedelta(seconds=second)
            if now <= clock("10:05:00"):
                self.assertNotEqual(evaluate(samples, now)["state"], "DATA_STALE_SILENT", now)
        self.assertEqual(evaluate(samples, clock("10:06:36"))["state"], "DATA_STALE_SILENT")
        self.assertEqual(evaluate(samples, clock("10:06:30"))["state"], "NORMAL")
        recovered = samples + [sample("10:07:00", ".5")]
        self.assertEqual(evaluate(recovered, clock("10:07:05"))["state"], "NORMAL")

    def test_stale_keeps_underlying_red_and_recovers_with_saved_series(self):
        samples = series("10:00:00", [(".1", ".1")] * 3)
        stale = evaluate(samples, clock("10:06:00"))
        self.assertEqual((stale["state"], stale["underlying"], stale["trigger"]), ("DATA_STALE_SILENT", "RED", None))
        samples += [sample("10:06:10", ".1", ".1")]
        back = evaluate(samples, clock("10:06:20"))
        self.assertEqual((back["state"], back["lit_at"]), ("RED", clock("10:02:00").isoformat()))

    def test_low_breadth_count_or_missing_boards_is_stale(self):
        self.assertEqual(evaluate([sample("10:00:00", ".5", count=3999)], clock("10:00:10"))["stale_reasons"],
                         ["BREADTH_COUNT_LOW"])
        self.assertIn("NO_BOARDS", evaluate([sample("10:00:00", ".5", board=None)], clock("10:00:10"))["stale_reasons"])

    def test_lunch_pauses_decisions_and_freshness(self):
        samples = series("11:27:00", [(".5", ".5")] * 3)          # last at 11:29:00
        for now in ("11:45:00", "12:30:00", "12:59:59", "13:00:20"):
            self.assertEqual(evaluate(samples, clock(now))["state"], "NORMAL", now)
        # 11:29:00 -> 13:01:31 is 151 trading seconds.
        self.assertEqual(evaluate(samples, clock("13:01:29"))["state"], "NORMAL")
        self.assertEqual(evaluate(samples, clock("13:01:31"))["state"], "DATA_STALE_SILENT")
        # A lunch sample never triggers; the first afternoon sample is evaluated at once.
        lunch = samples + [sample("11:31:00", ".1", ".1"), sample("12:59:10", ".1", ".1")]
        self.assertEqual(evaluate(lunch, clock("12:59:20"))["state"], "NORMAL")
        self.assertEqual(trading_seconds(clock("13:00:00")), trading_seconds(clock("11:30:00")))

    def test_lock_counts_trading_minutes_across_lunch(self):
        samples = series("11:25:00", [(".1", ".1")] * 3) + series("11:28:00", [(".5", ".5")] * 2)
        samples += series("13:00:10", [(".5", ".5")] * 11)
        self.assertEqual(evaluate(samples, clock("13:10:15"))["state"], "RED")   # 3 + 10 trading minutes
        samples += series("13:11:10", [(".5", ".5")] * 2)
        self.assertEqual(evaluate(samples, clock("13:12:15"))["state"], "NORMAL")

    def test_pure_and_defaults_are_the_revision_table(self):
        samples = series("10:00:00", [(".1", ".1")] * 3)
        self.assertEqual(evaluate(samples, clock("10:02:10")), evaluate(list(samples), clock("10:02:10"), SYS_RISK_DEFAULTS))


def pages(boards, size=120, drift=0, total=243, day="2026-12-09"):
    """041 pages of one minute; ``drift`` repeats the previous page's last boards (ranking moved)."""
    out, offset = [], 0
    while offset < len(boards):
        start = max(0, offset - drift) if offset else 0
        out.append(dict(reported_total=total, trade_days=[day], rows=boards[start:start + size]))
        offset = start + size
    return out


def boards(n, positive):
    return [[str(800000 + i), f"板块{i}", 1, "1.5" if i < positive else "-0.8"] for i in range(n)]


class BoardRatio(TestCase):
    def test_duplicates_across_pages_are_merged_and_the_last_occurrence_wins(self):
        rows = boards(243, 120)
        first = pages(rows, drift=4)
        self.assertEqual(sum(len(p["rows"]) for p in first) - 243, 8)          # 4 repeats on each later page
        self.assertEqual(board_ratio(first), D(120) / D(243))
        flipped = [dict(p, rows=[list(r) for r in p["rows"]]) for p in first]
        flipped[1]["rows"][0][3] = "-0.5"                                      # board 116 repeated, now negative
        self.assertEqual(board_ratio(flipped), D(119) / D(243))

    def test_at_least_min_boards_with_a_known_return(self):
        self.assertEqual(MIN_BOARDS, 200)
        rows = boards(243, 100)
        for row in rows[:43]:
            row[3] = None                                                      # 200 known returns remain
        self.assertEqual(board_ratio(pages(rows)), D(57) / D(200))
        rows[43][3] = "nan"
        self.assertIsNone(board_ratio(pages(rows)))                            # 199 known
        self.assertIsNone(board_ratio(pages(boards(199, 100), total=199)))

    def test_inconsistent_pages_are_rejected(self):
        mixed = pages(boards(243, 100))
        mixed[1]["reported_total"] = 244
        self.assertIsNone(board_ratio(mixed))
        other_day = pages(boards(243, 100))
        other_day[2]["trade_days"] = ["2026-12-08"]
        self.assertIsNone(board_ratio(other_day))
        broken = pages(boards(243, 100))
        broken[0]["rows"][5] = ["800005", "板块5", 1]
        self.assertIsNone(board_ratio(broken))
