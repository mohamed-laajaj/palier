"""Exercise the observable SQL and returned Arrow data, not just the plan nodes."""

import asyncio
import sys
import threading
from types import SimpleNamespace

import palier as p
import pyarrow as pa
import pytest
from palier.dataset import Dataset
from palier.dataset.sql import Compiler, Source
from palier.user import UserContext

pytest.importorskip("polars")


def metrics(ops):
    return {op["props"]["label"]: op["props"]["value"] for op in ops if op.get("kind") == "metric"}


def test_duckdb_fuses_kpis_and_never_materializes_the_source(mount, monkeypatch, tmp_path):
    duckdb = pytest.importorskip("duckdb")
    path = tmp_path / "d.db"
    with duckdb.connect(str(path)) as db:
        db.execute(
            """create view sales as select i as id, i%3 as region, i%5 as amount from range(50000000) as t(i)"""
        )
    (tmp_path / "palier.toml").write_text("""
        [warehouses.sales]
        driver = "duckdb"
        database = "d.db"
        table = "sales"
        max_rows = 5
    """)
    monkeypatch.setattr(Dataset, "share_rows", lambda *_: pytest.fail("Remote data was materialized"))
    app, ops = mount(
        """
        import palier as p
        d = p.data("sales")
        chart = p.bar(d, x="region", y="region", agg="count", select="region", key="areas")
        view = d.where(region=chart.selection)
        stats = view.aggregate(rows=p.count(), smallest=p.min("amount"), largest=p.max("amount"))
        for k, v in stats.items():
            p.metric(k, v)
        p.metric("avg", view.mean("amount"), format=".1f")
        p.metric("again", view.count())
    """,
        inspect=True,
    )
    app.settle(20)
    assert metrics(ops) == {
        "rows": "50000000",
        "smallest": "0",
        "largest": "4",
        "avg": "2.0",
        "again": "50000000",
    }, ops
    work = app.screen.runtime.work
    assert (work.sql_queries, work.aggregate_plans, work.aggregates) == (2, 1, 4)
    bars = next(op["props"] for op in ops if op.get("kind") == "chart")
    assert bars["series"][0]["values"] == [16666667, 16666667, 16666666]
    ops.clear()
    app.update(app.prepare({"k:areas": {"data_version": bars["data_version"], "selection": {"rows": [2]}}}))
    app.settle(20)
    assert metrics(ops)["rows"] == "16666666"
    assert (work.sql_queries, work.aggregate_plans, work.aggregates) == (3, 2, 8)
    assert not work.table_bytes and not work.scans


def test_bounded_projection_controls_exports_and_denies_anonymous_policy(mount, error_detail, tmp_path):
    duckdb = pytest.importorskip("duckdb")
    path = tmp_path / "sales.db"
    with duckdb.connect(str(path)) as db:
        db.execute("CREATE TABLE sales(id INT, region VARCHAR, amount INT)")
        db.execute("INSERT INTO sales VALUES (1,'A',10),(2,'A',20),(3,'B',NULL),(4,'B',40)")
    source = f"""
        import palier as p
        d = p.data(p.sql.duckdb("sales",database={str(path)!r}, max_rows=1,policy=lambda u:{{"region":u.roles}}))
        p.table(d, key="overflow")
        p.table(d.select("id","amount").sort("amount",descending=True).limit(1),key="one", row_key="id")
        p.metric("rows", d.count())
        p.metric("sum", d.sum("amount"))
        p.metric("empty", d.where(region=[]).count())
        p.metric("null", d.where(amount=p.NULL).count())
    """
    for user in [UserContext(), UserContext(True, "x", roles=()), UserContext(True, "x", roles=("B",))]:
        app, ops = mount(source, user=user)
        app.settle()
        allowed = bool(user.roles)
        assert metrics(ops) == {
            "rows": "2" if allowed else "0",
            "sum": "40" if allowed else "0",
            "empty": "0",
            "null": "1" if allowed else "0",
        }, ops
        one = next(op for op in ops if op.get("id") == "k:one" and op.get("kind") == "dataframe")
        assert one["props"]["rows"] == int(allowed)
        if allowed:
            assert any(o.get("kind") == "error" and "max_rows=1" in error_detail(o) for o in ops)


