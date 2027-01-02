"""Local datasets, linked views, and live exports via the Rust table endpoint."""

from __future__ import annotations

import json
import math
import re
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Literal, Unpack, overload

from ..charts import chart_props
from ..dataset import Dataset, Selection, local
from ..dataset.measures import Measure, Operation
from ..dataset.sql import CacheOptions, Source
from ..hashing import Hasher, hash_source
from ..knobs import env_bool
from ..reactive import Derived, Signal, State
from ..reactive.owner import Owner, current_owner
from ..row_ids import RowIds
from ..tables import DEFER_IPC_BYTES, fast_table_ref, ipc_buffer, ipc_bytes, ipc_credit, table_view
from ..validation import _numeric_scalar
from .screen import Props, Screen, TableRoot, current
from .selection import Domain, linked
from .warehouse import Warehouse, configured

TextSignal = Signal[str] | Signal[str | None]
NumberSignal = (
    Signal[float]
    | Signal[int]
    | Signal[int | float]
    | Signal[float | None]
    | Signal[int | None]
    | Signal[int | float | None]
)


@overload
def data(source: Source, **cache: Unpack[CacheOptions]) -> Warehouse: ...


@overload
def data(source: Warehouse) -> Warehouse: ...


@overload
def data(source: str | Path, **cache: Unpack[CacheOptions]) -> Dataset | Warehouse: ...


@overload
def data(source: object) -> Dataset | Warehouse: ...


def data(source: Any, **cache: Unpack[CacheOptions]) -> Dataset | Warehouse:
    """Declare a local table or a remote, SQL-backed source.

    source is a file path relative to the app folder, a [sources] or [warehouses.name] name
    from palier.toml, a Polars, pandas or Arrow table, a signal returning one, or a p.sql
    source.
    """
    if island := current_owner().island:
        from ._chat_run import ChatSnapshot
        if not isinstance(source, ChatSnapshot) or cache:
            raise ValueError("A chat block requires turn.snapshot(table), not a live source.")
        return local(source._table(island))
    if isinstance(source, Warehouse) and not cache:
        return source
    parquet = version = None
    if isinstance(source, Source):
        return Warehouse(replace(source, **cache) if cache else source)
    if isinstance(source, (str, Path)):
        screen = current()
        remote = dict(screen.project.warehouses).get(str(source))
        if remote is not None:
            return Warehouse(configured({**dict(remote), **cache}, Path(screen.project.root)))
        names = dict(screen.project.sources)
        path = Path(screen.project.root) / names.get(str(source), source)
        if str(source) not in names:
            screen.watch_file(path)
        source = path
        parquet = screen.jobs.broker.parquet
        version = screen.file_version(path)
    if cache:
        raise ValueError("Cache options on p.data apply to SQL sources only.")
    return local(source, parquet=parquet, version=version)


@dataclass(frozen=True)
class Filtered:
    """A browser-side table cursor, not a second Python copy of a search result."""

    screen: Screen
    ident: str
    owner: Owner = field(default_factory=current_owner, init=False)


@dataclass(frozen=True)
class Table:
    filtered: Filtered
    _selection: Derived[Selection[Any]] | None

    @property
    def selection(self) -> Derived[Selection[Any]]:
        if self._selection is None:
            raise ValueError("Set row_key= on a selectable table.")
        return self._selection


@dataclass(frozen=True)
class Chart:
    selection: Derived[Selection[Any]]
    data: Derived[Any]
    _screen: Screen
    _ident: str
    _category: str | None
    _filter: Callable[[], Dataset | Warehouse]

    @property
    def filtered(self) -> Dataset | Warehouse:
        """The source rows corresponding to the chosen key, matrix cell or interval."""
        return self._filter()


def _slice(base: str, indices: Any) -> tuple[str, memoryview]:
    # Arrow buffers include a possible offset and unused tail. Send just the
    # LE u32 positions, and distinguish an empty projection from its parent.
    positions = indices.to_arrow()
    if positions.type.bit_width != 32:
        positions = positions.cast("uint32")
    start = positions.offset * 4
    blob = memoryview(b"")
    if len(positions):
        blob = memoryview(positions.buffers()[1])[start : start + len(positions) * 4]
    digest = Hasher("palier.table_slice.v1").str_field(base)
    return digest.bytes_field(b"rows", blob).hexdigest(), blob


