"""Offline SVG chart renderer for standalone HTML exports."""

from __future__ import annotations

import datetime as dt
import math
import re
import sys
from decimal import ROUND_HALF_UP, Decimal, localcontext
from typing import Any

from ._export_assets import _escape
from ._export_tables import _display_cell

def _nice_ticks(low: float, high: float, wanted: int = 5) -> tuple[list[float], float]:
    span = high - low
    if not math.isfinite(span) or span <= 0:
        span = 1.0
        high = low + 1.0
    raw = max(span / max(1, wanted), math.ulp(low), math.ulp(high), sys.float_info.min)
    power = 10.0 ** math.floor(math.log10(raw))
    step = power
    for mult in (1.0, 2.0, 2.5, 5.0, 10.0):
        cand = mult * power
        if cand >= raw:
            step = cand
            break
    start = math.ceil(low / step - 1e-9) * step
    ticks: list[float] = []
    v = start
    guard = 0
    while v <= high + step * 1e-6 and guard < 32:
        ticks.append(round(v, 10))
        v += step
        guard += 1
    if not ticks:
        ticks = [low, high]
    return ticks, step


def _format_axis_num(val: float, largest: float, y_format: str, step: float, french: bool) -> str:
    if y_format == "percent":
        return f"{round(val * 100)}%"
    if abs(val) < 1e-12:
        return "0"
    # Keep adjacent ticks distinct even for a domain such as 980k…1.04M.
    scale, unit = 1, ""
    if largest >= 1e9:
        scale, unit = 10**9, "Md" if french else "B"
    elif largest >= 1e6:
        scale, unit = 10**6, "M"
    elif largest >= 10_000:
        scale, unit = 1000, "k"
    if step < scale / 1000:
        scale, unit = 1, ""
    digits = min(12, max(0, 1 + math.ceil(math.log10(scale) - math.log10(step))))
    text = f"{val / scale:,.{digits}f}".replace(",", " ")
    if digits:
        text = text.rstrip("0").rstrip(".")
    if french:
        text = text.replace(".", ",")
    return text + (" " if unit and french else "") + unit


def _char_units(ch: str) -> float:
    cp = ord(ch)
    if cp >= 0x1100 and (cp <= 0x115F or cp >= 0x2E80):
        return 1.9
    if ch in ("W", "M", "m", "—"):
        return 1.8
    if "A" <= ch <= "Z":
        return 1.25
    if ch in "iljtfr ":
        return 0.6
    return 1.0


def _visual_width(text: str) -> float:
    return sum(_char_units(ch) for ch in text) * 7.0


def _clip_to_width(text: str, max_px: float) -> tuple[str, bool]:
    if _visual_width(text) <= max_px:
        return text, False
    budget = max(0.0, max_px - _visual_width("…"))
    used = 0.0
    out: list[str] = []
    for ch in text:
        w = _char_units(ch) * 7.0
        if used + w > budget:
            break
        out.append(ch)
        used += w
    return ("".join(out) or text[:1]) + "…", True


def _histogram_edges(edges: list[Any], style: dict[str, Any], french: bool, numbers: str) -> list[str]:
    if len(edges) < 2 or edges[0] == edges[-1]:
        return [_chart_number(v, style, french, numbers, digits=2) for v in edges]
    step = abs(edges[-1] - edges[0]) / max(1, len(edges) - 1)
    digits = max(2, min(10, -math.floor(math.log10(step)) + 1)) if step > 0 else 2
    while digits <= 10:
        formatted = [_chart_number(v, style, french, numbers, digits=digits) for v in edges]
        if len(set(formatted)) == len(formatted):
            return formatted
        digits += 1
    return [_chart_number(v, style, french, numbers, digits=10) for v in edges]


