"""Exit threshold tables edited in the workbench: validation, reset rules and premarket activation."""
from copy import deepcopy
from datetime import datetime
from decimal import Decimal as D
import unittest

from modules.strategy_hermes import exit_thresholds, ratchet_v22 as exits, risk_v22
from modules.strategy_hermes.simulator import CHINA


def table(changes=None):
    result = exits.normalize_parameters(exits.PARAMETERS)
    for (regime, index, sub), value in (changes or {}).items():
        if sub is None:
            result[regime][index] = value
        else:
            result[regime][index][sub] = value
    return result


def position(**fields):
    pos = exits.open_position("1.000", "2026-11-10", "RANGE_ROTATION", None, ".1")
    pos.update(fields)
    return pos


class Validation(unittest.TestCase):
    def test_code_constants_normalize_to_an_equal_canonical_table(self):
        canonical = exits.normalize_parameters(exits.PARAMETERS)
        self.assertEqual(canonical["RANGE_ROTATION"][0], ["0.9", "0.025", "0.045"])
        self.assertEqual(canonical["BULL_OFFENSE"][0], ["1.0", "0.025", "0.05"])
        self.assertEqual(canonical["BEAR_DEFENSE"][4:], ["0.06", 2, "0.01", 3])
        self.assertTrue(exits.same_parameters(canonical, exits.PARAMETERS))
        self.assertFalse(exits.same_parameters(table({("BEAR_DEFENSE", 0, 1): "0.021"}), exits.PARAMETERS))

    def test_each_bound_names_the_offending_field(self):
        cases = [
            ({("BEAR_DEFENSE", 0, 0): "2.5"}, "PARAMETER_OUT_OF_RANGE:BEAR_DEFENSE.stop.multiple"),
            ({("RANGE_ROTATION", 1, 1): "0.004"}, "PARAMETER_OUT_OF_RANGE:RANGE_ROTATION.arm.floor"),
            ({("BULL_OFFENSE", 2, 2): "0.11"}, "PARAMETER_OUT_OF_RANGE:BULL_OFFENSE.target.cap"),
            ({("BULL_OFFENSE", 3, 1): "0.03", ("BULL_OFFENSE", 3, 2): "0.02"},
             "PARAMETER_CAP_BELOW_FLOOR:BULL_OFFENSE.drawdown"),
            ({("BEAR_DEFENSE", 4, None): "0.25"}, "PARAMETER_OUT_OF_RANGE:BEAR_DEFENSE.high"),
            ({("BEAR_DEFENSE", 5, None): 3}, "PARAMETER_OUT_OF_RANGE:BEAR_DEFENSE.stagnant_days"),
            ({("BEAR_DEFENSE", 7, None): 21}, "PARAMETER_OUT_OF_RANGE:BEAR_DEFENSE.max_days"),
            ({("BEAR_DEFENSE", 6, None): "0.031"}, "PARAMETER_OUT_OF_RANGE:BEAR_DEFENSE.stagnant_return"),
            ({("BEAR_DEFENSE", 0, 1): 0.02}, "PARAMETER_FORMAT:BEAR_DEFENSE.stop.floor"),
            ({("BEAR_DEFENSE", 0, 1): "2e-2"}, "PARAMETER_FORMAT:BEAR_DEFENSE.stop.floor"),
            ({("BEAR_DEFENSE", 5, None): "2"}, "PARAMETER_OUT_OF_RANGE:BEAR_DEFENSE.stagnant_days"),
        ]
        for changes, code in cases:
            with self.subTest(code=code), self.assertRaises(exits.ParameterError) as caught:
                exits.normalize_parameters(table(changes))
            self.assertEqual(caught.exception.code, code)
        broken = table()
        del broken["BULL_OFFENSE"]
        with self.assertRaises(exits.ParameterError):
            exits.normalize_parameters(broken)

    def test_effective_date_waits_for_the_next_premarket_after_the_cutoff(self):
        days = ["2026-12-04", "2026-12-07", "2026-12-08"]
        at = lambda text: datetime.fromisoformat(text).replace(tzinfo=CHINA)
        self.assertEqual(exit_thresholds.effective_date(days, at("2026-12-07T08:54:59")), "2026-12-07")
        self.assertEqual(exit_thresholds.effective_date(days, at("2026-12-07T08:55:00")), "2026-12-08")
        self.assertEqual(exit_thresholds.effective_date(days, at("2026-12-05T20:00:00")), "2026-12-07")
        with self.assertRaises(exit_thresholds.ThresholdError):
            exit_thresholds.effective_date(days, at("2026-12-08T10:00:00"))


