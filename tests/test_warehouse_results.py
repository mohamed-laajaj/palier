"""Driver boundaries: all data is synthetic; BigQuery clients are replaced before mount."""

import asyncio
import datetime as dt
import json
import re
import sys
import threading
import time
import urllib.error
from decimal import Decimal
from types import SimpleNamespace

import pyarrow as pa
import pytest
from palier.dataset import sql
from palier.ui.jobs import CancelToken, Context
from palier.ui.remote import RemoteReads
from palier.ui.remote_duckdb import DuckDBResult
from palier.ui.results import MAX_BYTES, ResultBuilder
from palier.user import UserContext
from test_server_boundaries import SERVER, _app, _get, _run
from test_server_protocol import _settled
from websockets.sync.client import connect


def _credit(op="page", stream="s", seq=0, **kw):
    return {
        "id": f"{stream}:{seq}",
        "seq": seq,
        "stream": stream,
        "op": op,
        "limit": 4,
        "offset": 0,
        **kw,
    }


def _decode(reply):
    assert "error" not in reply["params"], reply
    return pa.ipc.open_stream(reply["blob"]).read_all()


def _drive(handle, fn):
    return asyncio.run_coroutine_threadsafe(fn(), handle._loop).result(10)


def test_duckdb_budget_and_actual_ipc_guard_do_not_rescan(mount):
    pytest.importorskip("duckdb")
    app, ops = mount("""
        import palier as p
        conn = p.sql.duckdb(database=":memory:", max_local_bytes=8192)
        d = p.sql.query(conn, "SELECT i AS id FROM range(10) t(i)")
        p.table(d, row_key="id", key="tiny")
        p.table(d, remote=True, key="forced")
        p.table(p.sql.query(conn, "SELECT i AS id, repeat('x', 5000) AS s FROM range(6) t(i)"), key="wide")
        p.table(p.sql.query(conn, "SELECT * FROM range(100003)"), key="big")
    """)
    app.settle()
    assert not [op for op in ops if op.get("kind") == "error"], ops
    tables = {op["id"]: op["props"] for op in ops if op.get("kind") == "dataframe"}
    assert {k: v["result_backend"] for k, v in tables.items()} == {
        "k:tiny": "arrow",
        "k:wide": "duckdb",
        "k:big": "duckdb",
        "k:forced": "duckdb",
    }
    assert tables["k:tiny"]["ref"] != tables["k:tiny"]["data_version"]
    assert app.screen.results[tables["k:wide"]["ref"]].base.read(0, 10)[
        "id"
    ].to_pylist() == list(range(6))
    assert tables["k:big"]["rows"] == 100003
    assert app.screen.runtime.work.sql_queries == 4


def test_underestimate_reuses_live_reader_and_bounds_each_actual_credit():
    pytest.importorskip("duckdb")
    data = pa.table({"id": range(100), "s": ["é" * 280] * 100})
    builder = ResultBuilder(Context(UserContext(), CancelToken()), "id", 4096, 4096, ())
    builder.estimate(400)
    progress = []

    def source():
        for i, batch in enumerate(data.to_batches(max_chunksize=3)):
            progress.append(i)
            yield batch

    result = builder(data.schema, source())
    assert isinstance(result, DuckDBResult) and progress == list(range(34))

    async def read():
        result.activate(60, builder.target)
        replies = []
        service = RemoteReads(replies.append)
        await service.serve(_credit("export_next"), result)
        assert not replies[0]["params"]["done"]
        result.retire()
        await service.serve(_credit(stream="new"), result)
        assert replies.pop()["params"]["error"] == "expired"
        await service.serve(_credit("export_next"), result)
        assert replies.pop()["params"]["error"] == "expired"
        while not replies[-1]["params"]["done"]:
            await service.serve(_credit("export_next", seq=len(replies)), None)
        assert all(len(r["blob"]) <= builder.target for r in replies)
        assert pa.concat_tables([_decode(r) for r in replies]).equals(data)
        assert not service.readers and not result._leases

    asyncio.run(read())


