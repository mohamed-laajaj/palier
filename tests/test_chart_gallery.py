"""Regressions on the observations the user can see and filter, not just chart kinds."""

import math
import re
from collections import Counter

import pytest
from palier.charts import chart_props
from palier.export import _render_chart_svg, export_html

pytest.importorskip("polars")


def latest(ops, key):
    errors = [op["props"]["body"] for op in ops if op.get("kind") == "error"]
    assert not errors, errors
    return next(op["props"] for op in reversed(ops) if op.get("id") == "k:" + key and op["op"] == "set")


def choose(app, ops, key, index):
    version = latest(ops, key)["data_version"]
    value = {"data_version": version, "selection": {"rows": [] if index is None else [index]}}
    app.update(app.prepare({"k:" + key: value}))
    app.settle()


def test_reference_and_target_are_reactive_without_selection(mount):
    app, ops = mount("""
        import palier as p
        r = p.select("Base", ["N-1","N"], key="base")
        b = p.number("Budget", 30, key="budget")
        p.line([dict(x=2,y=15,s="N"),dict(x=1,y=12,s="N-1"),dict(x=1,y=10,s="N")],
               x="x", y="y", color="s", reference=r, y_ref=b, label="Budget", format="EUR", key="chart")
    """)
    assert latest(ops, "chart")["reference"] == "N-1"
    app.update(app.prepare({"k:base": "N", "k:budget": 42}))
    app.settle()
    out = latest(ops, "chart")
    assert (out["x"], out["reference"], out["y_ref"]) == ([1, 2], "N", 42)
    assert out["series"][-1] == {"name": "N", "values": [10, 15]}
    assert "Budget · 42" in _render_chart_svg(out)


def test_decimation_excludes_non_finite_extrema_and_sorts():
    rows = [{"x": i, "v": float(i % 10)} for i in range(5000)]
    for i, v in enumerate([math.nan, 99999.0, -50000.0, math.inf, 12345.0, -12345.0], 300):
        rows[i]["v"] = v
    out = chart_props("line", rows[::-1], "x", "v", None, "", "", 300, sort=True)
    assert out["x"] == sorted(out["x"])
    assert {99999.0, -50000.0, 12345.0, -12345.0} <= set(out["series"][0]["values"])
    assert "5000" in out["notice"]
    assert chart_props("area", rows[:3][::-1], "x", "v", None, "", "", 300, sort=False)["x"] == [2, 1, 0]


def test_bar_order_is_total_not_largest_slice_and_preserves_filter_domain(mount):
    app, ops = mount("""
        import palier as p
        d = p.data([dict(x=x, y=y, s=s) for x,y,s in [("A",50,"a"),("A",50,"b"),("B",60,"a"),("C",104,"a"),("C",2,"b")]])
        b = p.bar(d, x="x", y="y", color="s", order="value", select="x", stacked=False, key="b")
        p.bar(d, x="x", y="y", color="s", order="value", stacked="percent", key="pct")
        p.area(d, x="x", y="y", color="s", stacked=False, format="0.1%", key="area")
        p.metric("Montant", b.filtered.sum("y"), key="total")
    """)
    app.settle()
    b = latest(ops, "b")
    assert b["x"] == ["C", "A", "B"] and b["stacked"] is False
    assert [s["values"] for s in b["series"]] == [[104, 50, 60], [2, 50, None]]
    assert latest(ops, "area")["stacked"] is False
    norm = latest(ops, "pct")
    assert norm["series"][0]["values"] == [104 / 106, 0.5, 1.0]
    assert norm["series"][0]["raw"] == [104, 50, 60]
    choose(app, ops, "b", 1)
    assert latest(ops, "total")["value"] == "100"


def test_point_sampling_is_permutation_invariant_unbiased_and_keeps_bubble_keys():
    rows = [{"x": i, "y": [0, 50, 50, 50, 100][i % 5], "size": i + 1, "id": f"p{i}"} for i in range(10000)]

    def payload(rows):
        return chart_props("scatter", rows, "x", "y", None, "", "", 300, size="size", point_key="id")

    sample = payload(rows)
    assert sample == payload(rows[::-1])
    counts = Counter(sample["series"][0]["values"])
    assert 2200 < counts[50] < 2600
    assert sample["population"] == 10_000 and len(sample["x"]) == 4000
    for i, size, key in zip(sample["x"], sample["sizes"], sample["point_keys"], strict=True):
        assert key == f"p{i}" and size == i + 1


@pytest.mark.parametrize(("size", "expected"), [("r", [3, 14, 3.5]), (81, [9] * 3), (None, [4.5] * 3)])
def test_scatter_radii_offline(size, expected):
    rows = [{"x": 1, "y": y, "r": r} for y, r in enumerate([1, 10, None])]
    out = chart_props("scatter", rows, "x", "y", None, "", "", 300, size=size)
    assert [float(v) for v in re.findall(r' r="([\d.]+)"', _render_chart_svg(out))] == expected


