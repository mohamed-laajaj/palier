"""Verify starter template extra hints, minimal packaging, and Plotly vs Express prerequisites."""

from __future__ import annotations

import importlib.metadata as importlib_metadata
import importlib.util
import re
import tomllib
from pathlib import Path

import pytest
from palier.cli import main
from palier.export import ExportScriptError, export_html
from palier.reference import EXAMPLES, TEMPLATE_EXTRAS, guide

ROOT = Path(__file__).resolve().parents[1]
EXAMPLES_EN = ROOT / "docs" / "EXAMPLES.md"
EXAMPLES_FR = ROOT / "docs" / "fr" / "EXAMPLES.md"


def _doc_python_blocks(path: Path) -> list[str]:
    return [
        code.strip()
        for code in re.findall(r"```python\n(.*?)\n```", path.read_text(encoding="utf-8"), re.DOTALL)
        if "import palier as p" in code
    ]


def express_error() -> str | None:
    """Known missing requirements of the Express example, not general Plotly failures."""
    if importlib.util.find_spec("numpy") is None:
        return r"requires (numpy|pandas)"
    major, minor = map(int, importlib_metadata.version("plotly").split(".")[:2])
    if major < 6 and (minor < 22 or importlib.util.find_spec("pandas") is None):
        return r"bool8|requires pandas"
    return None


def test_init_warns_about_missing_sales_extra_stays_offline_and_never_overwrites(
    tmp_path: Path, monkeypatch, capsys
):
    real_find_spec = importlib.util.find_spec
    has_polars = real_find_spec("polars") is not None
    monkeypatch.setattr(
        importlib.util,
        "find_spec",
        lambda name, package=None: None if name == "polars" else real_find_spec(name, package),
    )

    # Base templates run without extra hints and export cleanly.
    for name in ("quote", "async"):
        dest = tmp_path / name
        with pytest.raises(SystemExit) as exc:
            main(["init", str(dest), "--template", name])
        assert exc.value.code == 0
        out = capsys.readouterr().out
        assert "pip install" not in out and f"palier run {dest / 'app.py'}" in out
        html, stats = export_html((dest / "app.py").read_text(encoding="utf-8"), str(dest / "app.py"), strict=True)
        assert 'class="metric-value"' in html and not stats["warnings"]

    # sales creates app.py offline, reports exact required extra command, and refuses overwrite.
    sales_dir = tmp_path / "sales"
    with pytest.raises(SystemExit) as exc:
        main(["init", str(sales_dir), "--template", "sales"])
    assert exc.value.code == 0
    out = capsys.readouterr().out
    assert 'python -m pip install "palier[data]"' in out
    assert "polars" in out and f"palier run {sales_dir / 'app.py'}" in out
    app_file = sales_dir / "app.py"
    assert app_file.read_text(encoding="utf-8").strip() == EXAMPLES["sales"].strip()

    app_file.write_text("# keep me\n", encoding="utf-8")
    with pytest.raises(SystemExit) as exc:
        main(["init", str(sales_dir), "--template", "sales"])
    assert exc.value.code == 2 and app_file.read_text(encoding="utf-8") == "# keep me\n"

    # When polars is available, init stays concise with no install prompt and sales exports strictly.
    monkeypatch.setattr(importlib.util, "find_spec", lambda name, package=None: object())
    sales_ready = tmp_path / "sales_ready"
    with pytest.raises(SystemExit) as exc:
        main(["init", str(sales_ready), "--template", "sales"])
    assert exc.value.code == 0
    out_ready = capsys.readouterr().out
    assert "pip install" not in out_ready and out_ready.strip() == f"palier run {sales_ready / 'app.py'}"
    monkeypatch.undo()
    if has_polars:
        html, stats = export_html(
            (sales_ready / "app.py").read_text(encoding="utf-8"),
            str(sales_ready / "app.py"),
            strict=True,
        )
        assert stats["tables"] == 1 and not stats["warnings"] and "pal-export-table" in html


def test_packaging_keeps_base_and_plotly_free_of_numpy_and_docs_aligned(capsys):
    cfg = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    assert cfg["dependencies"] == ["pyarrow>=26.0.1"]
    assert cfg["optional-dependencies"]["data"] == ["polars>=1"]
    assert cfg["optional-dependencies"]["plotly"] == ["plotly>=5"]

    assert set(TEMPLATE_EXTRAS) == set(EXAMPLES)
    assert len(guide().splitlines()) <= 160

    with pytest.raises(SystemExit) as exc:
        main(["init", "--help"])
    assert exc.value.code == 0
    assert "palier[data]" in capsys.readouterr().out

    en_blocks = _doc_python_blocks(EXAMPLES_EN)
    fr_blocks = _doc_python_blocks(EXAMPLES_FR)
    assert en_blocks == fr_blocks and len(en_blocks) == 3

    for doc in (EXAMPLES_EN.read_text(encoding="utf-8"), EXAMPLES_FR.read_text(encoding="utf-8")):
        assert 'python -m pip install "palier[data]"' in doc
        assert 'python -m pip install "palier[plotly]"' in doc
        assert 'python -m pip install "palier[plotly]" "plotly[express]>=6" "numpy>=2"' in doc


def test_plotly_doc_examples_strict_export_and_floor_boundary(tmp_path: Path):
    pytest.importorskip("plotly")
    dict_code, go_code, express_code = _doc_python_blocks(EXAMPLES_EN)
    assert "plotly.graph_objects" not in dict_code and "plotly.express" not in dict_code
    assert "plotly.graph_objects" in go_code
    assert "plotly.express" in express_code and "pyarrow" in express_code

    # Raw dict and graph_objects must always export strictly from plotly>=5 (including floor 5.0.0).
    for label, code in (("dict", dict_code), ("graph_objects", go_code)):
        script = tmp_path / f"{label}.py"
        script.write_text(code + "\n", encoding="utf-8")
        html, stats = export_html(code, str(script), strict=True)
        assert stats["charts"] == 1 and not stats["warnings"] and "plotly" in html.lower()

    script = tmp_path / "express.py"
    script.write_text(express_code + "\n", encoding="utf-8")
    if expected := express_error():
        with pytest.raises(ExportScriptError, match=expected):
            export_html(express_code, str(script), strict=True)
    else:
        html, stats = export_html(express_code, str(script), strict=True)
        assert stats["charts"] == 1 and not stats["warnings"] and "plotly" in html.lower()