@pytest.mark.parametrize(
    "kwargs",
    [
        {"max_local_bytes": -1},
        {"max_local_bytes": False},
        {"target_batch_bytes": MAX_BYTES + 1},
        {"target_batch_bytes": 0},
        {"result_ttl": 0},
        {"result_ttl": float("nan")},
    ],
)
def test_bad_budgets_are_configuration_errors(kwargs):
    with pytest.raises(ValueError):
        sql.duckdb(database=":memory:", **kwargs)


@pytest.mark.skipif(not SERVER.is_file(), reason="build the release binary first")
def test_remote_failure_only_returns_the_journal_reference(tmp_path, capfd):
    pytest.importorskip("duckdb")
    source = """
        import palier as p
        from palier.ui.remote_duckdb import DuckDBResult
        async def broken(self, reader):
            raise PermissionError("private table value")
        DuckDBResult.pull = broken
        result = p.sql.query(p.sql.duckdb(database=":memory:"), "SELECT 1 AS id")
        p.table(result, remote=True, key="remote")
    """
    with _app(tmp_path, source) as url, connect(url.replace("http:", "ws:") + "/ws") as ws:
        sid = json.loads(ws.recv(timeout=5))["sid"]
        ref = _settled(ws)["k:remote"]["props"]["ref"]
        with pytest.raises(urllib.error.HTTPError) as error:
            _get(f"{url}/table/{sid}/{ref}?limit=1")
        response = error.value
        assert response.code == 502 and response.read() == b""
        incident = response.headers["X-Palier-Error-Reference"]
        assert re.fullmatch("E-[0-9A-F]{8}", incident)
        assert response.headers["Cache-Control"] == "no-store"
    log = capfd.readouterr().err
    assert f"{incident} PermissionError" in log and "private table value" not in log


@pytest.mark.skipif(not SERVER.is_file(), reason="build the release binary first")
def test_auto_local_wire_selection_and_http_expiration(tmp_path):
    pytest.importorskip("duckdb")
    with (
        _app(
            tmp_path,
            """
        import palier as p
        conn = p.sql.duckdb(database=":memory:",result_ttl=0.8)
        d = p.sql.query(conn, "SELECT i + 10 AS id FROM range(10) t(i)")
        t = p.table(d, remote="auto", key="small", row_key="id")
        p.text(p.derived(lambda: str(t.selection().keys)))
        p.table(d, remote=True, key="remote")
    """,
        ) as url,
        connect(url.replace("http:", "ws:") + "/ws") as ws,
    ):
        sid = json.loads(ws.recv(timeout=5))["sid"]
        elems = _settled(ws)
        small, remote = (elems["k:" + k]["props"] for k in ("small", "remote"))
        prefix = f"{url}/table/{sid}/"
        assert not small["remote"] and remote["remote"]
        assert json.loads(_get(prefix + small["ref"] + "?limit=1"))["total"] == 10
        ops, _ = _run(
            ws,
            {
                "k:small": {
                    "data_version": small["data_version"],
                    "selection": {"rows": [2]},
                }
            },
        )
        assert any(o["props"].get("body") == "(12,)" for o in ops)
        base = prefix + remote["ref"]
        assert json.loads(_get(base + "?limit=1"))["total"] == 10
        time.sleep(0.9)
        for endpoint in ("?limit=1", "/export?format=csv"):
            with pytest.raises(urllib.error.HTTPError) as err:
                _get(base + endpoint)
            assert err.value.code == 410


