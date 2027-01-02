"""Runtime regressions: exercise the runner, real HTTP grants and data fallbacks."""

from __future__ import annotations

import io
import itertools
import json
import math
import os
import threading
import time
import urllib.error
from bisect import bisect_left
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager

import duckdb
import palier as p
import pyarrow as pa
import pytest
from palier import tables
from palier.dataset import sql
from palier.reactive import ReactiveError
from palier.ui.plots import _histogram_counts_arrow
from palier.ui.resource import clear_resources
from palier.ui.session import Program, ReactiveSession
from test_server_boundaries import SERVER, _app, _get, _run, _send
from test_server_protocol import _settled
from websockets.sync.client import connect

server = pytest.mark.skipif(not SERVER.is_file(), reason="build palier-server first")


@contextmanager
def tab(url, sid=""):
    uri = url.replace("http:", "ws:") + "/ws" + (f"?sid={sid}" if sid else "")
    with connect(uri, open_timeout=10, close_timeout=3) as ws:
        hello = json.loads(ws.recv(timeout=5))
        yield ws, hello["sid"]


def wait_for(predicate, seconds=6):
    deadline = time.monotonic() + seconds
    while not predicate():
        if time.monotonic() >= deadline:
            raise TimeoutError("audit gate timed out")
        time.sleep(0.03)


def page(url, sid, elem):
    return json.loads(_get(f"{url}/table/{sid}/{elem['props']['ref']}?limit=3"))["rows"]


def body(ops):
    return next(e["props"]["body"] for e in ops if e.get("kind") == "text")


@server
def test_a1_session_context_is_not_shared(tmp_path):
    (tmp_path / "module_context.py").write_text(
        "from contextvars import ContextVar\nvisitor = ContextVar('visitor', default='empty')\n"
    )
    source = """
        import palier as p
        from module_context import visitor
        p.text(visitor.get())
        visitor.set("previous-session")
    """
    with _app(tmp_path, source, PALIER_RUNNER_THREADS="1") as url, tab(url) as (first, a):
        assert body(_run(first)[0]) == "empty"
        with tab(url) as (second, b):
            assert a != b
            assert body(_run(second)[0]) == "empty"


def test_a2_shared_resource_cannot_capture_session_peek(tmp_path, monkeypatch):
    # Different synthetic local inputs. No request nor credentials.
    app = tmp_path / "app.py"
    app.write_text("""
import os
import palier as p
value = p.state(os.environ["AUDIT_MARKER"])
@p.resource
def shared():
    return value.peek()
p.text(shared())
""")
    clear_resources()
    try:
        program = Program.load(app)
        seen = []
        for marker in ("session-A", "session-B"):
            monkeypatch.setenv("AUDIT_MARKER", marker)
            ops = []
            session = ReactiveSession(program, ops.append)
            try:
                session.run()
                seen.append("refused" if any(o.get("kind") == "error" for o in ops) else body(ops))
            finally:
                session.close()
        assert seen == ["refused", "refused"]
    finally:
        clear_resources()


@server
def test_a3_cas_follower_never_sees_unpublished_table(tmp_path):
    # Hold the first producer just before IPC serialization.
    # No return value, frame, hash or table is modified by this gate.
    source = """
        import importlib, time
        from pathlib import Path
        import palier as p, pyarrow as pa
        module = importlib.import_module("palier.ui.data")
        if not Path("entered").exists():
            original = module.ipc_bytes
            def pause_first(t):
                if not Path("entered").exists():
                    Path("entered").touch()
                    until = time.monotonic() + 10
                    while not Path("release").exists() and time.monotonic() < until:
                        time.sleep(.01)
                return original(t)
            module.ipc_bytes = pause_first
        p.table(pa.table({"id": range(600000)}), key="tbl")
    """
    with _app(tmp_path, source, PALIER_RUNNER_THREADS="2", PALIER_WATCH="0") as url, tab(url) as (leader, sid1):
        wait_for((tmp_path / "entered").exists)
        with tab(url) as (follower, sid2):
            try:
                tab2 = _settled(follower)["k:tbl"]
                try:
                    rows = page(url, sid2, tab2)
                except urllib.error.HTTPError as error:
                    rows = f"HTTP {error.code}"
            finally:
                (tmp_path / "release").touch()
            tab1 = _settled(leader)["k:tbl"]
            assert tab1["props"]["ref"] == tab2["props"]["ref"]
            expected = page(url, sid1, tab1)
            assert [int(r[0]) for r in expected] == [0, 1, 2]
            assert rows == expected


