"""Read the completed query's destination. Never re-submit the source to get a page."""

from __future__ import annotations

import asyncio
import re
import threading
from collections import OrderedDict
from collections.abc import AsyncIterator, Callable, Generator, Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from importlib import import_module
from typing import Any

import pyarrow as pa

from ..dataset.sql import checkout_bigquery_client
from ._bigquery_usage import JobStats
from ._filters import predicates
from .results import (
    MAX_VIEWS,
    TILE,
    DirectResult,
    Expired,
    Reader,
    ResultBuilder,
    ResultHandle,
    check_excel_text,
    view_key,
)


@dataclass(frozen=True)
class Destination:
    table: Any
    rows: int
    job_id: str | None


def _destination(client: Any, job: Any) -> Destination:
    # Wait for the job without downloading the first page. Its immutable
    # destination, not a row iterator or the original query, is our snapshot.
    job.result(max_results=0)
    if job.destination is None:
        raise ValueError("BigQuery did not return a result destination.")
    table = client.get_table(job.destination)
    if table.num_rows is None:
        raise ValueError("BigQuery did not return the result length.")
    return Destination(table, table.num_rows, getattr(job, "job_id", None))


def _ident(name: str) -> str:
    if not name or not name.isprintable() or "`" in name or "\\" in name:
        raise ValueError("Invalid BigQuery identifier.")
    return "`" + name + "`"


@contextmanager
def _translate() -> Iterator[None]:
    try:
        yield
    except Exception as exc:
        if getattr(exc, "code", None) in (404, 410):
            raise Expired from exc
        raise


def _public(table: Any, schema: Any) -> Any:
    # Project before casting: a private order expression may not have a
    # supported public Arrow type. Never trust a column's physical position.
    return table.select(schema.names).cast(schema)


def _page(client: Any, dest: Destination, start: int, n: int, schema: Any) -> Any:
    if n == 0:
        return schema.empty_table()
    with _translate():
        # QueryJob caches its first page. A fresh job reference is essential
        # for a non-zero start_index and avoids mixing concurrent offsets.
        if dest.job_id is not None:
            job = client.get_job(dest.job_id, project=dest.table.project)
            rows = job.result(
                start_index=start, max_results=n, page_size=n, job_retry=None
            )
        else:
            rows = client.list_rows(
                dest.table, start_index=start, max_results=n, page_size=n
            )
        return _public(rows.to_arrow(create_bqstorage_client=False), schema)


