"""Shape tabular data (and Altair / Plotly / PyDeck specs) into browser payloads."""

from __future__ import annotations

import datetime as dt
import math
import random
import re
from itertools import pairwise
from typing import Any

import pyarrow as pa
import pyarrow.compute as pc

from .errors import PalierError
from .tables import to_arrow
from .validation import _numeric_scalar

MAX_POINTS = 4000  # per series: beyond this a screen has no pixels left to show them
MAX_GROUPS = 256
MAX_GROUP_CELLS = 2_000_000

_HEX_COLOR_RE = re.compile(r"^#(?:[0-9a-fA-F]{3,4}|[0-9a-fA-F]{6}|[0-9a-fA-F]{8})$")
_NUM = r"(?:\d+(?:\.\d+)?|\.\d+)"
_FUNC_COLOR_RE = re.compile(
    rf"^(?:rgba?\(\s*{_NUM}%?\s*,\s*{_NUM}%?\s*,\s*{_NUM}%?(?:\s*,\s*{_NUM}%?)?\s*\)"
    rf"|hsla?\(\s*{_NUM}(?:deg|rad|turn)?\s*,\s*{_NUM}%\s*,\s*{_NUM}%(?:\s*,\s*{_NUM}%?)?\s*\))$",
    re.IGNORECASE,
)
_NAMED_CSS_COLORS = frozenset({
    "aliceblue", "aqua", "aquamarine", "azure", "beige", "black", "blue", "blueviolet",
    "brown", "cadetblue", "chartreuse", "chocolate", "coral", "cornflowerblue", "crimson",
    "cyan", "darkblue", "darkcyan", "darkgoldenrod", "darkgray", "darkgreen", "darkgrey",
    "darkkhaki", "darkmagenta", "darkolivegreen", "darkorange", "darkorchid", "darkred",
    "darksalmon", "darkseagreen", "darkslateblue", "darkslategray", "darkturquoise",
    "darkviolet", "deeppink", "deepskyblue", "dimgray", "dodgerblue", "firebrick",
    "forestgreen", "fuchsia", "gold", "goldenrod", "gray", "green", "greenyellow", "grey",
    "hotpink", "indianred", "indigo", "ivory", "khaki", "lavender", "lawngreen", "lightblue",
    "lightcoral", "lightcyan", "lightgray", "lightgreen", "lightgrey", "lightpink",
    "lightsalmon", "lightseagreen", "lightskyblue", "lightslategray", "lightsteelblue",
    "lime", "limegreen", "magenta", "maroon", "mediumaquamarine", "mediumblue",
    "mediumorchid", "mediumpurple", "mediumseagreen", "mediumslateblue", "mediumturquoise",
    "mediumvioletred", "midnightblue", "mintcream", "moccasin", "navy", "olive",
    "olivedrab", "orange", "orangered", "orchid", "palegreen", "paleturquoise",
    "palevioletred", "peachpuff", "peru", "pink", "plum", "powderblue", "purple",
    "rebeccapurple", "red", "rosybrown", "royalblue", "saddlebrown", "salmon",
    "sandybrown", "seagreen", "sienna", "silver", "skyblue", "slateblue", "slategray",
    "snow", "springgreen", "steelblue", "tan", "teal", "thistle", "tomato", "turquoise",
    "violet", "wheat", "white", "yellow", "yellowgreen",
})


def _normalize_css_color(value: Any) -> str | None:
    """Return a normalized CSS color string if `value` is a CSS color / RGB tuple, else None."""
    if isinstance(value, (list, tuple)):
        value = [_numeric_scalar(c) for c in value]
    if isinstance(value, str):
        s = value.strip()
        if _HEX_COLOR_RE.match(s) or _FUNC_COLOR_RE.match(s) or s.lower() in _NAMED_CSS_COLORS:
            return s
        return None
    if (
        isinstance(value, (list, tuple)) and len(value) in (3, 4)
        and all(isinstance(c, (int, float)) and not isinstance(c, bool) and math.isfinite(c) for c in value)
    ):
        rgb = value[:3]
        # Normalized floats in [0.0, 1.0] scale to [0, 255].
        is_unit_float = any(isinstance(c, float) for c in rgb) and all(0.0 <= c <= 1.0 for c in rgb)
        r, g, b = (
            max(0, min(255, int(c * 255) if is_unit_float else int(c)))
            for c in rgb
        )
        if len(value) == 4:
            a = value[3]
            alpha = a / 255.0 if a > 1 else max(0.0, min(1.0, float(a)))
            return f"rgba({r}, {g}, {b}, {alpha:.3g})"
        return f"rgb({r}, {g}, {b})"
    return None


