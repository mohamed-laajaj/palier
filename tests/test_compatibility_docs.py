"""The compatibility page states what the package declares, in both languages."""

import json
import re
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
PAGES = [ROOT / "docs/COMPATIBILITY.md", ROOT / "docs/fr/COMPATIBILITY.md"]


def _requirements(text: str) -> set[str]:
    return set(re.findall(r"`([A-Za-z][A-Za-z0-9_.\-]*(?:\[[a-z]+\])?>=[0-9.]+)`", text))


@pytest.mark.parametrize("page", PAGES, ids=("en", "fr"))
def test_declared_minimums_match_the_package(page):
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    declared = set(project["dependencies"])
    for extra, requirements in project["optional-dependencies"].items():
        if extra != "dev":
            declared.update(requirements)
    text = page.read_text(encoding="utf-8")
    assert _requirements(text) == declared
    assert f"Python {project['requires-python'].removeprefix('>=')}" in text
    for extra in project["optional-dependencies"]:
        assert extra == "dev" or f"`palier[{extra}]`" in text, extra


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
