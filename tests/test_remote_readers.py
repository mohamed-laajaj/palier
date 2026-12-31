"""Stress the real Parquet/Arrow boundary. All BigQuery jobs and transports are local doubles."""

import asyncio
import datetime as dt
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from types import SimpleNamespace

import pyarrow as pa
import pytest
from palier.dataset import sql
from palier.ui.jobs import CancelToken, Context
from palier.ui.remote_duckdb import DuckDBResult
from palier.ui.results import POSITION, Reader
from palier.user import UserContext

pytest.importorskip("duckdb")


def _handle(table):
    return DuckDBResult(
        table.schema, table.to_batches(), "id", Context(UserContext(), CancelToken())
    )


def _read(handle, **options):
    return Reader(handle, {"op": "page", "limit": 50, "offset": 0, **options})


def test_slow_sort_does_not_block_cached_or_unrelated_views_and_coalesces(monkeypatch):
    handle = _handle(pa.table({"id": [2, 1, 3], "team": ["red", "blue", "red"]}))
    warm = _read(handle, q="red")
    warm.read()
    entered, release = threading.Event(), threading.Event()
    builds = []
    build = handle._build_view

    def paused(sort, *args):
        if sort == 0:
            builds.append(sort)
            entered.set()
            assert release.wait(10)
        return build(sort, *args)

    monkeypatch.setattr(handle, "_build_view", paused)
    with ThreadPoolExecutor(max_workers=5) as pool:
        try:
            first = pool.submit(_read(handle, sort=0).read)
            assert entered.wait(3)
            second = pool.submit(_read(handle, sort=0).read)
            cancelled = _read(handle, sort=0)
            waiting = pool.submit(cancelled.read)
            again = _read(handle, q="red")
            assert pool.submit(again.read).result(3)[0]["indices"] == [0, 2]
            assert again.file is warm.file
            assert pool.submit(_read(handle, q="blue").read).result(3)[0][
                "indices"
            ] == [1]
            cancelled.stop()
            with pytest.raises(ValueError, match="Cancelled"):
                waiting.result(3)
            assert not first.done() and not second.done()
        finally:
            release.set()
        assert (
            first.result(3)[0]["indices"] == second.result(3)[0]["indices"] == [1, 0, 2]
        )
    assert builds == [0] and not handle.building and len(handle.views) == 2
    # Eviction cannot redirect a previously acquired export lease.
    assert warm.file.read(0, 2)["id"].to_pylist() == [2, 3]


def test_cancelled_leader_releases_the_next_reader(monkeypatch):
    handle = _handle(pa.table({"id": [4, 2]}))
    one, two = _read(handle, sort=0), _read(handle, sort=0)
    entered = threading.Event()
    build = handle._build_view

    def paused(*args):
        if args[-1] is one:
            entered.set()
            assert one.stopped.wait(5)
        return build(*args)

    monkeypatch.setattr(handle, "_build_view", paused)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(one.read)
        assert entered.wait(3)
        second = pool.submit(two.read)
        one.stop()
        with pytest.raises(ValueError, match="Cancelled"):
            first.result(3)
        assert second.result(3)[0]["indices"] == [1, 0]
    assert not handle.building


def _arrow_values():
    big = pa.decimal256(76, 38)
    values = [
        Decimal(
            "100000000000000000000000000000.00000000000000000000000000000000000002"
        ),
        Decimal(
            "100000000000000000000000000000.00000000000000000000000000000000000001"
        ),
        Decimal("-1e-38"),
        None,
        Decimal("-12.3"),
        Decimal(0),
        Decimal("2.7"),
    ]
    return pa.table(
        {
            "id": range(len(values)),
            "day": pa.array([dt.date(2026, 12, 30)] * len(values), type=pa.date32()),
            "ca": pa.array(
                [Decimal("12.000000001")] * len(values), type=pa.decimal128(38, 9)
            ),
            "wide": pa.array(values, type=big),
            "record": pa.array(
                [{"items": [x]} for x in values],
                type=pa.struct([("items", pa.list_(big))]),
            ),
        }
    )


