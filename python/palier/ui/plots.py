"""Observation, bridge, target, matrix and distribution views with typed filter domains."""

from __future__ import annotations

import json
import math
from bisect import bisect_left
from collections.abc import Callable
from itertools import accumulate, pairwise
from typing import Any, Literal, overload

import pyarrow as pa
import pyarrow.compute as pc

from ..charts import MAX_GROUPS, _check, _numeric, _plain, chart_props
from ..dataset import ALL, Dataset, Selection
from ..dataset.expressions import gte, lt, lte
from ..errors import PalierError
from ..hashing import hash_source
from ..reactive import Derived, Signal, State
from ..tables import to_arrow
from ..validation import _numeric_scalar
from . import plot_plans as plans
from .data import Chart, NumberSignal, TextSignal, _chart_style, _target
from .screen import Props, current
from .selection import Domain, linked
from .warehouse import Warehouse


def _mount(
    data: Any, build: Callable[[Any], Domain], *, title: str | TextSignal | None,
    select: str | tuple[str, str] | None, key: str | None, span: int | None,
    bind: State[Selection[Any]] | None, prepared: plans.Relation | None, interval: bool = False,
    y_ref: float | NumberSignal | None = None, label: str | None = None,
) -> Chart | None:
    dataset = isinstance(data, (Dataset, Warehouse))
    # Read the reduced view, but always link back to the original relation.
    source = prepared.frame if prepared is not None else data
    filters = data.filter_inputs if dataset else frozenset()
    screen = current()
    if label is not None and y_ref is None:
        raise ValueError("A reference label needs y_ref.")

    def prepare(rows: Any, caption: str | None, threshold: float | None) -> Domain:
        result = build(rows)
        result.props["title"] = caption
        _target(result.props, threshold, label)
        return result

    if select is None:
        if bind is not None:
            raise ValueError("Set select= to bind a chart selection.")
        screen.element(
            "chart", {"data": source, "title": title, "y_ref": y_ref}, key=key, span=span, filter_inputs=filters,
            render=lambda f: prepare(f["data"], f["title"], f["y_ref"]).props,
        )
        return None
    if not dataset:
        raise ValueError("Use p.data(...) for linked charts.")

    def domain() -> Domain:
        result = prepare(source(), title() if isinstance(title, Signal) else title,
                         y_ref() if isinstance(y_ref, Signal) else y_ref)
        result.props["data_version"] = hash_source(json.dumps(result.keys, default=str)).hex()
        return result

    ident, selection = linked("chart", domain, key=key, bind=bind, span=span, filter_inputs=filters)

    def filtered() -> Dataset | Warehouse:
        if isinstance(select, tuple):
            col, row = select
            view = data.where(**{
                col: Derived(lambda: selection().keys[0][0] if selection() else ALL),
                row: Derived(lambda: selection().keys[0][1] if selection() else ALL),
            })
        elif interval:
            def upper() -> Any:
                if not selection():
                    return ALL
                _, end, closed = selection().keys[0]
                return lte(end) if closed else lt(end)

            lower = Derived(lambda: gte(selection().keys[0][0]) if selection() else ALL)
            view = data.where(**{select: lower}).where(**{select: Derived(upper)})
        else:
            return data.where(**{select: selection})
        # The two derived predicates together belong to one visible filter.
        view.filter_inputs = view.filter_inputs.union({selection.id})
        return view

    return Chart(selection, source, screen, ident, None, filtered)


@overload
def scatter(
    data: Dataset | Warehouse, *, x: str, y: str, color: str | None = ..., size: str | float | None = ...,
    title: str | TextSignal | None = ..., height: int = ..., key: str | None = ...,
    zoom_group: str | None = ..., span: int | None = ...,
    format: str | None = ..., unit: str | None = ...,
    y_ref: float | NumberSignal | None = ..., label: str | None = ...,
    select: str, bind: State[Selection[Any]] | None = ...,
) -> Chart: ...


@overload
def scatter(
    data: Any, *, x: str, y: str, color: str | None = ..., size: str | float | None = ...,
    title: str | TextSignal | None = ..., height: int = ..., key: str | None = ...,
    zoom_group: str | None = ..., span: int | None = ...,
    format: str | None = ..., unit: str | None = ...,
    y_ref: float | NumberSignal | None = ..., label: str | None = ...,
    select: None = ..., bind: None = ...,
) -> None: ...


