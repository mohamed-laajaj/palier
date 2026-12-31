"""Cross-layer checks: failed commits, session lifetimes and versioned inputs."""

import json
import re
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import palier as p
import pyarrow as pa
import pytest
from palier.reactive import Runtime, watch
from palier.ui.session import ReactiveSession
from palier.worker import Worker


def latest(ops, key):
    return next(
        o for o in reversed(ops) if o.get("op") == "set" and o["id"] == "k:" + key
    )


def metrics(ops):
    return {
        o["props"]["label"]: o["props"]["value"]
        for o in ops
        if o.get("kind") == "metric"
    }


def test_domain_failure_after_pull_rolls_back_dependencies_dirty_bits_and_revision():
    runtime, seen = Runtime(), []

    def normalize(value, old):
        if value == 9:
            raise ValueError("not a supported domain")
        return value

    with runtime.mount():
        left, right, swap = p.state(1), p.state(9), p.state(False)
        branch = p.derived(lambda: right() if swap() else left())
        target = p.state(1)
        runtime.constrain(target, branch, normalize)
        watch(p.derived(lambda: (branch(), target())), seen.append)

    versions = runtime.revision, branch.version, swap.version, branch.executions
    with pytest.raises(ValueError, match="domain"):
        swap.set(True)
    assert (
        runtime.revision,
        branch.version,
        swap.version,
        branch.executions,
    ) == versions
    assert (swap.peek(), branch.peek(), target.peek()) == (False, 1, 1)
    right.set(7)
    assert seen == [(1, 1)] and branch.executions == versions[-1]
    left.set(3)
    swap.set(True)
    assert seen == [(1, 1), (3, 3), (7, 7)]


def test_rejected_command_then_live_filter_then_reset(mount):
    app, ops = mount("""
        import palier as p
        x = p.number("X", 1, min=0, max=10, key="x")
        s = p.state(p.Selection(("A",), "none"))
        p.select("Group", lambda: ["A","B"], multiple=True, empty="none", bind=s, key="m")
        p.metric("double", p.derived(lambda: x()*2))
        @p.command
        def invalid():
            x.set(5)
            s.set(["B"])
        @p.command
        def reset():
            s.set(p.Selection())
        @p.command
        def overflow():
            x.set(11)
        p.button("Reject", command=invalid, key="reject")
        p.button("Reset", command=reset, key="reset")
        p.button("Overflow", command=overflow, key="overflow")
    """)
    for action in ["reject", "overflow"]:
        app.update(app.prepare({"k:" + action: True}, intent=action))
        assert latest(ops, action)["props"]["error"]
        assert app.screen.controls["k:x"].state.peek() == 1
        assert metrics(ops)["double"] == "2"
    app.update(app.prepare({"k:x": 7}))
    assert metrics(ops)["double"] == "14"
    app.update(app.prepare({"k:reset": True}, intent="reset"))
    assert app.screen.controls["k:m"].state.peek() == p.Selection((), "none")
    assert latest(ops, "m")["props"]["value"] == []


def test_component_invalid_number_is_a_leaf_error_and_recovers(tmp_path, mount):
    (tmp_path / "c.mjs").write_text("export function mount() {}")
    app, ops = mount("""
        import palier as p
        x = p.number("X", 1, key="x")
        p.metric("double", p.derived(lambda: x()*2))
        p.component("c.mjs", props=p.derived(lambda: {"nested":[float("nan") if x()==3 else x()]}),key="c")
    """)
    app.update(app.prepare({"k:x": 3}))
    assert latest(ops, "c")["kind"] == "error" and metrics(ops)["double"] == "6"
    app.update(app.prepare({"k:x": 4}))
    assert latest(ops, "c")["props"]["data"] == {"nested": [4]}
    for op in ops:
        if op["op"] == "set":
            json.dumps(op, allow_nan=False)