def _resolve_color_arg(table: pa.Table, color: Any) -> tuple[str | None, list[str] | None]:
    """Disambiguate `color=` arg: DataFrame column name vs explicit CSS color(s)."""
    if color is None:
        return None, None
    if isinstance(color, str):
        if color in table.column_names:
            return color, None
        css = _normalize_css_color(color)
        if css is not None:
            return None, [css]
        return color, None
    single_rgb = _normalize_css_color(color)
    if single_rgb is not None:
        return None, [single_rgb]
    if isinstance(color, (list, tuple)) and color:
        parsed = [_normalize_css_color(c) for c in color]
        if all(p is not None for p in parsed):
            return None, [p for p in parsed if p is not None]
    return str(color), None


def _has_named_index(data: Any) -> bool:
    index = getattr(data, "index", None)
    return index is not None and type(index).__name__ != "RangeIndex" and not callable(index)


def _numeric(table: pa.Table, name: str) -> bool:
    kind = table.schema.field(name).type
    return pa.types.is_integer(kind) or pa.types.is_floating(kind) or pa.types.is_decimal(kind)


def _x_kind(values: list) -> str:
    known = [v for v in values if v is not None]
    if known and all(isinstance(v, (dt.date, dt.datetime)) for v in known):
        return "time"
    if known and all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in known):
        return "number"
    return "category"


def _plain(value: Any) -> Any:
    if isinstance(value, dt.datetime):
        return value.isoformat()
    if isinstance(value, dt.date):
        return value.isoformat()
    if value is None or isinstance(value, (int, float, str)):
        return None if isinstance(value, float) and not math.isfinite(value) else value
    return float(value) if hasattr(value, "as_tuple") else str(value)


def _check(table: pa.Table, names: list[str]) -> None:
    for name in names:
        if name not in table.column_names:
            raise PalierError(f'No column "{name}". Available: {", ".join(table.column_names)}.')


def _wide(table: pa.Table, x: str | None, y: list[str]) -> tuple[list, dict[str, list]]:
    xs = table[x].to_pylist() if x else list(range(table.num_rows))
    return xs, {name: table[name].to_pylist() for name in y}


def _check_groups(colors, size):
    groups = set(colors)
    if len(groups) > MAX_GROUPS or len(groups) * size > MAX_GROUP_CELLS:
        raise PalierError(f"Too many color groups ({len(groups)} × {size} positions). Group or filter explicitly.")
    if len(set(map(str, groups))) != len(groups):
        raise PalierError("Color groups have ambiguous labels. Rename them before plotting.")


def _scatter_groups(colors, ys, name):
    _check_groups(colors, len(ys))
    groups = {}
    for i, group in enumerate(colors):
        key = str(group)
        if key not in groups:
            groups[key] = [None] * len(ys)
        groups[key][i] = ys[i]
    return groups or {name: ys}


def _long(table: pa.Table, x: str, y: str, color: str, *, keep_all: bool = False) -> tuple[list, dict[str, list]]:
    x_col = table[x].to_pylist()
    y_col = table[y].to_pylist()
    c_col = table[color].to_pylist()
    if keep_all:
        return x_col, _scatter_groups(c_col, y_col, y)
    _check_groups(c_col, len(set(x_col)))
    rows = zip(x_col, y_col, c_col, strict=True)
    xs_map: dict[Any, int] = {}
    cells: dict[str, dict[int, Any]] = {}
    for x_value, y_value, group in rows:
        at = xs_map.setdefault(x_value, len(xs_map))
        series = cells.setdefault(str(group), {})
        if y_value is None:
            series.setdefault(at, None)
        else:
            prev = series.get(at)
            series[at] = y_value if prev is None else prev + y_value
    return list(xs_map), {g: [c.get(i) for i in range(len(xs_map))] for g, c in cells.items()}


