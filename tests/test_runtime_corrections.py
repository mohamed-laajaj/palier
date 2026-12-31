"""Regression tests at the public API boundary; all data and drivers are local."""

import json
import sys
import threading
from contextlib import ExitStack
from types import SimpleNamespace

import pyarrow as pa
import pytest
from palier.dataset.sql import _select
from palier.ui.session import Program, ReactiveSession


@pytest.mark.parametrize("engine", ["polars", "duckdb"])
def test_division_does_not_round_each_decimal_or_divide_by_zero(mount, engine):
    pytest.importorskip(engine)
    data = (
        """
        import polars as pl
        from decimal import Decimal
        d=p.data(pl.DataFrame({
            "ca": [Decimal("2.00")]*762 + [Decimal("1259.46"),Decimal("1.00"),Decimal("1.00")],
            "nb":[3]*762+[1,0,None], "ok":[True,False]+[None]*763,
        },schema_overrides={"ca":pl.Decimal(12,2)}))
    """
        if engine == "polars"
        else '''
        d=p.sql.query(p.sql.duckdb(database=":memory:"), """
            -- Only one statement; the literal is not a terminator.
            /* x; */ SELECT CASE WHEN i=762 THEN 1259.46 ELSE 2 END::DECIMAL(12,2) ca,
                CASE WHEN i<762 THEN 3 WHEN i=762 THEN 1 WHEN i=763 THEN 0 END nb,
                CASE WHEN i<2 THEN i=0 END ok, 'x;--y' AS note
            FROM range(765) t(i); -- trailing comment;
        """)
    '''
    )
    app, ops = mount(
        """
        import palier as p
    """
        + data
        + """
        projected=d.with_columns(q=p.col("ca")/p.col("nb"), zero=p.col("ca") / (p.col("ca")-p.col("ca")))
        p.metric("sum",projected.sum("q"))
        p.metric("mean",d.mean("ok"))
        p.table(projected)
    """
    )
    app.settle()
    assert not [o for o in ops if o.get("kind") == "error"], ops
    metrics = {
        o["props"]["label"]: float(o["props"]["value"])
        for o in ops
        if o.get("kind") == "metric"
    }
    assert metrics == pytest.approx({"sum": 1767.46, "mean": 0.5})
    table = pa.ipc.open_stream(
        next(o["blob"] for o in ops if o["op"] == "table")
    ).read_all()
    assert table["zero"].null_count == len(table)
    assert table["q"].null_count == 2 and table["q"][0].as_py() == pytest.approx(2 / 3)


@pytest.mark.parametrize(
    ("dialect", "text"),
    [
        ("duckdb", "/* hello */ SELECT 'a'';b' AS v -- comment"),
        (
            "postgres",
            "-- ;\nWITH t AS (SELECT $tag$x;y$tag$ AS x) SELECT * FROM t; /* ; */",
        ),
        (
            "bigquery",
            "# start\nSELECT '''a;b''' AS `semi;colon`; -- end",
        ),
    ],
)
def test_sql_query_boundaries(dialect, text):
    assert _select(text, dialect).endswith(
        {"duckdb": "AS v", "postgres": "FROM t", "bigquery": "`"}[dialect]
    )
    for bad in [
        "-- comment",
        "/*hello*/ UPDATE t SET i=2",
        "SELECT 1; -- not done\nSELECT 2",
        "SELECT 'x;",
        "SELECT 1 /*",
        "SELECT 1;;",
    ]:
        with pytest.raises(ValueError, match="single SELECT"):
            _select(bad, dialect)


def _values(ops):
    return {
        op["props"]["label"]: op["props"]["value"]
        for op in ops
        if op.get("widget") and "value" in op["props"]
    }


