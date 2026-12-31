"""Reduce analytical views inside the original filtered plan, before its row guard."""

from __future__ import annotations

from typing import Any

from ..charts import MAX_POINTS, _normalize_css_color
from ..dataset import Dataset, _polars, local
from ..dataset.parquet import Plan
from ..dataset.sql import Compiler
from .data import _check_block_data
from .warehouse import Warehouse

Relation = Dataset | Warehouse
MAX_CELLS = 10_000


def relation(data: Any) -> Relation | None:
    _check_block_data(data)
    if isinstance(data, (Dataset, Warehouse)):
        return data
    # A bare LazyFrame should benefit from pushdown too. Lists and Arrow
    # tables are still valid inputs without the optional Polars dependency.
    if type(data).__module__.startswith("polars."):
        return local(data)
    return None


def _number(plan: Plan, name: str) -> Any:
    pl = _polars()
    dtype = plan.lazy.collect_schema()[name]
    if dtype == pl.Null:
        return pl.col(name).cast(pl.Float64)
    if not dtype.is_numeric():
        raise ValueError(f'Expected a numeric column for "{name}".')
    field = pl.col(name)
    if dtype.is_float():
        return pl.when(field.is_finite()).then(field.cast(pl.Float64))
    if dtype in (pl.Int32, pl.UInt32):
        return field.cast(pl.Int64)
    return field


def _finite(c: Compiler, field: str, *, floating: bool = False) -> str:
    dialect = c.source.dialect
    kind = {"duckdb": "DOUBLE", "postgres": "DOUBLE PRECISION", "bigquery": "FLOAT64"}[dialect]
    number = f"CAST({field} AS {kind})"
    check = {
        "duckdb": f"isfinite({field})",
        "postgres": f"ABS({number}) < CAST('Infinity' AS DOUBLE PRECISION)",
        "bigquery": f"NOT IS_INF({number}) AND NOT IS_NAN({number})",
    }[dialect]
    return f"CASE WHEN {check} THEN {number if floating else field} END"


def _position(data: Warehouse, c: Compiler) -> str:
    order = data._order(c)
    return "ROW_NUMBER() OVER (" + ("ORDER BY " + order if order else "") + ")"


def _bq_sort_columns(data: Warehouse, c: Compiler) -> str:
    """Keep the caller's sort keys separate from the visible channels."""
    return "".join(f", s.{c.ident(name)} AS _sort{i}" for i, (name, _, _) in enumerate(data._ordering))


def _bq_order(data: Warehouse, prefix: str = "") -> str:
    # Explicit boolean keys preserve NULLS FIRST/LAST inside ARRAY_AGG,
    # whose ORDER BY does not have the full syntax of query ORDER BY.
    order = []
    for i, (_, desc, last) in enumerate(data._ordering):
        field = f"{prefix}_sort{i}"
        order.extend([field + (" IS NULL" if last else " IS NOT NULL"), field + (" DESC" if desc else " ASC")])
    return ", ".join(order)


def _point_key(c: Compiler, key: str) -> str:
    # NaN and infinity are null in the chart payload. Reject them even if
    # they fall outside the sample, without treating a string "NaN" as null.
    if c.source.dialect == "duckdb":
        invalid = f"typeof({key}) IN ('FLOAT','DOUBLE') AND NOT isfinite(TRY_CAST({key} AS DOUBLE))"
    elif c.source.dialect == "postgres":
        invalid = (f"pg_typeof({key}) IN ('real'::regtype, 'double precision'::regtype) "
                   f"AND CAST({key} AS TEXT) IN ('NaN','Infinity','-Infinity')")
    else:
        invalid = (f"TYPEOF({key}) = 'FLOAT64' AND LOWER(SAFE_CAST({key} AS STRING)) "
                   "IN ('nan','+inf','inf','-inf','infinity','-infinity')")
    return f"CASE WHEN {invalid} THEN NULL ELSE {key} END"


