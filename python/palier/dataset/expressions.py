"""Small, closed expression language shared by Polars and the SQL compiler."""

from __future__ import annotations

import operator
from dataclasses import dataclass
from typing import Any

from ..reactive import Signal

COMPARE = {
    ">": operator.gt,
    "<": operator.lt,
    ">=": operator.ge,
    "<=": operator.le,
    "<>": operator.ne,
}
ARITHMETIC = {
    "+": operator.add,
    "-": operator.sub,
    "*": operator.mul,
    "/": operator.truediv,
}


@dataclass(frozen=True)
class Predicate:
    op: str
    args: tuple[Any, ...]

    def resolve(self) -> Predicate:
        values = tuple(v() if isinstance(v, Signal) else v for v in self.args)
        if (
            self.op == "between"
            and len(values) == 1
            and isinstance(values[0], (list, tuple))
        ):
            values = tuple(values[0])
        if self.op == "between":
            if len(values) != 2 or any(v is None for v in values):
                raise ValueError("between needs two inclusive bounds.")
        elif (
            self.op not in COMPARE
            or len(values) != 1
            or (values[0] is None and self.op != "<>")
        ):
            raise ValueError("Invalid comparison.")
        return Predicate(self.op, values)


def between(low: Any, high: Any = None) -> Predicate:
    """Filter on an inclusive range: d.where(price=p.between(2, 8)).

    Also takes one pair of bounds, or a signal holding one, such as a p.date range.
    """
    return Predicate("between", (low,) if high is None else (low, high))


def gt(value: Any) -> Predicate:
    """Filter for values greater than value: d.where(price=p.gt(10)). value may be a signal."""
    return Predicate(">", (value,))


def gte(value: Any) -> Predicate:
    """Filter for values at least value: d.where(price=p.gte(10)). value may be a signal."""
    return Predicate(">=", (value,))


def lt(value: Any) -> Predicate:
    """Filter for values less than value: d.where(price=p.lt(10)). value may be a signal."""
    return Predicate("<", (value,))


def lte(value: Any) -> Predicate:
    """Filter for values at most value: d.where(price=p.lte(10)). value may be a signal."""
    return Predicate("<=", (value,))


def ne(value: Any) -> Predicate:
    """Filter for values other than value; p.ne(p.NULL) keeps the non-null rows."""
    return Predicate("<>", (value,))


@dataclass(frozen=True)
class Expr:
    op: str
    left: Any
    right: Any = None

    def __add__(self, value: Any) -> Expr:
        return Expr("+", self, value)

    def __sub__(self, value: Any) -> Expr:
        return Expr("-", self, value)

    def __mul__(self, value: Any) -> Expr:
        return Expr("*", self, value)

    def __truediv__(self, value: Any) -> Expr:
        return Expr("/", self, value)

    def __radd__(self, value: Any) -> Expr:
        return Expr("+", value, self)

    def __rsub__(self, value: Any) -> Expr:
        return Expr("-", value, self)

    def __rmul__(self, value: Any) -> Expr:
        return Expr("*", value, self)

    def __rtruediv__(self, value: Any) -> Expr:
        return Expr("/", value, self)


def col(name: str) -> Expr:
    """A column inside d.with_columns, combined with + - * /: p.col("price") * p.col("quantity")."""
    if not isinstance(name, str) or not name:
        raise ValueError("Expected a column name.")
    return Expr("column", name)


def compile_expr(
    value: Any, *, pl: Any = None, sql: Any = None, schema: Any = None,
    signature: list[Any] | None = None, operand: bool = False,
) -> Any:
    if isinstance(value, Signal):
        value = value()
    if signature is not None:
        # A prefix tree with tagged operators/columns/literals, using the
        # exact resolved operands of this evaluation, not Signal identities.
        if isinstance(value, Expr):
            signature.append(("column", value.left) if value.op == "column" else ("op", value.op))
        else:
            signature.append(("literal", value))
    if not isinstance(value, Expr):
        return sql.literal(value) if sql else pl.lit(value)
    if value.op == "column":
        if sql:
            field = sql.ident(value.left)
            if operand and schema is not None and value.left in schema:
                return f"CAST({field} AS BIGINT)"
            return field
        field = pl.col(value.left)
        # Promote *before* arithmetic, not after a product or unsigned
        # subtraction has wrapped. A plain column alias keeps its dtype.
        if operand and schema is not None and schema[value.left] in (
            pl.Int8, pl.Int16, pl.Int32, pl.UInt8, pl.UInt16, pl.UInt32,
        ):
            return field.cast(pl.Int64)
        return field
    op = ARITHMETIC[value.op]
    a = compile_expr(value.left, pl=pl, sql=sql, schema=schema, signature=signature, operand=True)
    b = compile_expr(value.right, pl=pl, sql=sql, schema=schema, signature=signature, operand=True)
    if sql:
        if value.op == "/":
            float_type = {
                "postgres": "DOUBLE PRECISION",
                "bigquery": "FLOAT64",
            }.get(getattr(getattr(sql, "source", None), "dialect", ""), "DOUBLE")
            return f"(CAST({a} AS {float_type}) / NULLIF(CAST({b} AS {float_type}), 0))"
        return f"({a} {value.op} {b})"
    if value.op == "/":
        # Polars evaluates both branches of a when(). Null out zero *before*
        # dividing and avoid Decimal/Decimal rounding to the dividend's scale.
        divisor = pl.when(b != 0).then(b.cast(pl.Float64)).otherwise(None)
        return a.cast(pl.Float64) / divisor
    return op(a, b)
