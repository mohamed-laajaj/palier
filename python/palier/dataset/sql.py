"""Explicit remote sources. Only compiled, bounded projections cross the driver boundary."""

from __future__ import annotations

import asyncio
import atexit
import datetime as dt
import hashlib
import os
import re
import threading
import time
from _thread import LockType
from collections import OrderedDict, deque
from collections.abc import Awaitable, Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass, replace
from decimal import Decimal
from importlib import import_module
from itertools import chain
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, TypedDict, Unpack
from weakref import WeakValueDictionary

from ..knobs import env_float, env_int
from ..reactive import Signal
from ..reactive.identity import reader_key
from ..tables import duckdb_schema, duckdb_table
from ..user import UserContext
from ..validation import _numeric_scalar
from .expressions import Predicate
from .measures import Measure
from .selection import ALL, NULL, Selection

if TYPE_CHECKING:
    from ..ui.jobs import Context
    from ..ui.warehouse import Warehouse

Dialect = Literal["duckdb", "postgres", "bigquery"]
Policy = Callable[[UserContext], Mapping[str, Any]]
Scope = Literal["session", "user", "global"]


class CacheOptions(TypedDict, total=False):
    scope: Scope
    ttl: float | str
    stale_while_revalidate: float | str
    swr: float | str
    max_local_bytes: int
    target_batch_bytes: int
    result_ttl: float


def _scalar(value: Any) -> Any:
    # Keep NumPy optional. Convert scalar values before both binding and
    # hashing, never ndarray inputs or arbitrary objects with an item method.
    if type(value).__module__.startswith("numpy"):
        np = import_module("numpy")
        if isinstance(value, np.generic):
            return value.item()
    return value


@dataclass(frozen=True)
class Statement:
    sql: str
    params: tuple[Any, ...]
    schema_only: bool = False


@dataclass(frozen=True)
class Fields:
    """Projection metadata, obtained without fetching any application rows."""

    names: tuple[str, ...]
    narrow: frozenset[str] = frozenset()


@dataclass(frozen=True)
class Source:
    dialect: Dialect
    table: str
    fetch: Callable[[Statement, Context], Awaitable[Any]]
    max_rows: int = 100_000
    policy: Policy | None = None
    scope: Scope = "session"
    ttl: float | str = 0
    stale_while_revalidate: float | str = 0
    swr: float | str | None = None
    _connection: tuple[Any, ...] = ()
    stream: Callable[..., Awaitable[Any]] | None = None
    statement: Statement | None = None
    max_local_bytes: int | None = None
    target_batch_bytes: int = 1 << 20
    result_ttl: float = 300
    snapshot: bool = False

    @property
    def namespace(self) -> tuple[Any, ...]:
        # A query on the same table in another database is not a cache hit.
        # Custom drivers share only if they use the same fetch implementation.
        return (self.dialect, self.table, self.max_rows, self._connection)

    def __post_init__(self) -> None:
        for name in ("max_rows", "max_local_bytes", "target_batch_bytes", "result_ttl"):
            object.__setattr__(self, name, _numeric_scalar(getattr(self, name)))
        if self.max_local_bytes is not None and (type(self.max_local_bytes) is not int or self.max_local_bytes < 0):
            raise ValueError("max_local_bytes must be a non-negative integer.")
        if type(self.target_batch_bytes) is not int or not 1 <= self.target_batch_bytes <= 2 << 20:
            raise ValueError("target_batch_bytes must be between 1 and 2097152.")
        if type(self.result_ttl) not in (int, float) or not 0 < self.result_ttl < float("inf"):
            raise ValueError("result_ttl must be a positive number of seconds.")
        if not self._connection:
            object.__setattr__(self, "_connection", (reader_key(self.fetch),))
        if self.swr is not None and self.stale_while_revalidate:
            raise ValueError("Specify swr or stale_while_revalidate, not both.")
        if self.dialect not in ("duckdb", "postgres", "bigquery"):
            raise ValueError("Unsupported SQL dialect.")
        if type(self.max_rows) is not int or self.max_rows < 1:
            raise ValueError("max_rows must be a positive integer.")
        if not self.table or not all(re.fullmatch(r"[\w-]+", part) for part in self.table.split(".")):
            raise ValueError("Expected a qualified table name, not a SQL expression.")