def matrix(data: Relation, x: str, y: str, value: str, agg: str) -> Relation:
    # SQL SUM, unlike the usual KPI sum, must keep an all-null cell null.
    if isinstance(data, Warehouse):
        def query(c: Compiler, base: str) -> str:
            op = "AVG" if agg == "mean" else "SUM"
            columns = (f"s.{c.ident(x)} AS _x, s.{c.ident(y)} AS _y, "
                       f"{_finite(c, 's.' + c.ident(value))} AS _v")
            grouped = f"SELECT _x, _y, {op}(_v) AS _value"
            if not data._ordering:
                # There is no first row on an unordered relation. Only sort
                # the reduced cells, never number the entire fact table.
                return (
                    f"WITH _cells AS (SELECT {columns} FROM ({base}) AS s) "
                    f"{grouped} FROM _cells GROUP BY _x, _y ORDER BY _x, _y"
                )
            if c.source.dialect == "bigquery":
                # The first sort tuple *per cell* suffices. Independent MINs
                # could combine fields from different rows into a false tuple.
                fields = ", ".join(f"_sort{i}" for i in range(len(data._ordering)))
                return (
                    f"WITH _cells AS (SELECT {columns}{_bq_sort_columns(data, c)} FROM ({base}) AS s), "
                    f"_grouped AS ({grouped}, ARRAY_AGG(STRUCT({fields}) ORDER BY {_bq_order(data)} LIMIT 1)"
                    "[OFFSET(0)] AS _first FROM _cells GROUP BY _x, _y) "
                    "SELECT _x, _y, _value FROM _grouped "
                    f"ORDER BY {_bq_order(data, '_first.')}, _x, _y"
                )
            return (
                f"WITH _cells AS (SELECT {columns}, {_position(data, c)} AS _pos FROM ({base}) AS s) "
                f"{grouped} FROM _cells GROUP BY _x, _y ORDER BY MIN(_pos)"
            )

        if data.source.max_rows > MAX_CELLS:
            return data._top(MAX_CELLS + 1, query)
        return data._step(query, preserve=False)  # Keep the warehouse's overflow sentinel.

    def group(plan: Plan) -> Plan:
        pl = _polars()
        v = pl.col("_v")
        measure = v.mean() if agg == "mean" else pl.when(v.count() > 0).then(v.sum())
        cells = (plan.lazy.select(pl.col(x).alias("_x"), pl.col(y).alias("_y"), _number(plan, value).alias("_v"))
                 .group_by("_x", "_y", maintain_order=True).agg(measure.alias("_value")).limit(MAX_CELLS + 1))
        return plan.step(cells, "matrix", x, y, value, agg)

    return data._step(group)


def distribution(data: Relation, x: str, bins: int) -> Relation:
    """One result row per non-empty bin, plus exclusions folded into bin zero.

    SQL corrects the estimated index against the actual boundary in both
    directions. Polars searches the (at most 199) interior edges directly.
    The selected range and the displayed count must agree even at a boundary.
    """
    if isinstance(data, Warehouse):
        def query(c: Compiler, base: str) -> str:
            number = _finite(c, "s." + c.ident(x), floating=True)
            integer = "INT64" if c.source.dialect == "bigquery" else "BIGINT"
            return (
                f"WITH _numbers AS (SELECT {number} AS _v FROM ({base}) AS s), "
                "_bounds AS (SELECT MIN(_v) AS _lo, MAX(_v) AS _hi FROM _numbers), "
                "_positions AS (SELECT _v, _lo, _hi, CASE WHEN _v IS NULL OR _hi = _lo THEN 0 "
                f"ELSE LEAST({bins - 1}, FLOOR((_v - _lo) / NULLIF(_hi - _lo, 0) * {bins})) END AS _i "
                "FROM _numbers CROSS JOIN _bounds), "
                f"_bins AS (SELECT CAST(CASE WHEN _i > 0 AND _v < _lo + (_hi - _lo) * _i / {bins} THEN _i - 1 "
                f"WHEN _i < {bins - 1} AND _hi > _lo AND _v >= _lo + (_hi - _lo) * (_i + 1) / {bins} THEN _i + 1 "
                f"ELSE _i END AS {integer}) AS _bin, _v FROM _positions) "
                "SELECT _bin, MIN(_v) AS _lo, MAX(_v) AS _hi, COUNT(_v) AS _count, "
                "COUNT(*) - COUNT(_v) AS _excluded FROM _bins GROUP BY _bin"
            )

        return data._step(query, preserve=False)

    def group(plan: Plan) -> Plan:
        pl = _polars()
        v = pl.col("_v")
        # A scalar divisor can become multiplication by its reciprocal in
        # SIMD batches (3 * .1 != 3 / 10). Divide elementwise like Python.
        divisor = pl.lit(pl.Series([float(bins)] * (bins - 1), dtype=pl.Float64))
        edges = v.min() + (v.max() - v.min()) * pl.int_range(1, bins) / divisor
        index = (pl.when(v.is_not_null() & (v.max() > v.min()))
                 .then(edges.search_sorted(v, side="right")).otherwise(0))
        counts = (plan.lazy.select(_number(plan, x).cast(pl.Float64).alias("_v"))
                  .group_by(index.alias("_bin"))
                  .agg(v.min().alias("_lo"), v.max().alias("_hi"),
                       v.count().alias("_count"), v.null_count().alias("_excluded")))
        return plan.step(counts, "distribution", x, bins)

    return data._step(group)