def db(path, value):
    with duckdb.connect(str(path)) as con:
        con.execute("CREATE TABLE t AS SELECT ? AS v", [value])


@pytest.mark.skipif(os.name == "nt", reason="requires POSIX replacement of an open file")
def test_d1_replacement_while_cursor_is_leased(tmp_path):
    path, other = tmp_path / "v.duckdb", tmp_path / "new.duckdb"
    db(path, 1)
    db(other, 2)
    old, release_old = sql.checkout_duckdb_cursor(path)
    try:
        assert old.execute("SELECT v FROM t").fetchone() == (1,)
        other.replace(path)
        # A specific transient refusal during overlap is safe. Stale data never is.
        try:
            new, release_new = sql.checkout_duckdb_cursor(path)
        except sql.DuckDBRevisionBusy:
            observed = "busy"
        else:
            try:
                observed = new.execute("SELECT v FROM t").fetchone()
            finally:
                release_new()
    finally:
        release_old()
    try:
        again, release_again = sql.checkout_duckdb_cursor(path)
        try:
            after = again.execute("SELECT v FROM t").fetchone()
        finally:
            release_again()
        assert (observed, after) in (((2,), (2,)), ("busy", (2,)))
    finally:
        sql.close_duckdb_pools(path)


@pytest.mark.parametrize("snapshot", [False, True])
@server
def test_d2_declared_sort_is_preserved(tmp_path, snapshot):
    path = tmp_path / "d.duckdb"
    with duckdb.connect(str(path)) as con:
        con.execute("CREATE TABLE t AS SELECT * FROM (VALUES (1,20),(2,30),(3,10)) t(id,amount)")
    source = f"""
        import palier as p
        data = p.data(p.sql.duckdb("t", database={str(path)!r}, snapshot={snapshot}))
        p.table(data.sort("amount", descending=True), remote=True, row_key="id", key="t")
    """
    with _app(tmp_path, source) as url, tab(url) as (ws, sid):
        elem = _settled(ws)["k:t"]
        rows = page(url, sid, elem)
        assert [int(r[0]) for r in rows] == [2, 1, 3]


@pytest.mark.parametrize("snapshot", [False, True])
@server
def test_d3_named_view_cannot_silently_change_under_same_ref(tmp_path, snapshot):
    path = tmp_path / "d.duckdb"
    data = tmp_path / "input.csv"
    data.write_text("id,name\n1,versionA\n")
    with duckdb.connect(str(path)) as con:
        con.execute(f"CREATE VIEW v AS SELECT id,name FROM read_csv_auto('{data.as_posix()}')")
    source = f"""
        import palier as p
        data = p.data(p.sql.duckdb("v", database={str(path)!r}, snapshot={snapshot}))
        p.table(data, remote=True, row_key="id", key="v")
    """
    with _app(tmp_path, source) as url, tab(url) as (ws, sid):
        elem = _settled(ws)["k:v"]
        before = page(url, sid, elem)
        assert before[0][1] == "versionA"
        data.write_text("id,name\n1,versionB\n")
        try:
            after = page(url, sid, elem)
        except urllib.error.HTTPError as exc:
            assert exc.code == 410
        else:
            assert after == before


@pytest.mark.parametrize(
    "lo,hi",
    [
        (1.0, math.nextafter(1.0, 2.0)),
        (0.0, 5e-324),
        (2**53, 2**53 + 1),
        (0.0, 1.0),
    ],
)
def test_h1_histogram_matches_reference(lo, hi):
    n = 10
    values = [lo, hi]
    edges = [lo, *(float(lo) + (float(hi) - float(lo)) * i / n for i in range(1, n)), hi]
    cuts = [0, *(bisect_left(values, edge) for edge in edges[1:-1]), len(values)]
    expected = [b - a for a, b in itertools.pairwise(cuts)]
    assert _histogram_counts_arrow(pa.array(values), edges, n) == expected


