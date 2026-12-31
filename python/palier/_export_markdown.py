"""Offline Markdown renderer for standalone HTML exports."""

from __future__ import annotations

import re
from typing import Any

from ._export_assets import _escape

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
_MD_INLINE_RE = re.compile(
    r"(`[^`]+`)"
    r"|(\*\*[^*]+\*\*)"
    r"|((?<!\w)__[^_\s][^_]*?__(?!\w))"
    r"|(~~[^~]+~~)"
    r"|(\*[^*\s][^*]*?\*)"
    r"|((?<!\w)_[^_\s][^_]*?_(?!\w))"
    r"|(!\[[^\]]*\]\((?:\([^)\s]*\)|[^()\s])+\))"
    r"|(\[[^\]]+\]\((?:\([^)\s]*\)|[^()\s])+\))"
    r"|(:(?:red|orange|yellow|green|blue|violet|gray|grey|primary|rainbow)(?:-background)?\[[^\]]+\])"
    r"|(\$(?!\s)[^$\n]+?(?<!\s)\$)"
    r"|(:[a-z0-9_+-]+:)"
)
_MD_IMG_RE = re.compile(r"^!\[([^\]]*)\]\((.+)\)$")
_MD_LINK_RE = re.compile(r"^\[([^\]]+)\]\((.+)\)$")
_MD_COLOR_RE = re.compile(r"^:([a-z]+)(-background)?\[([^\]]+)\]$")
_MD_HEADING_RE = re.compile(r"^(#{1,6})\s+(.*)$")
_MD_HR_RE = re.compile(r"^(-{3,}|\*{3,})$")
_MD_ITEM_RE = re.compile(r"^\s*(?:[-*]|([0-9]{1,9})\.)\s+")
_MD_TASK_RE = re.compile(r"^\[([ xX])\]\s+(.*)$")
_MD_TABLE_SEP_CELL_RE = re.compile(r"^:?-{1,}:?$")
_SAFE_LINK_PREFIXES = ("http://", "https://", "mailto:", "#")

def _relative_destination(href: str) -> bool:
    # Live resolves these against the app. A file: report has no such base;
    # never turn a relative target into a local file link.
    return re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*:", href) is None


def _warn_markdown(warnings: list[str], degraded: list[str], element_id: str) -> None:
    suffix = f" ({element_id})" if element_id else ""
    for kind in dict.fromkeys(degraded):
        warnings.append(f"Markdown {kind} omitted from offline export{suffix}.")


def _render_inline_md(
    text: str,
    *,
    degraded: list[str] | None = None,
    _depth: int = 0,
) -> str:
    if _depth >= 12:
        return _escape(text)
    out: list[str] = []
    last = 0
    for match in _MD_INLINE_RE.finditer(text):
        if match.start() > last:
            out.append(_escape(text[last : match.start()]))
        token = match.group(0)
        if match.group(1):
            out.append(f"<code>{_escape(token[1:-1])}</code>")
        elif match.group(2) or match.group(3):
            inner = _render_inline_md(token[2:-2], degraded=degraded, _depth=_depth + 1)
            out.append(f"<strong>{inner}</strong>")
        elif match.group(4):
            inner = _render_inline_md(token[2:-2], degraded=degraded, _depth=_depth + 1)
            out.append(f"<del>{inner}</del>")
        elif match.group(5) or match.group(6):
            inner = _render_inline_md(token[1:-1], degraded=degraded, _depth=_depth + 1)
            out.append(f"<em>{inner}</em>")
        elif match.group(7):
            img = _MD_IMG_RE.match(token)
            if img:
                alt, href = img.group(1), img.group(2).strip()
                if degraded is not None and (
                    _relative_destination(href) or href.lower().startswith(("http:", "https:"))
                ):
                    degraded.append("image")
                out.append(_escape(alt))
            else:
                out.append(_escape(token))
        elif match.group(8):
            link = _MD_LINK_RE.match(token)
            if link:
                label, href = link.group(1), link.group(2).strip()
                if href.lower().startswith(_SAFE_LINK_PREFIXES):
                    if href.startswith("#"):
                        out.append(f'<a href="{_escape(href)}">{_escape(label)}</a>')
                    else:
                        out.append(f'<a href="{_escape(href)}" rel="noreferrer">{_escape(label)}</a>')
                else:
                    if degraded is not None and _relative_destination(href):
                        degraded.append("relative link")
                    out.append(_escape(label))
            else:
                out.append(_escape(token))
        elif match.group(9):
            color = _MD_COLOR_RE.match(token)
            if color:
                cname, is_bg, body = color.group(1), bool(color.group(2)), color.group(3)
                inner = _render_inline_md(body, degraded=degraded, _depth=_depth + 1)
                if cname == "rainbow":
                    cls = "md-badge md-rainbow-bg" if is_bg else "md-rainbow"
                    out.append(f'<span class="{cls}">{inner}</span>')
                elif is_bg:
                    style = f"background:{_MD_BG_COLORS[cname]};color:{_MD_COLORS[cname]};padding:0 4px;border-radius:4px"
                    out.append(f'<span class="md-badge" style="{style}">{inner}</span>')
                else:
                    out.append(f'<span class="md-color" style="color:{_MD_COLORS[cname]}">{inner}</span>')
            else:
                out.append(_escape(token))
        elif match.group(10):
            out.append(f'<span class="md-math">{_escape(token[1:-1])}</span>')
        elif match.group(11):
            out.append(_escape(_MD_SHORTCODES.get(token[1:-1], token)))
        last = match.end()
    if last < len(text):
        out.append(_escape(text[last:]))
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


