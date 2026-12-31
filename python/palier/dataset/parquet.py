"""Share live file-backed row buffers, never session graphs or arbitrary Python results."""

from __future__ import annotations

import hashlib
import pickle
from collections.abc import Callable
from concurrent.futures import Future
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from threading import Lock
from typing import Any
from weakref import WeakValueDictionary

from ..reactive.trace import Work
from ..row_ids import RowIds
from .selection import ALL, NULL


def _literal(value: Any) -> bool:
    # Do not call application-defined equality, hashing or pickle hooks. An
    # expression/UDF can depend on session data not represented by its repr.
    kind = type(value)
    if kind is tuple:
        return all(_literal(v) for v in value)
    return (
        value is ALL or value is NULL or value is None
        or kind in (bool, int, float, str, bytes, date, Decimal)
        or (kind is datetime and value.tzinfo is None)
    )


def file_revision(path: Path) -> tuple[int, ...]:
    stat = path.stat()
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


def source_revision(path: Path) -> tuple[int, ...] | None:
    try:
        return file_revision(path)
    except (OSError, ValueError):
        return None


class ParquetPool:
    """One flight per live materialization, within a single compiled program."""

    def __init__(self) -> None:
        self._lock = Lock()
        # A Dataset keeps its ticket only while its frame is live. No extra
        # LRU copy of a large or private projection survives the last reader.
        self._live: WeakValueDictionary[tuple[Any, ...], Future[Any]] = WeakValueDictionary()
        self._keys: WeakValueDictionary[tuple[str, str], RowIds] = WeakValueDictionary()

    def row_ids(self, ref: str, name: str, column: Any) -> RowIds:
        # Arrow conversion of a Polars string key can allocate an entire
        # new offsets+values array. Intern the immutable index, not selections.
        key = (ref, name)
        with self._lock:
            ids = self._keys.get(key)
        if ids is not None:
            return ids
        ids = RowIds(column, name)
        with self._lock:
            return self._keys.setdefault(key, ids)

    def read(
        self, path: Path | Future[Any], steps: tuple[bytes, ...], collect: Callable[[], Any], work: Work
    ) -> Future[Any]:
        # A live parent ticket already identifies the exact file revision
        # and all upstream filters. Never re-stat a potentially newer file.
        revision = file_revision(path) if isinstance(path, Path) else None
        key = (path, revision, steps)
        with self._lock:
            ticket = self._live.get(key)
            leader = ticket is None
            if ticket is None:
                ticket = Future()
                self._live[key] = ticket
            elif ticket.done():
                work.parquet_hits += 1
            else:
                work.parquet_joins += 1

        # No scan, wait or application callback under the registry lock.
        if leader:
            try:
                frame = collect()
                if isinstance(path, Path) and file_revision(path) != revision:
                    raise OSError(f"Parquet file changed during read: {path}")
            except BaseException as exc:
                with self._lock:
                    del self._live[key]
                # Never attach the initiating session's traceback to a peer.
                ticket.set_exception(RuntimeError(f"Parquet read failed: {exc}"))
                raise
            ticket.set_result(frame)
        return ticket


@dataclass(frozen=True)
class Plan:
    """A lazy Polars plan. Only explicit steps on a local Parquet scan are shareable."""

    lazy: Any
    scan: bool = False
    pool: ParquetPool | None = None
    origin: Path | Future[Any] | None = None
    steps: tuple[bytes, ...] = ()
    duckdb_ns: frozenset[str] = frozenset()

    def step(self, lazy: Any, *operation: Any, duckdb_ns: frozenset[str] | None = None) -> Plan:
        marked = self.duckdb_ns if duckdb_ns is None else duckdb_ns
        if self.pool is None or not operation or not _literal(operation):
            return Plan(lazy, self.scan, duckdb_ns=marked)
        # Type-sensitive (e.g. True != 1), bounded per step even for a long
        # permission list. Only plain values are encoded; never unpickled.
        token = hashlib.sha256(pickle.dumps(operation, protocol=5)).digest()
        return Plan(lazy, self.scan, self.pool, self.origin, (*self.steps, token), marked)