@pytest.mark.parametrize("bins,units", [(10, 12), (20, 22), (200, 202)])
def test_subnormal_histogram_does_not_accumulate_width_rounding(bins, units):
    values = [i * math.ulp(0.0) for i in range(units + 1)]
    edges = [values[-1] * i / bins for i in range(bins + 1)]
    cuts = [0, *(bisect_left(values, edge) for edge in edges[1:-1]), len(values)]
    assert _histogram_counts_arrow(pa.array(values), edges, bins) == [b - a for a, b in itertools.pairwise(cuts)]


@server
def test_r1_observable_dict_order_is_preserved(tmp_path):
    source = """
        import palier as p
        n = p.slider("N", 1, 2, 1, key="n")
        fields = p.derived(lambda: {"a":1,"b":2} if n()==1 else {"b":2,"a":1})
        p.text(p.derived(lambda: ",".join(fields())))
    """
    with _app(tmp_path, source) as url, tab(url) as (ws, _):
        assert body(_run(ws)[0]) == "a,b"
        updated = _run(ws, {"k:n": 2})[0]
        assert [e["props"]["body"] for e in updated if e.get("kind") == "text"] == ["b,a"]


@server
def test_s1_checkpoint_never_loses_state_during_normal_detach(tmp_path):
    source = """
        import palier as p
        saved = p.state("", key="saved")
        @p.command
        def remember():
            saved.set("x"*70000)
        p.button("Remember", command=remember, key="save")
        p.text(p.derived(lambda: str(len(saved()))))
    """
    with _app(tmp_path, source, PALIER_DETACH_LIVE_S="1", PALIER_SESSION_TTL_S="25") as url:
        with tab(url) as (ws, sid):
            assert body(_run(ws)[0]) == "0"
            assert body(_run(ws, {"k:save": True})[0]) == "70000"
        wait_for(lambda: json.loads(_get(url + "/metrics"))["hibernation_blocked"].get("checkpoint") == 1)
        with tab(url, sid) as (back, resumed):
            assert sid == resumed
            elements = {}
            while True:
                message = json.loads(back.recv(timeout=5))
                if message["op"] == "snapshot":
                    elements = {e["id"]: e for e in message.get("elements", [])}
                elif message["op"] == "set":
                    elements[message["id"]] = message
                run = message.get("run")
                if run and not run["busy"] and not run.get("recovering"):
                    break
            assert body(elements.values()) == "70000"


@server
def test_s2_hibernation_must_not_cancel_accepted_command(tmp_path):
    from test_shutdown import APP

    source = APP.format(kind="async ", wait="await asyncio.sleep(.01)")
    with _app(tmp_path, source, PALIER_DETACH_LIVE_S="1", PALIER_SESSION_TTL_S="30", PALIER_WATCH="0") as url:
        with tab(url) as (ws, _):
            _run(ws)
            _run(ws, {"k:approve": True})
            starts = tmp_path / "starts"
            wait_for(lambda: starts.exists() and starts.read_text().strip())
            intent = starts.read_text().strip()
        wait_for(lambda: json.loads(_get(url + "/metrics"))["hibernation_blocked"].get("event") == 1)
        metrics = json.loads(_get(url + "/metrics"))
        assert metrics["outstanding_events"] == 1
        (tmp_path / "release").touch()
        receipt = tmp_path / "receipts"
        wait_for(lambda: receipt.exists() and receipt.read_text().strip())
        assert (metrics["hibernated_sessions"], receipt.read_text().splitlines()) == (0, [f"{intent} 75"])
        wait_for(lambda: json.loads(_get(url + "/metrics"))["outstanding_events"] == 0)


@server
def test_isolated_sync_command_is_not_killed_on_disconnect(tmp_path):
    from test_shutdown import APP

    source = APP.format(kind="", wait="time.sleep(.01)")
    with _app(tmp_path, source, PALIER_ISOLATE_SESSIONS="1", PALIER_CANCEL_GRACE_MS="0",
              PALIER_WATCH="0", PALIER_DETACH_LIVE_S="1", PALIER_SESSION_TTL_S="30") as url:
        with tab(url) as (ws, _):
            _run(ws)
            _send(ws, {"k:approve": True})
            wait_for(lambda: (tmp_path / "starts").exists() and (tmp_path / "starts").read_text().strip())
        wait_for(lambda: json.loads(_get(url + "/metrics"))["hibernation_blocked"].get("event") == 1)
        (tmp_path / "release").touch()
        wait_for(lambda: json.loads(_get(url + "/metrics"))["outstanding_events"] == 0)
        intent = (tmp_path / "starts").read_text().strip()
        assert (tmp_path / "receipts").read_text().splitlines() == [f"{intent} 75"]
        assert json.loads(_get(url + "/metrics"))["lost_events"] == 0


