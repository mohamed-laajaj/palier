"""Deterministic performance and runtime-architecture invariants for CI (zero wall-clock flakiness)."""

from __future__ import annotations

import asyncio
import json
import os
import socket
import subprocess
import sys
import threading
import time
import urllib.request
from bisect import bisect_left
from contextlib import ExitStack
from decimal import Decimal
from pathlib import Path

import palier as p
import pyarrow as pa
import pyarrow.compute as pc
import pytest
from palier.charts import _plain
from palier.reactive.owner import ReactiveError
from palier.reactive.signal import _same
from palier.tables import fast_table_ref
from palier.ui.plots import _histogram_counts_arrow
from palier.ui.resource import clear_resources
from palier.ui.session import Program, ReactiveSession
from test_server_boundaries import SERVER
from websockets.sync.client import connect

ROOT = Path(__file__).resolve().parents[1]
requires_server = pytest.mark.skipif(not SERVER.is_file(), reason="build palier-server first")


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _wait_ready(port: int, proc: subprocess.Popen[bytes], timeout: float = 15.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            pytest.fail(f"server exited early with rc={proc.returncode}")
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/ready", timeout=0.5) as resp:
                if resp.status == 200:
                    return
        except OSError:
            time.sleep(0.05)
    pytest.fail("server did not become ready")


def _base_env(**extra: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("PALIER_")}
    env.update(
        PYTHONPATH=str(ROOT / "python"),
        PALIER_WORKERS="1",
        PALIER_AUTH_MODE="none",
        PALIER_WATCH="0",
        **extra,
    )
    return env


def test_cli_import_does_not_load_pyarrow():
    out = subprocess.check_output(
        [
            sys.executable,
            "-c",
            "import json, sys, palier.cli; print(json.dumps({'pyarrow': 'pyarrow' in sys.modules}))",
        ],
        env={**os.environ, "PYTHONPATH": str(ROOT / "python")},
        text=True,
    )
    assert json.loads(out) == {"pyarrow": False}


def test_vectorized_histogram_matches_bisect_oracle():
    cases = [
        (pa.array([(i * 2654435761 % 10000) / 100.0 for i in range(50_000)], type=pa.float64()), 20),
        (pa.array([0.0, 0.1, 0.2, 0.3, 0.7, 0.7, 1.0], type=pa.float64()), 10),
        (pa.array([-1e308, -5e307, 0.0, 5e307, 1e308], type=pa.float64()), 4),
        (pa.array(list(range(-500, 501)), type=pa.int64()), 13),
        (pa.array([Decimal("0.00"), Decimal("0.25"), Decimal("0.50"), Decimal("1.00")]), 4),
        (pa.array([42.0, 42.0, 42.0], type=pa.float64()), 5),
    ]
    for arr, bins in cases:
        bounds = pc.min_max(arr).as_py()
        lo, hi = _plain(bounds["min"]), _plain(bounds["max"])
        n = bins if lo < hi else 1
        lo_f, hi_f = float(lo), float(hi)
        span_val = hi_f - lo_f
        if span_val == float("inf"):
            step = (hi_f / n) - (lo_f / n)
            edges = [lo, *(lo_f + step * i for i in range(1, n)), hi]
        else:
            edges = [lo, *(lo_f + span_val * i / n for i in range(1, n)), hi]
        ordered = pc.take(arr, pc.sort_indices(arr))
        cuts = [bisect_left(ordered, edge, key=lambda a: _plain(a.as_py())) for edge in edges[1:-1]]
        expected = [b - a for a, b in zip([0, *cuts], [*cuts, len(ordered)], strict=True)] if n > 1 else [len(arr)]
        actual = _histogram_counts_arrow(arr, edges, n)
        assert actual == expected


def test_reactive_dict_equality_and_custom_equals(tmp_path):
    # 1. Distinct equal dicts short-circuit; aliased dicts do not swallow in-place mutations.
    assert _same({"a": 1, "b": (2, 3)}, {"a": 1, "b": (2, 3)})
    assert not _same({1: "x"}, {True: "x"})
    aliased = {"a": 1}
    assert not _same(aliased, aliased)

    # 2. Pure derived returning equal dicts + custom equals= + equals=False.
    app = tmp_path / "eq.py"
    app.write_text(
        "import palier as p\n"
        "dict_runs, custom_runs, forced_runs = [0], [0], [0]\n"
        "n = p.slider('N', 0, 30, 0, key='n')\n"
        "kpi = p.derived(lambda: {'bucket': n() // 10, 'ok': True})\n"
        "def read_dict():\n"
        "    dict_runs[0] += 1\n"
        "    return f\"{kpi()['bucket']}:{dict_runs[0]}\"\n"
        "p.text(p.derived(read_dict))\n"
        "@p.derived(equals=lambda a, b: a['id'] == b['id'])\n"
        "def tagged():\n"
        "    return {'id': n() // 10, 'ts': n()}\n"
        "def read_custom():\n"
        "    custom_runs[0] += 1\n"
        "    return f\"{tagged()['id']}:{custom_runs[0]}\"\n"
        "p.text(p.derived(read_custom))\n"
        "always = p.derived(lambda: n() * 0, equals=False)\n"
        "def read_forced():\n"
        "    forced_runs[0] += 1\n"
        "    return f\"{always()}:{forced_runs[0]}\"\n"
        "p.text(p.derived(read_forced))\n",
        encoding="utf-8",
    )
    ops: list[dict] = []
    sess = ReactiveSession(Program.load(app), ops.append)
    sess.run()
    slider_id = next(op["id"] for op in ops if op.get("kind") == "slider")
    text_ids = [op["id"] for op in ops if op.get("kind") == "text"]
    for i in range(1, 20):
        sess.update(sess.prepare({slider_id: i}))
    bodies = {tid: [op["props"]["body"] for op in ops if op.get("id") == tid][-1] for tid in text_ids}
    sess.close()
    assert bodies[text_ids[0]] == "1:2"
    assert bodies[text_ids[1]] == "1:2"
    assert bodies[text_ids[2]] == "0:20"


@requires_server
def test_actor_pool_bounds_python_threads_under_30_sessions(tmp_path):
    app_py = tmp_path / "app.py"
    app_py.write_text(
        "import threading, palier as p\n"
        "n = p.slider('N', 1, 100, 10, key='n')\n"
        "p.metric('Threads', p.derived(lambda: threading.active_count()))\n"
        "p.metric('Double', p.derived(lambda: n() * 2))\n",
        encoding="utf-8",
    )
    port = _free_port()
    proc = subprocess.Popen(
        [str(SERVER), "127.0.0.1", str(port), sys.executable, str(app_py)],
        env=_base_env(PALIER_RUNNER_THREADS="4"),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        _wait_ready(port, proc)
        max_threads = 0
        with ExitStack() as stack:
            for _ in range(30):
                ws = stack.enter_context(connect(f"ws://127.0.0.1:{port}/ws"))
                ws.recv(timeout=5)
                elems = {}
                while True:
                    msg = json.loads(ws.recv(timeout=10))
                    if msg["op"] == "snapshot":
                        elems = {e["id"]: e for e in msg.get("elements", [])}
                    elif msg["op"] == "set":
                        elems[msg["id"]] = msg
                    run = msg.get("run") if msg["op"] in ("snapshot", "run") else None
                    if run and not run["busy"]:
                        break
                for elem in elems.values():
                    if elem.get("kind") == "metric" and elem["props"].get("label") == "Threads":
                        val = int(elem["props"]["value"].replace(",", "").replace("\u202f", "").strip())
                        max_threads = max(max_threads, val)
        # 1 main thread + at most 4 actor shard threads (+ optional async loop thread) << 30 sessions.
        assert 1 <= max_threads <= 8, f"expected bounded thread pool, observed {max_threads} threads for 30 sessions"
    finally:
        proc.terminate()
        proc.wait(timeout=5)


@requires_server
def test_two_tier_detached_hibernation_frees_tables_and_restores_state(tmp_path):
    app_py = tmp_path / "hib.py"
    app_py.write_text(
        "import pyarrow as pa, palier as p\n"
        "n = p.slider('N', 1, 100, 10, key='n')\n"
        "p.metric('Val', p.derived(lambda: n() * 10))\n"
        "p.table(pa.table({'id': range(20000), 'v': [f'row-{i}' for i in range(20000)]}))\n",
        encoding="utf-8",
    )
    port = _free_port()
    proc = subprocess.Popen(
        [str(SERVER), "127.0.0.1", str(port), sys.executable, str(app_py)],
        env=_base_env(PALIER_DETACH_LIVE_S="1", PALIER_SESSION_TTL_S="60"),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        _wait_ready(port, proc)
        with connect(f"ws://127.0.0.1:{port}/ws") as ws:
            sid = json.loads(ws.recv(timeout=5))["sid"]
            elems = {}
            native = {}
            while True:
                msg = json.loads(ws.recv(timeout=10))
                if msg["op"] == "snapshot":
                    elems = {e["id"]: e for e in msg.get("elements", [])}
                elif msg["op"] == "set":
                    elems[msg["id"]] = msg
                run = msg.get("run") if msg["op"] in ("snapshot", "run") else None
                if run and not run["busy"]:
                    native = run["native"]
                    break
            slider_id = next(e["id"] for e in elems.values() if e.get("kind") == "slider")
            ws.send(json.dumps({
                slider_id: 42,
                "__palier_event__": {
                    "v": 1,
                    "id": "ev-42",
                    "generation": native["generation"],
                    "base": native["revision"],
                },
            }))
            while True:
                msg = json.loads(ws.recv(timeout=10))
                if msg["op"] == "set":
                    elems[msg["id"]] = msg
                run = msg.get("run") if msg["op"] == "run" else None
                if run and not run["busy"]:
                    break
        m_live = json.loads(urllib.request.urlopen(f"http://127.0.0.1:{port}/metrics", timeout=5).read())
        assert m_live["table_cas_bytes"] > 100_000

        deadline = time.monotonic() + 6.0
        m_hib = m_live
        while time.monotonic() < deadline:
            m_hib = json.loads(urllib.request.urlopen(f"http://127.0.0.1:{port}/metrics", timeout=5).read())
            if m_hib["hibernated_sessions"] == 1 and m_hib["table_cas_bytes"] == 0:
                break
            time.sleep(0.1)
        assert m_hib["hibernated_sessions"] == 1
        assert m_hib["table_cas_bytes"] == 0
        assert m_hib["worker_loads"] == [0]
        assert 0 < m_hib["checkpoint_bytes"] < 1024

        with connect(f"ws://127.0.0.1:{port}/ws?sid={sid}") as ws2:
            hello2 = json.loads(ws2.recv(timeout=5))
            elems2 = {}
            restored = False
            while True:
                msg = json.loads(ws2.recv(timeout=10))
                if msg["op"] == "snapshot":
                    elems2 = {e["id"]: e for e in msg.get("elements", [])}
                elif msg["op"] == "set":
                    elems2[msg["id"]] = msg
                run = msg.get("run") if msg["op"] in ("snapshot", "run") else None
                if run and not run["busy"] and not run.get("recovering"):
                    restored = bool(run.get("restored"))
                    break
        val_after = next(e["props"]["value"] for e in elems2.values() if e.get("kind") == "metric")
        assert hello2["sid"] == sid
        assert restored is True
        assert val_after == "420"
    finally:
        proc.terminate()
        proc.wait(timeout=5)


def test_duckdb_ro_pool_idle_release_and_file_rotation(tmp_path, monkeypatch):
    duckdb = pytest.importorskip("duckdb")
    from palier.dataset import sql as psql
    from palier.ui.jobs import CancelToken, Context
    from palier.user import UserContext

    monkeypatch.setenv("PALIER_DUCKDB_IDLE_S", "0.25")
    db_path = tmp_path / "pool.duckdb"
    con = duckdb.connect(str(db_path))
    con.execute("CREATE TABLE items (id INTEGER, label VARCHAR)")
    con.execute("INSERT INTO items VALUES (1, 'a'), (2, 'b')")
    con.close()

    src = psql.duckdb("items", database=db_path)
    stmt = psql.Statement('SELECT count(*) AS c FROM "items"', ())

    async def read_count() -> int:
        tbl = await src.fetch(stmt, Context(user=UserContext(), cancel_token=CancelToken()))
        return int(tbl["c"][0].as_py())

    assert asyncio.run(read_count()) == 2
    assert str(db_path.resolve()) in psql._DUCKDB_POOL
    assert asyncio.run(read_count()) == 2
    # Wait past idle_s so the OS read-only lock is automatically released for external ETL writers.
    deadline = time.monotonic() + 3.0
    while str(db_path.resolve()) in psql._DUCKDB_POOL and time.monotonic() < deadline:
        time.sleep(0.05)
    assert str(db_path.resolve()) not in psql._DUCKDB_POOL

    writer = duckdb.connect(str(db_path))
    writer.execute("INSERT INTO items VALUES (3, 'c'), (4, 'd')")
    writer.close()

    monkeypatch.setenv("PALIER_DUCKDB_IDLE_S", "0")
    assert asyncio.run(read_count()) == 4
    assert str(db_path.resolve()) not in psql._DUCKDB_POOL


@requires_server
def test_direct_duckdb_remote_table_zero_spool_paging_and_export(tmp_path):
    duckdb = pytest.importorskip("duckdb")
    db_path = tmp_path / "orders.duckdb"
    con = duckdb.connect(str(db_path))
    con.execute(
        "CREATE TABLE orders AS "
        "SELECT i AS id, CASE WHEN i % 2 = 0 THEN 'even' ELSE 'odd' END AS parity, (i * 10) AS amount "
        "FROM range(5000) t(i)"
    )
    con.close()

    spool_dir = tmp_path / "spool"
    spool_dir.mkdir()
    app_py = tmp_path / "duck_app.py"
    app_py.write_text(
        f"import palier as p\n"
        f"src = p.data(p.sql.duckdb('orders', database={str(db_path)!r}))\n"
        f"p.table(src, remote=True, row_key='id', key='orders')\n",
        encoding="utf-8",
    )
    port = _free_port()
    proc = subprocess.Popen(
        [str(SERVER), "127.0.0.1", str(port), sys.executable, str(app_py)],
        # We replace the file immediately after export. An idle handle blocks this on Windows.
        env=_base_env(
            TMPDIR=str(spool_dir), TEMP=str(spool_dir), TMP=str(spool_dir), PALIER_DUCKDB_IDLE_S="0"
        ),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        _wait_ready(port, proc)
        with connect(f"ws://127.0.0.1:{port}/ws") as ws:
            sid = json.loads(ws.recv(timeout=5))["sid"]
            elems = {}
            while True:
                msg = json.loads(ws.recv(timeout=10))
                if msg["op"] == "snapshot":
                    elems = {e["id"]: e for e in msg.get("elements", [])}
                elif msg["op"] == "set":
                    elems[msg["id"]] = msg
                run = msg.get("run") if msg["op"] in ("snapshot", "run") else None
                if run and not run["busy"] and not (run.get("native") or {}).get("pending"):
                    break
            table_el = elems["k:orders"]
            assert table_el["kind"] == "dataframe"
            assert table_el["props"]["rows"] == 5000
            ref = table_el["props"]["ref"]

            # Zero Parquet spool files on disk for a file-backed base DuckDB table!
            assert not list(spool_dir.rglob("*.parquet"))

            page_url = f"http://127.0.0.1:{port}/table/{sid}/{ref}?offset=10&limit=5&sort=0&desc=1"
            page = json.loads(urllib.request.urlopen(page_url, timeout=5).read())
            assert page["total"] == 5000
            assert len(page["rows"]) == 5
            assert str(page["rows"][0][0]) == "4989"

            filtered_url = f"http://127.0.0.1:{port}/table/{sid}/{ref}?offset=0&limit=5&q=odd"
            filtered = json.loads(urllib.request.urlopen(filtered_url, timeout=5).read())
            assert filtered["total"] == 2500
            assert all(row[1] == "odd" for row in filtered["rows"])

            csv_url = f"http://127.0.0.1:{port}/table/{sid}/{ref}/export?format=csv&q=odd"
            csv_body = urllib.request.urlopen(csv_url, timeout=10).read().decode("utf-8")
            assert len(csv_body.strip().splitlines()) == 2501  # header + 2500 odd rows
            assert not list(spool_dir.rglob("*.parquet"))

            # Atomically replacing the DuckDB file fails closed with HTTP 410 (never mixes versions).
            tmp_db = tmp_path / "orders.new.duckdb"
            con2 = duckdb.connect(str(tmp_db))
            con2.execute("CREATE TABLE orders AS SELECT i AS id, 'even' AS parity, 1 AS amount FROM range(10) t(i)")
            con2.close()
            tmp_db.replace(db_path)
            with pytest.raises(urllib.error.HTTPError) as expired:
                urllib.request.urlopen(page_url, timeout=5)
            assert expired.value.code == 410
    finally:
        proc.terminate()
        proc.wait(timeout=5)


def test_resource_single_flight_sharing_isolation_and_inspect_warning(tmp_path, capsys):
    clear_resources()
    calls = 0
    closed: list[str] = []
    barrier = threading.Barrier(4)

    @p.resource(key="test-single-flight", close=lambda v: closed.append(v["tag"]))
    def build_shared():
        nonlocal calls
        time.sleep(0.05)
        calls += 1
        return {"tag": f"v{calls}"}

    results: list[dict] = []

    def worker():
        barrier.wait()
        results.append(build_shared())

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5)

    assert calls == 1
    assert len(results) == 4 and all(r is results[0] for r in results)
    build_shared.clear()
    assert closed == ["v1"]

    # Script-level @p.resource shares across distinct AppModule sessions and blocks session signals.
    app = tmp_path / "res_app.py"
    app.write_text(
        "import pyarrow as pa, palier as p\n"
        "@p.resource\n"
        "def shared_tbl():\n"
        "    return pa.table({'x': list(range(100))})\n"
        "t = shared_tbl()\n"
        "p.text(str(id(t)))\n",
        encoding="utf-8",
    )
    prog = Program.load(app)
    ids = []
    for _ in range(2):
        ops: list[dict] = []
        sess = ReactiveSession(prog, ops.append)
        sess.run()
        ids.append(next(op["props"]["body"] for op in ops if op.get("kind") == "text"))
        sess.close()
    assert ids[0] == ids[1]

    # Reading a session signal inside @p.resource factory must raise ReactiveError.
    bad_app = tmp_path / "bad_res.py"
    bad_app.write_text(
        "import palier as p\n"
        "s = p.state(1)\n"
        "@p.resource(key='bad-signal-read')\n"
        "def leak():\n"
        "    return s()\n"
        "leak()\n",
        encoding="utf-8",
    )
    bad_ops: list[dict] = []
    bad_sess = ReactiveSession(Program.load(bad_app), bad_ops.append)
    with pytest.raises(ReactiveError):
        # Verify direct factory call also rejects signal read cleanly.
        @p.resource(key="bad-signal-read-direct")
        def _direct():
            return p.state(1)

        _direct()
    bad_sess.run()
    assert any(op.get("kind") == "error" for op in bad_ops)
    bad_sess.close()

    # --inspect warns on unshared >16 MiB top-level table, silent when shared via @p.resource.
    big_app = tmp_path / "big.py"
    big_app.write_text(
        "import pyarrow as pa, palier as p\n"
        "big_df = pa.table({'x': pa.array(range(2_500_000), type=pa.int64())})\n"
        "p.text(str(big_df.num_rows))\n",
        encoding="utf-8",
    )
    capsys.readouterr()
    s_big = ReactiveSession(Program.load(big_app), lambda _: None, inspect=True)
    s_big.run()
    err = capsys.readouterr().err
    assert "palier inspect: top-level 'big_df' allocates" in err
    s_big.close()
    clear_resources()


def test_fast_table_ref_zero_copy_semantics():
    t1 = pa.table({"a": pa.array([1, 2, 3], type=pa.int64()), "b": ["x", "y", "z"]})
    t2 = pa.table({"a": pa.array([1, 2, 3], type=pa.int64()), "b": ["x", "y", "z"]})
    t3 = pa.table({"a": pa.array([1, 2, 4], type=pa.int64()), "b": ["x", "y", "z"]})
    r1, r2, r3 = fast_table_ref(t1), fast_table_ref(t2), fast_table_ref(t3)
    assert r1 is not None and r1 == r2 and r1 != r3
    # Non-zero slice offset falls back to None (canonical IPC hash).
    assert fast_table_ref(t1.slice(1, 2)) is None
    # Dictionary / nested falls back cleanly to None.
    nested = pa.table({"a": [[1, 2], [3]]})
    assert fast_table_ref(nested) is None
