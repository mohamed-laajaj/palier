"""Standalone offline HTML export (`palier export html`) with zero server and zero CDN."""

from __future__ import annotations

import base64
import datetime as dt
import errno
import html
import json
import math
import os
import re
import secrets
import stat
import sys
import time
from decimal import ROUND_HALF_UP, Decimal, localcontext
from pathlib import Path
from typing import Any

import pyarrow as pa

from . import __version__
from .config import load_project
from .diagnostics import Failure, Journal, claim, observing, original
from .hashing import csp_sha256_b64
from .tables import is_duckdb_timestamp
from .ui.snapshot import SnapshotError, capture

_MD_SHORTCODES = {
    "earth_americas": "🌎", "earth_africa": "🌍", "earth_asia": "🌏", "globe_with_meridians": "🌐",
    "chart_with_upwards_trend": "📈", "chart_with_downwards_trend": "📉", "bar_chart": "📊",
    "sparkles": "✨", "rocket": "🚀", "fire": "🔥", "warning": "⚠️", "bulb": "💡", "memo": "📝",
    "mag": "🔍", "white_check_mark": "✅", "x": "❌", "info": "ℹ️", "star": "⭐", "sunny": "☀️",
    "cloud": "☁️", "rain_cloud": "🌧️", "umbrella": "☔", "snowflake": "❄️", "thermometer": "🌡️",
}
_MD_COLORS = {
    "red": "light-dark(#c4221b, #ff9b93)",
    "orange": "light-dark(#a84b00, #ffaa5c)",
    "yellow": "light-dark(#7d5a00, #e8c254)",
    "green": "light-dark(#126b2e, #6fd68f)",
    "blue": "light-dark(#155bb8, #89baff)",
    "violet": "light-dark(#8a2c62, #e899c8)",
    "gray": "light-dark(#59606d, #bac3d1)",
    "grey": "light-dark(#59606d, #bac3d1)",
    "primary": "var(--accent, light-dark(#2f60b2, #98beff))",
}
_MD_BG_COLORS = {
    "red": "light-dark(rgba(217,48,37,0.14), rgba(217,48,37,0.22))",
    "orange": "light-dark(rgba(241,110,0,0.14), rgba(241,110,0,0.22))",
    "yellow": "light-dark(rgba(184,134,11,0.16), rgba(184,134,11,0.22))",
    "green": "light-dark(rgba(24,128,56,0.14), rgba(24,128,56,0.22))",
    "blue": "light-dark(rgba(26,115,232,0.14), rgba(26,115,232,0.22))",
    "violet": "light-dark(rgba(138,44,98,0.14), rgba(138,44,98,0.22))",
    "gray": "light-dark(rgba(107,114,128,0.16), rgba(107,114,128,0.22))",
    "grey": "light-dark(rgba(107,114,128,0.16), rgba(107,114,128,0.22))",
    "primary": "color-mix(in srgb, var(--accent, light-dark(#2f60b2, #98beff)) 14%, transparent)",
}
_MD_COLOR_START_RE = re.compile(
    r":(red|orange|yellow|green|blue|violet|gray|grey|primary|rainbow)(-background)?\["
)
_MD_SHORTCODE_RE = re.compile(r":[a-z0-9_+-]+:")
_MD_HEADING_RE = re.compile(r"^(#{1,6})\s+(.*)$")
_MD_HR_RE = re.compile(r"^(-{3,}|\*{3,})$")
_MD_ITEM_RE = re.compile(r"^\s*(?:[-*]|([0-9]{1,9})\.)\s+")
_MD_TASK_RE = re.compile(r"^\[([ xX])\]\s+(.*)$")
_MD_TABLE_SEP_CELL_RE = re.compile(r"^:?-{1,}:?$")
_SAFE_LINK_PREFIXES = ("http://", "https://", "mailto:", "#")
_GAP_SIZES = {"none": "0px", "small": "var(--sp-3)", "medium": "var(--gap)", "large": "var(--sp-7)"}
_COMPACT_SIDEBAR_KINDS = frozenset(
    {
        "selectbox",
        "multiselect",
        "slider",
        "number_input",
        "text_input",
        "date_input",
        "date_range",
        "toggle",
    }
)
_QUIET_SIDEBAR_KINDS = frozenset({"title", "caption", "divider"})

