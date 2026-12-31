"""Contracts added in 1.2. These exercise the same API as user scripts."""

from __future__ import annotations

import asyncio
import datetime as dt
import threading
from decimal import Decimal
from types import SimpleNamespace

import pyarrow as pa
import pytest
from palier.reactive.signal import _same
from palier.ui.jobs import CACHE_BYTES, Broker, _Entry
from palier.ui.session import Program


def metrics(ops):
    return {
        op["props"]["label"]: op["props"]["value"]
        for op in ops
        if op.get("kind") == "metric"
    }


def test_oversize_never_evicts_or_copies_a_cache_snapshot(mount, monkeypatch):
    from palier.ui import jobs

    broker = Broker()
    broker._store(("a",), _Entry(1, "keep", 4))
    for key in ("a", "b"):
        broker._store((key,), _Entry(2, "large", CACHE_BYTES + 1))
    assert broker.size == 4 and broker.entries[("a",)].value == "keep"
    monkeypatch.setattr(jobs, "estimate_weight_bytes", lambda x: CACHE_BYTES + 1)
    copies = []
    monkeypatch.setattr(jobs, "deepcopy", lambda x: copies.append(x))
    app, ops = mount("""
        import palier as p
        @p.query(ttl=60)
        def read(): return 42
        p.metric("n", read)
    """)
    app.settle()
    assert not copies and metrics(ops) == {"n": "42"}


def test_scalar_cutoff_is_exact_and_bounded():
    assert _same(
        (dt.date(2026, 12, 30), (Decimal("10.00"), 2)),
        (dt.date(2026, 12, 30), (Decimal("10.00"), 2)),
    )
    assert not _same(dt.datetime(2026, 1, 1, fold=0), dt.datetime(2026, 1, 1, fold=1))
    assert not _same(Decimal(0), Decimal("-0"))
    assert not _same(Decimal("1.0"), Decimal("1.00"))
    assert _same(Decimal("sNaN12"), Decimal("sNaN12"))
    assert not _same(Decimal("NaN"), Decimal("-NaN"))
    assert not _same((True,), (1,))
    assert not _same(tuple(range(257)), tuple(range(257)))


def test_sync_queries_do_not_block_the_worker(mount, monkeypatch):
    started, release = threading.Event(), threading.Event()
    monkeypatch.setitem(
        __import__("sys").modules,
        "barrier",
        SimpleNamespace(started=started, release=release),
    )
    app, ops = mount("""
        import palier as p, barrier, threading
        @p.query
        def slow():
            barrier.started.set()
            barrier.release.wait(5)
            return "OK" if threading.current_thread().name != "palier-async" else "blocked"
        @p.query
        async def fast(): return 1
        p.metric("slow",slow)
        p.metric("fast",fast)
    """)
    try:
        assert started.wait(2)
        assert app.screen.jobs.wait(2)
        app.drain()
        assert metrics(ops) == {"fast": "1"}
    finally:
        release.set()
    app.settle()
    assert metrics(ops)["slow"] == "OK"


def test_hot_reload_revalidates_each_binding_and_never_resubmits(mount):
    app, ops = mount("""
        import palier as p
        p.input("Text",key="t")
        p.number("Units",1,key="n")
        p.select("Region",["A","B"],key="r")
        p.toggle("Show",key="s")
        @p.command
        def write(): raise RuntimeError
        p.button("Apply",key="btn",command=write)
    """)
    app.update(app.prepare({"k:t": "saved", "k:n": 5, "k:r": "B", "k:s": True}))
    assert set(app.checkpoint()) == {"k:t", "k:n", "k:r", "k:s"}
    path = app.program.path
    path.write_text(
        'import palier as p\np.toggle("S",key="s")\np.slider("n",key="n")\n'
        'p.select("r",["A"],key="r")\np.input("Text",key="t")'
    )
    ops.clear()
    app.reload(Program.load(path))
    assert {op["id"]: op["props"]["value"] for op in ops if op["op"] == "set"} == {
        "k:s": True,
        "k:n": 0,
        "k:r": "A",
        "k:t": "saved",
    }