def scatter(
    data: Any, *, x: str, y: str, color: str | None = None, size: str | float | None = None,
    title: str | TextSignal | None = None, height: int = 300, key: str | None = None,
    zoom_group: str | None = None, span: int | None = None,
    format: str | None = None, unit: str | None = None,
    y_ref: float | NumberSignal | None = None, label: str | None = None,
    select: str | None = None, bind: State[Selection[Any]] | None = None,
) -> Chart | None:
    """One point per observation; select names a unique identifier, not the x coordinate."""
    style = _chart_style(format, unit)
    prepared = plans.relation(data)
    if prepared is not None:
        prepared, names = plans.observations(prepared, x, y, color, size, select)

    def build(rows: Any) -> Domain:
        keys: list[Any] = []
        population = 0
        if prepared is not None:
            table = to_arrow(rows)
            if table.num_rows:
                population = table["_population"][0].as_py()
                if select is not None and table["_unique"][0].as_py() != population:
                    raise PalierError("scatter select= needs unique, non-null point keys.")
                if "_groups" in table.column_names and table["_groups"][0].as_py() > MAX_GROUPS:
                    raise PalierError("Too many color groups. Group or filter explicitly.")
            width = table.column_names.index("_population")
            rows = table.select(range(width)).rename_columns(names[:width])
        props = chart_props("scatter", rows, x, y, color, "", "", height, size=size,
                            selection_keys=keys, point_key=select)
        if len(keys) < population:
            props.update(population=population, notice=f"Sampled: {len(keys)} of {population} positions.")
        props.update(style, zoom_group=zoom_group)
        return Domain(props, keys)

    return _mount(data, build, prepared=prepared, title=title, select=select, bind=bind, key=key, span=span,
                  y_ref=y_ref, label=label)


def _column(table: pa.Table, name: str) -> pa.ChunkedArray:
    _check(table, [name])
    if table[name].null_count == table.num_rows:
        return pa.chunked_array([pa.nulls(table.num_rows, type=pa.float64())])
    if not _numeric(table, name):
        raise ValueError(f'Expected a numeric column for "{name}".')
    values = table[name]
    return pc.if_else(pc.is_finite(values), values, None) if pa.types.is_floating(values.type) else values


def _values(table: pa.Table, name: str) -> list[Any]:
    return [_plain(v) for v in _column(table, name).to_pylist()]


def _categories(table: Any, x: str, select: str | None, *, original: str | None = None) -> list[Any]:
    _check(table, [x])
    keys = table[x].to_pylist()
    if select is not None and (select != (original or x) or len(set(keys)) != len(keys)):
        raise ValueError("select must name a unique x column.")
    return keys


def _base(mark: str, x: str, y: str, height: int, style: Props, keys: list[Any], values: list[Any]) -> Props:
    return dict(mark=mark, x_label=x, y_label=y, x_kind="category", height=_numeric_scalar(height),
                x=[_plain(k) for k in keys], series=[{"name": y, "values": values}], **style)


@overload
def waterfall(
    data: Dataset | Warehouse, *, x: str, y: str, start: float = ..., start_label: str | None = ...,
    end_label: str | None = ..., format: str | None = ..., unit: str | None = ...,
    title: str | TextSignal | None = ..., height: int = ..., key: str | None = ..., span: int | None = ...,
    select: str, bind: State[Selection[Any]] | None = ...,
) -> Chart: ...


@overload
def waterfall(
    data: Any, *, x: str, y: str, start: float = ..., start_label: str | None = ...,
    end_label: str | None = ..., format: str | None = ..., unit: str | None = ...,
    title: str | TextSignal | None = ..., height: int = ..., key: str | None = ..., span: int | None = ...,
    select: None = ..., bind: None = ...,
) -> None: ...


