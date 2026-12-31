"""Bilingual acceptance checks for installed apps and Studio. All projects are disposable."""

from __future__ import annotations

import csv
import json
import math
import os
import re
import shutil
import subprocess
import sys
from collections import defaultdict
from pathlib import Path
from urllib.parse import unquote

from palier.config import load_project
from palier.export import export_script_to_html

try:
    from playwright.sync_api import expect
except ImportError:  # pragma: no cover - Playwright is optional outside browser jobs
    expect = None

from tools.native.browser import client, layout, serve
from tools.native.check_wheel import serve as serve_cli

EXAMPLES = Path(__file__).resolve().parents[2] / "examples/reactive"
SCRIPT = """import palier as p
from decimal import Decimal
p.metric("Total", Decimal("12345.67"), format="EUR", delta="0.00 pts")
p.metric("Exact", Decimal("123456789012345678.1234"), delta="−0,00 %")
p.metric("Source", "12,345.00 CAD", delta="+0.01 pts")
p.table(p.data([{"id":"A", "value":1}, {"id":"B", "value":2}]), row_key="id", key="records")
"""


def check_locale(page, language, *, offline=False):
    fr = language.startswith("fr")
    expect(page.locator("html")).to_have_attribute("lang", language)
    expect(page.locator(".metric-value")).to_have_text(
        [
            "12 345,67 €" if fr else "12,345.67 €",
            "123 456 789 012 345 678,1234" if fr else "123,456,789,012,345,678.1234",
            "12,345.00 CAD",
        ]
    )
    expect(page.locator(".metric .delta")).to_have_text(["0.00 pts", "−0,00 %", "↑ 0.01 pts"])
    expect(page.locator(".metric .delta.neutral")).to_have_count(2)
    search = "Rechercher dans le tableau" if fr else ("Filter table rows" if offline else "Search table")
    field = page.get_by_role("searchbox", name=search)
    field.fill("B")
    counter = page.locator("[data-table-count]" if offline else ".table-count")
    expect(counter).to_have_text("1 / 2 lignes" if fr else "1 / 2 rows")
    field.fill("absent")
    expect(page.locator(".pal-table-empty:visible" if offline else ".table-empty:visible")).to_contain_text(
        "Aucune ligne" if fr else "No match"
    )
    field.fill("")
    expect(counter).to_have_text("2 lignes" if fr else "2 rows")


def locales(browser, folder):
    folder.mkdir()
    script = folder / "app.py"
    html = folder / "snapshot.html"
    config = folder / "palier.toml"
    for project, override, language in (
        ("", "", "en"),
        ("fr-FR", "", "fr-FR"),
        ("fr", "en", "en"),
        ("en", "fr", "fr"),
    ):
        if project:
            config.write_text(f'[ui]\nlocale = "{project}"\n', encoding="utf-8")
        page_call = f'p.page(locale="{override}")\n' if override else ""
        script.write_text(SCRIPT.replace("p.metric", page_call + "p.metric", 1), encoding="utf-8")
        with serve(script) as url, client(browser, url) as page:
            check_locale(page, language)
            page.reload()
            check_locale(page, language)
        export_script_to_html(script, html, strict=True)
        with client(browser, html.as_uri()) as page:
            page.context.set_offline(True)
            check_locale(page, language, offline=True)
    return {"app_locales": ["en", "fr-FR", "fr"], "page_override": True, "reload": True, "offline": True}