class Reset(unittest.TestCase):
    def test_reset_widens_or_narrows_the_hard_stop_unlike_the_daily_reprice(self):
        wide = table({("RANGE_ROTATION", 0, 1): "0.04", ("RANGE_ROTATION", 0, 2): "0.06"})
        pos = position()
        self.assertEqual(D(pos["stop_loss_price"]), D("0.975"))
        daily = deepcopy(pos)
        exits.reprice(daily, "2026-11-11", "RANGE_ROTATION", wide)
        self.assertEqual(D(daily["stop_loss_price"]), D("0.975"))
        exits.apply_parameters(pos, "2026-11-11", "RANGE_ROTATION", wide, 1)
        self.assertEqual((D(pos["stop_loss_price"]), D(pos["lines"]["stop"]), pos["parameters_version"]), (D("0.96"), D("0.04"), 1))
        narrow = table({("RANGE_ROTATION", 0, 1): "0.01"})
        exits.apply_parameters(pos, "2026-11-12", "RANGE_ROTATION", narrow, 2)
        self.assertEqual(D(pos["stop_loss_price"]), D("0.99"))
        self.assertEqual([(row["kind"], row["parameters_version"]) for row in pos["daily"]],
                         [("EXIT_PARAMETERS", 1), ("EXIT_PARAMETERS", 2)])
        self.assertEqual(D(pos["daily"][0]["prices_before"][0]), D("0.975"))

    def test_armed_lines_follow_the_new_table_and_completed_steps_stay_done(self):
        pos = position(peak="1.050", breakeven_price="1.005", trailing_price="1.0236", reduced=True, cancelled_stop=True,
                       stop_loss_price="0.995")
        loose = table({("RANGE_ROTATION", 0, 1): "0.04", ("RANGE_ROTATION", 0, 2): "0.06",
                         ("RANGE_ROTATION", 3, 1): "0.03", ("RANGE_ROTATION", 3, 2): "0.04"})
        exits.apply_parameters(pos, "2026-11-11", "RANGE_ROTATION", loose, 1)
        self.assertEqual(D(pos["stop_loss_price"]), D("0.995"))    # overnight-review floor kept
        self.assertEqual(pos["breakeven_price"], "1.005")          # fixed factor, still armed
        self.assertEqual(D(pos["trailing_price"]), D("1.050") * (1 - D("0.03")))
        self.assertTrue(pos["reduced"])
        self.assertIsNone(position()["trailing_price"])

    def test_wide_limit_and_frozen_revision_positions_use_their_own_atr_basis(self):
        revision = dict(id=exits.FREEZE_REVISION, fallback_atr={r: {"0.10": "0.0350", "0.20": "0.0490"} for r in exits.PARAMETERS})
        pos = exits.open_position("2.000", "2026-11-10", "BULL_OFFENSE", None, ".2", revision=revision)
        exits.apply_parameters(pos, "2026-11-11", "BULL_OFFENSE", table(), 1)
        self.assertEqual(D(pos["lines"]["stop"]), D("0.049"))      # 1.0 x fallback ATR 0.049
        self.assertEqual(D(pos["stop_loss_price"]), D("1.902"))


class Premarket(unittest.TestCase):
    def state(self):
        return dict(regime="RANGE_ROTATION", parameters=exits.PARAMETERS, positions={"512480.SH": position()})

    def event(self, **extra):
        return dict(id="regime:2026-11-11", kind="premarket", at="2026-11-11T09:00:00+08:00",
                    data_at="2026-11-10T15:00:00+08:00", regime="BEAR_DEFENSE", **extra)

    def test_scheduled_table_replaces_the_account_table_and_resets_positions(self):
        state = self.state()
        new = table({("BEAR_DEFENSE", 0, 1): "0.03"})
        change = dict(version=1, parameters=new, sha256="a" * 64)
        risk_v22.premarket(state, self.event(exit_parameters=change))
        pos = state["positions"]["512480.SH"]
        self.assertEqual((state["parameters_version"], state["regime"], pos["regime"]), (1, "BEAR_DEFENSE", "BEAR_DEFENSE"))
        self.assertTrue(exits.same_parameters(state["parameters"], new))
        self.assertEqual(D(pos["stop_loss_price"]), D("0.97"))
        self.assertEqual(state["parameter_history"], [dict(version=1, applied_at="2026-11-11T09:00:00+08:00", sha256="a" * 64)])
        with self.assertRaisesRegex(ValueError, "must increase"):
            risk_v22.premarket(state, dict(self.event(exit_parameters=change), at="2026-11-12T09:00:00+08:00"))

    def test_without_a_change_the_daily_reprice_still_keeps_the_tighter_lines(self):
        state = self.state()
        risk_v22.premarket(state, self.event())
        pos = state["positions"]["512480.SH"]
        self.assertEqual(D(pos["stop_loss_price"]), D("0.98"))
        self.assertNotIn("parameters_version", state)


if __name__ == "__main__":
    unittest.main()