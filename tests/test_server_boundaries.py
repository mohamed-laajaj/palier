"""Cross-language checks: real Python workers, server, WebSocket and HTTP."""

from __future__ import annotations

import csv
import io
import json
import os
import socket
import subprocess
import sys
import textwrap
import time
import urllib.parse
import urllib.request
from contextlib import contextmanager
from pathlib import Path

import pytest
from palier.cli import SERVER as SERVER_NAME
from pyarrow import ipc
from websockets.sync.client import connect

ROOT = Path(__file__).resolve().parents[1]
SERVER = Path(os.environ.get("PALIER_SERVER") or ROOT / "server/target/release" / SERVER_NAME).resolve()
pytestmark = pytest.mark.skipif(not SERVER.is_file(), reason="build palier-server first")


def _get(url):
    with urllib.request.urlopen(url, timeout=5) as response:
        return response.read()


def _wait_workers(url, count, exits=0):
    deadline = time.monotonic() + 10
    last = None
    while time.monotonic() < deadline:
        try:
            last = json.loads(_get(url + "/metrics"))
        except OSError:
            pass
        else:
            if last["ready_workers"] == count and last["worker_exits"] == exits:
                assert _get(url + "/ready") == b"ready"
                return
        time.sleep(0.03)
    pytest.fail(f"Expected {count} ready workers after {exits} exits; got {last}")


@contextmanager
def _app(tmp_path, source, workers=1, timeout=0, **overrides):
    script = tmp_path / "app.py"
    script.write_text(textwrap.dedent(source), encoding="utf-8")
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    url = f"http://127.0.0.1:{port}"
    env = {
        **os.environ,
        "PYTHONPATH": str(ROOT / "python"),
        "PALIER_WORKERS": str(workers),
        "PALIER_RUN_TIMEOUT_S": str(timeout),
        "PALIER_AUTH_MODE": "none",
        **overrides,
    }
    proc = subprocess.Popen(
        [str(SERVER), "127.0.0.1", str(port), sys.executable, str(script)],
        env=env, cwd=tmp_path,
    )
    try:
        _wait_workers(url, workers)
        yield url
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=8)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
                raise


def _send(ws, events):
    wire = ws.palier_view
    ws.send(json.dumps({**events, "__palier_event__": {
        "id": f"test-{wire['revision']}", "v": 1, "generation": wire["generation"], "base": wire["revision"],
    }}))


def _run(ws, events=None):
    if events is not None:
        _send(ws, events)
    elements = {}
    while True:
        msg = json.loads(ws.recv(timeout=10))
        if msg["op"] == "set":
            assert msg["kind"] != "error", msg
            elements[msg["id"]] = msg
        if msg["op"] == "run" and not msg["run"]["busy"]:
            ws.palier_view = msg["run"]["native"]
            return list(elements.values()), msg["run"]


def _text(ws, events=None):
    elements, _ = _run(ws, events)
    return next(e["props"]["body"] for e in elements if e["kind"] == "text")


def test_typed_filters_agree_across_page_csv_and_arrow(tmp_path):
    script = """
        from decimal import Decimal
        import palier as pal
        import pyarrow as pa
        pal.table(pa.table({
            "code": ["00123", "123", "00123.0"],
            "id": [9007199254740992, 9007199254740993, -9],
            "uid": pa.array([2**64 - 2, 2**64 - 1, 0], type=pa.uint64()),
            "amount": [Decimal("9007199254740992.01"), Decimal("9007199254740992.02"), Decimal("-1.32")],
            "dictionary": pa.array(["00123", "123", "00123.0"]).dictionary_encode(),
        }))
    """
    with _app(tmp_path, script) as url, connect(url.replace("http:", "ws:") + "/ws") as ws:
        sid = json.loads(ws.recv(timeout=5))["sid"]
        elements, _ = _run(ws)
        ref = next(e["props"]["ref"] for e in elements if e["kind"] == "dataframe")
        table = f"{url}/table/{sid}/{ref}"
        for expr, row in [
            ("0:=00123", 0),
            ("1:=9007199254740993", 1),
            ("2:=18446744073709551615", 1),
            ("3:>9007199254740992.01", 1),
            ("3:=9007199254740992.0100", 0),
            ("3:<-1.31", 2),
            ("4:=123", 1),
        ]:
            query = "?" + urllib.parse.urlencode({"filter": expr, "limit": 10})
            page = json.loads(_get(table + query))
            assert page["indices"] == [row], expr
            expected = ["00123", "123", "00123.0"][row]
            csv_rows = list(csv.reader(io.StringIO(_get(table + "/export" + query).decode())))
            assert [r[0] for r in csv_rows[1:]] == [expected]
            arrow = ipc.open_stream(_get(table + "/arrow" + query)).read_all()
            assert arrow["code"].to_pylist() == [expected]