def _sdk(monkeypatch, *, block=False, missing=False):
    sdk = pytest.importorskip("google.cloud.bigquery")
    field = sdk.SchemaField
    fields = [
        field("id", "INTEGER"),
        field("day", "DATE"),
        field("amt", "NUMERIC"),
        field("wide", "BIGNUMERIC"),
        field("rec", "RECORD", fields=[field("value", "STRING")]),
    ]
    state = SimpleNamespace(
        queries=[],
        reads=[],
        ready=threading.Event(),
        stop=threading.Event(),
        closed=[],
        batches=[],
        destinations=[],
        clients=[],
        transports=[],
    )
    huge = "12345678901234567890123456789.00000000000000000000000000000000000002"
    data = pa.table(
        {
            "id": range(12),
            "day": [dt.date(2026, 1, 1)] * 12,
            "amt": pa.array([Decimal("1.000000001")] * 12, type=pa.decimal128(38, 9)),
            "wide": pa.array([Decimal(huge)] * 12, type=pa.decimal256(76, 38)),
            "rec": [{"value": str(i)} for i in range(12)],
        }
    )

    def destination(name, table):
        dest = SimpleNamespace(
            project="example",
            dataset_id="_temp",
            table_id=name,
            schema=fields,
            num_rows=len(table),
            num_bytes=table.nbytes,
            data=table,
        )
        state.destinations.append(dest)
        return dest

    class Job:
        location = "EU"
        total_bytes_processed = 691
        total_bytes_billed = 1024

        def __init__(self, table):
            self.destination = table
            self.job_id = "offline-" + table.table_id

        def result(self, *, max_results):
            assert max_results == 0

        def to_arrow(self, **kw):
            return pa.table({"_a0": [12]})

        def cancel(self):
            state.stop.set()

    class Client:
        def __init__(self, **kw):
            state.clients.append(self)

        def query(self, text, *, job_config):
            state.queries.append((text, job_config))
            if "_temp" in text:
                return Job(destination("sorted", data.take([11, 1])))
            return Job(destination("anon", data))

        def get_table(self, ref):
            return ref

        def get_job(self, job_id, *, project):
            assert project == "example" and job_id.startswith("offline-")
            table = next(
                t for t in state.destinations if job_id == "offline-" + t.table_id
            )

            def result(*, job_retry, **kw):
                assert job_retry is None
                return self.list_rows(table, **kw)

            return SimpleNamespace(result=result)

        def list_rows(self, ref, **kw):
            if missing:
                from google.api_core.exceptions import NotFound

                raise NotFound("offline expired")
            state.reads.append((ref.table_id, kw))
            if "max_results" in kw:
                offset = kw["start_index"]

                def row(*values):
                    return {"f": [{"v": v} for v in values]}

                # Exercise the actual SDK's REST -> Arrow conversion, not a handcrafted schema.
                rows = [
                    row(str(i), "2026-01-01", "1.000000001", huge, row(str(i)))
                    for i in ref.data["id"].slice(offset, kw["max_results"]).to_pylist()
                ]
                return sdk.table.RowIterator(
                    SimpleNamespace(project="example"),
                    lambda **k: pytest.fail("unexpected REST read"),
                    "/offline",
                    fields,
                    total_rows=len(ref.data),
                    first_page_response={"totalRows": str(len(ref.data)), "rows": rows},
                )

            def batches(**options):
                assert options["max_queue_size"] == options["max_stream_count"] == 1
                assert options["bqstorage_client"] is state.transports[-1]
                for i, batch in enumerate(ref.data.to_batches(max_chunksize=3)):
                    state.batches.append(i)
                    if block:
                        state.ready.set()
                        assert state.stop.wait(4)
                    yield batch

            return SimpleNamespace(to_arrow_iterable=batches)

        def close(self):
            state.closed.append(self)

    def storage():
        client = SimpleNamespace(transport=SimpleNamespace(close=state.stop.set))
        state.transports.append(client)
        return client

    monkeypatch.setattr(sdk, "Client", Client)
    monkeypatch.setitem(
        sys.modules,
        "google.cloud.bigquery_storage",
        SimpleNamespace(BigQueryReadClient=storage),
    )
    return state, data


def _mounted_bigquery(mount):
    app, ops = mount("""
        import palier as p
        d = p.data(p.sql.bigquery("example.fake.input", project="example", maximum_bytes_billed=2000))
        p.metric("n", d.count())
        p.table(d.where(id=p.gte(0)), row_key="id", remote=True, key="t")
    """)
    app.settle()
    assert not [op for op in ops if op.get("kind") == "error"], ops
    return next(iter(app.screen.results.values()))


