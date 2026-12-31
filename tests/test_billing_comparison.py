"""Reference app: reconcile the displayed amounts with the invoices, not screenshots."""

import itertools
from pathlib import Path

import pytest
from palier.export import export_html

EXAMPLES = Path(__file__).resolve().parents[1] / "examples" / "reactive"


@pytest.fixture
def demo(monkeypatch, tmp_path):
    pl = pytest.importorskip("polars")
    monkeypatch.syspath_prepend(str(EXAMPLES))
    import billing_metrics as analysis
    import sample_invoices

    data = sample_invoices.invoices()
    parquet = tmp_path / "invoice_rows.parquet"
    data.write_parquet(parquet)
    monkeypatch.setattr(sample_invoices, "demo_file", lambda: parquet)
    grouped = data.group_by("month", "invoice_date", "region", "segment").agg(
        revenue=pl.sum("revenue"), customers=pl.len(), units=pl.sum("units"), returns=pl.sum("returns")
    )
    return analysis, grouped, data


def test_every_region_and_day_reconcile_in_both_directions(demo):
    l, grouped, data = demo
    # Ground truth uses the detailed invoices directly, without the app's grouping.
    for segment in ("All", "Retail", "Wholesale"):
        source = data if segment == "All" else data.filter(data["segment"] == segment)
        totals = {}
        for month in l.MONTHS:
            rows = source.filter(source["month"] == month)
            totals[month] = {
                "revenue": rows["revenue"].sum(),
                "customers": rows["customer_id"].n_unique(),
                "units": rows["units"].sum(),
                "returns": rows["returns"].sum(),
            }
        for a, b in itertools.permutations(l.MONTHS, 2):
            result = l.compare(grouped, a, b, segment, None)
            assert result.period.total == totals[a] and result.reference.total == totals[b]
            for key in l.METRICS:
                table = result.contributions(key)
                assert table["change"].sum() == totals[a][key] - totals[b][key]
                assert sum(day[key] for day in result.period.days.values()) == totals[a][key]
                if "August 2026" in (a, b):
                    corsica = table.filter(table["region"] == "Island").row(0, named=True)
                    assert corsica["August 2026"] is None and corsica["change_pct"] is None


def test_missing_month_is_neither_a_zero_rate_nor_the_national_total(demo):
    l, grouped, _ = demo
    for a, b in itertools.permutations(l.MONTHS[:2]):
        result = l.compare(grouped, a, b, "All", "Island")
        assert result.variation("revenue") is None
        assert result.series("revenue")["month"].unique().to_list() == ["September"]
        assert {result.period.value("revenue"), result.reference.value("revenue")} == {"—", "1,512,987 €"}
        centre = l.compare(grouped, a, b, "All", "Central")
        assert centre.variation("revenue") is None
        assert ("+1,772 €" if a == "September 2026" else "−1,772 €") in centre.warning("revenue")
        assert centre.contributions("revenue")["change_pct"].null_count() == 2
    assert l.invoice_date("September 2026", 31) is None
    assert l.invoice_date("July 2026", 31).isoformat() == "2026-07-31"


def test_drill_down_restore_and_remove_a_view(mount, demo):
    app, ops = mount((EXAMPLES / "billing_comparison.py").read_text(encoding="utf-8"))

    def latest(name):
        return next(o["props"] for o in reversed(ops) if o.get("id") == "k:" + name and o["op"] == "set")

    def change(name, value, intent=None):
        app.update(app.prepare({"k:" + name: value}, intent=intent))
        app.settle()
        assert not [o for o in ops if o.get("kind") == "error"]
        assert not [o for o in ops if o.get("kind") == "button" and o["props"].get("error")]

    def click(label):
        key = next(
            o["id"] for o in reversed(ops) if o.get("kind") == "button" and o["props"]["label"] == label
        )
        app.update(app.prepare({key: True}, intent=str(len(ops))))
        app.settle()

    def choose(key, x):
        props = latest(key)
        change(key, {"selection": {"rows": [props["x"].index(x)]}, "data_version": props["data_version"]})

    app.settle()
    assert latest("revenue")["value"] == "30,589,052 €"
    assert latest("revenue")["delta"] == "+29,187 € · 0.10%"
    assert latest("customers")["delta"] == "Stable"
    assert latest("returns")["delta_color"] == "inverse"
    assert latest("day")["reference"] == "June"
    assert latest("contributions")["highlight"] == {"chart": "k:region", "column": "region"}
    choose("region", "Central")
    choose("day", 1)
    assert latest("revenue")["value"] == "4,547,870 €"
    change("page", 1)
    assert latest("invoices")["rows"] == 625
    assert latest("invoices")["remember_columns"] == "billing.invoices"
    change("side", "June 2026")
    assert latest("invoices")["rows"] == 621
    change("page", 0)
    assert latest("day")["value"]["selection"]["rows"] == [0]
    change("returns", True)
    change("segment", "Wholesale")
    change("page", 1)
    assert latest("invoices")["rows"] == 1
    change("page", 2)
    change("save", {"k:name": "Central Wholesale"}, intent="first")
    click("Reset overview")
    assert latest("segment")["value"] == "All"
    click("Apply")
    assert latest("segment")["value"] == "Wholesale"
    change("page", 0)
    assert latest("returns")["active"]
    assert latest("region")["value"]["selection"]["rows"] == [latest("region")["x"].index("Central")]
    change("page", 2)
    click("Delete")
    change("page", 1)
    assert latest("invoices")["rows"] == 1
    click("Day: 1  ×")
    assert latest("invoices")["rows"] > 1


