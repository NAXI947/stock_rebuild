"""Lightweight 10-stage publish timing tracker (D0) with zero trading side effects.

Uses ``time.monotonic`` and ``time.process_time`` for in-process spans, reporting
both inclusive (``total``) and exclusive (``self``) durations so nested stages such
as ``account_apply`` inside ``ledger_transaction`` are never double-counted.
"""
from contextlib import contextmanager
from time import monotonic, process_time

TOP_LEVEL_STAGES = (
    "submit_validate",
    "queue_wait",
    "job_load",
    "materialize",
    "recommendations",
    "publish_metadata",
    "ledger_transaction",
    "publish_ack",
)


class PublishTimer:
    def __init__(self, *, run_id=None, slot=None, trade_date=None, ns=None, attempt=1):
        self.meta = dict(ns=ns, run_id=run_id, trade_date=trade_date, slot=slot, attempt=attempt)
        self.stages = {}
        self.sub = {}
        self.counts = {}
        self.delivery = {}
        self._stack = []
        self._wall0 = monotonic()
        self._cpu0 = process_time()

    @contextmanager
    def span(self, name, *, parent=None):
        t0 = monotonic()
        c0 = process_time()
        entry = {"name": name, "parent": parent, "child_wall": 0.0}
        self._stack.append(entry)
        try:
            yield
        finally:
            dt = max(0.0, monotonic() - t0)
            dc = max(0.0, process_time() - c0)
            self._stack.pop()
            if self._stack:
                self._stack[-1]["child_wall"] += dt
            rec = self.stages.get(name)
            if rec is None:
                self.stages[name] = {
                    "parent": parent,
                    "total": dt,
                    "self": max(0.0, dt - entry["child_wall"]),
                    "cpu": dc,
                    "calls": 1,
                }
            else:
                rec["total"] += dt
                rec["self"] += max(0.0, dt - entry["child_wall"])
                rec["cpu"] += dc
                rec["calls"] += 1

    def record_stage(self, name, seconds, *, parent=None, cpu=None, calls=1):
        dt = max(0.0, float(seconds))
        self.stages[name] = {
            "parent": parent,
            "total": dt,
            "self": dt,
            "cpu": max(0.0, float(cpu)) if cpu is not None else None,
            "calls": int(calls),
        }

    def add_sub(self, stage, key, value):
        bucket = self.sub.setdefault(stage, {})
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            bucket[key] = bucket.get(key, 0) + value
        else:
            bucket[key] = value

    def count(self, key, value):
        self.counts[key] = value

    def summary(self, *, submit_to_published_seconds=None, report_id=None, state=None,
                error_type=None, code_version=None, mapping_version=None,
                include_worker_wall=True):
        worker_wall = max(0.0, monotonic() - self._wall0) if include_worker_wall else None
        worker_cpu = max(0.0, process_time() - self._cpu0)
        rounded_stages = {}
        for name, rec in self.stages.items():
            rounded_stages[name] = {
                "parent": rec["parent"],
                "total": round(rec["total"], 4),
                "self": round(rec["self"], 4),
                "cpu": round(rec["cpu"], 4) if rec["cpu"] is not None else None,
                "calls": rec["calls"],
            }
        # Only top-level non-overlapping stages enter the critical-path sum.
        top_sum = sum(
            self.stages[name]["total"]
            for name in TOP_LEVEL_STAGES
            if name in self.stages and self.stages[name]["parent"] is None
        )
        rounded_sub = {}
        for stage, items in self.sub.items():
            rounded_sub[stage] = {
                k: round(v, 4) if isinstance(v, float) else v for k, v in items.items()
            }
        unclassified = None
        if submit_to_published_seconds is not None:
            unclassified = round(max(0.0, float(submit_to_published_seconds) - top_sum), 4)
        return {
            "schema": "publish-seconds-v1",
            "ns": self.meta["ns"],
            "run_id": self.meta["run_id"],
            "trade_date": self.meta["trade_date"],
            "slot": self.meta["slot"],
            "attempt": self.meta["attempt"],
            "report_id": report_id,
            "state": state,
            "error_type": error_type,
            "code_version": code_version,
            "mapping_version": mapping_version,
            "submit_to_published_seconds": (
                round(float(submit_to_published_seconds), 4)
                if submit_to_published_seconds is not None else None
            ),
            "critical_path_seconds": round(top_sum, 4),
            "unclassified_seconds": unclassified,
            "worker_wall_seconds": round(worker_wall, 4) if worker_wall is not None else None,
            "cpu_process_seconds": round(worker_cpu, 4),
            "stages": rounded_stages,
            "sub": rounded_sub,
            "counts": dict(self.counts),
            "delivery": dict(self.delivery),
        }
