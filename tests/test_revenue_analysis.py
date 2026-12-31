"""Both layouts reconcile to the same underlying invoices."""

import ast
import itertools
from pathlib import Path

import pytest
from palier.export import export_html, export_script_to_html

EXAMPLES = Path(__file__).resolve().parents[1] / "examples" / "reactive"


@pytest.fixture
def dataset(monkeypatch):
    pl = pytest.importorskip("polars")
    monkeypatch.syspath_prepend(str(EXAMPLES))
    import revenue_analysis as analysis
    from sample_invoices import MONTHS

    return pl, analysis, MONTHS


def test_reconcile_postings_independently_for_all_months_and_segments(dataset):
    pl, analysis, months = dataset
    data = analysis.invoice_rows()
    # The baseline dimension changes neither invoices nor ordering.
    assert data.drop("territory", "band").equals(analysis.invoices())
    changes = data.filter(pl.col("region") != pl.col("territory"))
    assert changes.height == 6194 and changes["revenue"].sum() == 1514976
    assert set(changes.select("month", "region", "territory").iter_rows()) == {
        ("August 2026", "Central", "Island")
    }
    for segment in ("All", "Retail", "Wholesale"):
        invoice_rows = data if segment == "All" else data.filter(pl.col("segment") == segment)
        centre = invoice_rows.filter(pl.col("region") == "Central")
        rollup = centre.group_by("month", "invoice_date", "territory", "band").agg(
            invoices=pl.len(), amount=pl.sum("revenue")
        )
        # Check territory totals independently of application filters.
        published = dict(centre.group_by("month").agg(pl.sum("revenue")).iter_rows())
        stable = dict(
            invoice_rows.filter(pl.col("territory") == "Central")
            .group_by("month")
            .agg(pl.sum("revenue"))
            .iter_rows()
        )
        for a, b in itertools.permutations(months, 2):
            cas = analysis.Investigation.read(rollup, a, b)
            assert cas.change("reported") == published[a] - published[b]
            assert cas.change("constant") == stable[a] - stable[b]
            assert cas.change("reported") + cas.change("correction") == cas.change("constant")
            for mode in analysis.VIEWS:
                table = cas.contributions(mode)
                assert table["change"].sum() == cas.change(mode)
                series = cas.trend(mode, None)
                assert series["amount"].sum() == sum(entry.revenue for entry in cas.documents(mode))
                if mode == "correction":
                    assert series.height == (31 if "August 2026" in [a, b] else 0)
                    assert set(series["month"]) <= {"August"}


class App:
    def __init__(self, mount):
        self.session, self.ops = mount((EXAMPLES / "revenue_investigation.py").read_text(encoding="utf-8"))
        self.verify()

    def verify(self):
        self.session.settle()
        assert not [o for o in self.ops if o.get("kind") == "error"]
        assert not [o for o in self.ops if o.get("kind") == "button" and o["props"].get("error")]

    def read(self, key):
        return next(o["props"] for o in reversed(self.ops) if o.get("id") == "k:" + key and o["op"] == "set")

    def change(self, key, value):
        self.session.update(self.session.prepare({"k:" + key: value}, intent=str(len(self.ops))))
        self.verify()

    def choose(self, key, units):
        self.change(key, {"selection": {"rows": units}, "data_version": self.read(key)["data_version"]})


def test_change_scope_drill_down_and_back(dataset, mount):
    app = App(mount)
    assert app.read("constant")["value"] == "+3,761 €"
    assert app.read("reported")["value"] == "−1,511,215 €"
    assert app.read("day")["series"][0]["values"][-1] is None
    app.change("correction", True)
    assert app.read("correction")["value"] == "+1,514,976 €"
    assert len(app.read("day")["series"]) == 1
    assert app.read("day")["series"][0]["values"][0] == 45179
    app.choose("band", [app.read("band")["x"].index("4–5")])
    app.choose("day", [0])
    assert app.read("day")["series"][0]["values"][0] == 14558
    app.change("page", 1)
    assert app.read("side")["value"] == "August 2026"
    assert app.read("documents")["rows"] == 69
    app.change("page", 0)
    assert app.read("day")["value"]["selection"]["rows"] == [0]
    app.change("month", "August 2026")
    app.change("ref", "September 2026")
    assert app.read("correction")["value"] == "−1,514,976 €"
    assert app.read("constant")["value"] == "−3,761 €"
    assert sum(app.read("band")["series"][0]["values"]) == -1514976
    assert app.read("day")["series"][0]["values"][0] == 14558


