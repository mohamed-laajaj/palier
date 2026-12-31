"""Local relational plans. Only a view that needs rows materializes its frame."""

from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import Future
from dataclasses import dataclass
from datetime import date, datetime
from decimal import (
    MAX_EMAX,
    MIN_EMIN,
    ROUND_HALF_EVEN,
    Context,
    Decimal,
    InvalidOperation,
)
from functools import lru_cache
from pathlib import Path
from typing import Any

from ..reactive import Derived, ReactiveError, Signal
from ..reactive.owner import current_owner, evaluating, mounting
from ..reactive.signal import structural_reads
from ..tables import duckdb_table, is_duckdb_timestamp, to_arrow
from ..validation import _numeric_scalar
from . import measures
from .expressions import COMPARE, Expr, Predicate, compile_expr
from .measures import Measure, Operation
from .parquet import ParquetPool, Plan
from .selection import ALL, NULL, Selection

__all__ = ["ALL", "NULL", "Dataset", "Selection", "local"]


def _polars() -> Any:
    try:
        import polars
    except ImportError as exc:
        raise ImportError("p.data requires Polars. Install palier[data].") from exc
    return polars


@lru_cache(maxsize=1)
def _decimal_is_in_mode() -> str:
    """Detect the fastest lossless Decimal membership strategy supported by the installed Polars."""
    pl = _polars()
    sample = pl.DataFrame({"x": [Decimal("0.00")]}, schema_overrides={"x": pl.Decimal(12, 2)}).lazy()
    try:
        sample.filter(pl.col("x").is_in([Decimal("0.00")])).collect()
        return "list"
    except pl.exceptions.InvalidOperationError:
        pass
    try:
        rhs = pl.Series([Decimal("0.00")], dtype=pl.Decimal(12, 2)).implode()
        sample.filter(pl.col("x").is_in(rhs)).collect()
        return "implode"
    except pl.exceptions.InvalidOperationError:
        return "string"


def _exact_decimal_choices(choices: list[Any], dtype: Any) -> list[Decimal]:
    """Filter and rescale numeric constants without rounding finer scales or overflowing Decimal128."""
    # Use the column's precision, not the caller's arithmetic context (which
    # can be narrower, or trap Inexact). Never round a key to another key.
    # Unspecified fields would inherit the process-wide DefaultContext.
    ctx = Context(prec=dtype.precision or 38, rounding=ROUND_HALF_EVEN, Emin=MIN_EMIN, Emax=MAX_EMAX,
                  capitals=1, clamp=0, flags=[], traps=[InvalidOperation])
    quantum = Decimal((0, (1,), -dtype.scale))
    exact: dict[Decimal, None] = {}
    for value in choices:
        dec = value if isinstance(value, Decimal) else Decimal(str(value))
        if not dec.is_finite():
            continue
        try:
            scaled = dec.quantize(quantum, context=ctx)
        except InvalidOperation:
            continue  # would overflow the column
        if scaled == dec:
            exact[scaled.copy_abs() if scaled.is_zero() else scaled] = None
    return list(exact)


def _decimal_membership(pl: Any, field: Any, choices: list[Decimal], dtype: Any) -> Any:
    if not choices:
        return pl.lit(False)
    mode = _decimal_is_in_mode()
    if mode == "list":
        return field.is_in(choices)
    if mode == "implode":
        return field.is_in(pl.Series(choices, dtype=dtype).implode())
    labels = [format(value, f".{dtype.scale}f") for value in choices]
    return field.cast(pl.String).is_in(labels)


def _condition(condition: Any) -> Any:
    """Resolve signals once, for both the predicate and its exact share key."""
    value = condition() if isinstance(condition, Signal) else condition
    if isinstance(value, Predicate):
        return value.resolve()
    if isinstance(value, Selection):
        return ALL if not value and value.empty == "all" else value.keys
    return tuple(value) if isinstance(value, (tuple, list, set, frozenset)) else value


def _is_temporal(value: Any) -> bool:
    if isinstance(value, (date, datetime)):
        return True
    if isinstance(value, Predicate):
        return any(isinstance(arg, (date, datetime)) for arg in value.args)
    if isinstance(value, tuple):
        return any(isinstance(item, (date, datetime)) for item in value)
    return False