def _format_x_tick(val: Any, x_kind: str) -> str:
    if val is None:
        return "—"
    s = str(val)
    if x_kind == "time" and len(s) >= 10 and s[4:5] == "-" and s[7:8] == "-":
        if s[8:10] == "01" and (len(s) == 10 or s[11:19] == "00:00:00"):
            return s[:7]
        return s[:10]
    if len(s) > 16:
        return s[:15] + "…"
    return s


def _chart_number(
    value: Any, style: dict[str, Any], french: bool, numbers: str, *,
    axis: tuple[float, float] | None = None, digits: int = 2,
) -> str:
    """Mirror the live chart's readings, without rounding away distinct axis ticks."""
    if value is None:
        return "—"
    kind = style.get("y_format") or style.get("format") or ""
    percent = kind == "percent" or kind.endswith("%")
    suffix = {"EUR": "€", "GBP": "£", "USD": "$"}.get(kind, "")
    scale = 100 if percent else 1
    scaled = value * scale
    if axis is not None:
        largest, step = axis
        text = _format_axis_num(scaled, largest * scale, "", step * scale, french)
    else:
        fixed = re.search(r"\.([0-9])[%f]$", kind)
        decimals = int(fixed[1]) if fixed else 1 if percent else digits
        # Intl.NumberFormat rounds ties away from zero, unlike Python's round().
        with localcontext() as ctx:
            ctx.rounding = ROUND_HALF_UP
            text = f"{Decimal(str(scaled)):.{decimals}f}"
        if not fixed and not percent and decimals:
            text = text.rstrip("0").rstrip(".")
        text = _display_cell(text, True, french, numbers)
    if percent:
        return text + (" %" if french else "%")
    return text + "".join(" " + unit for unit in (suffix, style.get("unit")) if unit)


