"""Versioned read-only DuckDB cursors, or one indexed private snapshot."""

from __future__ import annotations

import asyncio
import bisect
import os
import threading
from collections import OrderedDict
from collections.abc import AsyncIterator, Callable, Iterable
from contextlib import suppress
from dataclasses import dataclass
from importlib import import_module
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pyarrow as pa
import pyarrow.parquet as pq

from ..dataset.decimals import portable, storage_schema
from ..dataset.sql import DuckDBRevisionBusy, checkout_duckdb_cursor
from ..tables import duckdb_schema, duckdb_table, is_duckdb_timestamp
from ._filters import decimal_key, numeric_text, predicates
from .jobs import Context
from .results import (
    MAX_VIEWS,
    POSITION,
    TILE,
    DirectResult,
    Expired,
    Reader,
    ResultHandle,
    _encode,
    _ExcelLimit,
    _ident,
    check_excel_text,
    view_key,
)
from .screen import Props
from .spool import Snapshot, Spool


def _check_excel_temporal(column: Any, field: pa.Field) -> None:
    """Compare raw extrema: Python dates cannot even decode the infinite sentinels."""
    import pyarrow.compute as pc

    kind = column.type
    bounds = pc.min_max(column)
    if not bounds["min"].is_valid:
        return
    lo, hi = bounds["min"].value, bounds["max"].value
    if is_duckdb_timestamp(field) and (lo == -(2**63 - 1) or hi == 2**63 - 1):
        raise _ExcelLimit
    if not pa.types.is_date32(kind):
        unit = "ms" if pa.types.is_date64(kind) else kind.unit
        day = 86_400 * {"s": 1, "ms": 1000, "us": 10**6, "ns": 10**9}[unit]
        if pa.types.is_time(kind):
            if lo < 0 or hi >= day:
                raise _ExcelLimit
            return
        lo, hi = lo // day, hi // day
    # Arrow Rust's chrono formatter accepts years -262143..262142.
    # Bounds are Unix epoch days, inclusive below, exclusive above.
    if lo < -96_465_292 or hi >= 95_026_237:
        raise _ExcelLimit


def _excel_columns(fields: Iterable[pa.Field]) -> list[str]:
    checked = []
    for field in fields:
        if len(field.name.encode("utf-16-le")) > 2 * 32_767:
            raise _ExcelLimit
        kind = field.type
        if pa.types.is_dictionary(kind):
            kind = kind.value_type
        if (
            pa.types.is_string(kind)
            or pa.types.is_large_string(kind)
            or str(kind) == "string_view"
            or pa.types.is_date(kind)
            or pa.types.is_timestamp(kind)
            or pa.types.is_time(kind)
        ):
            checked.append(field.name)
        elif not (
            pa.types.is_boolean(kind)
            or pa.types.is_integer(kind)
            or pa.types.is_floating(kind)
            or pa.types.is_temporal(kind)
            or pa.types.is_decimal(kind)
            or pa.types.is_null(kind)
        ):
            raise _ExcelLimit
    return checked


def _check_excel_batch(batch: pa.RecordBatch, schema: pa.Schema) -> None:
    for name, column in zip(batch.schema.names, batch.columns, strict=True):
        if pa.types.is_dictionary(column.type):
            column = column.dictionary_decode()
        if pa.types.is_temporal(column.type):
            _check_excel_temporal(column, schema.field(name))
        else:
            check_excel_text(column)


