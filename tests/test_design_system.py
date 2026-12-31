"""Design tokens and composition contracts for the native and offline renderers."""

import re
import textwrap

import palier as p
import pytest
from palier.design import PUBLIC_TOKENS, themes
from palier.export import _render_chart_svg, export_html


def test_theme_checks_inherited_sidebar_and_state_ink_in_both_modes():
    # Older stylesheets: check more than the primary foreground color.
    theme = p.Theme(
        "contraste",
        tokens={
            "--pal-sidebar-bg": "#141414",
            "--pal-sidebar-surface": "#222222",
            "--pal-sidebar-text": "#fff",
            "--pal-text-muted": "#595959",
        },
        dark_tokens={
            "--pal-surface": "#211e1b",
            "--pal-success": "#2f6b48",
            "--pal-error": "#b43e28",
            "--pal-series-2": "#211e1b",
        },
    )
    failures = {(item["mode"], item["pair"]): item for item in theme.check_contrast()}
    assert failures["light", "sidebar_muted/sidebar_surface"]["ratio"] == 2.27
    assert failures["dark", "success/surface"]["min_ratio"] == 4.5
    assert failures["dark", "error/surface"]["ratio"] < 3
    assert failures["dark", "series_2/surface"]["min_ratio"] == 3
    assert all(f["fg_token"] in PUBLIC_TOKENS and f["bg_token"] in PUBLIC_TOKENS for f in failures.values())
    for name in ("default", "contrast", "editorial"):
        preset = themes[name]
        assert preset.check_contrast() == []
        report = preset.contrast_report()
        for mode in ("light", "dark"):
            assert report[f"{mode}:sidebar_muted/sidebar_surface"] >= 4.5
            assert report[f"{mode}:success/surface"] >= 4.5
            assert report[f"{mode}:error/surface"] >= 4.5
            assert all(report[f"{mode}:series_{i}/surface"] >= 3 for i in range(1, 9))


def test_grid_badge_and_chart_in_session_and_snapshot(mount, tmp_path):
    source = textwrap.dedent("""
        import palier as p
        with p.grid(3, min_width=240, align="start"):
            p.badge("<En cours>", tone="info")
            p.callout("Attention", tone="warning")
            p.metric("Ventes", 3, sparkline=[1, 2, 3], delta="−2 %")
        d = p.data([{"x": 1, "y": 45}, {"x": 2, "y": 46}])
        p.line(d, x="x", y="y", zero=True)
        p.line(d, x="x", y="y", zero=False)
        p.line(d, x="x", y="y")
    """)
    _, ops = mount(source)
    grid = next(op["props"] for op in ops if op.get("kind") == "grid")
    assert (grid["min_width"], grid["align"]) == ("240px", "start")
    assert [op["props"].get("y_zero") for op in ops if op.get("kind") == "chart"] == [True, False, None]
    html, _ = export_html(source, str(tmp_path / "app.py"), strict=True)
    assert 'class="pal-grid auto-grid"' in html and "--pal-grid-min:240px" in html
    assert 'class="pal-badge info">&lt;En cours&gt;' in html
    assert 'class="alert pal-alert warning"' in html
    assert 'class="metric pal-kpi"' in html and 'class="delta bad">↓ 2 %' in html
    assert '<svg class="metric-trend"' in html


@pytest.mark.parametrize(("delta", "mode", "css", "text"), [
    ("0", "normal", "neutral", "0"),
    ("−0,00 points", "inverse", "neutral", "−0,00 points"),
    (f"{0.0001:.2f} pts", "normal", "neutral", "0.00 pts"),
    ("0E-10", "off", "neutral", "0E-10"),
    ("0:00 vs 7", "normal", "neutral", "0:00 vs 7"),
    ("-0:15", "normal", "bad", "↓ 0:15"),
    ("+0h30", "inverse", "bad", "↑ 0h30"),
    ("−0 h 45", "normal", "bad", "↓ 0 h 45"),
    ("0 min 30 s", "normal", "good", "↑ 0 min 30 s"),
    ("+0.01 €", "inverse", "bad", "↑ 0.01 €"),
    ("-0,1 %", "off", "neutral", "↓ 0,1 %"),
    ("−1 234,50 €", "normal", "bad", "↓ 1 234,50 €"),
    ("Stable over 7 days", "normal", "neutral", "Stable over 7 days"),
])
def test_exported_metric_follows_the_displayed_number(tmp_path, delta, mode, css, text):
    source = f'import palier as p\np.metric("Total", 1, delta={delta!r}, delta_color={mode!r})'
    html, _ = export_html(source, str(tmp_path / "app.py"), strict=True)
    assert f'<div class="delta {css}">{text}</div>' in html


def test_grouped_series_have_stable_colors_even_when_the_first_period_is_incomplete(mount):
    _, ops = mount("""
        import palier as p
        d = p.data([{"x": 1, "team": "B", "y": 2}, {"x": 2, "team": "A", "y": 3}])
        p.line(d, x="x", y="y", color="team")
    """)
    chart = next(op["props"] for op in ops if op.get("kind") == "chart")
    assert chart["series"] == [{"name": "A", "values": [None, 3]}, {"name": "B", "values": [2, None]}]


@pytest.mark.parametrize("value", [0, -1, "20vw", True])
def test_minimum_width_requires_a_positive_pixel_count(value):
    with pytest.raises(ValueError, match="min_width"):
        p.grid(min_width=value)


def test_bad_options_are_rejected_before_render():
    with pytest.raises(ValueError, match="align"):
        p.grid(align="invalid")
    with pytest.raises(ValueError, match="neutral"):
        p.badge("État", tone="unknown")
    with pytest.raises(ValueError, match="zero"):
        p.line([], x="x", y="y", zero="yes")


def test_zero_origin_is_explicit_for_lines_and_inherent_for_areas():
    props = {"x": ["A", "B"], "series": [{"values": [965_000, 1_032_000]}]}
    line = _render_chart_svg(dict(props, mark="line"))
    zero = _render_chart_svg(dict(props, mark="line", y_zero=True))
    area = _render_chart_svg(dict(props, mark="area", y_zero=False))
    assert ">0</text>" not in line and 'class="area ' not in line
    assert ">0</text>" in zero and ">0</text>" in area
    assert 'class="area s0"' in area
    stacked = _render_chart_svg(dict(props, mark="area", series=[{"values": [10, 20]}, {"values": [30, 40]}]))
    shapes = re.findall(r'<path class="area s\d" d="([^"]+)"', stacked)
    assert len(shapes) == 2 and ">60</text>" in stacked
    # The return path for the second strip follows the top of the first one.
    assert shapes[1].split()[-2][1:] == shapes[0].split()[0][1:]


def test_theme_child_combinators_survive_live_and_exported_css(tmp_path, mount):
    from palier.errors import PalierError
    css = ".pal-card > div > span, .stack>p { color: red }"
    source = f"import palier as p\np.page(theme=p.Theme('test', css={css!r}))\np.text('ok')"
    _, ops = mount(source)
    page = next(op for op in ops if op["op"] == "page")
    assert css in str(page["design_theme"])
    doc, _ = export_html(source, str(tmp_path / "app.py"), strict=True)
    assert css in doc
    for bad in ["</style>", "@import 'x';", "div > a {background:url(https://example.org/pixel)}"]:
        with pytest.raises(PalierError):
            p.Theme("bad", css=bad)
