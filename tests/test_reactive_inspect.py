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
