"""Keep the latest committed Monday report available as a review copy."""
from datetime import datetime, timedelta
from io import BytesIO
import json
import logging
import os

import psycopg
from shared_kernel.temp_manager import BudgetError

from .ledger import encode
from .simulator import CHINA

LOG = logging.getLogger(__name__)
DIRECTORY = "reports"
FILENAME = "latest-report.json"
HEADER = b'{"metadata":\n'
INTERVAL = 5 * 60


def _metadata(manager):
    path = manager.root / "worker" / DIRECTORY / FILENAME
    try:
        with path.open("rb") as file:
            if file.readline(len(HEADER)) != HEADER:
                raise ValueError("invalid report snapshot header")
            line = file.readline(4096)
            if not line.endswith(b",\n"):
                raise ValueError("invalid report snapshot metadata")
            metadata = json.loads(line[:-2])
            if not isinstance(metadata, dict):
                raise ValueError("invalid report snapshot metadata")
            return metadata
    except FileNotFoundError:
        return {}


def status(manager):
    if manager is None:
        return None
    directory = os.environ.get("APP_REPORT_HOST_DIR") or str(manager.root / "worker" / DIRECTORY)
    try:
        metadata = _metadata(manager)
        return dict(directory=directory, filename=FILENAME, report_at=metadata.get("report_at"),
                    report_id=metadata.get("report_id"), saved_at=metadata.get("saved_at"))
    except (OSError, ValueError) as exc:
        LOG.warning("Weekly report snapshot metadata unavailable: %s", type(exc).__name__)
        return dict(directory=directory, filename=FILENAME, error="SNAPSHOT_UNAVAILABLE")


def save_due_report(ledger, manager, now):
    monday = now.replace(hour=16, minute=0, second=0, microsecond=0) - timedelta(days=now.weekday())
    if now < monday:
        return
    week = monday.date().isoformat()
    metadata = _metadata(manager)
    if metadata.get("week") == week and metadata.get("namespace") == ledger.ns:
        return
    with ledger._connect() as conn:
        row = conn.execute(
            """SELECT id, at, payload FROM events
               WHERE ns=%s AND kind='report' AND at<=%s
               ORDER BY at DESC,id DESC LIMIT 1""",
            (ledger.ns, now.isoformat(timespec="microseconds")),
        ).fetchone()
    if row is None:
        return
    report_id, report_at, payload = row
    metadata = encode(dict(week=week, report_id=report_id, report_at=report_at,
                           saved_at=now.isoformat(timespec="seconds"), namespace=ledger.ns)).encode()
    content = HEADER + metadata + b',\n"report":' + payload.encode() + b'}\n'
    manager.replace_worker_snapshot(DIRECTORY, FILENAME, BytesIO(content))
    LOG.info("Saved weekly report snapshot %s (%s)", report_id, report_at)


class WeeklyReport:
    def __init__(self, ledger, manager):
        self.ledger = ledger
        self.manager = manager
        self.due = 0

    def tick(self, tick):
        if tick < self.due:
            return
        self.due = tick + INTERVAL
        try:
            save_due_report(self.ledger, self.manager, datetime.now(CHINA))
        except (psycopg.Error, OSError, ValueError, BudgetError) as exc:
            LOG.warning("Weekly report snapshot failed: %s", type(exc).__name__)