def test_secondary_filters_empty_result_and_restore(dataset, mount):
    app = App(mount)
    app.change("correction", True)
    app.change("threshold", "€500 or more")
    app.change("returns", True)
    assert app.read("correction")["value"] == "+5,192 €"
    app.change("page", 1)
    assert app.read("documents")["rows"] == 8
    app.change("segment", "Retail")
    assert app.read("documents")["rows"] == 0
    app.change("page", 0)
    assert app.read("constant")["value"] == "—"
    app.change("segment", "All")
    assert app.read("day")["series"][0]["values"].count(0) > 20
    app.change("ref", "July 2026")
    assert app.read("correction")["value"] == "0 €"
    app.change("constant", True)
    app.change("ref", "August 2026")
    app.choose("day", [30])
    app.change("page", 1)
    assert app.read("documents")["rows"] == 0


def test_case_file_uses_logical_keys_not_visible_positions(dataset, mount):
    app = App(mount)
    app.change("correction", True)
    app.change("page", 1)
    assert app.read("add")["disabled"]
    app.choose("documents", [0, 1])
    app.change("add", True)
    assert app.read("add")["disabled"]
    app.choose("documents", [1, 2])
    app.change("add", True)
    app.change("segment", "Wholesale")
    app.change("page", 2)
    assert app.read("batch")["rows"] == 3
    assert app.read("remove")["disabled"]
    other = App(mount)
    other.change("page", 2)
    assert not any(o.get("id") == "k:batch" for o in other.ops)
    app.choose("batch", [0])
    app.change("remove", True)
    assert app.read("batch")["rows"] == 2
    app.choose("batch", [0, 1])
    app.change("remove", True)
    assert "k:batch" not in app.session.screen.controls


def test_filters_are_reactive_without_remount(mount):
    app, ops = mount("""
        import palier as p
        x = p.state("A")
        with p.filters("Title", subtitle=x) as f:
            with f.more("Scope", summary=x):
                p.select("Choice", ["A","B"], bind=x, key="x")
    """)
    app.settle()
    more = next(o for o in ops if o.get("props", {}).get("composition") == "more")
    assert more["props"]["summary"] == "A"
    ops.clear()
    app.update(app.prepare({"k:x": "B"}))
    app.settle()
    assert not any(o["op"] == "del" for o in ops)
    assert any(o.get("id") == more["id"] and o["props"]["summary"] == "B" for o in ops)


@pytest.mark.parametrize(
    "snippet",
    [
        "with p.filters() as f:\n    pass\nwith f.more('Misplaced'):\n    pass",
        "with p.filters() as f:\n    with f.more('  '):\n        pass",
    ],
)
def test_bad_disclosure(mount, snippet):
    _, ops = mount("import palier as p\n" + snippet)
    assert any(o.get("kind") == "error" for o in ops)


def test_composition_snapshot_escapes_summary_and_keeps_scope(tmp_path):
    html, result = export_html(
        """
import palier as p
with p.filters("Scope", span=3) as f:
    with f.more("Other <tags>", summary="A & B <tags>"):
        p.select("City", ["Lyon"])
""",
        str(tmp_path / "app.py"),
        strict=True,
    )
    assert not result["warnings"]
    assert '<details class="pal-more" open>' in html
    assert "Other &lt;tags&gt;" in html and "A &amp; B &lt;tags&gt;" in html and "Lyon" in html
    assert 'class="pal-compose" style="--pal-span:3;"' in html


def test_twenty_lines_standalone_with_just_a_csv(tmp_path):
    pytest.importorskip("polars")
    script = EXAMPLES / "retail.py"
    source = script.read_text(encoding="utf-8")
    assert len(source.splitlines()) <= 20
    tree = ast.parse(source)
    assert not any(isinstance(n, ast.ImportFrom) for n in ast.walk(tree))
    assert [a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names] == ["palier"]
    assert not any(isinstance(n, ast.Attribute) and n.attr in ("grid", "component") for n in ast.walk(tree))
    assert not any(
        isinstance(n, ast.keyword) and n.arg in ("span", "theme", "height") for n in ast.walk(tree)
    )
    (tmp_path / "retail.py").write_text(source, encoding="utf-8")
    (tmp_path / "retail.csv").write_bytes((EXAMPLES / "retail.csv").read_bytes())
    dest = tmp_path / "boutiques.html"
    result = export_script_to_html(tmp_path / "retail.py", dest, strict=True)
    html = dest.read_text(encoding="utf-8")
    assert not result["warnings"] and result["charts"] == 2 and result["tables_meta"][0]["rows"] == 360
    assert "94,943.00\u00a0€" in html and "39.36\u00a0€" in html
    for css in ("pal-filters", "pal-grid pal-metrics", "pal-analysis"):
        assert f'class="{css}"' in html