class Compiler:
    """One parameter namespace per statement. Identifiers are never expressions."""

    def __init__(self, source: Source, user: UserContext, *, as_of: dt.datetime | None = None):
        self.source = source
        self.params: list[Any] = []
        table = source.table
        name = (
            f"`{table}`"
            if source.dialect == "bigquery"
            else ".".join(self.ident(c) for c in table.split("."))
        )
        if source.statement is not None:
            name = f"({source.statement.sql}) AS _query"
            for value in source.statement.params:
                self.bind(value() if isinstance(value, Signal) else value)
        elif source.dialect == "bigquery" and as_of is not None:
            name += " FOR SYSTEM_TIME AS OF " + self.bind(as_of)
        self.base = f"SELECT * FROM {name}"
        if source.policy is not None:
            rules = source.policy(user) if user.authenticated and user.id else {}
            if not isinstance(rules, Mapping):
                raise TypeError("Expected a mapping of column restrictions.")
            # Permissions are not UI selections: no implicit pass-through.
            if any(
                isinstance(v, (Signal, Selection)) or v is ALL or v is NULL or v is None
                for v in rules.values()
            ):
                raise ValueError("A policy must return explicit authorized values.")
            self.base += " WHERE " + (self.conditions(rules) if rules else "FALSE")

    def ident(self, name: str) -> str:
        if (
            not isinstance(name, str)
            or not name.strip()
            or not name.isprintable()
            or any(c in name for c in ('"', "`", "\\", ",", ";"))
        ):
            raise ValueError(f"Invalid SQL column: {name!r}.")
        quote = "`" if self.source.dialect == "bigquery" else '"'
        return f"{quote}{name}{quote}"

    def bind(self, value: Any) -> str:
        self.params.append(_scalar(value))
        index = len(self.params)
        return {"duckdb": "?", "postgres": "$" + str(index), "bigquery": f"@p{index}"}[self.source.dialect]

    def literal(self, value: Any) -> str:
        """A bare PostgreSQL SELECT parameter has no column to infer its type from."""
        marker = self.bind(value)
        if self.source.dialect != "postgres":
            return marker
        value = self.params[-1]
        types = {
            bool: "boolean", int: "bigint", float: "double precision", Decimal: "numeric",
            dt.date: "date", dt.time: "time", bytes: "bytea", str: "text",
        }
        kind = types.get(type(value))
        if isinstance(value, dt.datetime):
            kind = "timestamptz" if value.tzinfo else "timestamp"
        return f"CAST({marker} AS {kind})" if kind else marker

    def _predicate(self, column: str, raw: Any) -> str:
        field = self.ident(column)
        value = raw() if isinstance(raw, Signal) else raw
        if isinstance(value, Predicate):
            predicate = value.resolve()
            # PostgreSQL infers an untyped parameter from the column. On an
            # integer column asyncpg would silently bind a bin edge of 3.33
            # as 3, making the drill-down disagree with the histogram.
            def bound(v: Any) -> str:
                return self.literal(v) if isinstance(v, float) else self.bind(v)

            if predicate.op == "between":
                low, high = map(bound, predicate.args)
                return f"{field} BETWEEN {low} AND {high}"
            operand = predicate.args[0]
            if operand is None or operand is NULL:
                if predicate.op != "<>":
                    raise ValueError("Only ne() accepts NULL.")
                return f"{field} IS NOT NULL"
            return f"{field} {predicate.op} {bound(operand)}"
        if isinstance(value, Selection):
            value = ALL if not value and value.empty == "all" else value.keys
        if value is ALL:
            return "TRUE"
        if value is None or value is NULL:
            return f"{field} IS NULL"
        if isinstance(value, (tuple, list, set, frozenset)):
            choices = [self.bind(v) for v in value if v is not None and v is not NULL]
            sql = f"{field} IN ({', '.join(choices)})" if choices else "FALSE"
            return f"({sql} OR {field} IS NULL)" if len(choices) != len(value) else sql
        return f"{field} = {self.bind(value)}"

    def conditions(self, predicates: Mapping[str, Any]) -> str:
        return " AND ".join(self._predicate(k, v) for k, v in predicates.items()) or "TRUE"

    def measure(self, alias: str, spec: Measure, keys: str = "") -> SqlMeasure:
        col = self.ident(spec.column) if spec.column else "*"
        name = self.ident(alias)
        if self.source.dialect == "bigquery" and col != "*":
            col = f"_rows.{col}"
        if spec.operation == "count_distinct":
            expr = f"COUNT(DISTINCT {col})"
        elif spec.operation == "mean" and self.source.dialect == "duckdb":
            # DuckDB has no avg(BOOLEAN); true/false contribute 1/0, NULL is ignored.
            expr = f"AVG(CAST({col} AS DOUBLE))"
        elif spec.operation in ("median", "quantile"):
            q = float(spec.fraction)
            if self.source.dialect == "duckdb":
                expr = f"quantile_cont({col}, {q})"
            elif self.source.dialect == "postgres":
                expr = f"percentile_cont({q}) WITHIN GROUP (ORDER BY {col})"
            else:
                # BigQuery's exact PERCENTILE_CONT is analytic. It is constant
                # within each group. Reduce that constant with the other KPIs
                # in an outer aggregation, including the empty-input case.
                partition = f"PARTITION BY {keys}" if keys else ""
                return SqlMeasure(
                    f"ANY_VALUE(_quantiles.{name}) AS {name}",
                    f"PERCENTILE_CONT({col}, {q}) OVER ({partition}) AS {name}",
                )
        else:
            op = {"count": "COUNT", "sum": "SUM", "mean": "AVG", "min": "MIN", "max": "MAX"}[spec.operation]
            expr = f"{op}({col})"
        if spec.operation == "sum" and not spec.preserve_null:
            expr = f"COALESCE({expr}, 0)"
        return SqlMeasure(f"{expr} AS {name}")