@pytest.mark.parametrize(("dialect", "marker"), [("bigquery", "@p1"), ("postgres", "$1"), ("duckdb", "?")])
def test_sql_is_parameterized_and_fail_closed(dialect, marker):
    raw = "a' OR 1=1 --"
    c = Compiler(Source(dialect, "analytics.sales", None), UserContext())
    text = c.conditions(
        {
            "Région": raw,
            "days": [2, 3, None],
            "never": [],
            "all": p.Selection(()),
            "closed": p.Selection((), "none"),
        }
    )
    assert raw not in text and marker in text and c.params == [raw, 2, 3]
    assert "IS NULL" in text and "TRUE" in text and text.count("FALSE") == 2
    with pytest.raises(ValueError):
        c.ident("evil, col")
    with pytest.raises(ValueError):
        Source(dialect, "orders; SELECT 1", None)
    with pytest.raises(ValueError):
        Compiler(
            Source(dialect, "orders", None, policy=lambda _: {"x": p.Selection(())}), UserContext(True, "id")
        )


def test_warehouse_selection_keeps_missing_key_and_no_second_roundtrip(mount, monkeypatch):
    queries = []

    async def fetch(statement, ctx):
        queries.append(statement)
        if "GROUP BY" in statement.sql:
            month = statement.params[0]
            return pa.table({"area": ["A" if month == 1 else "B"], "total": [20]})
        return pa.table({"_a0": [0 if statement.params == (2, "A") else 20]})

    monkeypatch.setitem(sys.modules, "_warehouse", SimpleNamespace(fetch=fetch))
    app, ops = mount("""
        import palier as p, _warehouse as w
        month = p.select("Month", [1,2], key="month")
        d = p.data(p.sql.Source("bigquery","project.sales.facts",w.fetch)).where(month=month)
        bar = p.bar(d,x="area",y="total",select="area",key="bar",order="value")
        p.metric("sum",d.where(area=bar.selection).sum("total"))
    """)
    app.settle()
    assert len(queries) == 2, ops
    assert "DESC NULLS LAST" in next(q.sql for q in queries if "GROUP BY" in q.sql)
    bars = next(op["props"] for op in ops if op.get("kind") == "chart")
    app.update(app.prepare({"k:bar": {"data_version": bars["data_version"], "selection": {"rows": [0]}}}))
    app.settle()
    assert len(queries) == 3 and queries[-1].params == (1, "A")
    ops.clear()
    app.update(app.prepare({"k:month": "2"}))
    app.settle()
    assert len(queries) == 5 and {q.params for q in queries[-2:]} == {(2,), (2, "A")}
    assert metrics(ops) == {"sum": "0"}
    assert next(o["props"] for o in ops if o.get("kind") == "chart")["missing_selection"] == "A"


def test_bigquery_sdk_late_handle_cancellation_finops_and_parameter_types(mount, monkeypatch):
    sdk = pytest.importorskip("google.cloud.bigquery")
    sent = []
    closed = threading.Event()
    submitted, release, cancelled = threading.Event(), threading.Event(), threading.Event()

    class Client:
        def __init__(self, *, project, location):
            assert (project, location) == ("demo", "EU")

        def query(self, query, job_config):
            sent.append((query, job_config.to_api_repr()["query"]))
            if len(sent) == 1:
                submitted.set()
                release.wait(5)
            return SimpleNamespace(
                total_bytes_processed=15,
                total_bytes_billed=16,
                cancel=cancelled.set,
                to_arrow=lambda **kwargs: pa.table({"_a0": [12]}),
            )

        def close(self):
            closed.set()

    monkeypatch.setattr(sdk, "Client", Client)
    app, ops = mount("""
        import palier as p
        n = p.number("N", value=1,key="n")
        d = p.data(p.sql.bigquery("demo.dataset.sales",project="demo",location="EU",maximum_bytes_billed=1000))
        p.metric("rows",d.where(n=n).count())
    """)
    try:
        assert submitted.wait(3), ops
        app.update(app.prepare({"k:n": 2}))
        app.settle()
        assert metrics(ops) == {"rows": "12"}
    finally:
        release.set()
    assert cancelled.wait(3) and closed.wait(3)
    assert len(sent) == 2
    text, config = sent[1]
    assert "@p1" in text and "COUNT(*)" in text
    assert config["maximumBytesBilled"] == "1000"
    assert config["queryParameters"] == [
        {"name": "p1", "parameterType": {"type": "INT64"}, "parameterValue": {"value": "2"}}
    ]
    assert app.screen.runtime.work.bytes_processed == 15 and app.screen.runtime.work.bytes_billed == 16


def _fake_pool(connect):
    from contextlib import asynccontextmanager

    async def create(dsn, *, min_size, max_size):
        assert 0 < min_size <= max_size
        con = await connect(dsn)

        @asynccontextmanager
        async def acquire():
            yield con

        return SimpleNamespace(acquire=acquire, close=con.close)

    return create