def studio(browser, folder):
    folder.mkdir()
    editor = folder / "editor.html"
    subprocess.run([sys.executable, "-m", "palier", "theme", "-o", str(editor)], check=True)
    downloaded = folder / "import.css"
    with client(browser, editor.as_uri()) as page:
        page.context.set_offline(True)
        frame = page.frame_locator("#app")
        expect(frame.locator("h1")).to_have_text("Sales")
        expect(page.locator("html")).to_have_attribute("lang", "en")
        page.locator("#language").select_option("fr")
        expect(frame.locator("h1")).to_have_text("Ventes")
        expect(page.locator("#undo")).to_have_accessible_name("Annuler")
        expect(page.locator("#save")).to_have_text("Télécharger le CSS")
        viewport = page.viewport_size
        for width in (320, 375):
            page.set_viewport_size({"width": width, "height": 640})
            expect(page.locator("#save")).to_be_in_viewport()
            assert page.evaluate("""() => {
                const box = selector => document.querySelector(selector).getBoundingClientRect();
                return document.documentElement.scrollWidth <= innerWidth &&
                    box("#language").left >= box(".wordmark").right + 8 &&
                    box("#save").right <= innerWidth && box("#save").left >= 0;
            }""")
        if viewport:
            page.set_viewport_size(viewport)
        page.locator('[data-example="contrast"]').click()
        page.locator("#name").fill("Blue Lake")
        page.locator("#name").blur()
        page.locator("#undo").click()
        expect(page.locator("#name")).not_to_have_value("Blue Lake")
        page.locator("#redo").click()
        expect(page.locator("#name")).to_have_value("Blue Lake")
        with page.expect_download() as job:
            page.locator("#save").click()
        assert job.value.suggested_filename == "theme.css"
        job.value.save_as(downloaded)
        css = downloaded.read_text(encoding="utf-8")
        assert "Palier-Ligne/1" in css and "Blue Lake" in unquote(css)
        page.locator('[data-example="default"]').click()
        page.locator("#sheet").set_input_files(downloaded)
        expect(page.locator("#name")).to_have_value("Blue Lake")
        page.locator("#language").select_option("en")
        expect(frame.locator("h1")).to_have_text("Sales")
        expect(page.locator("#undo")).to_have_accessible_name("Undo")
        expect(page.locator("#name")).to_have_value("Blue Lake")
        layout(page)

    # Reuse the installed-package harness so both modes exercise the same CLI and CSP.
    cli = Path(sys.executable).with_name("palier.exe" if os.name == "nt" else "palier")
    script = folder / "charts.py"
    code = SCRIPT.encode()
    script.write_bytes(code)
    config = folder / "palier.toml"
    original = b'[ui]\r\nlocale = "fr-FR" # preserve\r\n'
    config.write_bytes(original)
    existing = folder / "theme.css"
    existing.write_bytes(b"/* personal theme */")
    new = folder / "theme-2.css"
    with (
        serve_cli(str(cli), folder, os.environ.copy(), studio=True) as port,
        client(browser, f"http://127.0.0.1:{port}/") as page,
    ):
        expect(page.locator("#language")).to_have_value("fr")
        expect(page.locator("#save")).to_have_text("Enregistrer")
        frame = page.frame_locator("#app")
        expect(frame.locator(".metric-value").first).to_have_text("12 345,67 €")
        page.locator("#sheet").set_input_files(downloaded)
        expect(page.locator("#name")).to_have_value("Blue Lake")
        page.locator("#save").click()
        page.get_by_text("Fichiers du projet", exact=True).click()
        expect(page.locator("#restore")).to_be_visible()
        assert load_project(script).theme == new.name
        assert "Blue Lake" in unquote(new.read_text(encoding="utf-8"))
        assert (
            script.read_bytes() == code
            and existing.read_bytes() == b"/* personal theme */"
        )
        page.goto(f"http://127.0.0.1:{port}/?lang=en")
        expect(page.locator("#language")).to_have_value("en")
        expect(page.locator("#name")).to_have_value("Blue Lake")
        page.locator("#language").select_option("en")
        page.get_by_text("Project files", exact=True).click()
        expect(page.locator("#restore")).to_have_text("Restore original theme")
        page.locator("#restore").click()
        expect(page.locator("#restore")).to_be_hidden()
        assert config.read_bytes() == original and not new.exists()
    return {
        "offline": True,
        "import": True,
        "save": True,
        "restore": True,
        "languages": ["en", "fr"],
    }


_PATH_SEGMENT_RE = re.compile(r"[ML]\s*(-?\d+(?:\.\d+)?),(-?\d+(?:\.\d+)?)")