def _csv_separator_hint(schema: Any) -> str:
    names = list(schema.names())
    if len(names) == 1 and ";" in names[0]:
        return (
            " The CSV header was read as a single column containing ';'. "
            "Load it explicitly with Polars (for example "
            "pl.scan_csv(..., separator=';', decimal_comma=True, try_parse_dates=True)) "
            "or convert it to Parquet."
        )
    return ""


def _check_plan_context(operation: str) -> None:
    if evaluating.get() is not None:
        raise ReactiveError(
            f"Cannot build a dataset plan ({operation}) inside @p.derived. "
            f"Declare the plan outside @p.derived, then read it inside with .to_polars() or a measure signal."
        )


def _predicate(field: Any, value: Any, dtype: Any = None, *, column: str = "") -> Any:
    pl = _polars()
    if dtype is not None and dtype == pl.String and _is_temporal(value):
        raise ValueError(
            f"Column {column!r} is text (String), not a date/datetime, so it cannot be filtered with a date value. "
            f"Parse dates explicitly with Polars (for example pl.scan_csv(..., try_parse_dates=True) or "
            f"pl.col({column!r}).str.to_date(...)) or use a typed Parquet file."
        )
    if value is ALL:
        return pl.lit(True)
    if value is NULL or value is None:
        return field.is_null()
    if isinstance(value, Predicate):
        # A weakly typed float literal can be narrowed to the column's
        # Float32 precision. Keep interval edges at their computed precision.
        def bound(v: Any) -> Any:
            return pl.lit(v, dtype=pl.Float64) if isinstance(v, float) else pl.lit(v)

        if value.op == "between":
            return field.is_between(*(bound(v) for v in value.args))
        if value.args[0] is None or value.args[0] is NULL:
            if value.op != "<>":
                raise ValueError("Only ne() accepts NULL.")
            return field.is_not_null()
        return COMPARE[value.op](field, bound(value.args[0]))
    if isinstance(value, tuple):
        # In particular, an empty permissions list must not remove the filter.
        choices = [item for item in value if item is not NULL and item is not None]
        include_null = len(choices) != len(value)
        if dtype is not None and choices and all(type(v) in (float, int, Decimal) for v in choices):
            # Match constants to the column, not the reverse: converting
            # 64-bit IDs to floats would collapse distinct keys above 2**53.
            if dtype.is_integer():
                choices = [int(v) for v in choices if type(v) is int or (
                    type(v) is float and v.is_integer()
                ) or (isinstance(v, Decimal) and v.is_finite() and v == v.to_integral_value())]
            elif dtype.is_float():
                choices = [float(v) for v in choices]
            elif dtype.is_decimal():
                exact = _exact_decimal_choices(choices, dtype)
                expr = _decimal_membership(pl, field, exact, dtype)
                return expr | field.is_null() if include_null else expr
        expr = field.is_in(choices) if choices else pl.lit(False)
        return expr | field.is_null() if include_null else expr
    if dtype is not None and dtype.is_decimal() and type(value) in (float, int, Decimal):
        exact = _exact_decimal_choices([value], dtype)
        return field == pl.lit(exact[0]) if exact else pl.lit(False)
    return field == pl.lit(value)


def _expression(measure: Measure, schema: Any) -> Any:
    pl = _polars()
    if measure.column is None:
        return pl.len().cast(pl.Int64)
    if measure.column not in schema:
        raise ValueError(f"Unknown column {measure.column!r}.{_csv_separator_hint(schema)}")
    field = pl.col(measure.column)
    # A perfectly ordinary ledger of Int32 cents can overflow before display.
    if measure.operation == "sum" and schema[measure.column] in (pl.Int32, pl.UInt32):
        field = field.cast(pl.Int64)
    if measure.operation == "sum" and measure.preserve_null:
        if schema[measure.column] == pl.Null:
            return pl.lit(None, dtype=pl.Float64)
        return pl.when(field.count() > 0).then(field.sum()).otherwise(None)
    if measure.operation == "count_distinct":
        return field.drop_nulls().n_unique().cast(pl.Int64)
    if measure.operation == "count":
        return field.count().cast(pl.Int64)
    if measure.operation == "quantile":
        return field.quantile(measure.fraction, interpolation="linear")
    return getattr(field, measure.operation)()


