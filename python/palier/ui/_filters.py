"""Typed HTTP column predicates. SQL identifiers come from the public result schema."""

from __future__ import annotations

import math
import re
from collections.abc import Iterable
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal, InvalidOperation, localcontext
from importlib import import_module
from typing import Any

import pyarrow as pa


class InvalidFilter(ValueError):
    """Report a bad request, not a backend failure or a different predicate."""


def numeric_text(field: Any) -> bool:
    return pa.types.is_string(field.type) and (field.metadata or {}).get(b"palier:logical") == b"numeric"


def decimal_key(text: str) -> str:
    """Lexicographic key for a variable-scale PostgreSQL NUMERIC stored in Parquet."""
    n = Decimal(text)
    if n.is_nan():
        return "5"
    if n.is_infinite():
        return "0" if n.is_signed() else "4"
    if not n:
        return "2"
    digits = "".join(map(str, n.as_tuple().digits)).rstrip("0")
    # PostgreSQL supports up to 131072 integral and 16383 fractional digits.
    exponent = n.adjusted()
    if n.is_signed():
        return f"1{200000-exponent:06d}" + digits.translate(_COMPLEMENT) + ":"
    return f"3{200000+exponent:06d}" + digits


_COMPLEMENT = str.maketrans("0123456789", "9876543210")
_NUMBER = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?")


def _threshold(dtype: Any, op: str, number: Decimal) -> tuple[str, Decimal] | bool:
    """Round toward a valid comparison, never round the data or an equality."""
    if pa.types.is_integer(dtype):
        scale, precision = 0, 20
        top = 1 << (dtype.bit_width - int(pa.types.is_signed_integer(dtype)))
        lo, hi = (0 if pa.types.is_unsigned_integer(dtype) else -top), top - 1
    else:
        scale, precision = dtype.scale, dtype.precision
        with localcontext() as ctx:
            ctx.prec = precision
            hi = Decimal(10**precision - 1).scaleb(-scale)
            lo = -hi
    if number < lo or number > hi:
        return op in (">", ">=") if number < lo else op in ("<", "<=")
    with localcontext() as ctx:
        ctx.prec = precision
        above = op in (">", ">=")
        bound = number.quantize(Decimal(1).scaleb(-scale), rounding=ROUND_CEILING if above else ROUND_FLOOR)
        if number != bound:
            if op == "=":
                return False
            op = ">=" if above else "<="
        return op, bound


def predicates(
    dialect: str, schema: Any, columns: list[str], text: str, filters: Iterable[Any], params: list[Any],
) -> list[str]:
    """Bind every literal; only whitelisted operators and schema-derived types enter SQL."""
    def bind(value: Any, kind: str = "STRING") -> str:
        if dialect == "bigquery":
            name = f"s{len(params)}"
            params.append(import_module("google.cloud.bigquery").ScalarQueryParameter(name, kind, value))
            return "@" + name
        params.append(value)
        return "?" if dialect == "duckdb" else "$" + str(len(params))

    def string(i: int) -> str:
        col = columns[i]
        if dialect == "bigquery":
            return col if pa.types.is_string(schema.field(i).type) else f"TO_JSON_STRING({col})"
        return f"{col}::text" if dialect == "postgres" else f"CAST({col} AS VARCHAR)"

    def match(i: int, right: str, exact: bool) -> str:
        left = f"lower({string(i)})"
        right = f"lower({right}::text)" if dialect == "postgres" else f"lower({right})"
        return f"{left} = {right}" if exact else f"strpos({left}, {right}) > 0"

    terms = []
    if text:
        # PostgreSQL and BigQuery can reference the same parameter many times.
        marker = None if dialect == "duckdb" else bind(text)
        matches = (match(i, marker or bind(text), False) for i in range(len(columns)))
        terms.append("(" + " OR ".join(matches) + ")")
    for index, op, raw in filters:
        if not 0 <= index < len(columns) or op not in ("", "=", ">", "<", ">=", "<="):
            raise InvalidFilter
        field = schema.field(index)
        col, dtype = columns[index], field.type
        if pa.types.is_dictionary(dtype):
            dtype = dtype.value_type
        logical = numeric_text(field)
        if not op:
            terms.append(match(index, bind(raw), False))
            continue
        if not (logical or pa.types.is_integer(dtype) or pa.types.is_decimal(dtype) or pa.types.is_floating(dtype)):
            if op != "=":
                raise InvalidFilter
            terms.append(match(index, bind(raw), True))
            continue
        if not _NUMBER.fullmatch(raw):
            terms.append("FALSE")
            continue
        try:
            number = Decimal(raw)
        except InvalidOperation as exc:
            raise InvalidFilter from exc
        if pa.types.is_floating(dtype):
            if not math.isfinite(float(number)):
                raise InvalidFilter
            sql_type = "REAL" if dtype.bit_width == 32 else "FLOAT64" if dialect == "bigquery" else "DOUBLE PRECISION"
            marker = f"CAST({bind(float(number), 'FLOAT64')} AS {sql_type})"
        else:
            if logical:
                # Bound both the driver's variable-scale numeric encoding and
                # the exponent prefix in decimal_key to PostgreSQL's domain.
                if number.adjusted() >= 131072 or int(number.as_tuple().exponent) < -16383:
                    raise InvalidFilter
            else:
                threshold = _threshold(dtype, op, number)
                if isinstance(threshold, bool):
                    terms.append(f"{col} IS NOT NULL" if threshold else "FALSE")
                    continue
                op, number = threshold
            if pa.types.is_integer(dtype):
                marker = bind(int(number), "INT64")
            elif dialect == "postgres":
                marker = bind(number) + "::numeric"
            elif dialect == "bigquery":
                marker = bind(number, "BIGNUMERIC" if pa.types.is_decimal256(dtype) else "NUMERIC")
            elif logical or pa.types.is_decimal256(dtype):
                col = f"palier_decimal_key({col})"
                marker = bind(decimal_key(str(number)))
            else:
                marker = f"CAST({bind(str(number))} AS DECIMAL({dtype.precision},{dtype.scale}))"
        terms.append(f"{col} {op} {marker}")
    return terms
