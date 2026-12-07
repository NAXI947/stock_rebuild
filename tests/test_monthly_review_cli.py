from datetime import date, datetime
from pathlib import Path
from types import SimpleNamespace
import sqlite3
import unittest
from unittest.mock import patch

from tools import monthly_review as app


class ReviewSchedule(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.db.execute("CREATE TABLE review_tasks(task TEXT PRIMARY KEY,stamp TEXT NOT NULL)")
        self.addCleanup(self.db.close)

    def test_close_and_late_auction_honour_calendar(self):
        at = datetime(2026, 11, 30, 15, 0, tzinfo=app.SH)
        self.assertEqual(app.routine(at, True, self.db), "quotes")
        self.assertEqual(app.routine(at.replace(minute=9), True, self.db), "quotes")
        self.assertIsNone(app.routine(at, False, self.db))
        self.assertIsNone(app.routine(at.replace(hour=12), True, self.db))
        close = at.replace(hour=16, minute=15)
        self.assertEqual(app.routine(close, True, self.db), "close")
        app.record(self.db, "run_close", "2026-11-30")
        self.assertIsNone(app.routine(close, True, self.db))
        self.assertEqual(app.routine(close.replace(hour=19), True, self.db), "evening")

    def test_calendar_month_and_catchup_after_downtime(self):
        args = SimpleNamespace(namespace="baseline", data=Path("unused"))
        now = datetime(2027, 1, 1, 8, tzinfo=app.SH)
        self.assertEqual(app.routine(now, False, self.db), "catchup")
        with patch.object(app,"export_month",return_value={}) as export, patch.object(app,"emit"):
            app.archive(None, self.db, args, now)
            self.assertEqual([c.args[4] for c in export.call_args_list], ["2026-11","2026-12","2027-01"])
            self.assertTrue(all(c.kwargs["start"] == date(2026,11,30) for c in export.call_args_list))
        self.assertEqual(app.task_value(self.db, "last_final_month"), "2026-12")
        self.assertIsNone(app.routine(now, False, self.db))

    def test_failed_month_is_retried(self):
        args = SimpleNamespace(namespace="baseline", data=Path("unused"))
        now = datetime(2027, 1, 1, 8, tzinfo=app.SH)
        with patch.object(app,"export_month",side_effect=[{},OSError()]), patch.object(app,"emit"):
            with self.assertRaises(OSError):
                app.archive(None,self.db,args,now)
        self.assertEqual(app.task_value(self.db,"last_final_month"),"2026-11")

    def test_error_message_never_returns_connection_details(self):
        self.assertEqual(app.error_code(RuntimeError("sensitive detail")), "RuntimeError")
