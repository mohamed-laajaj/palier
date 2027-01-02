"""One version and a finite read lease for each published warehouse result."""

from __future__ import annotations

import asyncio
import secrets
import threading
import time
from collections import OrderedDict
from collections.abc import AsyncIterator, Callable, Iterable
from dataclasses import dataclass
from itertools import chain
from types import SimpleNamespace
from typing import Any

import pyarrow as pa

from ..row_ids import RowIds
from ..tables import ipc_buffer, ipc_bytes, ipc_credit
from ._bigquery_usage import BigQueryUsage
from ._filters import numeric_text
from .jobs import Context
from .screen import Props
from .spool import Spool

TILE = 2048
MAX_VIEWS = 2
MAX_KEYS = 256
MAX_BYTES = 2 << 20
POSITION = "__palier_position"


def _ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


class _ExcelLimit(ValueError):
    """The selected projection cannot be represented in one worksheet."""


def check_excel_text(column: Any) -> None:
    import pyarrow.compute as pc

    strings = column.cast(pa.large_string())
    # No short UTF-8 string can exceed Excel's UTF-16 limit.
    oversized = pc.greater(pc.binary_length(strings), 32_767)
    for value in pc.filter(strings, oversized):
        if len(value.as_py().encode("utf-16-le")) > 2 * 32_767:
            raise _ExcelLimit


class Expired(ValueError):
    """A snapshot is gone. Never rerun a query under the old identity."""