def _sum_duplicates(xs: list, series: dict[str, list]) -> tuple[list, dict[str, list]]:
    at: dict[Any, int] = {}
    for value in xs:
        at.setdefault(value, len(at))
    if len(at) == len(xs):
        return xs, series
    merged: dict[str, list[Any]] = {name: [None] * len(at) for name in series}
    for name, values in series.items():
        for x_value, value in zip(xs, values, strict=True):
            if value is None:
                continue
            idx = at[x_value]
            prev = merged[name][idx]
            merged[name][idx] = value if prev is None else prev + value
    return list(at), merged


def _decimate(n: int, series: dict[str, list], breaks: set[int]) -> list[int]:
    """Reserve gap boundaries on the original axis, then spend the rest on extrema."""
    keep = {0, n - 1}
    for i in breaks:
        keep.update((i - 1, i))
    for values in series.values():
        # A null in one series must not cut another series at the same x.
        finite = (v is not None and math.isfinite(v) for v in values)
        for i, (left, right) in enumerate(pairwise(finite), 1):
            if left != right:
                keep.update((i - 1, i))
    buckets = (MAX_POINTS - len(keep)) // (2 * len(series))
    if buckets < 1:
        raise PalierError("Too many chart gaps to preserve all segments and extrema. Filter the series first.")
    size = math.ceil(n / buckets)
    for values in series.values():
        for start in range(0, n, size):
            part = [i for i in range(start, min(start + size, n))
                    if values[i] is not None and math.isfinite(values[i])]
            if part:
                keep |= {min(part, key=values.__getitem__), max(part, key=values.__getitem__)}
    return sorted(keep)


def _scatter_sample(table: pa.Table, fields: list[str]) -> pa.Table:
    """Uniform sample of observations, not the top and bottom of each slice.

    Draw ranks without replacement in a canonical order. Ties are identical
    on all visible fields (including size and the optional selection key).
    """
    columns = list(dict.fromkeys(fields))
    data = table.select(columns)
    for i, field in enumerate(data.schema):
        if pa.types.is_dictionary(field.type):
            data = data.set_column(i, field.name, data.column(i).cast(field.type.value_type))
    order = pc.sort_indices(data, sort_keys=[(name, "ascending") for name in columns])
    ranks = sorted(random.Random(0).sample(range(table.num_rows), MAX_POINTS))
    return data.take(pc.take(order, ranks))


