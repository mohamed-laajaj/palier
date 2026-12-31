"""Observe what crosses the engine boundary, then exercise the real linked filters."""

import sys
from dataclasses import replace
from types import SimpleNamespace

import pyarrow as pa
import pytest
import test_postgres_result
from palier import sql
from palier.charts import MAX_POINTS
from palier.dataset import Dataset
from palier.export import _render_chart_svg
from palier.user import UserContext

pl = pytest.importorskip("polars")
dsn = test_postgres_result.dsn  # Share the ephemeral PostgreSQL fixture.


def latest(ops, key):
    errors = [op["props"]["body"] for op in ops if op.get("kind") == "error"]
    assert not errors, errors
    return next(op["props"] for op in reversed(ops) if op.get("id") == "k:" + key and op["op"] == "set")


def choose(app, ops, key, index):
    version = latest(ops, key)["data_version"]
    value = {"data_version": version, "selection": {"rows": [index] if index is not None else []}}
    app.update(app.prepare({"k:" + key: value}))
    app.settle(15)


@pytest.fixture
def warehouse(tmp_path, monkeypatch):
    duckdb = pytest.importorskip("duckdb")
    path = tmp_path / "plots.db"

    def install(query, **options):
        with duckdb.connect(str(path)) as db:
            db.execute("CREATE VIEW facts AS " + query)
        source = sql.duckdb("facts", database=path, **options)
        calls = []

        async def observe(statement, ctx):
            result = await source.fetch(statement, ctx)
            if not statement.schema_only:
                calls.append((statement, result.num_rows, result.column_names))
            return result

        monkeypatch.setitem(sys.modules, "_facts", SimpleNamespace(source=replace(source, fetch=observe)))
        return calls

    return install


def test_sql_returns_only_cells_bins_and_sample_and_links_original_rows(mount, warehouse):
    calls = warehouse("""
        SELECT i AS id, i%5 AS region, i%12 AS mois, i%1000 AS ca, (i%10)+1 AS volume, 'private' AS unused
        FROM range(150000) t(i)
    """)
    app, ops = mount("""
        import palier as p, _facts
        d = p.data(_facts.source)
        m = p.heatmap(d, x="region", y="mois", value="ca", select=("region","mois"), key="m")
        h = p.histogram(d, x="ca", bins=10, select="ca", key="h")
        s = p.scatter(d, x="id", y="ca", color="region", size="volume", select="id", key="s")
        p.metric("Rows", m.filtered.count(), key="rows")
        p.metric("Sales", h.filtered.sum("ca"), key="sales")
        p.metric("Point", s.filtered.sum("id"), key="point")
    """)
    app.settle(15)
    assert sorted(count for _, count, _ in calls if count > 1) == [10, 60, MAX_POINTS]
    assert all("unused" not in names for _, _, names in calls)
    matrix, hist, sample = (latest(ops, k) for k in ("m", "h", "s"))
    assert sum(matrix["series"][0]["values"]) == sum(range(1000)) * 150
    assert hist["series"][0]["values"] == [15000] * 10
    assert sample["population"] == 150000 and "4000" in sample["notice"]
    assert min(sample["x"]) < 2000 and max(sample["x"]) > 148000
    assert len(set(sample["point_keys"])) == MAX_POINTS
    choose(app, ops, "m", 15)
    assert latest(ops, "rows")["value"] == "2500"
    choose(app, ops, "h", 9)
    assert latest(ops, "sales")["value"] == str(sum(range(900, 1000)) * 150)
    choose(app, ops, "s", 42)
    assert latest(ops, "point")["value"] == sample["point_keys"][42] == str(sample["x"][42])
    assert sample["sizes"][42] == sample["x"][42] % 10 + 1