class _Aggregates:
    """One named Polars projection per view. Downstream scalars still cut off independently."""

    def __init__(self, dataset: Dataset) -> None:
        self.dataset = dataset
        self.expressions: dict[Measure, str] = {}
        self.values = Derived(self._compute)
        self.values.kind = "aggregate"

    def _compute(self) -> tuple[dict[str, Any], dict[str, str]]:
        data = self.dataset
        source = data._input()
        plan = source.lazy
        schema = plan.collect_schema()
        projections = []
        results: dict[str, Any] = {}
        errors: dict[str, str] = {}
        for measure, name in self.expressions.items():
            try:
                expr = _expression(measure, schema).alias(name)
                # Resolve only metadata. A misspelled metric must not disable
                # every valid sibling just because they share a projection.
                plan.select(expr).collect_schema()
                projections.append(expr)
            except (ValueError, _polars().exceptions.PolarsError) as exc:
                errors[name] = str(exc)
        if projections:
            data._work.aggregate_plans += 1
            data._work.aggregates += len(projections)
            results.update(data._collect(plan.select(projections), source.scan).row(0, named=True))
        return results, errors

    def add(self, measure: Measure) -> Derived[Any]:
        name = self.expressions.setdefault(measure, f"_a{len(self.expressions)}")

        def read() -> Any:
            results, errors = self.values()
            if name in errors:
                raise ValueError(errors[name])
            return results[name]

        result = MeasureValue(read)
        result.filter_inputs = self.dataset.filter_inputs
        result.kind = measure.operation
        return result


@dataclass(frozen=True)
class RowMap:
    """Positions into one exact version of an already materialized parent."""

    version: int
    size: int
    indices: Any


class MeasureValue(Derived[Any]):
    """Direct aggregates keep their row scope. An arbitrary formula need not."""

    filter_inputs: frozenset[int] = frozenset()


class Analytics:
    """Scalar and conversion APIs common to local and remote plans (not row reuse)."""

    frame: Derived[Any]
    filter_inputs: frozenset[int] = frozenset()

    def _filtered_by(self, filters: dict[str, Any]) -> frozenset[int]:
        # Record only direct where() operands, not a title, a colour, a
        # comparison against a total or an arbitrary transitive dependency.
        # No signal reads, extra subscriptions or values in the plan key.
        return self.filter_inputs.union(v.id for v in filters.values() if isinstance(v, Signal))

    def _aggregate(self, measure: Measure) -> Derived[Any]:
        raise NotImplementedError

    def aggregate(self, **named: Measure) -> dict[str, Derived[Any]]:
        """Declare related signals together: d.aggregate(total=p.sum("ca"), rows=p.count())."""
        if not named or not all(isinstance(item, Measure) for item in named.values()):
            raise ValueError("Expected named measures such as total=p.sum('ca').")
        return {key: self._aggregate(spec) for key, spec in named.items()}

    def count(self) -> Derived[int]:
        return self._aggregate(measures.count())

    def sum(self, column: str) -> Derived[Any]:
        return self._aggregate(measures.sum(column))

    def mean(self, column: str) -> Derived[Any]:
        return self._aggregate(measures.mean(column))

    def min(self, column: str) -> Derived[Any]:
        return self._aggregate(measures.min(column))

    def max(self, column: str) -> Derived[Any]:
        return self._aggregate(measures.max(column))

    def median(self, column: str) -> Derived[Any]:
        return self._aggregate(measures.median(column))

    def count_distinct(self, column: str) -> Derived[int]:
        return self._aggregate(measures.count_distinct(column))

    def quantile(self, column: str, q: float) -> Derived[Any]:
        return self._aggregate(measures.quantile(column, q))

    def _check_read(self) -> None:
        reader = evaluating.get()
        owner = reader.owner if reader is not None else mounting.get()
        if owner is not None:
            owner._check_source(self.frame.owner)
        else:
            self.frame.owner._check_live()
            # A static distinct() can read the original plan without
            # calling frame.peek(), including inside a synchronous command.
            self.frame.owner._check_access()
            self.frame.owner.runtime._check_thread()

    def to_polars(self) -> Any:
        self._check_read()
        rows = self.frame
        return rows() if evaluating.get() is not None or structural_reads.get() is not None else rows.peek()

    def to_arrow(self) -> Any:
        return self._restore_schema(self.to_polars().to_arrow())

    def _restore_schema(self, table: Any) -> Any:
        return table

    def to_pandas(self) -> Any:
        return self.to_polars().to_pandas()