def test_an_absent_day_stays_empty_even_after_navigation(mount, demo):
    app, ops = mount((EXAMPLES / "billing_comparison.py").read_text(encoding="utf-8"))

    def read(key):
        return next(o["props"] for o in reversed(ops) if o.get("id") == "k:" + key and o["op"] == "set")

    app.settle()
    app.update(app.prepare({"k:ref": "July 2026"}))
    app.settle()
    series = read("day")
    assert series["x"][-1] == 31 and series["series"][0]["values"][-1] is None
    app.update(app.prepare({"k:day": {"data_version": series["data_version"], "selection": {"rows": [30]}}}))
    app.update(app.prepare({"k:page": 1}))
    app.settle()
    assert read("invoices")["rows"] == 0
    app.update(app.prepare({"k:side": "July 2026"}))
    app.settle()
    assert read("invoices")["rows"] > 0


def test_swapped_periods_and_personal_views_are_session_local(mount, demo):
    source = (EXAMPLES / "billing_comparison.py").read_text(encoding="utf-8")
    app, ops = mount(source)
    app.settle()

    def update(key, value, intent=None):
        app.update(app.prepare({"k:" + key: value}, intent=intent))
        app.settle()

    update("month", "June 2026")
    update("ref", "September 2026")
    update("page", 2)
    update("save", {"k:name": "Inversée"}, "one")
    other, independent = mount(source)
    other.settle()
    other.update(other.prepare({"k:page": 2}))
    other.settle()
    assert not any(o.get("props", {}).get("body") == "Inversée" for o in independent)
    for label in ("Reset overview", "Apply"):
        key = next(
            o["id"] for o in reversed(ops) if o.get("kind") == "button" and o["props"]["label"] == label
        )
        app.update(app.prepare({key: True}, intent=label))
        app.settle()
    update("page", 0)
    revenue = next(o["props"] for o in reversed(ops) if o.get("id") == "k:revenue" and o["op"] == "set")
    assert revenue["value"] == "30,559,865 €" and revenue["delta"] == "−29,187 € · 0.10%"


@pytest.mark.parametrize(
    ("expr", "expected"),
    [
        ('p.metric("m", 1, delta_color="ok")', "delta_color"),
        ('p.table([], remember_columns="")', "preference name"),
        ('p.table([], highlight="area")', "horizontal bar"),
        ('p.line([], x="x", y="y", reference="before")', "color="),
        (
            'g=p.bar(p.data([{"a":"N","b":1}]),x="a",y="b",horizontal=True,select="a"); p.table([{"x":1}],highlight=g)',
            "Missing highlight",
        ),
    ],
)
def test_bad_presentation_options(mount, error_detail, expr, expected):
    pytest.importorskip("polars")
    _, ops = mount("import palier as p\n" + expr)
    assert any(o.get("kind") == "error" and expected in error_detail(o) for o in ops)


def test_comparison_export_keeps_meaning_and_omits_interactions(tmp_path):
    source = """import palier as p
p.metric("Coût", 90, delta="−10", delta_color="inverse")
p.metric("Clients", 45, delta="Stable")
p.line([{"x":1,"y":2,"c":"A"},{"x":2,"y":4,"c":"A"},
        {"x":1,"y":3,"c":"B"},{"x":2,"y":1,"c":"B"}], x="x", y="y", color="c", reference="A")
"""
    html, _ = export_html(source, str(tmp_path / "app.py"), strict=True)
    assert 'class="delta good">↓ 10' in html and 'class="delta neutral">Stable' in html
    assert 'class="line s2" stroke-dasharray="5 5"' in html
    assert 'class="line s1" stroke-dasharray' not in html