def retail_ground_truth(csv_path: Path, *, month: str = "November", city: str = "Lyon") -> dict:
    """Compute independent CSV ground truth for examples/reactive/retail.py."""
    with csv_path.open(encoding="utf-8", newline="") as handle:
        rows = [row for row in csv.DictReader(handle) if row["month"] == month]
    if not rows:
        raise ValueError(f"No rows for month={month!r} in {csv_path}")
    revenue = sum(float(row["revenue"]) for row in rows)
    orders = sum(int(row["orders"]) for row in rows)
    items = sum(int(row["items"]) for row in rows)
    by_day: dict[int, float] = defaultdict(float)
    city_by_day: dict[int, float] = defaultdict(float)
    city_rows = 0
    for row in rows:
        day = int(row["day"])
        amount = float(row["revenue"])
        by_day[day] += amount
        if row["city"] == city:
            city_rows += 1
            city_by_day[day] += amount
    daily_x = sorted(by_day)
    daily_revenue = [round(by_day[day], 6) for day in daily_x]
    city_daily_revenue = [round(city_by_day.get(day, 0.0), 6) for day in daily_x]
    avg = revenue / orders if orders else 0.0
    return {
        "month": month,
        "city": city,
        "total_rows": len(rows),
        "city_rows": city_rows,
        "metrics": [f"{revenue:,.2f} €", f"{orders:,}", f"{items:,}", f"{avg:,.2f} €"],
        "daily_x": daily_x,
        "daily_revenue": daily_revenue,
        "city_daily_revenue": city_daily_revenue,
    }


def parse_svg_line_path(d: str) -> list[tuple[float, float]]:
    """Parse the single continuous M/L path expected for all 30 days of retail data."""
    if not isinstance(d, str) or not d.strip():
        raise ValueError("Empty SVG line path")
    compact = re.sub(r"\s+", "", d)
    points: list[tuple[float, float]] = []
    pos = 0
    for match in _PATH_SEGMENT_RE.finditer(compact):
        if match.start() != pos:
            raise ValueError(f"Unexpected SVG path command near {compact[pos:pos + 16]!r}")
        if compact[pos] != ("L" if points else "M"):
            raise ValueError(f"Expected a continuous daily curve, found {compact[pos]!r} at {pos}")
        x, y = float(match.group(1)), float(match.group(2))
        if not (math.isfinite(x) and math.isfinite(y)):
            raise ValueError(f"Non-finite SVG coordinate in {d!r}")
        points.append((x, y))
        pos = match.end()
    if pos != len(compact) or not points:
        raise ValueError(f"Unparsed trailing SVG path data: {compact[pos:]!r}")
    return points


def parse_formatted_number(text: str) -> float:
    """Parse a locale-formatted chart tick or table number into a float."""
    cleaned = text.strip().replace("\u2212", "-")
    for token in ("€", "$", "£", "\u00a0", "\u202f", " "):
        cleaned = cleaned.replace(token, "")
    scale = 1.0
    if cleaned.endswith(("K", "k")):
        scale, cleaned = 1e3, cleaned[:-1]
    elif cleaned.endswith("M"):
        scale, cleaned = 1e6, cleaned[:-1]
    elif cleaned.endswith("B"):
        scale, cleaned = 1e9, cleaned[:-1]
    if "," in cleaned and "." in cleaned:
        cleaned = cleaned.replace(",", "")
    elif "," in cleaned:
        parts = cleaned.split(",")
        if all(len(p) == 3 for p in parts[1:]):
            cleaned = "".join(parts)
        else:
            cleaned = cleaned.replace(",", ".")
    return float(cleaned) * scale


def decode_svg_series(d: str, y_ticks: list[dict]) -> tuple[list[float], float]:
    """Invert SVG path y-coordinates back to data values using rendered y-axis ticks.

    Returns (decoded_values, value_per_pixel).
    """
    points = parse_svg_line_path(d)
    calibrated: list[tuple[float, float]] = []
    for tick in y_ticks:
        text = tick.get("text")
        y_px = tick.get("y")
        if text is None or y_px is None:
            continue
        calibrated.append((parse_formatted_number(str(text)), float(y_px)))
    if len(calibrated) < 2:
        raise ValueError(f"Need at least two y-axis ticks to decode curve, got {y_ticks!r}")
    calibrated.sort(key=lambda item: item[0])
    low_val, low_y = calibrated[0]
    high_val, high_y = calibrated[-1]
    if high_val <= low_val or low_y <= high_y:
        raise ValueError(f"Invalid y-axis calibration: {calibrated!r}")
    span_val = high_val - low_val
    span_px = low_y - high_y
    for value, y in calibrated:
        if not math.isfinite(y) or abs(low_y - (value - low_val) / span_val * span_px - y) > 0.25:
            raise ValueError(f"Inconsistent daily y-axis: {calibrated!r}")
    decoded = [low_val + (low_y - py) / span_px * span_val for _, py in points]
    return decoded, span_val / span_px