def bridge(data: Relation, x: str, y: str, start: float) -> Relation:
    if isinstance(data, Warehouse):
        def query(c: Compiler, base: str) -> str:
            if c.source.dialect == "bigquery":
                # This is the one view that needs a global running total.
                # One output per input: cap the window's input, keeping the
                # extra row that makes oversized results fail explicitly.
                base = f"SELECT * FROM ({base}) AS _bounded LIMIT {data.source.max_rows + 1}"
            return (
                f"WITH _steps AS (SELECT s.{c.ident(x)} AS _x, {_finite(c, 's.' + c.ident(y))} AS _v, "
                f"{_position(data, c)} AS _pos FROM ({base}) AS s) SELECT _x, _v, "
                f"{c.literal(start)} + SUM(_v) OVER (ORDER BY _pos ROWS UNBOUNDED PRECEDING) AS _total "
                "FROM _steps ORDER BY _pos"
            )

        return data._step(query, preserve=False)

    def running(plan: Plan) -> Plan:
        pl = _polars()
        steps = plan.lazy.select(pl.col(x).alias("_x"), _number(plan, y).alias("_v"))
        return plan.step(steps.with_columns((pl.col("_v").cum_sum() + start).alias("_total")), "bridge", x, y, start)

    return data._step(running)


def _bq_observations(
    data: Warehouse, c: Compiler, base: str, projection: str, channels: str, stats: list[str],
    identity: str | None, cap: int,
) -> str:
    """Top-k by a repeatable per-observation score, without a global rank."""
    order = _bq_order(data)
    if identity is not None:
        # COUNT(DISTINCT ...) in _stats checks this key on the whole input.
        draws = f"_draws AS (SELECT *, TO_JSON_STRING({identity}) AS _draw FROM _points)"
    else:
        # Hashing the tuple alone would pick all identical points or none.
        # Number only identical observations. The arbitrary order inside
        # that partition cannot change the visible sample. JSON also avoids
        # partitioning directly on a FLOAT64 channel, illegal in GoogleSQL.
        draws = (
            f"_tagged AS (SELECT *, TO_JSON_STRING(STRUCT({channels})) AS _tuple FROM _points), "
            "_draws AS (SELECT *, CONCAT(CAST(ROW_NUMBER() OVER (PARTITION BY _tuple) AS STRING), "
            "':', _tuple) AS _draw FROM _tagged)"
        )
    # Resolve hash ties independently of input order. For small inputs skip
    # both score keys, so a caller's explicit (possibly hidden) sort wins.
    fallback = f"{order}, {channels}" if order else channels
    return (
        f"WITH _points AS (SELECT {projection}{_bq_sort_columns(data, c)} FROM ({base}) AS s), "
        f"_stats AS (SELECT {', '.join(stats)} FROM _points), {draws} "
        f"SELECT {channels}, _stats.* FROM _draws CROSS JOIN _stats "
        f"ORDER BY IF(_population > {cap}, FARM_FINGERPRINT(_draw), NULL), "
        f"IF(_population > {cap}, _draw, NULL), {fallback}"
    )


