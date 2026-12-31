"""Standalone offline HTML export (`palier export html`) with zero server and zero CDN."""

from __future__ import annotations

import errno
import json
import math
import os
import re
import secrets
import stat
import sys
import time
from pathlib import Path
from typing import Any

import pyarrow as pa

from . import __version__
from ._export_assets import (
    _EXPORT_EXTRA_CSS,
    _EXPORT_JS,
    _chart_scripts,
    _escape,
    _load_base_css,
    _render_theme_css,
    _safe_json_for_script,
    _safe_style_text,
)
from ._export_charts import _render_chart_svg
from ._export_markdown import _render_inline_md, _render_markdown, _warn_markdown
from ._export_tables import (
    _decode_arrow_table,
    _delta_html,
    _metric_text,
    _render_table_html,
    _render_widget_snapshot,
    _sidebar_mode,
    _sparkline_html,
)
from .config import load_project
from .diagnostics import Failure, Journal, claim, observing, original
from .hashing import csp_sha256_b64
from .ui.snapshot import SnapshotError, capture

_GAP_SIZES = {"none": "0px", "small": "var(--sp-3)", "medium": "var(--gap)", "large": "var(--sp-7)"}

class ExportScriptError(RuntimeError):
    """Raised when the target script fails with a runtime error during HTML export."""