def test_polars_lazy_reductions_precede_collection_even_without_p_data(mount, monkeypatch):
    reads = []
    collect = Dataset._collect

    def observe(self, lazy, scan):
        result = collect(self, lazy, scan)
        reads.append((result.height, result.columns))
        return result

    monkeypatch.setattr(Dataset, "_collect", observe)
    app, ops = mount("""
        import palier as p, polars as pl
        i = pl.col("id")
        d = pl.DataFrame({"id": range(500000)}).lazy().with_columns(
            region=i%5, mois=i%12, ca=i%1000, unused=i*3)
        p.heatmap(p.data(d), x="region", y="mois", value="ca", key="m")
        p.histogram(d, x="ca", bins=10, key="h")
        p.scatter(p.data(d), x="id", y="ca", select="id", key="s")
    """)
    app.settle()
    assert sum(latest(ops, "m")["series"][0]["values"]) == sum(range(1000)) * 500
    assert latest(ops, "h")["series"][0]["values"] == [50000] * 10
    assert latest(ops, "s")["population"] == 500000
    assert sorted(count for count, _ in reads) == [10, 60, MAX_POINTS]
    assert all("unused" not in names for _, names in reads)


def test_histogram_intervals_and_null_matrix_keys_match_across_engines(mount, warehouse):
    warehouse("""
        SELECT i AS seq, CASE WHEN i < 2 THEN NULL ELSE 'B' END AS x, 'P' AS y, v
        FROM (VALUES (0,0.), (1,0.3), (2,1.), (3,0.7), (4,0.29), (5,0.58),
                     (6,NULL), (7,'nan'::DOUBLE), (8,'inf'::DOUBLE), (9,'-inf'::DOUBLE)) AS t(i,v)
    """)
    app, ops = mount("""
        import palier as p, _facts
        rows = [dict(x=None if i<2 else "B",y="P",v=v) for i,v in enumerate(
            [0.,.3,1.,.7,.29,.58,None,float("nan"),float("inf"),float("-inf")])]
        for k,d in [("raw",rows),("local",p.data(rows)),("sql",p.data(_facts.source).sort("seq"))]:
            h = p.histogram(d,x="v",bins=100,select="v" if k!="raw" else None,key="h"+k)
            m = p.heatmap(d,x="x",y="y",value="v",agg="mean",select=("x","y") if k!="raw" else None,key="m"+k)
            if k!="raw":
                p.metric(k, h.filtered.count(), key="count"+k)
                p.metric(k, m.filtered.count(), key="pairs"+k)
    """)
    app.settle(15)
    for k in ("raw", "local", "sql"):
        hist = latest(ops, "h" + k)
        assert hist["excluded"] == 4
        counts = hist["series"][0]["values"]
        assert [i for i, count in enumerate(counts) if count] == [0, 29, 30, 58, 70, 99]
        assert sum(counts) == 6 and hist["edges"][29] == .29
        matrix = latest(ops, "m" + k)
        assert matrix["x"] == ["— · P", "B · P"]
        assert matrix["series"][0]["values"] == pytest.approx([.15, (1+.7+.29+.58)/4])
        if k != "raw":
            choose(app, ops, "m" + k, 0)
            assert latest(ops, "pairs" + k)["value"] == "2"
            for i in [29, 30, 31, 99]:
                choose(app, ops, "h" + k, i)
                assert latest(ops, "count" + k)["value"] == str(counts[i])


