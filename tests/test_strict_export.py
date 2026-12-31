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


# ---------------------------------------------------------------------------
# PAL-063: Offline Markdown parity & honest degradation warnings (0-JS)
# ---------------------------------------------------------------------------


def test_markdown_export_renders_gfm_and_inline_parity_without_js(tmp_path):
    md = textwrap.dedent("""
        # Heading 1
        #### Deep heading 4
        ###### Leaf heading 6

        Status: ~~deprecated~~, **bold**, __strong__, *italic*, _emph_, `x < 2`, :orange[alert], :blue-background[tag], :rainbow[prism], $E=mc^2$, :rocket:

        See [docs](https://example.org/docs) and [jump](#sec).

        ---

        ```python
        if a < b and ~~keep~~:
            print("<tag>")
        ```

        | Region | Amount | Share |
        | :--- | :---: | ---: |
        | North | 100 | **40%** |
        | South | 150 | ~~old~~ 60% |

        - [x] Exported cleanly
        - [ ] Review metrics
        3. Third step
        4. Fourth step

        > Quoted line 1
        > Quoted **line 2**
    """).strip()
    source = f"import palier as p\np.markdown({md!r})\n"
    doc, stats = exporter.export_html(source, str(tmp_path / "app.py"), strict=True)
    assert not stats["warnings"]
    assert "<h1>Heading 1</h1>" in doc
    assert "<h4>Deep heading 4</h4>" in doc
    assert "<h6>Leaf heading 6</h6>" in doc
    assert "<del>deprecated</del>" in doc and "~~deprecated~~" not in doc
    assert "<strong>bold</strong>" in doc and "<strong>strong</strong>" in doc
    assert "<em>italic</em>" in doc and "<em>emph</em>" in doc
    assert "<code>x &lt; 2</code>" in doc
    assert 'class="md-color"' in doc and 'class="md-badge"' in doc and 'class="md-rainbow"' in doc
    assert '<span class="md-math">E=mc^2</span>' in doc
    assert "🚀" in doc
    assert '<a href="https://example.org/docs" rel="noreferrer">docs</a>' in doc
    assert '<a href="#sec">jump</a>' in doc
    assert "<hr>" in doc
    assert "<pre><code>if a &lt; b and ~~keep~~:\n    print(&quot;&lt;tag&gt;&quot;)</code></pre>" in doc
    assert '<table class="md-table">' in doc
    assert '<th scope="col" style="text-align:center">Amount</th>' in doc
    assert '<th scope="col" style="text-align:right">Share</th>' in doc
    assert '<td style="text-align:right"><del>old</del> 60%</td>' in doc
    assert '<li class="md-task"><input type="checkbox" checked disabled aria-label="Done"> Exported cleanly</li>' in doc
    assert '<li class="md-task"><input type="checkbox" disabled aria-label="To do"> Review metrics</li>' in doc
    assert '<ol start="3"><li>Third step</li><li>Fourth step</li></ol>' in doc
    assert "<blockquote>" in doc and "Quoted <strong>line 2</strong>" in doc


def test_markdown_export_escapes_html_blocks_unsafe_links_and_warns_images(tmp_path):
    safe_md = (
        "Raw <script>alert(1)</script> and <img src=x onerror=1>\n"
        "Unsafe [click](javascript:alert(1)) and [data](data:text/html,boom) and ![bad](javascript:alert(1))"
    )
    safe_source = f"import palier as p\np.markdown({safe_md!r})\n"
    doc, stats = exporter.export_html(safe_source, str(tmp_path / "app.py"), strict=True)
    assert not stats["warnings"]
    assert "<script>alert(1)</script>" not in doc and "&lt;script&gt;alert(1)&lt;/script&gt;" in doc
    assert "<img " not in doc and "javascript:" not in doc and "data:text/html" not in doc
    assert "Unsafe click and data and bad" in doc

    img_source = 'import palier as p\np.markdown("Chart: ![Revenue trend](https://example.org/chart.png)")\n'
    doc_normal, stats_normal = exporter.export_html(img_source, str(tmp_path / "app.py"), strict=False)
    assert any("image" in w.lower() for w in stats_normal["warnings"])
    assert "https://example.org/chart.png" not in doc_normal
    assert "Chart: Revenue trend" in doc_normal

    out = tmp_path / "strict_img.html"
    script = tmp_path / "img_app.py"
    script.write_text(img_source, encoding="utf-8")
    with pytest.raises(exporter.ExportScriptError, match="(?i)image"):
        exporter.export_script_to_html(script, out, strict=True)
    assert not out.exists()