def test_postgres_cancels_the_waiter_closes_and_uses_positional_parameters(mount, monkeypatch):
    driver = pytest.importorskip("asyncpg")
    started, cancelled, closed = threading.Event(), threading.Event(), threading.Event()
    calls = []

    async def connect(dsn):
        async def prepare(sql):
            async def fetch(n):
                calls.append((sql, n))
                if n == 1:
                    started.set()
                    try:
                        await asyncio.Event().wait()
                    except asyncio.CancelledError:
                        cancelled.set()
                        raise
                return [(42,)]

            field = SimpleNamespace(name="_a0", type=SimpleNamespace(name="int8"))
            return SimpleNamespace(fetch=fetch, get_attributes=lambda: [field])

        async def close():
            closed.set()

        return SimpleNamespace(prepare=prepare, close=close)

    monkeypatch.setattr(driver, "create_pool", _fake_pool(connect))
    app, ops = mount("""
        import palier as p
        n = p.number("N", 1,key="n")
        d = p.data(p.sql.postgres("public.sales",dsn="test"))
        p.metric("rows", d.where(n=n).count())
    """)
    assert started.wait(3), ops
    app.update(app.prepare({"k:n": 2}))
    app.settle()
    assert cancelled.wait(3) and not closed.is_set()
    app.close()
    assert closed.wait(3)
    assert metrics(ops) == {"rows": "42"}
    assert "$1" in calls[-1][0] and calls[-1][1] == 2


def test_empty_postgres_projection_preserves_row_key_types(mount, monkeypatch):
    driver = pytest.importorskip("asyncpg")

    async def connect(dsn):
        async def prepare(sql):
            async def fetch():
                return []

            fields = [
                SimpleNamespace(name=name, type=SimpleNamespace(name=kind))
                for name, kind in [("id", "int4"), ("name", "text")]
            ]
            return SimpleNamespace(fetch=fetch, get_attributes=lambda: fields)

        async def close():
            pass

        return SimpleNamespace(prepare=prepare, close=close)

    monkeypatch.setattr(driver, "create_pool", _fake_pool(connect))
    app, ops = mount("""
        import palier as p
        d = p.data(p.sql.postgres("public.sales",dsn="test")).where(name=[])
        p.table(d, row_key="id")
    """)
    app.settle()
    assert ops[-1]["kind"] == "dataframe", ops
    assert ops[-1]["props"]["rows"] == 0
    assert ops[-1]["props"]["columns"][0] == {"name": "id", "type": "int32"}


def test_warehouse_cached_per_source_parameters_refresh_and_error_isolation(mount, error_detail, tmp_path):
    duckdb = pytest.importorskip("duckdb")
    for database, value in (("a", 10), ("b", 20)):
        with duckdb.connect(str(tmp_path / (database + ".db"))) as con:
            con.execute(
                f"""CREATE TABLE sales AS SELECT 1 as month, {value} AS "CA (€)" UNION ALL SELECT 2,42"""
            )
    (tmp_path / "palier.toml").write_text("""
        [warehouses.a]
        driver = "duckdb"
        database = "a.db"
        table = "sales"
        ttl = "5m"
        swr = "30s"
    """)
    app, ops = mount(f"""
        import palier as p
        month=p.number("Month",1,key="month")
        d=p.data("a").where(month=month)
        other=p.data(p.sql.duckdb("sales",database={str(tmp_path / "b.db")!r},ttl="5m")).where(month=1)
        p.metric("CA",d.sum("CA (€)"))
        p.metric("Error",d.sum("typo_col"))
        p.metric("Count",d.count())
        p.metric("Other",other.sum("CA (€)"))
        @p.command(invalidates=[d])
        def refresh():
            pass
        p.button("Refresh",command=refresh,key="refresh")
    """)
    app.settle()
    work = app.screen.runtime.work
    assert metrics(ops) == {"CA": "10", "Count": "1", "Other": "20"}, ops
    assert any(o.get("kind") == "error" and "typo_col" in error_detail(o) for o in ops)
    assert work.sql_queries == 3
    for month in (2, 1):
        app.update(app.prepare({"k:month": month}))
        app.settle()
    assert work.sql_queries == 5 and work.query_hits == 1
    assert metrics(ops)["CA"] == "10"
    app.update(app.prepare({"k:refresh": True}, intent="retry"))
    app.settle()
    assert work.sql_queries == 7