def _check_block_data(source: Any) -> None:
    """Check before a table or plot can implicitly collect a raw lazy source."""
    owner = current_owner()
    if owner.island:
        if not isinstance(source, Dataset):
            raise ValueError("Use p.data(snapshot) inside a chat block.")
        owner._check_source(source.frame.owner)


_TABLE_COLUMN_OPTIONS = frozenset(
    {"label", "format", "type", "help", "display_text", "min", "max", "y_min", "y_max"}
)
_TABLE_COLUMN_TYPES = frozenset(
    {
        "text",
        "number",
        "date",
        "datetime",
        "checkbox",
        "progress",
        "link",
        "image",
        "line_chart",
        "area_chart",
        "bar_chart",
    }
)


def _normalize_table_columns(
    columns: Mapping[str, Mapping[str, Any]] | None,
) -> dict[str, dict[str, Any]] | None:
    if columns is None:
        return None
    if not isinstance(columns, Mapping):
        raise TypeError("columns must be a mapping of column name to option dicts.")
    normalized: dict[str, dict[str, Any]] = {}
    for col_name, spec in columns.items():
        if not isinstance(col_name, str) or not col_name:
            raise ValueError("Each key in columns must be a non-empty column name.")
        if not isinstance(spec, Mapping):
            raise TypeError(f"Column config for {col_name!r} must be a mapping.")
        unknown = sorted(k for k in spec if not isinstance(k, str) or k not in _TABLE_COLUMN_OPTIONS)
        if unknown:
            raise ValueError(f"Unknown table column option(s) for {col_name!r}: {', '.join(map(repr, unknown))}.")
        entry: dict[str, Any] = {}
        for opt in ("label", "format", "help", "display_text"):
            val = spec.get(opt)
            if val is None:
                continue
            if not isinstance(val, str):
                raise TypeError(f"Column option {opt!r} for {col_name!r} must be a string.")
            if opt == "label" and not val.strip():
                raise ValueError(f"Column option 'label' for {col_name!r} must be non-empty.")
            entry[opt] = val
        col_type = spec.get("type")
        if col_type is not None:
            if not isinstance(col_type, str) or col_type not in _TABLE_COLUMN_TYPES:
                allowed = ", ".join(sorted(_TABLE_COLUMN_TYPES))
                raise ValueError(f"Invalid column type {col_type!r} for {col_name!r}. Expected one of: {allowed}.")
            entry["col_type"] = col_type
        bounds: dict[str, float] = {}
        for opt, wire in (("min", "min_value"), ("max", "max_value"), ("y_min", "y_min"), ("y_max", "y_max")):
            val = spec.get(opt)
            if val is None:
                continue
            if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(val):
                raise ValueError(f"Column option {opt!r} for {col_name!r} must be a finite number.")
            bounds[opt] = float(val)
            entry[wire] = float(val)
        if "min" in bounds and "max" in bounds and bounds["min"] >= bounds["max"]:
            raise ValueError(f"Column option 'min' must be less than 'max' for {col_name!r}.")
        if "y_min" in bounds and "y_max" in bounds and bounds["y_min"] >= bounds["y_max"]:
            raise ValueError(f"Column option 'y_min' must be less than 'y_max' for {col_name!r}.")
        if entry:
            normalized[col_name] = entry
    return normalized or None


def _apply_column_config(
    schema_cols: list[dict[str, Any]],
    config: dict[str, dict[str, Any]] | None,
) -> list[dict[str, Any]]:
    if not config:
        return schema_cols
    return [{**col, **config[col["name"]]} if col["name"] in config else col for col in schema_cols]