def _render_chart_svg(
    props: dict[str, Any], *, french: bool = False, paired: bool = False, numbers: str = ""
) -> str:
    mark = str(props.get("mark", "line"))
    xs = props.get("x") or []
    series_list = props.get("series") or []
    height = int(props.get("height") or 300)
    height = max(180, min(640, height))
    width = 400 if props.get("horizontal") and (paired or props.get("span", 12) <= 6) else 760
    x_kind = str(props.get("x_kind", "category"))
    x_label = str(props.get("x_label") or "")
    y_label = str(props.get("y_label") or "")
    title = str(props.get("title") or "")
    y_format = str(props.get("y_format") or "")
    french_numbers = numbers == "fr-FR" if numbers else french
    stacked = mark in ("area", "bar") and len(series_list) > 1 and props.get("stacked", True) is not False

    parts: list[str] = [f'<figure class="chart" data-mark="{_escape(mark)}">']
    if title:
        parts.append(f'<div class="chart-title">{_escape(title)}</div>')

    if props.get("notice"):
        parts.append(f'<figcaption class="muted">{_escape(props["notice"])}</figcaption>')
    if not xs or not series_list:
        message = "Aucune donnée sur ce périmètre." if french else "No chart data"
        parts.append(f'<p class="chart-empty">{message}</p></figure>')
        return "".join(parts)

    single_ink = len(series_list) == 1
    slots = [0 if single_ink else (i % 8 + 1) for i in range(len(series_list))]
    if single_ink and props.get("reference") is not None:
        slots = [2 if series_list[0]["name"] == props["reference"] else 1]

    if mark in ("histogram", "heatmap", "waterfall", "bullet"):
        # The shared client draws the geometry. Keep a readable fallback in
        # viewers that intentionally disable the snapshot's scripts.
        parts.append('<div class="chart-data"><table><thead><tr>')
        for name in [x_label, *(s["name"] for s in series_list)]:
            parts.append(f'<th scope="col">{_escape(name)}</th>')
        parts.append("</tr></thead><tbody>")
        def row(key: Any, values: list[Any], *, movement: bool = False) -> None:
            parts.append(f'<tr><th scope="row">{_escape(key)}</th>')
            for j, value in enumerate(values):
                sign = "+" if movement and j == 0 and value is not None and value > 0 else ""
                reading = _chart_number(value, props, french_numbers, numbers)
                parts.append(f'<td>{_escape(sign + reading)}</td>')
            parts.append("</tr>")

        if mark == "waterfall":
            row(props["start_label"], [None, props["start"]])
        if mark == "histogram":
            edges = _histogram_edges(props["edges"], props["bin_style"], french_numbers, numbers)
        for i, key in enumerate(xs):
            if mark == "histogram":
                key = edges[i] if props["edges"][i] == props["edges"][i + 1] else (
                    f"[{edges[i]} ; {edges[i + 1]}{']' if i == len(xs) - 1 else '['}"
                )
            row(key, [s["values"][i] for s in series_list], movement=mark == "waterfall")
        if mark == "waterfall":
            row(props["end_label"], [None, props["end"]])
        parts.append("</tbody></table></div></figure>")
        return "".join(parts)

    # Legend
    if len(series_list) > 1 or props.get("reference") is not None:
        legend_items = []
        for idx, ser in enumerate(series_list):
            color_attr = f' style="background:{_escape(ser["color"])}"' if ser.get("color") else ""
            role = " reference" if props.get("reference") is not None and ser["name"] == props["reference"] else ""
            legend_items.append(
                f'<span><i class="swatch s{slots[idx]}{role}"{color_attr}></i>{_escape(ser.get("name", ""))}</span>'
            )
        parts.append(f'<div class="chart-bar"><div class="legend">{"".join(legend_items)}</div></div>')

    # Compute Y domain
    vals: list[float] = []
    if stacked:
        for i in range(len(xs)):
            pos_sum = 0.0
            neg_sum = 0.0
            for ser in series_list:
                v = ser.get("values", [])[i] if i < len(ser.get("values", [])) else None
                if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(float(v)):
                    fv = float(v)
                    if fv >= 0:
                        pos_sum += fv
                    else:
                        neg_sum += fv
            vals.append(pos_sum)
            vals.append(neg_sum)
    else:
        for ser in series_list:
            for v in (*ser.get("values", []), *ser.get("lows", [])):
                if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(float(v)):
                    vals.append(float(v))

    target = props.get("y_ref")
    if target is not None:
        vals.append(target)
    low = min(vals) if vals else 0.0
    high = max(vals) if vals else 1.0
    if y_format == "percent":
        low, high = 0.0, 1.0
    else:
        zero = props.get("y_zero")
        if mark in ("area", "bar") or zero is True or (
            zero is not False and (mark != "line" or low < (high - low) * 0.5)
        ):
            low = min(0.0, low)
            high = max(0.0, high)
        if low == high:
            high = low + max(1.0, math.ulp(low) * 8)
        _, step0 = _nice_ticks(low, high, 5)
        low = math.floor(low / step0) * step0
        high = math.ceil(high / step0) * step0

    y_ticks, step = _nice_ticks(low, high, 5)
    largest = max(abs(low), abs(high))
    def display(v: float, *, axis: bool = False) -> str:
        return _chart_number(v, props, french_numbers, numbers, axis=(largest, step) if axis else None)

    y_texts = [display(t, axis=True) for t in y_ticks]
    if numbers == "en-US":
        y_texts = [text.replace(" ", ",") for text in y_texts]
    horizontal = mark == "bar" and bool(props.get("horizontal"))
    x_labels_txt = [_format_x_tick(xv, x_kind) for xv in xs]
    if x_kind == "time" and all(x and len(str(x)) == 10 for x in xs) and not all(str(x).endswith("-01") for x in xs):
        pattern = "%d/%m" if len({str(x)[:4] for x in xs}) == 1 else "%d/%m/%y"
        x_labels_txt = [dt.date.fromisoformat(str(x)).strftime(pattern) if french else str(x) for x in xs]
    left_labels = x_labels_txt if horizontal else y_texts
    left_title, bottom_title = (x_label, y_label) if horizontal else (y_label, x_label)
    show_left_title = bool(left_title and not title)
    pad_top = 20
    pad_right = 40 if horizontal else 20
    pad_bottom = 36 if bottom_title else 30
    label_width = max(map(_visual_width, left_labels), default=7.0)
    max_left = int(width * 0.4) if horizontal else 260
    pad_left = min(max_left, max(52, math.ceil(label_width) + 18 + (18 if show_left_title else 0)))
    left_label_budget = max(14.0, pad_left - (30 if show_left_title else 14))
    inner_w = max(80, width - pad_left - pad_right)
    inner_h = max(60, height - pad_top - pad_bottom)

    def y_px(v: float) -> float:
        fraction = (v - low) / (high - low)
        return pad_left + inner_w * fraction if horizontal else pad_top + inner_h * (1.0 - fraction)

    n_x = len(xs)
    band = (inner_h if horizontal else inner_w) / max(1, n_x)
    if mark != "bar" and x_kind in ("number", "time") and n_x > 1:
        def coordinate(value):
            if x_kind == "time":
                stamp = dt.datetime.fromisoformat(str(value))
                return (stamp if stamp.tzinfo else stamp.replace(tzinfo=dt.UTC)).timestamp()
            return float(value)

        scaled = [coordinate(x) if x is not None else None for x in xs]
        valid = [x for x in scaled if x is not None]
        start, end = min(valid, default=0), max(valid, default=0)

        def x_px(i: int) -> float:
            value = scaled[i]
            fraction = (value - start) / (end - start) if end > start and value is not None else 0.5
            return pad_left + inner_w * fraction
    else:
        def x_px(i: int) -> float:
            return (pad_top if horizontal else pad_left) + band * (i + 0.5)

    svg_parts: list[str] = [
        '<div class="plot">',
        f'<svg viewBox="0 0 {width} {height}" role="img" aria-label="{_escape(title or mark + " chart")}">',
    ]

    def axis_text(position: float, text: str, *, left: bool, full: str | None = None) -> str:
        if left:
            x, y, anchor = pad_left - 10.0, position + 4, "end"
            if horizontal:
                shown, clipped = _clip_to_width(text, left_label_budget)
                if clipped or (full is not None and full != shown):
                    return (
                        f'<text x="{x:.1f}" y="{y:.1f}" text-anchor="{anchor}">'
                        f"{_escape(shown)}<title>{_escape(full or text)}</title></text>"
                    )
                return f'<text x="{x:.1f}" y="{y:.1f}" text-anchor="{anchor}">{_escape(shown)}</text>'
            return f'<text x="{x:.1f}" y="{y:.1f}" text-anchor="{anchor}">{_escape(text)}</text>'
        x, y, anchor = position, height - (18 if bottom_title else 10), "middle"
        return f'<text x="{x:.1f}" y="{y:.1f}" text-anchor="{anchor}">{_escape(text)}</text>'

    svg_parts.append('<g class="grid-layer">')
    for tick_val, tick_text in zip(y_ticks, y_texts):
        pos = y_px(tick_val)
        cls = "axis" if abs(tick_val) < 1e-12 else "grid"
        x1, x2, y1, y2 = ((pos, pos, pad_top, height - pad_bottom) if horizontal
                          else (pad_left, width - pad_right, pos, pos))
        svg_parts.append(
            f'<line class="{cls}" x1="{x1:.1f}" x2="{x2:.1f}" y1="{y1:.1f}" y2="{y2:.1f}"/>'
            + axis_text(pos, tick_text, left=not horizontal)
        )
    if show_left_title:
        mid_y = pad_top + inner_h / 2.0
        svg_parts.append(
            f'<text class="axis-title" x="14" y="{mid_y:.1f}" transform="rotate(-90 14 {mid_y:.1f})" '
            f'text-anchor="middle">{_escape(left_title)}</text>'
        )
    svg_parts.append('</g><g class="axis-layer">')
    max_x_len = max(map(len, x_labels_txt), default=1)
    max_ticks = max(2, int(inner_h / 18 if horizontal else inner_w / max(36, max_x_len * 7 + 14)))
    count = min(n_x, max_ticks)
    last_tick = -math.inf
    for k in range(count):
        i = round(k * (n_x - 1) / max(1, count - 1))
        at = x_px(i)
        if not horizontal:
            at = min(at, width - len(x_labels_txt[i]) * 4)
        if at - last_tick >= (16 if horizontal else max_x_len * 7 + 4):
            svg_parts.append(axis_text(at, x_labels_txt[i], left=horizontal, full=str(xs[i]) if horizontal else None))
            last_tick = at
    if bottom_title:
        svg_parts.append(
            f'<text class="axis-title" x="{pad_left + inner_w / 2.0:.1f}" y="{height - 3:.1f}" '
            f'text-anchor="middle">{_escape(bottom_title)}</text>'
        )
    svg_parts.append('</g><g class="marks-layer">')
    y0 = y_px(max(low, min(high, 0.0)))

    if mark == "bar":
        # Compute intervals once for both orientations. Positive and negative
        # stacks start on opposite sides of zero, as in the live renderer.
        groups = 1 if stacked else len(series_list)
        group_size = min(24 * groups if horizontal else 64, band * 0.72)
        thickness = max(1.0, group_size / groups)
        positive, negative = [0.0] * n_x, [0.0] * n_x
        for s_idx, ser in enumerate(series_list):
            slot = slots[s_idx]
            style_attr = f' style="fill:{_escape(ser["color"])}"' if ser.get("color") else ""
            lows = ser.get("lows", [])
            for i, v in enumerate(ser.get("values", [])[:n_x]):
                if not isinstance(v, (int, float)) or isinstance(v, bool) or not math.isfinite(float(v)):
                    continue
                bottom = lows[i] if not stacked and i < len(lows) else None
                if stacked:
                    bases = positive if v >= 0 else negative
                    start = y_px(bases[i])
                    bases[i] += v
                    end = y_px(bases[i])
                else:
                    start, end = (y_px(bottom) if bottom is not None else y0), y_px(v)
                offset = x_px(i) - group_size / 2 + (0 if stacked else s_idx * thickness)
                edge, size = min(start, end), abs(end - start)
                rx, ry, rw, rh = ((edge, offset, size, thickness) if horizontal
                                  else (offset, edge, thickness, size))
                bounds = f"{display(bottom)}–{display(v)}" if bottom is not None else display(v)
                tip = f"{ser.get('name', '')}: {bounds} ({x_labels_txt[i]})"
                svg_parts.append(
                    f'<rect class="bar s{slot}"{style_attr} x="{rx:.1f}" y="{ry:.1f}" '
                    f'width="{rw:.1f}" height="{rh:.1f}" rx="2"><title>{_escape(tip)}</title></rect>'
                )
    elif mark == "scatter":
        sizes = props.get("sizes")
        valid = [v for v in sizes or [] if v is not None and v > 0]
        smallest, biggest = min(valid, default=0), max(valid, default=0)

        def radius(i: int) -> float:
            if sizes is not None:
                v = sizes[i]
                if v is None or v <= 0:
                    return 3.5
                if biggest == smallest:
                    return 6
                return round(3 + 11 * math.sqrt((v - smallest) / (biggest - smallest)), 2)
            if props.get("point_size"):
                return round(max(1.5, min(24, math.sqrt(props["point_size"]))), 2)
            return 4.5

        for s_idx, ser in enumerate(series_list):
            slot = slots[s_idx]
            style_attr = f' style="fill:{_escape(ser["color"])}"' if ser.get("color") else ""
            s_vals = ser.get("values", [])
            s_name = str(ser.get("name", ""))
            for i in range(n_x):
                v = s_vals[i] if i < len(s_vals) else None
                if not isinstance(v, (int, float)) or isinstance(v, bool) or not math.isfinite(float(v)):
                    continue
                fv = float(v)
                tip = f"{s_name}: {display(fv)} ({x_labels_txt[i]})"
                svg_parts.append(
                    f'<circle class="point s{slot}"{style_attr} cx="{x_px(i):.1f}" cy="{y_px(fv):.1f}" r="{radius(i):g}">'
                    f"<title>{_escape(tip)}</title></circle>"
                )
    else:
        # A stacked area must return to the previous series, not the axis.
        positive, negative = [0.0] * n_x, [0.0] * n_x
        for s_idx, ser in enumerate(series_list):
            slot = slots[s_idx]
            stroke_attr = f' style="stroke:{_escape(ser["color"])}"' if ser.get("color") else ""
            if props.get("reference") is not None and ser["name"] == props["reference"]:
                stroke_attr += ' stroke-dasharray="5 5"'
            fill_attr = f' style="fill:{_escape(ser["color"])}"' if ser.get("color") else ""
            s_vals = ser.get("values", [])
            s_name = str(ser.get("name", ""))
            baseline = [y0] * n_x
            segments: list[list[tuple[float, float, float, int]]] = []
            cur_seg: list[tuple[float, float, float, int]] = []
            breaks = set(props.get("breaks", ()))
            for i in range(n_x):
                if i in breaks and cur_seg:
                    segments.append(cur_seg)
                    cur_seg = []
                v = s_vals[i] if i < len(s_vals) else None
                if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(float(v)):
                    fv = float(v)
                    top = fv
                    if stacked:
                        bases = positive if fv >= 0 else negative
                        baseline[i] = y_px(bases[i])
                        bases[i] += fv
                        top = bases[i]
                    cur_seg.append((x_px(i), y_px(top), fv, i))
                else:
                    if cur_seg:
                        segments.append(cur_seg)
                        cur_seg = []
            if cur_seg:
                segments.append(cur_seg)
            for seg in segments:
                d_line = " ".join(
                    f"{'M' if j == 0 else 'L'}{pt[0]:.1f},{pt[1]:.1f}" for j, pt in enumerate(seg)
                )
                if mark == "area" and len(seg) >= 2:
                    lower = " ".join(f"L{px:.1f},{baseline[i]:.1f}" for px, _, _, i in reversed(seg))
                    d_area = f"{d_line} {lower} Z"
                    svg_parts.append(f'<path class="area s{slot}"{fill_attr} d="{d_area}"/>')
                svg_parts.append(f'<path class="line s{slot}"{stroke_attr} d="{d_line}"/>')
                if len(seg) <= (120 if props.get("points") else 8 if props.get("reference") is not None else 48):
                    for px_x, px_y, fv, idx in seg:
                        tip = f"{s_name}: {display(fv)} ({x_labels_txt[idx]})"
                        svg_parts.append(
                            f'<circle class="line-pt s{slot}"{fill_attr} cx="{px_x:.1f}" cy="{px_y:.1f}" r="3">'
                            f"<title>{_escape(tip)}</title></circle>"
                        )

    if target is not None:
        at = y_px(target)
        x1, x2 = (at, at) if horizontal else (pad_left, pad_left + inner_w)
        y1, y2 = (pad_top, pad_top + inner_h) if horizontal else (at, at)
        name = props.get("ref_label") or ("Objectif" if french else "Target")
        svg_parts.append(
            f'<line class="target-line" x1="{x1}" x2="{x2}" y1="{y1}" y2="{y2}"/>'
            f'<text class="strong target-label" x="{pad_left + inner_w}" y="{y1 - 6}" text-anchor="end">'
            f'{_escape(name)} · {_escape(display(target))}</text>'
        )
    svg_parts.append("</g></svg></div></figure>")
    return "".join(parts) + "".join(svg_parts)


