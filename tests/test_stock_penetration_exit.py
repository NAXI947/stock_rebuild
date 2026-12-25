"""P3-B dynamic exit replay tests (A09, A10, A14, A21)."""
from decimal import Decimal
import unittest

from modules.stock_penetration.exit_replay import (
    ExitParams,
    GROWTH_EXIT,
    MAINBOARD_EXIT,
    compute_protection_line,
    simulate_exit,
)


def _bar(day, hhmm, o, h, l, c, *, tick_px=None):
    return {
        "bar_at": f"{day}T{hhmm}:00+08:00",
        "open": str(o), "high": str(h), "low": str(l), "close": str(c),
        "first_non_limit_down_price": None if tick_px is None else str(tick_px),
    }


class StockPenetrationExitTest(unittest.TestCase):
    def test_A09_positive_parameter_validation_and_exact_protection_lines(self):
        # Negative and zero values MUST be rejected.
        with self.assertRaises(ValueError):
            ExitParams(sl=Decimal("-0.04"), gain1=Decimal("0.025"), trail1=Decimal("0.02"),
                       gain2=Decimal("0.05"), trail2=Decimal("0.015"), limit_up_break=Decimal("0.015"))
        with self.assertRaises(ValueError):
            ExitParams(sl=Decimal("0"), gain1=Decimal("0.025"), trail1=Decimal("0.02"),
                       gain2=Decimal("0.05"), trail2=Decimal("0.015"), limit_up_break=Decimal("0.015"))

        # entry=100 -> initial sl 96.00 (mainboard) / 94.00 (growth), peak 105 -> 103.425.
        self.assertEqual(Decimal("100") * (1 - MAINBOARD_EXIT.sl), Decimal("96.00"))
        self.assertEqual(Decimal("100") * (1 - GROWTH_EXIT.sl), Decimal("94.00"))
        line, tier = compute_protection_line(Decimal("100"), Decimal("96"), Decimal("105"), MAINBOARD_EXIT)
        self.assertEqual((line, tier), (Decimal("103.425"), 2))

        # Gap down below 96 fills at next bar actual open (94.00), NOT 96.00.
        sim = simulate_exit(
            entry_price="100", board_type="MAINBOARD", trade_date="2026-12-25",
            window_days=["2026-12-28", "2026-12-29", "2026-12-30"],
            raw_bars=[_bar("2026-12-28", "09:31", 99, 99, 95, 95.5), _bar("2026-12-28", "09:32", 94, 95, 93, 94.5)],
            daily_limits={"2026-12-28": {"limit_up": "110", "limit_down": "90"}},
        )
        self.assertEqual(sim["exit_status"], "EXITED_SIM")
        self.assertEqual(sim["exit_price"], Decimal("94.00000000"))

    def test_A10_intrabar_conflict_stop_first_and_ambiguous_flag(self):
        # Bar 1: OHLC 100/105/95/104 hits both old stop 96 and gain2 105 -> MUST trigger STOP_LOSS & flag AMBIGUOUS_INTRABAR.
        sim1 = simulate_exit(
            entry_price="100", board_type="MAINBOARD", trade_date="2026-12-25",
            window_days=["2026-12-28"],
            raw_bars=[_bar("2026-12-28", "09:31", 100, 105, 95, 104), _bar("2026-12-28", "09:32", 103, 104, 102, 103)],
            daily_limits={"2026-12-28": {"limit_up": "110", "limit_down": "90"}},
        )
        self.assertEqual(sim1["trigger_reason"], "STOP_LOSS")
        self.assertIn("AMBIGUOUS_INTRABAR", sim1["flags"])
        self.assertEqual(sim1["exit_price"], Decimal("103.00000000"))

        # Bar 1: OHLC 100/105/99/104 does not break old 96 -> raises line to 103.425 (next bar), flags AMBIGUOUS_INTRABAR.
        sim2 = simulate_exit(
            entry_price="100", board_type="MAINBOARD", trade_date="2026-12-25",
            window_days=["2026-12-28"],
            raw_bars=[_bar("2026-12-28", "09:31", 100, 105, 99, 104), _bar("2026-12-28", "09:32", 103, 103.5, 102, 102.5),
                      _bar("2026-12-28", "09:33", 102, 102.5, 101.5, 102)],
            daily_limits={"2026-12-28": {"limit_up": "110", "limit_down": "90"}},
        )
        self.assertEqual(sim2["trigger_reason"], "TRAILING_STOP_T2")
        self.assertIn("AMBIGUOUS_INTRABAR", sim2["flags"])
        self.assertEqual(sim2["line"], Decimal("103.42500000"))
        self.assertEqual(sim2["exit_price"], Decimal("102.00000000"))

    def test_A14_limit_down_blocked_t2_release_t3_censor_and_unknown_release(self):
        # T+1 locked at limit_down 90 -> T+2 opens at 91 -> EXITED_SIM at 91 on T+2.
        sim_t2 = simulate_exit(
            entry_price="100", board_type="MAINBOARD", trade_date="2026-12-25",
            window_days=["2026-12-28", "2026-12-29", "2026-12-30"],
            raw_bars=[
                _bar("2026-12-28", "09:31", 99, 99, 95, 90),
                _bar("2026-12-28", "15:00", 90, 90, 90, 90),
                _bar("2026-12-29", "09:31", 91, 93, 90, 92),
            ],
            daily_limits={
                "2026-12-28": {"limit_up": "110", "limit_down": "90"},
                "2026-12-29": {"limit_up": "99", "limit_down": "81"},
            },
        )
        self.assertEqual(sim_t2["exit_status"], "EXITED_SIM")
        self.assertEqual(sim_t2["exit_trade_date"], "2026-12-29")
        self.assertEqual(sim_t2["exit_price"], Decimal("91.00000000"))

        # Locked at limit_down through T+3 15:00 -> CENSORED_T3, exit_price & exit_ret_net MUST be None; T+4 ignored.
        sim_censor = simulate_exit(
            entry_price="100", board_type="MAINBOARD", trade_date="2026-12-25",
            window_days=["2026-12-28", "2026-12-29", "2026-12-30", "2026-12-31"],
            raw_bars=[
                _bar("2026-12-28", "09:31", 99, 99, 95, 90),
                _bar("2026-12-28", "15:00", 90, 90, 90, 90),
                _bar("2026-12-29", "15:00", 81, 81, 81, 81),
                _bar("2026-12-30", "15:00", 72.9, 72.9, 72.9, 72.9),
                _bar("2026-12-31", "09:31", 75, 76, 74, 75),  # T+4 must never be accessed.
            ],
            daily_limits={
                "2026-12-28": {"limit_up": "110", "limit_down": "90"},
                "2026-12-29": {"limit_up": "99", "limit_down": "81"},
                "2026-12-30": {"limit_up": "89.1", "limit_down": "72.9"},
                "2026-12-31": {"limit_up": "80.19", "limit_down": "65.61"},
            },
        )
        self.assertEqual(sim_censor["exit_status"], "CENSORED_T3")
        self.assertEqual(sim_censor["blocked_reason"], "EXIT_PENDING_LIMIT_DOWN")
        self.assertIsNone(sim_censor["exit_price"])
        self.assertIsNone(sim_censor["exit_ret_net"])

        # open == limit_down and high > limit_down without tick -> RELEASE_PRICE_UNKNOWN.
        sim_unk = simulate_exit(
            entry_price="100", board_type="MAINBOARD", trade_date="2026-12-25",
            window_days=["2026-12-28"],
            raw_bars=[_bar("2026-12-28", "09:31", 99, 99, 95, 95), _bar("2026-12-28", "09:32", 90, 92, 90, 91)],
            daily_limits={"2026-12-28": {"limit_up": "110", "limit_down": "90"}},
        )
        self.assertEqual(sim_unk["exit_status"], "RELEASE_PRICE_UNKNOWN")
        self.assertIsNone(sim_unk["exit_price"])
        self.assertIsNone(sim_unk["exit_ret_net"])

    def test_A21_time_exit_1450_matches_fixed_control(self):
        sim = simulate_exit(
            entry_price="100", board_type="MAINBOARD", trade_date="2026-12-25",
            window_days=["2026-12-28"],
            raw_bars=[
                _bar("2026-12-28", "10:00", 100, 101, 99, 100.5),
                _bar("2026-12-28", "14:50", 100.5, 101, 100, 100.8),
                _bar("2026-12-28", "14:51", 100.9, 101.2, 100.7, 101.0),
            ],
            daily_limits={"2026-12-28": {"limit_up": "110", "limit_down": "90"}},
        )
        self.assertEqual(sim["trigger_reason"], "TIME_EXIT")
        self.assertEqual(sim["exit_price"], Decimal("100.90000000"))
        self.assertEqual(sim["time_exit_control"]["exit_price"], str(sim["exit_price"]))


if __name__ == "__main__":
    unittest.main()