class File:
    """A stream holds its own lease. Eviction never retargets an in-progress export."""

    def __init__(self, snapshot: Snapshot, logical_schema: Any = None) -> None:
        self.snapshot = snapshot
        self.path = snapshot.path
        self.offsets = [0]
        with pq.ParquetFile(self.path) as file:
            metadata = file.metadata
            for index in range(metadata.num_row_groups):
                self.offsets.append(
                    self.offsets[-1] + metadata.row_group(index).num_rows
                )
            self.rows = metadata.num_rows
            self.logical_schema = logical_schema
            self.schema = (
                file.schema_arrow if logical_schema is None else logical_schema
            )

    def check_sheet(self, stopped: threading.Event) -> None:
        """Validate the filtered file before the first HTTP byte, not midway through a ZIP."""

        if self.rows >= 1_048_576 or len(self.schema) - 1 > 16_384:
            raise _ExcelLimit
        checked = _excel_columns(f for f in self.schema if f.name != POSITION)
        if not checked:
            return
        with pq.ParquetFile(self.path) as file:
            for batch in file.iter_batches(batch_size=TILE, columns=checked):
                if stopped.is_set():
                    raise ValueError("Cancelled")
                _check_excel_batch(batch, self.schema)

    def read(self, offset: int, limit: int) -> Any:
        end = min(offset + limit, self.rows)
        if offset >= end:
            return self.schema.empty_table()
        parts = []
        with pq.ParquetFile(self.path) as file:
            index = bisect.bisect_right(self.offsets, offset) - 1
            while offset < end:
                n = min(end, self.offsets[index + 1]) - offset
                parts.append(
                    file.read_row_group(index).slice(offset - self.offsets[index], n)
                )
                offset += n
                index += 1
        data = pa.concat_tables(parts)
        return data if self.logical_schema is None else data.cast(self.logical_schema)