def test_new_domains_drill_down_without_changing_population(mount):
    app, ops = mount("""
        import palier as p
        d = p.data([dict(id=i, x=a, y=b, v=v) for i,(a,b,v) in enumerate(
            [("A","N",0),("A","N",2),("B","N",4),("B","S",6),("B","S",8),("C","S",None)])])
        h = p.histogram(d, x="v", bins=4, select="v", key="h")
        m = p.heatmap(d, x="x", y="y", value="v", select=("x","y"), key="m")
        s = p.scatter(d, x="v", y="id", select="id", key="s")
        for key, chart in [("hist",h),("matrix",m),("point",s)]:
            p.metric(key, chart.filtered.count(), key=key)
    """)
    app.settle()
    matrix = latest(ops, "m")
    assert matrix["cells"] == [[0, 1, -1], [-1, 2, 3]]
    assert matrix["series"][0]["values"] == [2, 4, 14, None]
    hist = latest(ops, "h")
    assert hist["edges"] == [0, 2, 4, 6, 8] and hist["excluded"] == 1
    assert hist["series"][0]["values"] == [1, 1, 1, 2]
    for key, i, metric, count in [("m", 2, "matrix", 2), ("h", 1, "hist", 1), ("h", 3, "hist", 2),
                                  ("s", 0, "point", 1), ("h", None, "hist", 6), ("m", None, "matrix", 6)]:
        choose(app, ops, key, i)
        assert latest(ops, metric)["value"] == str(count)
        assert "k:" + key in latest(ops, metric)["filter_sources"]


def test_waterfall_bullet_constant_and_empty_histogram(mount):
    app, ops = mount("""
        import palier as p
        d = p.data([dict(a="First",v=-10,t=1),dict(a="Second",v=3,t=0)])
        w = p.waterfall(d, x="a", y="v", start=6, select="a", key="w")
        p.bullet(d, x="a", y="v", target="t", key="b")
        p.histogram([dict(x=5),dict(x=5)], x="x", key="constant")
        p.histogram([dict(x=None)], x="x", key="empty")
        p.metric("Écart", w.filtered.sum("v"), key="delta")
    """)
    app.settle()
    bridge = latest(ops, "w")
    assert bridge["end"] == -1 and bridge["series"][1]["values"] == [-4, -1]
    assert latest(ops, "b")["series"][1]["values"] == [1, 0]
    assert latest(ops, "constant")["series"][0]["values"] == [2]
    assert latest(ops, "empty")["x"] == []
    choose(app, ops, "w", 1)
    assert latest(ops, "delta")["value"] == "3"


def test_plotly_cached_once_across_sessions_and_strict_offline(tmp_path, mount):
    pytest.importorskip("plotly")
    from palier.ui.extras import _plotly_asset

    _plotly_asset.cache_clear()
    code = """import palier as p
import plotly.graph_objects as go
fig=go.Figure(go.Bar(x=["</script><img src=x>"],y=[10]))
p.plotly(fig, height=235)
fig=go.Figure(fig).update_layout(height=710)
p.plotly(fig)
"""
    for _ in range(2):
        app, ops = mount(code)
        app.settle()
        refs = [op["props"]["ref"] for op in ops if op.get("kind") == "plotly"]
        assert len(refs) == 2 and refs[0] == refs[1]
        assert [op["props"]["height"] for op in ops if op.get("kind") == "plotly"] == [235, 710]
    doc, stats = export_html(code, str(tmp_path / "demo.py"), strict=True)
    assert not stats["warnings"] and doc.count("application/json\" data-plotly-figure>") == 2
    assert doc.count("<noscript>Enable JavaScript to display this Plotly chart.") == 2
    for height in (235, 710):
        assert f'class="pal-extension" style="height:{height}px"' in doc
    assert _plotly_asset.cache_info().misses == 1
    assert doc.count("plotly.js v") == 1 and "</script><img src=x>" not in doc
    assert "<script src=" not in doc and "connect-src" in doc


