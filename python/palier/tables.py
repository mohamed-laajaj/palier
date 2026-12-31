"""Everything tabular becomes an Arrow table, then bytes for the server."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

import pyarrow as pa

from .errors import PalierError
from .hashing import DOMAIN_TABLE, Hasher


def _numpy_col_to_arrow(arr: Any) -> pa.Array:
    """Convert a 1-D NumPy array to Arrow directly when possible; fall back for object dtypes."""
    if getattr(arr, "dtype", None) == object:
        items = arr.tolist()
        try:
            return pa.array(items)
        except (pa.ArrowInvalid, pa.ArrowTypeError):
            return pa.array([None if x is None else str(x) for x in items])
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
    table = _to_arrow(value, index)
    if len(set(table.column_names)) != table.num_columns:
        raise PalierError("Tables need unique column names.")
    return table


def _to_arrow(value: Any, index: bool = True) -> pa.Table:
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
        mixed = {c: frame[c].astype(str) for c in frame.columns if frame[c].dtype == object}
        return pa.Table.from_pandas(frame.assign(**mixed), preserve_index=False).replace_schema_metadata()


def ipc_buffer(table: pa.Table) -> tuple[str, pa.Buffer]:
    """Content-addressed IPC without copying a known table into Python bytes."""
    sink = pa.BufferOutputStream()
    with pa.ipc.new_stream(sink, table.schema) as writer:
        writer.write_table(table)
    data = sink.getvalue()
    return Hasher(DOMAIN_TABLE).bytes_field(b"IPC", memoryview(data)).hexdigest(), data


def table_view(data: Any) -> pa.Table:
    """Expose data columns only. Selections use the declared row key, never a hidden index."""
    return to_arrow(data, index=False)
