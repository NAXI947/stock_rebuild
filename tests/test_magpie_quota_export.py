"""Unit tests for sanitized Magpie 5-hour quota exporter."""
from datetime import datetime, timezone
import json
import unittest

from tools.export_magpie_quota import build_quota_snapshot


class MagpieQuotaExportTests(unittest.TestCase):
    def test_converts_percent_to_ratio_picks_active_pool_and_redacts_identity(self):
        now = datetime(2027, 1, 1, 6, 40, tzinfo=timezone.utc)
        quotas = {
            "commandcode-plan/api key …old1": {
                "at": "2026-12-22T09:24:51Z",
                "quota": {"windows": [{"name": "5 hours", "used": 27.91, "resetsAt": "2026-12-22T13:45:37Z"}], "readAt": "2026-12-22T09:24:51Z"},
            },
            "commandcode-plan/api key …act1": {
                "at": "2027-01-01T06:30:01Z",
                "quota": {"windows": [{"name": "5 hours", "used": 0.031883, "resetsAt": "2027-01-01T10:58:04Z"}], "readAt": "2027-01-01T06:30:01Z"},
            },
            "commandcode-plan/api key …act2": {
                "at": "2027-01-01T06:30:02Z",
                "quota": {"windows": [{"name": "5 hours", "used": 1.5, "resetsAt": "2027-01-01T10:58:04Z"}], "readAt": "2027-01-01T06:30:02Z"},
            },
            "other-provider/secret-user": {
                "at": "2027-01-01T06:35:00Z",
                "quota": {"windows": [{"name": "5 hours", "used": 99.0}]},
            },
        }
        served = {
            "commandcode-plan@api key …act1": "2027-01-01T06:30:06Z",
            "commandcode-plan@api key …act2": "2027-01-01T05:00:00Z",
            "commandcode-plan@api key …old1": "2026-12-22T09:00:00Z",
        }
        snap = build_quota_snapshot(quotas, served, now=now)
        self.assertEqual(snap["rolling_5h_ratio"], 0.000319)
        self.assertEqual(snap["used_percent"], 0.0319)
        self.assertEqual(snap["max_used_percent"], 1.5)
        self.assertEqual(snap["active_keys_count"], 2)
        self.assertEqual(snap["source_read_at"], "2027-01-01T06:30:01+00:00")
        self.assertEqual(snap["last_served_at"], "2027-01-01T06:30:06+00:00")
        blob = json.dumps(snap, ensure_ascii=False)
        for leak in ("act1", "act2", "old1", "secret-user", "api key"):
            self.assertNotIn(leak, blob)

    def test_prefers_non_lagging_active_key_and_exposes_its_timestamps(self):
        now = datetime(2027, 1, 1, 7, 0, tzinfo=timezone.utc)
        quotas = {
            "commandcode-plan/api key …lag": {
                "at": "2027-01-01T06:00:00Z",
                "quota": {"windows": [{"name": "5 hours", "used": 1.0, "resetsAt": "2027-01-01T10:00:00Z"}], "readAt": "2027-01-01T06:00:00Z"},
            },
            "commandcode-plan/api key …ok": {
                "at": "2027-01-01T06:58:00Z",
                "quota": {"windows": [{"name": "5 hours", "used": 12.0, "resetsAt": "2027-01-01T10:00:00Z"}], "readAt": "2027-01-01T06:58:00Z"},
            },
        }
        served = {
            "commandcode-plan@api key …lag": "2027-01-01T06:50:00Z",
            "commandcode-plan@api key …ok": "2027-01-01T06:58:05Z",
        }
        snap = build_quota_snapshot(quotas, served, now=now)
        self.assertEqual(snap["rolling_5h_ratio"], 0.12)
        self.assertEqual(snap["source_read_at"], "2027-01-01T06:58:00+00:00")
        self.assertEqual(snap["last_served_at"], "2027-01-01T06:58:05+00:00")

    def test_missing_provider_window_raises(self):
        with self.assertRaises(ValueError):
            build_quota_snapshot({"deepseek/bal": {"quota": {"windows": []}}}, {})


if __name__ == "__main__":
    unittest.main()
