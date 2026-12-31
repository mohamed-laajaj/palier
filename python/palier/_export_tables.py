"""Offline Arrow table, KPI metric, sparkline, and widget snapshot renderers."""

from __future__ import annotations

import datetime as dt
import json
import math
import re
from decimal import Decimal
from typing import Any

import pyarrow as pa

from ._export_assets import _escape, _safe_json_for_script
from .tables import is_duckdb_timestamp

_COMPACT_SIDEBAR_KINDS = frozenset(
    {
        "selectbox",
        "multiselect",
        "slider",
        "number_input",
        "text_input",
        "date_input",
        "time_input",
        "color_picker",
        "checkbox",
        "toggle",
    }
)
_QUIET_SIDEBAR_KINDS = frozenset({"title", "caption", "divider"})


def _cell_to_json(val: Any) -> Any:
    if isinstance(val, int) and abs(val) >= 2**53:
        return str(val)
    if val is None or isinstance(val, (bool, int, str)):
        return val
    if isinstance(val, float):
        if math.isnan(val):
            return None
        if math.isinf(val):
            return "inf" if val > 0 else "-inf"
        return val
    if isinstance(val, Decimal):
        if val.is_nan():
            return None
        if val.is_infinite():
            return "-inf" if val.is_signed() else "inf"
        return format(val, "f")
    if isinstance(val, (dt.datetime, dt.date, dt.time)):
        return val.isoformat()
    if isinstance(val, (bytes, bytearray)):
        return f"<{len(val)} bytes>"
    if isinstance(val, (list, tuple)):
        return [_cell_to_json(x) for x in val]
    if isinstance(val, dict):
        return {str(k): _cell_to_json(v) for k, v in val.items()}
    return str(val)


