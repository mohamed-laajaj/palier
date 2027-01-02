"""Expose versioned results to the graph and route independent HTTP credits."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any

from ..dataset import Selection
from ..dataset.sql import Statement
from ..diagnostics import Observer, observing, report, trace
from ..reactive import Derived, State
from ._filters import InvalidFilter
from .jobs import Context
from .query import Query
from .results import (
    MAX_KEYS,
    Expired,
    LocalArrowResult,
    Reader,
    ResultBuilder,
    ResultHandle,
    _ExcelLimit,
)
from .screen import Control, Props, current
from .warehouse import Warehouse


class RemoteReads:
    """One credit per stream. Only the worker loop touches readers, never a graph thread."""

    def __init__(self, send: Callable[..., Any], observe: Observer | None = None) -> None:
        self.readers: dict[str, Reader] = {}
        self.busy: set[str] = set()
        self.send = send
        self.observe = observe  # the loop is shared: it has no session of its own to report to

    async def close(self) -> None:
        readers, self.readers = self.readers, {}
        for reader in readers.values():
            reader.stop()
            if reader.task is None:
                await reader.close()

    async def serve(self, request: Props, handle: ResultHandle | None) -> None:
        stream, seq = request["stream"], request["seq"]
        reader = self.readers.get(stream)
        if request["op"] == "export_cancel":
            self.readers.pop(stream, None)
            if reader is not None:
                reader.stop()
                if reader.task is None:
                    await reader.close()
            return
        response = {"op": "remote", "id": request["id"]}
        if (
            reader is None
            and seq == 0
            and stream not in self.busy
            and handle is not None
            and handle.acquire()
        ):
            self.readers[stream] = reader = Reader(handle, request)
        if reader is None or stream in self.busy or seq != reader.sequence:
            await asyncio.to_thread(
                self.send, {**response, "params": {"error": "expired", "done": True}}
            )
            return
        self.busy.add(stream)
        reader.sequence += 1
        try:
            try:
                reader.task = asyncio.current_task()
                meta, blob = await reader.handle.pull(reader)
                if len(blob) > reader.frame_limit:
                    raise ValueError("Remote frame exceeds the credit.")
            except asyncio.CancelledError:
                reader.stopped.set()
                raise
            except Expired:
                if not reader.stopped.is_set():
                    reader.handle.retire()
                meta, blob = {"error": "expired", "done": True}, b""
            except _ExcelLimit:
                meta, blob = {"error": "xlsx_limit", "done": True}, b""
            except InvalidFilter:
                meta, blob = {"error": "invalid_filter", "done": True}, b""
            except Exception as exc:  # noqa: BLE001 - do not leak SQL, local paths or credential details over HTTP
                with observing(self.observe):
                    report(exc)
                meta, blob = (
                    {"error": "Result unavailable or too large.", "done": True},
                    b"",
                )
                if failure := trace(exc):
                    meta["reference"] = failure.reference
            if meta["done"]:
                self.readers.pop(stream, None)
        finally:
            reader.task = None
            # The next credit can arrive before the send thread gets scheduled
            # back onto this loop. Release the read slot before writing the reply.
            self.busy.discard(stream)
            if reader.stopped.is_set() or stream not in self.readers:
                self.readers.pop(stream, None)
                await reader.close()
        if not reader.stopped.is_set():
            await asyncio.to_thread(
                self.send, {**response, "params": meta, "blob": blob}
            )


def remote_table(
    data: Warehouse,
    row_key: str | None,
    key: str | None,
    span: int | None,
    props: Props,
    budget: int,
    target: int,
) -> tuple[str, Derived[Selection[Any]] | None]:
    props = dict(props)
    column_config: dict[str, dict[str, Any]] | None = props.pop("_column_config", None)
    screen = current()
    source = data.source
    stream = source.stream
    if stream is None:
        raise ValueError("This SQL driver does not support remote results.")
    if source.snapshot and source.statement is None:
        data.pin()
    if screen.exporting:
        raise ValueError(
            'Offline HTML cannot use remote=True or remote="auto". Use p.table(data.limit(5000)) '
            "without remote options. --max-table-rows only caps embedded rows, not the SQL query."
        )

    def plan() -> Props:
        data._epoch()
        compiler = data._compiler(screen.jobs.user)
        if source.dialect == "postgres" and row_key:
            sql = data._build(compiler)
        elif source.dialect == "bigquery":
            # Later filters run on the destination, not the source. Keep private
            # order columns until the Arrow boundary, even without a row key.
            if row_key:
                field = "_r." + compiler.ident(row_key)
                sql = (
                    f"SELECT * FROM ({data._build(compiler)}) AS _r "
                    f"QUALIFY IF({field} IS NOT NULL AND COUNT(*) OVER (PARTITION BY {field}) = 1, "
                    "TRUE, ERROR('Remote row_key values must be unique and non-null.'))"
                )
                if data._ordering:
                    sql += " ORDER BY " + data._order(compiler) + ", " + field
            else:
                sql = data._ordered(compiler, internal=True)
        else:
            sql = data._ordered(compiler)
        return {"statement": Statement(sql, tuple(compiler.params))}

    spool = screen.jobs.broker.worker.spool

    async def open_result(ctx: Context, statement: Statement) -> ResultHandle:
        ctx._cost["sql_queries"] = 1
        allow_direct = (
            source.dialect == "duckdb" and source.statement is None and row_key is not None
            and not data._ordering and not data._limited and not source.snapshot
        )
        fallback_reason: str | None = None
        if source.dialect == "duckdb" and not allow_direct:
            if source.snapshot:
                fallback_reason = "snapshot"
            elif source.statement is not None:
                fallback_reason = "custom_sql"
            elif row_key is None:
                fallback_reason = "no_row_key"
            elif data._ordering:
                fallback_reason = "presorted"
            elif data._limited:
                fallback_reason = "limited"
        builder = ResultBuilder(
            ctx, row_key, budget, target, data._ordering, spool=spool,
            usage=screen.jobs.bigquery, result_ttl=source.result_ttl,
            hidden=len(data._hidden) if source.dialect == "bigquery" or (source.dialect == "postgres" and row_key) else 0,
            allow_direct_duckdb=allow_direct,
            fallback_reason=fallback_reason,
        )
        result = await stream(statement, ctx, builder)
        if not isinstance(result, LocalArrowResult):
            result.activate(source.result_ttl, target)
            ctx._unclaimed.append(result.retire)
        return result

    result: Query[ResultHandle] = Query(open_result, inputs=plan, namespace=(source.dialect, "result", object()))
    chosen = State[tuple[str, dict[int, Any]]](("", {}))

    def selection() -> dict[int, Any]:
        version, mapping = chosen()
        return mapping if result().ref == version else {}

    picked = Derived(selection)

    def decode(raw: Any) -> tuple[str, dict[int, Any]]:
        if not isinstance(raw, dict) or result.status != "ready":
            raise ValueError("Invalid selection.")
        handle = result.peek()
        selection = raw.get("selection")
        if raw.get("data_version") != handle.ref or not isinstance(selection, dict):
            raise ValueError("Stale selection.")
        rows = selection.get("rows")
        if (
            not isinstance(rows, list)
            or len(rows) > MAX_KEYS
            or any(type(i) is not int for i in rows)
            or len(set(rows)) != len(rows)
            or selection.get("columns")
            or selection.get("cells")
        ):
            raise ValueError("Invalid remote selection.")
        if handle.expired:
            raise ValueError("Expired result.")
        if isinstance(handle, LocalArrowResult):
            if handle.ids is None or any(i < 0 or i >= handle.base.rows for i in rows):
                raise ValueError("Invalid local selection.")
            return handle.ref, {i: handle.ids[i] for i in sorted(rows)}
        with handle.key_lock:
            retained = picked.peek()
            if not all(i in retained or i in handle.keys for i in rows):
                raise ValueError("Only displayed rows may be selected.")
            values = {
                i: retained[i] if i in retained else handle.keys[i]
                for i in sorted(rows)
            }
            return handle.ref, values

    def render(fields: Props) -> Props:
        result = fields["result"]
        out = {
            **props,
            "ref": result.ref,
            "data_version": result.ref,
            "remote": True,
            "rows": result.base.rows,
            "_handle": result,
            "columns": [
                {
                    "name": n,
                    "type": str(result.base.schema.field(n).type),
                    **(column_config[n] if column_config and n in column_config else {}),
                }
                for n in result.names
            ],
        }
        out["result_backend"] = result.backend
        if isinstance(result, LocalArrowResult):
            out.pop("_handle")
            out.update(ref=result.table_ref, blob=result.blob, remote=False)
        if row_key is not None:
            with result.key_lock:
                result._pinned = {value: i for i, value in fields["picked"].items()}
            out.update(
                row_key=row_key,
                selection_mode="multi-row",
                selection_limit=MAX_KEYS,
                value={"selection": {"rows": list(fields["picked"])}},
            )
        return out

    control = Control(chosen, decode, lambda v: v, False, False) if row_key else None
    ident = screen.element(
        "dataframe",
        {"result": result, "picked": picked},
        filter_inputs=data.filter_inputs,
        control=control,
        render=render,
        key=key,
        span=span,
    )
    screen.renew[ident] = data.refresh if data._epoch.as_of is not None else result.refresh
    return ident, Derived(
        lambda: Selection(tuple(picked().values()))
    ) if row_key else None