def test_null_zero_and_constant_are_not_conflated(mount, warehouse):
    warehouse("""
        SELECT * FROM (VALUES ('a',NULL,0.), ('b',NULL,NULL), ('b',NULL,'NaN'::DOUBLE)) AS t(x,y,v)
    """, max_rows=2)
    app, ops = mount("""
        import palier as p, _facts
        for k, d in [("l",p.data([dict(x="a",y=None,v=0.),dict(x="b",y=None,v=None),dict(x="b",y=None,v=float("nan"))])),
                     ("s",p.data(_facts.source))]:
            p.heatmap(d.sort("x"),x="x",y="y",value="v",key="m"+k)
            p.histogram(d,x="v",key="c"+k)
            p.histogram(d.where(x="b"),x="v",key="n"+k)
            p.histogram(d.where(x="bad"),x="v",key="e"+k)
    """)
    app.settle(15)
    for k in ("l", "s"):
        m = latest(ops, "m" + k)
        assert m["x"] == ["a · —", "b · —"] and m["series"][0]["values"] == [0, None]
        c = latest(ops, "c" + k)
        assert c["series"][0]["values"] == [1] and c["edges"] == [0, 0] and c["excluded"] == 2
        for prefix, excluded in [("n", 2), ("e", 0)]:
            h = latest(ops, prefix + k)
            assert h["series"][0]["values"] == [] and h["edges"] == [] and h["excluded"] == excluded


def test_small_budget_respects_policy_reactive_filters_and_hidden_sort_key(mount, warehouse):
    calls = warehouse("""
        SELECT i AS id, i%2 AS zone, CASE WHEN i<50 THEN 'A' ELSE 'B' END AS tenant,
               i * 2 AS amount, 200 AS goal, 3 AS unused FROM range(100) t(i)
    """, max_rows=4, policy=lambda u: {"tenant": u.id})
    app, ops = mount("""
        import palier as p, _facts
        z = p.select("Zone", [0,1], key="z")
        d = p.data(_facts.source).where(zone=z)
        p.scatter(d, x="id", y="amount", select="id", color="#ce460e", key="s")
        p.histogram(d, x="amount", bins=4, key="h")
        limited = d.sort("id", descending=True).limit(3).select("amount","goal")
        p.waterfall(limited, x="amount", y="goal", start=100.5, key="w")
        p.bullet(limited, x="amount", y="goal", target=400, key="b")
    """, user=UserContext(True, "A"))
    app.settle(15)
    for zone in (0, 1):
        if zone:
            app.update(app.prepare({"k:z": "1"}))
            app.settle(15)
        scatter = latest(ops, "s")
        assert scatter["population"] == 25 and len(scatter["x"]) == 4
        assert scatter["series"][0]["color"] == "#ce460e"
        assert all(i < 50 and i % 2 == zone for i in scatter["x"])
        assert latest(ops, "h")["edges"] == [v + zone*2 for v in range(0, 97, 24)]
        w = latest(ops, "w")
        assert w["x"] == latest(ops, "b")["x"] == [v + zone*2 for v in [96, 92, 88]]
        assert w["series"][1]["values"] == [300.5, 500.5, 700.5]
    assert all(q.params[:1] == ("A",) and count <= 4 and "unused" not in cols for q, count, cols in calls)


def test_scatter_sample_is_order_independent_and_keeps_multiplicity(mount, warehouse):
    warehouse("SELECT i AS id, i%2 AS x, CASE WHEN i<6000 THEN 50 ELSE 5 END AS v FROM range(10000) t(i)")
    app, ops = mount("""
        import palier as p, _facts
        for k,d in [("l",p.data([dict(id=i,x=i%2,v=50 if i<6000 else 5) for i in range(10000)])),
                    ("s",p.data(_facts.source))]:
            for a,frame in [("a",d),("b",d.sort("id",descending=True))]:
                p.scatter(frame,x="x",y="v",select="id",key=k+a)
    """)
    app.settle(15)
    for k in ("l", "s"):
        a, b = latest(ops, k + "a"), latest(ops, k + "b")
        assert a["point_keys"] == b["point_keys"]
        assert 2200 < a["series"][0]["values"].count(50) < 2600


