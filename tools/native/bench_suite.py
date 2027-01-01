"""Reproducible performance benchmark suite for Palier (run manually or on dedicated hardware)."""

from __future__ import annotations

import asyncio
import json
import os
import socket
import statistics
import subprocess
import sys
import tempfile
import time
import urllib.request
from contextlib import ExitStack
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SERVER = ROOT / "server/target/release" / ("palier-server.exe" if os.name == "nt" else "palier-server")


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _wait_ready(port: int, timeout: float = 15.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/ready", timeout=0.5) as resp:
                if resp.status == 200:
                    return
        except OSError:
            time.sleep(0.05)
    raise RuntimeError("server did not become ready")


def run_suite() -> dict[str, object]:
    import duckdb
    import pyarrow as pa
    from palier.dataset import sql as psql
    from palier.ui.jobs import CancelToken, Context
    from palier.ui.session import Program, ReactiveSession
    from palier.user import UserContext
    from pyarrow import ipc
    from websockets.sync.client import connect

    report: dict[str, object] = {}

    # 1. CLI cold import (zero pyarrow)
    cli_out = subprocess.check_output(
        [
            sys.executable,
            "-c",
            (
                "import json, sys, time; t0=time.perf_counter(); import palier.cli; "
                "dt=(time.perf_counter()-t0)*1000; "
                "print(json.dumps({'cli_import_ms': round(dt, 2), 'pyarrow_loaded': 'pyarrow' in sys.modules}))"
            ),
        ],
        env={**os.environ, "PYTHONPATH": str(ROOT / "python")},
        text=True,
    )
    report["cli"] = json.loads(cli_out)

    # 2. Vectorized Arrow histogram (500k rows)
    with tempfile.TemporaryDirectory() as td:
        arr = pa.array([(i * 2654435761 % 100000) / 100.0 for i in range(500_000)], type=pa.float64())
        tbl = pa.table({"x": arr})
        ipc_file = Path(td) / "data.arrow"
        with ipc.new_file(ipc_file, tbl.schema) as writer:
            writer.write_table(tbl)
        app = Path(td) / "hist.py"
        app.write_text(
            f"import pyarrow.ipc as ipc, palier as p\n"
            f"_TBL = ipc.open_file({str(ipc_file)!r}).read_all()\n"
            f"n = p.slider('N', 0, 10, 0, key='n')\n"
            f"d = p.derived(lambda: _TBL if n() >= 0 else _TBL)\n"
            f"p.histogram(d, x='x', bins=20)\n",
            encoding="utf-8",
        )
        ops: list[dict] = []
        sess = ReactiveSession(Program.load(app), ops.append)
        sess.run()
        sid = next(op["id"] for op in ops if op.get("kind") == "slider")
        counts = next(op["props"]["series"][0]["values"] for op in ops if op.get("kind") == "chart")
        times = []
        for k in range(1, 6):
            t0 = time.perf_counter()
            sess.update(sess.prepare({sid: k}))
            times.append((time.perf_counter() - t0) * 1000)
        sess.close()
        report["histogram_500k"] = {
            "median_ms": round(statistics.median(times), 2),
            "min_ms": round(min(times), 2),
            "total_count": sum(counts),
        }

    # 3. Reactive dict short-circuit (20 writes, 2 KPI buckets)
    with tempfile.TemporaryDirectory() as td:
        app = Path(td) / "eq.py"
        app.write_text(
            "import palier as p\n"
            "runs = [0]\n"
            "n = p.slider('N', 0, 30, 0, key='n')\n"
            "kpi = p.derived(lambda: {'bucket': n() // 10, 'ok': True})\n"
            "def leaf():\n"
            "    runs[0] += 1\n"
            "    return f\"{kpi()['bucket']}:{runs[0]}\"\n"
            "p.text(p.derived(leaf))\n",
            encoding="utf-8",
        )
        ops = []
        sess = ReactiveSession(Program.load(app), ops.append)
        sess.run()
        sid = next(op["id"] for op in ops if op.get("kind") == "slider")
        oid = next(op["id"] for op in ops if op.get("kind") == "text")
        for i in range(1, 20):
            sess.update(sess.prepare({sid: i}))
        last = [op["props"]["body"] for op in ops if op.get("id") == oid][-1]
        sess.close()
        report["reactive_dict_runs_for_20_writes_2_buckets"] = int(last.split(":")[1])

    # 4. DuckDB RO pooled cursors (10x 500k aggregation)
    with tempfile.TemporaryDirectory() as td:
        db_path = Path(td) / "bench.duckdb"
        con = duckdb.connect(str(db_path))
        con.execute("CREATE TABLE items AS SELECT i AS id, (i % 50) AS cat, (i * 1.5)::DOUBLE AS val FROM range(500000) t(i)")
        con.close()
        src = psql.duckdb("items", database=db_path)
        stmt = psql.Statement('SELECT cat, sum(val) AS s FROM "items" GROUP BY cat ORDER BY cat', ())

        async def bench_duck() -> list[float]:
            out = []
            for _ in range(10):
                t0 = time.perf_counter()
                await src.fetch(stmt, Context(user=UserContext(), cancel_token=CancelToken()))
                out.append((time.perf_counter() - t0) * 1000)
            return out

        dtimes = asyncio.run(bench_duck())
        psql.close_duckdb_pools(db_path)
        report["duckdb_ro_10x_500k"] = {
            "median_ms": round(statistics.median(dtimes), 2),
            "first_ms": round(dtimes[0], 2),
            "after_first_median_ms": round(statistics.median(dtimes[1:]), 2),
        }

    # 5. Live server: 30 concurrent sessions + 2-tier hibernation
    if SERVER.is_file():
        with tempfile.TemporaryDirectory() as td:
            app_py = Path(td) / "app.py"
            app_py.write_text(
                "import threading, palier as p\n"
                "n = p.slider('N', 1, 100, 10, key='n')\n"
                "p.metric('Threads', p.derived(lambda: threading.active_count()))\n"
                "p.metric('Double', p.derived(lambda: n() * 2))\n",
                encoding="utf-8",
            )
            port = _free_port()
            env = {k: v for k, v in os.environ.items() if not k.startswith("PALIER_")}
            env.update(PYTHONPATH=str(ROOT / "python"), PALIER_WORKERS="1", PALIER_AUTH_MODE="none", PALIER_WATCH="0")
            proc = subprocess.Popen(
                [str(SERVER), "127.0.0.1", str(port), sys.executable, str(app_py)],
                env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            try:
                _wait_ready(port)
                max_threads = 0
                latencies = []
                with ExitStack() as stack:
                    for _ in range(30):
                        t0 = time.perf_counter()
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
                        latencies.append((time.perf_counter() - t0) * 1000)
                        for e in elems.values():
                            if e.get("kind") == "metric" and e["props"].get("label") == "Threads":
                                max_threads = max(max_threads, int(e["props"]["value"].replace(",", "").replace("\u202f", "").strip()))
                report["concurrency_30_sessions"] = {
                    "worker_threads": max_threads,  # Python threading.active_count(), not process OS threads
                    "session_1_ms": round(latencies[0], 2),
                    "open_median_ms": round(statistics.median(latencies[1:]), 2),
                    "open_p95_ms": round(sorted(latencies[1:])[int(0.95 * (len(latencies) - 1))], 2),
                }
            finally:
                proc.terminate()
                proc.wait(timeout=5)

    return report


def main() -> int:
    print(json.dumps(run_suite(), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