def table(
    data: Any,
    *,
    row_key: str | None = None,
    key: str | None = None,
    height: int = 360,
    border: bool = True,
    span: int | None = None,
    searchable: bool = True,
    remote: bool | Literal["auto"] = False,
    max_local_bytes: int | None = None,
    target_batch_bytes: int | None = None,
    highlight: Chart | None = None,
    remember_columns: str | None = None,
    columns: Mapping[str, Mapping[str, Any]] | None = None,
) -> Table:
    """Scrollable table with search and sorting. Returns a Table: give .filtered to p.download.

    With row_key= (unique integers or strings, no null) rows can be checked and .selection
    holds their keys; without it, reading .selection raises. highlight= links previews to a
    horizontal bar, remember_columns= keeps the visible columns in this browser,
    columns= configures per-column labels, formats, help text and cell types (provisional),
    and remote=True pages a SQL dataset.

    Example:

        orders = p.table({"id": [1, 2], "city": ["Lyon", "Paris"]}, row_key="id")
        p.text(p.derived(lambda: f"{len(orders.selection())} checked"))
    """
    screen = current()
    column_config = _normalize_table_columns(columns)
    display: Props = {"border": border, "height": _numeric_scalar(height), "searchable": searchable}
    filters = data.filter_inputs if isinstance(data, (Dataset, Warehouse)) else frozenset()
    if remote not in (False, True, "auto"):
        raise ValueError("Expected remote=True, False or 'auto'.")
    if isinstance(data, Warehouse) and max_local_bytes is None:
        max_local_bytes = data.source.max_local_bytes
    if not remote and (max_local_bytes is not None or target_batch_bytes is not None):
        remote = "auto"
    if remember_columns is not None:
        if not isinstance(remember_columns, str) or not remember_columns.strip():
            raise ValueError("remember_columns needs a non-empty preference name.")
        # A transient block must neither import a dashboard preference nor
        # leave one localStorage entry behind for every expired answer.
        if not current_owner().island:
            display["remember_columns"] = remember_columns
    if highlight is not None:
        if not isinstance(highlight, Chart) or highlight._screen is not screen or not highlight._category:
            raise ValueError("highlight needs a selectable horizontal bar on this screen.")
        current_owner()._check_source(highlight.selection.owner)
        if remote:
            raise ValueError("highlight needs a local table.")
        display["highlight"] = {"chart": highlight._ident, "column": highlight._category}
    _check_block_data(data)
    if remote:
        from .remote import remote_table
        if not isinstance(data, Warehouse):
            raise TypeError("remote=True requires a SQL dataset.")
        budget = 0 if remote is True else (16 << 20 if max_local_bytes is None else max_local_bytes)
        target = data.source.target_batch_bytes if target_batch_bytes is None else target_batch_bytes
        budget, target = _numeric_scalar(budget), _numeric_scalar(target)
        if type(budget) is not int or budget < 0 or type(target) is not int or not 1 <= target <= 2 << 20:
            raise ValueError("Invalid max_local_bytes or target_batch_bytes.")
        if column_config:
            display["_column_config"] = column_config
        ident, selected = remote_table(data, row_key, key, span, display, budget, target)
        return Table(Filtered(screen, ident), selected)
    # Slices reference a server-side table. An offline snapshot needs its own IPC.
    indexed = not screen.exporting and sys.byteorder == "little" and env_bool("PALIER_TABLE_SLICES")
    source = data.share_rows(indexed=indexed) if isinstance(data, Dataset) else data
    if isinstance(data, Warehouse):
        source = data.frame

    def prepare(rows: Any) -> Domain:
        view = table_view(rows)
        if isinstance(data, (Dataset, Warehouse)):
            view = data._restore_schema(view)
        if row_key is not None and row_key not in view.column_names:
            raise ValueError(f"Unknown row_key {row_key!r}.")
        if highlight is not None and highlight._category not in view.column_names:
            raise ValueError(f"Missing highlight column {highlight._category!r}.")
        mapping = data.row_map if isinstance(data, Dataset) else None
        root = screen.table_roots.get(ident)
        # Do not publish a wider source as a side effect of filtering. Only
        # reuse a base that was the full visible table on this very element.
        reuse = mapping is not None and root is not None and mapping.version == root.version
        complete = mapping is not None and mapping.size == view.num_rows
        blob: Any
        if reuse and root is not None and mapping is not None:
            ref, blob = root.ref, memoryview(b"")
            if not complete:
                ref, blob = _slice(root.ref, mapping.indices)
        else:
            # Small tables serialize in <1 ms and keep canonical IPC refs across
            # sliced/sorted views; large tables (>=4 MiB) skip repeated IPC within one screen.
            fast_ref = (
                fast_table_ref(view)
                if not screen.exporting and env_bool("PALIER_TABLE_SLICES") and view.nbytes >= DEFER_IPC_BYTES
                else None
            )
            if fast_ref is not None:
                ref = fast_ref
                blob = lambda v=view: ipc_bytes(v)
            else:
                with ipc_credit(view.nbytes):
                    ref, blob = ipc_buffer(view)
        if reuse and root is not None and complete:
            ids = root.keys
        elif row_key is None:
            ids = ()
        elif isinstance(data, Dataset) and data._parquet_backed:
            ids = screen.jobs.broker.parquet.row_ids(ref, row_key, view[row_key])
        else:
            ids = RowIds(view[row_key], row_key)
        if not reuse:
            root = TableRoot(mapping.version, ref, ids) if mapping is not None and complete else None
        props = {
            "rows": view.num_rows,
            "columns": _apply_column_config(
                [{"name": field.name, "type": str(field.type)} for field in view.schema],
                column_config,
            ),
            "ref": ref,
            "blob": blob,
            **display,
            "_root": root,
            "_projected": reuse,
            "_ipc_size": view.nbytes if callable(blob) else 0,
        }
        if row_key is not None:
            props["data_version"] = ref
            props["row_key"] = row_key
        return Domain(props, ids)

    if row_key is None:
        ident = screen.element(
            "dataframe",
            {"data": source},
            key=key,
            span=span,
            render=lambda fields: prepare(fields["data"]).props,
            filter_inputs=filters,
        )
        return Table(Filtered(screen, ident), None)

    ident, selection = linked(
        "dataframe", lambda: prepare(source() if isinstance(source, Signal) else source), key=key, span=span,
        filter_inputs=filters,
    )
    return Table(Filtered(screen, ident), selection)