def test_bigquery_destination_reuse_exact_types_policy_cut_and_credits(
    monkeypatch, mount
):
    state, data = _sdk(monkeypatch)
    result = _mounted_bigquery(mount)
    assert result.backend == "bigquery" and not state.reads
    assert len(state.queries) == 2  # KPI + result, no count or LIMIT probe
    assert all("FOR SYSTEM_TIME AS OF @p1" in query for query, _ in state.queries)
    stamps = [config.query_parameters[0] for _, config in state.queries]
    assert stamps[0].value == stamps[1].value and stamps[0].type_ == "TIMESTAMP"
    assert any("QUALIFY IF" in query for query, _ in state.queries)

    async def exercise():
        replies = []
        reads = RemoteReads(replies.append)
        await reads.serve(_credit(offset=7), result)
        assert _decode(replies[-1]).equals(data.slice(7, 4))
        assert state.reads == [
            ("anon", {"start_index": 7, "max_results": 4, "page_size": 4})
        ]
        await reads.serve(_credit("export_next"), result)
        assert state.batches == [0] and not state.stop.is_set()
        while not replies[-1]["params"]["done"]:
            await reads.serve(_credit("export_next", seq=len(replies) - 1), result)
        assert state.stop.is_set()
        assert pa.concat_tables([_decode(reply) for reply in replies[1:]]).equals(data)
        assert len(state.queries) == 2
        for stream in ("a", "b"):
            await reads.serve(_credit(stream=stream, q="1'", sort=0, desc=True), result)
            assert _decode(replies[-1]).equals(data.take([11, 1]))
        assert len(state.queries) == 3
        text, config = state.queries[-1]
        assert (
            "example._temp.anon" in text
            and "example.fake.input" not in text
            and "1'" not in text
        )
        assert (
            config.query_parameters[0].value == "1'"
            and config.maximum_bytes_billed == 2000
        )
        # Clients are pooled and reused across queries, pages, exports and transforms
        # (2 concurrent mount queries on location=None + 1 reused client on resolved location='EU').
        assert len(state.clients) <= 3
        from palier.dataset.sql import close_bigquery_pools

        close_bigquery_pools()
        assert all(c in state.closed for c in state.clients)
        assert not reads.readers

    _drive(result, exercise)


def test_bigquery_client_pool_reuses_healthy_and_discards_failed():
    from palier.dataset.sql import checkout_bigquery_client, close_bigquery_pools

    created: list[object] = []
    closed: list[object] = []

    class FakeClient:
        def __init__(self, *, project=None, location=None):
            self.project = project
            self.location = location
            created.append(self)

        def close(self):
            closed.append(self)

    fake_bq = SimpleNamespace(Client=FakeClient)
    try:
        # 5 sequential healthy checkouts reuse a single client instance.
        for _ in range(5):
            client, release = checkout_bigquery_client(fake_bq, "proj", "EU")
            release(True)
        assert len(created) == 1 and not closed

        # An unhealthy release closes and discards the client so the next checkout allocates fresh.
        client, release = checkout_bigquery_client(fake_bq, "proj", "EU")
        assert client is created[0]
        release(False)
        assert closed == [created[0]]

        client2, release2 = checkout_bigquery_client(fake_bq, "proj", "EU")
        assert client2 is not created[0] and len(created) == 2
        release2(True)
    finally:
        close_bigquery_pools()
    assert len(closed) == 2


def test_bigquery_disconnect_unblocks_the_transport(monkeypatch, mount):
    state, _ = _sdk(monkeypatch, block=True)
    result = _mounted_bigquery(mount)

    async def exercise():
        replies = []
        reads = RemoteReads(replies.append)
        task = asyncio.create_task(reads.serve(_credit("export_next"), result))
        assert await asyncio.to_thread(state.ready.wait, 3)
        await reads.serve(_credit("export_cancel"), None)
        await asyncio.wait_for(task, 2)
        assert (
            state.stop.is_set()
            and not replies
            and not result._leases
            and not reads.readers
        )

    _drive(result, exercise)