def waterfall(
    data: Any, *, x: str, y: str, start: float = 0, start_label: str | None = None, end_label: str | None = None,
    format: str | None = None, unit: str | None = None, title: str | TextSignal | None = None,
    height: int = 300, key: str | None = None, span: int | None = None,
    select: str | None = None, bind: State[Selection[Any]] | None = None,
) -> Chart | None:
    """Signed movements in source order. Opening and closing balances are not movements."""
    style = _chart_style(format, unit)
    start = _numeric_scalar(start)
    if type(start) not in (int, float) or not math.isfinite(start):
        raise ValueError("start must be finite.")
    fr = current().french
    source = plans.relation(data)
    prepared = plans.bridge(source, x, y, start) if source is not None else None

    def build(rows: Any) -> Domain:
        table = to_arrow(rows)
        keys = _categories(table, "_x" if prepared is not None else x, select, original=x)
        values = _values(table, "_v" if prepared is not None else y)
        if None in values:
            raise ValueError("A waterfall needs a finite amount for every movement.")
        if prepared is not None:
            running = _values(table, "_total")
        else:
            running = list(accumulate(values, initial=start))[1:]
        total = running[-1] if running else start
        props = _base("waterfall", x, y, height, style, keys, values)
        props.update(start=start, end=total, start_label=start_label or ("Départ" if fr else "Start"),
                     end_label=end_label or ("Solde" if fr else "End"))
        props["series"].append({"name": "Cumul" if fr else "Balance", "values": running})
        return Domain(props, keys)

    return _mount(data, build, prepared=prepared, title=title, select=select, bind=bind, key=key, span=span)


@overload
def bullet(
    data: Dataset | Warehouse, *, x: str, y: str, target: str | float, format: str | None = ...,
    unit: str | None = ..., title: str | TextSignal | None = ..., height: int = ...,
    key: str | None = ..., span: int | None = ...,
    select: str, bind: State[Selection[Any]] | None = ...,
) -> Chart: ...


@overload
def bullet(
    data: Any, *, x: str, y: str, target: str | float, format: str | None = ...,
    unit: str | None = ..., title: str | TextSignal | None = ..., height: int = ...,
    key: str | None = ..., span: int | None = ...,
    select: None = ..., bind: None = ...,
) -> None: ...


def bullet(
    data: Any, *, x: str, y: str, target: str | float, format: str | None = None, unit: str | None = None,
    title: str | TextSignal | None = None, height: int = 260, key: str | None = None, span: int | None = None,
    select: str | None = None, bind: State[Selection[Any]] | None = None,
) -> Chart | None:
    """Compare actual amounts to a target column or a fixed target on a common scale."""
    style = _chart_style(format, unit)
    target = _numeric_scalar(target)
    if not isinstance(target, str) and (type(target) not in (int, float) or not math.isfinite(target)):
        raise ValueError("target must be finite or a numeric column name.")
    name = target if isinstance(target, str) else ("Objectif" if current().french else "Target")
    source = plans.relation(data)
    fields = dict.fromkeys(k for k in (x, y, target) if isinstance(k, str))
    prepared = source.select(*fields) if source is not None else None

    def build(rows: Any) -> Domain:
        table = to_arrow(rows)
        keys = _categories(table, x, select)
        props = _base("bullet", x, y, height, style, keys, _values(table, y))
        targets = _values(table, target) if isinstance(target, str) else [target] * len(keys)
        props["series"].append({"name": name, "values": targets})
        return Domain(props, keys)

    return _mount(data, build, prepared=prepared, title=title, select=select, bind=bind, key=key, span=span)


@overload
def heatmap(
    data: Dataset | Warehouse, *, x: str, y: str, value: str, agg: Literal["sum", "mean"] = ...,
    format: str | None = ..., unit: str | None = ..., title: str | TextSignal | None = ...,
    height: int = ..., key: str | None = ..., span: int | None = ...,
    select: tuple[str, str], bind: State[Selection[Any]] | None = ...,
) -> Chart: ...


@overload
def heatmap(
    data: Any, *, x: str, y: str, value: str, agg: Literal["sum", "mean"] = ...,
    format: str | None = ..., unit: str | None = ..., title: str | TextSignal | None = ...,
    height: int = ..., key: str | None = ..., span: int | None = ...,
    select: None = ..., bind: None = ...,
) -> None: ...