class Dataset(Analytics):
    """Session-local graph, with shared storage for identical Parquet row plans."""

    def __init__(self, build: Callable[[], Plan], *, dynamic: bool = False, csv: bool = False) -> None:
        _check_plan_context("p.data")
        self._build = build
        self._dynamic = dynamic
        self._csv = csv
        self._duckdb_ns: frozenset[str] = frozenset()
        self._work = current_owner().runtime.work
        self._row_readers = 0
        self._filter: tuple[Dataset, Callable[[Plan], Plan]] | None = None
        self._index_readers = 0
        self.row_map: RowMap | None = None
        self.frame = Derived(self._materialize)
        self.frame.kind = "dataset"
        self._ticket: Future[Any] | None = None
        self._pool: ParquetPool | None = None
        self.frame.owner._bindings.callback(self._release_rows)
        self._batch: _Aggregates | None = None

    def _restore_schema(self, table: Any) -> Any:
        return duckdb_table(table, self._duckdb_ns) if self._duckdb_ns else table

    def _release_rows(self) -> None:
        self._ticket = None
        self.row_map = None

    @property
    def _parquet_backed(self) -> bool:
        if self.row_map is not None and self._filter is not None:
            return self._filter[0]._parquet_backed
        return self._ticket is not None

    def share_rows(self, *, indexed: bool = False) -> Derived[Any]:
        """A chart or table needs rows. Other consumers may reuse that very result."""
        owner = current_owner()
        owner._check_source(self.frame.owner)
        self._row_readers += 1
        self._index_readers += int(indexed)

        def detach() -> None:
            # A table in a closed tab must not turn later KPI-only demands
            # on its parent dataset into full row materializations.
            self._row_readers -= 1
            self._index_readers -= int(indexed)
            # row_map belongs to the cached frame, not to the widget. Only
            # _materialize retires it, in lockstep with the next frame.

        owner._bindings.callback(detach)
        return self.frame

    def _materialize(self) -> Any:
        self._release_rows()
        # A direct filter preserves schema, order and uniqueness. Never infer
        # a mapping across a sort, projection, group-by, or application code.
        if self._index_readers and self._filter is not None and self._filter[0]._row_readers:
            parent, apply = self._filter
            base = parent.frame()
            if base.height < 2**32:
                token = "__palier_position"
                while token in base.columns:
                    token += "_"
                result = self._collect(apply(Plan(base.lazy().with_row_index(token))).lazy, False)
                indices = result.drop_in_place(token)
                self._duckdb_ns = parent._duckdb_ns
                # A full, order-preserving projection always uses the base
                # reference. Do not retain an identity vector per session.
                self.row_map = RowMap(
                    parent.frame.version, base.height, None if result.height == base.height else indices
                )
                return result
        plan = self._build()
        self._duckdb_ns = plan.duckdb_ns
        if plan.pool is None or plan.origin is None:
            return self._collect(plan.lazy, plan.scan)
        ticket = plan.pool.read(plan.origin, plan.steps, lambda: self._collect(plan.lazy, plan.scan), self._work)
        # Give even the initiating session a private DataFrame wrapper. A
        # column replacement must never change the canonical frame or a peer.
        rows = ticket.result().clone()
        self._pool = plan.pool
        self._ticket = ticket
        return rows

    def _input(self) -> Plan:
        if self._row_readers:
            # A static distinct() at mount can reuse a frame requested by a
            # sibling table. This internal read is not a structural @view guard.
            rows = self.frame() if evaluating.get() is not None else self.frame.peek()
            if self._ticket is not None:
                # A session may have mutated its exposed DataFrame wrapper.
                # Only the canonical snapshot can seed a shared child plan.
                return Plan(self._ticket.result().lazy(), pool=self._pool, origin=self._ticket)
            return Plan(rows.lazy(), duckdb_ns=self._duckdb_ns)
        return self._build()

    def _collect(self, plan: Any, scan: bool) -> Any:
        # Count actual submissions, not inferred disk reads or optimized kernel passes.
        self._work.plans += 1
        if scan:
            self._work.scans += 1
        pl = _polars()
        try:
            return plan.collect()
        except pl.exceptions.ComputeError as exc:
            if self._csv:
                raise ValueError(
                    "Could not parse CSV with default comma-separated settings. "
                    "For semicolon-delimited files, comma decimals or dates, load explicitly with Polars "
                    "(for example pl.scan_csv(..., separator=';', decimal_comma=True, try_parse_dates=True)) "
                    "or use a typed Parquet file."
                ) from exc
            raise
        except pl.exceptions.ColumnNotFoundError as exc:
            if self._csv:
                try:
                    hint = _csv_separator_hint(plan.collect_schema())
                except Exception:  # noqa: BLE001 - best-effort schema hint only
                    hint = ""
                if hint:
                    raise ValueError(f"{exc}{hint}") from exc
            raise

    def _step(self, transform: Callable[[Plan], Plan], *, operation: str = "dataset") -> Dataset:
        _check_plan_context(operation)
        current_owner()._check_source(self.frame.owner)
        child = Dataset(lambda: transform(self._input()), dynamic=self._dynamic, csv=self._csv)
        child.filter_inputs = self.filter_inputs
        return child

    def distinct(self, column: str) -> list[Any] | Derived[list[Any]]:
        """Static lists stay iterable. A filtered domain tracks the same live inputs."""
        self._check_read()
        if self._dynamic and evaluating.get() is None:
            return Derived(lambda: self._distinct(column))
        return self._distinct(column)

    def _distinct(self, column: str) -> list[Any]:
        plan = self._input()
        rows = self._collect(plan.lazy.select(column).unique().sort(column, nulls_last=True), plan.scan)
        values: list[Any] = rows.get_column(column).to_list()
        return values

    def where(self, **filters: Any) -> Dataset:
        def apply(plan: Plan) -> Plan:
            for column, condition in filters.items():
                value = _condition(condition)
                need_dtype = (
                    (isinstance(value, tuple) and bool(value))
                    or type(value) in (float, int, Decimal)
                    or _is_temporal(value)
                )
                dtype = plan.lazy.collect_schema().get(column) if need_dtype else None
                lazy = plan.lazy.filter(_predicate(_polars().col(column), value, dtype, column=column))
                # Preserve Parquet sharing for resolved comparison operands.
                # A range and an IN tuple must never share the same row plan.
                if isinstance(value, Predicate):
                    plan = plan.step(lazy, "compare", column, value.op, value.args)
                else:
                    plan = plan.step(lazy, "where", column, value)
            return plan

        filtered = self._step(apply, operation="where")
        filtered.filter_inputs = self._filtered_by(filters)
        filtered._dynamic |= any(isinstance(v, (Signal, Predicate)) for v in filters.values())
        filtered._filter = self, apply
        return filtered

    def with_columns(self, **named: Any) -> Dataset:
        if not named:
            raise ValueError("Expected named column expressions.")

        def apply(plan: Plan) -> Plan:
            pl = _polars()
            signature: list[Any] = []
            schema = plan.lazy.collect_schema()
            marked = set(plan.duckdb_ns.difference(named))
            exprs = []
            for name, value in named.items():
                if isinstance(value, Signal):
                    value = value()
                if isinstance(value, Expr) and value.op == "column" and value.left in plan.duckdb_ns:
                    marked.add(name)
                exprs.append(compile_expr(value, pl=pl, schema=schema, signature=signature).alias(name))
            return plan.step(plan.lazy.with_columns(exprs), "with_columns", tuple(named), tuple(signature),
                             duckdb_ns=frozenset(marked))

        result = self._step(apply, operation="with_columns")
        result._dynamic = True
        return result

    def select(self, *columns: str) -> Dataset:
        return self._step(lambda plan: plan.step(plan.lazy.select(*columns), "select", columns), operation="select")

    def sort(self, *columns: str, descending: bool = False, nulls_last: bool = True) -> Dataset:
        def ordered(plan: Plan) -> Plan:
            lazy = plan.lazy.sort(*columns, descending=descending, nulls_last=nulls_last)
            return plan.step(lazy, "sort", columns, descending, nulls_last)

        return self._step(ordered, operation="sort")

    def limit(self, rows: int) -> Dataset:
        rows = _numeric_scalar(rows)
        if type(rows) is not int or rows < 0:
            raise ValueError("limit requires a non-negative integer.")
        return self._step(lambda plan: plan.step(plan.lazy.limit(rows), "limit", rows), operation="limit")

    def group_by(self, *columns: str) -> Groups:
        _check_plan_context("group_by")
        return Groups(self, columns)

    def _aggregate(self, measure: Measure) -> Derived[Any]:
        _check_plan_context(measure.operation)
        owner = current_owner()
        owner._check_source(self.frame.owner)
        # Later or shorter-lived declarations cannot change a published batch.
        if self._batch is None or self._batch.values.executions or self._batch.values.owner is not owner:
            self._batch = _Aggregates(self)
        return self._batch.add(measure)


