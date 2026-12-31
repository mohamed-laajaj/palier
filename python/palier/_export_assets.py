"""Offline HTML export styles, inline runtime scripts, fonts, and safe escaping helpers."""

from __future__ import annotations

import base64
import html
import json
import re
from pathlib import Path
from typing import Any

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


