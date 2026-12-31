"""Live Parquet sharing: assert actual buffers, wire rows and physical collect calls."""

import os
import textwrap
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pyarrow as pa
import pytest
from palier.dataset import Dataset
from palier.ui.session import Program, ReactiveSession
from palier.worker import Worker

pl = pytest.importorskip("polars")


@pytest.fixture
def source(tmp_path):
    p = tmp_path / "orders.parquet"
    pl.DataFrame({
        "id": [1, 2, 3, 4], "name": ["a", "b", "c", "d"], "region": ["N", "S", "N", "S"],
    }).write_parquet(p)
    (tmp_path / "palier.toml").write_text('[sources]\norders = "orders.parquet"')

    def compile_app(body):
        path = tmp_path / "app.py"
        path.write_text("import palier as p\n" + textwrap.dedent(body))
        return Program.load(path)

    return compile_app


@pytest.fixture
def open_app():
    sessions = []

    def start(program):
        ops = []
        app = ReactiveSession(program, ops.append, inspect=True)
        sessions.append(app)
        app.run()
        assert not [op for op in ops if op.get("kind") == "error"]
        return app, ops

    yield start
    for session in sessions:
        session.close()


def work(app):
    return app.stats()["execution"]["work"]


def frame(app):
    (rows,) = (n.peek() for n in app.screen.runtime._nodes.values() if n.kind == "dataset" and n.executions)
    return rows


def address(app):
    return frame(app).to_arrow()["id"].chunk(0).buffers()[1].address


def ids(ops):
    op = next(op for op in reversed(ops) if op["op"] == "table")
    return pa.ipc.open_stream(op["blob"]).read_all()["id"].to_pylist()


def test_same_live_buffers_private_wrappers_no_persistent_copy(source, open_app):
    program = source('p.table(p.data("orders"), row_key="id")')
    one, _ = open_app(program)
    two, _ = open_app(program)
    assert work(one)["scans"] == 1 and work(two)["scans"] == 0
    assert work(two)["plans"] == 0 and work(two)["parquet_hits"] == 1
    assert frame(one) is not frame(two) and address(one) == address(two)
    frame(one).drop_in_place("region")
    assert frame(two)["region"].to_list() == ["N", "S", "N", "S"]
    one.close()
    three, _ = open_app(program)
    assert address(three) == address(two) and "region" in frame(three).columns
    # A new compilation must not inherit the previous revision's live cache.
    other, _ = open_app(Program.load(program.path))
    assert work(other)["scans"] == 1
    two.close()
    three.close()
    assert not program.broker.parquet._live and not program.broker.parquet._keys
    fresh, _ = open_app(program)
    assert work(fresh)["scans"] == 1


def test_filter_values_are_part_of_the_key_and_selections_remain_private(source, open_app):
    program = source("""
        region = p.select("Region", ["N", "S"], key="region")
        d = p.data("orders.parquet").where(region=region).select("name", "id")
        t = p.table(d.sort("id", descending=True).limit(2), row_key="name", key="t")
        p.text(p.derived(lambda: str(t.selection().keys)))
    """)
    a, left = open_app(program)
    b, right = open_app(program)
    assert ids(left) == ids(right) == [3, 1] and address(a) == address(b)
    assert len(program.broker.parquet._keys) == 1
    version = next(op["props"]["ref"] for op in left if op.get("id") == "k:t")
    a.update(a.prepare({"k:t": {"data_version": version, "selection": {"rows": [0]}}}))
    assert left[-1]["props"]["body"] == "('c',)" and right[-1]["props"]["body"] == "()"
    b.update(b.prepare({"k:region": "S"}))
    assert ids(right) == [4, 2] and ids(left) == [3, 1]
    assert work(b)["scans"] == 1
    b.update(b.prepare({"k:region": "N"}))
    assert ids(right) == [3, 1] and work(b)["parquet_hits"] == 2
    restored = next(op["props"] for op in reversed(right) if op.get("id") == "k:t")
    assert address(a) == address(b) and restored["value"]["selection"]["rows"] == []


def test_plan_identity_aliases_projections_and_fail_closed_filters(source, open_app):
    program = source("""
        d = p.data("orders")
        p.table(d.where(region=p.Selection()))
        p.table(d.where(region=[]))
        p.table(d.where(region=p.Selection(empty="none")))
        p.table(p.data("orders.parquet").where(region=p.ALL))
        p.table(d.sort("id").limit(1))
        p.table(d.sort("id", descending=True).limit(1))
        p.table(d.select("id", "name"))
        p.table(d.select("name", "id"))
    """)
    app, ops = open_app(program)
    tables = [op["props"] for op in ops if op.get("kind") == "dataframe"]
    assert [t["rows"] for t in tables] == [4, 0, 0, 4, 1, 1, 4, 4]
    assert tables[0]["ref"] == tables[3]["ref"] != tables[1]["ref"] == tables[2]["ref"]
    assert tables[4]["ref"] != tables[5]["ref"] and tables[6]["ref"] != tables[7]["ref"]
    assert work(app)["parquet_hits"] == 2 and work(app)["scans"] == 6


def test_no_full_read_for_metrics_or_domain_and_no_sharing_arbitrary_expressions(source, open_app):
    program = source("""
        import polars as pl
        d = p.data("orders")
        p.metric("Sum", d.sum("id"))
        p.select("Region", d.distinct("region"))
        p.table(d.select(pl.col("id") * 2))
    """)
    for _ in range(2):
        app, ops = open_app(program)
        assert work(app)["scans"] == 3 and not program.broker.parquet._live
        assert ids(ops) == [2, 4, 6, 8]