def export_html(
    source: str,
    path: str,
    *,
    title: str | None = None,
    query: dict[str, list[str]] | None = None,
    max_table_rows: int = 5000,
    strict: bool = False,
    timeout: float = 15,
) -> tuple[str, dict[str, Any]]:
    """Run a Palier script once and export a standalone 100% offline HTML document."""
    if not isinstance(max_table_rows, int) or isinstance(max_table_rows, bool) or max_table_rows < 0:
        raise ValueError("max_table_rows must be a non-negative integer.")

    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("timeout must be positive and finite.")
    project = load_project(path)
    page_cfg: dict[str, Any] = {}
    tables_ipc: dict[str, bytes | bytearray | memoryview | pa.Buffer] = {}

    def emit(op: dict[str, Any]) -> None:
        kind = op.get("op")
        if kind == "page":
            for k, v in op.items():
                if k != "op":
                    page_cfg[k] = v
        elif kind == "table":
            ref = op.get("ref")
            blob = op.get("blob")
            if isinstance(ref, str) and isinstance(blob, (bytes, bytearray, memoryview, pa.Buffer)):
                tables_ipc[ref] = blob

    added_sys_path: str | None = None
    try:
        if path and not path.startswith("<"):
            script_dir = str(Path(path).resolve().parent)
            if script_dir not in sys.path:
                sys.path.insert(0, script_dir)
                added_sys_path = script_dir
        failures: list[tuple[BaseException, Failure | None]] = []
        try:
            with observing(lambda error, _: failures.append((original(error), claim(error)))):
                screen = capture(source, path, project, emit, query, timeout)
        except SnapshotError as exc:
            # No report is written. Tell the caller, who ran the script, why.
            causes = [f"{type(error).__name__}: {error}" for error, _ in failures]
            raise ExportScriptError(" ".join(dict.fromkeys([str(exc), *causes]))) from exc
        # The app wrote a reference in its report instead of failing. Leave the line it points to.
        journal = Journal()
        for _, failure in failures:
            if failure is not None:
                journal.record(**failure.record)
    finally:
        if added_sys_path is not None:
            sys.path.remove(added_sys_path)

    children_by_parent: dict[str, list[dict[str, Any]]] = {}
    for elem in screen:
        children_by_parent.setdefault(elem["parent"], []).append(elem)
    for bucket in children_by_parent.values():
        bucket.sort(key=lambda e: tuple(e["order"]))

    main_children = children_by_parent.get("main", [])
    side_children = children_by_parent.get("sidebar", [])

    decoded_tables_cache: dict[tuple[str, tuple[tuple[Any, Any], ...]], dict[str, Any]] = {}
    tables_meta: list[dict[str, Any]] = []
    chart_count = plotly_count = 0
    table_seq = 0
    tab_seq = 0
    warnings: list[str] = []
    locale = str(page_cfg.get("locale") or "en")
    french = locale.lower().split("-")[0] == "fr"
    css = (page_cfg.get("design_theme") or {}).get("css", "")
    pattern = re.search(r"--ligne-numbers:\s*(fr-FR|en-US)\s*;", css)
    numbers = pattern[1] if pattern else ("fr-FR" if french else "en-US")

    def render_element(elem: dict[str, Any], *, paired: bool = False) -> str:
        nonlocal chart_count, plotly_count, table_seq, tab_seq
        kind = elem["kind"]
        props = elem.get("props") or {}
        eid = elem["id"]
        kids = children_by_parent.get(eid, [])
        span = props.get("span")
        span_style = f"--pal-span:{int(span)};" if isinstance(span, int) and span > 0 else ""

        def inline(text: str) -> str:
            degraded: list[str] = []
            result = _render_inline_md(text, degraded=degraded)
            _warn_markdown(warnings, degraded, eid)
            return result

        def wrap_span(inner: str) -> str:
            if not span_style:
                return inner
            # Each renderer below emits one unstyled root. The grid must see
            # its real children (fields, charts, metrics), just as in session.
            return inner.replace(">", f' style="{span_style}">', 1)

        if kind == "title":
            level = props.get("level", 1)
            tag = f"h{level if level in (1, 2, 3, 4, 5, 6) else 1}"
            return wrap_span(f"<{tag}>{inline(str(props.get('body', '')))}</{tag}>")

        if kind == "chat":
            # The CLI mounts a fresh session. Never replay a question or put
            # a live upload/control identity into an offline document.
            heading = props.get("title") or ("Conversation" if french else "Chat")
            note = ("Les échanges sont disponibles dans l’application interactive."
                    if french else "Messages are available in the interactive app.")
            return wrap_span(f'<section class="pal-chat"><strong>{_escape(heading)}</strong>'
                             f'<p class="muted">{note}</p></section>')

        if kind == "markdown":
            return wrap_span(
                f'<div class="markdown">'
                f'{_render_markdown(str(props.get("body", "")), french=french, warnings=warnings, element_id=eid)}'
                f"</div>"
            )

        if kind == "callout":
            return wrap_span(f'<div class="alert pal-alert {_escape(props["tone"])}"><p>{inline(props["body"])}</p></div>')

        if kind == "badge":
            return wrap_span(f'<span class="pal-badge {_escape(props["tone"])}">{_escape(props["body"])}</span>')

        if kind == "text":
            return wrap_span(f'<div class="text">{_escape(props.get("body", ""))}</div>')

        if kind == "error":
            where = f'<div class="muted">line {_escape(props["line"])}</div>' if props.get("line") else ""
            trace = f"<pre>{_escape(props['trace'])}</pre>" if props.get("trace") else ""
            return wrap_span(
                f'<div class="alert pal-alert error" role="alert"><strong>{_escape(props.get("body", ""))}</strong>{where}{trace}</div>'
            )

        if kind == "metric":
            bordered = " bordered" if props.get("border") else ""
            active_class = " active" if props.get("active") else ""
            delta = _delta_html(props.get("delta"), str(props.get("delta_color", "normal")), "delta")
            return wrap_span(
                f'<div class="metric pal-kpi{bordered}{active_class}">'
                f'<div class="metric-label">{inline(str(props.get("label", "")))}</div>'
                f'<div class="metric-value">{_escape(_metric_text(props, numbers))}</div>'
                f"{delta}{_sparkline_html(props)}</div>"
            )

        if kind == "chart":
            chart_count += 1
            if props.get("notice"):
                warnings.append(props["notice"])
            fallback = _render_chart_svg(props, french=french, paired=paired, numbers=numbers)
            payload = _safe_json_for_script(props)
            embedded = f'<script type="application/json" data-native-chart>{payload}</script>'
            return wrap_span(fallback.removesuffix("</figure>") + embedded + "</figure>")

        if kind == "plotly":
            chart_count += 1
            plotly_count += 1
            payload = _safe_json_for_script({"figure": props["figure"], "height": props["height"]})
            notice = ("Activez JavaScript pour afficher ce graphique Plotly." if french
                      else "Enable JavaScript to display this Plotly chart.")
            return (
                f'<div class="pal-extension" style="{span_style}height:{int(props["height"])}px">'
                f'<noscript>{notice}</noscript><script type="application/json" data-plotly-figure>'
                + payload + "</script></div>"
            )

        if kind == "dataframe":
            ref = props.get("ref")
            table_seq += 1
            tid = f"tbl-{table_seq}"
            if isinstance(ref, str) and ref in tables_ipc:
                col_sig = tuple(
                    (c.get("name"), c.get("label"))
                    for c in (props.get("columns") or [])
                    if isinstance(c, dict)
                )
                cache_key = (ref, col_sig)
                if cache_key not in decoded_tables_cache:
                    decoded_tables_cache[cache_key] = _decode_arrow_table(
                        tables_ipc[ref], max_table_rows, props.get("columns")
                    )
                tdata = decoded_tables_cache[cache_key]
            else:
                raise ExportScriptError(f"No data received for {kind} {tid}.")
            if tdata["truncated"]:
                warnings.append(f"{tid} truncated: {len(tdata['rows'])} of {tdata['total_rows']} rows.")
            tables_meta.append({"ref": ref, "rows": len(tdata["rows"]), "total_rows": tdata["total_rows"],
                                "truncated": tdata["truncated"]})
            return wrap_span(_render_table_html(
                tid, tdata, int(props.get("height") or 360), props.get("border", True),
                french=french, searchable=props.get("searchable", True), numbers=numbers,
            ))

        if kind == "table_download":
            # There is no live Rust cursor or unlimited warehouse export in a snapshot.
            return wrap_span(_render_widget_snapshot("button", props, inline(str(props.get("label") or ""))))

        if kind == "card":
            title_txt = props.get("title")
            subtitle_txt = props.get("subtitle")
            badge_txt = props.get("badge")
            accent = props.get("accent")
            padding = props.get("padding")
            cls = "pal-card has-accent" if accent else "pal-card"
            styles = []
            if span_style:
                styles.append(span_style)
            if accent:
                styles.append(f"--pal-card-accent:{_escape(accent)}")
            if padding:
                styles.append(f"padding:{_escape(padding)}")
            st_attr = f' style="{";".join(styles)}"' if styles else ""
            head_html = ""
            if title_txt or subtitle_txt or badge_txt:
                t_html = f'<h3 class="pal-card-title">{inline(str(title_txt))}</h3>' if title_txt else ""
                s_html = f'<div class="pal-card-subtitle">{inline(str(subtitle_txt))}</div>' if subtitle_txt else ""
                b_html = f'<span class="pal-badge pal-card-badge">{_escape(badge_txt)}</span>' if badge_txt else ""
                head_html = f'<div class="pal-card-head"><div class="pal-card-titles">{t_html}{s_html}</div>{b_html}</div>'
            inner = "".join(render_element(k) for k in kids)
            return f'<section class="{cls}"{st_attr}>{head_html}<div class="pal-card-body stack">{inner}</div></section>'

        if kind == "grid":
            layout = props.get("composition")
            if layout == "more":
                label = _escape(props["label"])
                summary = _escape(props.get("summary") or "")
                inner = "".join(render_element(k) for k in kids)
                return (
                    f'<details class="pal-more" open><summary><span>{label}</span>'
                    f'<span class="pal-criteria">{summary}</span></summary>'
                    f'<div class="pal-secondary">{inner}</div></details>'
                )
            if layout in ("metrics", "filters", "analysis"):
                pair = layout == "analysis" and len(kids) > 1
                inner = "".join(render_element(k, paired=pair) for k in kids)
                css = "pal-grid pal-metrics" if layout == "metrics" else f"pal-{layout}"
                return wrap_span(f'<div class="pal-compose"><div class="{css}">{inner}</div></div>')
            cols = int(props.get("cols") or 3)
            styles = [f"--pal-grid-cols:{cols}"]
            if span_style:
                styles.append(span_style)
            if props.get("min_width"):
                styles.append(f"--pal-grid-min:{_escape(props['min_width'])}")
            gap = props.get("gap")
            if isinstance(gap, str) and gap in _GAP_SIZES:
                styles.append(f"--pal-grid-gap:{_GAP_SIZES[gap]}")
            align = props.get("align")
            if isinstance(align, str) and align:
                styles.append(f"align-items:{_escape(align)}")
            inner = "".join(render_element(k) for k in kids)
            cls = "pal-grid auto-grid" if props.get("min_width") else "pal-grid"
            return f'<div class="{cls}" style="{";".join(styles)}">{inner}</div>'

        if kind == "page_link":
            # Only the current page is captured. Never offer a destination
            # whose data is not present in the standalone file.
            return ""

        if kind == "tabs":
            labels = props.get("labels") or [k.get("props", {}).get("label", f"Tab {i + 1}") for i, k in enumerate(kids)]
            active = props.get("active_index", props.get("default_index", 0))
            if type(active) is not int or not 0 <= active < len(kids):
                active = 0
            if props.get("navigation") and kids:
                labels = props.get("page_labels", labels)
                body = render_element(kids[active])
                return f'<section class="pal-snapshot-page"><div class="page-name">{_escape(labels[active])}</div>{body}</section>'
            if "active_index" in props and kids:
                # A lazy tab's unmounted siblings have no data. Do not mount
                # them (or submit extra SQL) or offer blank tabs offline.
                labels, kids, active = [labels[active]], [kids[active]], 0
            tab_seq += 1
            prefix = f"pal-tabs-{tab_seq}"
            btn_html = "".join(
                f'<button type="button" id="{prefix}-tab-{i}" role="tab" '
                f'aria-selected="{"true" if i == active else "false"}" '
                f'aria-controls="{prefix}-panel-{i}" '
                f'tabindex="{"0" if i == active else "-1"}" '
                f'data-tab-idx="{i}">{inline(str(lbl))}</button>'
                for i, lbl in enumerate(labels)
            )
            panel_html = []
            for i, tab_child in enumerate(kids):
                tab_inner = "".join(render_element(c) for c in children_by_parent.get(tab_child["id"], []))
                hidden_attr = "" if i == active else " hidden"
                panel_html.append(
                    f'<div class="stack" id="{prefix}-panel-{i}" role="tabpanel" '
                    f'aria-labelledby="{prefix}-tab-{i}" '
                    f'data-tab-panel="{i}"{hidden_attr}><noscript><h3>{_escape(labels[i])}</h3></noscript>'
                    f'{tab_inner}</div>'
                )
            return wrap_span(
                f'<div class="tabs pal-tabs" data-pal-tabs>'
                f'<div class="tablist" role="tablist">{btn_html}</div>'
                f'<div class="pal-tab-panels">{"".join(panel_html)}</div>'
                f"</div>"
            )

        if kind in ("tab", "form"):
            inner = "".join(render_element(k) for k in kids)
            return f'<div class="stack">{inner}</div>'

        if kind == "component":
            fallback_text = props.get("fallback")
            if isinstance(fallback_text, str):
                return wrap_span(f'<div class="text pal-component-fallback">{_escape(fallback_text)}</div>')
            warnings.append(f"Custom component {eid} cannot render offline without a fallback.")
            note = (
                "Composant personnalisé disponible dans l’application interactive."
                if french
                else "Custom component available in the interactive app."
            )
            return wrap_span(f'<div class="pal-static-widget"><span class="muted">{note}</span></div>')

        if elem.get("widget"):
            return wrap_span(_render_widget_snapshot(kind, props, inline(str(props.get("label") or ""))))

        warnings.append(f"Unsupported export element: {kind}")
        return wrap_span(f'<div class="muted">{_escape(kind)}</div>')

    main_html = "".join(render_element(e) for e in main_children)
    side_html = "".join(render_element(e) for e in side_children)

    design_cfg = page_cfg.get("design_theme")
    if not isinstance(design_cfg, dict):
        design_cfg = {}
    brand_title = page_cfg.get("brand_title") or design_cfg.get("brand_title")
    hide_chrome = bool(page_cfg.get("hide_chrome") or design_cfg.get("hide_chrome"))
    layout = str(page_cfg.get("layout") or "centered")
    design_name = str(design_cfg.get("name") or "default")

    resolved_title = (
        title
        or (str(page_cfg["title"]) if page_cfg.get("title") else None)
        or (str(brand_title) if brand_title else None)
        or Path(path).stem
    )

    body_classes: list[str] = ["palier-app"]
    if layout == "wide":
        body_classes.append("wide")
    if hide_chrome:
        body_classes.append("hide-chrome")
    body_cls_attr = f' class="{" ".join(body_classes)}"' if body_classes else ""

    has_sidebar = bool(side_children)
    shell_mode = _sidebar_mode(side_children, page_cfg) if has_sidebar else "bar"
    fold_hidden = "" if has_sidebar else " hidden"
    sidebar_hidden = "" if has_sidebar else " hidden"
    badge = "Instantané" if french else "Static snapshot"
    fold_label = "Afficher ou masquer la barre latérale" if french else "Show or hide the sidebar"
    theme_label = "Basculer entre les modes clair et sombre" if french else "Switch between light and dark"
    controls_label = "Commandes" if french else "Controls"

    if brand_title:
        brand_block = f'<div id="brand-custom" class="brand-custom">{_escape(brand_title)}</div>'
    else:
        brand_block = (
            '<div id="brand" role="img" aria-label="palier">'
            '<svg width="24" height="24" viewBox="0 0 32 32" fill="none" stroke-linecap="round" '
            'stroke-linejoin="round" aria-hidden="true">'
            '<path d="M3 11h11v11h15" stroke="currentColor" stroke-width="4"/>'
            '<path class="water" d="M20 15.5h9" stroke-width="3"/>'
            "</svg>"
            "<strong>palier</strong>"
            "</div>"
        )

    base_css = _safe_style_text(_load_base_css())
    theme_css = _safe_style_text(_render_theme_css(page_cfg))
    extra_css = _safe_style_text(_EXPORT_EXTRA_CSS)

    if strict and warnings:
        raise ExportScriptError("; ".join(warnings))

    script_blocks = f"<script>\n{_EXPORT_JS}\n</script>\n"
    script_blocks += _chart_scripts(chart_count > plotly_count, plotly_count > 0)
    script_hashes = [
        f"'sha256-{csp_sha256_b64(m.group(1))}'"
        for m in re.finditer(r"<script[^>]*>(.*?)</script>", script_blocks, flags=re.DOTALL | re.IGNORECASE)
        if not re.search(r'type\s*=\s*["\']application/json["\']', m.group(0), flags=re.IGNORECASE)
    ]
    script_src = " ".join(script_hashes) if script_hashes else "'none'"
    csp_policy = (
        f"default-src 'none'; script-src {script_src}; style-src 'unsafe-inline'; "
        "img-src data: blob:; font-src data:; connect-src 'none'; "
        "object-src 'none'; base-uri 'none'; form-action 'none'"
    )
    html_doc = (
        "<!doctype html>\n"
        f'<html lang="{_escape(locale)}" data-locale="{_escape(locale)}" data-numbers="{_escape(numbers)}" data-design-theme="{_escape(design_name)}">\n'
        "<head>\n"
        '<meta charset="utf-8">\n'
        '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
        '<meta name="color-scheme" content="light dark">\n'
        f'<meta http-equiv="Content-Security-Policy" content="{_escape(csp_policy)}">\n'
        f"<title>{_escape(resolved_title)}</title>\n"
        f"<style>\n{base_css}\n{extra_css}\n{theme_css}\n</style>\n"
        '<noscript><style>.pal-tabs>.tablist{display:none}.pal-tab-panels>[role=tabpanel][hidden]'
        '{display:flex!important;flex-direction:column}</style></noscript>\n'
        "</head>\n"
        f"<body{body_cls_attr}>\n"
        '<header id="top" class="pal-header">\n'
        f"  {brand_block}\n"
        '  <div id="state">\n'
        f'    <span class="pal-export-badge">{badge}</span>\n'
        '    <div id="tools">\n'
        f'      <button type="button" class="tool" id="fold" aria-controls="sidebar" aria-expanded="true" '
        f'aria-label="{fold_label}" title="{fold_label}"{fold_hidden}>'
        '<svg width="16" height="16" viewBox="0 0 16 16" fill="none" stroke="currentColor" '
        'stroke-width="1.5" stroke-linejoin="round" aria-hidden="true">'
        '<path d="M2.5 3.5h11v9h-11zM6 3.5v9"/></svg></button>\n'
        f'      <button type="button" class="tool" id="theme" aria-label="{theme_label}" title="{theme_label}">'
        '<svg width="16" height="16" viewBox="0 0 16 16" fill="none" stroke="currentColor" '
        'stroke-width="1.5" aria-hidden="true"><circle cx="8" cy="8" r="5.5"/>'
        '<path d="M8 2.5a5.5 5.5 0 0 0 0 11z" fill="currentColor"/></svg></button>\n'
        "    </div>\n"
        "  </div>\n"
        "</header>\n"
        f'<div id="shell" class="{_escape(shell_mode)}">\n'
        f'  <aside id="sidebar" class="pal-sidebar" aria-label="{controls_label}"{sidebar_hidden}>{side_html}</aside>\n'
        f'  <main id="main" class="pal-main">{main_html}</main>\n'
        "</div>\n"
        f"{script_blocks}"
        "</body>\n"
        "</html>\n"
    )

    stats: dict[str, Any] = {
        "title": resolved_title,
        "elements": len(screen),
        "warnings": warnings,
        "tables": len(tables_meta),
        "charts": chart_count,
        "tables_meta": tables_meta,
        "truncated_tables": sum(1 for item in tables_meta if item["truncated"]),
        "bytes": len(html_doc.encode("utf-8")),
    }
    stats["version"] = __version__
    return html_doc, stats