def test_http_downloads_stream_a_sorted_view_across_chunk_boundaries(tmp_path):
    # One row past the 65,536-row IPC boundary after excluding id 0.
    script = """
        import palier as pal
        import pyarrow as pa
        pal.table(pa.table({"id": range(65538)}))
    """
    with _app(tmp_path, script) as url, connect(url.replace("http:", "ws:") + "/ws") as ws:
        sid = json.loads(ws.recv(timeout=5))["sid"]
        elements, _ = _run(ws)
        ref = next(e["props"]["ref"] for e in elements if e["kind"] == "dataframe")
        table = f"{url}/table/{sid}/{ref}"
        query = "?" + urllib.parse.urlencode({"sort": 0, "desc": "true", "filter": "0:>=1"})
        with urllib.request.urlopen(table + "/arrow" + query, timeout=5) as response:
            assert response.headers["Transfer-Encoding"] == "chunked"
            assert response.headers["X-Arrow-Rows"] == "65537"
            assert response.headers["X-Arrow-Morsels"] == "2"
            arrow = ipc.open_stream(response.read()).read_all()
        assert arrow["id"].num_chunks == 2
        assert arrow["id"].to_pylist() == list(range(65537, 0, -1))
        with urllib.request.urlopen(table + "/export" + query, timeout=5) as response:
            assert response.headers["Transfer-Encoding"] == "chunked"
            rows = csv.reader(io.TextIOWrapper(response, encoding="utf-8", newline=""))
            assert next(rows) == ["id"]
            assert [int(r[0]) for r in rows] == list(range(65537, 0, -1))


def test_worker_failure_is_local_and_replacement_can_serve(tmp_path):
    script = """
        import palier as pal
        import os
        @pal.command
        def stop():
            os._exit(17)
        pal.button("Stop this test interpreter", command=stop, key="stop")
        flag = pal.toggle("Flag", key="flag")
        pal.text(pal.derived(lambda: f"{os.getpid()}:{flag()}"))
    """
    with _app(tmp_path, script, workers=2) as url:
        ws_url = url.replace("http:", "ws:") + "/ws"
        with connect(ws_url) as a, connect(ws_url) as b:
            first, second = _text(a), _text(b)
            assert first != second
            _send(a, {"k:stop": True})
            _wait_workers(url, 2, exits=1)
            assert _text(b, {"k:flag": True}) == second.replace("False", "True")
            with connect(ws_url) as replacement:
                assert _text(replacement) not in (first, second)


def test_hard_timeout_before_first_checkpoint_is_terminal_not_a_restart_loop(tmp_path):
    source = """
        import time
        import palier as pal
        from pathlib import Path
        if not Path("attempts.txt").exists():
            with open("attempts.txt", "a") as out:
                out.write("x")
            time.sleep(120)
        pal.text("ready")
    """
    with _app(tmp_path, source, timeout=1, PALIER_CANCEL_GRACE_MS="100") as url:
        ws_url = url.replace("http:", "ws:") + "/ws"
        with connect(ws_url) as stuck:
            stopped = False
            while True:
                event = json.loads(stuck.recv(timeout=10))
                if event.get("kind") == "error" and event["id"] == "session-stopped":
                    stopped = True
                if event["op"] == "run" and not event["run"]["busy"]:
                    run = event["run"]
                    assert stopped and run["cancelled"] and run["forced"] and not run["restored"]
                    break
            with connect(ws_url) as fresh:
                assert _text(fresh) == "ready"
            assert (tmp_path / "attempts.txt").read_text() == "x"
            metrics = json.loads(_get(url + "/metrics"))
            assert metrics["forced_cancellations"] == 1
            assert metrics["restored_sessions"] == metrics["recovering_sessions"] == 0