def test_bigquery_missing_destination_is_not_replayed(monkeypatch, mount):
    state, _ = _sdk(monkeypatch, missing=True)
    result = _mounted_bigquery(mount)
    replies = []
    _drive(result, lambda: RemoteReads(replies.append).serve(_credit(), result))
    assert replies[0]["params"]["error"] == "expired" and len(state.queries) == 2


def test_real_bigquery_sdk_queries_by_job_id_and_rest_export_no_http(
    monkeypatch, mount
):
    """Run the actual QueryJob, getQueryResults, Table and RowIterator paths."""
    sdk = pytest.importorskip("google.cloud.bigquery")
    from google.auth.credentials import AnonymousCredentials

    schema = {"fields": [{"name": "id", "type": "INTEGER", "mode": "NULLABLE"}]}
    dest = {"projectId": "example", "datasetId": "_temp", "tableId": "anon"}
    calls = []

    def api(*args, **kw):
        path = kw["path"]
        params = kw.get("query_params") or {}
        calls.append((path, params))
        if path.endswith("/jobs/q123"):
            return {
                "kind": "bigquery#job",
                "jobReference": {
                    "jobId": "q123",
                    "projectId": "example",
                    "location": "EU",
                },
                "status": {"state": "DONE"},
                "configuration": {
                    "query": {
                        "query": "SELECT ... ORDER BY id",
                        "destinationTable": dest,
                    }
                },
                "statistics": {"query": {"schema": schema, "totalBytesBilled": "42"}},
            }
        if path.endswith("/tables/anon"):
            return {
                "tableReference": dest,
                "numRows": "16",
                "numBytes": "128",
                "schema": schema,
            }
        if path.endswith(("/queries/q123", "/tables/anon/data")):
            start = int(params.get("startIndex", 0))
            size = int(params.get("maxResults", 16))
            return {
                "jobComplete": True,
                "schema": schema,
                "totalRows": "16",
                "rows": [
                    {"f": [{"v": str(i)}]} for i in range(start, min(16, start + size))
                ],
            }
        raise AssertionError(path)

    def deny(*args, **kwargs):
        pytest.fail("No network allowed")

    real_client = sdk.Client
    submissions = []

    def client(**kw):
        stub = real_client(
            **kw,
            credentials=AnonymousCredentials(),
            _http=SimpleNamespace(
                request=deny,
                close=lambda: None,
                _auth_request=SimpleNamespace(
                    session=SimpleNamespace(close=lambda: None)
                ),
            ),
        )
        stub._call_api = api

        def submit(statement, **options):
            submissions.append(statement)
            return stub.get_job("q123", project="example")

        stub.query = submit
        return stub

    monkeypatch.setattr(sdk, "Client", client)
    app, ops = mount("""
        import palier as p
        d = p.data(p.sql.bigquery("example.fake.input", project="example", location="EU", read_api="rest"))
        p.table(d,remote=True)
    """)
    app.settle()
    assert not [o for o in ops if o.get("kind") == "error"], ops
    (result,) = app.screen.results.values()

    async def exercise():
        replies = []
        service = RemoteReads(replies.append)
        for offset in (11, 5, 0):
            await service.serve(_credit(offset=offset), result)
            assert _decode(replies[-1])["id"].to_pylist() == list(
                range(offset, offset + 4)
            )
        await service.serve(_credit("export_next"), result)
        assert _decode(replies[-1])["id"].to_pylist() == list(range(16))
        assert len(submissions) == 1
        assert [
            int(params.get("startIndex", 0))
            for path, params in calls
            if "/queries/" in path
        ] == [0, 11, 5, 0]
        assert calls[-1][0].endswith("/tables/anon/data")

    _drive(result, exercise)