def download(
    label: str,
    *,
    data: Filtered | bytes | str | Callable[[], bytes | str] | Signal[bytes] | Signal[str],
    format: str = "xlsx",
    filename: str | None = None,
    mime: str | None = None,
    safe_formulas: bool = False,
    excel_types: Literal["text", "native"] = "text",
    span: int | None = None,
) -> None:
    """Button that downloads a table's rows (CSV/XLSX) or arbitrary bytes/text.

    For a table, pass its .filtered cursor (follows search and sort, not checked rows).
    Set safe_formulas=True to neutralize leading spreadsheet formula characters in CSV,
    or excel_types="native" to emit native Excel date/numeric cells in XLSX.
    For raw bytes, text, or a signal/callable returning them, also pass filename=.

    Example:

        table = p.table({"city": ["Lyon", "Paris"]})
        p.download("Export", data=table.filtered, format="csv")
    """
    screen = current()
    if isinstance(data, Filtered):
        if format not in ("csv", "xlsx"):
            raise ValueError("Expected format='csv' or 'xlsx'.")
        if excel_types not in ("text", "native"):
            raise ValueError("Expected excel_types='text' or 'native'.")
        if type(safe_formulas) is not bool:
            raise TypeError("Expected safe_formulas=True or False.")
        if data.screen is not screen:
            raise ValueError("data must be the .filtered cursor of a table on this screen.")
        current_owner()._check_source(data.owner)
        props: Props = {"label": label, "table_id": data.ident, "format": format}
        if filename is not None:
            if not isinstance(filename, str) or not filename.strip():
                raise ValueError("filename must be a non-empty string.")
            props["filename"] = filename.strip()
        if safe_formulas:
            props["safe_formulas"] = True
        if excel_types == "native":
            props["excel_types"] = "native"
        screen.element("table_download", props, span=span)
        return

    if not isinstance(filename, str) or not filename.strip():
        raise ValueError("Raw downloads require a non-empty filename= (or pass table.filtered).")
    clean_name = filename.strip()
    media = mime.strip() if isinstance(mime, str) and mime.strip() else (
        "text/plain; charset=utf-8" if isinstance(data, str) else "application/octet-stream"
    )

    def _to_bytes(raw: Any) -> bytes:
        val = raw() if callable(raw) and not isinstance(raw, Signal) else raw
        if isinstance(val, str):
            return val.encode("utf-8")
        if isinstance(val, (bytes, bytearray, memoryview)):
            return bytes(val)
        raise TypeError("Raw download data must be bytes, str, a signal, or a callable returning them.")

    if isinstance(data, Signal):
        def render_raw(fields: Props) -> Props:
            blob = _to_bytes(fields.pop("raw"))
            ref = Hasher("palier.download.v1").str_field(clean_name).str_field(media).bytes_field(b"data", blob).hexdigest()
            screen.stage_asset(ref, blob, mime=media, filename=clean_name)
            fields["ref"] = ref
            return fields

        screen.element(
            "download_button",
            {"label": label, "filename": clean_name, "raw": data},
            render=render_raw,
            span=span,
        )
        return

    blob = _to_bytes(data)
    ref = Hasher("palier.download.v1").str_field(clean_name).str_field(media).bytes_field(b"data", blob).hexdigest()
    screen.stage_asset(ref, blob, mime=media, filename=clean_name)
    screen.element(
        "download_button",
        {"label": label, "filename": clean_name, "ref": ref},
        span=span,
        asset=ref,
    )