@dataclass(frozen=True)
class SqlMeasure:
    term: str
    window: str = ""


def aggregate_sql(base: str, measures: Mapping[str, SqlMeasure], keys: str = "") -> str:
    fields = ", ".join(item.term for item in measures.values())
    windows = ", ".join(item.window for item in measures.values() if item.window)
    relation = f"({base}) AS _rows"
    if windows:
        # Keep user columns and generated aliases in separate structs.
        relation = f"(SELECT _rows, STRUCT({windows}) AS _quantiles FROM {relation}) AS _prepared"
    if keys:
        return f"SELECT {keys}, {fields} FROM {relation} GROUP BY {keys}"
    return f"SELECT {fields} FROM {relation}"


async def _blocking(
    open_job: Callable[[], Any],
    collect: Callable[[Any], Any],
    abort: Callable[[Any], Any],
    close: Callable[[Any], None],
) -> Any:
    """Don't lose cancellation between submitting a blocking job and obtaining its handle."""
    handle = asyncio.create_task(asyncio.to_thread(open_job))
    result = None
    try:
        job = await asyncio.shield(handle)
        result = asyncio.create_task(asyncio.to_thread(collect, job))
        return await asyncio.shield(result)
    except asyncio.CancelledError:
        # Even a late handle must be interrupted. Keep the driver alive until
        # the blocking call exits; no close/execute race on a DuckDB connection.
        with suppress(Exception):
            job = await handle
            await asyncio.to_thread(abort, job)
        if result is not None:
            with suppress(Exception):
                await result
        raise
    finally:
        if handle.done() and not handle.cancelled() and handle.exception() is None:
            await asyncio.to_thread(close, handle.result())


def _select(statement: str, dialect: Dialect) -> str:
    """Locate a single SELECT's boundaries, without rewriting SQL or its parameters.

    This is for composability of trusted app SQL, not an authorization parser.
    """
    invalid = ValueError("Expected a single SELECT or WITH statement.")
    if not isinstance(statement, str):
        raise invalid
    i = end = 0
    terminated = False
    while i < len(statement):
        ch = statement[i]
        if ch.isspace():
            i += 1
            continue
        if statement.startswith("--", i) or (dialect == "bigquery" and ch == "#"):
            i = statement.find("\n", i)
            if i < 0:
                break
            continue
        if statement.startswith("/*", i):
            depth = 1
            i += 2
            while depth:
                if i >= len(statement):
                    raise invalid
                if statement.startswith("*/", i):
                    depth -= 1
                    i += 2
                elif statement.startswith("/*", i) and dialect != "bigquery":
                    depth += 1
                    i += 2
                else:
                    i += 1
            continue
        if terminated:
            raise invalid
        if not end and not re.match(r"(?i)(?:select|with)\b", statement[i:]):
            raise invalid
        if ch == ";":
            terminated = True
            i += 1
            continue
        if ch in ("'", '"') or (dialect == "bigquery" and ch == '`'):
            quote = ch * 3 if dialect == "bigquery" and statement.startswith(ch * 3, i) else ch
            escapes = dialect == "bigquery" or (ch == "'" and i > 0 and statement[i-1] in "eE")
            i += len(quote)
            while i < len(statement):
                if escapes and statement[i] == "\\":
                    i += 2
                elif statement.startswith(quote, i):
                    i += len(quote)
                    if len(quote) == 1 and statement.startswith(quote, i):
                        i += 1
                    else:
                        break
                else:
                    i += 1
            else:
                raise invalid
        elif ch == "$" and dialect != "bigquery" and (
            tag := re.match(r"\$(?:[a-zA-Z_]\w*)?\$", statement[i:])
        ):
            marker = tag.group()
            close = statement.find(marker, i + len(marker))
            if close < 0:
                raise invalid
            i = close + len(marker)
        else:
            i += 1
        end = i
    if not end:
        raise invalid
    # In particular, a final '-- ...' must not consume the compiler's ') AS ...'.
    return statement[:end].strip()


def query(conn: Source, statement: str, params: tuple[Any, ...] | list[Any] = ()) -> Warehouse:
    """Trusted, single SELECT; use ?, $1.. or @p1.. for data, never interpolation."""
    from ..ui.warehouse import Warehouse
    if not isinstance(conn, Source):
        raise TypeError("Expected a SQL source.")
    statement = _select(statement, conn.dialect)
    if not isinstance(params, (tuple, list)):
        raise TypeError("params must be a sequence of positional values.")

    return Warehouse(replace(conn, statement=Statement(statement, tuple(params))))


