"""Application pages share declared state, never positions or detached controls."""

import textwrap

import pytest
from palier.export import export_html


def latest(ops, key):
    return next(op["props"] for op in reversed(ops) if op.get("id") == "k:" + key and op["op"] == "set")


def test_navigation_is_lazy_and_does_not_replay_intents(mount):
    app, ops = mount("""
        import palier as p
        p.page(title="Ventes")
        sector = p.select("Zone", ["Nord","Est"], key="zone")
        def home():
            p.page_link("Détail", label=p.derived(lambda: "Voir " + sector()))
            p.toggle("Local", key="local")
        def detail():
            p.metric("Périmètre", sector, key="summary")
        p.navigation({"Détail": detail, "Accueil": home}, default="Accueil")
    """)
    assert latest(ops, "page")["navigation"] and latest(ops, "page")["active_index"] == 1
    assert "k:summary" not in app.screen.ids
    assert not app.replayable({"k:page": 0})
    for invalid in [True, -1, 2, "Détail"]:
        with pytest.raises(ValueError):
            app.prepare({"k:page": invalid})
    app.update(app.prepare({"k:zone": "Est", "k:local": True}))
    link = next(op["props"] for op in reversed(ops) if op.get("kind") == "page_link")
    assert link["label"] == "Voir Est" and link["target"] == "Détail"
    size = app.graph_size
    for _ in range(5):
        app.update(app.prepare({"k:page": 0}))
        assert latest(ops, "summary")["value"] == "Est"
        assert "k:local" not in app.screen.controls
        with pytest.raises(ValueError):
            app.prepare({"k:local": True})
        app.update(app.prepare({"k:page": 1}))
        assert latest(ops, "local")["value"] is False
        assert app.graph_size == size


@pytest.mark.parametrize("kind", ["bar", "line", "area"])
def test_shared_typed_key_across_page_unmount_and_reordering(mount, kind):
    pytest.importorskip("polars")
    app, ops = mount(f"""
        import datetime as dt
        import palier as p
        data = p.data([{{"day":dt.date(2026,1,i),"n":i}} for i in [3,1,2]])
        day = p.state(p.Selection())
        def overview():
            p.{kind}(data, x="day", y="n", select="day", bind=day, key="source")
        def detail():
            p.metric("Sum", data.where(day=day).sum("n"), key="total")
            p.bar(data, x="day", y="n", select="day", bind=day, order="value", key="other")
            p.text(p.derived(lambda: str(day().keys)))
        p.navigation({{"Overview":overview, "Detail":detail}})
    """)

    def choose(key, rows):
        value = {"data_version": latest(ops, key)["data_version"], "selection": {"rows": rows}}
        assert not app.replayable({"k:" + key: value})
        app.update(app.prepare({"k:" + key: value}))

    with pytest.raises(ValueError):
        choose("source", [1, 2])
    choose("source", [0])
    app.update(app.prepare({"k:page": 1}))
    assert latest(ops, "total")["value"] == "1"
    assert latest(ops, "other")["value"]["selection"]["rows"] == [2]
    assert any(op.get("props", {}).get("body") == "(datetime.date(2026, 1, 1),)" for op in ops)
    choose("other", [0])
    app.update(app.prepare({"k:page": 0}))
    assert latest(ops, "source")["value"]["selection"]["rows"] == [2]
    choose("source", [])
    app.update(app.prepare({"k:page": 1}))
    assert latest(ops, "total")["value"] == "6"


@pytest.mark.parametrize(
    ("expr", "message"),
    [
        ("p.navigation([])", "mapping"),
        ('p.navigation({"A":home},default="B")', "Unknown default"),
        ('p.navigation({"A":home}); p.navigation({"B":home})', "root"),
        ('with p.card(): p.navigation({"A":home})', "root"),
        ('p.navigation({"A":lambda: p.page_link("B")})', "Unknown page"),
        ('p.navigation({" ":home})', "non-empty"),
        ('p.navigation({"A":42})', "synchronous"),
        ('p.bar([],x="x",y="y",bind=p.state(p.Selection()))', "select=x"),
        ('p.bar(p.data([{"x":1,"y":1}]),x="x",y="y",select="x",bind=p.state("A"))', "Selection"),
        ('p.bar(p.data([{"x":1,"y":1}]),x="x",y="y",select="x",bind=p.Selection())', "writable"),
    ],
)
def test_bad_navigation_and_selection_contracts(mount, error_detail, expr, message):
    if "p.data" in expr:
        pytest.importorskip("polars")
    _, ops = mount("import palier as p\ndef home(): pass\n" + expr)
    assert any(op.get("kind") == "error" and message in error_detail(op) for op in ops), ops


def test_snapshot_names_only_the_exported_page(tmp_path):
    source = textwrap.dedent("""
        import palier as p
        def home():
            p.text("Only overview")
            p.page_link("Détail & suivi", label="Open missing page")
        def detail():
            p.text("Only detail")
        p.navigation({"Accueil":home,"Détail & suivi":detail})
    """)
    for query, label, included, absent in [
        ({}, "Accueil", "Only overview", "Only detail"),
        ({"page": ["Détail & suivi"]}, "Détail &amp; suivi", "Only detail", "Only overview"),
    ]:
        html, _ = export_html(source, str(tmp_path / "app.py"), strict=True, query=query)
        assert f'class="page-name">{label}</div>' in html
        assert included in html and absent not in html and "Open missing page" not in html
        assert 'role="tablist"' not in html


def test_pending_metric_keeps_its_label_and_target(mount):
    app, ops = mount("""
        import palier as p
        @p.query
        async def amount():
            return 25
        p.metric("Total", amount, key="total")
    """)
    assert latest(ops, "total")["target"] == "metric"
    assert latest(ops, "total")["label"] == "Total"
    app.settle()
    assert latest(ops, "total")["value"] == "25"
