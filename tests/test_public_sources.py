"""Check the material readers can actually reach in a source release."""

import json
import re
import sys
import tomllib
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import unquote, urlsplit

import pytest

ROOT = Path(__file__).resolve().parents[1]
GUIDES = [
    ROOT / "AGENTS.md",
    ROOT / "CONTRIBUTING.md",
    ROOT / "README.md",
    ROOT / "CHANGELOG.md",
    ROOT / "brand/README.md",
    *sorted((ROOT / "docs").rglob("*.md")),
]
STUDIO = ROOT / "assets/studio"


@pytest.mark.parametrize("path", GUIDES, ids=lambda path: str(path.relative_to(ROOT)))
def test_document_targets_exist(path):
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    repository = project["urls"]["Source"] + "/"
    content = path.read_text(encoding="utf-8")
    for href in re.findall(r"\]\(([^)]+)\)", content):
        target = urlsplit(href)
        if href.startswith(repository):
            relative = re.sub(r"^(?:tree|blob)/main/", "", href[len(repository) :].split("#")[0])
            linked = ROOT / relative
        elif not target.scheme:
            linked = path.parent / unquote(target.path)
        else:
            continue
        assert linked.exists(), f"{path.name}: {href}"
    # Also check paths in runnable shell commands, outside Markdown links.
    for block in re.findall(r"```(?:sh|bash)\n(.*?)\n```", content, re.DOTALL):
        for command in re.findall(r"\b(?:tools|scripts|tests|examples)/[\w/-]+\.(?:py|sh|mjs)\b", block):
            assert (ROOT / command).is_file(), f"{path.name}: {command}"
    if path.parent == ROOT / "docs":
        assert f"(fr/{path.name})" in content
    if path.parent == ROOT / "docs/fr":
        assert re.search(r"\[English(?: · [^\]]+)?\]\(\.\./", content)


class EditorLabels(HTMLParser):
    def __init__(self):
        super().__init__()
        self.labels = set()
        self.scripts = []

    def handle_starttag(self, tag, attrs):
        for key, value in attrs:
            if key in {"title", "placeholder", "aria-label", "data-label"}:
                self.labels.add(value)
            if tag == "script" and key == "src":
                self.scripts.append(value)

    def handle_data(self, data):
        if data.strip():
            self.labels.add(data.strip())


def test_studio_assets_and_translations():
    editor = EditorLabels()
    editor.feed((STUDIO / "studio.html").read_text(encoding="utf-8"))
    assert set(editor.scripts) == {path.name for path in STUDIO.glob("*.js")}
    catalog = (STUDIO / "strings.js").read_text(encoding="utf-8")
    entries = re.findall(r'^\s*("(?:[^"\\]|\\.)+"):\s*("(?:[^"\\]|\\.)+")', catalog, re.MULTILINE)
    keys = {json.loads(key) for key, _ in entries}
    assert keys and len(keys) == len(entries) and all(json.loads(value).strip() for _, value in entries)
    for name in editor.scripts:
        source = (STUDIO / name).read_text(encoding="utf-8")
        editor.labels.update(re.findall(r'(?:\bt|StudioText\.text)\("([^"]+)"\)', source))
        editor.labels.update(re.findall(r'data-label="([^"]+)"', source))
    unchanged = {
        "Palier Studio",
        "palier",
        "Studio",
        "English",
        "Français",
        "Logo",
        "Geist",
        "Helvetica",
        "Georgia",
        "Standard",
        "12 345,67",
        "12,345.67",
        "Dimensions",
        "Mobile",
        "Mobile · 390 px",
    }
    assert not editor.labels - keys - unchanged


@pytest.mark.parametrize("locale", ["en", "fr-FR"])
def test_source_examples_mount_in_isolation(tmp_path, monkeypatch, locale):
    pytest.importorskip("polars")
    pytest.importorskip("duckdb")
    from palier.ui.session import Program, ReactiveSession

    # Never use the developer's Parquet or local history. Match the launcher's import root.
    for file in (ROOT / "examples/reactive").iterdir():
        if file.suffix in (".py", ".csv"):
            (tmp_path / file.name).write_bytes(file.read_bytes())
    monkeypatch.syspath_prepend(str(tmp_path))
    (tmp_path / "palier.toml").write_text(f'[ui]\nlocale = "{locale}"\n')
    helpers = {"sample_invoices", "billing_metrics", "revenue_analysis"}
    # Do not bind a helper module cached by a previous test to the wrong data directory.
    for module in helpers:
        monkeypatch.setitem(sys.modules, module, None)
        del sys.modules[module]
    for path in sorted(tmp_path.glob("*.py")):
        if path.stem in helpers:
            continue
        ops = []
        session = ReactiveSession(Program.load(path), ops.append)
        try:
            session.run()
            session.settle()
            for index in range(1, len(session.screen.pages)):
                session.update(session.prepare({"k:page": index}))
                session.settle()
            assert not [op for op in ops if op.get("kind") == "error"], path.name
            assert next(op["locale"] for op in ops if op["op"] == "page") == locale, path.name
        finally:
            session.close()


