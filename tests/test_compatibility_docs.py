"""The compatibility page states what the package declares, in both languages."""

import json
import re
import subprocess
import sys
import tomllib
from pathlib import Path

import palier as p
import pytest
from palier.reference import guide

ROOT = Path(__file__).resolve().parents[1]
PAGES = [ROOT / "docs/COMPATIBILITY.md", ROOT / "docs/fr/COMPATIBILITY.md"]


def _requirements(cell: str) -> set[str]:
    return set(re.findall(r"`([A-Za-z][A-Za-z0-9_.\-]*(?:\[[a-z\-]+\])?>=[0-9.]+)`", cell))


def _row(page: Path, start: str) -> str:
    return next(line for line in page.read_text(encoding="utf-8").splitlines() if line.startswith(start))


@pytest.mark.parametrize("page", PAGES, ids=("en", "fr"))
def test_declared_minimums_match_the_package(page):
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    expected = {"palier": set(project["dependencies"])}
    expected |= {f"palier[{extra}]": set(needs) for extra, needs in project["optional-dependencies"].items()
                 if extra != "dev"}
    text = page.read_text(encoding="utf-8")
    stated = {}
    for names, needs in re.findall(r"^\| (`palier[^|]*) \| (`[^|]*) \|$", text, re.MULTILINE):
        for name in re.findall(r"`([^`]+)`", names):
            stated[name] = _requirements(needs)
    assert stated == expected  # row by row: swapping two extras must fail
    assert f"Python {project['requires-python'].removeprefix('>=')}" in text


@pytest.mark.parametrize(("page", "wins"), list(zip(PAGES, ("take precedence", "la priorité"), strict=True)),
                         ids=("en", "fr"))
def test_provisional_parts_of_a_stable_name_say_which_rule_wins(page, wins):
    provisional = _row(page, "| Provisional |" if page == PAGES[0] else "| Provisoire |")
    overlap = {name for name in re.findall(r"`p\.(\w+)`", provisional) if name in p.__all__}
    assert {"ChatStore", "component"} <= overlap  # both rows apply to these exported names
    text = page.read_text(encoding="utf-8")
    preamble = re.search(r"^### [^\n]*(?:promise|promesse)[^\n]*\n(.*?)^\|", text, re.MULTILINE | re.DOTALL)[1]
    assert wins in preamble
    assert all(f"`p.{name}`" in preamble for name in overlap)


@pytest.mark.parametrize("page", PAGES, ids=("en", "fr"))
def test_methods_the_comparison_cannot_see_are_named(page):
    methods = {name for name, value in vars(p.ChatStore).items() if not name.startswith("_") and callable(value)}
    listed = json.loads(guide(machine=True))["signatures"]
    assert "save" in methods and not any(f"ChatStore.{name}" in listed for name in methods)
    text = page.read_text(encoding="utf-8")
    recipe = text[text.index("compare_api.py current.json candidate.json") :]
    assert "`p.ChatStore`" in recipe.split("\n## ")[0]


@pytest.mark.parametrize("page", PAGES, ids=("en", "fr"))
def test_linked_sections_exist(page):
    def anchors(path: Path) -> set[str]:
        prose = re.sub(r"^```.*?^```$", "", path.read_text(encoding="utf-8"), flags=re.MULTILINE | re.DOTALL)
        return {re.sub(r"[^\w\- ]", "", title.lower()).replace(" ", "-")
                for title in re.findall(r"^#{1,6} (.+)$", prose, re.MULTILINE)}

    for href in re.findall(r"\]\(([^)]*#[^)]+)\)", page.read_text(encoding="utf-8")):
        target, anchor = href.split("#", 1)
        linked = (page.parent / target) if target else page
        assert anchor in anchors(linked), href


def test_api_comparison_recipe_reports_changes_only(tmp_path):
    blocks = [re.findall(r"^```python\n(.*?)\n```$", p.read_text(encoding="utf-8"), re.MULTILINE | re.DOTALL) for p in PAGES]
    assert blocks[0] == blocks[1]
    script = tmp_path / "compare_api.py"
    script.write_text(blocks[0][0], encoding="utf-8")

    def compare(old: dict, new: dict) -> str:
        for name, signatures in (("old.json", old), ("new.json", new)):
            (tmp_path / name).write_text(json.dumps({"signatures": signatures}), encoding="utf-8")
        command = [sys.executable, str(script), str(tmp_path / "old.json"), str(tmp_path / "new.json")]
        return subprocess.run(command, capture_output=True, text=True, check=True).stdout

    base = {"p.metric": "(label, value)", "p.text": "(body)"}
    assert compare(base, base) == ""
    changed = compare(base, {"p.metric": "(label, value, unit=None)", "p.badge": "(body)"})
    assert [line.split(":")[0] for line in changed.splitlines()] == ["p.badge", "p.metric", "p.text"]