def test_restore_committed_fields_and_states_before_structural_reads(mount):
    app, ops = mount("""
        import palier as p
        from decimal import Decimal
        from datetime import date
        stamp=p.state(None)
        show=p.toggle("Open")
        @p.command
        def advance():
            stamp.set((date(2026,1,1),Decimal('3.40')))
        p.button("advance",command=advance,key="advance")
        @p.view
        def panel():
            if show() and stamp():
                p.input("Detail")
                p.select("Live",lambda:["Nord","Sud"],key="live")
                p.text(str(stamp()))
    """)
    show = next(o["id"] for o in ops if o.get("props", {}).get("label") == "Open")
    app.update(app.prepare({show: True}))
    app.update(app.prepare({"k:advance": True}, intent="advance"))
    name = next(o["id"] for o in ops if o.get("props", {}).get("label") == "Detail")
    app.update(app.prepare({name: "kept", "k:live": "Sud"}))
    assert not app.replayable({"k:live": "Sud"})
    saved = json.loads(json.dumps(app.checkpoint()))
    assert "k:advance" not in saved
    # Inserting an unrelated leaf must not retarget positional wire IDs.
    path = app.program.path
    path.write_text(
        path.read_text().replace("show=p.toggle", 'p.input("New")\nshow=p.toggle')
    )
    ops.clear()
    app.reload(Program.load(path))
    expected = {"Open": True, "New": "", "Detail": "kept", "Live": "Sud"}
    assert _values(ops) == expected, ops
    assert not [o for o in ops if o.get("kind") == "error" or o["op"] == "toast"]
    new = []
    restored = ReactiveSession(app.program, new.append, restore=saved)
    try:
        restored.run()
        assert _values(new) == expected
        assert any("Decimal('3.40')" in o.get("props", {}).get("body", "") for o in new)
        assert not restored.screen.runtime.revision
    finally:
        restored.close()


def test_async_select_resolves_saved_label_after_domain_arrives(mount):
    app, ops = mount("""
        import palier as p
        @p.query
        async def regions(): return ["Nord","Sud"]
        p.select("Region",regions)
    """)
    app.settle()
    ident = next(o["id"] for o in ops if o.get("props", {}).get("label") == "Region")
    app.update(app.prepare({ident: "Sud"}))
    ops.clear()
    app.reload(app.program)
    app.settle()
    assert _values(ops) == {"Region": "Sud"}
    assert not [o for o in ops if o["op"] == "toast"]


def test_incompatible_state_warns_once_and_never_replays_commands(mount):
    app, ops = mount("""
        import palier as p
        p.select("Region",["Nord","Sud"],key="r")
        p.input("Memo",key="memo")
    """)
    app.update(app.prepare({"k:r": "Sud", "k:memo": "retained"}))
    path = app.program.path
    path.write_text("invalid(")
    app.reload(Program.load(path))
    ops.clear()
    path.write_text(
        'import palier as p\np.select("Region",["Est"],key="r")\np.input("Memo",key="memo")'
    )
    app.reload(Program.load(path))
    assert _values(ops) == {"Region": "Est", "Memo": "retained"}
    assert len([o for o in ops if o["op"] == "toast"]) == 1


def test_command_query_read_sync_and_async_snapshot(mount, monkeypatch):
    g = SimpleNamespace(start=threading.Event(), release=threading.Event(), seen=[])
    monkeypatch.setitem(sys.modules, "_command_test", g)
    app, ops = mount("""
        import palier as p, _command_test as g, asyncio
        n=p.number("N",3,key="n")
        @p.query(inputs={"n":n})
        def q(n): return n*2
        p.text(q)
        @p.command
        def save(): g.seen.append(q())
        @p.command
        async def later():
            g.start.set()
            await asyncio.to_thread(g.release.wait,5)
            g.seen.append(q())
        p.button("Save",key="save",command=save)
        p.button("Later",key="later",command=later)
    """)
    app.settle()
    try:
        app.update(app.prepare({"k:save": True}, intent="sync"))
        app.update(app.prepare({"k:later": True}, intent="async"))
        assert g.start.wait(3)
        app.update(app.prepare({"k:n": 7}))
    finally:
        g.release.set()
    app.settle()
    assert g.seen == [6, 6], ops


def test_blocking_async_def_cannot_freeze_new_sessions_or_duplicate_work(
    mount, monkeypatch
):
    g = SimpleNamespace(
        start=threading.Event(), release=threading.Event(), seen=[], other=False
    )
    monkeypatch.setitem(sys.modules, "_async_test", g)
    app, _ = mount("""
        import palier as p, _async_test as g
        @p.query(inputs={"peer":g.other})
        async def q(peer):
            if not peer:
                g.start.set()
                g.release.wait(8)  # deliberate blocking, no await
            g.seen.append(peer)
            return "finished"
        p.text(q)
    """)
    assert g.start.wait(3)
    g.other = True
    ops = []
    peer = ReactiveSession(app.program, ops.append)
    try:
        peer.run()
        peer.settle(2)
        assert g.seen == [True] and ops[-1]["props"]["body"] == "finished"
    finally:
        g.release.set()
        peer.close()
    app.settle()
    assert g.seen == [True, False]