def test_scatter_validates_all_keys_and_groups_before_sampling(mount, error_detail, warehouse):
    warehouse("SELECT i, i%9999 AS id, CASE WHEN i=1 THEN 'nan'::DOUBLE ELSE i END AS k "
              "FROM range(10000) t(i)", max_rows=5)
    app, ops = mount("""
        import palier as p, _facts
        rows = [dict(i=i, id=i%9999, k=float("nan") if i==1 else float(i)) for i in range(10000)]
        for d in [p.data(rows), p.data(_facts.source)]:
            p.scatter(d,x="i",y="id",select="id")
            p.scatter(d,x="i",y="id",select="k")
            p.scatter(d,x="i",y="id",color="i")
    """)
    app.settle(15)
    errors = [error_detail(op) for op in ops if op.get("kind") == "error"]
    assert sum("unique" in e for e in errors) == 4, errors
    assert sum("Too many color" in e for e in errors) == 2, errors


def test_row_guard_still_rejects_oversized_results_instead_of_truncating(mount, error_detail, warehouse):
    warehouse("SELECT i, i%2 AS x FROM range(10) t(i)", max_rows=2)
    app, ops = mount("""
        import palier as p, _facts
        d = p.data(_facts.source)
        p.heatmap(d, x="x", y="i", value="i")
        p.histogram(d, x="i", bins=3)
        p.waterfall(d, x="x", y="i")
        p.bullet(d, x="x", y="i", target=10)
    """)
    app.settle(15)
    errors = [error_detail(op) for op in ops if op.get("kind") == "error"]
    assert sum("max_rows=2" in e for e in errors) == 4, errors


def test_static_tables_keep_formats_and_escape_user_labels(mount):
    app, ops = mount("""
        import palier as p
        d = [dict(x="<Gain>", v=15.25, y="A"),dict(x="Chute",v=-3.,y="B")]
        p.waterfall(d,x="x",y="v",start=100.5,format=".1f",unit="M€",key="w")
        p.histogram(d,x="v",bins=1,format="EUR",key="h")
        p.heatmap(d,x="x",y="y",value="v",format="0.1%",key="m")
        p.bullet(d,x="x",y="v",target=20,format="USD",key="b")
    """)
    app.settle()
    def html(key):
        return _render_chart_svg(latest(ops, key), french=True).replace(" ", " ")
    w = html("w")
    assert "&lt;Gain&gt;" in w and "<Gain>" not in w
    assert all(v in w for v in ("100,5 M€", "+15,3 M€", "-3,0 M€", "112,8 M€"))
    assert "[-3 € ; 15,25 €]" in html("h") and "<td>2</td>" in html("h")
    assert "-300,0 %" in html("m") and "20 $" in html("b")


def test_intervals_match_python_at_and_around_every_edge(mount, warehouse, monkeypatch):
    import math
    raw = []
    for case, (lo, hi, n) in enumerate([(0., 1., 10), (-.2, .5, 77)]):
        edges = [lo, *(lo + (hi - lo) * i / n for i in range(1, n)), hi]
        values = [v for b in edges for v in (math.nextafter(b, -math.inf), b, math.nextafter(b, math.inf))
                  if lo <= v <= hi]
        raw.extend({"k": case, "v": v} for v in values)
    warehouse("SELECT * FROM (VALUES " + ",".join(f"({r['k']},'{r['v']!r}'::DOUBLE)" for r in raw) + ") t(k,v)")
    monkeypatch.setitem(sys.modules, "_boundaries", SimpleNamespace(raw=raw))
    app, ops = mount("""
        import palier as p, _facts, _boundaries
        for tag, data in [("s",p.data(_facts.source)), ("l",p.data(_boundaries.raw))]:
            for case, bins in enumerate([10,77]):
                p.histogram(data.where(k=case), x="v", bins=bins, key=tag+str(case))
    """)
    app.settle(15)
    for case, n in enumerate((10, 77)):
        for tag in ("l", "s"):
            assert latest(ops, tag + str(case))["series"][0]["values"] == [3] * (n - 1) + [4]


