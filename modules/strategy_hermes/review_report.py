"""Save the latest committed report as a review copy when an operator asks for it."""
from datetime import datetime
from io import BytesIO
import json
import logging
import os
from uuid import uuid4

import psycopg
from shared_kernel.temp_manager import BudgetError

from .ledger import encode
from .simulator import CHINA

LOG = logging.getLogger(__name__)
DIRECTORY = "reports"
FILENAME = "latest-report.json"
HEADER = b'{"metadata":\n'
DATASET = "review_report_request"
ACTIVE = ("PENDING", "RUNNING")
POLL = 5


class NoReport(LookupError):
    pass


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


def _document(raw):
    value = json.loads(raw) if isinstance(raw, (str, bytes, bytearray)) else raw
    return value if isinstance(value, dict) else None


def _load_request(conn, ns, *, lock=False):
    row = conn.execute(
        "SELECT body FROM snapshot_state WHERE ns=%s AND dataset=%s" + (" FOR UPDATE" if lock else ""),
        (ns, DATASET),
    ).fetchone()
    return _document(row[0]) if row else None


def _store_request(conn, ns, body, now):
    conn.execute(
        """INSERT INTO snapshot_state(ns,dataset,observed_at,revision,body) VALUES (%s,%s,%s,0,%s)
           ON CONFLICT (ns,dataset) DO UPDATE SET observed_at=excluded.observed_at,
               revision=snapshot_state.revision+1,body=excluded.body""",
        (ns, DATASET, now, encode(body)),
    )


def read_request(ledger):
    with ledger._connect() as conn:
        return _load_request(conn, ledger.ns)


def status(manager, ledger=None):
    if manager is None:
        return None
    directory = os.environ.get("APP_REPORT_HOST_DIR") or str(manager.root / "worker" / DIRECTORY)
    result = dict(directory=directory, filename=FILENAME, trigger="MANUAL")
    try:
        metadata = _metadata(manager)
        result.update(report_at=metadata.get("report_at"), report_id=metadata.get("report_id"),
                      saved_at=metadata.get("saved_at"))
    except (OSError, ValueError) as exc:
        LOG.warning("Review report snapshot metadata unavailable: %s", type(exc).__name__)
        result["error"] = "SNAPSHOT_UNAVAILABLE"
    if ledger is not None:
        try:
            result["request"] = read_request(ledger)
        except (psycopg.Error, ValueError) as exc:
            LOG.warning("Review report request unavailable: %s", type(exc).__name__)
            result["request"] = None
            result["request_error"] = "REQUEST_UNAVAILABLE"
    return result


def request_report(ledger, now=None):
    """Queue one manual snapshot; a request that is already waiting is reused."""
    now = now or datetime.now(CHINA)
    with ledger._connect() as conn:
        conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))", (ledger.ns + ":" + DATASET,))
        current = _load_request(conn, ledger.ns, lock=True)
        if current and current.get("status") in ACTIVE:
            return current, False
        body = dict(request_id=uuid4().hex, status="PENDING",
                    requested_at=now.isoformat(timespec="seconds"))
        _store_request(conn, ledger.ns, body, now)
    LOG.info("Queued manual review report %s", body["request_id"])
    return body, True


def save_report(ledger, manager, now, request_id=None):
    with ledger._connect() as conn:
        row = conn.execute(
            """SELECT id, at, payload FROM events
               WHERE ns=%s AND kind='report' AND at<=%s
               ORDER BY at DESC,id DESC LIMIT 1""",
            (ledger.ns, now.isoformat(timespec="microseconds")),
        ).fetchone()
    if row is None:
        raise NoReport("NO_REPORT")
    report_id, report_at, payload = row
    if not isinstance(payload, str):
        payload = encode(payload)
    metadata = dict(report_id=report_id, report_at=report_at, saved_at=now.isoformat(timespec="seconds"),
                    namespace=ledger.ns, trigger="MANUAL", request_id=request_id)
    content = HEADER + encode(metadata).encode() + b',\n"report":' + payload.encode() + b'}\n'
    manager.replace_worker_snapshot(DIRECTORY, FILENAME, BytesIO(content))
    LOG.info("Saved review report snapshot %s (%s)", report_id, report_at)
    return metadata


def _finish(ledger, request_id, update, now):
    with ledger._connect() as conn:
        current = _load_request(conn, ledger.ns, lock=True)
        if not current or current.get("request_id") != request_id:
            return None
        body = dict(current, **update)
        _store_request(conn, ledger.ns, body, now)
        return body


def process_request(ledger, manager, now=None):
    """Run the waiting request once. Only the worker writes the snapshot file."""
    clock = (lambda: now) if now else (lambda: datetime.now(CHINA))
    current = read_request(ledger)
    # A RUNNING request left by a stopped worker is retried with the same ID.
    if not current or current.get("status") not in ACTIVE:
        return None
    request_id = current["request_id"]
    started = clock()
    if _finish(ledger, request_id, dict(status="RUNNING", started_at=started.isoformat(timespec="seconds")),
               started) is None:
        return None
    try:
        metadata = save_report(ledger, manager, started, request_id)
    except NoReport:
        update = dict(status="FAILED", error="NO_REPORT")
    except (psycopg.Error, OSError, ValueError, BudgetError) as exc:
        LOG.warning("Review report snapshot failed: %s", type(exc).__name__)
        update = dict(status="FAILED", error=type(exc).__name__)
    else:
        update = dict(status="SAVED", error=None, report_id=metadata["report_id"],
                      report_at=metadata["report_at"])
    finished = clock()
    return _finish(ledger, request_id, dict(update, finished_at=finished.isoformat(timespec="seconds")), finished)


class ReviewReport:
    def __init__(self, ledger, manager):
        self.ledger = ledger
        self.manager = manager
        self.due = 0

    def tick(self, tick):
        if tick < self.due:
            return
        self.due = tick + POLL
        try:
            process_request(self.ledger, self.manager)
        except (psycopg.Error, OSError, ValueError, BudgetError) as exc:
            LOG.warning("Review report request check failed: %s", type(exc).__name__)