def observations(
    data: Relation, x: str, y: str, color: str | None, size: str | float | None, key: str | None,
) -> tuple[Relation, list[str]]:
    """Sample observations, not distinct values: repetitions retain their weight.

    The last (optional) channel is the colour column. A CSS colour is a literal
    only when there isn't a column by that name. Statistics describe *all*
    input rows so a duplicate key cannot be hidden by sampling.
    """
    names = list(dict.fromkeys(n for n in (y, x, size, key, color) if isinstance(n, str)))
    ambiguous = (isinstance(color, str) and color not in (x, y, size, key)
                 and _normalize_css_color(color) is not None)

    if isinstance(data, Warehouse):
        cap = min(MAX_POINTS, data.source.max_rows)
        schema = (data._columns if data._columns is not None else data._describe()) if ambiguous else None

        def query(c: Compiler, base: str) -> str:
            fields = names[:-1] if schema is not None and color not in schema().names else names
            aliases = [f"_p{i}" for i in range(len(fields))]
            projection = ", ".join(f"s.{c.ident(name)} AS {alias}" for name, alias in zip(fields, aliases, strict=True))
            order = ", ".join(aliases)
            stats = ["COUNT(*) AS _population"]
            identity = aliases[fields.index(key)] if key is not None else None
            if identity is not None:
                stats.append(f"COUNT(DISTINCT {_point_key(c, identity)}) AS _unique")
            if color in fields:
                group = aliases[fields.index(color)]
                stats.append(f"COUNT(DISTINCT {group}) + CASE WHEN COUNT({group}) < COUNT(*) THEN 1 ELSE 0 END AS _groups")
            if c.source.dialect == "bigquery":
                return _bq_observations(data, c, base, projection, order, stats, identity, cap)
            score = "hash(_rank)" if c.source.dialect == "duckdb" else "md5(CAST(_rank AS TEXT))"
            return (
                f"WITH _points AS (SELECT {projection}, {_position(data, c)} AS _pos FROM ({base}) AS s), "
                f"_stats AS (SELECT {', '.join(stats)} FROM _points), "
                f"_ranks AS (SELECT *, ROW_NUMBER() OVER (ORDER BY {order}) AS _rank FROM _points) "
                f"SELECT {order}, _stats.* FROM _ranks CROSS JOIN _stats "
                f"ORDER BY CASE WHEN _population > {cap} THEN {score} END, "
                f"CASE WHEN _population > {cap} THEN _rank ELSE _pos END"
            )

        return data._top(cap, query), names

    def sample(plan: Plan) -> Plan:
        pl = _polars()
        fields = names[:-1] if ambiguous and color not in plan.lazy.collect_schema() else names
        stats = [pl.len().alias("_population")]
        if key is not None:
            identity = pl.col(key)
            if plan.lazy.collect_schema()[key].is_float():
                identity = identity.filter(identity.is_finite())
            stats.append(identity.drop_nulls().n_unique().alias("_unique"))
        if color in fields:
            stats.append(pl.col(color).n_unique().alias("_groups"))
        point = pl.struct([pl.col(name).alias(f"_p{i}") for i, name in enumerate(fields)])
        # Below the cap all sort keys are equal: preserve the caller's order.
        order = [pl.when(pl.len() > MAX_POINTS).then(pl.col(name)) for name in fields]
        points = point.sort_by(order, maintain_order=True).sample(n=pl.min_horizontal(pl.len(), pl.lit(MAX_POINTS)), seed=0)
        rows = plan.lazy.select(points.alias("_point"), *stats).unnest("_point")
        return plan.step(rows, "observations", x, y, color, size, key, MAX_POINTS)

    return data._step(sample), names