def test_postgres_intervals_match_integer_ranges(mount, dsn):
    app, ops = mount(f"""
        import palier as p
        d = p.data(p.sql.query(p.sql.postgres(dsn={dsn!r}, max_rows=10),
            "SELECT i AS id, i%11 AS v, i%2 AS a, i%3 AS b FROM generate_series(0, 109) t(i)"))
        h = p.histogram(d, x="v", bins=3, key="h", select="v")
        p.metric("Rows", h.filtered.count(), key="count")
        p.heatmap(d, x="a", y="b", value="v", key="m")
        p.scatter(d, x="id", y="v", select="id", key="s")
        p.waterfall(d.sort("id").limit(3), x="id", y="v", start=20, key="w")
    """)
    app.settle(15)
    assert latest(ops, "h")["series"][0]["values"] == [40, 30, 40]
    assert sum(latest(ops, "m")["series"][0]["values"]) == 550
    assert latest(ops, "s")["population"] == 110
    assert latest(ops, "w")["series"][1]["values"] == [20, 21, 23]
    for i, count in enumerate([40, 30, 40]):
        choose(app, ops, "h", i)
        assert latest(ops, "count")["value"] == str(count)


def test_float32_selection_does_not_round_the_boundary_down(mount):
    app, ops = mount("""
        import polars as pl, palier as p
        d = p.data(pl.DataFrame({"v": pl.Series([0., .7, 1.], dtype=pl.Float32)}))
        h = p.histogram(d, x="v", bins=10, select="v", key="h")
        p.metric("Rows", h.filtered.count(), key="count")
    """)
    app.settle()
    assert latest(ops, "h")["series"][0]["values"][6:8] == [1, 0]
    choose(app, ops, "h", 6)
    assert latest(ops, "count")["value"] == "1"


def test_bigquery_reductions_share_filters_and_use_google_sql(mount, monkeypatch):
    queries = []

    async def fetch(statement, _ctx):
        queries.append(statement)
        if " AS _bin" in statement.sql:
            return pa.table({"_bin": [0], "_lo": [7.], "_hi": [7.], "_count": [42], "_excluded": [0]})
        if " AS _value" in statement.sql:
            return pa.table({"_x": ["C"], "_y": [2], "_value": [294.]})
        if " AS _population" in statement.sql:
            return pa.table({"_p0": [7.], "_p1": [2], "_population": [42], "_unique": [42]})
        return pa.table({"_x": [2], "_v": [7.], "_total": [107.]})

    monkeypatch.setitem(sys.modules, "_facts", SimpleNamespace(fetch=fetch))
    app, ops = mount("""
        import palier as p, _facts
        d = p.data(p.sql.Source("bigquery", "proj.sales.facts", _facts.fetch, max_rows=1)).where(zone="E")
        p.histogram(d, x="net sales", bins=10, key="h")
        p.heatmap(d, x="order", y="id", value="net sales", key="m")
        p.scatter(d, x="id", y="net sales", select="id", key="s")
        p.waterfall(d.sort("id").limit(1), x="id", y="net sales", start=100., key="w")
    """)
    app.settle(15)
    assert latest(ops, "h")["series"][0]["values"] == [42]
    assert latest(ops, "s")["population"] == 42
    assert latest(ops, "w")["end"] == 107
    assert len(queries) == 4
    for q in queries:
        assert q.params[0] == "E" and "`zone` = @p1" in q.sql and "s.`net sales`" in q.sql
    compiled = "\n".join(q.sql for q in queries)
    assert all(t in compiled for t in ("IS_INF(", "IS_NAN(", "GROUP BY _bin", "GROUP BY _x", "FARM_FINGERPRINT("))
    assert "END AS INT64) AS _bin" in compiled
    matrix = next(q.sql for q in queries if " AS _value" in q.sql)
    assert "OVER (" not in matrix and "GROUP BY _x, _y ORDER BY _x, _y LIMIT 2" in matrix
    keyed = next(q.sql for q in queries if " AS _population" in q.sql)
    assert "OVER (" not in keyed and "COUNT(DISTINCT" in keyed and keyed.endswith("LIMIT 1")
    assert "TO_JSON_STRING(_p1) AS _draw" in keyed
    waterfall = next(q.sql for q in queries if " AS _total" in q.sql)
    assert "AS _bounded LIMIT 2" in waterfall and "@p2 + SUM(" in waterfall


