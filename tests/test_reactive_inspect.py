"""The inspector records runtime topology, not code strings or application data."""

import json

import pytest
from palier.ui.session import ReactiveSession


def test_inspect_cache_wait_status_guards_and_live_domains(mount):
    app, ops = mount(
        """
        import palier as p
        show=p.toggle("Show",True,key="show")
        @p.query(scope="global",ttl="2m")
        async def catalog(): return ["CONFIDENTIAL"]
        choice=p.state("CONFIDENTIAL")
        @p.view
        def panel():
            if show():
                selected=p.select("Device", catalog, bind=choice)
                p.text(selected)
    """,
        inspect=True,
    )
    app.settle()
    trace = app.stats()["execution"]
    assert "CONFIDENTIAL" not in json.dumps(trace)
    node = next(n for n in trace["nodes"] if n["kind"] == "query")
    assert node["cache"] == "miss" and node["scope"] == "global" and node["wait_ns"] > 0
    assert len(trace["domains"]) == 1
    assert trace["owners"][-1]["guards"] == [ops[1]["props"]["_inspect_node"]]
    app.update(app.prepare({"k:show": False}))
    assert not app.stats()["execution"]["domains"]
    peer = ReactiveSession(app.program, lambda _: None, inspect=True)
    try:
        peer.run()
        cached = next(n for n in peer.stats()["execution"]["nodes"] if n["kind"] == "query")
        assert cached["cache"] == "hit" and cached["wait_ns"] == 0
    finally:
        peer.close()


def test_inspector_counts_real_fused_measures(mount):
    pytest.importorskip("polars")
    app, _ = mount(
        """
        import palier as p, polars as pl
        d=p.data(pl.DataFrame({"n":[1,2]}))
        p.metric("n",d.count())
        p.metric("sum",d.sum("n"))
    """,
        inspect=True,
    )
    trace = app.stats()["execution"]
    nodes = trace["nodes"]
    aggregate = next(n for n in nodes if n["kind"] == "aggregate")
    assert aggregate["last_ns"] > 0
    assert {node["kind"] for node in nodes if aggregate["id"] in node.get("inputs", [])} == {"sum", "count"}
    assert trace["last_work"]["aggregate_plans"] == 1 and trace["last_work"]["aggregates"] == 2


def test_inspect_pending_output_has_a_stable_source_while_loading(mount):
    app, ops = mount(
        """
        import palier as p
        @p.query
        async def values(): return 42
        p.metric("Result",values)
    """,
        inspect=True,
    )
    source = next(n for n in app.stats()["execution"]["nodes"] if n["kind"] == "query")
    assert source["status"] == "pending"
    waiting = next(o for o in ops if o.get("kind") == "spinner")
    assert waiting["props"]["_inspect_node"] == source["id"]
    app.settle()
    ready = next(o for o in ops if o.get("kind") == "metric")
    assert ready["props"]["_inspect_node"] == source["id"]


def test_inspect_records_python_names_and_basename_locations_without_leaking_paths(mount):
    app, _ = mount(
        """
        import palier as p

        qty = p.slider("Qty", 1, 10, 3, key="qty")

        @p.derived
        def total_revenue():
            return qty() * 25

        @p.query(inputs={"n": qty})
        async def fetch_margin(n):
            return n * 0.2

        p.metric("Revenue", total_revenue)
        p.metric("Margin", fetch_margin)
        """,
        inspect=True,
    )
    app.settle()
    trace = app.stats()["execution"]
    dumped = json.dumps(trace)
    assert "/Users/" not in dumped and "/home/" not in dumped and "/tmp/" not in dumped

    derived_node = next(n for n in trace["nodes"] if n.get("name") == "total_revenue")
    assert derived_node["kind"] == "derived"
    assert derived_node["location"].startswith("app.py:")

    query_node = next(n for n in trace["nodes"] if n.get("name") == "fetch_margin")
    assert query_node["kind"] == "query"
    assert query_node["location"].startswith("app.py:")


