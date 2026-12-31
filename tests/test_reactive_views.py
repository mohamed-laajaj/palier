"""Mount, reconcile and dispose complete applications over the actual wire operations."""

import sys
import threading
from types import SimpleNamespace

import pytest


def latest(ops, key):
    return next(op["props"] for op in reversed(ops) if op.get("id") == "k:" + key and op["op"] == "set")


def update(app, **values):
    app.update(app.prepare({"k:" + k: v for k, v in values.items()}))


def test_view_disposes_controls_commands_nested_owners_and_table_references(mount):
    pytest.importorskip("polars")
    app, ops = mount(
        """
        import palier as p, polars as pl
        show = p.toggle("Show", key="show")
        name = p.state("Ada")
        with p.card("Team"):
            p.text("before")
            @p.view
            def team():
                if show():
                    p.input("Name",bind=name,key="name")
                    @p.command
                    def save():
                        name.set("saved")
                    p.button("Save",command=save,key="save")
                    @p.view
                    def details():
                        if name():
                            p.table(p.data(pl.DataFrame({"n":[1]})),key="rows")
            p.text("after")
        p.text(name)
        """,
        inspect=True,
    )
    before, after = [op for op in ops if op.get("kind") == "text"][:2]
    screen = app.screen

    def shape():
        trace = screen.runtime.inspect()
        return (
            app.graph_size,
            len(trace["owners"]),
            trace["subscriptions"],
            trace["edges"],
            set(screen.ids),
            set(screen.controls),
            set(screen.commands),
            len(screen.bindings),
        )

    baseline = shape()
    for i in range(50):
        ops.clear()
        update(app, show=True)
        assert not any(op.get("kind") == "error" for op in ops), ops
        new = [op for op in ops if op["op"] == "set" and op["id"] != "k:show"]
        assert [op["id"] for op in new] == ["k:name", "k:save", "k:rows"]
        assert all(op["parent"] == before["parent"] == after["parent"] for op in new)
        assert all(before["order"] < op["order"] < after["order"] for op in new)
        assert latest(ops, "name")["value"] == ("Ada" if i == 0 else "Grace")
        assert "k:rows" in screen._tables
        if not i:
            update(app, name="Grace")
        ops.clear()
        update(app, show=False)
        assert {op["id"] for op in ops if op["op"] == "del"} == {"k:name", "k:save", "k:rows"}
        assert [op["id"] for op in ops if op["op"] == "set"] == ["k:show"]
        assert not screen.table_roots and not screen._tables
        assert shape() == baseline
        with pytest.raises(ValueError):
            app.prepare({"k:save": True}, intent="removed")


def test_view_leaf_updates_early_cutoff_and_failed_mount_recovery(mount, error_detail):
    app, ops = mount("""
        import palier as p
        n = p.slider("n",value=1,key="n")
        positive = p.derived(lambda: n()>0)
        @p.view
        def content():
            p.input("Inside",key="inside")
            if not positive():
                raise ValueError("unavailable")
            p.text(n)
        p.text("unrelated")
    """)
    ops.clear()
    update(app, n=2)
    assert sorted((op["kind"], op["props"].get("body")) for op in ops) == [("slider", None), ("text", "2")]
    ops.clear()
    update(app, n=0)
    assert "k:inside" not in app.screen.controls
    assert [error_detail(op) for op in ops if op.get("kind") == "error"] == ["ValueError: unavailable"]
    assert sum(op["op"] == "del" for op in ops) == 2
    ops.clear()
    update(app, n=1)
    assert latest(ops, "inside")["label"] == "Inside"
    assert sum(op["op"] == "del" for op in ops) == 1


def test_pending_view_guard_replaces_partial_mount_without_orphans(mount):
    app, ops = mount("""
        import palier as p
        @p.query
        async def allowed(): return True
        @p.view
        def branch():
            p.input("Never leak",key="input")
            if allowed():
                p.text("Ready")
    """)
    assert [op.get("kind") for op in ops] == [None, "spinner"], ops
    spinner = ops[-1]["id"]
    assert not app.screen.controls
    ops.clear()
    app.settle()
    assert ops[0] == {"op": "del", "id": spinner}
    assert [op["kind"] for op in ops[1:]] == ["text_input", "text"]
    assert latest(ops, "input")["label"] == "Never leak"


