"""The SQL read still belongs to the viewer; only identical disk bytes are shared."""

import threading
from concurrent.futures import ThreadPoolExecutor

import pyarrow as pa
import pytest
from palier.ui.jobs import CancelToken, Context
from palier.ui.remote_duckdb import DuckDBResult
from palier.ui.results import Reader
from palier.ui.session import ReactiveSession
from palier.ui.spool import Spool
from palier.user import UserContext

pytest.importorskip("duckdb")


def _make(pool, values):
    table = pa.table({"id": values})
    ctx = Context(UserContext(), CancelToken())
    return DuckDBResult(
        table.schema, table.to_batches(max_chunksize=1024), None, ctx, spool=pool
    )


def test_second_session_reuses_bytes_at_exact_limit_but_not_its_peer_handle(
    mount, tmp_path, monkeypatch
):
    monkeypatch.setenv("PALIER_RESULT_DIR", str(tmp_path))
    first, _ = mount("""
        import palier as p
        d=p.sql.query(p.sql.duckdb(database=":memory:"),"SELECT i AS id FROM range(100003) t(i)")
        p.table(d,remote=True,row_key="id")
    """)
    first.settle()
    (a,) = first.screen.results.values()
    pool = first.program.broker.worker.spool
    path = a.base.path
    size = path.stat().st_size
    monkeypatch.setenv("PALIER_RESULT_MAX_BYTES", str(size))
    ops = []
    second = ReactiveSession(first.program, ops.append)
    try:
        second.run()
        second.settle()
        assert not [o for o in ops if o.get("kind") == "error"], ops
        (b,) = second.screen.results.values()
        assert a.ref != b.ref and a.keys is not b.keys
        assert list(tmp_path.rglob("rows.parquet")) == [path]
        assert a.base.path == b.base.path and pool.used == size
        first.close()
        assert b.base.read(100002, 1)["id"].to_pylist() == [100002]
        # Retirement is queued on the driver loop, not the UI thread.
        b.retire()
        done = threading.Event()
        b._loop.call_soon_threadsafe(done.set)
        assert done.wait(3)
    finally:
        second.close()
    assert not path.exists() and pool.used == 0


def test_same_prefix_different_last_row_does_not_alias_and_disk_limit_includes_views(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("PALIER_RESULT_DIR", str(tmp_path))
    pool = Spool()
    a = _make(pool, range(5000))
    size = pool.used
    b = _make(pool, [*range(4999), -1])
    assert a.base.path != b.base.path
    assert a.base.read(4999, 1)["id"].to_pylist() == [4999]
    assert b.base.read(4999, 1)["id"].to_pylist() == [-1]
    b._dispose()
    assert pool.used == size
    monkeypatch.setenv("PALIER_RESULT_MAX_BYTES", str(size + 110))
    with pytest.raises(ValueError, match="PALIER_RESULT_MAX_BYTES"):
        _make(pool, range(9999))
    assert pool.used == size
    with pytest.raises(ValueError, match="PALIER_RESULT_MAX_BYTES"):
        Reader(
            a, {"op": "page", "offset": 0, "limit": 10, "sort": 0, "desc": True}
        ).read()
    assert not a.building and not a.views
    assert pool.used == size
    assert list(tmp_path.rglob("rows.parquet")) == [a.base.path]
    a._dispose()
    assert not list(tmp_path.iterdir()) and pool.used == 0


def test_concurrent_publication_and_last_reader_cleanup(tmp_path, monkeypatch):
    monkeypatch.setenv("PALIER_RESULT_DIR", str(tmp_path))
    pool = Spool()
    barrier = threading.Barrier(3)

    def write():
        with pool.writer(b"schema") as sink:
            sink.write(b"abc")
            barrier.wait(timeout=3)
            sink.write(b"123")
        return sink.snapshot

    with ThreadPoolExecutor(max_workers=3) as executor:
        snapshots = list(executor.map(lambda _: write(), range(3)))
    assert len(set(snapshots)) == 1 and pool.used == 6
    assert snapshots[0].path.read_bytes() == b"abc123"
    snapshots.clear()
    assert not list(tmp_path.iterdir()) and pool.used == 0
