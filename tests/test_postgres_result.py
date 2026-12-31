"""Run against an ephemeral local PostgreSQL only. No configured DSN is ever used."""

import asyncio
import os
import subprocess
import tempfile
from pathlib import Path

import pyarrow as pa
import pytest
from palier.ui.remote import RemoteReads
from test_warehouse_results import _credit, _decode, _drive


@pytest.fixture(scope="module")
def dsn():
    pytest.importorskip("asyncpg")
    if os.name == "nt" or os.getuid() == 0:
        pytest.skip("This ephemeral cluster requires an unprivileged Unix user.")
    bins = os.environ.get("PALIER_TEST_PG_BIN")
    if not bins:
        pgserver = pytest.importorskip("pgserver")
        bins = str(Path(pgserver.__file__).parent / "pginstall" / "bin")
    with tempfile.TemporaryDirectory(prefix="pg-", dir="/tmp") as work:

        def run(binary, *args):
            subprocess.run(
                [str(Path(bins) / binary), *args],
                check=True,
                capture_output=True,
                timeout=30,
            )

        pgdata = str(Path(work) / "db")
        run(
            "initdb",
            "-D",
            pgdata,
            "-U",
            "palier",
            "-A",
            "trust",
            "--no-locale",
            "-E",
            "UTF8",
        )
        run(
            "pg_ctl",
            "-D",
            pgdata,
            "-l",
            str(Path(work) / "pg.log"),
            "-o",
            f"-h '' -k {work}",
            "start",
        )
        try:
            yield f"postgresql://palier@/postgres?host={work}"
        finally:
            run("pg_ctl", "-D", pgdata, "-m", "fast", "stop")


def test_postgres_repeatable_read_seek_null_ties_and_disposal(mount, dsn):
    import asyncpg

    async def execute(query):
        con = await asyncpg.connect(dsn)
        try:
            await con.execute(query)
        finally:
            await con.close()

    asyncio.run(
        execute("""
        CREATE TABLE samples AS
        SELECT i AS id, CASE WHEN i % 4 = 0 THEN NULL ELSE i % 3 END AS score,
               'record-' || i AS label FROM generate_series(0, 10020) AS t(i);
        CREATE UNIQUE INDEX samples_id ON samples(id);
        CREATE INDEX samples_score ON samples(score, id);
    """)
    )
    app, ops = mount(f"""
        import palier as p
        s = p.sql.postgres(dsn={dsn!r}, target_batch_bytes=8192)
        d = p.sql.query(s,"select * from samples where id >= $1::integer",params=[1])
        p.table(d.sort("score").where(id=p.gt(0)), remote=True, row_key="id",key="result")
    """)
    app.settle()
    assert not [el for el in ops if el.get("kind") == "error"], ops
    (result,) = app.screen.results.values()
    assert result.backend == "postgres" and result.base.rows == 10020
    # Change values and membership after the result is opened but before any page.
    asyncio.run(
        execute(
            "UPDATE samples SET score=8 WHERE id=2; DELETE FROM samples WHERE id=12; INSERT INTO samples VALUES(10021,0,'new')"
        )
    )
    expected = sorted(
        range(1, 10021), key=lambda i: (i % 4 == 0, i % 3 if i % 4 else 0, i)
    )

    async def exercise():
        replies = []
        service = RemoteReads(replies.append)

        async def page(offset, **opts):
            await service.serve(_credit(offset=offset, limit=20, **opts), result)
            return _decode(replies[-1])["id"].to_pylist()

        assert await page(0) == expected[:20]
        view = next(iter(result.cache.values()))
        assert 20 in view.anchors
        assert await page(20) == expected[20:40]
        assert await page(7500) == expected[7500:7520]
        assert await page(7520) == expected[7520:7540]
        assert await page(7540) == expected[7540:7560]
        assert await page(1, q="record-9", sort=0, desc=True) == list(
            range(9998, 9978, -1)
        )
        assert await page(10019, sort=0, desc=True) == [1]
        await service.serve(_credit("export_next", stream="cancelled"), result)
        assert not replies[-1]["params"]["done"]
        assert result.pool.get_idle_size() < result.pool.get_size()
        await service.serve(_credit("export_cancel", stream="cancelled"), None)
        assert result.pool.get_idle_size() == result.pool.get_size()
        replies.clear()
        await service.serve(_credit("export_next"), result)
        result.retire()
        assert result._leases == 1
        while not replies[-1]["params"]["done"]:
            await service.serve(_credit("export_next", seq=len(replies)), None)
        assert all(len(r["blob"]) <= 8192 for r in replies)
        table = pa.concat_tables([_decode(r) for r in replies])
        assert table["id"].to_pylist() == expected
        assert table["score"][expected.index(2)].as_py() == 2
        assert result.root is None and not result._leases

    _drive(result, exercise)


