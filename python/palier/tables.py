"""Everything tabular becomes an Arrow table, then bytes for the server."""

from __future__ import annotations

import math
import struct
import threading
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from decimal import Decimal
from typing import Any

import pyarrow as pa

from .errors import PalierError
from .hashing import DOMAIN_TABLE, Hasher
from .knobs import env_int

DEFER_IPC_BYTES = 4 << 20
_ipc_gate = threading.Condition()
_ipc_reserved = 0


@contextmanager
def ipc_credit(size: int) -> Iterator[None]:
    """Bound concurrent large Arrow encodes; an oversize table runs alone.

    This is based on logical Arrow bytes, not a limit on process RSS. Never
    hold the condition while encoding, sending or handling a control frame.
    """
    global _ipc_reserved
    if size < DEFER_IPC_BYTES:
        yield
        return
    limit = env_int("PALIER_IPC_BUDGET_BYTES", default=64 << 20, minimum=1, maximum=1 << 30)
    charge = min(size, limit)
    with _ipc_gate:
        _ipc_gate.wait_for(lambda: _ipc_reserved + charge <= limit)
        _ipc_reserved += charge
    try:
        yield
    finally:
        with _ipc_gate:
            _ipc_reserved -= charge
            _ipc_gate.notify_all()



def duckdb_schema(schema: pa.Schema, columns: frozenset[str] | None = None) -> pa.Schema:
    """DuckDB reserves two otherwise valid Arrow nanosecond timestamps for infinity."""
    return pa.schema([
        field.with_metadata({**(field.metadata or {}), b"palier:logical": b"duckdb:timestamp_ns"})
        if field.type == pa.timestamp("ns") and (columns is None or field.name in columns) else field
        for field in schema
    ], metadata=schema.metadata)


def duckdb_table(table: pa.Table, columns: frozenset[str] | None = None) -> pa.Table:
    schema = duckdb_schema(table.schema, columns)
    return table if table.schema.equals(schema, check_metadata=True) else table.cast(schema)


def is_duckdb_timestamp(field: pa.Field) -> bool:
    return (field.type == pa.timestamp("ns")
            and (field.metadata or {}).get(b"palier:logical") == b"duckdb:timestamp_ns")


def _is_missing(value: Any, pd: Any = None) -> bool:
    """Return True for scalar missing markers without tripping on non-scalar objects."""
    if value is None:
        return True
    if isinstance(value, float):
        return math.isnan(value)
    if isinstance(value, Decimal):
        return value.is_nan()
    if pd is not None:
        return bool(pd.api.types.is_scalar(value) and pd.isna(value))
    if type(value).__module__.startswith("pandas."):
        # A NumPy object column can carry pandas sentinels as well as text.
        import pandas

        return value is pandas.NA or value is pandas.NaT
    if type(value).__module__.startswith("numpy") and getattr(value, "ndim", 0) == 0:
        import numpy as np

        if isinstance(value, np.floating):
            return bool(np.isnan(value))
        if isinstance(value, (np.datetime64, np.timedelta64)):
            return bool(np.isnat(value))
    return False


def _numpy_col_to_arrow(arr: Any) -> pa.Array:
    """Convert a 1-D NumPy array to Arrow directly when possible; fall back for object dtypes."""
    if getattr(arr, "dtype", None) == object:
        items = arr.tolist()
        try:
            return pa.array(items)
        except (pa.ArrowInvalid, pa.ArrowTypeError):
            return pa.array([None if _is_missing(x) else str(x) for x in items], type=pa.string())
    try:
        return pa.array(arr)
    except (pa.ArrowInvalid, pa.ArrowTypeError):
        return pa.array(arr.tolist())


def _as_table(obj: Any) -> pa.Table:
    if isinstance(obj, pa.Table):
        return obj
    if isinstance(obj, pa.RecordBatch):
        return pa.Table.from_batches([obj])
    return pa.table(obj)


def _column_names(keys: Iterable[Any]) -> list[str]:
    names = [str(key) for key in keys]
    if len(set(names)) != len(names):
        raise PalierError("Tables need unique column names after conversion to text.")
    return names


def _from_records(rows: list[dict[Any, Any]] | tuple[dict[Any, Any], ...]) -> pa.Table:
    seen: set[tuple[str, Any]] = set()
    out: dict[str, list[Any]] = {}
    count = len(rows)
    for idx, row in enumerate(rows):
        for key, cell in row.items():
            name = str(key)
            # Match both the original key and the display name. In Python
            # 1 == True, but those two keys must not borrow each other's cells.
            if name not in out:
                seen.add((name, key))
                out[name] = [None] * count
            elif (name, key) not in seen:
                raise PalierError("Tables need unique column names after conversion to text.")
            out[name][idx] = cell
    return pa.table(out)