@pytest.mark.parametrize("key,local", [("id", False), (None, False), ("id", True)])
def test_bigquery_private_order_column_stays_in_destination_only(monkeypatch, mount, key, local):
    import re
    sdk = pytest.importorskip("google.cloud.bigquery")
    private = "__palier_order_0"
    base = pa.table({"id": [100, 300, 200, 400], "libelle": ["00123", "123", "00123", "00123"],
                     private: [1, 1, 2, None]})
    tables = {}
    queries = []
    fields = [sdk.SchemaField(n, "STRING" if n == "libelle" else "INTEGER") for n in base.column_names]

    class Client:
        def __init__(self, **kw):
            pass

        def query(self, text, *, job_config):
            queries.append(text)
            data = base
            if "_temp" in text:
                where, order = text.split(" ORDER BY ")
                # Reject *any* identifier missing from the materialized destination.
                assert set(re.findall(r"_r\.`([^`]+)`", text)) <= set(tables["t0"].column_names)
                assert private not in where and private not in str(job_config.query_parameters)
                if "strpos(" in where:
                    assert private in order and len(job_config.query_parameters) >= 1
                    data = base.take([0, 2, 3])
                else:
                    assert ">= @s0" in where and "= lower(@s1)" in where
                    assert [p.value for p in job_config.query_parameters] == [200, "00123"]
                    assert private not in order and "id` DESC" in order
                    data = base.take([3, 2])
            else:
                assert "`rang` AS `__palier_order_0`" in text
                if key:
                    assert text.startswith("SELECT * FROM (")
                assert not text.startswith("SELECT `id`, `libelle` FROM")
            name = "t" + str(len(tables))
            tables[name] = data
            dest = SimpleNamespace(table_id=name, project="demo", dataset_id="_temp", schema=fields,
                                   num_rows=len(data), num_bytes=data.nbytes)
            return SimpleNamespace(destination=dest, job_id=name, result=lambda **kw: None, cancel=lambda: None,
                                   total_bytes_processed=120, total_bytes_billed=200, slot_millis=1800000)

        def get_table(self, ref):
            return ref

        def get_job(self, name, **kw):
            return SimpleNamespace(result=lambda **opts: SimpleNamespace(
                to_arrow=lambda **unused: tables[name].slice(opts["start_index"], opts["max_results"])))

        def list_rows(self, ref, **kw):
            return SimpleNamespace(to_arrow_iterable=lambda **opts: tables[ref.table_id].to_batches())

        def close(self):
            pass

    monkeypatch.setattr(sdk, "Client", Client)
    app, ops = mount(f"""
        import palier as p
        d = p.data(p.sql.bigquery("demo.dataset.sales", project="demo", read_api="rest"))
        p.table(d.sort("rang").select("id","libelle"), remote={"'auto'" if local else "True"}, row_key={key!r})
    """, inspect=True)
    app.settle()
    assert not [op for op in ops if op.get("kind") == "error"], ops
    if local:
        blob = next(op["blob"] for op in ops if op["op"] == "table")
        assert pa.ipc.open_stream(blob).read_all().equals(base.select(["id", "libelle"]))
        return
    result, = app.screen.results.values()
    assert result.names == ["id", "libelle"]

    async def verify():
        async def read(stream, op="page", **params):
            replies = []
            await RemoteReads(replies.append).serve(_credit(op, stream=stream, **params), result)
            table = _decode(replies[-1])
            assert table.column_names == ["id", "libelle"]
            return table["id"].to_pylist()

        assert await read("initial") == [100, 300, 200, 400]
        pages = await asyncio.gather(read("one", q="00123"), read("two", q="00123"))
        assert pages == [[100, 200, 400]] * 2
        assert await read("export", "export_next", q="00123") == pages[0]
        opts = {"sort": 0, "desc": True, "filters": [[0, ">=", "200"], [1, "=", "00123"]]}
        assert await read("sorted", **opts) == [400, 200]
        assert await read("filtered", "export_next", **opts) == [400, 200]
        assert len(queries) == 3

    _drive(result, verify)
    stats = app.stats()["execution"]["bigquery"]
    assert (stats["jobs"], stats["load"], stats["search"], stats["search_sort"]) == (3, 1, 1, 1)
    assert stats["reuse"] == 4
    assert (stats["slot_hours"], stats["bytes_processed"], stats["bytes_billed"]) == (1.5, 360, 600)