@pytest.mark.parametrize("end", ["expire_and_cancel", "close_tab"])
def test_snapshot_pool_and_parquet_released_after_interrupted_exports(mount, dsn, end):
    app, ops = mount(f"""
        import palier as p
        s = p.sql.postgres(dsn={dsn!r}, target_batch_bytes=8192)
        d = p.sql.query(s, "select i as id from generate_series(1,10020) t(i)")
        p.table(d, remote=True, row_key="id", key="live")
        p.table(d, remote=True, key="disk")
    """)
    app.settle()
    assert not [op for op in ops if op.get("kind") == "error"], ops
    results = {r.backend: r for r in app.screen.results.values()}
    pg, disk = results["postgres"], results["duckdb"]
    worker = app.program.broker.worker
    root = pg.root
    service = RemoteReads(lambda reply: None)

    async def open_exports():
        for name, result in results.items():
            await service.serve(_credit("export_next", stream=name, sort=0, desc=True), result)
            assert result._leases == 1
        assert pg.pool.get_idle_size() < pg.pool.get_size()
        assert not root.is_closed() and worker.spool.used > 0
        return disk.base.path, service.readers["duckdb"].file.path

    async def disconnect():
        if end == "expire_and_cancel":
            for result in results.values():
                result.retire()  # The TTL callback, with an export still holding a lease.
            await asyncio.sleep(0)
            assert all(path.exists() for path in paths) and not root.is_closed()
            for name in results:
                await service.serve(_credit("export_cancel", stream=name), None)
        else:
            await service.close()
        assert not service.readers and all(not r._leases for r in results.values())
        assert pg.root is None and root.is_closed()
        assert not vars(asyncio.get_running_loop())["_palier_snapshots"]
        assert pg.pool.get_idle_size() == pg.pool.get_size()
        assert worker.spool.used == 0 and not any(path.exists() for path in paths)

    # Keep the worker alive like a second tab: process shutdown must not mask leaks.
    worker.attach()
    try:
        paths = _drive(pg, open_exports)
        if end == "close_tab":
            app.close()
        _drive(pg, disconnect)
    finally:
        worker.release()


def test_postgres_auto_small_and_duplicate_key_fail_closed(mount, error_detail, dsn):
    app, ops = mount(f"""
        import palier as p
        s = p.sql.postgres(dsn={dsn!r})
        d = p.sql.query(s,"select i as id from generate_series(1,30) t(i)")
        p.table(d.sort("id", descending=True), max_local_bytes=65536, row_key="id",key="tiny")
        p.table(p.sql.query(s, "select 1 as id union all select 1 as id"),remote=True, row_key="id")
    """)
    app.settle()
    assert any(
        o.get("kind") == "dataframe" and o["props"]["result_backend"] == "arrow"
        for o in ops
    ), ops
    assert any(o.get("kind") == "error" and "unique" in error_detail(o) for o in ops)
    blob = next(o["blob"] for o in ops if o["op"] == "table")
    assert pa.ipc.open_stream(blob).read_all()["id"].to_pylist() == list(
        range(30, 0, -1)
    )
    assert not app.screen.results


