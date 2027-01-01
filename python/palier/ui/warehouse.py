"""Compile UI demand into SQL, never into a copy of the input relation."""

from __future__ import annotations

import datetime as dt
import os
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

from ..dataset import Analytics, MeasureValue, _polars, sql
from ..dataset.decimals import portable
from ..dataset.expressions import compile_expr
from ..dataset.measures import Measure, Operation
from ..dataset.sql import Compiler, Source, SqlMeasure, Statement, aggregate_sql
from ..reactive import Derived, State
from ..reactive.owner import current_owner
from ..tables import duckdb_table
from ..user import UserContext
from ..validation import _numeric_scalar
from .jobs import Context
from .query import Query, _duration
from .screen import current

Build = Callable[[Compiler], str]
Columns = Callable[[], sql.Fields]


def configured(config: dict[str, Any], root: Path) -> Source:
    options = dict(config)
    driver = options.pop("driver", None)
    if not options.get("table"):
        raise ValueError("A warehouse requires a table name.")
    user_col, role_col = options.pop("user_column", None), options.pop("role_column", None)
    if user_col is not None or role_col is not None:
        columns = [c for c in (user_col, role_col) if c is not None]
        if len(set(columns)) != len(columns) or not all(isinstance(c, str) and c for c in columns):
            raise ValueError("Access columns must be distinct, non-empty column names.")

        def policy(user: UserContext) -> dict[str, Any]:
            filters: dict[str, Any] = {}
            if user_col:
                filters[user_col] = user.id
            if role_col:
                filters[role_col] = user.roles
            return filters

        options["policy"] = policy
    if driver == "duckdb":
        database = options.get("database")
        if not isinstance(database, str) or not database.strip():
            raise ValueError("A DuckDB warehouse requires database (path to a DuckDB file).")
        options["database"] = root / database
        return sql.duckdb(**options)
    if driver == "bigquery":
        return sql.bigquery(**options)
    if driver == "postgres":
        if "dsn" in options:
            raise ValueError("Use dsn_env instead of putting credentials in palier.toml.")
        name = options.pop("dsn_env", None)
        if not isinstance(name, str) or not name.strip():
            raise ValueError("A PostgreSQL warehouse requires dsn_env (the environment variable name).")
        if not os.environ.get(name):
            raise ValueError(f"PostgreSQL dsn_env: environment variable {name!r} is missing or empty.")
        options["dsn"] = os.environ[name]
        return sql.postgres(**options)
    raise ValueError("Expected a duckdb, bigquery or postgres driver.")


async def _fetch(source: Source, ctx: Context, statement: Statement, count: int = 0) -> Any:
    # Account at the dispatch boundary, not during planning or on every
    # subscription. Only one reader of this flight will claim the work.
    ctx.cancel_token.raise_if_cancelled()
    cost = ctx._cost
    cost["sql_queries"] = cost.get("sql_queries", 0) + 1
    if count:
        cost["aggregate_plans"] = cost.get("aggregate_plans", 0) + 1
        cost["aggregates"] = cost.get("aggregates", 0) + count
    table = await source.fetch(statement, ctx)
    if table.num_rows > source.max_rows:
        raise ValueError(f"Result exceeds max_rows={source.max_rows}. Filter, aggregate or use .limit().")
    return table


_COLUMN_ERROR = re.compile(
    r"unrecognized name:|(?:referenced )?column\b.*(?:not found|does not exist)|unknown column|no such column",
    re.IGNORECASE,
)


async def _project(
    source: Source, ctx: Context, base: Statement, terms: dict[str, SqlMeasure], errors: dict[str, str]
) -> dict[str, Any]:
    """Keep the one-statement fast path. Split only on a column binding error."""
    if not terms:
        return {}
    statement = Statement(aggregate_sql(base.sql, terms), base.params)
    try:
        table = await _fetch(source, ctx, statement, len(terms))
    except Exception as exc:
        # Never fan out a timeout, access denial or quota failure into N more jobs.
        if getattr(exc, "sqlstate", None) != "42703" and not _COLUMN_ERROR.search(str(exc)):
            raise
        if len(terms) == 1:
            errors[next(iter(terms))] = str(exc)
            return {}
        # If the driver names the bad column, keep *all* valid siblings
        # fused. A missing column in the common WHERE must not be retried.
        bad = re.search(
            r'(?:column\s+|unrecognized name:\s*)["`]?([\w]+)["`]?(?:\s+(?:not found|does not exist)|[;:]| at |$)',
            str(exc).splitlines()[0],
            re.IGNORECASE,
        )
        if bad:
            column = bad.group(1).casefold()
            invalid = [
                alias
                for alias, term in terms.items()
                if any(f"{q}{column}{q}" in (term.term + term.window).casefold() for q in ('"', "`"))
            ]
            if not invalid:
                raise
            errors.update({alias: str(exc) for alias in invalid})
            valid = {alias: term for alias, term in terms.items() if alias not in invalid}
            return await _project(source, ctx, base, valid, errors)
        items = list(terms.items())
        middle = len(items) // 2
        result = await _project(source, ctx, base, dict(items[:middle]), errors)
        result.update(await _project(source, ctx, base, dict(items[middle:]), errors))
        return result
    return {name: table[name][0].as_py() for name in terms}