@pytest.mark.parametrize("sql", [False, True])
def test_local_sql_comparisons_calculated_columns_and_quantiles(sql, mount, tmp_path):
    pytest.importorskip("polars")
    if sql:
        db = tmp_path / "calc.db"
        with pytest.importorskip("duckdb").connect(str(db)) as con:
            con.execute("create table t as select i id, i%3 cat from range(10) t(i)")
        source = f'p.sql.query(p.sql.duckdb(database={str(db)!r}),"select * from t where id >= ?",params=[1])'
    else:
        source = 'p.data({"id": list(range(1,10)), "cat":[i%3 for i in range(1,10)]})'
    app, ops = mount(f"""
        import palier as p
        low = p.slider("start",0,6,2,key="start")
        d = {source}
        c = d.sort("id",descending=True).where(id=p.between(low,8)).with_columns(v=p.col("id")*2+1)
        p.table(c.where(cat=p.ne(0)).limit(2),key="t")
        p.metric("distinct",c.count_distinct("cat"))
        p.metric("median",c.median("v"))
        p.metric("quantile",c.quantile("v",0.25))
        p.metric("tuple",d.where(id=(2,8)).count())
        p.metric("gt",c.where(id=p.gt(6)).count())
        p.metric("lte",c.where(id=p.lte(3)).count())
        p.metric("lt",c.where(id=p.lt(4)).count())
        p.metric("gte",c.where(id=p.gte(6)).count())
    """)
    app.settle()
    assert not any(o.get("kind") == "error" for o in ops), ops
    assert {k: float(v) for k, v in metrics(ops).items()} == {
        "distinct": 3,
        "median": 11,
        "quantile": 8,
        "tuple": 2,
        "gt": 2,
        "lte": 2,
        "lt": 2,
        "gte": 3,
    }
    blob = next(op["blob"] for op in ops if op["op"] == "table")
    assert pa.ipc.open_stream(blob).read_all()["id"].to_pylist() == [8, 7]
    app.update(app.prepare({"k:start": 6}))
    app.settle()
    assert float(metrics(ops)["median"]) == 15


def test_url_date_form_and_disabled_replay(mount):
    app, ops = mount(
        """
        import palier as p
        from datetime import date
        area=p.select("Region",["Nord","Sud"],key="region",url="r")
        days=p.date("Dates",(date(2025,1,1),date(2025,1,3)),key="d",url="d")
        n=p.state(1,url="count")
        p.metric("filter",p.derived(lambda: (area(),(days()[1]-days()[0]).days,n())))
        @p.command
        def save(data): return data["notes"] * data["x"]
        with p.form("Save",on_submit=save,key="save"):
            p.textarea("Notes",key="notes")
            p.number("Copies",value=1,min=0,max=3,key="x")
        p.text(save.result)
    """,
        query={"r": ["Sud"], "d": ["2026-01-01", "2026-01-05"], "count": ["7"]},
    )
    assert metrics(ops)["filter"] == "('Sud', 4, 7)"
    assert not app.replayable({"k:notes": "x"})
    for values in (
        {"k:notes": "x"},
        {"k:save": {"k:x": 9, "k:notes": "oops"}},
        {"k:save": {"k:region": "Nord"}},
        {"k:d": ["2027-01-01", "2025-01-01"]},
    ):
        with pytest.raises(ValueError):
            app.prepare(values, intent="bad")
    app.update(app.prepare({"k:save": {"k:notes": "ok", "k:x": 2}}, intent="id1"))
    assert any(o.get("props", {}).get("body") == "okok" for o in ops)
    with pytest.raises(ValueError):
        app.prepare({"k:save": {}}, intent="id1")
    app.update(app.prepare({"__palier_popstate__": {"r": ["Nord"]}}))
    assert metrics(ops)["filter"] == "('Nord', 2, 1)"


def test_visuals_and_component_asset_lifecycle(mount, tmp_path):
    pytest.importorskip("polars")
    (tmp_path / "local.mjs").write_text(
        "export function mount(node) { node.textContent='OK'; }"
    )
    app, ops = mount("""
        import palier as p
        d=p.data({"x":[1,1,2,2],"y":[4,8,2,6],"team":["A","B","A","B"]})
        p.page(theme=p.Theme(name="test"))
        p.area(d,x="x",y="y",color="team")
        p.bar(d,x="x",y="y",color="team")
        p.scatter(d,x="x",y="y",color="team",size="y")
        p.metric("n",d.count(),sparkline=[1,4,2])
        p.callout("Attention",tone="warning")
        p.component("local.mjs",props=d.count(),key="ext")
    """)
    assert not any(o.get("kind") == "error" for o in ops), ops
    charts = [o["props"] for o in ops if o.get("kind") == "chart"]
    assert [c["mark"] for c in charts] == ["area", "bar", "scatter"]
    assert all(len(c["series"]) == 2 for c in charts)
    assert charts[2]["sizes"] == [4, 8, 2, 6]
    assert any(o.get("props", {}).get("chart_data") == [1, 4, 2] for o in ops)
    assert any(o.get("op") == "asset" for o in ops)
    app.update(app.prepare({"k:ext": {"selected": 1}}))
    assert "k:ext" not in app.checkpoint()


def test_remote_bigquery_batches_no_full_arrow(mount, monkeypatch):
    sdk = pytest.importorskip("google.cloud.bigquery")
    pytest.importorskip("duckdb")
    submitted = []

    class Client:
        def __init__(self, **kw):
            pass

        def query(self, text, job_config):
            submitted.append(text)

            def batches(**kw):
                for i in range(5):
                    yield pa.record_batch({"id": [i]})

            return SimpleNamespace(
                total_bytes_billed=10,
                total_bytes_processed=12,
                result=lambda: SimpleNamespace(to_arrow_iterable=batches),
            )

        def close(self):
            pass

    monkeypatch.setattr(sdk, "Client", Client)
    app, ops = mount("""
        import palier as p
        p.table(p.data(p.sql.bigquery("demo.test.samples",max_rows=1)),remote=True,row_key="id")
    """)
    app.settle()
    assert ops[-1]["props"]["rows"] == 5
    assert len(submitted) == 1 and "LIMIT" not in submitted[0]
    assert app.screen.runtime.work.bytes_billed == 10