class DuckDBResult(ResultHandle):
    """The driver is consumed exactly once, with a private handle over immutable bytes."""

    backend = "duckdb"

    def __init__(
        self, schema: Any, batches: Iterable[Any], key: str | None, ctx: Context,
        *, spool: Spool | None = None,
    ):
        super().__init__(schema, key, 0)
        self.spool = spool or Spool()
        indexed = schema.append(pa.field(POSITION, pa.int64()))
        storage = storage_schema(indexed)
        start = 0
        with (
            self.spool.writer(indexed.serialize().to_pybytes()) as sink,
            pq.ParquetWriter(sink, storage, compression="zstd") as writer,
        ):
            for batch in batches:
                ctx.cancel_token.raise_if_cancelled()
                end = start + batch.num_rows
                positions = pa.array(range(start, end), type=pa.int64())
                table = pa.Table.from_batches([batch]).append_column(
                    POSITION, positions
                )
                writer.write_table(portable(table, storage), row_group_size=TILE)
                start = end
        logical = indexed if storage != indexed or any(map(is_duckdb_timestamp, indexed)) else None
        self.base = File(sink.snapshot, logical)
        if key:
            with import_module("duckdb").connect() as con:
                checked = con.execute(
                    f"SELECT count(DISTINCT {_ident(key)}) FROM read_parquet(?)",
                    [str(self.base.path)],
                ).fetchone()
            if checked[0] != self.base.rows:
                raise ValueError("Remote row_key values must be unique and non-null.")
        self.views: OrderedDict[tuple[Any, ...], File] = OrderedDict()
        self.building: set[tuple[Any, ...]] = set()

    def view(self, request: Props, reader: Reader) -> File:
        sort, desc = request.get("sort"), request.get("desc", False)
        text, filters = request.get("q") or "", request.get("filters", [])
        if sort is None and not text and not filters:
            return self.base
        token = (sort, desc, text, tuple(map(tuple, filters)))
        # Never hold the cache lock while waiting for DuckDB. Only identical
        # views share a flight; other searches and cached pages remain independent.
        with self.ready:
            while True:
                if reader.stopped.is_set():
                    raise ValueError("Cancelled")
                if token in self.views:
                    self.views.move_to_end(token)
                    return self.views[token]
                # Bound concurrent external sorts as well as cached files.
                if token not in self.building and len(self.building) < MAX_VIEWS:
                    self.building.add(token)
                    break
                self.ready.wait()
        try:
            file = self._build_view(sort, desc, text, filters, reader)
            with self.ready:
                self.views[token] = file
                if len(self.views) > MAX_VIEWS:
                    # Drop the last file lease (and unlink) outside the lock.
                    _evicted = self.views.popitem(last=False)
            return file
        finally:
            # Even a cancelled leader must let the next live reader take over.
            with self.ready:
                self.building.remove(token)
                self.ready.notify_all()

    def _build_view(
        self,
        sort: int | None,
        desc: bool,
        text: str,
        filters: list[Any],
        reader: Reader,
    ) -> File:
        params = [str(self.base.path)]
        terms = predicates("duckdb", self.base.schema, [_ident(n) for n in self.names], text, filters, params)
        order = _ident(POSITION)
        if sort is not None:
            field = _ident(self.names[sort])
            if numeric_text(self.base.schema.field(sort)):
                field = f"palier_decimal_key({field})"
                if self.key:
                    order = _ident(self.key) + (" DESC" if desc else " ASC")
            elif pa.types.is_decimal256(self.base.schema.field(sort).type):
                # All values have the same scale. Compare signed unscaled
                # integers, not strings or rounded DOUBLEs.
                field = f"CAST(replace({field}, '.', '') AS BIGNUM)"
            order = field + (" DESC" if desc else " ASC") + " NULLS LAST, " + order
        where = " WHERE " + " AND ".join(terms) if terms else ""
        with import_module("duckdb").connect() as con:
            if any(numeric_text(f) or pa.types.is_decimal256(f.type) for f in self.base.schema):
                con.create_function("palier_decimal_key", decimal_key, ["VARCHAR"], "VARCHAR")
            with self.ready:
                if reader.stopped.is_set():
                    raise ValueError("Cancelled")
                reader.connection = con
            try:
                relation = con.sql(
                    f"SELECT * FROM read_parquet(?){where} ORDER BY {order}", params=params
                )
                # Derived sort/search files count against the same budget.
                # Stream record batches; COPY would bypass the byte reservation.
                with relation.to_arrow_reader(TILE) as batches:
                    hint = b"view:" + batches.schema.serialize().to_pybytes()
                    with (
                        self.spool.writer(hint) as sink,
                        pq.ParquetWriter(sink, batches.schema, compression="zstd") as writer,
                    ):
                        for batch in batches:
                            if reader.stopped.is_set():
                                raise ValueError("Cancelled")
                            writer.write_batch(batch, row_group_size=TILE)
            finally:
                with self.ready:
                    reader.connection = None
        return File(sink.snapshot, self.base.logical_schema)

    def page(self, file: File, offset: int, limit: int) -> tuple[Props, Any]:
        offset = min(offset, file.rows)
        table = file.read(offset, min(limit, 500))
        indices = table[POSITION].to_pylist()
        blob = _encode(table.drop([POSITION]))
        if self.key:
            with self.key_lock:
                self.keys.update(zip(indices, table[self.key].to_pylist(), strict=True))
                while len(self.keys) > 16384:
                    self.keys.popitem(last=False)
        return {
            "indices": indices,
            "offset": offset,
            "total": file.rows,
            "unfiltered_total": self.base.rows,
            "done": True,
        }, blob

    def _dispose(self) -> None:
        self.views.clear()
        self.base = SimpleNamespace(schema=self.base.schema, rows=self.base.rows)

    async def pull(self, reader: Reader) -> tuple[Props, Any]:
        return await asyncio.to_thread(reader.read)


@dataclass(frozen=True)
class _DirectDuckView:
    where: str
    order: str
    params: tuple[Any, ...]
    rows: int