def test_migration_chart_uses_the_sample_schema(tmp_path, mount):
    guide = (ROOT / "docs/fr/MIGRATION.md").read_text(encoding="utf-8")
    snippet = next(block for block in re.findall(r"```python\n(.*?)\n```", guide, re.DOTALL) if "ventes = p.data" in block)
    chart = re.search(r"`(barres = p\.bar\([^\n`]+\))`", guide)[1]
    (tmp_path / "sales.csv").write_bytes((ROOT / "examples/reactive/sales.csv").read_bytes())
    app, ops = mount(snippet + "\n" + chart)
    app.settle()
    assert any(op.get("kind") == "chart" for op in ops)
    assert not any(op.get("kind") == "error" for op in ops)


def runnable_snippets():
    for path in GUIDES:
        content = path.read_text(encoding="utf-8")
        blocks = re.findall(r"```python\n(.*?)\n```", content, re.DOTALL)
        for index, code in enumerate(blocks, 1):
            if "import palier as p" in code:
                yield pytest.param(path, code, id=f"{path.relative_to(ROOT)}-{index}")


@pytest.mark.parametrize(("path", "code"), list(runnable_snippets()))
def test_guide_example_mounts(path, code, tmp_path, mount):
    if path.name == "REMOTE_TABLES.md":
        duckdb = pytest.importorskip("duckdb")
        with duckdb.connect(str(tmp_path / "sales.duckdb")) as connection:
            connection.execute("CREATE TABLE orders AS SELECT 1 AS id, 'Central' AS region, 152 AS amount")
    if "p.plotly(" in code:
        pytest.importorskip("plotly")
    if "p.data(" in code:
        pytest.importorskip("polars")
    if path.parent.name == "fr":
        (tmp_path / "palier.toml").write_text('[ui]\nlocale="fr"\n')
    (tmp_path / "sales.csv").write_bytes((ROOT / "examples/reactive/sales.csv").read_bytes())
    app, ops = mount(code)
    app.settle()
    if path.name == "EXAMPLES.md" and "plotly.express" in code:
        from test_template_extras import express_error

        if expected := express_error():
            from palier.export import ExportScriptError, export_html

            assert [op for op in ops if op.get("kind") == "error"]
            with pytest.raises(ExportScriptError, match=expected):
                export_html(code, str(tmp_path / "express.py"), strict=True)
            return
    assert not [op for op in ops if op.get("kind") == "error"]
    assert any(op["op"] == "set" for op in ops)


def test_guide_indexes_list_all_guides_and_readme_preview_exists():
    en_index = (ROOT / "docs/README.md").read_text(encoding="utf-8")
    en_guides = {
        p.name for p in (ROOT / "docs").iterdir() if p.is_file() and p.suffix in {".md", ".txt"} and p.name != "README.md"
    }
    missing_en = sorted(name for name in en_guides if f"({name})" not in en_index)
    assert not missing_en, f"docs/README.md is missing guides: {missing_en}"

    fr_index = (ROOT / "docs/fr/GUIDES.md").read_text(encoding="utf-8")
    fr_guides = {
        p.name
        for p in (ROOT / "docs/fr").iterdir()
        if p.is_file() and p.suffix in {".md", ".txt"} and p.name not in {"README.md", "GUIDES.md", "BRAND.md", "CHANGELOG.md"}
    }
    missing_fr = sorted(name for name in fr_guides if f"({name})" not in fr_index)
    assert not missing_fr, f"docs/fr/GUIDES.md is missing guides: {missing_fr}"

    preview = ROOT / "docs/assets/sales-app.png"
    assert preview.is_file() and preview.stat().st_size > 10_000
    assert "docs/assets/sales-app.png" in (ROOT / "README.md").read_text(encoding="utf-8")
    assert "../assets/sales-app.png" in (ROOT / "docs/fr/README.md").read_text(encoding="utf-8")