def _chart_style(fmt: str | None, unit: str | None) -> Props:
    if fmt is not None and not re.fullmatch(r"EUR|USD|GBP|percent|0?\.[0-9][%f]", fmt):
        raise ValueError('Use format="EUR", "USD", "GBP", "percent", ".2f" or "0.1%".')
    if unit is not None and not isinstance(unit, str):
        raise TypeError("unit must be a string.")
    return {**({"format": fmt} if fmt else {}), **({"unit": unit} if unit else {})}


def _target(out: Props, threshold: float | None, label: str | None) -> None:
    threshold = _numeric_scalar(threshold)
    if threshold is None:
        return
    if type(threshold) not in (int, float) or not math.isfinite(threshold):
        raise ValueError("y_ref must be finite.")
    if out.get("y_format") == "percent" and not 0 <= threshold <= 1:
        raise ValueError("A percentage target must be between 0 and 1.")
    out.update(y_ref=threshold, ref_label=label)


def _stack(out: Props, stacked: bool | str) -> None:
    if stacked is False:
        out["stacked"] = False
    if stacked != "percent":
        return
    series = out["series"]
    totals = [sum(v for v in group if v is not None) for group in zip(*(s["values"] for s in series), strict=True)]
    for s in series:
        if any(v is not None and v < 0 for v in s["values"]):
            raise ValueError('stacked="percent" needs non-negative values.')
        s["raw"] = s["values"]
        s["values"] = [v / t if t and v is not None else None for v, t in zip(s["raw"], totals, strict=True)]
    out["y_format"] = "percent"


def _order_totals(out: Props, keys: list[Any] | None) -> None:
    totals = [[v for v in group if v is not None] for group in zip(*(s["values"] for s in out["series"]), strict=True)]
    order = sorted(range(len(totals)), key=lambda i: (not totals[i], -sum(totals[i])))
    out["x"] = [out["x"][i] for i in order]
    for s in out["series"]:
        s["values"] = [s["values"][i] for i in order]
    if keys is not None:
        keys[:] = [keys[i] for i in order]


