"""Preserve Arrow Decimal256 across engines with narrower decimal support."""

from __future__ import annotations

from typing import Any

import pyarrow as pa
import pyarrow.compute as pc


def _portable(kind: Any) -> Any:
    if pa.types.is_decimal256(kind):
        return pa.string()
    if pa.types.is_struct(kind):
        return pa.struct([field.with_type(_portable(field.type)) for field in kind])
    if pa.types.is_list(kind) or pa.types.is_large_list(kind):
        make = pa.list_ if pa.types.is_list(kind) else pa.large_list
        return make(kind.value_field.with_type(_portable(kind.value_type)))
    return kind


def storage_schema(schema: Any) -> Any:
    fields = [field.with_type(_portable(field.type)) for field in schema]
    return pa.schema(fields, metadata=schema.metadata)


def _fixed(array: Any) -> Any:
    """Fixed scale, even below 1e-6. No conversion through Python floats or decimal context."""
    scale = array.type.scale
    if scale <= 0:
        return array.cast(pa.string())
    raw = array.view(pa.decimal256(76, 0)).cast(pa.string())
    negative = pc.starts_with(raw, pattern="-")
    digits = pc.utf8_lpad(
        pc.if_else(negative, pc.utf8_slice_codeunits(raw, 1), raw),
        width=scale + 1,
        padding="0",
    )
    return pc.binary_join_element_wise(
        pc.if_else(negative, "-", ""),
        pc.utf8_slice_codeunits(digits, 0, -scale),
        ".",
        pc.utf8_slice_codeunits(digits, -scale),
        "",
    )


def portable(table: Any, schema: Any = None) -> Any:
    """DuckDB would convert wide decimals to DOUBLE; Polars cannot import Int256."""
    if schema is None:
        schema = storage_schema(table.schema)
    if table.schema == schema:
        return table
    columns = []
    for field, column in zip(schema, table.columns, strict=True):
        if pa.types.is_decimal256(column.type):
            column = pa.chunked_array(
                [_fixed(chunk) for chunk in column.chunks], type=pa.string()
            )
        elif field.type != column.type:
            column = column.cast(field.type)
        columns.append(column)
    return pa.Table.from_arrays(columns, schema=schema)