def test_inspect_shows_parameterized_sql_and_warns_on_duplicate_where_filters(tmp_path, mount):
    duckdb = pytest.importorskip("duckdb")
    pytest.importorskip("polars")

    db_path = tmp_path / "sales.duckdb"
    con = duckdb.connect(str(db_path))
    try:
        con.execute("CREATE TABLE orders (id BIGINT, region VARCHAR, revenue DOUBLE)")
        con.execute("INSERT INTO orders VALUES (1, 'CONFIDENTIAL_CITY', 120.0), (2, 'South', 80.0)")
    finally:
        con.close()

    # 1. Duplicate orders.where(...) across two metrics -> emits duplicate_warehouse_filter hint
    app_dup, _ = mount(
        f"""
        import palier as p

        orders = p.data(p.sql.duckdb(database={str(db_path)!r}, table="orders"))
        reg = p.select("Region", ["CONFIDENTIAL_CITY", "South"], key="reg")
        p.metric("Rev", orders.where(region=reg).sum("revenue"))
        p.metric("Cnt", orders.where(region=reg).count())
        """,
        inspect=True,
    )
    app_dup.settle()
    trace_dup = app_dup.stats()["execution"]
    # Parameterized SQL must appear without ever leaking bound parameter values.
    assert "CONFIDENTIAL_CITY" not in json.dumps(trace_dup)
    sql_nodes = [n for n in trace_dup["nodes"] if n.get("sql")]
    assert len(sql_nodes) >= 2
    assert all("?" in n["sql"] for n in sql_nodes)
    hints = trace_dup.get("hints", [])
    dup_hint = next(h for h in hints if h["code"] == "duplicate_warehouse_filter")
    assert dup_hint["driver"] == "duckdb" and dup_hint["count"] == 2

    # 2. Shared scoped = orders.where(...) fuses into 1 aggregate scan -> zero duplicate hints
    app_shared, _ = mount(
        f"""
        import palier as p

        orders = p.data(p.sql.duckdb(database={str(db_path)!r}, table="orders"))
        reg = p.select("Region", ["CONFIDENTIAL_CITY", "South"], key="reg")
        scoped = orders.where(region=reg)
        p.metric("Rev", scoped.sum("revenue"))
        p.metric("Cnt", scoped.count())
        """,
        inspect=True,
    )
    app_shared.settle()
    trace_shared = app_shared.stats()["execution"]
    assert not any(h["code"] == "duplicate_warehouse_filter" for h in trace_shared.get("hints", []))


def test_inspect_reports_duckdb_parquet_fallback_reason_and_direct_zero_hint(tmp_path, mount):
    duckdb = pytest.importorskip("duckdb")
    pytest.importorskip("polars")

    db_path = tmp_path / "direct.duckdb"
    con = duckdb.connect(str(db_path))
    try:
        con.execute("CREATE TABLE clean_mono (id BIGINT, amt DOUBLE)")
        con.execute("INSERT INTO clean_mono VALUES (1, 10.0), (2, 20.0), (3, 30.0)")
    finally:
        con.close()

    # Presorted remote table cannot use DirectDuckDBResult -> reports fallback_reason="presorted" + hint.
    app_fb, _ = mount(
        f"""
        import palier as p

        orders = p.data(p.sql.duckdb(database={str(db_path)!r}, table="clean_mono"))
        p.table(orders.sort("amt"), remote=True, row_key="id")
        """,
        inspect=True,
    )
    app_fb.settle()
    trace_fb = app_fb.stats()["execution"]
    fb_node = next(n for n in trace_fb["nodes"] if n.get("fallback_reason"))
    assert fb_node["fallback_reason"] == "presorted"
    assert any(
        h["code"] == "duckdb_parquet_fallback" and h["reason"] == "presorted"
        for h in trace_fb.get("hints", [])
    )

    # Eligible monotonic table with row_key uses DirectDuckDBResult -> no fallback hint.
    app_ok, _ = mount(
        f"""
        import palier as p

        orders = p.data(p.sql.duckdb(database={str(db_path)!r}, table="clean_mono"))
        p.table(orders, remote=True, row_key="id")
        """,
        inspect=True,
    )
    app_ok.settle()
    trace_ok = app_ok.stats()["execution"]
    assert not any(h["code"] == "duckdb_parquet_fallback" for h in trace_ok.get("hints", []))


def test_inspect_records_per_query_bigquery_bytes_billed(monkeypatch, mount):
    pytest.importorskip("polars")
    from test_warehouse_results import _sdk

    _sdk(monkeypatch)
    app, _ = mount(
        """
        import palier as p

        orders = p.data(p.sql.bigquery(project="example", table="example.fake.input"))
        p.metric("Count", orders.count())
        """,
        inspect=True,
    )
    app.settle()
    trace = app.stats()["execution"]
    bq_nodes = [n for n in trace["nodes"] if n.get("driver") == "bigquery" and n.get("sql")]
    assert bq_nodes
    assert any(n.get("bytes_processed", 0) > 0 and n.get("bytes_billed", 0) > 0 for n in bq_nodes)


