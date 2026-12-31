"""Strict offline HTML export honesty, Markdown parity, and ARIA semantics (PAL-043, PAL-063, PAL-064)."""

from __future__ import annotations

import json
import re
import textwrap

import palier.export as exporter
import pytest
from palier.cli import EXIT_OK, EXIT_REJECTED, main

_COMPONENT_JS = "export function mount(node, props) { node.textContent = props.marker; return { update() {}, destroy() {} }; }\n"


def _run_cli(argv: list[str], capsys) -> tuple[int, str, str]:
    with pytest.raises(SystemExit) as result:
        main(argv)
    captured = capsys.readouterr()
    return int(result.value.code), captured.out, captured.err


# ---------------------------------------------------------------------------
# PAL-043: Custom components in normal vs strict offline export
# ---------------------------------------------------------------------------


def test_component_without_fallback_warns_normal_and_fails_strict_without_writing(tmp_path, capsys):
    (tmp_path / "widget.mjs").write_text(_COMPONENT_JS, encoding="utf-8")
    script = tmp_path / "app.py"
    script.write_text(
        textwrap.dedent("""
            import palier as p
            p.title("Quarterly summary")
            p.input("Owner", value="Ada", key="owner")
            p.component("widget.mjs", props={"marker": "CONTROL-293"}, key="badge")
        """),
        encoding="utf-8",
    )

    normal_out = tmp_path / "normal.html"
    code, out, _ = _run_cli(["export", "html", str(script), "-o", str(normal_out), "--json"], capsys)
    assert code == EXIT_OK
    stats = json.loads(out)
    assert any("k:badge" in warning for warning in stats["warnings"])
    assert all("CONTROL-293" not in warning and "widget.mjs" not in warning for warning in stats["warnings"])
    html = normal_out.read_text(encoding="utf-8")
    assert "Quarterly summary" in html
    assert "<span>Ada</span>" in html
    assert "Custom component available in the interactive app." in html
    assert '<div class="pal-static-widget"><span class="muted">—</span></div>' not in html

    # Normal CLI without --json prints the warning to stderr.
    normal_text_out = tmp_path / "normal_text.html"
    code_txt, _, err_txt = _run_cli(["export", "html", str(script), "-o", str(normal_text_out)], capsys)
    assert code_txt == EXIT_OK and "k:badge" in err_txt

    # Strict mode rejects without creating a new file.
    strict_new = tmp_path / "strict_new.html"
    code_strict, _, err_strict = _run_cli(
        ["export", "html", str(script), "-o", str(strict_new), "--strict"], capsys
    )
    assert code_strict == EXIT_REJECTED
    assert "k:badge" in err_strict
    assert not strict_new.exists()

    # Strict mode preserves an existing report untouched on failure.
    existing = tmp_path / "existing.html"
    existing.write_text("previous-report", encoding="utf-8")
    with pytest.raises(exporter.ExportScriptError, match="k:badge"):
        exporter.export_script_to_html(script, existing, strict=True)
    assert existing.read_text(encoding="utf-8") == "previous-report"


def test_component_with_explicit_fallback_passes_strict_and_keeps_live_wire_clean(tmp_path, mount):
    (tmp_path / "widget.mjs").write_text(_COMPONENT_JS, encoding="utf-8")
    source = textwrap.dedent("""
        import palier as p
        n = p.slider("Count", value=2, min=1, max=10, key="n")
        p.component("widget.mjs", props={"marker": "CONTROL-293"}, fallback="CONTROL-293 <script>x</script>", key="static_fb")
        p.component("widget.mjs", props={"marker": "LIVE"}, fallback=p.derived(lambda: f"Total: {n()}"), key="dyn_fb")
    """)
    _, ops = mount(source)
    live_props = {op["id"]: op["props"] for op in ops if op.get("op") == "set" and op.get("kind") == "component"}
    assert "fallback" not in live_props["k:static_fb"]
    assert "fallback" not in live_props["k:dyn_fb"]

    doc, stats = exporter.export_html(source, str(tmp_path / "app.py"), query={"n": ["4"]}, strict=True)
    assert not stats["warnings"]
    assert "CONTROL-293 &lt;script&gt;x&lt;/script&gt;" in doc
    assert "<script>x</script>" not in doc
    assert "Total: 4" in doc

    # A reactive fallback that resolves to None still fails strict export.
    none_src = textwrap.dedent("""
        import palier as p
        p.component("widget.mjs", props={"marker": "M"}, fallback=p.derived(lambda: None), key="empty_fb")
    """)
    with pytest.raises(exporter.ExportScriptError, match="k:empty_fb"):
        exporter.export_html(none_src, str(tmp_path / "app.py"), strict=True)

    # Non-string fallback is rejected immediately.
    bad_src = 'import palier as p\np.component("widget.mjs", fallback=123, key="bad_fb")\n'
    with pytest.raises(exporter.ExportScriptError, match="TypeError"):
        exporter.export_html(bad_src, str(tmp_path / "app.py"), strict=True)