def _fake_sdk(monkeypatch, job, reader):
    sdk = pytest.importorskip("google.cloud.bigquery")
    calls = []

    def submit(query, job_config):
        calls.append(query)
        return job

    monkeypatch.setattr(
        sdk, "Client", lambda **kw: SimpleNamespace(query=submit, close=lambda: None)
    )
    monkeypatch.setitem(
        sys.modules,
        "google.cloud.bigquery_storage",
        SimpleNamespace(BigQueryReadClient=reader),
    )
    return calls


def _job(batches, total_rows=None):
    return SimpleNamespace(
        destination="temporary.result",
        total_bytes_processed=57,
        total_bytes_billed=84,
        result=lambda: SimpleNamespace(
            to_arrow_iterable=batches, total_rows=total_rows
        ),
        cancel=lambda: None,
    )


def test_real_bigquery_row_iterator_decodes_two_rest_pages_offline(monkeypatch, mount):
    sdk = pytest.importorskip("google.cloud.bigquery")
    field = sdk.SchemaField
    schema = [
        field("id", "INTEGER"),
        field("day", "DATE"),
        field("ca", "NUMERIC"),
        field("wide", "BIGNUMERIC"),
        field("rec", "RECORD", fields=[field("child", "STRING")]),
    ]
    huge = "123456789012345678901234567890.00000000000000000000000000000000000002"
    tiny = "0." + "0" * 37 + "1"
    requests = []

    def row(*values):
        return {"f": [{"v": v} for v in values]}

    def next_page(**kwargs):
        requests.append(kwargs["query_params"]["pageToken"])
        return {"totalRows": "2", "rows": [row("2", "2026-01-03", "3.12", tiny, None)]}

    rows = sdk.table.RowIterator(
        SimpleNamespace(project="test"),
        next_page,
        "/offline",
        schema,
        total_rows=2,
        first_page_response={
            "totalRows": "2",
            "pageToken": "next",
            "rows": [row("1", "2026-01-01", "1.000000001", huge, row("hello"))],
        },
    )
    job = _job(None)
    job.result = lambda: rows
    _fake_sdk(monkeypatch, job, None)
    app, ops = mount("""
        import palier as p
        s = p.sql.bigquery("example.fake.input", project="fake", read_api="rest")
        p.table(p.data(s), remote=True, row_key="id")
    """)
    app.settle()
    assert requests == ["next"], ops
    (handle,) = app.screen.results.values()
    _, blob = _read(handle, sort=3).read()
    assert pa.ipc.open_stream(blob).read_all().to_pydict() == {
        "id": [2, 1],
        "day": [dt.date(2026, 1, 3), dt.date(2026, 1, 1)],
        "ca": [Decimal("3.12"), Decimal("1.000000001")],
        "wide": [Decimal(tiny), Decimal(huge)],
        "rec": [None, {"child": "hello"}],
    }


@pytest.mark.parametrize("mode", ["auto", "rest", "missing"])
def test_bigquery_arrow_preserves_date_numeric_bignumeric_and_nested_struct(
    monkeypatch, mount, mode
):
    data = _arrow_values()
    closed, reads = [], []
    reader = SimpleNamespace(transport=SimpleNamespace(close=lambda: closed.append(1)))

    def batches(**options):
        reads.append(options)
        yield from data.to_batches(max_chunksize=3)

    sent = _fake_sdk(monkeypatch, _job(batches, len(data)), lambda: reader)
    if mode == "missing":
        monkeypatch.setitem(sys.modules, "google.cloud.bigquery_storage", None)
    app, ops = mount(f"""
        import palier as p
        s = p.sql.bigquery("example.fake.input", project="fake", read_api={"rest" if mode == "rest" else "auto"!r})
        p.table(p.data(s), remote=True, row_key="id")
    """)
    app.settle()
    assert not [o for o in ops if o.get("kind") == "error"], ops
    assert len(sent) == 1 and app.screen.runtime.work.bytes_billed == 84
    if mode == "auto":
        assert reads == [
            {"bqstorage_client": reader, "max_queue_size": 1, "max_stream_count": 1}
        ]
        assert closed == [1]
    else:
        assert reads == [{"bqstorage_client": None}] and not closed
    (handle,) = app.screen.results.values()
    assert handle.base.read(0, 50).drop([POSITION]).equals(data)
    expected = data.take([4, 2, 5, 6, 1, 0, 3])
    meta, blob = _read(handle, sort=3).read()
    assert meta["indices"] == [4, 2, 5, 6, 1, 0, 3]
    assert pa.ipc.open_stream(blob).read_all().equals(expected)
    export = Reader(handle, {"op": "export_next", "sort": 3, "q": "2026-12-30"})
    assert pa.ipc.open_stream(export.read()[1]).read_all().equals(expected)
    assert len(sent) == 1