def heatmap(
    data: Any, *, x: str, y: str, value: str, agg: Literal["sum", "mean"] = "sum",
    format: str | None = None, unit: str | None = None, title: str | TextSignal | None = None,
    height: int = 300, key: str | None = None, span: int | None = None,
    select: tuple[str, str] | None = None, bind: State[Selection[Any]] | None = None,
) -> Chart | None:
    """Aggregate observed pairs; missing cells are not zeroes."""
    if agg not in ("sum", "mean") or x == y or select not in (None, (x, y)):
        raise ValueError("Use distinct axes, agg='sum' or 'mean' and select=(x, y).")
    style = _chart_style(format, unit)
    source = plans.relation(data)
    prepared = plans.matrix(source, x, y, value, agg) if source is not None else None

    def build(rows: Any) -> Domain:
        table = to_arrow(rows)
        if prepared is None:
            _check(table, [x, y])
            raw = pa.table({"_x": table[x], "_y": table[y], "_v": _column(table, value)})
            table = raw.group_by(["_x", "_y"], use_threads=False).aggregate([("_v", agg)])
            table = table.rename_columns(["_x", "_y", "_value"])
        xs, ys = table["_x"].to_pylist(), table["_y"].to_pylist()
        cols, lines = list(dict.fromkeys(xs)), list(dict.fromkeys(ys))
        if len(cols) * len(lines) > plans.MAX_CELLS:
            raise ValueError("Heatmap exceeds 10,000 cells. Group the axes into fewer categories.")
        indices = {pair: i for i, pair in enumerate(zip(xs, ys, strict=True))}
        values = _values(table, "_value")
        labels = [f"{a if a is not None else '—'} · {b if b is not None else '—'}" for a, b in indices]
        props = _base("heatmap", f"{x} · {y}", value, height, style, labels, values)
        props.update(cols=[_plain(c) for c in cols], rows=[_plain(r) for r in lines],
                     cells=[[indices.get((a, b), -1) for a in cols] for b in lines])
        return Domain(props, tuple(indices))

    return _mount(data, build, prepared=prepared, title=title, select=select, bind=bind, key=key, span=span)


def _histogram_counts_arrow(clean: pa.ChunkedArray | pa.Array, edges: list[Any], n: int) -> list[int]:
    """Vectorize uniform bins, falling back to exact cuts on degenerate ranges."""
    if n == 1:
        return [len(clean)]
    lo_f, hi_f = float(edges[0]), float(edges[-1])
    exact_f64 = (
        pa.types.is_floating(clean.type)
        or (
            pa.types.is_integer(clean.type)
            and abs(edges[0]) <= 2**53
            and abs(edges[-1]) <= 2**53
        )
    )
    # A one-bin correction cannot jump over repeated floating-point edges.
    if not exact_f64 or any(a >= b for a, b in pairwise(edges)) or (hi_f - lo_f) / n == 0:
        ordered = pc.take(clean, pc.sort_indices(clean))
        cuts = [bisect_left(ordered, edge, key=lambda a: _plain(a.as_py())) for edge in edges[1:-1]]
        return [b - a for a, b in zip([0, *cuts], [*cuts, len(ordered)], strict=True)]
    vals = clean.cast(pa.float64()) if clean.type != pa.float64() else clean
    span_val = hi_f - lo_f
    if math.isfinite(span_val):
        inv_width = n / span_val
        if math.isfinite(inv_width):
            scaled = pc.multiply(pc.subtract(vals, lo_f), inv_width)
        else:
            # A rounded subnormal bin width can drift by several bins.
            # Normalize by the full span before scaling to the bin count.
            scaled = pc.multiply(pc.divide(pc.subtract(vals, lo_f), span_val), n)
    else:
        bin_step = (hi_f / n) - (lo_f / n)
        scaled = pc.subtract(pc.divide(vals, bin_step), lo_f / bin_step)
    idx = pc.cast(pc.floor(scaled), pa.int32())
    idx = pc.if_else(pc.less(idx, 0), 0, idx)
    idx = pc.if_else(pc.greater_equal(idx, n), n - 1, idx)
    # Vectorized boundary check guarantees bit-exact bin membership against `edges`.
    edges_f = pa.array([float(e) for e in edges], type=pa.float64())
    right_edge = pc.take(edges_f, pc.add(idx, 1))
    left_edge = pc.take(edges_f, idx)
    bump_up = pc.and_(pc.less(idx, n - 1), pc.greater_equal(vals, right_edge))
    bump_down = pc.and_(pc.greater(idx, 0), pc.less(vals, left_edge))
    idx = pc.if_else(bump_up, pc.add(idx, 1), pc.if_else(bump_down, pc.subtract(idx, 1), idx))
    counts = [0] * n
    for item in pc.value_counts(idx).to_pylist():
        counts[item["values"]] = item["counts"]
    return counts