def test_hidden_sort_key_supports_seek_and_never_appears_in_a_page(mount, dsn):
    app, ops = mount(f"""
        import palier as p
        d = p.sql.query(p.sql.postgres(dsn={dsn!r}), "SELECT i AS id, i*2 AS amount FROM generate_series(1,8) AS t(i)")
        rows = d.sort("amount", descending=True).with_columns(amount=p.col("amount")*-1).limit(5)
        p.metric("top", rows.select("id").limit(2).sum("id"))
        p.table(rows, remote=True, row_key="id", key="t")
    """)
    app.settle()
    assert not [o for o in ops if o.get("kind") == "error"]
    assert [o["props"]["value"] for o in ops if o.get("kind") == "metric"] == ["15"]
    (result,) = app.screen.results.values()

    async def verify():
        replies = []
        service = RemoteReads(replies.append)
        for offset in (0, 2):
            await service.serve(_credit(offset=offset, limit=2), result)
            page = _decode(replies[-1])
            assert page.column_names == ["id", "amount"]
            assert page["id"].to_pylist() == [8-offset, 7-offset]
            assert page["amount"].to_pylist() == [-2*(8-offset), -2*(7-offset)]

    _drive(result, verify)


def test_superseded_postgres_results_release_transactions_before_delivery(mount, dsn):
    app, ops = mount(f"""
        import palier as p
        n = p.number("First", 0, key="n")
        d = p.sql.query(p.sql.postgres(dsn={dsn!r}), "SELECT i AS id FROM generate_series(1,1000) AS t(i)")
        p.table(d.where(id=p.gte(n)), row_key="id", remote=True, key="t")
    """)
    jobs = app.screen.jobs
    discarded = []
    for value in range(1, 7):
        assert jobs.wait(5)
        (outcome,) = jobs.ready.values()
        assert not outcome.error and not outcome.value.root.is_closed()
        discarded.append(outcome.value)
        app.update(app.prepare({"k:n": value}))
    app.settle()
    assert not [o for o in ops if o.get("kind") == "error"]
    (result,) = app.screen.results.values()

    async def verify():
        assert all(h.expired and h.root is None for h in discarded)
        assert not result.expired and not result.root.is_closed()
        assert len(vars(asyncio.get_running_loop())["_palier_snapshots"]) == 1

    _drive(result, verify)


def test_postgres_narrow_multiplication_uses_existing_projection_metadata(mount, dsn):
    app, ops = mount(f"""
        import palier as p
        d = p.sql.query(p.sql.postgres(dsn={dsn!r}), "SELECT 50000 AS n, 60000 AS price")
        p.metric("amount", d.with_columns(total=p.col("n") * p.col("price")).sum("total"))
    """)
    app.settle()
    assert not [o for o in ops if o.get("kind") == "error"]
    assert [o["props"]["value"] for o in ops if o.get("kind") == "metric"] == ["3000000000"]


def test_http_numeric_and_filter_parity_across_budgets(dsn, tmp_path):
    """Same PostgreSQL projection through Arrow, a live snapshot and the Parquet fallback."""
    import csv
    import io
    import json
    from urllib.error import HTTPError
    from urllib.parse import urlencode

    from test_server_boundaries import SERVER, _app, _get
    from test_server_protocol import _settled
    from websockets.sync.client import connect

    if not SERVER.is_file():
        pytest.skip("Build the release server first.")
    script = f"""
        import palier as p
        d = p.sql.query(p.sql.postgres(dsn={dsn!r}), '''SELECT * FROM (VALUES
            (100, 2.00, '00123'), (200, 10.00, '123'), (300, 30.00, '00123.0'),
            (400, -1.0001, 'A'), (500, -1.1, 'a'), (600, NULL, 'B'),
            (700, 2.0, 'C'), (800, 900719925474099300001.001, 'D'),
            (900, 900719925474099300001.0009, 'E')
        ) AS s(id, amount, code)''')
        p.table(d, row_key="id", remote="auto", max_local_bytes=65536, key="arrow")
        p.table(d, row_key="id", remote="auto", max_local_bytes=1, key="postgres")
        p.table(d, remote=True, key="duckdb")
    """
    with _app(tmp_path, script) as url, connect(url.replace("http:", "ws:") + "/ws") as ws:
        sid = json.loads(ws.recv(timeout=5))["sid"]
        elems = _settled(ws)
        for key in ("arrow", "postgres", "duckdb"):
            props = elems["k:" + key]["props"]
            assert props["result_backend"] == key
            base = f"{url}/table/{sid}/{props['ref']}"
            for params, expected in [
                ({"sort": 1}, [500, 400, 100, 700, 200, 300, 900, 800, 600]),
                ({"sort": 1, "filter": "0:>=200"}, [500, 400, 700, 200, 300, 900, 800, 600]),
                ({"sort": 1, "filter": "1:>900719925474099300001.0009"}, [800]),
                ({"sort": 1, "filter": "1:=2.000"}, [100, 700]),
                ({"sort": 0, "filter": "2:=00123"}, [100]),
                ({"sort": 0, "filter": "2:=a"}, [400, 500]),
                ({"sort": 0, "filter": "0:<=299.99;;2:123"}, [100, 200]),
                ({"sort": 0, "filter": "0:<1e2"}, []),
                ({"sort": 0, "q": ">=200"}, []),
            ]:
                query = "?" + urlencode({**params, "limit": 20})
                page = json.loads(_get(base + query))
                assert page["total"] == len(expected), (key, params, page)
                assert [r[0] for r in page["rows"]] == expected, (key, params)
                rows = list(csv.reader(io.StringIO(_get(base + "/export" + query).decode())))
                assert rows[0] == ["id", "amount", "code"]
                assert [int(r[0]) for r in rows[1:]] == expected
            for suffix in ("", "/export"):
                with pytest.raises(HTTPError) as error:
                    _get(base + suffix + "?" + urlencode({"filter": "2:>123"}))
                assert error.value.code == 400