@pytest.mark.parametrize("kind", ["query", "stream", "command"])
def test_branch_removal_cancels_reads_but_commands_belong_to_the_session(kind, mount, monkeypatch):
    gate = SimpleNamespace(start=threading.Event(), done=threading.Event(), calls=[])
    monkeypatch.setitem(sys.modules, "_branch", gate)
    app, ops = mount(f"""
        import asyncio, palier as p, _branch as gate
        n = p.slider("n",value=1,key="n")
        show = p.toggle("Show", True,key="show")

        @p.view
        def branch():
            if show():
                @p.{kind}{'(inputs={"n":n})' if kind != "command" else ""}
                async def wait(n,ctx):
                    gate.calls.append(n)
                    gate.start.set()
                    try:
                        await asyncio.Event().wait()
                        {"yield n" if kind == "stream" else "return n"}
                    finally:
                        if ctx.cancel_token.is_set():
                            gate.done.set()
                {'p.button("Run",command=wait,args=(n,),key="run")' if kind == "command" else "p.text(wait)"}
        """)
    if kind == "command":
        app.update(app.prepare({"k:run": True}, intent="run"))
    assert gate.start.wait(2), ops
    ops.clear()
    update(app, n=2, show=False)
    assert sum(op["op"] == "del" for op in ops) == 1
    assert gate.calls == [1]
    if kind == "command":
        assert app.screen.jobs.active and not gate.done.is_set()
        app.close()
    else:
        assert not app.screen.jobs.active and not app.pending
    assert gate.done.wait(2)


def test_tabs_eager_structure_and_lazy_two_way_key_handoff(mount):
    app, ops = mount("""
        import palier as p
        a,b = p.tabs(["A","B"],default="B",key="eager")
        with a: p.text("Hello")
        with b: p.text("World")

        def left(): p.input("Left",key="shared")
        def right(): p.input("Right",key="shared")
        p.tabs({"First":left,"Second":right},lazy=True,key="lazy")
    """)
    assert latest(ops, "eager")["default_index"] == 1
    assert "k:eager" not in app.screen.controls
    assert not app.replayable({"k:lazy": 1})
    assert not app.replayable({"k:shared": "old tab"})
    panels = [op["id"] for op in ops if op.get("kind") == "tab"]
    assert [op["parent"] for op in ops if op.get("kind") == "text"] == panels[:2]
    for index in (1, 0, 1, 0):
        ops.clear()
        update(app, lazy=index)
        assert ops[0] == {"op": "del", "id": "k:shared"}
        assert latest(ops, "lazy")["active_index"] == index
        assert latest(ops, "shared")["label"] == ("Left", "Right")[index]
        assert next(op["parent"] for op in ops if op.get("kind") == "text_input") == panels[index + 2]
    for bad in (-1, 2, "1", False):
        with pytest.raises(ValueError):
            app.prepare({"k:lazy": bad})


def test_live_options_filter_and_restore_intent_with_empty_domain(mount):
    app, ops = mount("""
        import palier as p
        i = p.slider("Domain",0,2,key="i")
        choices = p.derived(lambda: [["A","B","C"],["A","C"],[]][i()])
        single = p.select("Single",choices,key="one")
        many = p.select("Multiple",lambda: choices(),multiple=True,empty="none",key="many")
        p.text(p.derived(lambda: (single(),many().keys)))
    """)
    assert latest(ops, "one")["value"] == "A"
    assert not app.replayable({"k:one": "B"})
    update(app, one="B", many=["B", "C"])
    update(app, i=1)
    assert latest(ops, "one")["value"] == "A"
    assert latest(ops, "many")["value"] == ["C"]
    with pytest.raises(ValueError):
        app.prepare({"k:one": "B"})
    update(app, i=2)
    assert latest(ops, "one")["disabled"]
    assert latest(ops, "many")["disabled"]
    assert latest(ops, "one")["value"] is None
    assert latest(ops, "many")["value"] == []
    with pytest.raises(ValueError):
        app.prepare({"k:many": []})
    update(app, i=0)
    assert latest(ops, "one")["value"] == "B"
    assert latest(ops, "many")["value"] == ["B", "C"]