class DuckDBRevisionBusy(RuntimeError):
    """The previous file generation is still leased; never re-label it as a new one."""


@dataclass
class _DuckDBMaster:
    path: str
    conn: Any
    sig: tuple[int, int, int]
    active: int = 0
    retired: bool = False
    deadline: float = 0.0


# The condition protects the catalogue and its one expiry queue, never a
# connect, close or query. Per-path locks serialize generation changes.
_DUCKDB_LOCK = threading.Condition()
_OPENING = 0
_REAPER: threading.Thread | None = None
_DUCKDB_POOL: dict[str, _DuckDBMaster] = {}
_PATH_LOCKS: WeakValueDictionary[str, LockType] = WeakValueDictionary()


def _path_lock(path: str) -> LockType:
    with _DUCKDB_LOCK:
        return _PATH_LOCKS.setdefault(path, threading.Lock())


def _duckdb_file_sig(path: str | Path) -> tuple[int, int, int]:
    st = os.stat(path)
    return (st.st_ino, st.st_mtime_ns, st.st_size)


def _retire_locked(master: _DuckDBMaster) -> None:
    # Called under the path lock. Do not lose track of a retired active
    # instance: DuckDB may reuse its catalog on a second connect(path).
    master.retired = True
    if master.active == 0:
        try:
            master.conn.close()
        finally:
            with _DUCKDB_LOCK:
                if _DUCKDB_POOL.get(master.path) is master:
                    del _DUCKDB_POOL[master.path]
                    _DUCKDB_LOCK.notify()


def _reap() -> None:
    global _REAPER
    while True:
        with _DUCKDB_LOCK:
            idle = [m for m in _DUCKDB_POOL.values() if m.deadline and not m.active]
            if not idle:
                _REAPER = None
                return
            oldest = min(idle, key=lambda m: m.deadline)
            delay = oldest.deadline - time.monotonic()
            if delay > 0:
                _DUCKDB_LOCK.wait(min(delay, threading.TIMEOUT_MAX))
                continue
        with _path_lock(oldest.path):
            if not oldest.retired and not oldest.active and oldest.deadline <= time.monotonic():
                with suppress(Exception):
                    _retire_locked(oldest)


def _idle(master: _DuckDBMaster, seconds: float) -> None:
    global _REAPER
    with _DUCKDB_LOCK:
        master.deadline = time.monotonic() + seconds
        if _REAPER is None:
            _REAPER = threading.Thread(target=_reap, daemon=True, name="palier-duckdb-expiry")
            _REAPER.start()
        else:
            _DUCKDB_LOCK.notify()


def _open_master(driver: Any, path: str, sig: tuple[int, int, int]) -> _DuckDBMaster:
    global _OPENING
    cap = env_int("PALIER_DUCKDB_MAX_PATHS", default=16, minimum=1, maximum=1024)
    while True:
        with _DUCKDB_LOCK:
            if len(_DUCKDB_POOL) + _OPENING < cap:
                _OPENING += 1
                break
            victims = sorted((m for m in _DUCKDB_POOL.values() if not m.active), key=lambda m: m.deadline)
        for victim in victims:
            # Already holding the new path lock: never wait for a second one.
            lock = _path_lock(victim.path)
            if not lock.acquire(blocking=False):
                continue
            try:
                if not victim.active and not victim.retired:
                    _retire_locked(victim)
                    break
            finally:
                lock.release()
        else:
            raise RuntimeError("DuckDB pool busy: all PALIER_DUCKDB_MAX_PATHS slots are in use.")
    try:
        master = _DuckDBMaster(path, driver.connect(path, read_only=True), sig)
    except BaseException:
        with _DUCKDB_LOCK:
            _OPENING -= 1
        raise
    with _DUCKDB_LOCK:
        _OPENING -= 1
        _DUCKDB_POOL[path] = master
    return master


