"""A replaced field has exactly one value downstream, including in an export."""

import sys
from types import SimpleNamespace

import pyarrow as pa
import pytest


def _metrics(ops):
    return {
        o["props"]["label"]: float(o["props"]["value"])
        for o in ops
        if o.get("kind") == "metric"
    }


@pytest.mark.parametrize("backend", ["polars", "duckdb"])
def test_existing_columns_replaced_in_place_and_rhs_reads_the_original(mount, backend):
    pytest.importorskip("polars")
    source = 'p.data({"id":[1,2], "ca":[400,600], "rate":[2,3]})'
    if backend == "duckdb":
        pytest.importorskip("duckdb")
        source = """p.sql.query(p.sql.duckdb(database=":memory:"),
            "SELECT * FROM (VALUES (1,400,2),(2,600,3)) t(id,ca,rate) WHERE id >= ?", params=[1])"""
    app, ops = mount(f"""
        import palier as p
        factor = p.number("factor",2,key="factor")
        d = {source}
        calc = d.where(id=p.gt(0)).with_columns(
            prev=p.col("ca")+10, rate=9, ca=p.col("ca")*factor, net=p.col("ca") / p.col("rate")
        )
        p.metric("ca", calc.sum("ca"))
        p.metric("rate", calc.sum("rate"))
        p.metric("prev", calc.sum("prev"))
        p.metric("net", calc.sum("net"))
        p.metric("again", calc.with_columns(ca=p.col("ca")+1).sum("ca"))
        p.table(calc.where(ca=p.gte(800)).sort("id"))
    """)
    app.settle()
    assert not [o for o in ops if o.get("kind") == "error"], ops
    assert _metrics(ops) == {
        "ca": 2000,
        "rate": 18,
        "prev": 1020,
        "net": 400,
        "again": 2002,
    }
    blob = next(o["blob"] for o in ops if o["op"] == "table")
    result = pa.ipc.open_stream(blob).read_all()
    assert result.column_names == ["id", "ca", "rate", "prev", "net"]
    assert result.to_pydict() == {
        "id": [1, 2],
        "ca": [800, 1200],
        "rate": [9, 9],
        "prev": [410, 610],
        "net": [200, 200],
    }
    app.update(app.prepare({"k:factor": 3}))
    app.settle()
    assert _metrics(ops)["ca"] == 3000


def test_duckdb_remote_alias_uses_the_same_projection_and_fails_on_case_collision(
    mount, error_detail,
):
    pytest.importorskip("duckdb")
    app, ops = mount("""
        import palier as p
        d=p.sql.query(p.sql.duckdb(database=":memory:"), "SELECT 12 AS ca, 2 AS id")
        p.table(d.with_columns(ca=p.col("id")*10),remote=True,key="t")
        p.metric("bad",d.with_columns(CA=123).sum("ca"))
    """)
    app.settle()
    handle = next(iter(app.screen.results.values()))
    assert handle.base.read(0, 1)["ca"].to_pylist() == [20]
    assert any(
        "Ambiguous SQL columns" in error_detail(o) for o in ops if o.get("kind") == "error"
    )


@pytest.mark.parametrize("dialect", ["postgres", "bigquery"])
def test_projection_after_group_and_select_needs_no_metadata_roundtrip(
    mount, monkeypatch, dialect
):
    sent = []

    async def fetch(statement, ctx):
        sent.append(statement)
        return pa.table({"_a0": [43]})

    monkeypatch.setitem(sys.modules, "projection_driver", SimpleNamespace(fetch=fetch))
    app, ops = mount(f"""
        import palier as p, projection_driver
        d = p.data(p.sql.Source("{dialect}", "sales", projection_driver.fetch))
        groups=d.select("city","ca").with_columns(ca=p.col("ca")*2).group_by("city").agg(ca="sum")
        p.metric("total",groups.with_columns(ca=p.col("ca")+1).sum("ca"))
    """)
    app.settle()
    assert _metrics(ops) == {"total": 43}
    (statement,) = sent
    assert "SELECT *," not in statement.sql
    assert statement.params == (2, 1)


def test_bigquery_schema_dry_run_is_not_a_second_scan(mount, monkeypatch):
    sdk = pytest.importorskip("google.cloud.bigquery")
    sent = []

    class Client:
        def __init__(self, **kw):
            pass

        def query(self, text, job_config):
            sent.append((text, job_config))
            if job_config.dry_run:
                return SimpleNamespace(
                    schema=[sdk.SchemaField(k, "INT64") for k in ("id", "ca")]
                )
            return SimpleNamespace(
                total_bytes_billed=5,
                total_bytes_processed=6,
                to_arrow=lambda **kw: pa.table({"_a0": [2000]}),
            )

        def close(self):
            pass

    monkeypatch.setattr(sdk, "Client", Client)
    app, ops = mount("""
        import palier as p
        d=p.sql.query(p.sql.bigquery(project="fake"), "SELECT @p1 AS id, 1000 AS ca", params=[42])
        calc=d.with_columns(ca=p.col("ca")*2)
        p.metric("total",calc.sum("ca"))
    """)
    app.settle()
    assert _metrics(ops) == {"total": 2000}
    (metadata, first), (actual, second) = sent
    assert first.dry_run and metadata.endswith("LIMIT 0") and not second.dry_run
    assert "SELECT `id`, (`ca` * @p2) AS `ca` FROM" in actual
    assert [p.value for p in second.query_parameters] == [42, 2]
    assert (
        app.screen.runtime.work.sql_queries,
        app.screen.runtime.work.bytes_billed,
    ) == (1, 5)