class ResultHandle:
    """Immutable result identity. Only the worker loop grants/releases read leases."""

    backend: str
    base: Any
    target_batch_bytes = 1 << 20

    def __init__(self, schema: Any, key: str | None, rows: int) -> None:
        self.base = SimpleNamespace(schema=schema, rows=rows)
        self.ready = threading.Condition()
        self.keys: OrderedDict[int, Any] = OrderedDict()
        self.key_lock = threading.Lock()
        self._indices: dict[Any, int] = {}
        self._pinned: dict[Any, int] = {}
        self._serial = 0
        self._leases = 0
        self._disposed = False
        self._retired = threading.Event()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._expires = float("inf")
        self._timer: asyncio.TimerHandle | None = None
        self.ref = "result-" + secrets.token_hex(16)
        self.key = key
        self.names = schema.names
        self.fallback_reason: str | None = None
        # DuckDB resolves quoted names without regard to case. Do not let a
        # source column shadow the ordinal used to validate remote selections.
        names = {name.casefold() for name in self.names}
        if POSITION in names or len(names) != len(self.names):
            raise ValueError(
                "Remote columns must be distinct and cannot use " + POSITION
            )
        if key is not None:
            if not key or key not in self.names:
                raise ValueError(f"Unknown row_key {key!r}.")
            kind = schema.field(key).type
            if not (
                pa.types.is_string(kind)
                or pa.types.is_large_string(kind)
                or pa.types.is_integer(kind)
            ):
                raise ValueError("row_key must be an integer or string.")

    def activate(self, ttl: float, target: int) -> None:
        self.target_batch_bytes = target
        self._loop = asyncio.get_running_loop()
        self._expires = time.monotonic() + ttl
        self._timer = self._loop.call_later(ttl, self.retire)

    @property
    def expired(self) -> bool:
        return self._retired.is_set() or time.monotonic() >= self._expires

    def retire(self) -> None:
        self._retired.set()
        if self._loop is not None and not self._loop.is_closed():
            self._loop.call_soon_threadsafe(self._release_if_idle)

    def _release_if_idle(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None
        if not self._leases and not self._disposed and self.expired:
            self._disposed = True
            self._dispose()

    def _dispose(self) -> None:
        """Release backend resources after the last in-flight reader."""

    def acquire(self) -> bool:
        if self.expired:
            return False
        self._leases += 1
        return True

    def release(self) -> None:
        self._leases -= 1
        if self.expired:
            self._release_if_idle()

    async def pull(self, reader: Reader) -> tuple[Props, Any]:
        raise NotImplementedError


class LocalArrowResult(ResultHandle):
    """Small results use the content-addressed in-process Rust table store."""

    backend = "arrow"

    def __init__(self, table: Any, key: str | None, ref: str, blob: Any):
        super().__init__(table.schema, key, len(table))
        self.ids = RowIds(table[key], key) if key else None
        self.table_ref = ref
        self.blob = blob


@dataclass
class ResultBuilder:
    ctx: Context
    key: str | None
    budget: int
    target: int
    ordering: tuple[tuple[str, bool, bool], ...]
    small: bool = False
    spool: Spool | None = None
    hidden: int = 0
    usage: BigQueryUsage | None = None
    result_ttl: float = 300
    allow_direct_duckdb: bool = False
    fallback_reason: str | None = None

    def __post_init__(self) -> None:
        # Even with a larger application budget, one local IPC block must
        # fit the server's maximum worker frame.
        self.budget = min(self.budget, 1 << 30)

    def estimate(self, size: int | None) -> None:
        self.small = size is not None and 0 <= size <= self.budget and self.budget > 0

    def local(self, table: Any) -> LocalArrowResult | None:
        if not self.small or table.nbytes > self.budget:
            return None
        if self.key and any(map(numeric_text, table.schema)):
            table = table.replace_schema_metadata({**(table.schema.metadata or {}), b"palier:row_key": self.key.encode()})
        with ipc_credit(table.nbytes):
            ref, blob = ipc_buffer(table)
        if len(blob) > self.budget:
            return None
        return LocalArrowResult(table, self.key, ref, blob)

    def bigquery(
        self,
        client: Any,
        job: Any,
        project: str | None,
        location: str | None,
        ceiling: int | None,
        read_api: str,
    ) -> ResultHandle:
        from .remote_bigquery import BigQueryResult

        return BigQueryResult.open(
            client, job, self, project, location, ceiling, read_api
        )

    async def postgres(
        self, dsn: str, pool: Any, statement: Any, convert: Callable[..., Any]
    ) -> ResultHandle | None:
        from .remote_postgres import PostgresResult, estimate

        if self.budget:
            async with pool.acquire() as con:
                await estimate(con, statement, self)
        if self.key and not self.small:
            return await PostgresResult.open(
                dsn, pool, statement, self.ctx, self, convert
            )
        return None

    def duckdb_direct(
        self,
        database: Any,
        statement: Any,
        con: Any,
    ) -> ResultHandle | None:
        from .remote_duckdb import DirectDuckDBResult

        return DirectDuckDBResult.open(database, statement, con, self.key, self.ctx)

    def __call__(self, schema: Any, batches: Iterable[Any]) -> ResultHandle:
        from .remote_duckdb import DuckDBResult

        rows = iter(batches)
        prefix: list[Any] = []
        if self.small:
            size = 0
            for batch in rows:
                self.ctx.cancel_token.raise_if_cancelled()
                prefix.append(batch)
                size += batch.nbytes
                if size > self.budget:
                    break
            else:
                result = self.local(pa.Table.from_batches(prefix, schema=schema))
                if result is not None:
                    return result
        # A low estimate never causes a second execution, nor a truncated result.
        duck_result = DuckDBResult(schema, chain(prefix, rows), self.key, self.ctx, spool=self.spool)
        duck_result.fallback_reason = self.fallback_reason
        return duck_result


def view_key(request: Props) -> tuple[Any, ...]:
    return (
        request.get("sort"),
        bool(request.get("desc")),
        request.get("q") or "",
        tuple(map(tuple, request.get("filters", []))),
    )


class DirectResult(ResultHandle):
    """Driver-backed pages and cursors. No ordinal array proportional to the table."""

    async def resolve(self, reader: Reader) -> Any:
        raise NotImplementedError

    async def fetch_page(
        self, reader: Reader, view: Any, offset: int, limit: int
    ) -> Any:
        raise NotImplementedError

    def export(self, reader: Reader, view: Any) -> AsyncIterator[Any]:
        raise NotImplementedError

    def _page(
        self, table: Any, view: Any, offset: int, limit: int
    ) -> tuple[Props, Any]:
        if len(table) != min(view.rows - offset, limit):
            raise ValueError("Incomplete result page.")
        blob = _encode(table)
        indices = []
        if self.key:
            with self.key_lock:
                for value in table[self.key].to_pylist():
                    index = self._pinned.get(value, self._indices.get(value))
                    if index is None:
                        index = self._serial
                        self._serial += 1
                    self._indices[value] = index
                    self.keys[index] = value
                    self.keys.move_to_end(index)
                    indices.append(index)
                while len(self.keys) > 16384:
                    _, value = self.keys.popitem(last=False)
                    self._indices.pop(value, None)
        else:
            indices = list(range(offset, offset + len(table)))
        return {
            "indices": indices,
            "offset": offset,
            "total": view.rows,
            "unfiltered_total": self.base.rows,
            "done": True,
        }, blob

    async def pull(self, reader: Reader) -> tuple[Props, Any]:
        if reader.view is None:
            view = reader.view = await self.resolve(reader)
            if reader.request["op"] == "page":
                limit = min(500, reader.request["limit"])
                offset = min(view.rows, reader.request["offset"])
                table = (
                    await self.fetch_page(reader, view, offset, limit)
                    if offset < view.rows and limit
                    else self.base.schema.empty_table()
                )
                return await asyncio.to_thread(self._page, table, view, offset, limit)
            if reader.request.get("xlsx"):
                if view.rows >= 1_048_576 or len(self.names) > 16_384:
                    raise _ExcelLimit
                if any(
                    pa.types.is_nested(field.type)
                    or pa.types.is_binary(field.type)
                    or pa.types.is_large_binary(field.type)
                    or len(field.name.encode("utf-16-le")) > 65534
                    for field in self.base.schema
                ):
                    raise _ExcelLimit
            reader.cursor = self.export(reader, view)
        if reader.pending is None:
            if not reader.view.rows:
                table = self.base.schema.empty_table()
            else:
                assert reader.cursor is not None
                table = await anext(reader.cursor)
                if not len(table) or reader.offset + len(table) > reader.view.rows:
                    raise ValueError("Inconsistent result length.")
            reader.pending = table
        return await asyncio.to_thread(reader.chunk, reader.view.rows)


def _encode(table: Any) -> Any:
    blob = ipc_bytes(table)
    if len(blob) > MAX_BYTES:
        raise ValueError("Remote page or single row exceeds the 2 MiB frame limit.")
    return blob


@dataclass
class Reader:
    handle: ResultHandle
    request: Props

    def __post_init__(self) -> None:
        self.stopped = threading.Event()
        self.frame_limit = min(self.request.get("max_bytes", MAX_BYTES), MAX_BYTES)
        self.connection: Any = None
        self.file: Any = None
        self.offset = 0
        self.sequence = 0
        self.view: Any = None
        self.pending: Any = None
        self.cursor: Any = None
        self.task: asyncio.Task[Any] | None = None
        self.abort: Callable[[], None] | None = None
        self.closed = False

    async def close(self) -> None:
        if not self.closed:
            self.closed = True
            try:
                if self.cursor is not None:
                    await self.cursor.aclose()
            finally:
                # A cancelled stream may still be referenced by its last task.
                # Drop the Parquet lease and the unread batch immediately.
                self.cursor = self.file = self.pending = self.view = None
                self.handle.release()

    def stop(self) -> None:
        self.stopped.set()
        if self.abort is not None:
            # Driver.cancel()/transport.close() can block on network I/O.
            asyncio.get_running_loop().run_in_executor(None, self.abort)
        if self.task is not None and self.handle.backend == "postgres":
            self.task.cancel()
        with self.handle.ready:
            self.handle.ready.notify_all()
            if self.connection is not None:
                self.connection.interrupt()

    def read(self) -> tuple[Props, Any]:
        from .remote_duckdb import DuckDBResult

        if not isinstance(self.handle, DuckDBResult):
            raise TypeError("Only a local spool supports synchronous reads.")
        if self.file is None:
            self.file = self.handle.view(self.request, self)
            if self.request.get("xlsx"):
                self.file.check_sheet(self.stopped)
        if self.stopped.is_set():
            raise ValueError("Cancelled")
        if self.request["op"] == "page":
            return self.handle.page(
                self.file, self.request["offset"], self.request["limit"]
            )
        if self.pending is None:
            self.pending = self.file.read(self.offset, TILE).drop([POSITION])
        return self.chunk(self.file.rows)

    def chunk(self, total: int) -> tuple[Props, Any]:
        # Keep the unread tail of the current driver batch, not another queue.
        # IPC overhead counts towards the credit. One unsplittable row may
        # exceed the target but never the protocol's hard frame limit.
        target = min(self.frame_limit, self.handle.target_batch_bytes)
        table = self.pending
        if table.nbytes > target:
            table = table.slice(0, max(1, len(table) * target // table.nbytes))
        while True:
            if len(table) == 1 and table.nbytes > self.frame_limit:
                raise ValueError("Remote row exceeds the frame limit.")
            blob = ipc_bytes(table)
            if len(blob) <= target or len(table) <= 1:
                break
            table = table.slice(0, len(table) // 2)
        if len(blob) > self.frame_limit:
            raise ValueError("Remote row exceeds the frame limit.")
        self.pending = (
            self.pending.slice(len(table)) if len(table) < len(self.pending) else None
        )
        self.offset += len(table)
        return {"done": self.offset >= total, "total": total}, blob