def _resolve_output_target(out_path: Path) -> Path:
    try:
        # The parent directory may not exist until after the app runs.
        return out_path.resolve(strict=False)
    except RuntimeError as err:  # symlink loop on Python 3.11 and 3.12
        raise ValueError(f"Cannot resolve output path {out_path}.") from err
    except OSError as err:  # symlink loop (ELOOP) on Python 3.13+
        if err.errno == errno.ELOOP:
            raise ValueError(f"Cannot resolve output path {out_path}.") from err
        raise


def _ensure_distinct_output(
    script_path: Path, out_path: Path, *, script_stat: os.stat_result | None = None
) -> None:
    """Check physical identity, including through links and missing/../ aliases."""
    target = _resolve_output_target(out_path)
    try:
        target_stat = os.stat(target)
    except FileNotFoundError:
        return
    if script_stat is not None and os.path.samestat(script_stat, target_stat):
        raise ValueError(f"Output path {out_path} must not overwrite the input script {script_path}.")
    try:
        current_script_stat = os.stat(script_path)
    except FileNotFoundError:
        return
    if os.path.samestat(current_script_stat, target_stat):
        raise ValueError(f"Output path {out_path} must not overwrite the input script {script_path}.")


def _write_text_atomic(
    target: Path,
    content: str,
    *,
    forbidden_stat: os.stat_result | None = None,
    display_path: Path | None = None,
    script_path: Path | None = None,
) -> None:
    """Write UTF-8 text via a sibling temporary file and atomic os.replace."""
    existing_stat: os.stat_result | None = None
    try:
        existing_stat = os.stat(target)
    except FileNotFoundError:
        pass
    if existing_stat is not None:
        if forbidden_stat is not None and os.path.samestat(forbidden_stat, existing_stat):
            raise ValueError(
                f"Output path {display_path or target} must not overwrite the input script {script_path or ''}."
            )
        if stat.S_ISDIR(existing_stat.st_mode):
            raise IsADirectoryError(errno.EISDIR, os.strerror(errno.EISDIR), str(target))
        if not stat.S_ISREG(existing_stat.st_mode):
            target.write_text(content, encoding="utf-8")
            return
        if os.name == "posix" and not os.access(target, os.W_OK):
            raise PermissionError(errno.EACCES, os.strerror(errno.EACCES), str(target))

    # O_EXCL prevents following a pre-existing link. Let open apply the
    # caller's umask without changing process-wide state in other threads.
    # A replacement starts private until the complete file can be chmod'ed.
    tmp_path = target.with_name(f".palier-export-{secrets.token_hex(16)}.tmp")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    fd = os.open(tmp_path, flags, 0o600 if existing_stat is not None else 0o666)
    try:
        if sys.platform != "win32" and os.name == "posix" and existing_stat is not None:
            new = os.fstat(fd)
            if (new.st_uid, new.st_gid) != (existing_stat.st_uid, existing_stat.st_gid):
                try:
                    os.fchown(fd, existing_stat.st_uid, existing_stat.st_gid)
                except PermissionError as exc:
                    # Moving a report can leave it in a group we cannot assign.
                    # Changing group must neither grant nor remove access.
                    mode = existing_stat.st_mode
                    if new.st_uid != existing_stat.st_uid or ((mode >> 3) & 7) != (mode & 7):
                        raise PermissionError(
                            exc.errno,
                            "Cannot preserve the report owner or group. Use another output path "
                            "or, if appropriate, chgrp the report to a group you belong to.",
                            str(display_path or target),
                        ) from exc
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            fd = -1
            handle.write(content)
            handle.flush()
        if os.name == "posix" and existing_stat is not None:
            os.chmod(tmp_path, stat.S_IMODE(existing_stat.st_mode) & 0o777)
        if os.name == "nt":
            # Concurrent writers on Windows can hit a brief sharing violation during ReplaceFile/MoveFileEx.
            for attempt in range(10):
                try:
                    os.replace(tmp_path, target)
                    break
                except PermissionError:
                    if attempt == 9:
                        raise
                    time.sleep(0.02 * (attempt + 1))
        else:
            os.replace(tmp_path, target)
    except BaseException:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            tmp_path.unlink()
        except FileNotFoundError:
            pass
        raise


