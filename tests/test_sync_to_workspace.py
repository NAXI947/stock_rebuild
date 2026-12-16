"""Tests for the host relay time padding and close-snapshot backfill, and the 5-digit time padding
in the local uploader and the QMT read-only model."""
import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from qmt_bridge import sync_to_workspace as relay
from qmt_bridge import qmt_position_readonly_model as model
from tools import qmt_pos_sftp_sync as uploader

ROOT = Path(__file__).resolve().parent.parent


class NormalizeDealTimesTests(unittest.TestCase):
    def test_pads_five_digit_times_and_keeps_other_fields(self):
        deals = [dict(id="1", time="93009", day="20261209"), dict(id="2", time="110445"),
                 dict(id="3", time="", at="2026-12-09T09:30:09+08:00"), "junk"]
        out = relay.normalize_deal_times(deals)
        self.assertEqual(out[0], dict(id="1", time="093009", day="20261209"))
        self.assertEqual(out[1]["time"], "110445")
        self.assertEqual(out[2]["at"], "2026-12-09T09:30:09+08:00")
        self.assertEqual(out[3], "junk")
        self.assertEqual(deals[0]["time"], "93009")  # input not mutated


class BackfillCloseTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        for name, deals in (("2026-12-08.json", []), ("2026-12-09.json", [dict(id="1", time="93009")]),
                            ("2026-12-10.json", [dict(id="2", time="93807")])):
            (self.dir / name).write_text(json.dumps(dict(snapshot_at="2026-12-09T15:00:00+08:00", deals=deals)),
                                         encoding="utf-8")

    def tearDown(self):
        self.tmp.cleanup()

    def test_replays_only_snapshots_with_deals_in_order(self):
        calls = []

        def fake_push(path, url, token, allowed):
            calls.append(path.name)
            return 200, "{}"
        with mock.patch.object(relay, "push_once", fake_push):
            self.assertTrue(relay.backfill_close_snapshots(self.dir, "u", "t", ["x"], max_days=7))
        self.assertEqual(calls, ["2026-12-09.json", "2026-12-10.json"])

    def test_failure_returns_false_and_disabled_returns_true(self):
        with mock.patch.object(relay, "push_once", lambda *a: (400, "{}")):
            self.assertFalse(relay.backfill_close_snapshots(self.dir, "u", "t", ["x"]))
        self.assertTrue(relay.backfill_close_snapshots(self.dir, "u", "t", ["x"], max_days=0))
        self.assertTrue(relay.backfill_close_snapshots(self.dir / "missing", "u", "t", ["x"]))

    def test_legacy_ledger_preserves_admission(self):
        path = self.dir / "legacy.sqlite"
        db = sqlite3.connect(path)
        db.executescript("CREATE TABLE live_cycle(symbol); INSERT INTO live_cycle VALUES('159207.SZ');")
        db.close()
        self.assertEqual(relay.live_context(path), (["159207.SZ"], {}))

    def test_read_only_follow_context(self):
        path = self.dir / "live.sqlite"
        db = sqlite3.connect(path)
        db.executescript("""
            CREATE TABLE live_cycle(symbol,cycle_key,k,owned);
            CREATE TABLE parent(cycle_key,is_final);
            INSERT INTO live_cycle VALUES ('159207.SZ','old','2',0),
                ('159207.SZ','held','1.5284058',14300),('515880.SH','pending','0.75',0),
                ('512480.SH','closed','1.3',0);
            INSERT INTO parent VALUES ('old',1),('pending',0);
        """)
        db.close()
        symbols, cycles = relay.live_context(path)
        self.assertEqual(symbols, ["159207.SZ","512480.SH","515880.SH"])
        self.assertEqual(cycles, {"held": dict(etf="159207.SZ", k="1.5284058"),
                                  "pending": dict(etf="515880.SH", k="0.75")})

    def test_push_once_pads_time(self):
        sent = {}

        class Resp:
            status = 200

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self):
                return b"{}"

        def fake_urlopen(req, timeout=0):
            sent["body"] = json.loads(req.data.decode("utf-8"))
            return Resp()
        with mock.patch.object(relay.request, "urlopen", fake_urlopen):
            cycles = {"current": dict(etf="515880.SH", k="0.75")}
            code, _ = relay.push_once(self.dir / "2026-12-09.json", "http://x", "t", ["515880.SH"],
                                      follow_cycles=cycles)
        self.assertEqual(sent["body"]["follow_cycles"], cycles)
        self.assertEqual(code, 200)
        self.assertEqual(sent["body"]["deals"][0]["time"], "093009")
        self.assertTrue(sent["body"]["sync_actual_trades"])
        self.assertNotIn("skipped_cycles", sent["body"])
        with mock.patch.object(relay.request, "urlopen", fake_urlopen):
            skipped = {"v22:159613.SZ:2026-12-16": dict(etf="159613.SZ", reason="SKIP_INTRADAY_SYS_RISK",
                                                        skipped_at="2026-12-16T14:38:48+08:00", capital="75411.10")}
            relay.push_once(self.dir / "2026-12-09.json", "http://x", "t", ["515880.SH"], skipped_cycles=skipped)
            self.assertEqual(sent["body"]["skipped_cycles"], skipped)
            relay.push_once(self.dir / "2026-12-09.json", "http://x", "t", ["515880.SH"], skipped_cycles={})
            self.assertNotIn("skipped_cycles", sent["body"])

    def test_skipped_cycles_carry_the_capital_of_the_day_the_cycle_opened(self):
        path = self.dir / "skipped.sqlite"
        db = sqlite3.connect(path)
        db.executescript("""
            CREATE TABLE skipped_cycle(cycle_key text primary key, symbol text, reason text, created_at text);
            CREATE TABLE meta(k text primary key, v text);
            INSERT INTO skipped_cycle VALUES
                ('v22:159613.SZ:2026-12-16','159613.SZ','SKIP_INTRADAY_SYS_RISK','2026-12-16T14:38:48.909472+08:00'),
                ('v22:512480.SH:2026-12-10','512480.SH','SKIP_INTRADAY_SYS_RISK','2026-12-11T09:31:00+08:00'),
                ('v22:515880.SH:2026-12-09','515880.SH','SKIP_INTRADAY_SYS_RISK','2026-12-09T14:40:00+08:00');
            INSERT INTO meta VALUES
                ('basis:2026-12-16','{"day":"2026-12-16","ok":true,"capital":"75411.10"}'),
                ('basis:2026-12-10','{"day":"2026-12-10","ok":false,"capital":"76480.01"}'),
                ('basis:2026-12-11','{"day":"2026-12-11","ok":true,"capital":"75525.86"}');
        """)
        db.close()
        skipped = relay.skipped_context(path)
        self.assertEqual(list(skipped), ["v22:159613.SZ:2026-12-16", "v22:512480.SH:2026-12-10", "v22:515880.SH:2026-12-09"])
        self.assertEqual(skipped["v22:159613.SZ:2026-12-16"],
                         dict(etf="159613.SZ", reason="SKIP_INTRADAY_SYS_RISK",
                              skipped_at="2026-12-16T14:38:48.909472+08:00", capital="75411.10"))
        # Recorded a day late: the capital is that of the day the cycle opened, and an unusable basis gives none.
        self.assertIsNone(skipped["v22:512480.SH:2026-12-10"]["capital"])
        self.assertIsNone(skipped["v22:515880.SH:2026-12-09"]["capital"])
        legacy = self.dir / "legacy-skip.sqlite"
        db = sqlite3.connect(legacy)
        db.executescript("CREATE TABLE live_cycle(symbol);")
        db.close()
        self.assertEqual(relay.skipped_context(legacy), {})
        self.assertEqual(relay.skipped_context(self.dir / "missing.sqlite"), {})

    def test_an_api_without_the_field_still_receives_positions(self):
        snapshot, token = self.dir / "2026-12-09.json", self.dir / "token"
        token.write_text("t" * 32, encoding="utf-8")
        skipped = {"v22:159613.SZ:2026-12-16": dict(etf="159613.SZ", reason="SKIP_INTRADAY_SYS_RISK",
                                                    skipped_at="2026-12-16T14:38:48+08:00", capital="75411.10")}
        argv = ["relay", "--snapshot", str(snapshot), "--token-file", str(token), "--live-ledger", "unused",
                "--backfill-close-days", "0", "--once"]
        for replies, sent in (([(400, "{}"), (200, "{}")], [skipped, None]), ([(200, "{}")], [skipped]),
                              ([(400, "{}"), (400, "{}")], [skipped, None])):
            calls = []

            def fake_push(path, url, token_text, symbols, *, follow_cycles=None, skipped_cycles=None):
                calls.append(skipped_cycles)
                return replies[len(calls) - 1]
            with mock.patch.object(relay, "push_once", fake_push), \
                 mock.patch.object(relay, "live_context", lambda path: ([], {})), \
                 mock.patch.object(relay, "skipped_context", lambda path: skipped), \
                 mock.patch("sys.argv", argv), mock.patch("builtins.print"):
                relay.main()
            self.assertEqual(calls, sent)


class UploaderAndModelTests(unittest.TestCase):
    def test_uploader_pads_deal_time(self):
        frame = dict(deals=[dict(id="1", time="93807"), dict(id="2", time="110445")], statuses={})
        doc = uploader.build_bridge_snapshot(frame, environment="prod", bridge_mode="live", account_alias="a")
        self.assertEqual([d["time"] for d in doc["deals"]], ["093807", "110445"])

    def test_model_pad_time_and_ascii_only(self):
        self.assertEqual(model._pad_time("93807"), "093807")
        self.assertEqual(model._pad_time("110445"), "110445")
        self.assertEqual(model._pad_time(None), "")
        raw = (ROOT / "qmt_bridge" / "qmt_position_readonly_model.py").read_bytes()
        self.assertTrue(all(b < 128 for b in raw))


if __name__ == "__main__":
    unittest.main()