def test_bigquery_order_and_sampling_never_rank_the_whole_fact_table(mount, monkeypatch):
    queries = []

    async def fetch(statement, _ctx):
        queries.append(statement.sql)
        if " AS _value" in statement.sql:
            return pa.table({"_x": ["P"], "_y": [2], "_value": [7.]})
        return pa.table({"_p0": [7.], "_p1": [2.], "_population": [50000000]})

    monkeypatch.setitem(sys.modules, "_facts", SimpleNamespace(fetch=fetch))
    app, ops = mount("""
        import palier as p, _facts
        d = p.data(p.sql.Source("bigquery", "proj.sales.facts", _facts.fetch))
        ordered = d.sort("priority", "day", descending=True, nulls_last=False).select("region", "x", "ca")
        for k, view in (("plain",d), ("ordered",ordered)):
            p.heatmap(view, x="region", y="x", value="ca", key="m"+k)
            p.scatter(view, x="x", y="ca", key="s"+k)
    """)
    app.settle(15)
    assert latest(ops, "sordered")["population"] == 50_000_000
    assert len(queries) == 4
    assert all("OVER ()" not in q and "OVER (ORDER BY" not in q for q in queries)
    matrices = [q for q in queries if " AS _value" in q]
    assert len(matrices) == 2 and all(q.endswith("LIMIT 10001") and "OVER (" not in q for q in matrices)
    ordered = next(q for q in matrices if "_first" in q)
    assert "ARRAY_AGG(STRUCT(_sort0, _sort1)" in ordered and "LIMIT 1)[OFFSET(0)]" in ordered
    assert "_first._sort0 IS NOT NULL, _first._sort0 DESC" in ordered
    assert "_first._sort1 IS NOT NULL, _first._sort1 DESC" in ordered
    samples = [q for q in queries if " AS _population" in q]
    assert len(samples) == 2
    for query in samples:
        # A FLOAT64 is not a legal partition key. Number only equal visible
        # tuples; hashing the tuple alone would sample duplicates as a block.
        assert "TO_JSON_STRING(STRUCT(_p0, _p1)) AS _tuple" in query
        assert query.count("OVER (") == 1 and "ROW_NUMBER() OVER (PARTITION BY _tuple)" in query
        assert "FARM_FINGERPRINT(_draw)" in query and query.endswith("LIMIT 4000")
    assert any("s.`__palier_order_0` AS _sort0" in q and "_sort0 IS NOT NULL, _sort0 DESC" in q for q in samples)


def test_duckdb_unordered_cells_are_deterministic_and_bins_are_integers(mount, warehouse):
    calls = warehouse("""
        SELECT * FROM (VALUES ('C', 1, 2.), ('A', 1, 1.), ('B', 1, 9.), ('A', 1, 5.)) AS t(x,y,v)
    """)
    app, ops = mount("""
        import palier as p, _facts
        d = p.data(_facts.source)
        p.heatmap(d, x="x", y="y", value="v", key="m")
        p.heatmap(d.sort("v",descending=True), x="x", y="y", value="v", key="sorted")
        p.histogram(d, x="v", bins=3, key="h")
    """)
    app.settle(15)
    assert latest(ops, "m")["cols"] == ["A", "B", "C"]
    assert latest(ops, "m")["series"][0]["values"] == [6, 9, 2]
    assert latest(ops, "sorted")["cols"] == ["B", "A", "C"]
    sqls = [stmt.sql for stmt, _, _ in calls]
    assert any("END AS BIGINT) AS _bin" in q for q in sqls)
    assert any("GROUP BY _x, _y ORDER BY _x, _y" in q and "OVER (" not in q for q in sqls)