_EXPORT_EXTRA_CSS = """
@layer palier.components {
  .pal-export-badge {
    display: inline-flex;
    align-items: center;
    gap: 6px;
    padding: 3px 10px;
    border: 1px solid var(--border);
    border-radius: var(--r);
    font-size: 12px;
    color: var(--text-muted);
    background: var(--surface);
  }
  .pal-export-table { display: flex; flex-direction: column; }
  .pal-export-table .pal-table-bar { border-top: 0; border-bottom: 1px solid var(--border); }
  .pal-export-table table { width: 100%; border-collapse: collapse; font-size: 14px; }
  .pal-export-table thead th {
    position: sticky;
    top: 0;
    z-index: 1;
    padding: 0;
    background: var(--table-head-bg, var(--surface));
    color: var(--text-muted);
    font-size: var(--small);
    font-weight: 500;
    border-bottom: 1px solid var(--border-strong);
    text-align: left;
    white-space: nowrap;
  }
  .pal-export-table thead th.number, .pal-export-table tbody td.number {
    text-align: right;
    font-variant-numeric: tabular-nums;
  }
  .pal-export-table thead th button {
    all: unset;
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 6px;
    width: 100%;
    padding: 10px 14px;
    box-sizing: border-box;
    cursor: pointer;
  }
  .pal-export-table thead th.number button { justify-content: flex-end; }
  .pal-export-table thead th button:hover { color: var(--text); }
  .pal-export-table thead th button:focus-visible { outline: 2px solid var(--accent); outline-offset: -2px; }
  .pal-export-table thead th[aria-sort=ascending] button::after { content: "▲"; font-size: 10px; }
  .pal-export-table thead th[aria-sort=descending] button::after { content: "▼"; font-size: 10px; }
  .pal-sr-only {
    position: absolute;
    width: 1px;
    height: 1px;
    padding: 0;
    margin: -1px;
    overflow: hidden;
    clip: rect(0, 0, 0, 0);
    white-space: nowrap;
    border: 0;
  }
  .pal-export-table tbody td {
    padding: var(--sp-1-5) var(--sp-3-5);
    border-bottom: 1px solid var(--border);
    max-width: 340px;
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }
  .pal-export-table tbody tr:hover { background: var(--hover); }
  .pal-export-table .pal-table-empty {
    padding: 20px var(--pad);
    color: var(--text-muted);
    font-size: var(--small);
    text-align: center;
  }
  .plot { overflow-x: auto; }
  .plot svg:not([width]) { width: 100%; height: auto; display: block; min-width: min(100%, 340px); }
  .chart[data-mark=line] .plot .line { vector-effect: non-scaling-stroke; }
  .chart .legend .swatch.reference {
    background: none; width: 15px; height: 0; border-top: 2px dashed var(--c); border-radius: 0; vertical-align: middle;
  }
  .pal-static-widget {
    padding: 8px 12px;
    border: 1px solid var(--border);
    border-radius: var(--r);
    background: var(--surface);
    color: var(--text);
    font-size: var(--small);
    min-height: var(--h);
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 8px;
  }
  .pal-static-chips { display: flex; flex-wrap: wrap; gap: 4px; }
}
""".strip()

