"""Per-session job accounting, separate from the lifetime of a page or a cursor."""

from __future__ import annotations

import threading
from dataclasses import dataclass
from typing import Any

from ..reactive.trace import Work


@dataclass(frozen=True)
class JobStats:
    identity: tuple[str, str, str] | None
    bytes_processed: int | None
    bytes_billed: int | None
    slot_millis: int | None

    @classmethod
    def read(cls, job: Any) -> JobStats:
        name = getattr(job, "job_id", None)
        identity = (getattr(job, "project", ""), getattr(job, "location", ""), name) if name else None
        return cls(identity, getattr(job, "total_bytes_processed", None),
                   getattr(job, "total_bytes_billed", None), getattr(job, "slot_millis", None))


class BigQueryUsage:
    """Only totals leave the process. Missing measurements are never zeroes."""

    def __init__(self, work: Work):
        self._work = work
        self._lock = threading.Lock()
        self._seen: set[tuple[str, str, str]] = set()
        self._counts = {"load": 0, "search": 0, "sort": 0, "search_sort": 0, "reuse": 0}
        self._totals = {"bytes_processed": 0, "bytes_billed": 0, "slot_millis": 0}
        self._missing = dict.fromkeys(self._totals, 0)

    def reused(self) -> None:
        with self._lock:
            self._counts["reuse"] += 1

    def add(self, job: JobStats, operation: str) -> None:
        with self._lock:
            if job.identity:
                if job.identity in self._seen:
                    return
                self._seen.add(job.identity)
            self._counts[operation] += 1
            for key in self._totals:
                value = getattr(job, key)
                if value is None:
                    self._missing[key] += 1
                else:
                    self._totals[key] += value
            # Initial query counts are already charged by the reactive flight.
            # Only the session runner mutates Work; variants live in this ledger.
            if operation == "load":
                self._work.bytes_processed += job.bytes_processed or 0
                self._work.bytes_billed += job.bytes_billed or 0

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            jobs = sum(self._counts.values()) - self._counts["reuse"]
            totals = {k: v if self._missing[k] < jobs else None for k, v in self._totals.items()}
            ms = totals["slot_millis"]
            return {**self._counts, **totals, "jobs": jobs, "missing": self._missing.copy(),
                    "slot_hours": None if ms is None else ms / 3_600_000}
