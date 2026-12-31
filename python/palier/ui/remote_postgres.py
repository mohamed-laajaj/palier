"""PostgreSQL: seek within a read-only MVCC cut, never offset through wide rows."""

from __future__ import annotations

import asyncio
import json
import math
import re
from collections import OrderedDict
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from importlib import import_module
from typing import Any

from ..dataset.sql import Statement
from ..knobs import env_int
from ._filters import predicates
from .jobs import Context
from .results import (
    MAX_VIEWS,
    TILE,
    DirectResult,
    Expired,
    Reader,
    ResultBuilder,
    _ExcelLimit,
    _ident,
    view_key,
)

Ordering = tuple[tuple[str, bool, bool], ...]


async def estimate(con: Any, statement: Statement, builder: ResultBuilder) -> None:
    raw = await con.fetchval(
        "EXPLAIN (FORMAT JSON) " + statement.sql, *statement.params
    )
    plan = json.loads(raw)[0]["Plan"]
    builder.estimate(plan["Plan Rows"] * plan["Plan Width"])


@dataclass
class View:
    relation: str
    args: tuple[Any, ...]
    order: Ordering
    rows: int
    anchors: OrderedDict[int, tuple[Any, ...]] = field(default_factory=OrderedDict)

    @property
    def suffix(self) -> str:
        return " ORDER BY " + ", ".join(
            _ident(name)
            + (" DESC" if desc else " ASC")
            + (" NULLS LAST" if last else " NULLS FIRST")
            for name, desc, last in self.order
        )

    def seek(self, anchor: tuple[Any, ...]) -> tuple[str, tuple[Any, ...]]:
        """Lexicographic successor, including ties and nullable sort keys."""
        args = list(self.args)
        terms: list[tuple[str, str]] = []
        for i, ((name, desc, last), value) in enumerate(
            zip(self.order, anchor, strict=True)
        ):
            col = _ident(name)
            if value is None:
                terms.append(
                    (f"{col} IS NULL", "FALSE" if last else f"{col} IS NOT NULL")
                )
            else:
                args.append(value)
                marker = "$" + str(len(args))
                comparison = f"{col} {'<' if desc else '>'} {marker}"
                if last and i < len(self.order) - 1:
                    comparison = f"({comparison} OR {col} IS NULL)"
                terms.append((f"{col} = {marker}", comparison))
        # Allow Postgres to use a composite B-tree start bound on the common path.
        if (
            len(terms) > 1
            and len({d for _, d, _ in self.order}) == 1
            and None not in anchor
            and all(not last for _, _, last in self.order[:-1])
        ):
            fields = ", ".join(_ident(n) for n, _, _ in self.order)
            params = ", ".join(f"${i + 1}" for i in range(len(self.args), len(args)))
            return (
                f" WHERE ({fields}) {'<' if self.order[0][1] else '>'} ({params})",
                tuple(args),
            )
        expr = terms[-1][1]
        for same, after in reversed(terms[:-1]):
            expr = f"({after} OR ({same} AND {expr}))"
        return " WHERE " + expr, tuple(args)


