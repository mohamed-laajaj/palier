"""The distribution, command line and versioned API have one public identity."""

import json
import re
import sys
import tomllib
from pathlib import Path

import palier as p
import pytest
from palier.cli import main
from palier.config import load_project
from palier.export import export_html
from palier.reference import EXAMPLES, guide

ROOT = Path(__file__).resolve().parents[1]


def test_python_rust_cli_and_docs_share_the_release(capsys):
    python = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    rust = tomllib.loads((ROOT / "server/Cargo.toml").read_text(encoding="utf-8"))["package"]
    assert python["version"] == rust["version"] == p.__version__ == "1.2.0"
    assert json.loads(guide(True))["version"] == p.__version__
    with pytest.raises(SystemExit) as result:
        main(["--version"])
    assert result.value.code == 0
    assert capsys.readouterr().out.strip() == f"Palier {p.__version__}"
    assert (ROOT / "llms.txt").read_text(encoding="utf-8").strip() == guide().strip()


@pytest.mark.parametrize("name", EXAMPLES)
def test_init_mounts_without_configuration_and_never_overwrites(name, tmp_path):
    if name == "sales":
        pytest.importorskip("polars")
    path = tmp_path / "demo" / "app.py"
    args = ["init", str(path.parent), "--template", name]
    with pytest.raises(SystemExit) as result:
        main(args)
    assert result.value.code == 0
    assert list(path.parent.iterdir()) == [path]
    source = path.read_text(encoding="utf-8")
    assert "import palier as p" in source
    html, stats = export_html(source, str(path), strict=True)
    assert 'class="metric-value"' in html and stats["version"] == p.__version__
    path.write_text("# user content", encoding="utf-8")
    with pytest.raises(SystemExit) as result:
        main(args)
    assert result.value.code == 2 and path.read_text(encoding="utf-8") == "# user content"


def test_readme_example_uses_public_signals(mount):
    body = (ROOT / "README.md").read_text(encoding="utf-8")
    example = re.search(r"```python\n(.*?)\n```", body, re.DOTALL)
    assert example is not None
    session, ops = mount(example[1])
    slider = next(op["id"] for op in ops if op.get("kind") == "slider")
    ops.clear()
    session.update(session.prepare({slider: 7}, intent="new-quantity"))
    assert [op["props"]["value"] for op in ops if op.get("kind") == "metric"] == ["175.00 €"]
    assert not any(op.get("kind") == "title" for op in ops)


def test_old_environment_cannot_redirect_the_runtime(tmp_path, monkeypatch):
    script = tmp_path / "app.py"
    monkeypatch.setenv("PALIER_PROFILE", "legacy")
    monkeypatch.setenv("PALIER_EDIT", "1")
    (tmp_path / "palier.toml").write_text('[sources]\nx = "sample.csv"', encoding="utf-8")
    assert dict(load_project(script).sources) == {"x": "sample.csv"}
    html, stats = export_html("import palier as p\np.text('standalone')", str(script))
    assert "standalone" in html and stats["version"] == p.__version__
    assert all(f"palier.{name}" not in sys.modules for name in ("engine", "effects", "analysis", "native", "edit", "v2"))


@pytest.mark.parametrize("verb", ["verify", "check", "migrate", "explain"])
def test_removed_commands_are_not_forwarded(verb):
    with pytest.raises(SystemExit) as result:
        main([verb, "app.py"])
    assert result.value.code == 2