def checkout_duckdb_cursor(
    database: str | Path,
    *,
    idle_s_override: float | None = None,
    expected: tuple[int, int, int] | None = None,
) -> tuple[Any, Callable[[], None]]:
    """One generation per canonical path. Query execution never holds the path lock."""
    driver = import_module("duckdb")
    if str(database) == ":memory:":
        con = driver.connect(":memory:", read_only=False)
        return con, con.close
    path = str(Path(database).resolve())
    idle = idle_s_override if idle_s_override is not None else env_float(
        "PALIER_DUCKDB_IDLE_S", default=15.0, minimum=0.0
    )
    with _path_lock(path):
        sig = _duckdb_file_sig(path)
        if expected is not None and sig != expected:
            raise DuckDBRevisionBusy("DuckDB file changed before checkout.")
        with _DUCKDB_LOCK:
            master = _DUCKDB_POOL.get(path)
        if master is not None and (master.retired or master.sig != sig):
            _retire_locked(master)
            if master.active:
                raise DuckDBRevisionBusy("Previous DuckDB generation is still in use.")
            master = None
        if master is None:
            master = _open_master(driver, path, sig)
        try:
            if sig != _duckdb_file_sig(path):
                raise DuckDBRevisionBusy("DuckDB file changed while opening.")
            cur = master.conn.cursor()
        except BaseException:
            _retire_locked(master)
            raise
        with _DUCKDB_LOCK:
            master.active += 1
            master.deadline = 0
        leased = master
    released = False

    def release() -> None:
        nonlocal released
        with _path_lock(path):
            if released:
                return
            released = True
            try:
                cur.close()
            finally:
                with _DUCKDB_LOCK:
                    leased.active -= 1
                if leased.active == 0:
                    if leased.retired or idle <= 0:
                        _retire_locked(leased)
                    else:
                        _idle(leased, idle)

    return cur, release


def close_duckdb_pools(database: str | Path | None = None) -> None:
    if str(database) == ":memory:":
        return
    if database is None:
        with _DUCKDB_LOCK:
            paths = list(_DUCKDB_POOL)
    else:
        paths = [str(Path(database).resolve())]
    for path in paths:
        with _path_lock(path):
            with _DUCKDB_LOCK:
                master = _DUCKDB_POOL.get(path)
            if master is not None:
                _retire_locked(master)


atexit.register(close_duckdb_pools)


_BQ_LOCK = threading.Lock()
_BQ_POOL: OrderedDict[tuple[Any, str | None, str | None], deque[Any]] = OrderedDict()
_BQ_MAX_KEYS = 16
_BQ_MAX_IDLE = 8


def checkout_bigquery_client(
    bq_module: Any, project: str | None, location: str | None
) -> tuple[Any, Callable[[bool], None]]:
    """Borrow a pooled BigQuery client keyed by (Client class, project, location)."""
    client_cls = bq_module.Client
    key = (client_cls, project, location)
    client = None
    with _BQ_LOCK:
        bucket = _BQ_POOL.get(key)
        if bucket:
            client = bucket.pop()
            _BQ_POOL.move_to_end(key)
    if client is None:
        client = client_cls(project=project, location=location)

    released = False
    release_lock = threading.Lock()

    def release(healthy: bool = True) -> None:
        nonlocal released
        with release_lock:
            if released:
                return
            released = True
        evicted: list[Any] = []
        keep = False
        if healthy:
            with _BQ_LOCK:
                bucket = _BQ_POOL.get(key)
                if bucket is None:
                    while len(_BQ_POOL) >= _BQ_MAX_KEYS:
                        _, old_bucket = _BQ_POOL.popitem(last=False)
                        evicted.extend(old_bucket)
                    bucket = deque()
                    _BQ_POOL[key] = bucket
                else:
                    _BQ_POOL.move_to_end(key)
                if len(bucket) < _BQ_MAX_IDLE:
                    bucket.append(client)
                    keep = True
        for stale in evicted:
            with suppress(Exception):
                stale.close()
        if not keep:
            with suppress(Exception):
                client.close()

    return client, release


def close_bigquery_pools() -> None:
    """Close and discard all idle pooled BigQuery clients."""
    with _BQ_LOCK:
        idle = [client for bucket in _BQ_POOL.values() for client in bucket]
        _BQ_POOL.clear()
    for client in idle:
        with suppress(Exception):
            client.close()


atexit.register(close_bigquery_pools)