@overload
def histogram(
    data: Dataset | Warehouse, *, x: str, bins: int = ..., format: str | None = ..., unit: str | None = ...,
    title: str | TextSignal | None = ..., height: int = ..., key: str | None = ..., span: int | None = ...,
    select: str, bind: State[Selection[Any]] | None = ...,
) -> Chart: ...


@overload
def histogram(
    data: Any, *, x: str, bins: int = ..., format: str | None = ..., unit: str | None = ...,
    title: str | TextSignal | None = ..., height: int = ..., key: str | None = ..., span: int | None = ...,
    select: None = ..., bind: None = ...,
) -> None: ...


def histogram(
    data: Any, *, x: str, bins: int = 12, format: str | None = None, unit: str | None = None,
    title: str | TextSignal | None = None, height: int = 300, key: str | None = None, span: int | None = None,
    select: str | None = None, bind: State[Selection[Any]] | None = None,
) -> Chart | None:
    """Equal-width bins [left, right), including the maximum in the last bin."""
    bins = _numeric_scalar(bins)
    if type(bins) is not int or not 1 <= bins <= 200 or select not in (None, x):
        raise ValueError("Use 1 to 200 bins and select=x.")
    style = _chart_style(format, unit)
    fr = current().french
    source = plans.relation(data)
    prepared = plans.distribution(source, x, bins) if source is not None else None

    def build(rows: Any) -> Domain:
        table = to_arrow(rows)
        clean: Any = None
        if prepared is not None:
            lo, hi = pc.min(table["_lo"]).as_py(), pc.max(table["_hi"]).as_py()
            excluded = pc.sum(table["_excluded"]).as_py() or 0
        else:
            # Already materialised Arrow inputs need no optional dependencies.
            raw = _column(table, x)
            excluded = raw.null_count
            clean = raw.drop_null()
            if len(clean):
                bounds = pc.min_max(clean).as_py()
                lo, hi = _plain(bounds["min"]), _plain(bounds["max"])
            else:
                lo, hi = None, None
        edges: list[float] = []
        counts: list[int] = []
        if lo is not None:
            n = bins if lo < hi else 1
            lo_f, hi_f = float(lo), float(hi)
            # Keep exact lo + (hi - lo) * i / n on finite ranges (avoids ULP drift on 0.7);
            # divide first only when hi - lo overflows to inf (e.g. [-1e308, 1e308]).
            span_val = hi_f - lo_f
            if math.isfinite(span_val * max(1, n - 1)):
                edges = [lo, *(lo_f + span_val * i / n for i in range(1, n)), hi]
            else:
                # Even a finite span can overflow before division by n.
                edges = [lo, *(lo_f * ((n - i) / n) + hi_f * (i / n) for i in range(1, n)), hi]
            if prepared is not None:
                counts = [0] * n
                for i, count in zip(table["_bin"], table["_count"], strict=True):
                    counts[int(i.as_py())] = count.as_py()
            else:
                counts = _histogram_counts_arrow(clean, edges, n)
        keys = [(edges[i], edges[i + 1], i == len(counts) - 1) for i in range(len(counts))]
        # Shorten display tails only when boundaries remain distinguishable.
        # The numeric edges and selection keys above stay exact.
        step = abs((float(edges[-1]) / len(counts)) - (float(edges[0]) / len(counts))) if counts else 0
        digits = max(2, min(10, 1 - math.floor(math.log10(step)))) if 0 < step < math.inf else 2
        names = [
            str(edge) if isinstance(edge, int) or 0 < abs(edge) < 10**-digits
            else f"{edge:.{digits}f}".rstrip("0").rstrip(".")
            for edge in edges
        ]
        if len(set(names)) != len(set(edges)):
            names = [str(edge) for edge in edges]
        labels = [f"[{names[i]} ; {names[i + 1]}{']' if last else '['}" for i, (_, _, last) in enumerate(keys)]
        props = _base("histogram", x, "Effectif" if fr else "Count", height, {}, labels, counts)
        props.update(edges=edges, bin_style=style, excluded=excluded)
        return Domain(props, keys)

    return _mount(data, build, prepared=prepared, title=title, select=select, bind=bind, key=key, span=span,
                  interval=True)
