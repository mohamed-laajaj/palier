"""Resource limit scopes: per-process spool lifecycle and local vs. remote exports."""

from __future__ import annotations

import asyncio
import gc
import json
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
from contextlib import ExitStack

import pyarrow as pa
import pytest
from palier.ui.jobs import CancelToken, Context
from palier.ui.remote_duckdb import DuckDBResult
from palier.ui.spool import Spool
from palier.user import UserContext
from test_server_boundaries import SERVER, _app, _get, _run
from websockets.sync.client import connect

pytest.importorskip("duckdb")
requires_server = pytest.mark.skipif(not SERVER.is_file(), reason="build palier-server first")


def _make_result(pool: Spool, values) -> DuckDBResult:
    table = pa.table({"id": list(values)})
    ctx = Context(UserContext(), CancelToken())
    return DuckDBResult(
        table.schema, table.to_batches(max_chunksize=1024), None, ctx, spool=pool
    )


def _settle_table(ws, key: str = "k:data") -> tuple[str, str, str | None]:
    sid = json.loads(ws.recv(timeout=5))["sid"]
    elems = {}
    while True:
        msg = json.loads(ws.recv(timeout=10))
        op = msg["op"]
        if op == "snapshot":
            elems = {e["id"]: e for e in msg.get("elements", [])}
        elif op == "set":
            elems[msg["id"]] = msg
        run = msg.get("run") if op in ("snapshot", "run") else None
        if run and not run["busy"] and not (run.get("native") or {}).get("pending"):
            elem = elems[key]
            return sid, elem["kind"], elem.get("props", {}).get("ref")