@server
def test_p1_polars_budget_and_override(tmp_path, monkeypatch):
    source = """
        import palier as p, polars as pl
        p.text(str(pl.thread_pool_size()))
    """
    for override in (None, "3"):
        if override is None:
            monkeypatch.delenv("POLARS_MAX_THREADS", raising=False)
            expected = max(2, (os.cpu_count() or 4) // 2)
        else:
            monkeypatch.setenv("POLARS_MAX_THREADS", override)
            expected = 3
        with _app(tmp_path, source, workers=2, PALIER_WATCH="0") as url, tab(url) as (ws, _):
            assert int(body(_run(ws)[0])) == expected


@server
def test_a4_unshared_snapshot_reference(tmp_path):
    # Positive control: two actors see separate session-local state.
    source = """
        import palier as p
        n = p.slider("N", 1, 100, 1, key="n")
        p.text(p.derived(lambda: str(n())))
    """
    with _app(tmp_path, source, PALIER_RUNNER_THREADS="1") as url, tab(url) as (one, _), tab(url) as (two, _):
        assert body(_run(one)[0]) == body(_run(two)[0]) == "1"
        assert body(_run(one, {"k:n": 2})[0]) == "2"
        assert body(_run(two, {"k:n": 3})[0]) == "3"
        assert body(_run(one, {"k:n": 4})[0]) == "4"


@server
def test_d4_file_replacement_during_page_checkout(tmp_path):
    # Reorder a real POSIX rename into the gap: first stat() -> checkout.
    # No SQL, response, cursor, or signature is faked.
    path, other = tmp_path / "v.duckdb", tmp_path / "new.duckdb"
    db(path, 1)
    db(other, 2)
    source = f"""
        from pathlib import Path
        import palier as p
        import palier.ui.remote_duckdb as driver
        original = driver.checkout_duckdb_cursor
        def gated(*a, **kw):
            other = Path({str(other)!r})
            if other.exists():
                other.replace(Path({str(path)!r}))
            return original(*a, **kw)
        driver.checkout_duckdb_cursor = gated
        t = p.data(p.sql.duckdb("t", database={str(path)!r}))
        p.table(t, remote=True, row_key="v", key="t")
    """
    with _app(tmp_path, source, PALIER_WATCH="0", PALIER_DUCKDB_IDLE_S="0") as url, tab(url) as (ws, sid):
        elem = _settled(ws)["k:t"]
        try:
            rows = page(url, sid, elem)
        except urllib.error.HTTPError as error:
            assert error.code == 410
        else:
            assert int(rows[0][0]) == 1
        assert not other.exists(), "direct-path gate did not execute"


def test_l1_public_annotations_at_runtime():
    import typing

    import palier as p

    for declaration in (p.state, p.derived):
        assert "return" in typing.get_type_hints(declaration)


@server
def test_d5_auto_remote_above_budget(tmp_path):
    path = tmp_path / "test.duckdb"
    db(path, 1)
    source = f"""
        import palier as p
        d = p.data(p.sql.duckdb("t", database={str(path)!r}))
        p.table(d, remote="auto", max_local_bytes=1, key="t", row_key="v")
    """
    with _app(tmp_path, source, PALIER_WATCH="0") as url, tab(url) as (ws, sid):
        elem = _settled(ws)["k:t"]
        assert int(page(url, sid, elem)[0][0]) == 1


@server
def test_x1_direct_xlsx_rejects_late_infinity_before_sending_headers(tmp_path):
    import zipfile

    path = tmp_path / "events.duckdb"
    with duckdb.connect(str(path)) as con:
        con.execute("""
            CREATE TABLE events AS SELECT i AS id,
            CASE WHEN i = 9999 THEN 'infinity'::DATE ELSE DATE '2001-01-01' END AS d
            FROM range(10000) t(i)
        """)
    source = f"""
        import palier as p
        data = p.data(p.sql.duckdb("events", database={str(path)!r}))
        p.table(data, remote=True, row_key="id", key="t")
    """
    with _app(tmp_path, source, PALIER_WATCH="0") as url, tab(url) as (ws, sid):
        ref = _settled(ws)["k:t"]["props"]["ref"]
        endpoint = f"{url}/table/{sid}/{ref}/export?format=xlsx"
        with pytest.raises(urllib.error.HTTPError) as error, urllib.request.urlopen(endpoint, timeout=10):
            pytest.fail("The server began a successful XLSX download before validating the last batch.")
        assert error.value.code == 400 and b"XLSX" in error.value.read()
        with zipfile.ZipFile(io.BytesIO(_get(endpoint + "&filter=0%3A%3D0"))) as workbook:
            assert workbook.testzip() is None and "xl/worksheets/sheet1.xml" in workbook.namelist()


def test_clear_waits_for_last_screen_but_not_for_new_borrowers(tmp_path):
    closed = []

    @p.resource(key="runtime-screens", close=closed.append)
    def shared():
        return object()

    app = tmp_path / "app.py"
    app.write_text("""
import palier as p
@p.resource(key="runtime-screens")
def shared():
    raise AssertionError("a warm resource must be reused")
p.text(str(id(shared())))
""")
    first = shared()
    output = []
    program = Program.load(app)
    a, b = (ReactiveSession(program, output.append) for _ in range(2))
    try:
        a.run()
        b.run()
        assert [o["props"]["body"] for o in output if o.get("kind") == "text"] == [str(id(first))] * 2
        shared.clear()
        second = shared()
        assert second is not first
        a.close()
        assert not closed
        b.close()
        assert closed == [first]
        shared.clear()
        assert closed == [first, second]
    finally:
        a.close()
        b.close()
        shared.clear()


def test_clear_during_build_retires_unpublished_generation():
    started, resume = threading.Event(), threading.Event()
    closed = []

    @p.resource(close=closed.append)
    def blocked():
        started.set()
        assert resume.wait(5)
        return object()

    with ThreadPoolExecutor(1) as executor:
        first = executor.submit(blocked)
        try:
            assert started.wait(5)
            blocked.clear()
        finally:
            resume.set()
        with pytest.raises(ReactiveError, match="cleared"):
            first.result(timeout=5)
    assert len(closed) == 1
    try:
        assert blocked() is not closed[0]
    finally:
        blocked.clear()
    assert len(closed) == 2


def test_resource_retries_failed_factory_in_empty_context():
    from contextvars import ContextVar

    attempts = []
    label = ContextVar("label", default="neutral")
    label.set("private")

    @p.resource
    def flaky():
        attempts.append(label.get())
        if len(attempts) == 1:
            raise ValueError("first")
        return "ok"

    try:
        with pytest.raises(ValueError, match="first"):
            flaky()
        assert flaky() == flaky() == "ok"
        assert attempts == ["neutral", "neutral"]
    finally:
        flaky.clear()


def test_ipc_credit_oversize_is_exclusive_and_returned_on_failure(monkeypatch):
    monkeypatch.setenv("PALIER_IPC_BUDGET_BYTES", "1")
    started, entered = threading.Event(), threading.Event()

    def encode():
        started.set()
        with tables.ipc_credit(5 << 20):
            entered.set()

    with ThreadPoolExecutor(1) as executor:
        with pytest.raises(ValueError, match="cancel"), tables.ipc_credit(8 << 20):
            future = executor.submit(encode)
            assert started.wait(5)
            assert not entered.is_set()
            raise ValueError("cancel")
        future.result(timeout=5)
    assert entered.is_set() and tables._ipc_reserved == 0


def test_duckdb_pool_bounds_paths_and_reclaims_idle(tmp_path, monkeypatch):
    sql.close_duckdb_pools()
    monkeypatch.setenv("PALIER_DUCKDB_MAX_PATHS", "1")
    a, b = tmp_path / "first.db", tmp_path / "second.db"
    db(a, 1)
    db(b, 2)
    try:
        reader, release = sql.checkout_duckdb_cursor(a, idle_s_override=60)
        try:
            with pytest.raises(RuntimeError, match="PALIER_DUCKDB_MAX_PATHS"):
                sql.checkout_duckdb_cursor(b)
            assert reader.execute("SELECT v FROM t").fetchone() == (1,)
        finally:
            release()
            release()
        reader, release = sql.checkout_duckdb_cursor(b, idle_s_override=60)
        try:
            assert list(sql._DUCKDB_POOL) == [str(b.resolve())]
            assert reader.execute("SELECT v FROM t").fetchone() == (2,)
        finally:
            release()
        assert len([t for t in threading.enumerate() if t.name == "palier-duckdb-expiry"]) <= 1
    finally:
        sql.close_duckdb_pools()
    assert not sql._DUCKDB_POOL


@server
def test_refused_local_table_never_publishes_dead_url(tmp_path):
    script = """
        import palier as p
        p.table({"value": list(range(1000))}, key="large")
        p.text("still alive")
    """
    with _app(tmp_path, script, PALIER_MAX_TABLE_BYTES="128") as url, tab(url) as (ws, _):
        ops = []
        while True:
            frame = json.loads(ws.recv(timeout=10))
            if frame["op"] == "set":
                ops.append(frame)
            if (frame.get("run") or {}).get("busy") is False:
                break
        assert body(ops) == "still alive"
        assert any(o.get("kind") == "error" and "Table unavailable" in o["props"]["body"] for o in ops)
        assert not any(o.get("kind") == "dataframe" for o in ops)
        metrics = json.loads(_get(url + "/metrics"))
        assert metrics["publication_failures"] == 1 and metrics["table_cas_bytes"] == 0


@server
@pytest.mark.parametrize("order", ["1,2,3,4", "3,2,1,4"])
def test_direct_and_snapshot_agree_on_pages_ties_and_exports(tmp_path, order):
    import zipfile

    path = tmp_path / "ties.db"
    with duckdb.connect(str(path)) as con:
        con.execute(f"CREATE TABLE t AS SELECT id, id % 2 AS bucket FROM unnest([{order}]) AS v(id)")
    script = f"""
        import palier as p
        for snapshot in (True, False):
            data = p.data(p.sql.duckdb("t", database={str(path)!r}, snapshot=snapshot))
            p.table(data, remote=True, row_key="id", key=str(snapshot))
    """
    with _app(tmp_path, script, PALIER_WATCH="0") as url, tab(url) as (ws, sid):
        elements = _settled(ws)
        refs = [elements[f"k:{snap}"]["props"]["ref"] for snap in (True, False)]
        assert refs[0] != refs[1]
        for request in ("?offset=1&limit=2", "?sort=1&desc=true", "?filter=1%3A%3D0&sort=0",
                        "/export?format=csv&sort=1&desc=true", "/export?format=xlsx&sort=1&desc=true"):
            results = [_get(f"{url}/table/{sid}/{ref}{request}") for ref in refs]
            if "xlsx" in request:
                results = [zipfile.ZipFile(io.BytesIO(raw)).read("xl/worksheets/sheet1.xml") for raw in results]
            elif "csv" not in request:
                results = [json.loads(raw)["rows"] for raw in results]
            assert results[0] == results[1], request

@server
def test_generated_values_are_frozen_for_the_whole_result(tmp_path):
    path = tmp_path / "generated.db"
    with duckdb.connect(str(path)) as con:
        con.execute("CREATE TABLE t(id INTEGER, sample AS (random()))")
        con.execute("INSERT INTO t VALUES (1), (2)")
    script = f"""
        import palier as p
        data = p.data(p.sql.duckdb("t", database={str(path)!r}))
        p.table(data, remote=True, row_key="id", key="t")
    """
    with _app(tmp_path, script) as url, tab(url) as (ws, sid):
        elem = _settled(ws)["k:t"]
        rows = page(url, sid, elem)
        assert len(rows) == 2 and page(url, sid, elem) == rows

def test_running_sync_reader_keeps_retired_resource_after_screen_close(tmp_path, monkeypatch):
    import sys
    from types import SimpleNamespace

    gate = SimpleNamespace(entered=threading.Event(), release=threading.Event(), closed=threading.Event())
    monkeypatch.setitem(sys.modules, "_palier_lease_test", gate)
    app = tmp_path / "app.py"
    app.write_text("""
import palier as p
import _palier_lease_test as gate
@p.resource(close=lambda value: value.set())
def shared():
    return gate.closed
handle = shared()
@p.query
def slow():
    gate.entered.set()
    gate.release.wait(5)
    return str(handle.is_set())
p.text(slow)
""")
    session = ReactiveSession(Program.load(app), lambda op: None)
    try:
        session.run()
        assert gate.entered.wait(5)
        clear_resources()
        session.close()
        assert not gate.closed.is_set()
    finally:
        gate.release.set()
        session.close()
        clear_resources()
    assert gate.closed.wait(5)

def test_cancel_during_duckdb_export_checkout_returns_late_lease(tmp_path, monkeypatch):
    import asyncio

    from palier.ui.remote_duckdb import DirectDuckDBResult
    from palier.ui.results import Reader

    path = tmp_path / "export.db"
    db(path, 1)
    result = DirectDuckDBResult(path, sql._duckdb_file_sig(path), "SELECT * FROM t", (),
                                pa.schema([("v", pa.int32())]), 1, "v")
    reader = Reader(result, {"xlsx": True})
    entered, resume = threading.Event(), threading.Event()
    real_checkout = result._checkout

    def blocked_checkout():
        entered.set()
        assert resume.wait(5)
        return real_checkout()

    monkeypatch.setattr(result, "_checkout", blocked_checkout)

    async def run():
        view = await result.resolve(reader)
        stream = result.export(reader, view)
        task = asyncio.create_task(anext(stream))
        try:
            assert await asyncio.to_thread(entered.wait, 3)
            task.cancel()
            await asyncio.sleep(0)
        finally:
            resume.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert reader.connection is None and reader.stopped.is_set()
        await stream.aclose()

    try:
        asyncio.run(run())
        assert all(not m.active for m in sql._DUCKDB_POOL.values() if m.path == str(path.resolve()))
    finally:
        sql.close_duckdb_pools(path)

@server
def test_slow_download_keeps_its_view_until_release_then_reconnects_once(tmp_path):
    import zipfile

    path = tmp_path / "source.db"
    with duckdb.connect(str(path)) as con:
        con.execute("CREATE TABLE t AS SELECT i AS id, 'name' AS label FROM range(1000) t(i)")
    script = f"""
        import time, palier as p
        from pathlib import Path
        import palier.ui.remote_duckdb as driver

        if not hasattr(driver, "_original_check"):
            driver._original_check = driver._check_excel_batch
            def pause(batch, schema):
                Path("preflight").touch()
                end = time.monotonic() + 15
                while not Path("resume").exists() and time.monotonic() < end:
                    time.sleep(.01)
                driver._original_check(batch, schema)
            driver._check_excel_batch = pause
        n = p.slider("n", 1, 100, 1, key="n")
        p.text(p.derived(lambda: str(n())))
        data = p.data(p.sql.duckdb("t", database={str(path)!r}))
        p.table(data, remote=True, row_key="id", key="t")
    """
    with _app(tmp_path, script, PALIER_WATCH="0", PALIER_RUNNER_THREADS="1",
              PALIER_SESSION_TTL_S="30", PALIER_DETACH_LIVE_S="1") as url, ThreadPoolExecutor(5) as pool:
        def metrics():
            return json.loads(_get(url + "/metrics"))

        def download(endpoint):
            with urllib.request.urlopen(endpoint, timeout=20) as response:
                return response.read()

        with tab(url) as (peer, _):
            _settled(peer)
            try:
                with tab(url) as (ws, sid):
                    ref = _settled(ws)["k:t"]["props"]["ref"]
                    initial = ws.palier_view["generation"]
                    future = pool.submit(download, f"{url}/table/{sid}/{ref}/export?format=xlsx")
                    wait_for((tmp_path / "preflight").exists)
                wait_for(lambda: metrics()["hibernation_blocked"].get("reader") == 1)
                # Same worker, same actor thread, independent small interaction.
                assert body(_run(peer, {"k:n": 42})[0]) == "42"
                assert not future.done()
            finally:
                (tmp_path / "resume").touch()
            with zipfile.ZipFile(io.BytesIO(future.result(timeout=10))) as book:
                assert book.testzip() is None
            wait_for(lambda: metrics()["hibernated_sessions"] == 1)
            assert metrics()["active_remote_exports"] == 0

            barrier = threading.Barrier(4)

            def reconnect():
                barrier.wait(timeout=10)
                with tab(url, sid) as (back, resumed):
                    assert resumed == sid
                    while True:
                        frame = json.loads(back.recv(timeout=10))
                        run = frame.get("run") or {}
                        if run.get("busy") is False and not run.get("recovering"):
                            return run["native"]["generation"]

            generations = {f.result(timeout=15) for f in [pool.submit(reconnect) for _ in range(4)]}
            assert len(generations) == 1 and initial not in generations
            assert metrics()["restored_sessions"] == 1