def chart_props(
    mark: str, data: Any, x, y, color, x_label, y_label, height, *, sort: Any = True, size: Any = None,
    selection_keys: list[Any] | None = None, point_key: str | None = None, cadence: str | None = None,
) -> dict:
    table = to_arrow(data)
    height, size = _numeric_scalar(height), _numeric_scalar(size)
    if x is None and _has_named_index(data):
        x = table.column_names[0]
    color_col, series_colors = _resolve_color_arg(table, color)
    size_col: str | None = None
    point_size: float | None = None
    if mark == "scatter" and size is not None:
        if isinstance(size, (int, float)) and not isinstance(size, bool):
            if not math.isfinite(size) or size <= 0:
                raise PalierError("p.scatter() size must be a positive finite number or a numeric column name.")
            point_size = float(size)
        elif isinstance(size, str):
            size_col = size
        else:
            raise PalierError("p.scatter() size must be a positive finite number or a numeric column name.")
    if y is None:
        y = [n for n in table.column_names if n not in (x, color_col, size_col) and _numeric(table, n)]
    names = [y] if isinstance(y, str) else [str(n) for n in y]
    fields = [*names, *(name for name in (x, color_col, size_col, point_key) if name is not None)]
    _check(table, fields)
    if size_col is not None and not _numeric(table, size_col):
        raise PalierError(f'p.scatter() size column "{size_col}" must be numeric.')
    if table.num_rows == 0:
        empty_props: dict[str, Any] = {
            "mark": mark,
            "x_kind": "category",
            "x": [],
            "series": [{"name": n, "values": []} for n in names],
            "x_label": x_label or x or "",
            "y_label": y_label or (names[0] if len(names) == 1 else ""),
            "height": height if isinstance(height, int) else 300,
        }
        if size_col is not None:
            empty_props["sizes"] = []
            empty_props["size_label"] = size_col
        elif point_size is not None:
            empty_props["point_size"] = point_size
        return empty_props
    if not names:
        raise PalierError("This chart has no numeric column to draw.")
    original_rows = table.num_rows
    if mark == "scatter":
        if point_key is not None:
            keys = table[point_key].to_pylist()
            if any(_plain(k) is None for k in keys) or len(set(keys)) != len(keys):
                raise PalierError("scatter select= needs unique, non-null point keys.")
        if original_rows > MAX_POINTS:
            if color_col:
                _check_groups(table[color_col].to_pylist(), MAX_POINTS)
            table = _scatter_sample(table, fields)
    if color_col:
        if not x or len(names) != 1:
            raise PalierError("color= needs x= and exactly one y= column.")
        xs, series = _long(table, x, names[0], color_col, keep_all=(mark == "scatter"))
    else:
        xs, series = _wide(table, x, names)
    sizes: list[Any] | None = table[size_col].to_pylist() if size_col is not None else None
    original = original_rows if mark == "scatter" else len(xs)
    if mark == "bar":
        xs, series = _sum_duplicates(xs, series)
    if mark != "scatter" and sort and len(xs) > 1:
        should_sort = sort is True or (sort == "auto" and _x_kind(xs) in ("time", "number"))
        if should_sort:
            try:
                order = sorted(range(len(xs)), key=lambda i: (xs[i] is None, xs[i]))
            except TypeError:
                pass  # Incomparable categories retain their input order.
            else:
                xs = [xs[i] for i in order]
                series = {k: [vs[i] for i in order] for k, vs in series.items()}
    breaks: set[int] = set()
    if cadence:
        if _x_kind(xs) != "time":
            raise ValueError("cadence='day' needs a date or datetime x column.")
        days = (x.date() if isinstance(x, dt.datetime) else x for x in xs)
        breaks = {i for i, (a, b) in enumerate(pairwise(days), 1) if a and b and (b - a).days > 1}
    if mark not in ("bar", "scatter") and len(xs) > MAX_POINTS:
        order = _decimate(len(xs), series, breaks)
        breaks = {i for i, original_i in enumerate(order) if original_i in breaks}
        xs = [xs[i] for i in order]
        series = {k: [vs[i] for i in order] for k, vs in series.items()}
    identities = table[point_key].to_pylist() if point_key is not None else xs
    if selection_keys is not None:
        # The UI sends a visible position, not a row number in the unsampled source.
        # Keep the original typed keys (e.g. dates) out of the JSON payload.
        selection_keys.extend(identities)
    series_out = []
    for i, (n, vs) in enumerate(series.items()):
        item: dict[str, Any] = {"name": n, "values": [_plain(v) for v in vs]}
        if series_colors:
            item["color"] = series_colors[i % len(series_colors)]
        series_out.append(item)
    out: dict[str, Any] = {
        **({"notice": f"Sampled: {len(xs)} of {original} positions."} if mark != "bar" and len(xs) < original else {}),
        "mark": mark,
        "x_kind": _x_kind(xs),
        "x": [_plain(v) for v in xs],
        "series": series_out,
        "x_label": x_label or x or "",
        "y_label": y_label or (names[0] if len(names) == 1 else ""),
        "height": height if isinstance(height, int) else 300,
    }
    if sizes is not None:
        out["sizes"] = [_plain(v) for v in sizes]
        out["size_label"] = size_col
    elif point_size is not None:
        out["point_size"] = point_size
    if point_key is not None:
        out["point_label"] = point_key
        out["point_keys"] = [str(k) for k in identities]
    if "notice" in out:
        out["population"] = original
    if cadence:
        out["breaks"] = sorted(breaks)
    return out