def duckdb(
    table: str = "_query",
    *,
    database: str | Path,
    max_rows: int = 100_000,
    policy: Policy | None = None,
    snapshot: bool = False,
    **cache: Unpack[CacheOptions],
) -> Source:
    """Read-only DuckDB source with pooled cursors and optional frozen Parquet snapshots."""
    is_file_db = str(database) != ":memory:"

    async def execute(statement: Statement, ctx: Context, consume: Any = None) -> Any:
        revision: tuple[int, int, int] | None = None

        def open_cursor() -> tuple[Any, Callable[[], None]]:
            nonlocal revision
            revision = _duckdb_file_sig(database) if is_file_db else None
            return checkout_duckdb_cursor(database, idle_s_override=0.0 if snapshot else None, expected=revision)

        def collect(pair: tuple[Any, Callable[[], None]]) -> Any:
            con, _release = pair
            ctx.cancel_token.raise_if_cancelled()
            relation = con.sql(statement.sql, params=list(statement.params))
            if statement.schema_only:
                return Fields(tuple(relation.columns), frozenset(
                    name for name, kind in zip(relation.columns, relation.types, strict=True)
                    if str(kind) in ("TINYINT", "SMALLINT", "INTEGER", "UTINYINT", "USMALLINT", "UINTEGER")
                ))
            if consume is None:
                return duckdb_table(relation.to_arrow_table())
            if getattr(consume, "budget", 0):
                # EXPLAIN does not run the projection. Unknown cardinality is remote.
                import json
                plan = con.execute("EXPLAIN (FORMAT JSON) " + statement.sql, list(statement.params)).fetchall()[0]
                node = json.loads(plan[1])[0]
                while node["name"] in ("ORDER_BY", "PROJECTION") and len(node["children"]) == 1:
                    node = node["children"][0]
                estimate = node["extra_info"].get("Estimated Cardinality")
                if estimate is not None and str(estimate).isdigit():
                    consume.estimate(int(estimate) * sum(
                        32 if str(kind) in ("VARCHAR", "BLOB") else 8 for kind in relation.types
                    ))
            if (
                is_file_db
                and not snapshot
                and table != "_query"
                and getattr(consume, "allow_direct_duckdb", False)
                and not getattr(consume, "small", False)
            ):
                if "." in table:
                    consume.fallback_reason = "qualified_table"
                elif con.execute(
                    "SELECT 1 FROM duckdb_tables() WHERE database_name = current_database() "
                    "AND schema_name = current_schema() AND table_name = ? AND NOT temporary "
                    # Even a base table can compute volatile virtual columns.
                    # DuckDB 1.5.0 reports NULL for is_generated. Its catalog
                    # does expose the expression as a column default; when in
                    # doubt freeze ordinary defaults as well.
                    "AND NOT EXISTS (SELECT 1 FROM duckdb_columns() "
                    "WHERE database_name = current_database() AND schema_name = current_schema() "
                    "AND table_name = ? AND column_default IS NOT NULL)",
                    [table, table],
                ).fetchall():
                    result = consume.duckdb_direct(Path(database).resolve(), statement, con)
                    if result is not None:
                        if result.file_sig != revision:
                            raise DuckDBRevisionBusy("DuckDB file changed during result creation.")
                        return result
                    consume.fallback_reason = "non_monotonic_key"
                else:
                    consume.fallback_reason = "column_default_or_view"
            elif (
                not is_file_db
                and getattr(consume, "allow_direct_duckdb", False)
                and not getattr(consume, "small", False)
                and getattr(consume, "fallback_reason", None) is None
            ):
                consume.fallback_reason = "in_memory"
            with relation.to_arrow_reader(2048) as reader:
                return consume(duckdb_schema(reader.schema), reader)

        return await _blocking(
            open_cursor,
            collect,
            lambda pair: pair[0].interrupt(),
            lambda pair: pair[1](),
        )

    return Source("duckdb", table, execute, max_rows, policy, stream=execute, _connection=(Path(database).resolve(),), **cache)


async def _pool(dsn: str) -> Any:
    # Loop-local: sessions share the first connection attempt, not its cancellation.
    loop = asyncio.get_running_loop()
    pools = vars(loop).setdefault("_palier_postgres", {})
    task = pools.get(dsn)
    if task is None:
        driver = import_module("asyncpg")
        task = asyncio.ensure_future(driver.create_pool(dsn, min_size=1, max_size=8))
        pools[dsn] = task
    try:
        return await asyncio.shield(task)
    except BaseException:
        if task.done() and (task.cancelled() or task.exception()) and pools.get(dsn) is task:
            del pools[dsn]
        raise


async def close_postgres_pools() -> None:
    for connection in vars(asyncio.get_running_loop()).pop("_palier_snapshots", set()):
        connection.terminate()
    pools = vars(asyncio.get_running_loop()).pop("_palier_postgres", {})
    for task in pools.values():
        if not task.cancelled() and task.exception() is None:
            pool = task.result()
            try:
                await asyncio.wait_for(pool.close(), 5)
            except Exception:  # noqa: BLE001 - force release even on driver teardown errors
                pool.terminate()