@pytest.mark.parametrize(
    "reason", ["Storage unavailable", "Incomplete BigQuery result"]
)
def test_bigquery_partial_storage_error_never_restarts_or_publishes_a_prefix(
    mount, error_detail, monkeypatch, reason
):
    closed = []

    def batches(**kw):
        assert kw["bqstorage_client"] is not None
        yield pa.record_batch({"id": [1]})
        if reason == "Storage unavailable":
            raise RuntimeError(reason)

    transport = SimpleNamespace(close=lambda: closed.append(1))
    sent = _fake_sdk(
        monkeypatch, _job(batches, 2), lambda: SimpleNamespace(transport=transport)
    )
    app, ops = mount("""
        import palier as p
        p.table(p.data(p.sql.bigquery("project.fake.orders",project="fake")),remote=True)
    """)
    app.settle()
    assert len(sent) == 1 and closed == [1] and not app.screen.results
    assert any(reason in error_detail(o) for o in ops if o.get("kind") == "error")


def test_cancelling_a_blocked_storage_read_interrupts_transport_and_job(monkeypatch):
    started, closed, cancelled = threading.Event(), threading.Event(), threading.Event()

    def batches(**kw):
        started.set()
        assert closed.wait(5)
        raise RuntimeError("interrupted")
        yield  # pragma: no cover

    job = _job(batches)
    job.cancel = cancelled.set
    transport = SimpleNamespace(close=closed.set)
    _fake_sdk(monkeypatch, job, lambda: SimpleNamespace(transport=transport))

    async def cancel():
        ctx = Context(UserContext(), CancelToken())
        stream = sql.bigquery("project.fake.input", project="fake").stream
        task = asyncio.create_task(
            stream(sql.Statement("SELECT 1", ()), ctx, lambda *args: pytest.fail())
        )
        assert await asyncio.to_thread(started.wait, 3)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 3)
        assert closed.is_set() and cancelled.is_set()

    asyncio.run(cancel())


def test_bounded_bigquery_uses_decimal_text_only_at_the_polars_boundary(
    mount, monkeypatch
):
    pytest.importorskip("polars")
    data = _arrow_values()
    job = _job(None)
    job.to_arrow = lambda **kwargs: data
    _fake_sdk(monkeypatch, job, None)
    app, ops = mount("""
        import palier as p
        p.table(p.data(p.sql.bigquery("project.fake.input", project="fake")))
    """)
    app.settle()
    table = pa.ipc.open_stream(
        next(o["blob"] for o in ops if o["op"] == "table")
    ).read_all()
    assert table["wide"][0].as_py() == format(data["wide"][0].as_py(), "f")
    assert table["record"][0].as_py()["items"][0] == table["wide"][0].as_py()
    assert table["ca"][0].as_py() == Decimal("12.000000001")
    assert (
        sql._bq_type(Decimal("1e-38")) == sql._bq_type(Decimal("1e29")) == "BIGNUMERIC"
    )
    assert sql._bq_type(Decimal("1e-9")) == "NUMERIC"