def test_postgres_snapshot_bounds_expiration_server_termination_and_idle_pool(mount, dsn):
    """Direct PostgreSQL snapshot bounds idle tx duration, stays consistent across writes, and releases cleanly."""
    import asyncpg
    from palier.dataset.sql import Statement
    from palier.ui.jobs import CancelToken, Context
    from palier.ui.remote_postgres import PostgresResult
    from palier.ui.results import Expired, ResultBuilder
    from palier.user import UserContext

    async def execute(sql):
        con = await asyncpg.connect(dsn)
        try:
            await con.execute(sql)
        finally:
            await con.close()

    async def query(sql, *args):
        con = await asyncpg.connect(dsn)
        try:
            return await con.fetch(sql, *args)
        finally:
            await con.close()

    async def wait_idle_tx(expected: int, timeout: float = 2.0):
        deadline = asyncio.get_running_loop().time() + timeout
        rows = []
        while True:
            rows = await query(
                "SELECT pid, state, backend_xmin::text FROM pg_stat_activity "
                "WHERE datname = current_database() AND pid <> pg_backend_pid() AND state LIKE $1",
                "%in transaction%",
            )
            if len(rows) == expected or asyncio.get_running_loop().time() >= deadline:
                return rows
            await asyncio.sleep(0.02)

    asyncio.run(
        execute(
            "DROP TABLE IF EXISTS l4_items; "
            "CREATE TABLE l4_items AS SELECT i AS id, i * 10 AS amount FROM generate_series(1, 60) AS t(i);"
        )
    )

    # 1. Open keyed direct result with short result_ttl: verify bounded server-side timeout,
    #    multi-page read consistency under concurrent writes, and full cleanup on TTL expiration.
    app, ops = mount(f"""
        import palier as p
        s = p.sql.postgres(dsn={dsn!r}, result_ttl=0.25)
        d = p.sql.query(s, "SELECT id, amount FROM l4_items")
        p.table(d.sort("id"), remote=True, row_key="id", key="t")
    """)
    app.settle()
    assert not [op for op in ops if op.get("kind") == "error"], ops
    (res,) = app.screen.results.values()
    root = res.root

    async def check_active_and_expire():
        timeout_ms = int(
            await root.fetchval(
                "SELECT setting::bigint FROM pg_settings WHERE name = $1",
                "idle_in_transaction_session_timeout",
            )
        )
        assert 1_000 <= timeout_ms <= 6_000

        active = await wait_idle_tx(1)
        assert len(active) == 1 and active[0]["backend_xmin"] is not None

        # Read page 0, mutate table concurrently, then read page 1 from the same snapshot.
        replies = []
        service = RemoteReads(replies.append)
        await service.serve(_credit(offset=0, limit=10), res)
        p0 = _decode(replies[-1])
        assert p0["id"].to_pylist() == list(range(1, 11))

        await execute("UPDATE l4_items SET amount = -1 WHERE id = 15; DELETE FROM l4_items WHERE id = 12; INSERT INTO l4_items VALUES (999, 9990)")
        await service.serve(_credit(offset=10, limit=10), res)
        p1 = _decode(replies[-1])
        assert p1["id"].to_pylist() == list(range(11, 21))
        assert p1["amount"][4].as_py() == 150  # id=15 still reflects snapshot before UPDATE

        # Wait past result_ttl for natural expiration and verify server/pool return to idle.
        await asyncio.sleep(0.35)
        assert res.expired and res.root is None and root.is_closed()
        assert res.pool.get_idle_size() == res.pool.get_size()
        assert await wait_idle_tx(0) == []

        # Calling transaction() after disposal fails closed as Expired (never AttributeError).
        with pytest.raises(Expired):
            async with res.transaction():
                pass
        await service.serve(_credit(offset=0, limit=10), res)
        assert replies[-1]["params"] == {"error": "expired", "done": True}

    _drive(res, check_active_and_expire)
    app.close()

    # 2. Server-terminated snapshot (pg_terminate_backend) fails closed as expired and leaves pool idle.
    app2, ops2 = mount(f"""
        import palier as p
        s = p.sql.postgres(dsn={dsn!r}, result_ttl=30)
        d = p.sql.query(s, "SELECT id, amount FROM l4_items")
        p.table(d.sort("id"), remote=True, row_key="id", key="t")
    """)
    app2.settle()
    assert not [op for op in ops2 if op.get("kind") == "error"], ops2
    (res2,) = app2.screen.results.values()

    async def check_server_termination_and_cancel():
        active = await wait_idle_tx(1)
        assert len(active) == 1
        await query("SELECT pg_terminate_backend($1)", active[0]["pid"])
        assert await wait_idle_tx(0) == []
        replies = []
        service = RemoteReads(replies.append)
        await service.serve(_credit(offset=0, limit=10), res2)
        assert replies[-1]["params"] == {"error": "expired", "done": True}
        assert res2.expired and res2.root is None
        assert res2.pool.get_idle_size() == res2.pool.get_size()
        assert await wait_idle_tx(0) == []

        # 3. Cancelled open never leaks a snapshot transaction.
        token = CancelToken()
        token._event.set()
        ctx = Context(UserContext(), token)
        builder = ResultBuilder(ctx, "id", 0, 8192, (("id", False, True),))
        with pytest.raises(asyncio.CancelledError):
            await PostgresResult.open(
                dsn, res2.pool, Statement("SELECT id FROM l4_items", ()), ctx, builder, lambda *a: None
            )
        assert await wait_idle_tx(0) == []
        assert res2.pool.get_idle_size() == res2.pool.get_size()

    _drive(res2, check_server_termination_and_cancel)
    app2.close()