def test_plotly_raw_dict_skips_template_bloat_and_isolates_invalid_figures(tmp_path, mount):
    pytest.importorskip("plotly")
    code = """import datetime as dt, palier as p
p.plotly(
    {"data": [{"type": "bar", "x": [dt.date(2026, 1, 1), dt.date(2026, 1, 2)], "y": [1.0, float("nan")]}],
     "layout": {"height": 410}},
    key="raw",
)
p.plotly({"data": [], "layout": None}, height=280, key="null_layout")
p.plotly(42, key="bad")
p.text("still-alive")
"""
    app, ops = mount(code)
    app.settle()
    by_id = {op["id"]: op for op in ops if op["op"] == "set"}
    raw = by_id["k:raw"]["props"]
    assert raw["height"] == 410
    assert raw["figure"]["data"][0]["y"] == [1.0, None]
    assert "template" not in raw["figure"].get("layout", {})
    assert by_id["k:null_layout"]["props"]["height"] == 280
    assert by_id["k:bad"]["kind"] == "error"
    assert any(op.get("kind") == "text" and op["props"]["body"] == "still-alive" for op in ops)
    valid = """import palier as p
p.plotly({"data": [{"type": "bar", "x": ["A"], "y": [3]}], "layout": {"height": 320}}, key="raw")
"""
    import json

    doc, stats = export_html(valid, str(tmp_path / "raw.py"), strict=True)
    marker = '<script type="application/json" data-plotly-figure>'
    embedded = json.loads(doc.split(marker, 1)[1].split("</script>", 1)[0])
    assert not stats["warnings"] and embedded["height"] == 320
    assert "template" not in embedded["figure"].get("layout", {})


def test_plotly_retains_asset_ref_across_pending_and_error_without_retransfer(mount):
    pytest.importorskip("plotly")
    app, ops = mount("""
        import asyncio
        import palier as p

        mode = p.select("Mode", ["a", "b", "fail"], key="mode")

        @p.query(inputs={"mode": mode})
        async def series(mode):
            await asyncio.sleep(0.01)
            if mode == "fail":
                raise ValueError("temporary")
            return [1, 2] if mode == "a" else [3, 4]

        p.plotly(
            p.derived(lambda: {"data": [{"type": "bar", "x": ["x", "y"], "y": series()}]}),
            key="plot",
        )
    """)
    asset_ops = [op for op in ops if op["op"] == "asset"]
    assert len(asset_ops) == 1
    ref = asset_ops[0]["ref"]
    # Initial mount is pending: spinner already carries asset_ref.
    first_set = next(op for op in ops if op.get("id") == "k:plot" and op["op"] == "set")
    assert first_set["kind"] == "spinner" and first_set["props"]["asset_ref"] == ref

    app.settle()
    assert latest(ops, "plot")["ref"] == ref

    # Async refresh: spinner -> plotly without re-emitting the Plotly bundle.
    ops.clear()
    app.update(app.prepare({"k:mode": "b"}))
    waiting = next(op for op in ops if op.get("id") == "k:plot" and op["op"] == "set")
    assert waiting["kind"] == "spinner" and waiting["props"]["asset_ref"] == ref
    app.settle()
    assert latest(ops, "plot")["ref"] == ref
    assert not any(op["op"] == "asset" for op in ops)

    # Recoverable error: error leaf carries asset_ref, recovery does not re-emit asset.
    ops.clear()
    app.update(app.prepare({"k:mode": "fail"}))
    app.settle()
    failed = next(op for op in reversed(ops) if op.get("id") == "k:plot" and op["op"] == "set")
    assert failed["kind"] == "error" and failed["props"]["asset_ref"] == ref
    app.update(app.prepare({"k:mode": "a"}))
    app.settle()
    assert next(op for op in reversed(ops) if op.get("id") == "k:plot")["kind"] == "plotly"
    assert not any(op["op"] == "asset" for op in ops)


def test_raw_bar_totals_and_linked_point_target(mount):
    app, ops = mount("""
        import palier as p
        d = [dict(x="A", s="un", v=50), dict(x="A", s="deux", v=50), dict(x="B", s="un", v=60)]
        p.bar(d, x="x", y="v", color="s", order="value", key="raw")
        budget = p.number("Objectif", 3, key="budget")
        p.scatter(p.data([dict(id="p1", x=1, y=2)]), x="x", y="y", y_ref=budget, label="Budget",
                  select="id", key="points")
    """)
    app.settle()
    assert latest(ops, "raw")["x"] == ["A", "B"]
    assert latest(ops, "points")["y_ref"] == 3
    choose(app, ops, "points", 0)
    app.update(app.prepare({"k:budget": 17}))
    app.settle()
    assert latest(ops, "points")["y_ref"] == 17
    assert latest(ops, "points")["value"]["selection"]["rows"] == [0]


@pytest.mark.parametrize(("expr", "message"), [
    ('p.histogram(d, x="v", bins=0)', "bins"),
    ('p.scatter(d, x="x", y="v", select="x")', "unique"),
    ('p.bar(d, x="x", y="v", color="s", stacked="percent")', "non-negative"),
    ('p.line(d, x="x", y="v", y_ref=float("nan"))', "finite"),
    ('p.heatmap(d, x="x", y="s", value="v", select="x")', "select="),
])
def test_bad_inputs_fail_explicitly(mount, error_detail, expr, message):
    app, ops = mount("import palier as p\nd = p.data([dict(x=0,s='a',v=-1),dict(x=0,s='b',v=2)])\n" + expr)
    app.settle()
    assert any(o.get("kind") == "error" and message in error_detail(o) for o in ops)