_EXPORT_JS = r"""
(() => {
  "use strict";
  const root = document.documentElement;
  const fr = root.lang.split("-")[0] === "fr";
  matchMedia("(prefers-color-scheme: dark)").addEventListener("change", () => {
    if (!root.dataset.theme) document.dispatchEvent(new Event("palier-theme"));
  });
  const themeBtn = document.getElementById("theme");
  if (themeBtn) {
    themeBtn.addEventListener("click", () => {
      const cur = root.dataset.theme;
      const isDark = cur === "dark" || (!cur && window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches);
      root.dataset.theme = isDark ? "light" : "dark";
      document.dispatchEvent(new Event("palier-theme"));
      themeBtn.setAttribute("aria-pressed", String(!isDark));
    });
  }
  const foldBtn = document.getElementById("fold");
  const sidebar = document.getElementById("sidebar");
  if (foldBtn && sidebar) {
    foldBtn.addEventListener("click", () => {
      const closed = sidebar.classList.toggle("closed");
      foldBtn.setAttribute("aria-expanded", String(!closed));
    });
  }
  for (const group of document.querySelectorAll("[data-pal-tabs]")) {
    const buttons = Array.from(group.querySelectorAll(":scope > .tablist > [role='tab']"));
    const panels = Array.from(group.querySelectorAll(":scope > .pal-tab-panels > [role='tabpanel']"));
    const activate = (idx, focusTab) => {
      const clamped = Math.max(0, Math.min(buttons.length - 1, idx));
      buttons.forEach((btn, i) => {
        const on = i === clamped;
        btn.setAttribute("aria-selected", String(on));
        btn.tabIndex = on ? 0 : -1;
        if (on && focusTab) btn.focus();
      });
      panels.forEach((panel, i) => { panel.hidden = i !== clamped; });
    };
    buttons.forEach((btn, i) => {
      btn.addEventListener("click", () => activate(i, false));
      btn.addEventListener("keydown", (ev) => {
        if (ev.key === "ArrowRight") { ev.preventDefault(); activate((i + 1) % buttons.length, true); }
        else if (ev.key === "ArrowLeft") { ev.preventDefault(); activate((i - 1 + buttons.length) % buttons.length, true); }
        else if (ev.key === "Home") { ev.preventDefault(); activate(0, true); }
        else if (ev.key === "End") { ev.preventDefault(); activate(buttons.length - 1, true); }
      });
    });
  }
  for (const wrap of document.querySelectorAll(".pal-export-table")) {
    const dataEl = wrap.querySelector("script.pal-table-data");
    const tbody = wrap.querySelector("tbody");
    const countEl = wrap.querySelector("[data-table-count]");
    const searchEl = wrap.querySelector(".table-search");
    const sortButtons = Array.from(wrap.querySelectorAll("thead th button[data-col]"));
    const sortHeaders = sortButtons.map((b) => b.closest("th"));
    const sortStatus = wrap.querySelector("[data-sort-status]");
    if (!dataEl || !tbody) continue;
    let payload;
    try { payload = JSON.parse(dataEl.textContent || "{}"); } catch (_err) { continue; }
    const cols = Array.isArray(payload.columns) ? payload.columns : [];
    const allRows = Array.isArray(payload.rows) ? payload.rows : [];
    // Sort the raw data, but move the original cells so localised numbers
    // and missing-value markers survive every search and sort.
    const displayed = new Map(allRows.map((row, i) => [row, tbody.rows[i]]));
    const totalRows = typeof payload.total_rows === "number" ? payload.total_rows : allRows.length;
    const truncated = Boolean(payload.truncated);
    let query = "";
    let sortCol = -1;
    let sortDir = 0;
    const render = () => {
      const q = query.trim().toLowerCase();
      let rows = q ? allRows.filter((r) => r.some((v) => v !== null && v !== undefined && String(v).toLowerCase().includes(q))) : allRows.slice();
      if (sortCol >= 0 && sortDir !== 0) {
        const isNum = Boolean(cols[sortCol] && cols[sortCol].numeric);
        rows.sort((a, b) => {
          const av = a[sortCol], bv = b[sortCol];
          if (av === null || av === undefined) return bv === null || bv === undefined ? 0 : 1;
          if (bv === null || bv === undefined) return -1;
          if (isNum && /^(?:u?int|decimal)/.test(cols[sortCol].type)
              && /^[+-]?\d+(?:\.\d+)?$/.test(av) && /^[+-]?\d+(?:\.\d+)?$/.test(bv)) {
            const [aInt, aFrac = ""] = String(av).split(".");
            const [bInt, bFrac = ""] = String(bv).split(".");
            const digits = Math.max(aFrac.length, bFrac.length);
            const left = BigInt(aInt + aFrac.padEnd(digits, "0"));
            const right = BigInt(bInt + bFrac.padEnd(digits, "0"));
            return (left < right ? -1 : left > right ? 1 : 0) * sortDir;
          }
          if (isNum) {
            const number = v => /^[-+]?inf$/i.test(v) ? (String(v)[0] === "-" ? -Infinity : Infinity) : Number(v);
            const x = number(av), y = number(bv);
            if (Number.isNaN(x) || Number.isNaN(y)) return Number.isNaN(x) - Number.isNaN(y);
            return (x < y ? -1 : x > y ? 1 : 0) * sortDir;
          }
          return String(av).localeCompare(String(bv), root.lang, { numeric: true }) * sortDir;
        });
      }
      const frag = document.createDocumentFragment();
      if (!rows.length) {
        const tr = document.createElement("tr");
        const td = document.createElement("td");
        td.colSpan = Math.max(1, cols.length);
        td.className = "pal-table-empty";
        td.textContent = fr ? "Aucune ligne trouvée." : "No matching rows";
        tr.appendChild(td);
        frag.appendChild(tr);
      } else {
        for (const row of rows) frag.appendChild(displayed.get(row));
      }
      tbody.replaceChildren(frag);
      if (countEl) {
        const n = value => value.toLocaleString(root.dataset.numbers || root.lang);
        const noun = fr ? (allRows.length > 1 ? "lignes" : "ligne") : (allRows.length === 1 ? "row" : "rows");
        const prefix = q ? n(rows.length) + " / " : "";
        const count = prefix + n(allRows.length) + " " + noun;
        if (!truncated) countEl.textContent = count;
        else if (fr) countEl.textContent = count + " sur " + n(totalRows) + " · extrait";
        else if (q) countEl.textContent = count + " (of " + n(totalRows) + ")";
        else countEl.textContent = "Showing " + n(allRows.length) + " of " + n(totalRows) + " rows (truncated)";
      }
    };
    if (searchEl) {
      searchEl.addEventListener("input", () => { query = searchEl.value; render(); });
    }
    sortButtons.forEach((btn, idx) => {
      btn.addEventListener("click", () => {
        const colIdx = Number(btn.dataset.col);
        if (sortCol === colIdx) sortDir = sortDir === 1 ? -1 : (sortDir === -1 ? 0 : 1);
        else { sortCol = colIdx; sortDir = 1; }
        sortHeaders.forEach((th) => { if (th) th.setAttribute("aria-sort", "none"); });
        const th = btn.closest("th");
        if (th) {
          if (sortDir === 1) th.setAttribute("aria-sort", "ascending");
          else if (sortDir === -1) th.setAttribute("aria-sort", "descending");
        }
        if (sortStatus) {
          const name = (cols[colIdx] && cols[colIdx].name) || btn.textContent || "";
          if (sortDir === 1) sortStatus.textContent = fr ? `${name} : tri croissant` : `${name}: sorted ascending`;
          else if (sortDir === -1) sortStatus.textContent = fr ? `${name} : tri décroissant` : `${name}: sorted descending`;
          else sortStatus.textContent = fr ? "Tri réinitialisé" : "Sort cleared";
        }
        render();
      });
      btn.addEventListener("keydown", (ev) => {
        if (ev.key === "ArrowRight") { ev.preventDefault(); sortButtons[(idx + 1) % sortButtons.length].focus(); }
        else if (ev.key === "ArrowLeft") { ev.preventDefault(); sortButtons[(idx - 1 + sortButtons.length) % sortButtons.length].focus(); }
        else if (ev.key === "Home") { ev.preventDefault(); sortButtons[0].focus(); }
        else if (ev.key === "End") { ev.preventDefault(); sortButtons[sortButtons.length - 1].focus(); }
      });
    });
  }
})();
""".strip()