def test_release_on_view_disposal(source, open_app):
    program = source("""
        show = p.toggle("Show", True, key="show")
        @p.view
        def contents():
            if show():
                p.table(p.data("orders"), row_key="name")
    """)
    app, _ = open_app(program)
    assert len(program.broker.parquet._live) == len(program.broker.parquet._keys) == 1
    app.update(app.prepare({"k:show": False}))
    assert not program.broker.parquet._live and not program.broker.parquet._keys
    app.update(app.prepare({"k:show": True}))
    assert work(app)["scans"] == 2


def test_same_mtime_replacement_invalidates_new_reads_and_direct_watcher(tmp_path, source, open_app):
    program = source('p.table(p.data("orders.parquet"))')
    one, _ = open_app(program)
    path = tmp_path / "orders.parquet"
    worker = Worker(program.path, None)
    worker.watch_file(path)
    seen = worker._watched_snapshot()
    replacement = tmp_path / "next.parquet"
    pl.DataFrame({"id": [9]}).write_parquet(replacement)
    mtime = path.stat().st_mtime_ns
    os.utime(replacement, ns=(mtime, mtime))
    replacement.replace(path)
    assert worker._watched_snapshot()[path] != seen[path]
    two, ops = open_app(program)
    assert work(two)["scans"] == 1 and ids(ops) == [9]
    assert frame(one)["id"].to_list() == [1, 2, 3, 4]
    path.unlink()
    failed = []
    app = ReactiveSession(program, failed.append)
    try:
        app.run()
        assert any(op.get("kind") == "error" for op in failed)
        assert not any(op["op"] == "table" for op in failed)
    finally:
        app.close()


@pytest.mark.parametrize("replace", [False, True])
def test_concurrent_mounts_join_one_scan_and_do_not_publish_torn_reads(
    tmp_path, source, open_app, monkeypatch, replace,
):
    program = source('p.table(p.data("orders"))')
    pool = program.broker.parquet
    original, read = Dataset._collect, pool.read
    joined = Event()
    calls = []

    def gated(self, lazy, scan):
        calls.append(scan)
        assert joined.wait(5), "the pool lock was held during collect"
        rows = original(self, lazy, scan)
        if replace:
            path = tmp_path / "new.parquet"
            pl.DataFrame({"id": [99]}).write_parquet(path)
            path.replace(tmp_path / "orders.parquet")
        return rows

    def report_join(*args):
        ticket = read(*args)
        if not ticket.done():
            joined.set()
        return ticket

    def run():
        ops = []
        app = ReactiveSession(program, ops.append, inspect=True)
        try:
            app.run()
            return ops, work(app)
        finally:
            app.close()

    with monkeypatch.context() as patch:
        patch.setattr(Dataset, "_collect", gated)
        patch.setattr(pool, "read", report_join)
        with ThreadPoolExecutor(max_workers=2) as threads:
            results = list(threads.map(lambda _: run(), range(2)))
    assert calls == [True] and sum(w["parquet_joins"] for _, w in results) == 1
    assert not pool._live
    if replace:
        for ops, _ in results:
            assert not any(op["op"] == "table" for op in ops)
            assert any("changed during read" in op.get("props", {}).get("body", "") for op in ops)
        _, retry = open_app(program)
        assert ids(retry) == [99]
    else:
        assert all(ids(ops) == [1, 2, 3, 4] for ops, _ in results)


def test_comparison_plan_is_shared_but_distinct_from_an_in_tuple(source, open_app):
    program = source("""
        threshold = p.number("From", 1, key="from")
        d = p.data("orders")
        p.table(d.where(id=p.between(threshold, 3)))
        p.table(d.where(id=(1, 3)))
    """)
    one, first = open_app(program)
    two, second = open_app(program)
    for ops in (first, second):
        tables = [ids([op]) for op in ops if op["op"] == "table"]
        assert tables == [[1, 2, 3], [1, 3]]
    assert work(two)["parquet_hits"] == 2
    one.update(one.prepare({"k:from": 2}))
    assert ids(first) == [2, 3]
    assert ids(second) == [1, 3]


@pytest.mark.parametrize("show_parent", [False, True])
def test_computed_columns_share_only_identical_resolved_plans(source, open_app, show_parent):
    program = source(f"""
        factor = p.number("factor", value=2, key="factor")
        d = p.data("orders")
        {"p.table(d)" if show_parent else ""}
        p.table(d.with_columns(amt=(p.col("id") + 1) * factor))
    """)
    a, _ = open_app(program)
    b, _ = open_app(program)

    def amounts(app):
        return next(
            n.peek().to_arrow()["amt"]
            for n in app.screen.runtime._nodes.values()
            if n.kind == "dataset" and n.executions and "amt" in n.peek().columns
        )

    initial = amounts(a)
    assert initial.chunk(0).buffers()[1].address == amounts(b).chunk(0).buffers()[1].address
    assert work(b)["plans"] == 0
    b.update(b.prepare({"k:factor": 3}))
    assert amounts(a).to_pylist() == [4, 6, 8, 10]
    assert amounts(b).to_pylist() == [6, 9, 12, 15]
    assert amounts(b).chunk(0).buffers()[1].address != initial.chunk(0).buffers()[1].address