def to_arrow(value: Any, index: bool = True) -> pa.Table:
    if hasattr(value, "data") and hasattr(value.data, "columns") and type(value).__name__ == "Styler":
        value = value.data
    if isinstance(value, pa.Table):
        return value
    if isinstance(value, pa.RecordBatch):
        return pa.Table.from_batches([value])
    if value is None:
        return pa.table({})

    mod = type(value).__module__

    # Polars: zero-copy Arrow path, never touches .to_pandas().
    if mod.startswith("polars"):
        if hasattr(value, "collect") and not hasattr(value, "to_arrow"):  # LazyFrame
            value = value.collect()
        if hasattr(value, "to_frame") and not hasattr(value, "columns"):  # Series
            value = value.to_frame()
        return _as_table(value.to_arrow())

    # DuckDB relations and generic Arrow-capable objects (skip Pandas so _from_pandas handles index/mixed dtypes).
    if not mod.startswith("pandas"):
        if mod.split(".")[0] in ("duckdb", "_duckdb") and hasattr(value, "to_arrow_table"):
            return duckdb_table(value.to_arrow_table())
        if callable(getattr(value, "arrow", None)):
            return _as_table(value.arrow())
        if callable(getattr(value, "to_arrow", None)):
            return _as_table(value.to_arrow())
        if hasattr(value, "__arrow_c_stream__"):
            return pa.table(value)
        if hasattr(value, "__arrow_c_array__"):
            try:
                return pa.table(value)
            except (pa.ArrowInvalid, pa.ArrowTypeError):
                return pa.table({"value": pa.array(value)})

    # NumPy 1-D / 2-D arrays: direct buffer conversion with object-dtype fallback.
    if mod.startswith("numpy") and hasattr(value, "ndim"):
        if value.ndim == 1:
            return pa.table({"0": _numpy_col_to_arrow(value)})
        if value.ndim == 2:
            return pa.table({str(i): _numpy_col_to_arrow(value[:, i]) for i in range(value.shape[1])})

    # Pandas Series / DataFrame.
    if mod.startswith("pandas"):
        if hasattr(value, "to_frame") and not hasattr(value, "columns"):
            value = value.to_frame()
        return _from_pandas(value, index)

    if hasattr(value, "to_frame") and not hasattr(value, "columns"):
        value = value.to_frame()
    if isinstance(value, dict):
        names = _column_names(value)
        return pa.table({name: list(column) for name, column in zip(names, value.values(), strict=True)})
    if isinstance(value, (list, tuple)):
        if value and all(isinstance(row, dict) for row in value):
            return _from_records(value)
        return pa.table({"value": list(value)})
    raise PalierError(f"Cannot show a {type(value).__name__} as a table.")


def _from_pandas(frame: Any, index: bool) -> pa.Table:
    import pandas as pd

    columns = _column_names(frame.columns)
    if index and not isinstance(frame.index, pd.RangeIndex):
        existing = set(columns)
        names = []
        for i, n in enumerate(frame.index.names):
            base = str(n) if n is not None else f"index{i or ''}"
            name = base
            while name in existing or name in names:
                name = f"{name}_index"
            names.append(name)
        frame = frame.set_axis(frame.index.set_names(names), axis=0).reset_index()
        columns = _column_names(frame.columns)
    frame = frame.set_axis(columns, axis=1)
    try:
        return pa.Table.from_pandas(frame, preserve_index=False).replace_schema_metadata()
    except (pa.ArrowInvalid, pa.ArrowTypeError):  # columns of mixed types
        arrays = []
        for name in frame.columns:
            series = frame[name]
            try:
                arr = pa.Array.from_pandas(series)
            except (pa.ArrowInvalid, pa.ArrowTypeError):
                arr = pa.array(
                    [None if _is_missing(v, pd) else str(v) for v in series.tolist()],
                    type=pa.string(),
                )
            arrays.append(arr)
        return pa.Table.from_arrays(arrays, names=list(frame.columns))


def ipc_bytes(table: pa.Table) -> pa.Buffer:
    """Serialize an Arrow table to a chunked IPC stream buffer without computing a content ref."""
    sink = pa.BufferOutputStream()
    with pa.ipc.new_stream(sink, table.schema) as writer:
        writer.write_table(table, max_chunksize=65_536)
    return sink.getvalue()


def fast_table_ref(table: pa.Table) -> str | None:
    """Compute a zero-copy content ref from raw Arrow buffers when chunks have zero offset.

    Returns ``None`` for sliced, dictionary, or nested columns so callers fall back
    to canonical IPC hashing.
    """
    hasher = Hasher(DOMAIN_TABLE)
    schema_buf = table.schema.serialize()
    hasher.bytes_field(b"SCHEMA", memoryview(schema_buf))
    hasher.bytes_field(b"ROWS", struct.pack("<Q", table.num_rows))
    for col in table.columns:
        hasher.bytes_field(b"CHUNKS", struct.pack("<I", col.num_chunks))
        for chunk in col.chunks:
            kind = chunk.type
            if chunk.offset != 0 or pa.types.is_nested(kind) or pa.types.is_dictionary(kind):
                return None
            hasher.bytes_field(b"META", struct.pack("<QQ", len(chunk), chunk.null_count))
            for buf in chunk.buffers():
                if buf is None:
                    hasher.bytes_field(b"BUF", b"")
                else:
                    hasher.bytes_field(b"BUF", memoryview(buf))
    return hasher.hexdigest()


def ipc_buffer(table: pa.Table) -> tuple[str, pa.Buffer]:
    """Content-addressed IPC without copying a known table into Python bytes."""
    data = ipc_bytes(table)
    return Hasher(DOMAIN_TABLE).bytes_field(b"IPC", memoryview(data)).hexdigest(), data


def table_view(data: Any) -> pa.Table:
    """Expose data columns only. Selections use the declared row key, never a hidden index."""
    table = to_arrow(data, index=False)
    if len(set(table.column_names)) != table.num_columns:
        raise PalierError("Tables need unique column names.")
    return table