def test_bigquery_usage_deduplicates_jobs_and_distinguishes_unknown_measurements():
    from palier.reactive.trace import Work
    from palier.ui._bigquery_usage import BigQueryUsage, JobStats

    usage = BigQueryUsage(Work())
    job = JobStats(("example", "EU", "id1"), 0, None, None)
    usage.add(job, "load")
    usage.add(job, "load")
    assert usage.snapshot()["slot_hours"] is None
    usage.add(JobStats(("example", "EU", "id2"), 100, None, 900000), "sort")
    totals = usage.snapshot()
    assert totals["jobs"] == 2 and totals["sort"] == 1
    assert totals["slot_hours"] == 0.25 and totals["bytes_billed"] is None
    assert totals["missing"] == {"bytes_processed": 0, "bytes_billed": 2, "slot_millis": 1}
    assert "id1" not in repr(totals)


def test_remote_transport_skips_hashing_while_preserving_bytes_limits_and_local_cas(monkeypatch):
    import palier.tables as tables_mod
    from palier.ui.results import Reader, _encode

    sample = pa.table({"id": range(40), "s": ["é" * 160] * 40})
    ref_a, buf_a = tables_mod.ipc_buffer(sample)
    raw = tables_mod.ipc_bytes(sample)
    assert raw.to_pybytes() == buf_a.to_pybytes()

    # Local path still uses content-addressed hashing and preserves deduplication.
    builder = ResultBuilder(Context(UserContext(), CancelToken()), "id", MAX_BYTES, MAX_BYTES, ())
    builder.estimate(sample.nbytes)
    local_a = builder.local(sample)
    local_b = builder.local(sample)
    assert local_a is not None and local_b is not None
    assert local_a.table_ref == local_b.table_ref == ref_a
    assert local_a.ref != local_b.ref
    assert local_a.blob.to_pybytes() == buf_a.to_pybytes()

    # Remote _encode and split Reader.chunk must never hash while keeping identical bytes & limits.
    def fail_hasher(*args, **kwargs):
        raise AssertionError("remote transport must not compute a CAS hash")

    monkeypatch.setattr(tables_mod, "Hasher", fail_hasher)
    assert _encode(sample).to_pybytes() == buf_a.to_pybytes()

    oversized = pa.table({"s": ["x" * (MAX_BYTES + 1)]})
    with pytest.raises(ValueError, match="2 MiB frame limit"):
        _encode(oversized)

    handle = SimpleNamespace(target_batch_bytes=4096)
    reader = Reader(handle, {"op": "export_next", "max_bytes": 4096})
    reader.pending = sample
    chunks = []
    while reader.pending is not None:
        meta, blob = reader.chunk(len(sample))
        assert len(blob) <= 4096
        chunks.append(pa.ipc.open_stream(blob).read_all())
    assert len(chunks) > 1 and meta["done"]
    assert pa.concat_tables(chunks).equals(sample)

    # Exact frame_limit enforcement on an unsplittable single row.
    single = pa.table({"s": ["x" * 200]})
    exact_size = len(tables_mod.ipc_bytes(single))
    ok_reader = Reader(SimpleNamespace(target_batch_bytes=exact_size), {"op": "export_next", "max_bytes": exact_size})
    ok_reader.pending = single
    _, exact_blob = ok_reader.chunk(1)
    assert len(exact_blob) == exact_size

    tight_reader = Reader(SimpleNamespace(target_batch_bytes=exact_size - 1), {"op": "export_next", "max_bytes": exact_size - 1})
    tight_reader.pending = single
    with pytest.raises(ValueError, match="exceeds the frame limit"):
        tight_reader.chunk(1)