def assert_retail_curve_contract(
    before: dict,
    after: dict,
    *,
    expected_daily: list[float],
    expected_metrics: list[str],
    actual_metrics: list[str],
    expected_days: list[int] | None = None,
    ws_daily_x: list[int] | None = None,
    ws_daily_values: list[float] | None = None,
    ws_post_select_frames: list[dict] | None = None,
    daily_chart_id: str | None = None,
    metric_ids: set[str] | None = None,
    data_table_rows: list[list[str]] | None = None,
) -> None:
    """Verify business data, non-invalidation, and stable geometry without brittle raw-d coupling."""
    if actual_metrics != expected_metrics:
        raise AssertionError(f"KPIs diverged from CSV ground truth: got {actual_metrics!r}, expected {expected_metrics!r}")

    for label_name, state in (("before", before), ("after", after)):
        svg_w = int(state["svg_width"])
        plot_w = int(state["plot_width"])
        if svg_w <= 0 or plot_w <= 0 or svg_w != plot_w:
            raise AssertionError(
                f"Unsettled SVG geometry ({label_name}): svg_width={svg_w}, plot_width={plot_w}"
            )

    if ws_daily_x is not None and expected_days is not None and [int(x) for x in ws_daily_x] != expected_days:
        raise AssertionError(f"Daily chart x-axis mismatch: {ws_daily_x!r} != {expected_days!r}")
    if ws_daily_values is not None and (
        len(ws_daily_values) != len(expected_daily)
        or any(not math.isclose(float(a), b, rel_tol=0, abs_tol=1e-6) for a, b in zip(ws_daily_values, expected_daily))
    ):
        raise AssertionError(
            f"Daily chart server series mismatch: got {ws_daily_values!r}, expected {expected_daily!r}"
        )

    if ws_post_select_frames is not None:
        if any(f.get("op") in ("snapshot", "error") or f.get("kind") == "error" for f in ws_post_select_frames):
            raise AssertionError("Unexpected snapshot or error during local selection")
        if daily_chart_id is not None:
            line_updates = [
                f for f in ws_post_select_frames
                if f.get("op") in ("set", "del") and f.get("id") == daily_chart_id
            ]
            if line_updates:
                raise AssertionError(f"Daily line chart {daily_chart_id} was invalidated on city selection")
        if metric_ids:
            metric_updates = [
                f for f in ws_post_select_frames
                if f.get("op") in ("set", "del") and f.get("id") in metric_ids
            ]
            if metric_updates:
                raise AssertionError(f"KPI metrics were invalidated on city selection: {metric_updates!r}")
        kinds_updated = {f.get("kind") for f in ws_post_select_frames if f.get("op") == "set"}
        if "dataframe" not in kinds_updated or "chart" not in kinds_updated:
            raise AssertionError(f"Expected bar chart and dataframe updates on city selection, got {kinds_updated!r}")

    if data_table_rows is not None:
        if len(data_table_rows) != len(expected_daily):
            raise AssertionError(
                f"Chart data table row count mismatch: {len(data_table_rows)} != {len(expected_daily)}"
            )
        days = expected_days if expected_days is not None else list(range(1, len(expected_daily) + 1))
        for idx, (row, exp_day, exp_val) in enumerate(zip(data_table_rows, days, expected_daily)):
            if len(row) < 2:
                raise AssertionError(f"Malformed chart data table row {idx}: {row!r}")
            got_day = round(parse_formatted_number(row[0]))
            got_val = parse_formatted_number(row[1])
            if got_day != exp_day or abs(got_val - exp_val) > 1e-2:
                raise AssertionError(
                    f"Chart data table diverged at index {idx}: got ({got_day}, {got_val}), expected ({exp_day}, {exp_val})"
                )

    before_pts = parse_svg_line_path(before["d"])
    after_pts = parse_svg_line_path(after["d"])
    if len(before_pts) != len(expected_daily) or len(after_pts) != len(expected_daily):
        raise AssertionError(
            f"Plotted point count mismatch: before={len(before_pts)}, after={len(after_pts)}, expected={len(expected_daily)}"
        )

    for label_name, state in (("before", before), ("after", after)):
        decoded, val_per_px = decode_svg_series(state["d"], state["y_ticks"])
        # SVG coordinates are rounded to 0.1px in chart.js; allow 0.25px quantization margin.
        tol = max(1.0, val_per_px * 0.25)
        for idx, (got_v, exp_v) in enumerate(zip(decoded, expected_daily)):
            if abs(got_v - exp_v) > tol:
                raise AssertionError(
                    f"Rendered SVG curve ({label_name}) diverged at point {idx}: "
                    f"decoded={got_v:.2f}, expected={exp_v:.2f}, tol={tol:.2f}"
                )

    # Compare normalized horizontal layout and raw y-coordinates (width-invariant).
    def norm_x(pts: list[tuple[float, float]]) -> list[float]:
        lo, hi = pts[0][0], pts[-1][0]
        span = hi - lo
        if span <= 0:
            raise AssertionError(f"Degenerate horizontal SVG span: {lo}..{hi}")
        return [(x - lo) / span for x, _ in pts]

    for idx, (xb, xa, (_, yb), (_, ya)) in enumerate(zip(norm_x(before_pts), norm_x(after_pts), before_pts, after_pts)):
        if abs(xb - xa) > 1e-2:
            raise AssertionError(f"Normalized x-coordinate shifted at point {idx}: {xb:.4f} vs {xa:.4f}")
        if abs(yb - ya) > 0.15:
            raise AssertionError(f"Rendered y-coordinate shifted at point {idx}: {yb:.2f} vs {ya:.2f}")

    # At identical stabilized SVG width and viewBox, the exact geometry must remain unchanged.
    if (
        int(before["svg_width"]) == int(after["svg_width"])
        and before.get("view_box") == after.get("view_box")
        and after_pts != before_pts
    ):
        raise AssertionError(
            f"SVG path drifted at identical width ({before['svg_width']}px): {after['d']!r} != {before['d']!r}"
        )