@pytest.mark.parametrize("remote", [True, False])
def test_cascading_distinct_local_and_warehouse(mount, tmp_path, remote):
    pytest.importorskip("polars")
    if remote:
        duckdb = pytest.importorskip("duckdb")
        path = tmp_path / "locations.db"
        with duckdb.connect(str(path)) as db:
            db.execute(
                "CREATE TABLE places AS SELECT * FROM (VALUES ('N','A',1),('N','B',2),('S','C',3)) t(r,c,x)"
            )
        source = f'p.sql.duckdb("places",database={str(path)!r},ttl=60)'
    else:
        source = 'pl.DataFrame({"r":["N","N","S"],"c":["A","B","C"],"x":[1,2,3]})'
    app, ops = mount(f"""
        import palier as p, polars as pl
        places = p.data({source})
        r = p.select("Region", places.distinct("r"),key="region")
        region = places.where(r=r)
        city = p.select("City",region.distinct("c"),key="city")
        p.metric("Value",region.where(c=city).sum("x"))
    """)
    work = app.screen.runtime.work
    if remote:
        assert latest(ops, "region")["disabled"] and latest(ops, "city")["disabled"]
        with pytest.raises(ValueError):
            app.prepare({"k:region": "S"})
    app.settle()
    assert latest(ops, "city")["options"] == ["A", "B"]
    assert not latest(ops, "city")["disabled"]
    assert not any(op.get("kind") == "error" for op in ops)
    assert work.sql_queries == (3 if remote else 0)
    ops.clear()
    update(app, region="S")
    app.settle()
    assert latest(ops, "city")["value"] == "C"
    assert latest(ops, "city")["options"] == ["C"]
    assert [op["props"]["value"] for op in ops if op.get("kind") == "metric"] == ["3"]
    assert work.sql_queries == (5 if remote else 0)
    update(app, region="N")
    app.settle()
    assert latest(ops, "city")["value"] == "A"
    if remote:
        assert (work.sql_queries, work.query_hits) == (5, 2)


def test_live_options_reorder_preserves_default_and_supports_explicit_null(mount):
    app, ops = mount("""
        import palier as p
        flip=p.toggle("Sort",key="flip")
        selected=p.select("Letter",lambda: ["B","A",None] if flip() else ["A","B",None],key="letter")
    """)
    update(app, flip=True)
    assert latest(ops, "letter")["value"] == "A"
    update(app, letter="None")
    update(app, flip=False)
    assert latest(ops, "letter")["value"] == "None"


def test_hidden_tab_drops_row_demand_on_its_parent_dataset(mount, monkeypatch):
    pytest.importorskip("polars")
    probe = SimpleNamespace()
    monkeypatch.setitem(sys.modules, "_probe", probe)
    app, ops = mount("""
        import polars as pl, palier as p, _probe
        year=p.select("Year",[2025,2026],key="year")
        d=p.data(pl.DataFrame({"year":[2025,2026],"amount":[7,11]})).where(year=year)
        _probe.rows=d.frame
        p.tabs({"Rows":lambda:p.table(d),"Total":lambda:p.metric("Sum",d.sum("amount"))},
               lazy=True,key="tabs")
    """)
    assert probe.rows.executions == 1
    update(app, tabs=1)
    update(app, year="2026")
    assert [op["props"]["value"] for op in ops if op.get("kind") == "metric"] == ["7", "11"]
    assert probe.rows.executions == 1
    update(app, tabs=0)
    assert probe.rows.executions == 2
