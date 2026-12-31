"""The brand, the displayed selection and the app's filters are distinct contracts."""

import datetime as dt
import textwrap

import pytest
from palier.cli import main
from palier.config import load_project
from palier.export import _render_chart_svg, export_html


def theme(ops):
    return next(op["design_theme"] for op in ops if op["op"] == "page")


def test_brand_is_resolved_once_even_without_page(mount, error_detail, tmp_path):
    (tmp_path / "palier.toml").write_text('[ui]\ntheme="theme.css"\n')
    css = tmp_path / "theme.css"
    css.write_text(":root { --pal-accent: #1c4552; }")
    for start in ("", 'p.page(title="Ventes")'):
        source = f"import palier as p\n{start}\np.title('Ventes')"
        watched = []
        _, ops = mount(source, on_watch_file=watched.append)
        assert watched == [css] and theme(ops)["css"] == css.read_text()
        html, _ = export_html(source, str(tmp_path / "app.py"), strict=True)
        assert css.read_text() in html and "data:font/woff2;base64," in html

    css.unlink()  # An explicit override must not even try to read the project theme.
    for override in ("contrast", "default"):
        _, ops = mount(f'import palier as p\np.page(theme="{override}")')
        assert theme(ops)["name"] == override
    _, ops = mount("import palier as p\np.title('Test')")
    assert any(
        op.get("kind") == "error" and "theme.css" in error_detail(op) for op in ops
    )


@pytest.mark.parametrize("spec", ['""', "[]", "false", "42"])
def test_invalid_project_theme(tmp_path, spec):
    (tmp_path / "palier.toml").write_text(f"[ui]\ntheme={spec}")
    with pytest.raises(ValueError, match="theme"):
        load_project(tmp_path / "app.py")


def test_theme_editor_offline_and_no_overwrite(tmp_path, monkeypatch):
    opened = []
    monkeypatch.setattr("webbrowser.open", lambda url, **kw: opened.append(url))
    path = tmp_path / "editor.html"
    for args, code in [([], 0), (["-o", str(path)], 0), (["-o", str(path)], 2)]:
        with pytest.raises(SystemExit) as result:
            main(["theme", *args])
        assert result.value.code == code
    assert len(opened) == 1 and opened[0].startswith("file:")
    html = path.read_text(encoding="utf-8")
    assert (
        "data-offline" in html
        and "Palier-Ligne/1" in html
        and "<script src=" not in html
    )


def test_metric_activation_requires_explicit_binding(mount):
    app, ops = mount("""
        import palier as p
        current = p.state("sales")
        with p.grid(3):
            p.metric("Montant", 4, key="sales", bind=current)
            p.metric("Quantité", 2, key="count", bind=current)
            p.metric("Prix", 2, key="price")
        p.text(current)
    """)
    assert [op["props"].get("active") for op in ops if op.get("kind") == "metric"] == [
        True,
        False,
        None,
    ]
    for invalid in [
        {"k:price": True},
        {"k:count": "sales"},
        {"k:count": 1},
        {"k:count": True, "k:sales": True},
    ]:
        with pytest.raises(ValueError):
            app.prepare(invalid)
    ops.clear()
    app.update(app.prepare({"k:count": True}))
    assert [op["props"]["active"] for op in ops if op.get("kind") == "metric"] == [
        False,
        True,
    ]
    assert any(op.get("props", {}).get("body") == "count" for op in ops)


def test_typed_line_selection_gaps_and_absent_filters(mount, tmp_path):
    pytest.importorskip("polars")
    source = textwrap.dedent("""
        import datetime as dt
        import palier as p
        d = p.data([{"day":dt.date(2026,1,i),"v":i,"area":area} for i,area in [(1,"A"),(2,"A"),(5,"B")]])
        area = p.select("Area", ["All","A"], key="area")
        visible = d.where(area=p.derived(lambda: p.ALL if area()=="All" else area()))
        c = p.line(visible,x="day",y="v",select="day",cadence="day",key="line")
        p.metric("Rows", visible.where(day=c.selection).count())
        p.text(p.derived(lambda: str(c.selection().keys)))
    """)
    app, ops = mount(source)

    def line():
        return next(op["props"] for op in reversed(ops) if op.get("id") == "k:line")

    def choose(props, rows):
        return {
            "k:line": {
                "data_version": props["data_version"],
                "selection": {"rows": rows},
            }
        }

    original = line()
    assert original["breaks"] == [2]
    selected = choose(original, [2])
    app.update(app.prepare(selected))
    assert any(
        op.get("props", {}).get("body") == str((dt.date(2026, 1, 5),)) for op in ops
    )
    ops.clear()
    app.update(app.prepare({"k:area": "A"}))
    assert line()["missing_selection"] == "2026-01-05"
    assert next(op["props"]["value"] for op in ops if op.get("kind") == "metric") == "0"
    with pytest.raises(ValueError, match="Stale"):
        app.prepare(selected)
    app.update(app.prepare(choose(line(), [])))
    assert not line()["value"]["selection"]["rows"]
    html, _ = export_html(source, str(tmp_path / "app.py"), strict=True)
    assert html.count('<path class="line s0"') == 2


def test_decimated_line_uses_visible_keys_not_source_indices(mount):
    pytest.importorskip("polars")
    app, ops = mount("""
        import palier as p
        d = p.data([{"x":i, "y":1} for i in range(5000)])
        chart = p.line(d, x="x", y="y", select="x", key="chart")
        p.text(p.derived(lambda: str(chart.selection().keys)))
    """)
    line = next(op["props"] for op in ops if op.get("kind") == "chart")
    assert len(line["x"]) < 5000
    last = len(line["x"]) - 1
    app.update(
        app.prepare(
            {
                "k:chart": {
                    "data_version": line["data_version"],
                    "selection": {"rows": [last]},
                }
            }
        )
    )
    assert any(op.get("props", {}).get("body") == "(4999,)" for op in ops)


def test_offline_axis_preserves_the_difference_between_nearby_millions():
    html = _render_chart_svg(
        {"mark": "line", "x": ["A", "B"], "series": [{"values": [965_000, 1_032_000]}]},
        french=True,
    )
    for label in ("0,98", "1", "1,02"):
        assert f">{label} M</text>" in html