class Groups:
    def __init__(self, dataset: Dataset, columns: tuple[str, ...]) -> None:
        self.dataset, self.columns = dataset, columns

    def agg(self, **measures: Operation) -> Dataset:
        """For example: sales.group_by("region").agg(ca="sum", prix="mean")."""
        if not self.columns or not measures:
            raise ValueError("Expected group columns and aggregations.")
        return self.summarize({column: Measure(method, column) for column, method in measures.items()})

    def summarize(self, named: dict[str, Measure]) -> Dataset:
        """Keep output names independent of input columns, e.g. count(*) by category."""
        if not self.columns or not named or set(named).intersection(self.columns):
            raise ValueError("Provide measures with names distinct from the group keys.")

        def grouped(plan: Plan) -> Plan:
            schema = plan.lazy.collect_schema()
            expressions = [_expression(spec, schema).alias(name) for name, spec in named.items()]
            marked = plan.duckdb_ns.intersection(self.columns).union(
                name for name, spec in named.items()
                if spec.operation in ("min", "max") and spec.column in plan.duckdb_ns
            )
            return plan.step(plan.lazy.group_by(*self.columns, maintain_order=True).agg(expressions), duckdb_ns=marked)

        return self.dataset._step(grouped, operation="group_by")


def local(
    source: Any, *, parquet: ParquetPool | None = None, version: Signal[Any] | None = None,
) -> Dataset:
    pl = _polars()
    if isinstance(source, Path):
        reader = {".parquet": pl.scan_parquet, ".csv": pl.scan_csv}.get(source.suffix.lower())
        if reader is None:
            raise ValueError("p.data expects a CSV or Parquet file.")

        def scan() -> Plan:
            if version is not None and evaluating.get() is not None:
                version()  # Invalidate every plan over this file together, not just the edited filter.
            path = source.resolve(strict=True)
            plan = reader(path, glob=False)
            if source.suffix.lower() == ".parquet" and parquet is not None and path.is_file():
                return Plan(plan, True, parquet, path)
            return Plan(plan, True)

        return Dataset(scan, csv=source.suffix.lower() == ".csv")

    def local_plan(value: Any) -> Plan:
        if isinstance(value, pl.LazyFrame):
            return Plan(value)
        if isinstance(value, pl.DataFrame):
            return Plan(value.lazy())
        arrow = to_arrow(value, index=False)
        # Polars drops field metadata. Keep provenance with this plan, not the column name globally.
        marked = frozenset(f.name for f in arrow.schema if is_duckdb_timestamp(f))
        return Plan(pl.from_arrow(arrow).lazy(), duckdb_ns=marked)

    if isinstance(source, Signal):
        return Dataset(lambda: local_plan(source()), dynamic=True)
    plan = local_plan(source)
    return Dataset(lambda: plan)