def postgres(
    table: str = "_query",
    *,
    dsn: str,
    max_rows: int = 100_000,
    policy: Policy | None = None,
    **cache: Unpack[CacheOptions],
) -> Source:
    def convert(fields: Any, rows: Any, remote: bool = False) -> Any:
        pa = import_module("pyarrow")
        # Empty and all-null results have no values to infer from. In
        # particular, a valid row_key must survive a filter matching zero rows.
        types = {
            "bool": pa.bool_(),
            "int2": pa.int16(),
            "int4": pa.int32(),
            "int8": pa.int64(),
            "float4": pa.float32(),
            "float8": pa.float64(),
            "date": pa.date32(),
            "timestamp": pa.timestamp("us"),
            "timestamptz": pa.timestamp("us", tz="UTC"),
            "bytea": pa.binary(),
            "text": pa.string(),
            "varchar": pa.string(),
            "bpchar": pa.string(),
            "uuid": pa.string(),
        }
        columns = {}
        schema = []
        for i, field in enumerate(fields):
            values = [row[i] for row in rows]
            kind = field.type.name
            if kind == "uuid":
                values = [str(value) if value is not None else None for value in values]
            dtype = types.get(kind)
            if remote and dtype is None:
                # The Arrow stream must have one stable schema across pages.
                # Preserve exact numerics as decimal strings, including all-null batches.
                if kind not in ("numeric", "json", "jsonb", "inet", "time", "timetz", "interval"):
                    raise ValueError(f"Cast unsupported remote PostgreSQL type {kind!r} in the projection.")
                dtype = pa.string()
                values = [None if v is None else str(v) for v in values]
            array = pa.array(values, type=dtype)
            columns[field.name] = array
            # asyncpg attributes have no numeric typmod. Never infer a scale
            # from the first cursor batch; another may be wider or all-null.
            logical = {b"palier:logical": b"numeric"} if remote and kind == "numeric" else None
            schema.append(pa.field(field.name, array.type, metadata=logical))
        return pa.table(columns, schema=pa.schema(schema))


    async def execute(statement: Statement, ctx: Context, consume: Any = None) -> Any:
        pool = await _pool(dsn)
        if hasattr(consume, "postgres"):
            direct = await consume.postgres(dsn, pool, statement, convert)
            if direct is not None:
                return direct
            if consume.key:
                # The keyed remote path owns its order (for seek predicates).
                # Restore it when planning chose the ordinary Arrow cursor.
                ordering = consume.ordering
                if not any(n == consume.key for n, _, _ in ordering):
                    ordering += ((consume.key, ordering[-1][1] if ordering else False, True),)
                order = ", ".join(
                    '"' + name.replace('"', '""') + '"' + (" DESC" if desc else " ASC")
                    + (" NULLS LAST" if last else " NULLS FIRST")
                    for name, desc, last in ordering
                )
                statement = Statement(statement.sql + " ORDER BY " + order, statement.params)
        async with pool.acquire() as con:
            ctx.cancel_token.raise_if_cancelled()
            if consume is None:
                prepared = await con.prepare(statement.sql)
                if statement.schema_only:
                    attrs = prepared.get_attributes()
                    return Fields(tuple(f.name for f in attrs), frozenset(
                        f.name for f in attrs if f.type.name in ("int2", "int4")
                    ))
                rows = await prepared.fetch(*statement.params)
                return await asyncio.to_thread(convert, prepared.get_attributes(), rows)
            # One MVCC snapshot and one cursor, not one query per page.
            async with con.transaction(isolation="repeatable_read", readonly=True):
                prepared = await con.prepare(statement.sql)
                fields = prepared.get_attributes()
                if getattr(consume, "hidden", 0):
                    fields = fields[:-consume.hidden]
                cursor = await prepared.cursor(*statement.params)
                schema = convert(fields, (), True).schema
                loop = asyncio.get_running_loop()

                active: asyncio.Task[Any] | None = None
                stopped = False

                async def fetch() -> Any:
                    nonlocal active
                    if stopped:
                        raise asyncio.CancelledError
                    active = asyncio.current_task()
                    try:
                        return await cursor.fetch(2048)
                    finally:
                        active = None

                def batches() -> Any:
                    while True:
                        ctx.cancel_token.raise_if_cancelled()
                        rows = asyncio.run_coroutine_threadsafe(fetch(), loop).result()
                        if not rows:
                            break
                        yield from convert(fields, rows, True).to_batches()

                task = asyncio.create_task(asyncio.to_thread(consume, schema, batches()))
                try:
                    return await asyncio.shield(task)
                except asyncio.CancelledError:
                    # Interrupt the driver on its own loop. Join the consumer
                    # before releasing its transaction back to the pool.
                    stopped = True
                    if active is not None:
                        active.cancel()
                    with suppress(Exception, asyncio.CancelledError):
                        await task
                    raise

    return Source(
        "postgres",
        table,
        execute,
        max_rows,
        policy,
        stream=execute,
        _connection=(hashlib.sha256(dsn.encode()).digest(),),
        **cache,
    )


def _bq_type(value: Any) -> str:
    value = _scalar(value)
    if isinstance(value, dt.datetime):
        return "TIMESTAMP" if value.tzinfo else "DATETIME"
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise TypeError("Expected a finite BigQuery decimal.")
        return "BIGNUMERIC" if value.adjusted() >= 29 or int(value.as_tuple().exponent) < -9 else "NUMERIC"
    types = {
        str: "STRING",
        bool: "BOOL",
        int: "INT64",
        float: "FLOAT64",
        dt.date: "DATE",
        dt.time: "TIME",
        bytes: "BYTES",
    }
    try:
        return types[type(value)]
    except KeyError:
        raise TypeError(f"Unsupported BigQuery parameter: {type(value).__name__}.") from None


