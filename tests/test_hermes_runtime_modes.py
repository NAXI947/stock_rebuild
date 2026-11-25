"""Operator errors stop the normal worker before it connects to storage."""
from contextlib import redirect_stderr
from io import StringIO
import os
from unittest import TestCase
from unittest.mock import patch

from modules.strategy_hermes import runtime


class RuntimeModes(TestCase):
    def test_missing_and_retired_modes_fail_before_connecting(self):
        modes = dict(MODEL_EVALUATION_RULE="v2.2", REGIME_MODE="DUAL",
                     ETF_REPRESENTATIVENESS_MODE="V3_ENFORCE", HERMES_TRIGGER_MODE="octop")
        base = dict(APP_ENV="test", DATABASE_URL="postgresql://127.0.0.1:54320/stock_v4_test",
                    REDIS_URL="redis://127.0.0.1:63794/1", REDIS_KEY_PREFIX="stock-v4:test:",
                    AUTO_RUN_NAMESPACE="stock-v4:test:baseline")
        retired = dict(MODEL_EVALUATION_RULE=("v1", "v2", "v2.1"), REGIME_MODE=("SINGLE",),
                       ETF_REPRESENTATIVENESS_MODE=("V2", "V3_SHADOW"), HERMES_TRIGGER_MODE=("internal",))
        for key, invalid_values in retired.items():
            for value in (None, *invalid_values):
                env = base | modes
                if value is None:
                    del env[key]
                else:
                    env[key] = value
                with self.subTest(key=key, value=value), patch.dict(os.environ, env, clear=True), \
                     patch.object(runtime, "PostgresLedger") as ledger, redirect_stderr(StringIO()) as errors:
                    self.assertEqual(runtime.main(["worker"]), 1)
                    self.assertIn(key, errors.getvalue())
                    ledger.assert_not_called()
