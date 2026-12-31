"""Readability, overflow containment, and control border contrast tests (PAL-062, PAL-065, PAL-066)."""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest
from palier.design import Theme, themes
from palier.export import export_html

ROOT = Path(__file__).resolve().parents[1]
STYLE_CSS = (ROOT / "server" / "web" / "style.css").read_text(encoding="utf-8")


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_markdown_palette_meets_aa_in_light_and_dark_modes() -> None:
    proc = subprocess.run(
        [shutil.which("node"), str(ROOT / "tests" / "test_readability.mjs")],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"{proc.stdout}\n{proc.stderr}"


def test_offline_markdown_uses_the_contrast_checked_live_palette(tmp_path: Path) -> None:
    dom = (ROOT / "server" / "web" / "dom.js").read_text(encoding="utf-8")

    def palette(name: str) -> dict[str, str]:
        block = dom.split(f"const {name} = {{", 1)[1].split("};", 1)[0]
        return dict(re.findall(r'(\w+):\s*"([^"]+)"', block))

    fg, bg = palette("MD_COLORS"), palette("MD_BG_COLORS")
    assert set(fg) == set(bg) == {"red", "orange", "yellow", "green", "blue", "violet", "gray", "grey", "primary"}
    text = " ".join(f":{name}[{name}] :{name}-background[{name}]" for name in fg)
    html, stats = export_html(f"import palier as p\np.markdown({text!r})\n", str(tmp_path / "app.py"), strict=True)
    assert not stats["warnings"]
    for name in fg:
        assert f'class="md-color" style="color:{fg[name]}">{name}</span>' in html
        assert f'class="md-badge" style="background:{bg[name]};color:{fg[name]};' in html


def test_css_contains_unbreakable_prose_without_breaking_code_or_tables() -> None:
    assert ".markdown {" in STYLE_CSS and "overflow-wrap: anywhere;" in STYLE_CSS.split(".markdown {", 1)[1].split("}", 1)[0]
    assert "min-width: 0;" in STYLE_CSS.split(".markdown {", 1)[1].split("}", 1)[0]
    md_table = STYLE_CSS.split(".markdown .md-table {", 1)[1].split("}", 1)[0]
    assert "overflow-x: auto;" in md_table and "overflow-wrap: normal;" in md_table
    pre_rule = STYLE_CSS.split("\n  pre {", 1)[1].split("}", 1)[0]
    assert "overflow: auto;" in pre_rule and "overflow-wrap: normal;" in pre_rule
    text_rule = STYLE_CSS.split(".text {", 1)[1].split("}", 1)[0]
    assert "overflow-wrap: anywhere;" in text_rule and "min-width: 0;" in text_rule


def test_exported_html_embeds_markdown_containment_rules(tmp_path: Path) -> None:
    html, stats = export_html('import palier as p\np.markdown("Z" * 100)\n', str(tmp_path / "app.py"), strict=True)
    assert not stats["warnings"]
    assert ".markdown" in html and "overflow-wrap: anywhere" in html


def test_control_borders_meet_non_text_contrast_in_presets_and_flag_weak_themes() -> None:
    for name in ("default", "contrast", "editorial"):
        preset = themes[name]
        assert preset.check_contrast() == [], f"{name} failed contrast checks"
        report = preset.contrast_report()
        for mode in ("light", "dark"):
            assert report[f"{mode}:border_strong/surface"] >= 3.0
            assert report[f"{mode}:border_strong/sidebar_bg"] >= 3.0

    chat_input = STYLE_CSS.split(".chat-search input, .chat-rename input {", 1)[1].split("}", 1)[0]
    assert "border: 1px solid var(--border-strong);" in chat_input
    sidebar_ctrl = STYLE_CSS.split(":is(#sidebar, .pal-sidebar) :is(select", 1)[1].split("}", 1)[0]
    assert "border-color: var(--border-strong);" in sidebar_ctrl
    assert "outline-color: var(--error);" in STYLE_CSS

    weak = Theme(name="weak", tokens={"--pal-border-strong": "#d0d0d0", "--pal-accent": "#f16e00"})
    assert weak.tokens["--pal-accent"] == "#f16e00"  # explicit brand token is preserved
    pairs = {(item["mode"], item["pair"]) for item in weak.check_contrast()}
    assert ("light", "border_strong/surface") in pairs
    assert ("light", "accent/surface") in pairs


def test_task_checkboxes_stay_inline_and_five_kpi_bands_reflow() -> None:
    cb_rule = STYLE_CSS.split("input[type=checkbox]:not(.toggle), input[type=radio] {", 1)[1].split("}", 1)[0]
    assert "display: inline-grid;" in cb_rule
    assert ".pal-grid:not(.auto-grid, .pal-metrics):has(> .metric:nth-child(5):last-child)" in STYLE_CSS
    assert "grid-template-columns: repeat(6, minmax(0, 1fr));" in STYLE_CSS