def test_warehouse_scope_and_finops_count_only_one_actual_dispatch(mount, monkeypatch):
    from palier.ui.session import ReactiveSession

    calls = []
    gate = threading.Event()

    async def fetch(statement, ctx):
        calls.append(statement)
        ctx._cost["bytes_billed"] = 123
        await asyncio.to_thread(gate.wait, 5)
        return pa.table({"_a0": [100]})

    monkeypatch.setitem(sys.modules, "_remote", SimpleNamespace(fetch=fetch))
    first, ops = mount("""
        import palier as p, _remote as r
        async def fetch(statement,ctx):
            return await r.fetch(statement,ctx)
        d=p.data(p.sql.Source("bigquery","sales",fetch),scope="global",ttl="1m")
        p.metric("Total",d.sum("CA (€)"))
    """)
    peers = []
    try:
        for i in range(2):
            out = []
            other = ReactiveSession(first.program, out.append, user=UserContext(True, str(i)))
            peers.append(other)
            other.run()
            gate.set()
            other.settle()
            first.settle()
            assert metrics(out) == metrics(ops) == {"Total": "100"}
        work = [s.screen.runtime.work for s in [first, *peers]]
        assert len(calls) == 1 and sum(w.sql_queries for w in work) == 1
        assert sum(w.bytes_billed for w in work) == 123
        assert work[1].query_joins == 1 and work[2].query_hits == 1
    finally:
        gate.set()
        for app in peers:
            app.close()


def test_warehouse_does_not_retry_quota_errors(mount, monkeypatch):
    calls = []

    async def fetch(statement, ctx):
        calls.append(statement)
        raise PermissionError("quota exceeded")

    monkeypatch.setitem(sys.modules, "_remote", SimpleNamespace(fetch=fetch))
    app, ops = mount("""
        import palier as p, _remote as r
        d = p.data(p.sql.Source("bigquery","sales",r.fetch))
        p.metric("A", d.sum("a"))
        p.metric("B", d.sum("b"))
    """)
    app.settle()
    assert len(calls) == 1
    assert len([o for o in ops if o.get("kind") == "error"]) == 2


def test_sql_options_and_numpy_parameters(tmp_path, monkeypatch):
    from palier.dataset.sql import _bq_type
    from palier.ui.warehouse import configured

    with pytest.raises(ValueError, match="database"):
        configured({"driver": "duckdb", "table": "orders"}, tmp_path)
    with pytest.raises(ValueError, match="dsn_env"):
        configured({"driver": "postgres", "table": "orders"}, tmp_path)
    monkeypatch.delenv("PALIER_TEST_DSN", raising=False)
    with pytest.raises(ValueError, match="PALIER_TEST_DSN"):
        configured({"driver": "postgres", "dsn_env": "PALIER_TEST_DSN", "table": "orders"}, tmp_path)
    np = pytest.importorskip("numpy")
    compiler = Compiler(Source("bigquery", "sales", None), UserContext())
    assert compiler.ident("CA (€)") == "`CA (€)`"
    assert _bq_type(np.int64(11)) == "INT64" and _bq_type(np.bool_(1)) == "BOOL"
    compiler.conditions({"id": np.int64(11)})
    assert type(compiler.params[0]) is int


def test_warehouse_global_policy_is_scoped_even_for_equal_filters_and_revalidates(mount, monkeypatch):
    from palier.ui.session import ReactiveSession

    calls = []

    async def fetch(statement, ctx):
        calls.append(ctx.user.id)
        return pa.table({"_a0": [len(calls)]})

    monkeypatch.setitem(sys.modules, "_remote", SimpleNamespace(fetch=fetch))
    alice = UserContext(True, "alice", roles=("read",))
    first, ops = mount(
        """
        import palier as p, _remote as r
        source=p.sql.Source("bigquery","orders",r.fetch,policy=lambda u: {"role":u.roles},
                            scope="global", ttl=0, swr="5m")
        p.metric("orders",p.data(source).count())
    """,
        user=alice,
    )
    first.settle()
    assert metrics(ops) == {"orders": "1"}
    for i, user in enumerate((UserContext(True, "bob", roles=("read",)), alice), start=2):
        out = []
        other = ReactiveSession(first.program, out.append, user=user)
        try:
            other.run()
            if user == alice:
                assert metrics(out) == {"orders": "1"}
                assert out[-1]["props"]["_stale"]
            else:
                assert metrics(out) == {}
            other.settle()
            assert metrics(out) == {"orders": str(i)}
            assert not out[-1]["props"].get("_stale")
            assert other.screen.runtime.work.sql_queries == 1
        finally:
            other.close()
    assert calls == ["alice", "bob", "alice"]