def _wait_stable_line(page, *, chart_selector: str = '.chart[data-mark="line"]') -> dict:
    """Wait until fonts, sibling layout marks, and SVG width match plot.clientWidth stably."""
    page.wait_for_function(
        """sel => {
            if (document.fonts.status !== 'loaded') return false;
            const fig = document.querySelector(sel);
            if (!fig) return false;
            const analysis = fig.closest('.pal-analysis');
            if (analysis && [...analysis.querySelectorAll(':scope > .chart')].some(c => !c.dataset.mark)) {
                return false;
            }
            const svg = fig.querySelector('svg');
            const plot = fig.querySelector('.plot');
            const path = fig.querySelector('path.line');
            const ticks = fig.querySelectorAll('.grid-layer g');
            if (!svg || !plot || !path || ticks.length < 2) return false;
            const svgW = Number(svg.getAttribute('width'));
            return svgW > 0 && plot.clientWidth > 0 && svgW === plot.clientWidth && Boolean(path.getAttribute('d'));
        }""",
        arg=chart_selector,
    )
    return page.locator(chart_selector).first.evaluate(
        """async fig => {
            await document.fonts.ready;
            const snapshot = () => {
                const svg = fig.querySelector('svg');
                const plot = fig.querySelector('.plot');
                const path = fig.querySelector('path.line');
                const y_ticks = [...fig.querySelectorAll('.grid-layer g')].map(g => ({
                    text: g.querySelector('text')?.textContent ?? '',
                    y: Number(g.querySelector('line')?.getAttribute('y1')),
                }));
                return {
                    d: path?.getAttribute('d') ?? '',
                    svg_width: Number(svg?.getAttribute('width') ?? 0),
                    plot_width: plot?.clientWidth ?? 0,
                    view_box: svg?.getAttribute('viewBox') ?? '',
                    y_ticks,
                };
            };
            let prev = snapshot();
            let stable = 0;
            for (let i = 0; i < 24; i++) {
                await new Promise(resolve => requestAnimationFrame(resolve));
                const cur = snapshot();
                const settled = cur.svg_width > 0 && cur.svg_width === cur.plot_width
                    && cur.d === prev.d && cur.svg_width === prev.svg_width;
                stable = settled ? stable + 1 : 0;
                prev = cur;
                if (stable >= 2) return cur;
            }
            throw new Error("Retail chart geometry never settled");
        }"""
    )