class DirectDuckDBResult(DirectResult):
    """Zero-spool cursor-backed remote table over a read-only file-backed DuckDB base table."""

    backend = "duckdb"

    def __init__(
        self,
        database: Path,
        file_sig: tuple[int, int, int],
        base_sql: str,
        base_params: tuple[Any, ...],
        schema: pa.Schema,
        rows: int,
        key: str | None,
    ) -> None:
        super().__init__(schema, key, rows)
        self.database = database
        self.file_sig = file_sig
        self.base_sql = base_sql
        self.base_params = base_params
        self.views: OrderedDict[tuple[Any, ...], _DirectDuckView] = OrderedDict()

    @classmethod
    def open(
        cls,
        database: Path,
        statement: Any,
        con: Any,
        key: str | None,
        ctx: Context,
    ) -> DirectDuckDBResult | None:
        ctx.cancel_token.raise_if_cancelled()
        st = os.stat(database)
        file_sig = (st.st_ino, st.st_mtime_ns, st.st_size)
        base_sql = statement.sql
        base_params = tuple(statement.params)
        schema_rel = con.sql(f"SELECT * FROM ({base_sql}) AS _palier_src LIMIT 0", params=list(base_params))
        with schema_rel.to_arrow_reader(1) as reader:
            schema = duckdb_schema(reader.schema)
        ctx.cancel_token.raise_if_cancelled()
        if not key:
            return None
        if key not in schema.names:
            raise ValueError(f"Unknown row_key {key!r}.")
        k = _ident(key)
        # A keyed direct result must preserve the observable input order of
        # the snapshot, including ties on a later sort. Strict monotonicity
        # proves uniqueness without retaining a million-key hash set.
        counts = con.execute(
            f"SELECT count(*), count(k), bool_and(k > previous) FROM ("
            f"SELECT {k} AS k, lag({k}) OVER () AS previous FROM ({base_sql}) AS _src) AS _ordered",
            list(base_params),
        ).fetchall()[0]
        total = int(counts[0])
        if counts[1] != total:
            raise ValueError("Remote row_key values must be unique and non-null.")
        if counts[2] is False:
            # The materialized path validates duplicate keys and keeps source positions.
            return None
        return cls(database, file_sig, base_sql, base_params, schema, total, key)

    def _check_fresh(self) -> None:
        try:
            st = os.stat(self.database)
        except OSError as exc:
            raise Expired from exc
        if (st.st_ino, st.st_mtime_ns, st.st_size) != self.file_sig:
            raise Expired

    def _checkout(self) -> tuple[Any, Callable[[], None]]:
        try:
            return checkout_duckdb_cursor(self.database, expected=self.file_sig)
        except (OSError, DuckDBRevisionBusy) as exc:
            raise Expired from exc

    def _prepare_cursor(self, con: Any) -> None:
        if any(numeric_text(f) or pa.types.is_decimal256(f.type) for f in self.base.schema):
            con.create_function("palier_decimal_key", decimal_key, ["VARCHAR"], "VARCHAR")

    def _compile_view(self, request: Props) -> tuple[str, str, tuple[Any, ...]]:
        params: list[Any] = list(self.base_params)
        text, filters = request.get("q") or "", request.get("filters", [])
        terms = predicates("duckdb", self.base.schema, [_ident(n) for n in self.names], text, filters, params)
        where = " WHERE " + " AND ".join(terms) if terms else ""
        sort, desc = request.get("sort"), bool(request.get("desc", False))
        order_parts: list[str] = []
        if sort is not None:
            field = _ident(self.names[sort])
            if numeric_text(self.base.schema.field(sort)):
                field = f"palier_decimal_key({field})"
            elif pa.types.is_decimal256(self.base.schema.field(sort).type):
                field = f"CAST(replace({field}, '.', '') AS BIGNUM)"
            order_parts.append(field + (" DESC" if desc else " ASC") + " NULLS LAST")
        if self.key:
            order_parts.append(_ident(self.key) + " ASC")
        order = (" ORDER BY " + ", ".join(order_parts)) if order_parts else ""
        return where, order, tuple(params)

    async def resolve(self, reader: Reader) -> _DirectDuckView:
        token = view_key(reader.request)
        with self.ready:
            cached = self.views.get(token)
            if cached is not None:
                self.views.move_to_end(token)
                self._check_fresh()
                return cached
        where, order, params = self._compile_view(reader.request)
        if not where:
            self._check_fresh()
            view = _DirectDuckView(where, order, params, self.base.rows)
        else:
            def count_rows() -> int:
                self._check_fresh()
                con, release = self._checkout()
                try:
                    self._prepare_cursor(con)
                    with self.ready:
                        if reader.stopped.is_set():
                            raise ValueError("Cancelled")
                        reader.connection = con
                    return int(
                        con.execute(
                            f"SELECT count(*) FROM ({self.base_sql}) AS _palier_src{where}",
                            list(params),
                        ).fetchone()[0]
                    )
                finally:
                    with self.ready:
                        reader.connection = None
                    release()

            rows = await asyncio.to_thread(count_rows)
            view = _DirectDuckView(where, order, params, rows)
        with self.ready:
            self.views[token] = view
            while len(self.views) > MAX_VIEWS:
                self.views.popitem(last=False)
        return view

    async def fetch_page(self, reader: Reader, view: _DirectDuckView, offset: int, limit: int) -> pa.Table:
        def run_page() -> pa.Table:
            self._check_fresh()
            con, release = self._checkout()
            try:
                self._prepare_cursor(con)
                with self.ready:
                    if reader.stopped.is_set():
                        raise ValueError("Cancelled")
                    reader.connection = con
                rel = con.sql(
                    f"SELECT * FROM ({self.base_sql}) AS _palier_src{view.where}{view.order} "
                    f"LIMIT {int(limit)} OFFSET {int(offset)}",
                    params=list(view.params),
                )
                return duckdb_table(rel.to_arrow_table())
            finally:
                with self.ready:
                    reader.connection = None
                release()

        return await asyncio.to_thread(run_page)

    async def export(self, reader: Reader, view: _DirectDuckView) -> AsyncIterator[pa.Table]:
        arrow_reader: Any = None
        release: Callable[[], None] | None = None

        def prepare() -> None:
            nonlocal arrow_reader, release
            # Opening or retiring a master may block. Do not do it on the
            # worker's shared async loop, even if the steady state is a hit.
            con, release = self._checkout()
            self._prepare_cursor(con)
            with self.ready:
                if reader.stopped.is_set():
                    raise ValueError("Cancelled")
                reader.connection = con

            source = f"FROM ({self.base_sql}) AS _palier_src{view.where}"
            # Validate the filtered rows on the same lease before the first
            # credit starts a ZIP. No second sort or temporary Parquet.
            checked = _excel_columns(self.base.schema) if reader.request.get("xlsx") else []
            if checked:
                fields = ", ".join(_ident(name) for name in checked)
                check = con.sql(f"SELECT {fields} {source}", params=list(view.params))
                with check.to_arrow_reader(TILE) as batches:
                    for batch in batches:
                        if reader.stopped.is_set():
                            raise ValueError("Cancelled")
                        _check_excel_batch(batch, self.base.schema)
            if reader.stopped.is_set():
                raise ValueError("Cancelled")
            rel = con.sql(f"SELECT * {source}{view.order}", params=list(view.params))
            arrow_reader = rel.to_arrow_reader(TILE)

        async def run(call: Callable[[], Any]) -> Any:
            # Await the real operation after cancellation: neither close the
            # cursor under a driver call nor lose a late checkout.
            task = asyncio.create_task(asyncio.to_thread(call))
            try:
                return await asyncio.shield(task)
            except asyncio.CancelledError:
                reader.stop()
                with suppress(Exception):
                    await task
                raise

        try:
            await run(prepare)
            while not reader.stopped.is_set():
                batch = await run(lambda: next(arrow_reader, None))
                if batch is None:
                    return
                yield duckdb_table(pa.Table.from_batches([batch]))
            raise ValueError("Cancelled")
        finally:
            with self.ready:
                reader.connection = None
            if arrow_reader is not None:
                with suppress(Exception):
                    await asyncio.to_thread(arrow_reader.close)
            if release is not None:
                await asyncio.to_thread(release)

    def _dispose(self) -> None:
        self.views.clear()