class _Revision(State[int]):
    """All descendants of one named relation use the same time-travel cut."""

    as_of: dt.datetime | None = None

    cut: tuple[Any, ...] | None = None
    ttl: float = 0


class Warehouse(Analytics):
    """No share_rows() here. Sibling views share a source revision, not the source data."""

    frame: Query[Any]

    def __init__(
        self,
        source: Source,
        build: Build | None = None,
        *,
        epoch: _Revision | None = None,
        limited: bool = False,
        hidden: tuple[str, ...] = (),
        ordering: tuple[tuple[str, bool, bool], ...] = (),
        columns: Columns | None = None,
        filter_inputs: frozenset[int] = frozenset(),
    ) -> None:
        self.source = source
        self._build = build or (lambda compiler: compiler.base)
        self._epoch = epoch if epoch is not None else _Revision(0)
        self._limited = limited
        self._hidden = hidden
        self._ordering = ordering
        self._columns = columns
        self.filter_inputs = filter_inputs
        self._batch: _Batch | None = None
        self.frame = self._query()

    def _compiler(self, user: UserContext) -> Compiler:
        return Compiler(self.source, user, as_of=self._epoch.as_of)

    def pin(self) -> None:
        if self._epoch.as_of is not None:
            return
        jobs, source = current().jobs, self.source
        principal: object | None = None
        if source.scope == "global" and source.policy is None:
            principal = "global"
        elif source.scope != "session" and jobs.user.authenticated and jobs.user.id:
            principal = jobs.user
        ttl = _duration(source.ttl)
        if principal is not None and ttl:
            self._epoch.ttl = ttl
            self._epoch.cut = (principal, source.namespace, ttl)
        self._set_time(refresh=False)

    def _set_time(self, *, refresh: bool) -> None:
        epoch = self._epoch
        if epoch.cut is not None:
            epoch.as_of = self.frame._jobs.broker.snapshot_time(epoch.cut, epoch.ttl, refresh=refresh)
        else:
            epoch.as_of = dt.datetime.now(dt.UTC)

    def refresh(self) -> None:
        self._epoch.owner._check_live()
        self._epoch.owner.runtime._check_idle(allow_batch=True)
        if self.source.dialect == "duckdb" and self.source._connection:
            sql.close_duckdb_pools(self.source._connection[0])
        self.frame.invalidate_cache()
        if self._epoch.as_of is not None:
            self._set_time(refresh=True)
        self._epoch.set(self._epoch.version + 1)

    def _order(self, c: Compiler) -> str:
        return ", ".join(
            c.ident(name) + (" DESC" if desc else " ASC") + (" NULLS LAST" if last else " NULLS FIRST")
            for name, desc, last in self._ordering
        )

    def _projection(self, c: Compiler) -> str:
        if not self._hidden:
            return "*"
        if self._columns is None:
            raise RuntimeError("Missing visible columns for an ordered SQL projection.")
        return ", ".join(map(c.ident, self._columns().names))

    def _visible(self, c: Compiler) -> str:
        base = self._build(c)
        if self._hidden:
            return f"SELECT {self._projection(c)} FROM ({base}) AS _visible"
        return base

    def _ordered(self, compiler: Compiler, *, internal: bool = False) -> str:
        base = self._build(compiler) if internal else self._visible(compiler)
        if self._ordering:
            base += " ORDER BY " + self._order(compiler)
        return base

    def _query(self, measures: dict[str, Measure] | None = None) -> Query[Any]:
        source = self.source
        jobs = current().jobs

        def inputs() -> dict[str, Any]:
            self._epoch()
            compiler = self._compiler(jobs.user)
            statement = self._build(compiler) if measures is not None else self._ordered(compiler)
            if measures is not None:
                terms, errors = {}, {}
                for alias, measure in measures.items():
                    try:
                        terms[alias] = compiler.measure(alias, measure)
                    except ValueError as exc:
                        errors[alias] = str(exc)
                return {
                    "statement": Statement(statement, tuple(compiler.params)),
                    "terms": terms,
                    "errors": errors,
                }
            elif not self._limited:
                # The extra row distinguishes an exact fit from overflow. Never
                # display or export a silently truncated result as complete.
                statement += f" LIMIT {source.max_rows + 1}"
            return {"statement": Statement(statement, tuple(compiler.params))}

        async def read(
            ctx: Context,
            statement: Statement,
            terms: dict[str, SqlMeasure] | None = None,
            errors: dict[str, str] | None = None,
        ) -> Any:
            if terms is not None and errors is not None:
                return await _project(source, ctx, statement, terms, errors), errors
            return _polars().from_arrow(portable(await _fetch(source, ctx, statement)))

        # A row policy always takes precedence over a requested public cache.
        scope = "user" if source.policy is not None and source.scope == "global" else source.scope
        return Query(
            read,
            inputs=inputs,
            scope=scope,
            ttl=source.ttl,
            namespace=source.namespace,
            stale_while_revalidate=source.swr if source.swr is not None else source.stale_while_revalidate,
        )

    def _step(
        self, step: Callable[[Compiler, str], str], *, preserve: bool = True, columns: Columns | None = None
    ) -> Warehouse:
        return Warehouse(
            self.source, lambda c: step(c, self._build(c)), epoch=self._epoch,
            hidden=self._hidden if preserve else (), ordering=self._ordering if preserve else (),
            columns=self._columns if columns is None else columns, filter_inputs=self.filter_inputs,
        )

    def where(self, **filters: Any) -> Warehouse:
        query = self._step(lambda c, base: f"SELECT * FROM ({base}) AS _filter WHERE {c.conditions(filters)}")
        query.filter_inputs = self._filtered_by(filters)
        return query

    def _project_rows(
        self, columns: Columns, terms: Callable[[Compiler], str], *, changes_order_key: bool,
    ) -> Warehouse:
        # Keep the original sort *values*, not just the names: subsequent
        # projections may replace or drop them. Only the outer consumer
        # removes these trailing private columns, after all LIMIT barriers.
        hide = self._hidden or changes_order_key
        hidden = tuple(f"__palier_order_{i}" for i in range(len(self._ordering))) if hide else ()
        ordering = tuple(
            (hidden[i] if hidden else name, desc, last)
            for i, (name, desc, last) in enumerate(self._ordering)
        )

        def build(c: Compiler) -> str:
            base = self._build(c)
            projection = terms(c)
            if hidden:
                if set(hidden).intersection(name.casefold() for name in columns().names):
                    raise ValueError("Reserved SQL ordering column in projection.")
                projection += "".join(
                    f", {c.ident(name)} AS {c.ident(alias)}"
                    for (name, _, _), alias in zip(self._ordering, hidden, strict=True)
                )
            # DuckDB binds '?' in textual order; the base is compiled first.
            if c.source.dialect == "duckdb":
                return f"WITH _calc AS ({base}) SELECT {projection} FROM _calc"
            return f"SELECT {projection} FROM ({base}) AS _calc"

        return Warehouse(
            self.source, build, epoch=self._epoch, columns=columns, hidden=hidden,
            ordering=ordering, filter_inputs=self.filter_inputs,
        )

    def select(self, *columns: str) -> Warehouse:
        if not columns:
            raise ValueError("Expected projection columns.")
        return self._project_rows(
            lambda: sql.Fields(columns, self._columns().narrow.intersection(columns) if self._columns else frozenset()),
            lambda c: ", ".join(map(c.ident, columns)),
            changes_order_key=any(k not in columns for k, _, _ in self._ordering),
        )

    def _describe(self) -> Columns:
        """Only an unprojected source needs metadata. Never fetch rows to discover its names."""
        source, user = self.source, current().jobs.user

        def inputs() -> dict[str, Any]:
            self._epoch()
            compiler = self._compiler(user)
            # Also keep third-party fetch functions that return Arrow tables bounded.
            statement = Statement(compiler.base + " LIMIT 0", tuple(compiler.params), schema_only=True)
            return {"statement": statement}

        async def describe(ctx: Context, statement: Statement) -> sql.Fields:
            result = await source.fetch(statement, ctx)
            if isinstance(result, sql.Fields):
                return result
            return sql.Fields(result if isinstance(result, tuple) else tuple(result.column_names))

        return Query(describe, inputs=inputs, namespace=source.namespace)

    def with_columns(self, **named: Any) -> Warehouse:
        if not named:
            raise ValueError("Expected named column expressions.")
        inputs = self._columns if self._columns is not None else self._describe()

        def columns() -> sql.Fields:
            original = inputs()
            names = original.names + tuple(name for name in named if name not in original.names)
            # A quoted name is still case-insensitive in DuckDB and BigQuery.
            unique = set(names) if self.source.dialect == "postgres" else {n.casefold() for n in names}
            if len(unique) != len(names):
                raise ValueError("Ambiguous SQL columns. Use distinct names and match the original case.")
            return sql.Fields(names, original.narrow.difference(named))

        def compute(c: Compiler) -> str:
            narrow = inputs().narrow
            return ", ".join(
                f"{compile_expr(named[k], sql=c, schema=narrow)} AS {c.ident(k)}" if k in named else c.ident(k)
                for k in columns().names
            )

        replaced = {k.casefold() for k in named}
        return self._project_rows(
            columns, compute, changes_order_key=any(k.casefold() in replaced for k, _, _ in self._ordering)
        )

    def distinct(self, column: str) -> Derived[list[Any]]:
        """A bounded, reactive option domain, filtered at the source."""
        rows = self._step(
            lambda c, base: (
                f"SELECT DISTINCT {c.ident(column)} FROM ({base}) AS _domain ORDER BY 1 NULLS LAST"
            ), preserve=False
        ).frame
        return Derived(lambda: rows().get_column(column).to_list())

    def sort(self, *columns: str, descending: bool = False, nulls_last: bool = True) -> Warehouse:
        if not columns:
            raise ValueError("Expected sort columns.")

        return Warehouse(
            self.source, self._visible, epoch=self._epoch, columns=self._columns,
            ordering=tuple((name, descending, nulls_last) for name in columns), filter_inputs=self.filter_inputs,
        )

    def _restore_schema(self, table: Any) -> Any:
        return duckdb_table(table) if self.source.dialect == "duckdb" else table

    def _limit_clause(self, rows: int) -> str:
        rows = _numeric_scalar(rows)
        if type(rows) is not int or not 0 <= rows <= self.source.max_rows:
            raise ValueError("Expected a non-negative limit within max_rows.")
        return f" LIMIT {rows}"

    def _top(self, rows: int, step: Callable[[Compiler, str], str]) -> Warehouse:
        """Terminal projection: keep ORDER BY and its bound on the outermost SELECT."""
        limit = self._limit_clause(rows)
        return Warehouse(
            self.source, lambda c: step(c, self._build(c)) + limit, epoch=self._epoch,
            limited=True, filter_inputs=self.filter_inputs,
        )

    def limit(self, rows: int) -> Warehouse:
        limit = self._limit_clause(rows)

        # LIMIT is an order-sensitive barrier: pin its input and retain the
        # presentation order even if the outer plan subsequently filters it.
        def apply(c: Compiler) -> str:
            return f"SELECT * FROM ({self._ordered(c, internal=True)}{limit}) AS _limited"

        return Warehouse(
            self.source, apply, epoch=self._epoch, limited=True, hidden=self._hidden,
            ordering=self._ordering, columns=self._columns, filter_inputs=self.filter_inputs,
        )

    def group_by(self, *columns: str) -> WarehouseGroups:
        return WarehouseGroups(self, columns)

    def _aggregate(self, measure: Measure) -> Derived[Any]:
        owner = current_owner()
        owner._check_source(self.frame.owner)
        if self._batch is None or self._batch.values.executions or self._batch.values.owner is not owner:
            self._batch = _Batch(self)
        return self._batch.add(measure)