class PostgresResult(DirectResult):
    backend = "postgres"

    def __init__(
        self,
        schema: Any,
        builder: ResultBuilder,
        root: Any,
        snapshot: str,
        pool: Any,
        fields: Any,
        convert: Callable[..., Any],
        statement: Statement,
    ) -> None:
        super().__init__(schema, builder.key, 0)
        self.root, self.snapshot, self.pool = root, snapshot, pool
        self.fields, self.convert = fields, convert
        self.statement = statement
        self.order = builder.ordering
        self.cache: OrderedDict[tuple[Any, ...], View] = OrderedDict()

    @classmethod
    async def open(
        cls,
        dsn: str,
        pool: Any,
        statement: Statement,
        ctx: Context,
        builder: ResultBuilder,
        convert: Callable[..., Any],
    ) -> PostgresResult:
        ctx.cancel_token.raise_if_cancelled()
        loop_state = vars(asyncio.get_running_loop())
        active = loop_state.setdefault("_palier_snapshots", set())
        opening = loop_state.get("_palier_snapshots_opening", 0)
        cap = env_int("PALIER_MAX_PG_SNAPSHOTS", default=16, minimum=1, maximum=1024)
        if len(active) + opening >= cap:
            raise RuntimeError(
                f"PostgreSQL snapshot limit reached (PALIER_MAX_PG_SNAPSHOTS={cap}). "
                "Close unused remote tables or raise PALIER_MAX_PG_SNAPSHOTS."
            )
        loop_state["_palier_snapshots_opening"] = opening + 1
        root = None
        try:
            # Keep the exported snapshot outside the normal query pool. Otherwise a
            # handful of idle tabs could starve their own page and export requests.
            root = await import_module("asyncpg").connect(dsn)
            ctx.cancel_token.raise_if_cancelled()
            await root.execute("BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY")
            snapshot = await root.fetchval("SELECT pg_export_snapshot()")
            if not re.fullmatch(r"[A-Fa-f0-9-]+", snapshot):
                raise ValueError("Invalid snapshot ID.")
            fields = (await root.prepare(statement.sql)).get_attributes()
            if len({f.name for f in fields}) != len(fields):
                raise ValueError("Duplicate PostgreSQL column.")
            if builder.hidden:
                fields = fields[:-builder.hidden]  # anchors still read private sort keys from the row
            schema = convert(fields, (), True).schema
            self = cls(
                schema, builder, root, snapshot, pool, fields, convert, statement
            )
            assert builder.key is not None
            total, unique = await root.fetchrow(
                f"SELECT count(*), count(DISTINCT {_ident(builder.key)}) FROM ({statement.sql}) AS _source",
                *statement.params,
            )
            if total != unique:
                raise ValueError("Remote row_key values must be unique and non-null.")
            self.base.rows = total
            ctx.cancel_token.raise_if_cancelled()
            # Install the backstop before publishing the snapshot, in its own
            # read-only transaction. Keep a stricter DBA setting unchanged.
            limit_ms = min(math.ceil(min(builder.result_ttl, 2_147_484) * 1000) + 5_000, 2_147_483_647)
            await root.execute(
                "SELECT pg_catalog.set_config(name, $1, true) FROM pg_catalog.pg_settings "
                "WHERE name = 'idle_in_transaction_session_timeout' "
                "AND (setting::bigint = 0 OR setting::bigint > $2)",
                str(limit_ms), limit_ms,
            )
            ctx.cancel_token.raise_if_cancelled()
            active.add(root)
            return self
        except BaseException:
            if root is not None:
                root.terminate()
            raise
        finally:
            loop_state["_palier_snapshots_opening"] = max(
                0, loop_state.get("_palier_snapshots_opening", 1) - 1
            )

    def _dispose(self) -> None:
        if self.root is not None:
            vars(asyncio.get_running_loop()).get("_palier_snapshots", set()).discard(
                self.root
            )
            self.root.terminate()
            self.root = None

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[Any]:
        if self.root is None or self.root.is_closed():
            raise Expired
        async with (
            self.pool.acquire() as con,
            con.transaction(isolation="repeatable_read", readonly=True),
        ):
            # The ID comes only from pg_export_snapshot and is validated above.
            # PG <= 17 reports 22023 (invalid_parameter_value), PG 18+ reports
            # 42704 (undefined_object), and a mid-exit race reports 55000
            # (object_not_in_prerequisite_state) once the source tx leaves ProcArray.
            try:
                await con.execute(f"SET TRANSACTION SNAPSHOT '{self.snapshot}'")
            except Exception as exc:
                if getattr(exc, "sqlstate", None) in {"22023", "42704", "55000"}:
                    self.retire()
                    raise Expired from exc
                raise
            yield con

    async def resolve(self, reader: Reader) -> View:
        if self.root is None or self.root.is_closed():
            raise Expired
        token = view_key(reader.request)
        if token in self.cache:
            self.cache.move_to_end(token)
            return self.cache[token]
        sort, desc, text, filters = token
        order = self.order if sort is None else ((self.names[sort], desc, True),)
        assert self.key
        # The unique non-null key ends the tuple. Later columns cannot break a tie.
        names = [name for name, _, _ in order]
        if self.key in names:
            order = order[: names.index(self.key) + 1]
        else:
            order = (*order, (self.key, order[-1][1] if order else False, True))
        args = list(self.statement.params)
        terms = predicates("postgres", self.base.schema, [_ident(n) for n in self.names], text, filters, args)
        relation = f"({self.statement.sql}) AS _result"
        rows = self.base.rows
        if terms:
            relation = (
                f"(SELECT * FROM {relation} WHERE {' AND '.join(terms)}) AS _filtered"
            )
            async with self.transaction() as con:
                rows = await con.fetchval("SELECT count(*) FROM " + relation, *args)
        view = View(relation, tuple(args), order, rows)
        self.cache[token] = view
        if len(self.cache) > MAX_VIEWS:
            self.cache.popitem(last=False)
        return view

    async def fetch_page(
        self, reader: Reader, view: View, offset: int, limit: int
    ) -> Any:
        async with self.transaction() as con:
            where, args = "", view.args
            if offset:
                anchor = view.anchors.get(offset)
                if anchor is None:
                    # An arbitrary scrollbar jump has no preceding page. Only
                    # find the sort tuple at that offset, not the wide projection.
                    keys = ", ".join(_ident(n) for n, _, _ in view.order)
                    record = await con.fetchrow(
                        f"SELECT {keys} FROM {view.relation}{view.suffix} LIMIT 1 OFFSET ${len(args) + 1}",
                        *args,
                        offset - 1,
                    )
                    anchor = tuple(record)
                where, args = view.seek(anchor)
            rows = await con.fetch(
                f"SELECT * FROM {view.relation}{where}{view.suffix} LIMIT ${len(args) + 1}",
                *args,
                limit,
            )
        if rows:
            view.anchors[offset + len(rows)] = tuple(
                rows[-1][n] for n, _, _ in view.order
            )
            if len(view.anchors) > 256:
                view.anchors.popitem(last=False)
        return await asyncio.to_thread(self.convert, self.fields, rows, True)

    async def export(self, reader: Reader, view: View) -> AsyncIterator[Any]:
        async with self.transaction() as con:
            if reader.request.get("xlsx"):
                text = [
                    _ident(f.name)
                    for f in self.fields
                    if f.type.name in {"text", "varchar", "bpchar", "json", "jsonb"}
                ]
                if text:
                    # Count supplementary code points twice, as Excel does.
                    check = " OR ".join(
                        f"(octet_length({col}::text) > 32767 AND "
                        f"length({col}::text) + length(regexp_replace({col}::text, "
                        r"U&'[\0001-\FFFF]', '', 'g')) > 32767)"
                        for col in text
                    )
                    if await con.fetchval(
                        f"SELECT EXISTS(SELECT 1 FROM {view.relation} WHERE {check})",
                        *view.args,
                    ):
                        raise _ExcelLimit
            stmt = await con.prepare(f"SELECT * FROM {view.relation}{view.suffix}")
            cursor = await stmt.cursor(*view.args)
            size = min(TILE, max(1, self.target_batch_bytes // (8 * len(self.fields))))
            while rows := await cursor.fetch(size):
                table = await asyncio.to_thread(self.convert, self.fields, rows, True)
                size = max(
                    1,
                    min(
                        TILE,
                        len(rows) * self.target_batch_bytes // max(1, table.nbytes),
                    ),
                )
                yield table