def _chart(
    mark: str,
    data: Any,
    *,
    x: str,
    y: str | None,
    color: str | None = None,
    agg: Operation,
    height: int,
    span: int | None,
    title: str | TextSignal | None,
    select: str | None,
    bind: State[Selection[Any]] | None = None,
    key: str | None,
    zoom_group: str | None,
    order: str,
    horizontal: bool = False,
    cadence: Literal["day"] | None = None,
    zero: bool | None = None,
    reference: str | TextSignal | None = None,
    format: str | None = None,
    unit: str | None = None,
    y_ref: float | NumberSignal | None = None,
    label: str | None = None,
    stacked: bool | Literal["percent"] = True,
    points: bool = False,
) -> Chart | None:
    style = _chart_style(format, unit)
    if type(stacked) is not bool and stacked != "percent":
        raise ValueError('stacked must be True, False or "percent".')
    if label is not None and y_ref is None:
        raise ValueError("A reference label needs y_ref.")
    if reference is not None and color is None:
        raise ValueError("Set color= to identify a reference series.")
    if zero is not None and type(zero) is not bool:
        raise ValueError("Expected zero=True, False or None.")
    if cadence not in (None, "day"):
        raise ValueError("Expected cadence='day' or None.")
    if select is not None and select != x:
        raise ValueError("select must name the chart's x column.")
    if bind is not None and select is None:
        raise ValueError("Set select=x to bind a chart selection.")
    if order not in ("x", "value", "data", "auto"):
        raise ValueError("Expected order='x', 'value', 'data' or 'auto'.")
    if order == "data" and isinstance(data, Warehouse):
        raise ValueError("order='data' requires local data; SQL tables have no intrinsic row order. Use order='x' or order='value'.")
    if y is None and agg != "count":
        raise ValueError("y is required unless agg='count'.")
    _check_block_data(data)
    if isinstance(data, (Dataset, Warehouse)):
        if select is not None and isinstance(data, Dataset):
            # Keep the parent rows available for downstream linked views. A
            # region click can now filter locally without rescanning Parquet.
            data.share_rows()
        # Counting categories includes the null category (count(*)). A
        # distinct y still counts non-null values in that column.
        column = None if agg == "count" and y == x else y
        if y is None or y == x:
            y = agg if agg != x else f"{agg}_value"
        groups = data.group_by(x, color) if color is not None else data.group_by(x)
        grouped = groups.summarize({y: Measure(agg, column, preserve_null=True)})
        if order == "value" and color is None:
            source = grouped.sort(y, descending=True).frame
        elif isinstance(data, Dataset) and order in ("data", "auto"):
            # Dataset.group_by() uses maintain_order=True, preserving first-seen input order.
            source = grouped.frame
        else:
            source = grouped.sort(x).frame
    else:
        if agg != "sum" or select is not None:
            raise ValueError("Use p.data(...) for grouping and linked categories.")
        source = data

    def props(rows: Any, caption: str | None, ref: str | None, threshold: float | None,
              selection_keys: list[Any] | None = None) -> Props:
        if order == "data":
            chart_sort: Any = False
        elif order == "auto":
            chart_sort = False if isinstance(data, Warehouse) else "auto"
        else:
            chart_sort = not isinstance(data, (Dataset, Warehouse))
        out: Props = chart_props(
            mark, rows, x, y, color, "", "", height, sort=chart_sort,
            selection_keys=selection_keys, cadence=cadence,
        )
        # Groups at the same x can arrive in any order. Keep the palette
        # deterministic across sessions and snapshots without sorting raw rows.
        if color is not None and isinstance(data, (Dataset, Warehouse)):
            out["series"].sort(key=lambda series: series["name"])
        if ref is not None:
            out["reference"] = ref
            out["series"].sort(key=lambda series: series["name"] == ref)
        if order == "value" and (color is not None or not isinstance(data, (Dataset, Warehouse))):
            _order_totals(out, selection_keys)
        _stack(out, stacked)
        out.update(style)
        if points:
            out["points"] = True
        _target(out, threshold, label)
        if caption:
            out["title"] = caption
        if zero is not None:
            out["y_zero"] = zero
        if horizontal:
            out["horizontal"] = True
        if zoom_group:
            out["zoom_group"] = zoom_group
        return out

    filters = data.filter_inputs if isinstance(data, (Dataset, Warehouse)) else frozenset()
    if select is None:
        current().element(
            "chart", {"data": source, "title": title, "reference": reference, "y_ref": y_ref},
            key=key, span=span,
            render=lambda fields: props(fields["data"], fields["title"], fields["reference"], fields["y_ref"]),
            filter_inputs=filters,
        )
        return None

    def domain() -> Domain:
        rows = source()
        values: list[Any] = []
        result = props(rows, title() if isinstance(title, Signal) else title,
                       reference() if isinstance(reference, Signal) else reference,
                       y_ref() if isinstance(y_ref, Signal) else y_ref, values)
        result["data_version"] = hash_source(json.dumps(result["x"], default=str)).hex()
        return Domain(result, tuple(values))

    ident, selection = linked("chart", domain, key=key, span=span, bind=bind, filter_inputs=filters)
    return Chart(selection, source, current(), ident, x if horizontal else None,
                 lambda: data.where(**{x: selection}))