def bigquery(
    table: str = "_query",
    *,
    project: str | None = None,
    location: str | None = None,
    maximum_bytes_billed: int | None = None,
    read_api: Literal["auto", "rest"] = "auto",
    snapshot: Literal["auto", "off"] = "auto",
    max_rows: int = 100_000,
    policy: Policy | None = None,
    **cache: Unpack[CacheOptions],
) -> Source:
    if snapshot not in ("auto", "off"):
        raise ValueError("Expected snapshot='auto' or 'off'.")
    if read_api not in ("auto", "rest"):
        raise ValueError("Expected read_api='auto' or 'rest'.")
    if maximum_bytes_billed is not None and (
        type(maximum_bytes_billed) is not int or maximum_bytes_billed <= 0
    ):
        raise ValueError("maximum_bytes_billed must be a positive integer.")

    async def execute(statement: Statement, ctx: Context, consume: Any = None) -> Any:
        bq = import_module("google.cloud.bigquery")

        params = [
            bq.ScalarQueryParameter(f"p{i}", _bq_type(v), _scalar(v))
            for i, v in enumerate(statement.params, 1)
        ]
        config = bq.QueryJobConfig(use_legacy_sql=False, query_parameters=params)
        if statement.schema_only:
            config.dry_run = True
        if maximum_bytes_billed is not None:
            config.maximum_bytes_billed = maximum_bytes_billed

        def submit() -> tuple[Any, Any, Callable[[bool], None]]:
            client, release = checkout_bigquery_client(bq, project, location)
            try:
                ctx.cancel_token.raise_if_cancelled()
                return client, client.query(statement.sql, job_config=config), release
            except BaseException:
                release(False)
                raise

        # A query job can already be complete while its Storage read is
        # blocked. Cancelling just the SQL job would not release that stream.
        storage: Any = None
        lock = threading.Lock()
        stopped = threading.Event()
        failed = False

        def close_storage() -> None:
            nonlocal storage
            with lock:
                reader, storage = storage, None
            if reader is not None:
                reader.transport.close()

        def abort(triple: tuple[Any, Any, Callable[[bool], None]]) -> None:
            stopped.set()
            try:
                close_storage()
            finally:
                if not statement.schema_only:
                    triple[1].cancel()

        def download(job: Any, consume: Callable[..., Any]) -> Any:
            nonlocal storage
            rows = job.result()
            ctx.cancel_token.raise_if_cancelled()
            reader = None
            if read_api == "auto" and getattr(job, "destination", None) is not None:
                try:
                    module = import_module("google.cloud.bigquery_storage")
                except ModuleNotFoundError as exc:
                    if exc.name != "google.cloud.bigquery_storage":
                        raise
                else:
                    reader = module.BigQueryReadClient()
                    with lock:
                        storage = reader
            try:
                if stopped.is_set():
                    raise asyncio.CancelledError
                # The SDK can still serve a small, already cached response
                # without opening a stream. Never retry a partial read via REST.
                options = {} if reader is None else {"max_queue_size": 1, "max_stream_count": 1}
                batches = iter(rows.to_arrow_iterable(bqstorage_client=reader, **options))
                expected = getattr(rows, "total_rows", None)

                def checked(first: Any) -> Any:
                    count = 0
                    for batch in chain((first,), batches):
                        count += batch.num_rows
                        yield batch
                    if expected is not None and count != expected:
                        raise ValueError("Incomplete BigQuery result.")

                try:
                    first = next(batches, None)
                    if first is None:
                        if expected:
                            raise ValueError("Incomplete BigQuery result.")
                        return consume(job.to_arrow(create_bqstorage_client=False).schema, ())
                    return consume(first.schema, checked(first))
                finally:
                    if hasattr(batches, "close"):
                        batches.close()
            finally:
                close_storage()

        def collect(triple: tuple[Any, Any, Callable[[bool], None]]) -> Any:
            nonlocal failed
            client, job, _ = triple
            try:
                if statement.schema_only:
                    if not job.schema:
                        raise ValueError("BigQuery did not return a schema for the dry run.")
                    return tuple(field.name for field in job.schema)
                try:
                    if consume is not None:
                        if (hasattr(consume, "bigquery") and hasattr(client, "list_rows")
                                and hasattr(client, "get_table")):
                            return consume.bigquery(client, job, project, location, maximum_bytes_billed, read_api)
                        return download(job, consume)
                    return job.to_arrow(create_bqstorage_client=False)
                finally:
                    from ..ui._bigquery_usage import JobStats

                    ctx._bq_jobs.append(JobStats.read(job))
            except BaseException:
                failed = True
                raise

        return await _blocking(
            submit,
            collect,
            abort,
            lambda triple: triple[2](not failed and not stopped.is_set()),
        )

    return Source(
        "bigquery",
        table,
        execute,
        max_rows,
        policy,
        stream=execute,
        _connection=(project, location, maximum_bytes_billed, read_api),
        snapshot=snapshot == "auto",
        **cache,
    )
