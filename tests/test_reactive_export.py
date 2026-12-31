"""CLI and programmatic HTML exports consume the latest committed native tree."""

import json
import sys
import textwrap
from types import SimpleNamespace

import palier.export as exporter
import pytest
from palier import __version__
from palier.cli import main


@pytest.fixture
def native_app(tmp_path):
    return tmp_path / "app.py"


def test_export_folds_replaced_views_tabs_and_commands_without_analysis(native_app, monkeypatch):
    seen = []
    monkeypatch.setitem(sys.modules, "_capture", SimpleNamespace(seen=seen))
    source = textwrap.dedent("""
        import asyncio, palier as p, _capture
        _capture.seen.append("mounted")
        p.page(title="Inspection <offline>",locale="fr")
        @p.query
        async def labels():
            await asyncio.sleep(0)
            return ["Nord","Sud"]
        region=p.select("Région",labels,key="region")
        @p.view
        def content():
            if region()=="Sud":
                p.text("visible </ScRiPt> <svg onload='x'>")
            else:
                p.text("retired branch")
        @p.command
        def write():
            _capture.seen.append("not allowed")
        p.button("Approuver",command=write,key="write")
        first,second=p.tabs(["A","B"],default="B")
        with first: p.text("eager A")
        with second: p.text("eager B")
        p.tabs({"Preview":lambda:p.text("preview"),"Danger":lambda:_capture.seen.append("hidden")},
                key="tabs",lazy=True)
    """)
    native_app.write_text('raise AssertionError("must use supplied source")', encoding="utf-8")
    html, stats = exporter.export_html(source, str(native_app), query={"region": ["Sud"]}, strict=True)
    assert seen == ["mounted"]
    assert stats["version"] == __version__ and not stats["warnings"]
    assert "retired branch" not in html and "visible &lt;/ScRiPt&gt;" in html
    assert "hidden panel" not in html and ">Danger</button>" not in html
    assert 'data-tab-idx="1">B</button>' in html and 'data-tab-panel="0" hidden>' in html
    assert "disabled>Approuver" in html and "connect-src" in html and "/fonts/" not in html
    with pytest.raises(ValueError, match="command"):
        exporter.export_html(source, str(native_app), query={"write": ["true"]})
    assert seen == ["mounted", "mounted"]


def test_export_arrow_filters_strict_clipping_and_lazy_parameters(native_app, monkeypatch):
    pytest.importorskip("polars")
    monkeypatch.setenv("PALIER_TABLE_SLICES", "1")
    native_app.write_text(
        textwrap.dedent("""
        import palier as p, polars as pl
        d=p.data(pl.DataFrame({"region":["A","A","B"],"v":[1,2,3]}))
        r=p.select("Region",d.distinct("region"),key="region")
        vue=d.where(region=r)
        a,b=p.tabs(["Summary","Details"],lazy=True,key="pages")
        @a
        def summary(): p.metric("Not included",vue.count())
        @b
        def details():
            p.bar(vue,x="region",y="v")
            t=p.table(vue,border=False)
            p.download("XLSX",data=t.filtered)
    """),
        encoding="utf-8",
    )
    out = native_app.with_suffix(".html")
    meta = exporter.export_script_to_html(
        native_app, out, query={"region": ["B"], "pages": ["Details"]}, strict=True
    )
    assert (meta["tables"], meta["charts"], meta["tables_meta"][0]["total_rows"]) == (1, 1, 1)
    html = out.read_text(encoding="utf-8")
    assert "Not included" not in html and "<td>B</td>" in html and "disabled>XLSX" in html
    with pytest.raises(exporter.ExportScriptError, match="truncated"):
        exporter.export_script_to_html(
            native_app, out, query={"pages": ["Details"]}, strict=True, max_table_rows=1
        )
    assert out.read_text(encoding="utf-8") == html


def test_export_first_stream_frame_and_cleanup(native_app, monkeypatch):
    events = []
    monkeypatch.setitem(sys.modules, "_capture", SimpleNamespace(events=events))
    code = textwrap.dedent("""
        import asyncio, _capture, palier as p
        @p.stream
        async def values():
            try:
                yield "first frame"
                await asyncio.Event().wait()
            finally:
                _capture.events.append("closed")
        p.text(values)
    """)
    doc, _ = exporter.export_html(code, str(native_app), strict=True)
    assert "first frame" in doc and events == ["closed"]


def test_export_async_timeout_failure_and_pending_do_not_publish(native_app):
    path = native_app.with_suffix(".html")
    for message, script in [
        ("offline error", "raise ValueError('offline error')"),
        ("pending", "from palier.reactive import Deferred\np.text(Deferred())"),
        (
            "did not settle",
            "import asyncio\n@p.query\nasync def q(): await asyncio.Event().wait()\np.text(q)",
        ),
    ]:
        native_app.write_text("import palier as p\n" + script, encoding="utf-8")
        with pytest.raises(exporter.ExportScriptError, match=message):
            exporter.export_script_to_html(native_app, path, timeout=0.1)
        assert not path.exists()


def test_explicit_cli_export_without_configuration(tmp_path, monkeypatch, capsys):
    script = tmp_path / "app.py"
    script.write_text(
        'import palier as p\nn=p.slider("N",key="n")\np.metric("Price",p.derived(lambda:n()*20))',
        encoding="utf-8",
    )
    target = tmp_path / "report.html"
    with pytest.raises(SystemExit) as result:
        main(
            [
                "export",
                "html",
                str(script),
                "--param",
                "n=4",
                "-o",
                str(target),
                "--json",
            ]
        )
    assert result.value.code == 0
    assert json.loads(capsys.readouterr().out)["version"] == __version__
    assert 'class="metric-value">80</div>' in target.read_text(encoding="utf-8")
