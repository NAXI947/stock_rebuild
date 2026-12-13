from contextlib import redirect_stdout
from copy import deepcopy
from datetime import datetime
from io import StringIO
import json
import unittest
from unittest.mock import MagicMock, patch

from modules.strategy_hermes.simulator import CHINA
from tools.clean_reference_pending import reconcile_reference_state
from tools.reference_pending_container_script import container_script


class CleanReferencePendingTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 13, 12, 0, tzinfo=CHINA)
        self.mapping = {
            "version": "maintained-orig",
            "products": {
                "159995.SZ": {
                    "index_code": "980017.SZ",
                    "list_status": "L",
                    "rule": {"verified": True},
                    "stats": {"aum_verified": True, "aum_as_of": "2026-12-10"},
                },
                "511220.SH": {
                    "index_code": "H00140.CSI",
                    "list_status": "L",
                    "rule": {"verified": False, "reason": "NAME_EXCLUDED:债"},
                },
            },
            "weights": {
                "980017.SZ": {
                    "as_of_date": "2026-11-28",
                    "complete": False,
                    "completeness_basis": "SOURCE_WEIGHTS_UNVERIFIED",
                    "source_batches": ["batch-980017"],
                    "rows": [
                        {"code": "002371.SZ", "weight": "0.60"},
                        {"code": "688981.SH", "weight": "0.40"},
                    ],
                },
                "399266.SZ": {
                    "as_of_date": "2026-11-28",
                    "complete": False,
                    "completeness_basis": "SOURCE_WEIGHTS_UNVERIFIED",
                    "source_batches": ["batch-399266"],
                    "rows": [{"code": "300750.SZ", "weight": "0.70"}],
                },
            },
            "reference_maintenance": {
                "version": "reference-cadence-v2",
                "checks": {},
                "pending": {
                    "aum:2026-12-01": {"attempts": 4, "error_kind": "FIELD_MISMATCH"},
                    "aum:2026-12-10": {"attempts": 1, "error_kind": "NOT_PUBLISHED"},
                    "weights:H00140.CSI": {"attempts": 4, "error_kind": "SOURCE_FAILURE"},
                    "weights:980017.SZ": {"attempts": 3, "error_kind": "FIELD_MISMATCH"},
                    "weights:399266.SZ": {"attempts": 4, "error_kind": "FIELD_MISMATCH"},
                    "members:kaipanla:801909": {"attempts": 4, "error_kind": "INVALID_IDENTITY"},
                },
            },
        }

    def test_dry_run_and_publish_reconcile_stale_pending_and_full_sum_weights(self):
        ledger = MagicMock()
        with patch("tools.clean_reference_pending.live_mapping", return_value=deepcopy(self.mapping)), \
             patch("tools.clean_reference_pending.publish_mapping") as publish:
            dry = reconcile_reference_state(ledger, "unused.json", self.now, dry_run=True)
            publish.assert_not_called()
            self.assertEqual(dry["status"], "DRY_OK")
            self.assertEqual(dry["removed_stale_aum"], ["aum:2026-12-01"])
            self.assertEqual(dry["removed_non_admitted_weights"], ["weights:H00140.CSI"])
            self.assertEqual(dry["promoted_complete_weights"], ["980017.SZ"])
            self.assertEqual(dry["remaining_pending_count"], 3)
            self.assertEqual(dry["remaining_high_count"], 2)

            pub = reconcile_reference_state(ledger, "unused.json", self.now, dry_run=False)
            publish.assert_called_once()
            self.assertEqual(pub["status"], "PUBLISHED")
            self.assertEqual(pub["mapping_version"], dry["mapping_version"])
            updated = publish.call_args.args[1]
            self.assertTrue(updated["weights"]["980017.SZ"]["complete"])
            self.assertEqual(updated["weights"]["980017.SZ"]["completeness_basis"], "TUSHARE_INDEX_WEIGHT")
            self.assertEqual(updated["weights"]["980017.SZ"]["absolute_weight_proof"]["evidence"], "COMPLETE_SOURCE_SET")
            self.assertFalse(updated["weights"]["399266.SZ"]["complete"])
            self.assertNotIn("aum:2026-12-01", updated["reference_maintenance"]["pending"])
            self.assertIn("aum:2026-12-10", updated["reference_maintenance"]["pending"])
            self.assertNotIn("weights:H00140.CSI", updated["reference_maintenance"]["pending"])
            self.assertNotIn("weights:980017.SZ", updated["reference_maintenance"]["pending"])

    def test_container_script_runs_without_unmanaged_tempfiles(self):
        script = container_script()
        settings = MagicMock(env="production")
        with patch.dict("os.environ", {"CLEAN_MODE": "DRY"}), \
             patch("modules.strategy_hermes.stage2.settings.Settings.from_values", return_value=settings), \
             patch("modules.strategy_hermes.stage2.postgres.PostgresLedger") as ledger, \
             patch("modules.strategy_hermes.stage2.maintenance_store.live_mapping", return_value=deepcopy(self.mapping)), \
             patch("modules.strategy_hermes.stage2.maintenance_store.publish_mapping") as publish, \
             patch("tempfile.NamedTemporaryFile", side_effect=AssertionError("unmanaged temporary file")), \
             redirect_stdout(StringIO()) as out:
            ledger.return_value.ns = "stock-v4:prod:baseline"
            exec(compile(script, "container_script", "exec"), {"__name__": "container"})
            publish.assert_not_called()
        res = json.loads(out.getvalue())
        self.assertEqual(res["status"], "DRY_OK")
        self.assertEqual(res["promoted_complete_weights"], ["980017.SZ"])


if __name__ == "__main__":
    unittest.main()