def test_postgres_empty_reads_expire_after_root_loss_while_admitted_reader_finishes(
    mount, dsn, tmp_path
):
    """Empty reads fail closed once the root snapshot closes, without interrupting admitted readers."""
    import json
    from urllib.error import HTTPError

    import asyncpg
    from test_server_boundaries import SERVER, _app, _get
    from test_server_protocol import _settled
    from websockets.sync.client import connect

    async def execute(sql):
        con = await asyncpg.connect(dsn)
        try:
            await con.execute(sql)
        finally:
            await con.close()

    async def wait_idle_tx(expected: int, timeout: float = 4.0):
        con = await asyncpg.connect(dsn)
        try:
            deadline = asyncio.get_running_loop().time() + timeout
            while True:
                rows = await con.fetch(
                    "SELECT pid FROM pg_stat_activity "
                    "WHERE datname = current_database() AND pid <> pg_backend_pid() AND state LIKE $1",
                    "%in transaction%",
                )
                if len(rows) == expected or asyncio.get_running_loop().time() >= deadline:
                    return rows
                await asyncio.sleep(0.02)
        finally:
            await con.close()

    asyncio.run(
        execute(
            "DROP TABLE IF EXISTS l4_empty_guard; "
            "CREATE TABLE l4_empty_guard AS SELECT i AS id, i * 10 AS amount FROM generate_series(1, 60) AS t(i);"
        )
    )
    short_dsn = dsn + "&idle_in_transaction_session_timeout=800"
    app, ops = mount(f"""
        import palier as p
        s = p.sql.postgres(dsn={dsn!r}, result_ttl=30, target_batch_bytes=512)
        p.table(p.sql.query(s, "SELECT id, amount FROM l4_empty_guard WHERE id < 0"), remote=True, row_key="id", key="empty")
        p.table(p.sql.query(s, "SELECT id, amount FROM l4_empty_guard").sort("id"), remote=True, row_key="id", key="live")
    """)
    app.settle()
    assert not [op for op in ops if op.get("kind") == "error"], ops
    by_rows = {r.base.rows: r for r in app.screen.results.values()}
    empty_res, live_res = by_rows[0], by_rows[60]

    async def check_in_process():
        replies = []
        service = RemoteReads(replies.append)
        export_replies = []
        export_service = RemoteReads(export_replies.append)
        empty_filter = {"filters": [[0, ">", "999"]]}
        try:
            # Warm the cached empty filtered view and verify a live cache hit runs zero extra SQL.
            await service.serve(_credit(**empty_filter), live_res)
            assert replies[-1]["params"]["total"] == 0 and len(live_res.cache) == 1
            orig_tx = live_res.transaction
            tx_calls = 0

            def counted_tx():
                nonlocal tx_calls
                tx_calls += 1
                return orig_tx()

            live_res.transaction = counted_tx
            await service.serve(_credit(**empty_filter), live_res)
            await service.serve(_credit(offset=60, limit=10), live_res)
            assert tx_calls == 0
            live_res.transaction = orig_tx

            # Admit a multi-batch export reader before root loss, then mutate the table concurrently.
            await export_service.serve(_credit("export_next", stream="inflight"), live_res)
            assert not export_replies[-1]["params"]["done"] and live_res._leases == 1
            await execute(
                "UPDATE l4_empty_guard SET amount = -1 WHERE id = 50; "
                "DELETE FROM l4_empty_guard WHERE id = 45; "
                "INSERT INTO l4_empty_guard VALUES (999, 9990)"
            )

            # Close just the roots. A connection-wide idle timeout here would
            # also kill the admitted reader while it waits for its next credit.
            await empty_res.root.close()
            await live_res.root.close()
            assert not empty_res.expired and not live_res.expired

            # Empty table: page, CSV export and XLSX export all fail closed as expired.
            for req in (
                _credit(offset=0, limit=10),
                _credit("export_next", stream="e_csv"),
                _credit("export_next", stream="e_xlsx", xlsx=True),
            ):
                await service.serve(req, empty_res)
                assert replies[-1]["params"] == {"error": "expired", "done": True}
            assert empty_res.expired and empty_res.root is None and empty_res._leases == 0

            # Non-empty table with cached empty filter, past-end page and limit=0: all fail closed
            # while keeping the already-admitted export reader alive until it completes.
            for req in (
                _credit(**empty_filter),
                _credit("export_next", stream="f_csv", **empty_filter),
                _credit("export_next", stream="f_xlsx", xlsx=True, **empty_filter),
                _credit(offset=60, limit=10),
                _credit(offset=0, limit=0),
            ):
                await service.serve(req, live_res)
                assert replies[-1]["params"] == {"error": "expired", "done": True}
            assert live_res.expired and live_res._leases == 1

            while not export_replies[-1]["params"]["done"]:
                await export_service.serve(
                    _credit("export_next", stream="inflight", seq=len(export_replies)), None
                )
            exported = pa.concat_tables([_decode(r) for r in export_replies])
            assert exported["id"].to_pylist() == list(range(1, 61))
            assert exported["amount"][49].as_py() == 500
            assert live_res.root is None and live_res._leases == 0
            assert live_res.pool.get_idle_size() == live_res.pool.get_size()
            assert await wait_idle_tx(0) == []
        finally:
            await export_service.close()
            await service.close()

    _drive(live_res, check_in_process)
    app.close()

    if not SERVER.is_file():
        return

    http_script = f"""
        import palier as p
        s = p.sql.postgres(dsn={short_dsn!r}, result_ttl=30)
        p.table(p.sql.query(s, "SELECT i AS id FROM generate_series(1, 0) AS t(i)"), remote=True, row_key="id", key="g0")
        p.table(p.sql.query(s, "SELECT i AS id FROM generate_series(1, 2) AS t(i)"), remote=True, row_key="id", key="g2")
    """
    with _app(tmp_path, http_script, PALIER_WATCH="0") as url, connect(url.replace("http:", "ws:") + "/ws") as ws:
        sid = json.loads(ws.recv(timeout=5))["sid"]
        elems = _settled(ws)
        base0 = f"{url}/table/{sid}/{elems['k:g0']['props']['ref']}"
        base2 = f"{url}/table/{sid}/{elems['k:g2']['props']['ref']}"
        assert json.loads(_get(base0 + "?limit=1"))["rows"] == []
        assert json.loads(_get(base2 + "?limit=1"))["rows"] == [[1]]
        assert asyncio.run(wait_idle_tx(0)) == []
        for endpoint in (
            base0 + "?limit=1",
            base0 + "/export?format=csv",
            base0 + "/export?format=xlsx",
            base2 + "?offset=2&limit=1",
            base2 + "?offset=0&limit=1",
        ):
            with pytest.raises(HTTPError) as err:
                _get(endpoint)
            assert err.value.code == 410, endpoint