@pytest.mark.parametrize("fail", [False, True])
def test_command_survives_navigation_and_announces_completion(mount, causes, monkeypatch, fail):
    gate = SimpleNamespace(
        entered=threading.Event(), release=threading.Event(), effects=[], fail=fail
    )
    monkeypatch.setitem(sys.modules, "_navigation_gate", gate)
    app, ops = mount("""
        import asyncio, palier as p, _navigation_gate as gate
        def orders():
            @p.command
            async def submit(ctx):
                gate.entered.set()
                while not gate.release.is_set():
                    await asyncio.sleep(.005)
                if gate.fail:
                    raise RuntimeError("payment refused")
                gate.effects.append(ctx.intent_id)
            p.button("Submit", command=submit, key="send")
        p.navigation({"Orders": orders, "Results": lambda: p.text("Results")})
    """)
    nav = next(o["id"] for o in ops if o.get("kind") == "tabs")
    app.update(app.prepare({"k:send": True}, intent="payment"))
    try:
        assert gate.entered.wait(2)
        app.update(app.prepare({nav: 1}))
        assert "k:send" not in app.screen.commands
    finally:
        gate.release.set()
    app.settle()
    assert gate.effects == ([] if fail else ["payment"])
    (notice,) = [o for o in ops if o["op"] == "toast"]
    if fail:
        assert re.fullmatch(r"Command failed\. Reference: E-[0-9A-F]{8}", notice["body"])
    else:
        assert notice["body"] == "Command completed."
    assert [str(error) for _, error in causes] == (["payment refused"] if fail else [])
    assert not app.screen.jobs.active


def test_undelivered_result_retires_as_soon_as_superseded(mount):
    pytest.importorskip("duckdb")
    app, ops = mount("""
        import palier as p
        n = p.number("Limit", 0, key="n")
        d = p.sql.query(p.sql.duckdb(database=":memory:"), "SELECT i AS id FROM range(1000) t(i)")
        p.table(d.where(id=p.gte(n)), row_key="id", remote=True, key="t")
    """)
    jobs = app.screen.jobs
    for n in range(1, 5):
        assert jobs.wait(5)
        (ready,) = jobs.ready.values()
        assert not ready.error and not ready.value.expired
        app.update(app.prepare({"k:n": n}))
        assert ready.value.expired
    app.settle()
    (handle,) = app.screen.results.values()
    assert not handle.expired and handle.base.rows == 996
    assert latest(ops, "t")["props"]["ref"] == handle.ref


def test_pinned_bigquery_snapshot_shares_kpis_but_refresh_starts_a_new_cut(
    mount, monkeypatch
):
    fetched, opened = [], []

    async def fetch(statement, ctx):
        fetched.append(statement.params)
        return pa.table({"_a0": [3]})

    async def stream(statement, ctx, builder):
        opened.append(statement.params)
        table = pa.table({"n": [1, 2]})
        return builder(table.schema, table.to_batches())

    monkeypatch.setitem(
        sys.modules, "_fake_cloud", SimpleNamespace(fetch=fetch, stream=stream)
    )
    app, ops = mount("""
        import palier as p, _fake_cloud as fake
        d = p.data(p.sql.Source("bigquery", "proj.d.t", fake.fetch, stream=fake.stream,
                                scope="global", ttl=600, snapshot=True))
        p.metric("sum", d.sum("n"))
        p.table(d, remote=True)
        @p.command
        def refresh():
            d.refresh()
        p.button("Refresh", command=refresh, key="refresh")
    """)
    app.settle()
    for _ in range(4):
        other = ReactiveSession(app.program, lambda _: None)
        try:
            other.run()
            other.settle()
        finally:
            other.close()
    assert len(opened) == 5 and len(fetched) == 1
    assert opened[0] and all(stamp == fetched[0] for stamp in opened)
    app.update(app.prepare({"k:refresh": True}, intent="fresh"))
    app.settle()
    assert len(fetched) == 2 and fetched[0] != fetched[1] == opened[-1]
    assert metrics(ops)["sum"] == "3"