class BigQueryResult(DirectResult):
    backend = "bigquery"

    @classmethod
    def open(
        cls,
        client: Any,
        job: Any,
        builder: ResultBuilder,
        project: str | None,
        location: str | None,
        ceiling: int | None,
        read_api: str,
    ) -> ResultHandle:
        dest = _destination(client, job)
        builder.ctx.cancel_token.raise_if_cancelled()
        fields = dest.table.schema
        if builder.hidden:
            names = [name for name, _, _ in builder.ordering]
            if [f.name for f in fields[-builder.hidden:]] != names:
                raise ValueError("Incomplete BigQuery order projection.")
            fields = fields[:-builder.hidden]
        schema = import_module(
            "google.cloud.bigquery._pandas_helpers"
        ).bq_to_arrow_schema(fields)
        if schema is None:
            raise ValueError("Cast unsupported BigQuery fields in the projection.")
        # bytes_processed is input scanned, not output size. Only trust
        # destination metadata; fall back to the same snapshot on underestimate.
        builder.estimate(dest.table.num_bytes)
        if builder.small:
            parts, size = [], 0
            for offset in range(0, dest.rows, TILE):
                builder.ctx.cancel_token.raise_if_cancelled()
                n = min(TILE, dest.rows - offset)
                part = _page(client, dest, offset, n, schema)
                if len(part) != n:
                    raise ValueError("Incomplete BigQuery result.")
                parts.append(part)
                size += part.nbytes
                if size > builder.budget:
                    break
            else:
                local = builder.local(
                    pa.concat_tables(parts) if parts else schema.empty_table()
                )
                if local is not None:
                    return local
        return cls(
            schema,
            dest,
            builder,
            project,
            getattr(job, "location", None) or location,
            ceiling,
            read_api,
        )

    def __init__(
        self,
        schema: Any,
        dest: Destination,
        builder: ResultBuilder,
        project: str | None,
        location: str | None,
        ceiling: int | None,
        read_api: str,
    ) -> None:
        super().__init__(schema, builder.key, dest.rows)
        self.dest = dest
        self.location = location
        self.project = project
        self.ceiling = ceiling
        self.read_api = read_api
        self.order = builder.ordering
        self.usage = builder.usage
        self.cache: OrderedDict[tuple[Any, ...], Destination] = OrderedDict()
        self.locks: dict[tuple[Any, ...], tuple[asyncio.Lock, int]] = {}

    def _checkout(self) -> tuple[Any, Callable[[bool], None]]:
        return checkout_bigquery_client(
            import_module("google.cloud.bigquery"), self.project, self.location
        )

    async def resolve(self, reader: Reader) -> Destination:
        token = view_key(reader.request)
        sort, _, text, filters = token
        if sort is None and not text and not filters:
            if self.usage:
                self.usage.reused()
            return self.dest
        # Only equal transformations share a flight. A cancelled leader
        # releases the lock, so the next live reader can take over.
        lock, readers = self.locks.get(token, (asyncio.Lock(), 0))
        self.locks[token] = (lock, readers + 1)
        try:
            async with lock:
                if reader.stopped.is_set():
                    raise Expired
                if token in self.cache:
                    if self.usage:
                        self.usage.reused()
                    self.cache.move_to_end(token)
                    return self.cache[token]
                view = await asyncio.to_thread(self._transform, reader, token)
                self.cache[token] = view
                if len(self.cache) > MAX_VIEWS:
                    self.cache.popitem(last=False)
                return view
        finally:
            _, readers = self.locks[token]
            if readers == 1:
                del self.locks[token]
            else:
                self.locks[token] = (lock, readers - 1)

    def _transform(self, reader: Reader, token: tuple[Any, ...]) -> Destination:
        bq = import_module("google.cloud.bigquery")
        table = self.dest.table
        ref = f"{table.project}.{table.dataset_id}.{table.table_id}"
        if not re.fullmatch(r"[a-zA-Z0-9._-]+", ref):
            raise ValueError("Invalid BigQuery destination.")
        sort, desc, text, filters = token
        sql = "SELECT * FROM " + _ident(ref) + " AS _r"
        params: list[Any] = []
        terms = predicates("bigquery", self.base.schema, ["_r." + _ident(n) for n in self.names], text, filters, params)
        if terms:
            sql += " WHERE " + " AND ".join(terms)
        order = self.order if sort is None else ((self.names[sort], desc, True),)
        if self.key and not any(name == self.key for name, _, _ in order):
            order = (*order, (self.key, False, True))
        if order:
            sql += " ORDER BY " + ", ".join(
                "_r."
                + _ident(name)
                + (" DESC" if descending else " ASC")
                + (" NULLS LAST" if last else " NULLS FIRST")
                for name, descending, last in order
            )
        config = bq.QueryJobConfig(use_legacy_sql=False, query_parameters=params)
        if self.ceiling is not None:
            config.maximum_bytes_billed = self.ceiling
        client, release = self._checkout()
        healthy = True
        try:
            with _translate():
                job = client.query(sql, job_config=config)
                try:
                    reader.abort = job.cancel
                    if reader.stopped.is_set():
                        job.cancel()
                        healthy = False
                        raise Expired
                    return _destination(client, job)
                finally:
                    if self.usage:
                        operation = "search" if sort is None else "search_sort" if text or filters else "sort"
                        self.usage.add(JobStats.read(job), operation)
        except BaseException:
            healthy = False
            raise
        finally:
            reader.abort = None
            release(healthy)

    async def fetch_page(
        self, reader: Reader, view: Destination, offset: int, limit: int
    ) -> Any:
        def read() -> Any:
            client, release = self._checkout()
            aborted = False
            healthy = True

            def abort_client() -> None:
                nonlocal aborted
                aborted = True
                client.close()

            try:
                reader.abort = abort_client
                if reader.stopped.is_set():
                    healthy = False
                    raise Expired
                return _page(
                    client,
                    view,
                    offset,
                    min(limit, view.rows - offset),
                    self.base.schema,
                )
            except BaseException:
                healthy = False
                raise
            finally:
                reader.abort = None
                release(healthy and not aborted)

        return await asyncio.to_thread(read)

    async def export(self, reader: Reader, view: Destination) -> AsyncIterator[Any]:
        # gRPC is optional. Do not retry REST after a partial Storage read.
        closer: list[Callable[[], None]] = []
        guard = threading.Lock()
        aborted = False

        def abort() -> None:
            nonlocal aborted
            aborted = True
            with guard:
                while closer:
                    with suppress(Exception):
                        closer.pop()()

        def stream() -> Generator[Any, None, None]:
            client, release = self._checkout()
            storage = None
            healthy = True

            def close_client() -> None:
                release(False)

            with guard:
                closer.append(close_client)
            try:
                if self.read_api == "auto":
                    try:
                        module = import_module("google.cloud.bigquery_storage")
                    except ModuleNotFoundError as exc:
                        if exc.name != "google.cloud.bigquery_storage":
                            raise
                    else:
                        storage = module.BigQueryReadClient()
                        with guard:
                            closer.append(storage.transport.close)
                if reader.stopped.is_set():
                    healthy = False
                    return
                with _translate():
                    rows = client.list_rows(view.table, page_size=TILE)
                    options = (
                        {}
                        if storage is None
                        else {"max_queue_size": 1, "max_stream_count": 1}
                    )
                    batches = iter(
                        rows.to_arrow_iterable(bqstorage_client=storage, **options)
                    )
                    try:
                        for batch in batches:
                            if reader.stopped.is_set():
                                healthy = False
                                return
                            if batch.num_rows:
                                table = _public(pa.Table.from_batches([batch]), self.base.schema)
                                if reader.request.get("xlsx"):
                                    # Never issue an extra warehouse scan for an export.
                                    for column in table.columns:
                                        if pa.types.is_string(
                                            column.type
                                        ) or pa.types.is_large_string(column.type):
                                            check_excel_text(column)
                                yield table
                    finally:
                        if hasattr(batches, "close"):
                            batches.close()
            except GeneratorExit:
                raise
            except BaseException:
                healthy = False
                raise
            finally:
                with guard:
                    closer.clear()
                if storage is not None:
                    with suppress(Exception):
                        storage.transport.close()
                release(healthy and not aborted and not reader.stopped.is_set())

        reader.abort = abort
        iterator = stream()
        try:
            while (table := await asyncio.to_thread(next, iterator, None)) is not None:
                yield table
        finally:
            reader.abort = None
            await asyncio.to_thread(iterator.close)