@overload
def bar(
    data: Dataset | Warehouse,
    *,
    x: str,
    y: str | None = None,
    select: str,
    bind: State[Selection[Any]] | None = ...,
    color: str | None = None,
    agg: Operation = ...,
    height: int = ...,
    span: int | None = ...,
    title: str | TextSignal | None = ...,
    key: str | None = ...,
    order: str = ...,
    zoom_group: str | None = ...,
    horizontal: bool = ...,
    format: str | None = ...,
    unit: str | None = ...,
    y_ref: float | NumberSignal | None = ...,
    label: str | None = ...,
    stacked: bool | Literal["percent"] = ...,
) -> Chart: ...


@overload
def bar(
    data: Any,
    *,
    x: str,
    y: str | None = None,
    select: None = ...,
    bind: None = ...,
    color: str | None = None,
    agg: Operation = ...,
    height: int = ...,
    span: int | None = ...,
    title: str | TextSignal | None = ...,
    key: str | None = ...,
    order: str = ...,
    zoom_group: str | None = ...,
    horizontal: bool = ...,
    format: str | None = ...,
    unit: str | None = ...,
    y_ref: float | NumberSignal | None = ...,
    label: str | None = ...,
    stacked: bool | Literal["percent"] = ...,
) -> None: ...


def bar(
    data: Any,
    *,
    x: str,
    y: str | None = None,
    color: str | None = None,
    agg: Operation = "sum",
    height: int = 300,
    span: int | None = None,
    title: str | TextSignal | None = None,
    select: str | None = None,
    bind: State[Selection[Any]] | None = None,
    key: str | None = None,
    order: str = "x",
    zoom_group: str | None = None,
    horizontal: bool = False,
    format: str | None = None,
    unit: str | None = None,
    y_ref: float | NumberSignal | None = None,
    label: str | None = None,
    stacked: bool | Literal["percent"] = True,
) -> Chart | None:
    """Bar chart of y by x.

    On a p.data dataset, rows are grouped by x (and color) and y is combined with agg, a sum
    by default; agg="count" without y counts rows. order="value" puts the largest first. With
    select=x it returns a Chart: .selection holds at most one clicked x value and .filtered
    the matching source rows, or all of them while nothing is selected. Without select it
    returns None. agg= and select= need p.data.

    Example:

        sales = p.data({"region": ["North", "South"], "amount": [3, 4]})
        chart = p.bar(sales, x="region", y="amount", select="region")
        p.table(chart.filtered)
    """
    return _chart(
        "bar",
        data,
        x=x,
        y=y,
        color=color,
        agg=agg,
        height=height,
        span=span,
        title=title,
        select=select,
        bind=bind,
        key=key,
        zoom_group=zoom_group,
        order=order,
        horizontal=horizontal, stacked=stacked, format=format, unit=unit, y_ref=y_ref, label=label,
    )


@overload
def line(
    data: Dataset | Warehouse,
    *,
    x: str,
    y: str,
    color: str | None = None,
    agg: Operation = ...,
    height: int = ...,
    span: int | None = ...,
    title: str | TextSignal | None = ...,
    cadence: Literal["day"] | None = ...,
    zero: bool | None = ...,
    reference: str | TextSignal | None = ...,
    key: str | None = ...,
    order: str = ...,
    zoom_group: str | None = ...,
    select: str,
    bind: State[Selection[Any]] | None = ...,
    format: str | None = ...,
    unit: str | None = ...,
    y_ref: float | NumberSignal | None = ...,
    label: str | None = ...,
    points: bool = ...,
) -> Chart: ...