# ---------------------------------------------------------------------------
# PAL-064: Table aria-sort and tabs/tabpanel ARIA relationships in export
# ---------------------------------------------------------------------------


def test_exported_table_and_tabs_have_valid_aria_structure(tmp_path):
    source = textwrap.dedent("""
        import palier as p
        p.table([{"Region": "North", "Amount": 20}, {"Region": "South", "Amount": 10}])
        t1, t2 = p.tabs(["Overview", "Detail"])
        with t1:
            p.text("Panel overview")
        with t2:
            p.text("Panel detail")
        a, b = p.tabs(["Alpha", "Beta"], default="Beta")
        with a:
            p.text("Panel alpha")
        with b:
            p.text("Panel beta")
        p.toggle("Archived", value=True)
    """)
    doc, stats = exporter.export_html(source, str(tmp_path / "app.py"), strict=True)
    assert not stats["warnings"]

    # Table headers carry scope="col" and aria-sort on <th>, never on <button>.
    assert '<th scope="col" aria-sort="none"><button type="button" data-col="0">Region</button></th>' in doc
    assert '<th scope="col" aria-sort="none" class="number"><button type="button" data-col="1">Amount</button></th>' in doc
    assert "button[aria-sort" not in doc
    assert "th[aria-sort=ascending] button::after" in doc
    assert "th[aria-sort=descending] button::after" in doc
    assert "data-sort-status" in doc

    # Every tab and tabpanel has unique, reciprocally wired id / aria-controls / aria-labelledby.
    tab_tags = re.findall(r'<button\b[^>]*role="tab"[^>]*>', doc)
    panel_tags = re.findall(r'<div\b[^>]*role="tabpanel"[^>]*>', doc)
    assert len(tab_tags) == 4 and len(panel_tags) == 4

    tab_ids: list[str] = []
    panel_ids: list[str] = []
    for tab_tag, panel_tag in zip(tab_tags, panel_tags, strict=True):
        tid = re.search(r'\bid="([^"]+)"', tab_tag)
        ctrl = re.search(r'\baria-controls="([^"]+)"', tab_tag)
        pid = re.search(r'\bid="([^"]+)"', panel_tag)
        labelled = re.search(r'\baria-labelledby="([^"]+)"', panel_tag)
        assert tid and ctrl and pid and labelled
        assert ctrl.group(1) == pid.group(1)
        assert labelled.group(1) == tid.group(1)
        tab_ids.append(tid.group(1))
        panel_ids.append(pid.group(1))
    assert len(set(tab_ids)) == 4 and len(set(panel_ids)) == 4

    # Static disabled toggle keeps native checkbox semantics without fake interactive switch role.
    assert 'role="switch"' not in doc


@pytest.mark.parametrize("line", [
    'p.markdown("![Trend](//example.org/chart.svg)")',
    'p.title("![Trend](https://example.org/chart.svg)")',
    'p.callout("![Trend](chart.svg)")',
    'p.markdown("[Trend](./ready)")',
    'p.input("![Trend](/chart.svg)")',
])
def test_markdown_losses_outside_body_and_relative_targets(tmp_path, line):
    script = tmp_path / "report.py"
    source = f"import palier as p\n{line}\n"
    script.write_text(source, encoding="utf-8")
    page, stats = exporter.export_html(source, str(script))
    assert "Trend" in page and stats["warnings"]
    assert 'href="./ready"' not in page and "chart.svg" not in page
    report = tmp_path / "report.html"
    report.write_bytes(b"previous")
    with pytest.raises(exporter.ExportScriptError, match="Markdown"):
        exporter.export_script_to_html(script, report, strict=True)
    assert report.read_bytes() == b"previous"