@pytest.mark.parametrize("sqlstate", ["22023", "42704", "55000"])
def test_postgres_snapshot_sqlstates_retire_as_expired(sqlstate):
    """PG <= 17 (22023), PG 18+ (42704) and mid-exit races (55000) all retire as Expired."""
    from contextlib import asynccontextmanager

    from palier.dataset.sql import Statement
    from palier.ui.jobs import CancelToken, Context
    from palier.ui.remote_postgres import PostgresResult
    from palier.ui.results import Expired, ResultBuilder
    from palier.user import UserContext

    class FakePgError(Exception):
        def __init__(self, code: str) -> None:
            super().__init__(code)
            self.sqlstate = code

    class FakeCon:
        @asynccontextmanager
        async def transaction(self, **_kwargs):
            yield

        async def execute(self, sql: str):
            assert sql.startswith("SET TRANSACTION SNAPSHOT ")
            raise FakePgError(sqlstate)

    class FakePool:
        @asynccontextmanager
        async def acquire(self):
            yield FakeCon()

    root_closed = False

    class FakeRoot:
        def is_closed(self) -> bool:
            return root_closed

        def terminate(self) -> None:
            nonlocal root_closed
            root_closed = True

    schema = pa.schema([("id", pa.int64())])
    builder = ResultBuilder(Context(UserContext(), CancelToken()), "id", 0, 8192, (("id", False, True),))
    res = PostgresResult(
        schema, builder, FakeRoot(), "00000001-00000001-1", FakePool(), (), lambda *a: None, Statement("SELECT 1", ())
    )

    async def run():
        with pytest.raises(Expired):
            async with res.transaction():
                pass

    asyncio.run(run())
    assert res.expired