def test_saturated_sync_query_yields_to_sql_and_peer_and_cancels_waiters(
    mount, monkeypatch
):
    pytest.importorskip("duckdb")
    g = SimpleNamespace(
        entered=threading.Semaphore(0),
        released=threading.Semaphore(0),
        seen=[],
        other=False,
    )
    monkeypatch.setitem(sys.modules, "_sync_test", g)
    app, _ = mount("""
        import palier as p, _sync_test as g
        if not g.other:
            @p.query
            def slow(ctx):
                g.seen.append(1)
                g.entered.release()
                if ctx.cancel_token.wait(10): g.released.release()
            p.text(slow)
        else:
            @p.query
            def other(): return "ready"
            p.text(other)
            d=p.sql.query(p.sql.duckdb(database=":memory:"),"SELECT 21 AS v -- ends here")
            p.metric("result",d.sum("v"))
    """)
    with ExitStack() as stack:
        stack.callback(app.close)
        for _ in range(34):
            slow = ReactiveSession(app.program, lambda op: None)
            stack.callback(slow.close)
            slow.run()
        assert all(g.entered.acquire(timeout=3) for _ in range(28))
        g.other = True
        ops = []
        peer = ReactiveSession(app.program, ops.append)
        stack.callback(peer.close)
        peer.run()
        peer.settle(3)
        assert any(o.get("props", {}).get("body") == "ready" for o in ops)
        assert any(o.get("props", {}).get("value") == "21" for o in ops), ops
    assert all(g.released.acquire(timeout=3) for _ in range(28))
    assert len(g.seen) == 28


def test_checkpoint_omits_oversized_and_unsupported_objects_without_losing_siblings(
    mount,
):
    app, ops = mount("""
        import palier as p
        item = p.state(None)
        p.input("Large", key="large")
        p.toggle("Keep", key="keep")
        @p.command
        def change():
            item.set(object())
        p.button("Change", key="change", command=change)
    """)
    app.update(app.prepare({"k:large": "é" * 66_000, "k:keep": True}))
    app.update(app.prepare({"k:change": True}, intent="change"))
    checkpoint = json.dumps(app.checkpoint())
    assert len(checkpoint) < 65536 and "k:large" not in checkpoint
    ops.clear()
    app.reload(app.program)
    assert _values(ops) == {"Large": "", "Keep": True}
    assert len([o for o in ops if o["op"] == "toast"]) == 1


def test_recover_parent_state_also_bound_inside_lazy_panel(mount):
    app, ops = mount("""
        import palier as p
        name = p.state("", key="text")
        p.text(p.derived(lambda: "parent: " + name()))
        first, second = p.tabs(["A", "B"], lazy=True, key="tabs")
        @second
        def details():
            p.input("Detail", bind=name)
    """)
    app.update(app.prepare({"k:tabs": 1}))
    control = next(o["id"] for o in ops if o.get("props", {}).get("label") == "Detail")
    app.update(app.prepare({control: "saved"}))
    ops.clear()
    app.reload(app.program)
    assert _values(ops)["Detail"] == "saved"
    assert [o["props"]["body"] for o in ops if o.get("kind") == "text"] == [
        "parent: saved"
    ]


def test_reconnecting_does_not_replace_a_pool_still_running_python(mount, monkeypatch):
    g = SimpleNamespace(entered=threading.Event(), release=threading.Event(), slow=True)
    monkeypatch.setitem(sys.modules, "_reconnect", g)
    app, _ = mount("""
        import palier as p, _reconnect as g
        @p.query(inputs={"slow":g.slow})
        def read(slow):
            if slow:
                g.entered.set()
                g.release.wait(8)
            return "finished"
        p.text(read)
    """)
    assert g.entered.wait(3)
    worker = app.program.broker.worker
    pool = worker._loop.sync.executor
    app.close()
    g.slow = False
    ops = []
    peer = ReactiveSession(app.program, ops.append)
    try:
        peer.run()
        peer.settle(2)
        assert ops[-1]["props"]["body"] == "finished"
        assert worker._loop.sync.executor is pool
    finally:
        g.release.set()
        peer.close()
