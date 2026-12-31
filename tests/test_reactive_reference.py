"""Keep the shipped agent guide in sync with actual callable signatures and runnable apps."""

import inspect
import json
import re

import palier as p
import pytest
from palier.cli import main
from palier.reference import guide


def test_native_reference_cli_and_installed_signatures(capsys):
    with pytest.raises(SystemExit) as result:
        main(["docs", "--llm"])
    assert result.value.code == 0
    text = capsys.readouterr().out
    assert text.startswith(f"# Palier {p.__version__}") and len(text.splitlines()) <= 160
    with pytest.raises(SystemExit):
        main(["docs", "--json"])
    data = json.loads(capsys.readouterr().out)
    assert data["api"] == "palier" and data["version"] == p.__version__ and data["exports"] == sorted(p.__all__)
    for name in p.__all__:
        fn = getattr(p, name)
        if inspect.isfunction(fn):
            assert f"p.{name}(" in text and data["signatures"]["p." + name] == str(inspect.signature(fn))
@pytest.mark.parametrize("name", ["quote", "sales", "async"])
def test_reference_examples_are_runnable(name, mount):
    if name == "sales":
        pytest.importorskip("polars")
    example = json.loads(guide(True))["examples"][name]
    assert example in re.findall(r"```python\n(.*?)\n```", guide(), re.DOTALL)
    app, ops = mount(example)
    app.settle()
    assert not any(op.get("kind") == "error" for op in ops), ops
    assert any(op.get("kind") == "metric" for op in ops)


def test_migration_guide_totals_match_export(tmp_path, monkeypatch):
    from pathlib import Path

    from palier.export import export_html

    pytest.importorskip("polars")
    root = Path(__file__).resolve().parents[1]
    guide = (root / "docs/MIGRATION.md").read_text(encoding="utf-8")
    quote, sales = [
        code
        for code in re.findall(r"```python\n(.*?)\n```", guide, re.DOTALL)
        if "import palier as p" in code
    ]
    script = str(tmp_path / "app.py")
    (tmp_path / "sales.csv").write_bytes((root / "examples/reactive/sales.csv").read_bytes())
    doc, _ = export_html(quote, script, query={"n": ["7"], "details": ["true"]}, strict=True)
    assert "175.00" in doc and "7 × 25" in doc
    doc, stats = export_html(sales, script, query={"region": ["South"], "product": ["Stool"]}, strict=True)
    assert "900.00" in doc and stats["tables_meta"][0]["total_rows"] == 2