def test_postgres_snapshot_unrelated_sqlstate_is_not_swallowed_as_expired():
    """Permission or server errors on SET TRANSACTION SNAPSHOT stay real errors without retiring."""
    from contextlib import asynccontextmanager

    from palier.dataset.sql import Statement
    from palier.ui.jobs import CancelToken, Context
    from palier.ui.remote_postgres import PostgresResult
    from palier.ui.results import ResultBuilder
    from palier.user import UserContext

    class FakePgError(Exception):
        sqlstate = "42501"

    class FakeCon:
        @asynccontextmanager
        async def transaction(self, **_kwargs):
            yield

        async def execute(self, _sql: str):
            raise FakePgError("permission denied")

    class FakePool:
        @asynccontextmanager
        async def acquire(self):
            yield FakeCon()

    class FakeRoot:
        def is_closed(self) -> bool:
            return False

        def terminate(self) -> None:
            pass

    schema = pa.schema([("id", pa.int64())])
    builder = ResultBuilder(Context(UserContext(), CancelToken()), "id", 0, 8192, (("id", False, True),))
    res = PostgresResult(
        schema, builder, FakeRoot(), "00000001-00000001-1", FakePool(), (), lambda *a: None, Statement("SELECT 1", ())
    )

    async def run():
        with pytest.raises(FakePgError):
            async with res.transaction():
                pass

    asyncio.run(run())
    assert not res.expired