def test_watcher_caches_module_paths_but_detects_new_imports(tmp_path, monkeypatch):
    source = tmp_path / "app.py"
    source.write_text("")
    worker = Worker(source, None)
    worker._watched_snapshot()
    calls = []
    py_reads = []
    real = Path.resolve
    real_read = Path.read_bytes

    def resolve(path, *args, **kwargs):
        calls.append(path)
        return real(path, *args, **kwargs)

    def read_bytes(path, *args, **kwargs):
        if path.suffix == ".py":
            py_reads.append(path)
        return real_read(path, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", resolve)
    monkeypatch.setattr(Path, "read_bytes", read_bytes)
    worker._watched_snapshot()
    assert calls == [] and py_reads == []
    local = tmp_path / "panel.py"
    local.write_text("x = 1")
    monkeypatch.setitem(sys.modules, "_panel", SimpleNamespace(__file__=str(local)))
    before = worker._watched_snapshot()[local]
    local.write_text("x = 200")
    assert worker._watched_snapshot()[local] != before
    monkeypatch.setenv("PALIER_WATCH", "0")
    off = Worker(source, None)
    off.watch_file(local)
    assert not off.watching and not off._extra_watched


@pytest.mark.parametrize("ext", ["csv", "parquet"])
def test_file_swap_updates_siblings_in_the_same_commit_as_a_filter(
    tmp_path, mount, ext
):
    pl = pytest.importorskip("polars")
    path = tmp_path / ("rows." + ext)

    def replace(value):
        data = pl.DataFrame({"n": [value, value], "item": ["a", "b"]})
        temp = tmp_path / "new"
        getattr(data, "write_" + ext)(temp)
        temp.replace(path)

    replace(1)
    app, ops = mount(f"""
        import palier as p
        d = p.data("rows.{ext}")
        f = d.where(item=p.select("Item", ["a","b"], key="item"))
        p.metric("sum", f.sum("n"))
        p.metric("max", d.max("n"))
        p.bar(d, x="item",y="n",key="bar")
        p.table(f)
    """)
    ops.clear()
    replace(7)
    app.update(app.prepare({"k:item": "b"}))
    assert metrics(ops) == {"sum": "7", "max": "7"}
    assert latest(ops, "bar")["props"]["series"][0]["values"] == [7, 7]
    blob = next(o["blob"] for o in ops if o["op"] == "table")
    assert pa.ipc.open_stream(blob).read_all().to_pydict() == {"n": [7], "item": ["b"]}


def test_int32_arithmetic_and_unsigned_group_counts_widen_before_operation(mount):
    pytest.importorskip("polars")
    _, ops = mount("""
        import palier as p, polars as pl
        d = p.data(pl.DataFrame({"n":[50000, 3], "price":[60000, 2], "group":[0,1]},
            schema={"n":pl.Int32, "price":pl.Int32, "group":pl.Int32}))
        p.metric("amount", d.with_columns(amount=p.col("n")*p.col("price")).sum("amount"))
        g = d.group_by("group").summarize({"n":p.count(), "u":p.count_distinct("price")})
        p.table(g.with_columns(diff=p.col("n")-p.col("u")-p.col("u")))
    """)
    assert int(metrics(ops)["amount"]) == 50000 * 60000 + 6
    frame = pa.ipc.open_stream(
        next(o["blob"] for o in ops if o["op"] == "table")
    ).read_all()
    assert frame["diff"].to_pylist() == [-1, -1]
    assert all(frame[name].type == pa.int64() for name in ("n", "u", "diff"))


@pytest.mark.parametrize("backend", ["polars", "duckdb"])
def test_sort_uses_values_before_projection_and_numeric_filter_parity(backend, mount):
    pytest.importorskip("polars")
    source = """p.data(pl.DataFrame({
        "id":[1,2,3,4], "n":[0,1,None,2],
        "amount":[Decimal("10.00"), Decimal("11.50"), Decimal("12.00"), Decimal("13.00")],
    }))"""
    if backend == "duckdb":
        pytest.importorskip("duckdb")
        source = '''p.sql.query(p.sql.duckdb(database=":memory:"), """
            SELECT * FROM (VALUES (1,0,10.00),(2,1,11.50),(3,NULL,12.00),(4,2,13.00))
            AS t(id,n,amount)
        """)'''
    app, ops = mount(
        """
        import palier as p, polars as pl
        from decimal import Decimal
        d = SOURCE
        p.metric("int", d.where(n=(0.0,1.5)).sum("id"))
        p.metric("decimal", d.where(amount=(10,13)).sum("id"))
        p.metric("mixed", d.where(n=(None,2,1.5)).sum("id"))
        order=d.sort("amount", descending=True)
        changed=order.with_columns(amount=p.col("amount")*-1).where(id=p.gt(0))
        p.metric("changed",changed.limit(2).sum("id"))
        p.metric("removed",order.select("id").limit(2).sum("id"))
        p.table(changed.select("id","amount").limit(2))
    """.replace("SOURCE", source.replace("\n", " "))
    )
    app.settle()
    assert not [o for o in ops if o.get("kind") == "error"]
    assert {k: int(v) for k, v in metrics(ops).items()} == {
        "int": 1,
        "decimal": 5,
        "mixed": 7,
        "changed": 7,
        "removed": 7,
    }
    frame = pa.ipc.open_stream(
        next(o["blob"] for o in ops if o["op"] == "table")
    ).read_all()
    assert frame.column_names == ["id", "amount"]
    assert frame["id"].to_pylist() == [4, 3]
    assert frame["amount"].to_pylist() == [-13, -12]


def test_mixed_numeric_filter_does_not_alias_large_identifiers(mount):
    pytest.importorskip("polars")
    _, ops = mount("""
        import palier as p
        d=p.data({"id":[2**53, 2**53+1, None],"value":[1,2,4]})
        p.metric("sum", d.where(id=(2**53+1,1.5)).sum("value"))
    """)
    assert metrics(ops) == {"sum": "2"}


def test_duckdb_only_widens_narrow_operands_not_projected_aliases(mount):
    pytest.importorskip("duckdb")
    app, ops = mount("""
        import palier as p
        d = p.sql.query(p.sql.duckdb(database=":memory:"), "SELECT 50000 AS n, 60000 AS price")
        p.table(d.with_columns(total=p.col("n") * p.col("price"),alias=p.col("n")))
    """)
    app.settle()
    assert not [o for o in ops if o.get("kind") == "error"]
    frame = pa.ipc.open_stream(
        next(o["blob"] for o in ops if o["op"] == "table")
    ).read_all()
    assert frame["alias"].type == pa.int32()
    assert frame["total"].to_pylist() == [3000000000]


def test_late_completion_after_last_reader_left_releases_resource(mount):
    import asyncio

    app, _ = mount('import palier as p\np.text("Ready")')
    jobs = app.screen.jobs
    started, retired = threading.Event(), threading.Event()

    async def ignores_cancellation(ctx, publish):
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            # Like a driver that returns its snapshot despite cancellation.
            ctx._unclaimed.append(retired.set)
            return object()

    ticket = jobs.start(ignores_cancellation, lambda _: pytest.fail("stale delivery"))
    assert started.wait(3)
    ticket.cancel()
    assert retired.wait(3)
    assert not jobs.ready and not jobs.active


def test_reconnecting_with_the_same_url_keeps_the_live_result(mount):
    pytest.importorskip("duckdb")
    app, ops = mount(
        """
        import palier as p
        d = p.sql.query(p.sql.duckdb(database=":memory:"), "SELECT 'N' AS label")
        chosen = p.select("Regions", ["N","S"], multiple=True, url="regions", key="f")
        p.table(d.where(label=chosen), remote=True, key="r")
    """,
        query={"regions": ["N"]},
    )
    app.settle()
    (handle,) = app.screen.results.values()
    ops.clear()
    app.resume({"regions": ["N"], "unrelated": ["x"]})
    app.settle()
    assert not handle.expired and list(app.screen.results.values()) == [handle]
    assert not [o for o in ops if o.get("op") == "set"]
    assert {"op": "query", "params": {"regions": ["N"]}} in ops


def test_unrecoverable_structural_failure_replaces_screen_instead_of_mixing_views(
    mount,
):
    app, ops = mount("""
        import palier as p
        show = p.toggle("Panel", key="show")
        target = p.state("N")
        @p.view
        def panel():
            if not show():
                p.number("Old", 1, key="old")
                return
            p.number("New", 2, key="new")
            def reject(domain, value):
                raise ValueError("unusable domain")
            target.owner.runtime.constrain(target, p.derived(lambda: ["S"]), reject)
    """)
    assert set(app.screen.controls) == {"k:show", "k:old"}
    ops.clear()
    app.update(app.prepare({"k:show": True}))
    assert not app.screen.controls
    assert {o["id"] for o in ops if o["op"] == "del"} >= {"k:old", "k:show"}
    assert [o["kind"] for o in ops if o["op"] == "set"] == ["error"]


def test_private_snapshot_date_and_cache_are_scoped_by_roles(mount, monkeypatch):
    from palier.user import UserContext

    opened, queries = [], []

    async def fetch(statement, ctx):
        queries.append(ctx.user)
        return pa.table({"_a0": [1]})

    async def stream(statement, ctx, builder):
        opened.append(statement.params)
        table = pa.table({"n": [1]})
        return builder(table.schema, table.to_batches())

    monkeypatch.setitem(
        sys.modules, "_scope_driver", SimpleNamespace(fetch=fetch, stream=stream)
    )
    user = UserContext(authenticated=True, id="a", roles=("viewer",))
    other = UserContext(authenticated=True, id="a", roles=("editor",))
    app, _ = mount(
        """
        import palier as p, _scope_driver as driver
        d = p.data(p.sql.Source("bigquery", "proj.d.t", driver.fetch, stream=driver.stream,
                                scope="user", ttl=600, snapshot=True))
        p.table(d, remote=True)
        p.metric("n", d.sum("n"))
    """,
        user=user,
    )
    app.settle()
    for principal in (user, other, user):
        session = ReactiveSession(app.program, lambda _: None, user=principal)
        try:
            session.run()
            session.settle()
        finally:
            session.close()
    assert queries == [user, other]
    assert opened[0] == opened[1] == opened[3] != opened[2]