def test_url_labels_wait_for_dynamic_choices_and_reconcile_once(mount):
    app, ops = mount(
        """
        import palier as p
        r = p.select("Region", ["N", "S"], url="r")
        @p.query(inputs=lambda: {"region": r()})
        async def values(region):
            return [region+"1", region+"2"]
        city = p.select("City", values, key="city", url="c")
        p.metric("city", city)
    """,
        query={"r": ["S"], "c": ["S2"]},
    )
    app.settle()
    assert metrics(ops)["city"] == "S2"
    assert app.screen.urls.params() == {"r": ["S"], "c": ["S2"]}
    app.update(app.prepare({"k:city": "S1"}))
    assert metrics(ops)["city"] == "S1"
    app.update(app.prepare({"__palier_popstate__": {"r": ["N"], "c": ["N2"]}}))
    app.settle()
    assert metrics(ops)["city"] == "N2"
    app.update(app.prepare({"__palier_popstate__": {}}))
    app.settle()
    assert metrics(ops)["city"] == "N1"


def test_wide_export_one_credit_no_replay_and_cancel():
    from palier.ui.jobs import CancelToken, Context
    from palier.ui.remote import RemoteReads
    from palier.ui.remote_duckdb import DuckDBResult
    from palier.ui.results import MAX_BYTES
    from palier.user import UserContext

    async def consume():
        table = pa.table({"id": range(100), "wide": ["x" * 50000] * 100})
        handle = DuckDBResult(
            table.schema,
            table.to_batches(),
            None,
            Context(UserContext(), CancelToken()),
        )
        sent = []
        reads = RemoteReads(sent.append)
        start = {"op": "export_next", "id": "stream:0", "stream": "stream", "seq": 0}
        await reads.serve(start, handle)
        reader = reads.readers["stream"]
        offset = reader.offset
        assert 0 < offset < 100 and not sent[0]["params"]["done"]
        assert len(sent[0]["blob"]) <= MAX_BYTES
        await reads.serve(start, handle)
        assert sent[1]["params"]["error"] and reader.offset == offset
        await reads.serve({**start, "op": "export_cancel"}, None)
        assert not reads.readers and reader.stopped.is_set()
        await reads.serve({**start, "id": "stream:1", "seq": 1}, None)
        assert sent[2]["params"]["error"] and reader.offset == offset

    asyncio.run(consume())


def test_bigquery_exact_percentile_and_ordinary_measures_share_one_plan(
    mount, monkeypatch
):
    queries = []

    async def fetch(statement, ctx):
        queries.append(statement.sql)
        if "GROUP BY" in statement.sql:
            return pa.table({"area": ["N"], "mid": [6.0]})
        return pa.table({"_a0": [6.0], "_a1": [5], "_a2": [9.0]})

    monkeypatch.setitem(
        __import__("sys").modules, "percentiles", SimpleNamespace(fetch=fetch)
    )
    app, ops = mount("""
        import palier as p, percentiles
        d = p.data(p.sql.Source("bigquery", "sales", percentiles.fetch))
        p.metric("mid",d.median("v"))
        p.metric("n",d.count_distinct("id"))
        p.metric("p90",d.quantile("v",0.9))
        p.table(d.group_by("area").summarize({"mid":p.median("v")}))
    """)
    app.settle()
    assert len(queries) == 2, ops
    scalar = next(q for q in queries if "GROUP BY" not in q)
    group = next(q for q in queries if "GROUP BY" in q)
    assert scalar.count("PERCENTILE_CONT(") == 2 and "COUNT(DISTINCT" in scalar
    assert "OVER (PARTITION BY _rows.`area`)" in group and "ANY_VALUE(" in group
    assert float(metrics(ops)["p90"]) == 9


def test_deep_link_reaches_a_nested_view_and_replayable_edits_can_follow_back(mount):
    app, ops = mount(
        """
        import palier as p
        open_ = p.toggle("Panel",url="open",key="panel")
        name = p.input("Name",url="name",key="name")
        @p.view
        def content():
            if open_():
                active = p.select("City", ["Paris","Lyon"], url="city",key="city")
                p.metric("city",active)
        p.metric("name",name)
    """,
        query={"open": ["true"], "city": ["Lyon"]},
    )
    assert metrics(ops)["city"] == "Lyon", ops
    changes = {"__palier_popstate__": {"name": ["before"]}, "k:name": "after"}
    assert app.replayable(changes)
    app.update(app.prepare(changes))
    assert metrics(ops)["name"] == "after"
    assert "k:city" not in app.screen.controls
    app.update(app.prepare({"k:panel": True}))
    assert metrics(ops)["city"] == "Paris"