def test_laboratory_balances_and_strict_snapshot(tmp_path, mount):
    from pathlib import Path

    source = (Path(__file__).parents[1] / "examples/reactive/charts.py").read_text()
    app, ops = mount(source)
    app.settle()
    line = latest(ops, "revenue")
    bridge = latest(ops, "bridge")
    offers = latest(ops, "products")
    matrix = latest(ops, "differences")
    assert line["series"][0]["values"][-2:] == [bridge["start"], bridge["end"]]
    assert sum(offers["series"][0]["values"]) == bridge["end"]
    assert sum(offers["series"][1]["values"]) == line["y_ref"]
    assert sum(matrix["series"][0]["values"][3::4]) == bridge["end"] - line["y_ref"]
    assert sum(latest(ops, "bands")["series"][0]["values"]) == 120
    doc, stats = export_html(source, str(tmp_path / "demo.py"), strict=True)
    assert stats["charts"] == 16 and not stats["warnings"]
    assert doc.count('type="application/json" data-native-chart') == 16
    assert doc.count('script type="module"') == 1 and 'import { chartDownload }' not in doc


@pytest.mark.parametrize("n", [4000, 4001, 5000])
def test_gaps_preserved_per_series_and_on_original_daily_axis(mount, tmp_path, n):
    code = f"""from datetime import date, timedelta
import palier as p
rows = [dict(day=date(2000,1,1)+timedelta(days=i+(5 if i>=3000 else 0)),
             v=None if 1000<=i<1030 else i, w=None if 2000<=i<2010 else i)
        for i in range({n})]
p.line(rows, x="day", y=["v","w"], cadence="day", key="series")
p.area(rows, x="day", y="v", cadence="day", key="area")
d = p.data(rows)
picked = p.line(d, x="day", y="v", select="day", cadence="day", key="pick")
p.text(p.derived(lambda: str(picked.selection().keys)))
"""
    app, ops = mount(code)
    app.settle()
    out = latest(ops, "series")
    assert len(out["x"]) <= 4000
    assert [out["series"][0]["values"][b] for b in out["breaks"]] == [3000]
    for series, gap in zip(out["series"], (1000, 2000), strict=True):
        assert series["values"][series["values"].index(gap - 1) + 1] is None
    assert _render_chart_svg(out).count('<path class="line s') == 6
    assert _render_chart_svg(latest(ops, "area")).count('<path class="line s') == 3
    pick = latest(ops, "pick")
    i, = pick["breaks"]
    choose(app, ops, "pick", i)
    from datetime import date
    assert str((date.fromisoformat(pick["x"][i]),)) in [op["props"]["body"] for op in ops if op.get("kind") == "text"]
    doc, _ = export_html(code, str(tmp_path / "app.py"))
    assert doc.count('<path class="line s') == 12


def test_chart_sum_keeps_unobserved_groups_but_not_real_zero(mount):
    pytest.importorskip("duckdb")
    app, ops = mount("""
        import palier as p
        d = p.data([dict(x=i,y=v) for i,v in [(1,10),(2,None),(3,0),(4,None),(4,20)]])
        db = p.sql.query(p.sql.duckdb(database=":memory:"),
            "SELECT * FROM (VALUES (1,10),(2,NULL),(3,0),(4,NULL),(4,20)) AS t(x,y)")
        for key,source in (("local",d), ("sql",db)):
            p.line(source, x="x", y="y", key=key)
            p.metric("sum", source.where(x=2).sum("y"), key=key+"sum")
        p.line(p.data([dict(x=1,y=None)]), x="x", y="y", key="empty")
    """)
    app.settle()
    for key in ("local","sql"):
        assert latest(ops, key)["series"][0]["values"] == [10, None, 0, 20]
        assert float(latest(ops, key+"sum")["value"]) == 0
    assert latest(ops, "empty")["series"][0]["values"] == [None]


def test_dense_daily_continuity_and_explicit_gap_overflow():
    from datetime import date, timedelta

    from palier.errors import PalierError
    days = [{"x": date(2000, 1, 1) + timedelta(days=i), "y": i} for i in range(5000)]
    assert chart_props("line", days, "x","y",None,"","",300,cadence="day")["breaks"] == []
    for row in days[::2]:
        row["y"] = None
    with pytest.raises(PalierError, match="gaps"):
        chart_props("line", days, "x","y",None,"","",300,cadence="day")