def export_script_to_html(
    script_path: Path,
    out_path: Path,
    *,
    title: str | None = None,
    query: dict[str, list[str]] | None = None,
    max_table_rows: int = 5000,
    strict: bool = False,
    timeout: float = 15,
) -> dict[str, Any]:
    """Read `script_path`, export to standalone HTML, write UTF-8 to `out_path`, and return stats."""
    output = str(out_path)
    script_path = Path(script_path).absolute()
    out_path = Path(out_path).absolute()
    _ensure_distinct_output(script_path, out_path)
    with script_path.open("r", encoding="utf-8") as handle:
        script_stat = os.fstat(handle.fileno())
        source = handle.read()
    html_doc, stats = export_html(
        source,
        str(script_path),
        title=title,
        query=query,
        max_table_rows=max_table_rows,
        strict=strict,
        timeout=timeout,
    )
    out_path.parent.mkdir(parents=True, exist_ok=True)
    _ensure_distinct_output(script_path, out_path, script_stat=script_stat)
    target = _resolve_output_target(out_path) if out_path.is_symlink() else out_path
    _write_text_atomic(
        target,
        html_doc,
        forbidden_stat=script_stat,
        display_path=out_path,
        script_path=script_path,
    )
    return {**stats, "output": output}


__all__ = ["ExportScriptError", "export_html", "export_script_to_html"]
