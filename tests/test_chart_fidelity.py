import re
import shutil
import subprocess
from pathlib import Path

import pytest
from palier.charts import chart_props
from palier.errors import PalierError
from palier.export import export_html

ROOT = Path(__file__).resolve().parents[1]


def test_color_limit_is_explicit_not_a_top_k_approximation():
    rows = [{"x": 1, "v": 2, "g": str(i)} for i in range(257)]
    with pytest.raises(PalierError, match="color groups"):
        chart_props("bar", rows, "x", "v", "g", None, None, 300)


def test_native_decimation_is_signalled_and_extrema_retained():
    rows = [{"x":i, "v":-70 if i == 389 else 50 if i == 390 else 1} for i in range(5000)]
    payload = chart_props("line", rows, "x", "v", None, None, None, 300)
    assert "5000" in payload["notice"]
    assert {-70, 50} <= set(payload["series"][0]["values"])


def test_live_histogram_shortens_repeating_labels_without_changing_edges(mount):
    _, ops = mount("""
        import palier as p
        p.histogram([{"v": -100}, {"v": 700}, {"v": 120}], x="v", bins=3, format="EUR", key="eur")
        p.histogram([{"v": 0.1}, {"v": 9.99}], x="v", bins=3, key="raw")
        p.histogram([{"v": 1.0}, {"v": 1.000000000003}], x="v", bins=3, key="close")
    """)
    charts = {op["id"]: op["props"] for op in ops if op.get("kind") == "chart"}
    eur = charts["k:eur"]
    assert eur["x"] == ["[-100 ; 166.67[", "[166.67 ; 433.33[", "[433.33 ; 700]"]
    assert eur["edges"] == [-100, -100 + 800 / 3, -100 + 1600 / 3, 700]
    assert charts["k:raw"]["x"][0] == "[0.1 ; 3.4["
    close = charts["k:close"]
    assert len({label.split(" ; ")[0] for label in close["x"]}) == 3


def test_export_histogram_formats_edges_without_raw_float_tails(tmp_path: Path):
    source = """import palier as p
p.histogram([{"v": -100.0}, {"v": 700.0}, {"v": 120.0}], x="v", bins=3, format="EUR", title="Eur")
p.histogram([{"v": 0.1}, {"v": 9.99}, {"v": 5.0}], x="v", bins=3, title="Raw")
p.histogram([{"v": 0.0001}, {"v": 0.00013}, {"v": 0.00011}], x="v", bins=3, title="Tiny")
"""
    html, _ = export_html(source, str(tmp_path / "app.py"), strict=True)
    assert "166.6666666667" not in html
    assert "3.3966666667" not in html
    assert "166.67" in html and "433.33" in html
    assert "[0.1 ; 3.4[" in html
    assert "[0.0001 ; 0.00011[" in html and "[0.00012 ; 0.00013]" in html


def test_export_horizontal_bar_clips_wide_labels_with_title(tmp_path: Path):
    full = "日本語の長いカテゴリ名テスト一二三四"
    source = f"""import palier as p
p.bar([{{"k": "{full}", "v": 12}}, {{"k": "{"W" * 24}", "v": 34}}], x="k", y="v", horizontal=True, span=6)
"""
    html, _ = export_html(source, str(tmp_path / "app.py"), strict=True)
    assert f"<title>{full}</title>" in html
    assert re.search(r'text-anchor="end">[^<]*…<title>' + re.escape(full) + r"</title></text>", html)


def test_chart_js_horizontal_clipping_avoids_sync_layout_reads():
    js = (ROOT / "server" / "web" / "chart.js").read_text(encoding="utf-8")
    assert "getBBox" not in js and "getComputedTextLength" not in js
    assert "clipToWidth(" in js and 'h("title", {}, fullLabels[i])' in js
    if shutil.which("node"):
        proc = subprocess.run([shutil.which("node"), "--check", str(ROOT / "server" / "web" / "chart.js")], check=False)
        assert proc.returncode == 0