def _wait_until(predicate, *, timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            if predicate():
                return
        except OSError:
            pass
        time.sleep(0.05)
    assert predicate()


def test_spool_dedup_expiry_and_last_reader_cleanup(tmp_path, monkeypatch):
    monkeypatch.setenv("PALIER_RESULT_DIR", str(tmp_path))
    monkeypatch.delenv("PALIER_RESULT_MAX_BYTES", raising=False)
    pool = Spool()

    # Identical bytes share one file without double-counting the budget.
    first = _make_result(pool, range(500))
    size = pool.used
    second = _make_result(pool, range(500))
    assert size > 0
    assert first.base.path == second.base.path
    assert pool.used == size
    first._dispose()
    assert pool.used == size
    second._dispose()
    gc.collect()
    assert pool.used == 0 and not list(tmp_path.rglob("*.parquet"))

    async def verify_expiry() -> None:
        # Expiration without an active reader releases the file and reservation.
        idle = _make_result(pool, range(200))
        idle.activate(ttl=0.05, target=1 << 20)
        assert pool.used > 0
        await asyncio.sleep(0.15)
        gc.collect()
        assert idle.expired and idle._disposed
        assert pool.used == 0 and not list(tmp_path.rglob("*.parquet"))

        # Expiration while a reader holds a lease lets that reader finish, blocks new leases,
        # and frees disk and reservation as soon as the last reader releases.
        leased = _make_result(pool, range(200))
        leased.activate(ttl=0.05, target=1 << 20)
        leased_size = pool.used
        assert leased.acquire()
        await asyncio.sleep(0.15)
        assert leased.expired and not leased.acquire()
        assert not leased._disposed and pool.used == leased_size
        assert leased.base.read(0, 1)["id"].to_pylist() == [0]
        leased.release()
        await asyncio.sleep(0.05)
        gc.collect()
        assert leased._disposed and pool.used == 0 and not list(tmp_path.rglob("*.parquet"))

    asyncio.run(verify_expiry())


@requires_server
def test_spool_budget_shared_worker_vs_isolated_sessions_and_child_cleanup(tmp_path):
    script = """
        from pathlib import Path
        import palier as p
        n = int(Path("value.txt").read_text().strip())
        src = p.sql.duckdb(database=":memory:")
        q = p.sql.query(src, f"SELECT i AS id, (i * 7 + {n}) AS val FROM range(100) t(i)")
        p.table(q, remote=True, row_key="id", key="data")
    """

    def parquet_sizes(root):
        return sorted(p.stat().st_size for p in root.rglob("*.parquet") if p.is_file())

    def subdir(name):
        path = tmp_path / name
        path.mkdir()
        return path

    # Calibrate the exact size of one synthetic Parquet spool file.
    cal_dir, cal_app = subdir("cal"), subdir("cal_app")
    (cal_app / "value.txt").write_text("1", encoding="utf-8")
    with (
        _app(
            cal_app,
            script,
            TMPDIR=str(cal_dir),
            TEMP=str(cal_dir),
            TMP=str(cal_dir),
            PALIER_ISOLATE_SESSIONS="0",
            PALIER_WATCH="0",
        ) as url,
        connect(url.replace("http:", "ws:") + "/ws") as ws,
    ):
        _, kind, _ = _settle_table(ws)
        assert kind == "dataframe"
        sizes = parquet_sizes(cal_dir)
        assert len(sizes) == 1
        single_bytes = sizes[0]

    budget = int(single_bytes * 1.35)

    # Shared worker: one Python process enforces one budget across all sessions.
    shared_dir, shared_app = subdir("shared"), subdir("shared_app")
    (shared_app / "value.txt").write_text("1", encoding="utf-8")
    with _app(
        shared_app,
        script,
        workers=1,
        TMPDIR=str(shared_dir),
        TEMP=str(shared_dir),
        TMP=str(shared_dir),
        PALIER_ISOLATE_SESSIONS="0",
        PALIER_RESULT_MAX_BYTES=str(budget),
        PALIER_SESSION_TTL_S="1",
        PALIER_WATCH="0",
    ) as url:
        ws_url = url.replace("http:", "ws:") + "/ws"
        with connect(ws_url) as ws1:
            _, kind1, _ = _settle_table(ws1)
            assert kind1 == "dataframe"
            assert sum(parquet_sizes(shared_dir)) == single_bytes
            (shared_app / "value.txt").write_text("2", encoding="utf-8")
            with connect(ws_url) as ws2:
                _, kind2, _ = _settle_table(ws2)
                assert kind2 == "error"
                assert sum(parquet_sizes(shared_dir)) == single_bytes <= budget
        _wait_until(lambda: not parquet_sizes(shared_dir))

    # Isolated sessions: each live child interpreter has its own budget, and
    # child shutdown removes its temporary session-* directory cleanly.
    iso_dir, iso_app = subdir("isolated"), subdir("isolated_app")
    (iso_app / "value.txt").write_text("1", encoding="utf-8")
    with _app(
        iso_app,
        script,
        workers=1,
        TMPDIR=str(iso_dir),
        TEMP=str(iso_dir),
        TMP=str(iso_dir),
        PALIER_ISOLATE_SESSIONS="1",
        PALIER_RESULT_MAX_BYTES=str(budget),
        PALIER_SESSION_TTL_S="1",
        PALIER_WATCH="0",
    ) as url:
        ws_url = url.replace("http:", "ws:") + "/ws"
        with connect(ws_url) as ws1:
            _, kind1, _ = _settle_table(ws1)
            assert kind1 == "dataframe"
            (iso_app / "value.txt").write_text("2", encoding="utf-8")
            with connect(ws_url) as ws2:
                _, kind2, _ = _settle_table(ws2)
                assert kind2 == "dataframe"
                sizes = parquet_sizes(iso_dir)
                assert len(sizes) == 2 and sum(sizes) > budget
        _wait_until(lambda: not parquet_sizes(iso_dir) and not list(iso_dir.rglob("session-*")))


@requires_server
def test_local_export_rate_limit_and_remote_export_permits_are_separate(tmp_path):
    # Local materialized exports bypass remote export permits, but honor PALIER_RATE_LIMIT_RPS.
    local_script = """
        import palier as p
        import pyarrow as pa
        p.table(pa.table({"id": range(20)}))
    """
    local_app = tmp_path / "local_app"
    local_app.mkdir()
    with (
        _app(local_app, local_script, PALIER_RATE_LIMIT_RPS="1", PALIER_WATCH="0") as url,
        connect(url.replace("http:", "ws:") + "/ws") as ws,
    ):
        sid = json.loads(ws.recv(timeout=5))["sid"]
        elements, _ = _run(ws)
        ref = next(e["props"]["ref"] for e in elements if e["kind"] == "dataframe")
        export_url = f"{url}/table/{sid}/{ref}/export?format=csv"
        for _ in range(10):
            with urllib.request.urlopen(export_url, timeout=5) as resp:
                assert resp.status == 200
                resp.read()
        assert json.loads(_get(url + "/metrics"))["active_remote_exports"] == 0
        with pytest.raises(urllib.error.HTTPError) as exc:
            urllib.request.urlopen(export_url, timeout=5)
        assert exc.value.code == 429
        assert int(exc.value.headers.get("Retry-After", "0")) >= 1

    # Remote paged exports enforce 2 per session and 4 per instance, then release on close.
    remote_script = """
        import palier as p
        src = p.sql.duckdb(database=":memory:")
        q = p.sql.query(
            src,
            "SELECT i AS id, repeat('x', 80) AS pad FROM range(120000) t(i)",
        )
        p.table(q, remote=True, row_key="id", key="data")
    """
    remote_app = tmp_path / "remote_app"
    remote_app.mkdir()
    with _app(
        remote_app,
        remote_script,
        PALIER_RATE_LIMIT_RPS="0",
        PALIER_EXPORT_IDLE_MS="1500",
        PALIER_WATCH="0",
    ) as url:
        parsed = urllib.parse.urlsplit(url)
        ws_url = url.replace("http:", "ws:") + "/ws"
        with connect(ws_url) as ws1, connect(ws_url) as ws2:
            sid1, kind1, ref1 = _settle_table(ws1)
            sid2, kind2, ref2 = _settle_table(ws2)
            assert kind1 == "dataframe" and kind2 == "dataframe"
            with ExitStack() as stack:
                def stalled(sid: str, ref: str) -> int:
                    sock = stack.enter_context(socket.socket())
                    sock.settimeout(8.0)
                    sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
                    sock.connect((parsed.hostname, parsed.port))
                    req = f"GET /table/{sid}/{ref}/export?format=csv HTTP/1.1\r\nHost: {parsed.netloc}\r\n\r\n"
                    sock.sendall(req.encode())
                    head = sock.recv(512).decode("latin-1", "replace")
                    return int(head.split("\r\n", 1)[0].split(" ", 2)[1])

                assert [stalled(sid1, ref1) for _ in range(3)] == [200, 200, 429]
                assert [stalled(sid2, ref2) for _ in range(3)] == [200, 200, 429]
                assert json.loads(_get(url + "/metrics"))["active_remote_exports"] == 4
        _wait_until(lambda: json.loads(_get(url + "/metrics"))["active_remote_exports"] == 0)