class ExportScriptError(RuntimeError):
    """Raised when the target script fails with a runtime error during HTML export."""


def _escape(value: Any) -> str:
    return html.escape("" if value is None else str(value), quote=True)


def _safe_json_for_script(obj: Any) -> str:
    """Serialize JSON safely for embedding inside `<script>` tags (blocks `</script>`, `<!--`, LS/PS)."""
    raw = json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
    return (
        raw.replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def _safe_style_text(css: str) -> str:
    return css.replace("</", "<\\/")


def _web_file(name: str) -> Path:
    installed = Path(__file__).resolve().parent / "web" / name
    if installed.is_file():
        return installed
    return Path(__file__).resolve().parents[2] / "server" / "web" / name


def _chart_scripts(native: bool, plotly: bool) -> str:
    """Inline only trusted installed modules. Props live in separate inert JSON blocks."""
    if not (native or plotly):
        return ""
    scripts = ""
    modules = ["dom.js"]
    if native:
        modules.extend(("layout.js", "analysis.js", "chart_tools.js", "chart.js"))
    if plotly:
        from .ui.extras import _plotly_asset

        # Do not let a figure choose executable code by URL, asset id or file name.
        js = _plotly_asset()[1].decode().replace("\r\n", "\n").replace("\r", "\n")
        js = re.sub(r"</script", r"<\\/script", js, flags=re.IGNORECASE)
        scripts += f"<script>\n{js}\n</script>\n"
        modules.append("plot_adapter.js")
    # These small ES modules use named one-line imports, with no external
    # dependencies. The snapshot runs their exports in one private module scope.
    bundle = "\n".join(
        re.sub(r"^import \{[^\n]*\} from [^\n]+;\n", "", _web_file(name).read_text(encoding="utf-8"), flags=re.MULTILINE)
        for name in modules
    )
    if native:
        bundle += """
for (const json of document.querySelectorAll("script[data-native-chart]")) {
  const snapshot = json.parentNode;
  const props = JSON.parse(json.textContent);
  const view = chart({...props, selection_mode:null, snapshot:true}, {});
  view.node.style.cssText = snapshot.style.cssText;
  snapshot.replaceWith(view.node);
}
"""
    if plotly:
        bundle += """
for (const json of document.querySelectorAll("script[data-plotly-figure]")) {
  const node = json.parentNode, props = JSON.parse(json.textContent);
  json.remove();
  plotAdapter(node).update(props);
}
"""
    return scripts + f'<script type="module">\n{bundle}\n</script>\n'


def _load_base_css() -> str:
    style_path = _web_file("style.css")
    if not style_path.is_file():
        return ""
    raw = style_path.read_text(encoding="utf-8")
    # Keep the same metrics without network requests or machine-specific fonts.
    for name in ("geist.woff2", "geist-mono.woff2"):
        encoded = base64.b64encode(_web_file(f"fonts/{name}").read_bytes()).decode("ascii")
        raw = raw.replace(f'url("/fonts/{name}")', f'url("data:font/woff2;base64,{encoded}")')
    license_text = _web_file("fonts/OFL.txt").read_text(encoding="utf-8").replace("*/", "* /")
    return f"/* {license_text} */\n{raw.strip()}"


def _render_theme_css(page_cfg: dict[str, Any]) -> str:
    blocks: list[str] = []
    design = page_cfg.get("design_theme")
    if isinstance(design, dict):
        tokens = design.get("tokens")
        dark_tokens = design.get("dark_tokens")
        extra_css = design.get("css")
        layer_parts: list[str] = []
        if isinstance(tokens, dict) and tokens:
            decls = "; ".join(
                f"{k}: {v}"
                for k, v in tokens.items()
                if isinstance(k, str) and k.startswith("--pal-") and isinstance(v, str)
            )
            if decls:
                layer_parts.append(f":root {{ {decls}; }}")
        if isinstance(dark_tokens, dict) and dark_tokens:
            dark_decls = "; ".join(
                f"{k}: {v}"
                for k, v in dark_tokens.items()
                if isinstance(k, str) and k.startswith("--pal-") and isinstance(v, str)
            )
            if dark_decls:
                layer_parts.append(f':root[data-theme="dark"] {{ {dark_decls}; }}')
                layer_parts.append(
                    f'@media (prefers-color-scheme: dark) {{ :root:not([data-theme="light"]) {{ {dark_decls}; }} }}'
                )
        if isinstance(extra_css, str) and extra_css.strip():
            layer_parts.append(extra_css.strip())
        if layer_parts:
            blocks.append("@layer palier.theme {\n" + "\n".join(layer_parts) + "\n}")
    return "\n".join(blocks)


def _relative_destination(href: str) -> bool:
    # Live resolves these against the app. A file: report has no such base;
    # never turn a relative target into a local file link.
    return re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*:", href) is None


def _warn_markdown(warnings: list[str], degraded: list[str], element_id: str) -> None:
    suffix = f" ({element_id})" if element_id else ""
    for kind in dict.fromkeys(degraded):
        warnings.append(f"Markdown {kind} omitted from offline export{suffix}.")


def _scan_md_dest(text: str, open_paren: int) -> int:
    """Scan a link/image destination starting at '(' in O(n) with single-level balanced parens."""
    n = len(text)
    if open_paren >= n or text[open_paren] != "(":
        return -1
    i = open_paren + 1
    inner = 0
    while i < n:
        ch = text[i]
        if ch.isspace():
            return -1
        if ch == "(":
            if inner > 0:
                return -1
            inner = 1
        elif ch == ")":
            if inner == 0:
                return i if i > open_paren + 1 else -1
            inner = 0
        i += 1
    return -1


def _is_word_char(ch: str) -> bool:
    return ch.isalnum() or ch == "_"


def _render_inline_md(
    text: str,
    *,
    degraded: list[str] | None = None,
    _depth: int = 0,
) -> str:
    if _depth >= 12:
        return _escape(text)
    out: list[str] = []
    n = len(text)
    i = 0
    plain_start = 0
    no_close: set[str] = set()

    def find_close(delim: str, start: int) -> int:
        if delim in no_close:
            return -1
        pos = text.find(delim, start)
        if pos < 0:
            no_close.add(delim)
        return pos

    def flush(end: int) -> None:
        if end > plain_start:
            out.append(_escape(text[plain_start:end]))

    while i < n:
        ch = text[i]
        if ch == "`":
            end = find_close("`", i + 1)
            if end > i + 1:
                flush(i)
                out.append(f"<code>{_escape(text[i + 1 : end])}</code>")
                i = plain_start = end + 1
                continue
        elif ch == "*":
            if i + 1 < n and text[i + 1] == "*":
                end = find_close("**", i + 2)
                if end > i + 2 and "*" not in text[i + 2 : end]:
                    flush(i)
                    inner = _render_inline_md(text[i + 2 : end], degraded=degraded, _depth=_depth + 1)
                    out.append(f"<strong>{inner}</strong>")
                    i = plain_start = end + 2
                    continue
            if i + 1 < n and text[i + 1] != "*" and not text[i + 1].isspace():
                end = find_close("*", i + 1)
                if end > i + 1:
                    flush(i)
                    inner = _render_inline_md(text[i + 1 : end], degraded=degraded, _depth=_depth + 1)
                    out.append(f"<em>{inner}</em>")
                    i = plain_start = end + 1
                    continue
        elif ch == "_":
            if i == 0 or not _is_word_char(text[i - 1]):
                if i + 1 < n and text[i + 1] == "_" and i + 2 < n and text[i + 2] != "_" and not text[i + 2].isspace():
                    end = find_close("__", i + 2)
                    if end > i + 2 and "_" not in text[i + 2 : end] and (end + 2 == n or not _is_word_char(text[end + 2])):
                        flush(i)
                        inner = _render_inline_md(text[i + 2 : end], degraded=degraded, _depth=_depth + 1)
                        out.append(f"<strong>{inner}</strong>")
                        i = plain_start = end + 2
                        continue
                if i + 1 < n and text[i + 1] != "_" and not text[i + 1].isspace():
                    end = find_close("_", i + 1)
                    if end > i + 1 and (end + 1 == n or not _is_word_char(text[end + 1])):
                        flush(i)
                        inner = _render_inline_md(text[i + 1 : end], degraded=degraded, _depth=_depth + 1)
                        out.append(f"<em>{inner}</em>")
                        i = plain_start = end + 1
                        continue
        elif ch == "~" and i + 1 < n and text[i + 1] == "~":
            end = find_close("~~", i + 2)
            if end > i + 2 and "~" not in text[i + 2 : end]:
                flush(i)
                inner = _render_inline_md(text[i + 2 : end], degraded=degraded, _depth=_depth + 1)
                out.append(f"<del>{inner}</del>")
                i = plain_start = end + 2
                continue
        elif ch == "!" and i + 1 < n and text[i + 1] == "[":
            close_b = find_close("]", i + 2)
            if close_b >= i + 2 and close_b + 1 < n and text[close_b + 1] == "(":
                close_p = _scan_md_dest(text, close_b + 1)
                if close_p > 0:
                    flush(i)
                    alt = text[i + 2 : close_b]
                    href = text[close_b + 2 : close_p].strip()
                    if degraded is not None and (
                        _relative_destination(href) or href.lower().startswith(("http:", "https:"))
                    ):
                        degraded.append("image")
                    out.append(_escape(alt))
                    i = plain_start = close_p + 1
                    continue
        elif ch == "[":
            close_b = find_close("]", i + 1)
            if close_b > i + 1 and close_b + 1 < n and text[close_b + 1] == "(":
                close_p = _scan_md_dest(text, close_b + 1)
                if close_p > 0:
                    flush(i)
                    label = text[i + 1 : close_b]
                    href = text[close_b + 2 : close_p].strip()
                    if href.lower().startswith(_SAFE_LINK_PREFIXES):
                        if href.startswith("#"):
                            out.append(f'<a href="{_escape(href)}">{_escape(label)}</a>')
                        else:
                            out.append(f'<a href="{_escape(href)}" rel="noreferrer">{_escape(label)}</a>')
                    else:
                        if degraded is not None and _relative_destination(href):
                            degraded.append("relative link")
                        out.append(_escape(label))
                    i = plain_start = close_p + 1
                    continue
        elif ch == ":":
            cm = _MD_COLOR_START_RE.match(text, i)
            if cm:
                close_b = find_close("]", cm.end())
                if close_b > cm.end():
                    flush(i)
                    cname, is_bg, body = cm.group(1), bool(cm.group(2)), text[cm.end() : close_b]
                    inner = _render_inline_md(body, degraded=degraded, _depth=_depth + 1)
                    if cname == "rainbow":
                        cls = "md-badge md-rainbow-bg" if is_bg else "md-rainbow"
                        out.append(f'<span class="{cls}">{inner}</span>')
                    elif is_bg:
                        style = f"background:{_MD_BG_COLORS[cname]};color:{_MD_COLORS[cname]};padding:0 4px;border-radius:4px"
                        out.append(f'<span class="md-badge" style="{style}">{inner}</span>')
                    else:
                        out.append(f'<span class="md-color" style="color:{_MD_COLORS[cname]}">{inner}</span>')
                    i = plain_start = close_b + 1
                    continue
            sm = _MD_SHORTCODE_RE.match(text, i)
            if sm:
                flush(i)
                token = sm.group(0)
                out.append(_escape(_MD_SHORTCODES.get(token[1:-1], token)))
                i = plain_start = sm.end()
                continue
        elif ch == "$" and i + 1 < n and not text[i + 1].isspace():
            end = find_close("$", i + 1)
            if end > i + 1 and "\n" not in text[i + 1 : end] and not text[end - 1].isspace():
                flush(i)
                out.append(f'<span class="md-math">{_escape(text[i + 1 : end])}</span>')
                i = plain_start = end + 1
                continue
        i += 1
    flush(n)
    return "".join(out)


def _split_md_table_row(line: str) -> list[str]:
    trimmed = line.strip().removeprefix("|").removesuffix("|")
    return [cell.strip() for cell in trimmed.split("|")]


def _is_md_table_sep(line: str) -> bool:
    cells = _split_md_table_row(line)
    return len(cells) >= 1 and all(_MD_TABLE_SEP_CELL_RE.match(cell) for cell in cells)


def _md_col_align(cell: str) -> str | None:
    if cell.startswith(":") and cell.endswith(":"):
        return "center"
    if cell.endswith(":"):
        return "right"
    return None


def _render_markdown(
    body: str,
    *,
    french: bool = False,
    warnings: list[str] | None = None,
    element_id: str = "",
) -> str:
    lines = str(body or "").splitlines()
    out: list[str] = []
    degraded: list[str] = []

    def render_inline(text: str) -> str:
        return _render_inline_md(text, degraded=degraded)

    i = 0
    total = len(lines)
    while i < total:
        line = lines[i]
        stripped = line.strip()
        heading = _MD_HEADING_RE.match(line)
        if not stripped:
            i += 1
        elif line.startswith("```"):
            end = next((j for j in range(i + 1, total) if lines[j].startswith("```")), -1)
            stop = total if end < 0 else end
            code_body = _escape("\n".join(lines[i + 1 : stop]))
            out.append(f"<pre><code>{code_body}</code></pre>")
            i = stop + 1
        elif heading:
            level = min(6, len(heading.group(1)))
            out.append(f"<h{level}>{render_inline(heading.group(2))}</h{level}>")
            i += 1
        elif _MD_HR_RE.match(stripped):
            out.append("<hr>")
            i += 1
        elif "|" in line and i + 1 < total and _is_md_table_sep(lines[i + 1]):
            headers = _split_md_table_row(line)
            aligns = [_md_col_align(cell) for cell in _split_md_table_row(lines[i + 1])]
            th_html = []
            for idx, header in enumerate(headers):
                align = aligns[idx] if idx < len(aligns) else None
                style = f' style="text-align:{align}"' if align else ""
                th_html.append(f'<th scope="col"{style}>{render_inline(header)}</th>')
            i += 2
            tr_html: list[str] = []
            while i < total and lines[i].strip() and "|" in lines[i]:
                cells = _split_md_table_row(lines[i])
                td_html = []
                for idx in range(len(headers)):
                    align = aligns[idx] if idx < len(aligns) else None
                    style = f' style="text-align:{align}"' if align else ""
                    cell_text = cells[idx] if idx < len(cells) else ""
                    td_html.append(f"<td{style}>{render_inline(cell_text)}</td>")
                tr_html.append(f"<tr>{''.join(td_html)}</tr>")
                i += 1
            out.append(
                f'<table class="md-table"><thead><tr>{"".join(th_html)}</tr></thead>'
                f'<tbody>{"".join(tr_html)}</tbody></table>'
            )
        elif item := _MD_ITEM_RE.match(line):
            is_ordered = item[1] is not None
            start_num = int(item[1]) if item[1] else None
            tag = "ol" if is_ordered else "ul"
            start_attr = f' start="{start_num}"' if start_num and start_num != 1 else ""
            items_html: list[str] = []
            while (
                i < total
                and (item := _MD_ITEM_RE.match(lines[i]))
                and (item[1] is not None) == is_ordered
            ):
                item_text = _MD_ITEM_RE.sub("", lines[i], count=1)
                task = _MD_TASK_RE.match(item_text)
                if task:
                    done = task.group(1).lower() == "x"
                    chk = " checked" if done else ""
                    aria = ("Terminé" if french else "Done") if done else ("À faire" if french else "To do")
                    items_html.append(
                        f'<li class="md-task"><input type="checkbox"{chk} disabled aria-label="{aria}"> '
                        f"{render_inline(task.group(2))}</li>"
                    )
                else:
                    items_html.append(f"<li>{render_inline(item_text)}</li>")
                i += 1
            out.append(f"<{tag}{start_attr}>{''.join(items_html)}</{tag}>")
        else:
            quote = line.startswith(">")
            block: list[str] = []
            while (
                i < total
                and lines[i].strip()
                and lines[i].startswith(">") == quote
                and not _MD_ITEM_RE.match(lines[i])
                and not lines[i].startswith("```")
                and not _MD_HEADING_RE.match(lines[i])
                and not _MD_HR_RE.match(lines[i].strip())
                and not ("|" in lines[i] and i + 1 < total and _is_md_table_sep(lines[i + 1]))
            ):
                block.append(re.sub(r"^>\s?", "", lines[i]) if quote else lines[i])
                i += 1
            tag = "blockquote" if quote else "p"
            joined = "\n".join(block)
            out.append(f"<{tag}>{render_inline(joined)}</{tag}>")

    if warnings is not None and degraded:
        _warn_markdown(warnings, degraded, element_id)
    return "".join(out) or "<p></p>"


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
            if isinstance(col, dict):
                label = col.get("label") or col.get("name")
                if isinstance(label, str) and label:
                    label_by_idx[i] = label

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
    if not numbers or not props.get("number_kind") or text == "—":
        return text
    kind = props["number_kind"]
    if kind == "EUR" and text.endswith(" €"):
        raw = text[:-2].replace(" ", "").replace(",", ".")
        return _display_cell(raw, True, False, numbers) + "\u00a0€"
    if kind == "USD" and text.startswith("$"):
        return "$" + _display_cell(text[1:], True, False, numbers)
    if kind == "GBP" and text.startswith("£"):
        return "£" + _display_cell(text[1:], True, False, numbers)
    if kind == "percent" and text.endswith("%"):
        return _display_cell(text[:-1], True, False, numbers) + "%"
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
    elif props.get("type") == "password":
        body = "<span>••••••••</span>"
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
    assets_ipc: dict[str, tuple[bytes, str]] = {}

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
        elif kind == "asset":
            ref = op.get("ref")
            blob = op.get("blob")
            mime = str(op.get("mime") or "application/octet-stream")
            if isinstance(ref, str) and isinstance(blob, (bytes, bytearray, memoryview)):
                assets_ipc[ref] = (bytes(blob), mime)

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

        if kind == "code":
            lang = str(props.get("language") or "").strip()
            head = f'<div class="pal-code-head"><span class="pal-code-lang">{_escape(lang)}</span></div>' if lang else ""
            return wrap_span(f'<div class="pal-code">{head}<pre><code>{_escape(props.get("body", ""))}</code></pre></div>')

        if kind == "progress":
            val = props.get("value")
            lbl = str(props.get("label") or "")
            pct = f"{round(float(val) * 100)}%" if isinstance(val, (int, float)) else ""
            head = (
                f'<div class="pal-progress-head"><span>{_escape(lbl)}</span>'
                f'<span class="pal-progress-pct">{_escape(pct)}</span></div>'
                if (lbl or pct)
                else ""
            )
            val_attr = f' value="{float(val):.6g}"' if isinstance(val, (int, float)) else ""
            aria = f' aria-label="{_escape(lbl)}"' if lbl else ""
            return wrap_span(f'<div class="pal-progress">{head}<progress max="1"{val_attr}{aria}></progress></div>')

        if kind == "image":
            alt = _escape(props.get("alt") or "")
            cap = props.get("caption")
            cap_html = f"<figcaption>{inline(str(cap))}</figcaption>" if cap else ""
            width = props.get("width")
            w_attr = f' style="max-width:{int(width)}px"' if isinstance(width, int) and width > 0 else ""
            ref = props.get("ref")
            if isinstance(ref, str) and ref in assets_ipc:
                raw_blob, mime = assets_ipc[ref]
                b64 = base64.b64encode(raw_blob).decode("ascii")
                return wrap_span(f'<figure class="pal-image"><img src="data:{_escape(mime)};base64,{b64}" alt="{alt}"{w_attr}>{cap_html}</figure>')
            warnings.append(f"External image {eid} is omitted from the offline HTML snapshot.")
            note = "Image externe omise dans l’export hors ligne." if french else "External image omitted in offline export."
            return wrap_span(f'<figure class="pal-image"><div class="pal-static-widget"><span class="muted">{note}</span></div>{cap_html}</figure>')

        if kind == "expander":
            label = inline(str(props.get("label") or ""))
            open_attr = " open" if props.get("expanded") else ""
            inner = "".join(render_element(k) for k in kids)
            return wrap_span(f'<details class="expander pal-expander"{open_attr}><summary><span>{label}</span></summary><div class="stack">{inner}</div></details>')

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

        if kind in ("table_download", "download_button"):
            # There is no live Rust cursor or server asset endpoint in an offline snapshot.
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