@overload
def line(
    data: Any,
    *,
    x: str,
    y: str,
    color: str | None = None,
    agg: Operation = ...,
    height: int = ...,
    span: int | None = ...,
    title: str | TextSignal | None = ...,
    cadence: Literal["day"] | None = ...,
    zero: bool | None = ...,
    reference: str | TextSignal | None = ...,
    key: str | None = ...,
    order: str = ...,
    zoom_group: str | None = ...,
    select: None = ...,
    bind: None = ...,
    format: str | None = ...,
    unit: str | None = ...,
    y_ref: float | NumberSignal | None = ...,
    label: str | None = ...,
    points: bool = ...,
) -> None: ...


def line(
    data: Any,
    *,
    x: str,
    y: str,
    color: str | None = None,
    agg: Operation = "sum",
    height: int = 300,
    span: int | None = None,
    title: str | TextSignal | None = None,
    cadence: Literal["day"] | None = None,
    zero: bool | None = None,
    reference: str | TextSignal | None = None,
    key: str | None = None,
    order: str = "auto",
    zoom_group: str | None = None,
    select: str | None = None,
    bind: State[Selection[Any]] | None = None,
    format: str | None = None,
    unit: str | None = None,
    y_ref: float | NumberSignal | None = None,
    label: str | None = None,
    points: bool = False,
) -> Chart | None:
    """Line chart of y by x.

    A p.data dataset is grouped by x, and select= works, as in p.bar. cadence="day" leaves a
    gap for each missing day. Use zero=True for a common origin, False for a tight axis, None
    for automatic limits. Numeric and temporal axes sort ascending by default; string
    categories keep input order unless order="x" is passed.
    """
    return _chart(
        "line",
        data,
        x=x,
        y=y,
        color=color,
        agg=agg,
        height=height,
        span=span,
        title=title,
        cadence=cadence,
        zero=zero,
        reference=reference, points=points, format=format, unit=unit, y_ref=y_ref, label=label,
        select=select,
        bind=bind,
        key=key,
        zoom_group=zoom_group,
        order=order,
    )


@overload
def area(
    data: Dataset | Warehouse, *, x: str, y: str, color: str | None = ..., agg: Operation = ...,
    title: str | TextSignal | None = ..., height: int = ..., key: str | None = ...,
    order: str = ...,
    zoom_group: str | None = ..., span: int | None = ..., select: str,
    bind: State[Selection[Any]] | None = ..., format: str | None = ..., unit: str | None = ...,
    y_ref: float | NumberSignal | None = ..., label: str | None = ...,
    stacked: bool | Literal["percent"] = ..., cadence: Literal["day"] | None = ...,
) -> Chart: ...


@overload
def area(
    data: Any, *, x: str, y: str, color: str | None = ..., agg: Operation = ...,
    title: str | TextSignal | None = ..., height: int = ..., key: str | None = ...,
    order: str = ...,
    zoom_group: str | None = ..., span: int | None = ..., select: None = ...,
    bind: None = ..., format: str | None = ..., unit: str | None = ...,
    y_ref: float | NumberSignal | None = ..., label: str | None = ...,
    stacked: bool | Literal["percent"] = ..., cadence: Literal["day"] | None = ...,
) -> None: ...


def area(
    data: Any, *, x: str, y: str, color: str | None = None, agg: Operation = "sum",
    title: str | TextSignal | None = None, height: int = 300, key: str | None = None,
    order: str = "auto",
    zoom_group: str | None = None, span: int | None = None, select: str | None = None,
    bind: State[Selection[Any]] | None = None,
    format: str | None = None,
    unit: str | None = None,
    y_ref: float | NumberSignal | None = None,
    label: str | None = None,
    stacked: bool | Literal["percent"] = True,
    cadence: Literal["day"] | None = None,
) -> Chart | None:
    """Like p.line with the surface filled from zero. Series are stacked unless stacked=False
    or "percent".
    """
    return _chart("area", data, x=x, y=y, color=color, agg=agg, title=title, height=height,
                  key=key, zoom_group=zoom_group, span=span, select=select, bind=bind, order=order,
                  stacked=stacked, format=format, unit=unit, y_ref=y_ref, label=label, cadence=cadence)