class _Batch:
    def __init__(self, data: Warehouse) -> None:
        self.filter_inputs = data.filter_inputs
        self.named: dict[str, Measure] = {}
        self.values = data._query(self.named)

    def add(self, measure: Measure) -> Derived[Any]:
        alias = next((name for name, spec in self.named.items() if measure == spec), f"_a{len(self.named)}")
        self.named[alias] = measure

        def read() -> Any:
            values, errors = self.values()
            if alias in errors:
                raise ValueError(errors[alias])
            return values[alias]

        result = MeasureValue(read)
        result.filter_inputs = self.filter_inputs
        result.kind = measure.operation
        return result


class WarehouseGroups:
    def __init__(self, data: Warehouse, columns: tuple[str, ...]) -> None:
        self.data, self.columns = data, columns

    def agg(self, **measures: Operation) -> Warehouse:
        return self.summarize({column: Measure(method, column) for column, method in measures.items()})

    def summarize(self, named: dict[str, Measure]) -> Warehouse:
        if not self.columns or not named or set(named).intersection(self.columns):
            raise ValueError("Provide measures with names distinct from the group keys.")

        def group(c: Compiler, base: str) -> str:
            prefix = "_rows." if c.source.dialect == "bigquery" else ""
            keys = ", ".join(prefix + c.ident(k) for k in self.columns)
            terms = {alias: c.measure(alias, m, keys) for alias, m in named.items()}
            return sql.aggregate_sql(base, terms, keys)

        return self.data._step(group, preserve=False, columns=lambda: sql.Fields((*self.columns, *named)))