def _read_chart_data_table(page, *, chart_selector: str = '.chart[data-mark="line"]') -> list[list[str]]:
    """Toggle a chart's built-in accessible Data view, read its rows, and switch back."""
    fig = page.locator(chart_selector).first
    toggle = fig.locator(".chart-bar button.quiet")
    toggle.click()
    rows = fig.locator(".chart-data tbody tr")
    expect(rows.first).to_be_visible()
    values = rows.evaluate_all(
        "trs => trs.map(tr => [...tr.querySelectorAll('th,td')].map(el => el.textContent.trim()))"
    )
    toggle.click()
    expect(fig.locator("svg path.line")).to_be_visible()
    return values


def examples(browser, folder):
    """Focus on the interactions a static mount or an aggregate check cannot see."""
    folder.mkdir()
    for path in EXAMPLES.iterdir():
        if path.suffix in (".py", ".csv"):
            shutil.copyfile(path, folder / path.name)
    config = folder / "palier.toml"
    truth = retail_ground_truth(folder / "retail.csv")
    ws_events: list[dict] = []

    def record_frame(raw):
        if isinstance(raw, str):
            ws_events.append(json.loads(raw))

    with serve(folder / "retail.py") as url, client(browser, url, on_frame=record_frame) as page:
        grid = page.locator(".scroller")
        expect(grid).to_have_attribute("aria-rowcount", str(truth["total_rows"] + 1))
        expect(page.locator(".rows .cell").first).to_be_visible()
        initial_elements: dict[str, dict] = {}
        for event in ws_events:
            if event.get("op") == "snapshot":
                initial_elements = {item["id"]: item for item in event.get("elements", [])}
            elif event.get("op") == "set" and "id" in event:
                initial_elements[event["id"]] = event
        daily_charts = [
            item for item in initial_elements.values()
            if item.get("kind") == "chart" and item.get("props", {}).get("mark") == "line"
        ]
        assert len(daily_charts) == 1, f"Expected one daily line chart, got {len(daily_charts)}"
        daily_chart = daily_charts[0]
        daily_chart_id = daily_chart["id"]
        metric_ids = {item["id"] for item in initial_elements.values() if item.get("kind") == "metric"}
        assert len(metric_ids) == len(truth["metrics"])

        before_metrics = page.locator(".metric-value").all_text_contents()
        # The wire uses an ordinary space. The DOM keeps the unit with its value.
        displayed = [value.replace(" €", "\u00a0€") for value in truth["metrics"]]
        assert before_metrics == displayed
        before_line = _wait_stable_line(page)

        event_cursor = len(ws_events)
        city = page.locator(".chart .axis-layer").get_by_text("Lyon", exact=True).first
        city.hover()
        expect(page.locator(".pal-table.pal-impact")).to_have_count(1)
        expect(page.locator(".metric.pal-impact, .chart.pal-impact")).to_have_count(0)
        page.locator(".chart-selection").select_option(label="Lyon")
        scope = page.locator(".pal-scope")
        expect(scope).to_contain_text("Lyon")
        expect(grid).to_have_attribute("aria-rowcount", str(truth["city_rows"] + 1))
        expect(page.locator(".rows .row").first).to_contain_text("Lyon")
        visible_rows = page.locator(".rows .row").all_inner_texts()
        assert visible_rows and all("Lyon" in row for row in visible_rows), visible_rows

        after_metrics = page.locator(".metric-value").all_text_contents()
        after_line = _wait_stable_line(page)
        data_rows = _read_chart_data_table(page)
        assert_retail_curve_contract(
            before_line,
            after_line,
            expected_daily=truth["daily_revenue"],
            expected_metrics=displayed,
            actual_metrics=after_metrics,
            expected_days=truth["daily_x"],
            ws_daily_x=daily_chart["props"]["x"],
            ws_daily_values=daily_chart["props"]["series"][0]["values"],
            ws_post_select_frames=ws_events[event_cursor:],
            daily_chart_id=daily_chart_id,
            metric_ids=metric_ids,
            data_table_rows=data_rows,
        )

        # Verify series invariance across layout widths (stacked 768px and wide 1440px).
        for width, height in ((768, 1024), (1440, 920), (1280, 920)):
            page.set_viewport_size({"width": width, "height": height})
            resized_line = _wait_stable_line(page)
            assert_retail_curve_contract(
                before_line,
                resized_line,
                expected_daily=truth["daily_revenue"],
                expected_metrics=displayed,
                actual_metrics=page.locator(".metric-value").all_text_contents(),
            )

        scope.press("Enter")
        expect(grid).to_have_attribute("aria-rowcount", str(truth["total_rows"] + 1))
        page.locator(".pal-undo button").first.click()
        expect(scope).to_contain_text("Lyon")
        expect(grid).to_have_attribute("aria-rowcount", str(truth["city_rows"] + 1))
        layout(page)

    with serve(folder / "sales_channels.py") as url, client(browser, url) as page:
        reader = page.locator('.chart[data-mark="line"] .point-value input')
        expect(reader).to_have_attribute("max", "5")
        total = page.locator(".metric-value").first
        reader.press("Home")
        expect(total).to_have_text("1,058")
        reader.press("Enter")
        expect(total).to_have_text("892")
        expect(page.locator(".chart-title").last).to_contain_text("January")
        expect(reader).to_be_focused()
        reader.press("Enter")
        expect(total).to_have_text("1,058")
        layout(page)

    config.write_text('[ui]\nlocale = "fr"\ntheme = "contrast"\n', encoding="utf-8")
    with serve(folder / "account_portfolio.py") as url, client(browser, url) as page:
        link = page.locator(".page-link")
        expect(link).to_contain_text("500 000")
        page.locator(".chart-selection").select_option(label="North")
        expect(link).to_contain_text("126 364")
        reader = page.locator('.chart[data-mark="line"] .point-value input')
        reader.press("Home")
        reader.press("ArrowRight")
        reader.press("Enter")
        expect(link).to_contain_text("1 059")
        link.click()
        expect(page.get_by_role("region", name="Factures", exact=True)).to_be_focused()
        assert page.url.endswith("#page=Invoices")
        grid = page.locator(".scroller")
        expect(grid).to_have_attribute("aria-rowcount", "1060")
        keys = grid.locator(".row-key")
        first, second = keys.first.inner_text(), keys.nth(1).inner_text()
        keys.first.click()
        dialog = page.get_by_role("dialog")
        expect(dialog).to_contain_text(first)
        expect(dialog.get_by_role("button", name="Ligne précédente")).to_be_disabled()
        page.keyboard.press("ArrowRight")
        expect(dialog).to_contain_text(second)
        expect(dialog.locator("footer")).to_contain_text("2 / 1 059")
        page.keyboard.press("Escape")
        expect(grid).to_be_focused()
        grid.press("Alt+Enter")
        expect(dialog).to_contain_text(second)
        page.keyboard.press("Escape")
        page.go_back()
        expect(page.locator(".page-nav [aria-current]")).to_have_text("Synthèse")
        expect(link).to_contain_text("1 059")

    config.write_text('[ui]\nlocale = "en"\n', encoding="utf-8")
    with serve(folder / "billing_comparison.py") as url, client(browser, url) as page:
        expect(page.locator(".metric-value").first).to_have_text("30,589,052 €")
        expect(page.locator(".line[stroke-dasharray]")).to_have_count(1)
        expect(page.locator(".zero-axis")).to_have_count(1)
        expect(page.locator(".rows .row")).to_have_count(6)
        for scheme in ("dark", "light"):
            page.emulate_media(color_scheme=scheme)
            layout(page)
        page.locator(".page-nav").get_by_text("Invoices").click()
        expect(page.locator(".row-key").first).to_be_visible()
        page.locator(".page-nav").get_by_text("My views").click()
        expect(page.locator('[data-id="k:save"]')).to_be_visible()

    with serve(folder / "revenue_investigation.py") as url, client(browser, url) as page:
        expect(page.locator('[data-id="k:constant"] .metric-value')).to_have_text("+3,761 €")
        correction = page.locator('[data-id="k:correction"]')
        correction.click()
        expect(correction.locator(".metric-value")).to_have_text("+1,514,976 €")
        page.locator(".page-link").first.click()
        expect(page.locator(".page-nav [aria-current]")).to_have_text("Invoices")
        expect(page.locator(".row-key").first).to_be_visible()
        page.locator(".page-nav").get_by_text("Case").click()
        expect(page.locator(".page-link").first).to_be_visible()
    return {"retail": 60, "portfolio": 1059, "keyboard": True, "billing": True, "investigation": True}