def _decode_arrow_table(
    blob: bytes | bytearray | memoryview | pa.Buffer,
    max_table_rows: int,
    declared_cols: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    with pa.ipc.open_stream(pa.py_buffer(blob)) as reader:
        table = reader.read_all()
    total_rows = int(table.num_rows)
    truncated = total_rows > max_table_rows
    sliced = table.slice(0, max_table_rows) if truncated else table

    label_by_idx: dict[int, str] = {}
    if isinstance(declared_cols, list):
        for i, col in enumerate(declared_cols):
            if isinstance(col, dict) and isinstance(col.get("name"), str):
                label_by_idx[i] = col["name"]

    columns: list[dict[str, Any]] = []
    col_lists: list[list[Any]] = []
    for idx, field in enumerate(sliced.schema):
        is_num = (
            pa.types.is_integer(field.type)
            or pa.types.is_floating(field.type)
            or pa.types.is_decimal(field.type)
        )
        columns.append(
            {
                "name": label_by_idx.get(idx, field.name),
                "type": str(field.type),
                "numeric": bool(is_num),
            }
        )
        column = sliced.column(idx)
        if is_duckdb_timestamp(field):
            sentinels = {2**63 - 1: "infinity", -(2**63 - 1): "-infinity"}
            col_lists.append([
                sentinels.get(cell.value) or _cell_to_json(cell.as_py()) if cell.is_valid else None
                for cell in column
            ])
        else:
            col_lists.append([_cell_to_json(v) for v in column.to_pylist()])

    num_out = sliced.num_rows
    rows = [[col_lists[c][r] for c in range(len(columns))] for r in range(num_out)]
    return {
        "columns": columns,
        "rows": rows,
        "total_rows": total_rows,
        "truncated": truncated,
    }



def _display_cell(value: Any, numeric: bool, french: bool, numbers: str = "") -> str:
    if value is None:
        return "—"
    text = str(value)
    if (numbers or french) and numeric and re.fullmatch(r"-?\d+(?:\.\d+)?", text):
        # Arrow integers and decimals may already be strings to protect precision.
        whole, _, fraction = text.partition(".")
        if numbers or len(whole.lstrip("-")) > 4:
            whole = re.sub(r"\B(?=(\d{3})+(?!\d))", "," if numbers == "en-US" else " ", whole)
        point = "." if numbers == "en-US" else ","
        return whole + (point + fraction if fraction else "")
    return text


def _metric_text(props: dict[str, Any], numbers: str) -> str:
    text = str(props.get("value", "—"))
    if not numbers or not props.get("number_kind"):
        return text
    if props["number_kind"] == "EUR" and text.endswith(" €"):
        raw = text[:-2].replace(" ", "").replace(",", ".")
        return _display_cell(raw, True, False, numbers) + "\u00a0€"
    return _display_cell(text, True, False, numbers)


def _render_table_html(
    table_id: str,
    table_data: dict[str, Any],
    height: int = 360,
    border: bool = True,
    *,
    french: bool = False,
    searchable: bool = True,
    numbers: str = "",
) -> str:
    cols = table_data["columns"]
    rows = table_data["rows"]
    total_rows = table_data["total_rows"]
    truncated = table_data["truncated"]

    def count(value: int) -> str:
        return _display_cell(value, True, french, numbers or ("fr-FR" if french else "en-US"))

    if french:
        noun = "lignes" if len(rows) > 1 else "ligne"
        count_text = f"{count(len(rows))} {noun}"
        if truncated:
            count_text += f" sur {count(total_rows)} · extrait"
    elif truncated:
        count_text = f"Showing {count(len(rows))} of {count(total_rows)} rows (truncated)"
    else:
        count_text = f"{count(total_rows)} {'row' if total_rows == 1 else 'rows'}"

    th_parts = []
    for idx, col in enumerate(cols):
        num_cls = ' class="number"' if col["numeric"] else ""
        th_parts.append(
            f'<th scope="col" aria-sort="none"{num_cls}><button type="button" data-col="{idx}">{_escape(col["name"])}</button></th>'
        )

    body_rows: list[str] = []
    if not rows:
        message = "Aucune ligne sur ce périmètre." if french else "Empty table"
        body_rows.append(f'<tr><td colspan="{max(1, len(cols))}" class="pal-table-empty">{message}</td></tr>')
    else:
        for row in rows:
            cells = []
            for idx, col in enumerate(cols):
                val = row[idx] if idx < len(row) else None
                num_cls = ' class="number"' if col["numeric"] else ""
                cells.append(f"<td{num_cls}>{_escape(_display_cell(val, col['numeric'], french, numbers))}</td>")
            body_rows.append(f"<tr>{''.join(cells)}</tr>")

    json_blob = _safe_json_for_script(table_data)
    max_h = max(160, min(680, int(height or 360)))
    placeholder = "Rechercher…" if french else "Filter rows..."
    search_label = "Rechercher dans le tableau" if french else "Filter table rows"
    search = (
        f'<div class="table-tools"><input type="search" class="table-search" placeholder="{placeholder}" '
        f'aria-label="{search_label}"></div>'
    ) if searchable else ""
    return (
        f'<div class="table pal-table pal-export-table{"" if border else " borderless"}" data-table-id="{_escape(table_id)}">'
        '<div class="pal-table-bar">'
        f'<span data-table-count>{_escape(count_text)}</span>'
        '<span class="pal-sr-only" role="status" aria-live="polite" data-sort-status></span>'
        f"{search}"
        "</div>"
        f'<div class="scroller" style="max-height:{max_h}px">'
        "<table>"
        f"<thead><tr>{''.join(th_parts)}</tr></thead>"
        f"<tbody>{''.join(body_rows)}</tbody>"
        "</table>"
        "</div>"
        f'<script type="application/json" class="pal-table-data">{json_blob}</script>'
        "</div>"
    )


# Match metricDelta in dom.js: ignore comparisons and exponents, but include duration components.
_LEADING_DELTA = re.compile(
    r"^([-+−])?\s*([0-9]+(?:\s[0-9]{3}(?![0-9])|[.,:][0-9]+|\s*(?:d|j|h|min)\s*[0-9]+)*)"
)


def _delta_html(delta: Any, delta_color: str, cls_prefix: str = "delta") -> str:
    if delta is None:
        return ""
    raw = str(delta).strip()
    if not raw:
        return ""
    match = _LEADING_DELTA.match(raw)
    if match is None or not re.search(r"[1-9]", match.group(2)):
        return f'<div class="{cls_prefix} neutral">{_escape(raw)}</div>'
    falling = match.group(1) in ("-", "−")
    if delta_color == "off":
        tone = "neutral"
    elif falling == (delta_color == "inverse"):
        tone = "good"
    else:
        tone = "bad"
    arrow = "↓" if falling else "↑"
    shown = re.sub(r"^[-+−]\s*", "", raw)
    return f'<div class="{cls_prefix} {tone}">{arrow} {_escape(shown)}</div>'


def _sparkline_html(props: dict[str, Any]) -> str:
    """Same 120 × 32 coordinates and zero baseline as the native metric."""
    data = [v for v in props.get("chart_data", ()) if v is not None and math.isfinite(v)]
    if not data:
        return ""
    kind = props.get("chart_type", "line")
    origin = data[0] if kind == "line" else 0
    low, high = min(origin, min(data)), max(origin, max(data))
    step = 120 / (len(data) if kind == "bar" else max(1, len(data) - 1))

    def y(value: float) -> float:
        return 16 if high == low else 30 - 28 * (value - low) / (high - low)

    if kind == "bar":
        path = "".join(f"M{(i + 0.5) * step:.2f} {y(0):.2f}V{y(v):.2f}" for i, v in enumerate(data))
        marks = f'<path d="{path}" stroke="currentColor" stroke-width="{step * 0.75:.2f}"/>'
    elif len(data) == 1:
        marks = f'<circle cx="60" cy="{y(data[0]):.2f}" r="2" fill="currentColor"/>'
    else:
        path = "M" + "L".join(f"{i * step:.2f} {y(v):.2f}" for i, v in enumerate(data))
        marks = ""
        if kind == "area":
            marks = f'<path d="{path}V{y(0):.2f}H0Z" fill="currentColor" opacity=".16"/>'
        marks += (
            f'<path d="{path}" fill="none" stroke="currentColor" stroke-width="2" '
            'vector-effect="non-scaling-stroke"/>'
        )
    label = ", ".join(str(v) for v in data)
    return (
        '<svg class="metric-trend" viewBox="0 0 120 32" preserveAspectRatio="none" '
        f'role="img" aria-label="{_escape(label)}">{marks}</svg>'
    )


def _render_widget_snapshot(kind: str, props: dict[str, Any], label: str) -> str:
    value = props.get("value")
    if kind == "button":
        cls = "button pal-btn primary" if props.get("type") == "primary" else "button pal-btn"
        return f'<button type="button" class="{cls}" disabled>{label}</button>'
    if kind == "toggle":
        checked = " checked" if value else ""
        cls = ' class="toggle"' if kind == "toggle" else ""
        return (
            f'<label class="check"><input type="checkbox"{cls}{checked} disabled>'
            f"<span>{label}</span></label>"
        )
    # Generic snapshot field (selectbox, multiselect, slider, number_input, text_input, radio, etc.)
    if isinstance(value, list):
        if value:
            body = '<div class="pal-static-chips">' + "".join(
                f'<span class="pal-badge">{_escape(v)}</span>' for v in value
            ) + "</div>"
        else:
            body = f'<span class="muted">{_escape(props.get("placeholder") or "—")}</span>'
    elif value is None or value == "":
        body = '<span class="muted">—</span>'
    else:
        body = f"<span>{_escape(value)}</span>"

    head = f'<div class="field-head"><span>{label}</span></div>' if label else ""
    return f'<div class="field">{head}<div class="pal-static-widget">{body}</div></div>'


def _sidebar_mode(side_children: list[dict[str, Any]], page_cfg: dict[str, Any]) -> str:
    design = page_cfg.get("design_theme")
    forced = page_cfg.get("sidebar_mode") or (design.get("sidebar_mode") if isinstance(design, dict) else None)
    if forced in ("side", "bar"):
        return str(forced)
    kinds = [e["kind"] for e in side_children]
    controls = sum(1 for k in kinds if k in _COMPACT_SIDEBAR_KINDS)
    simple = all(k in _COMPACT_SIDEBAR_KINDS or k in _QUIET_SIDEBAR_KINDS for k in kinds)
    return "bar" if (simple and controls <= 4) else "side"


