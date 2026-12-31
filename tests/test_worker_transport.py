"""Application code and its subprocesses must never read worker frames."""

import os
import subprocess
import sys
import time

import pytest
from palier.worker import HEADER, Pipe
from test_isolation import ROOT, _worker
from test_server_boundaries import SERVER, _app, _text, _wait_workers
from websockets.sync.client import connect

APP = """
    import os
    import subprocess
    import sys
    import palier as p

    name = p.state("", url="name")

    def read_tool(data=None):
        return subprocess.run(
            [sys.executable, "-c", "import os; os.write(1, os.read(0, 64))"],
            input=data, capture_output=True, check=True, timeout=5,
        ).stdout

    @p.view
    def page():
        if name() == "reader":
            if read_tool() or os.read(0, 1) or sys.__stdin__.buffer.read(1):
                raise AssertionError("unexpected data on standard input")
            try:
                input("application prompt: ")
            except EOFError:
                p.text("EOF")
        else:
            # A tool with its own explicit input must still work.
            p.text(read_tool(name().encode()).decode())
        print("mounted:" + name(), flush=True)
"""


@pytest.mark.parametrize("isolated", [False, True])
def test_app_stdin_is_eof_while_the_control_pipe_is_open(tmp_path, capfd, isolated):
    with _worker(tmp_path, APP, isolate=isolated) as client:
        client.send("open", "a", query={"name": ["reader"]})
        client.until(lambda op: op["op"] == "run" and op["busy"])
        client.send("open", "b", query={"name": ["sibling"]})
        # Leave the control pipe open. Neither reader may need its EOF to finish.
        for sid, expected in (("a", "EOF"), ("b", "sibling")):
            frames = client.done(sid)
            assert not any(op.get("kind") == "error" for op in frames), frames
            bodies = [op["props"]["body"] for op in frames if op.get("kind") == "text"]
            assert bodies == [expected]
        client.send("close", "a")
        client.send("close", "b")
    logs = capfd.readouterr().err
    assert "application prompt: " in logs
    assert "mounted:reader" in logs and "mounted:sibling" in logs


@pytest.mark.skipif(not SERVER.is_file(), reason="build palier-server first")
def test_timeout_worker_keeps_both_websocket_views(tmp_path, monkeypatch):
    monkeypatch.delenv("PALIER_ISOLATE_SESSIONS", raising=False)
    with _app(tmp_path, APP, timeout=10) as url:
        endpoint = url.replace("http:", "ws:") + "/ws?name="
        with (
            connect(endpoint + "reader") as reader,
            connect(endpoint + "sibling") as sibling,
        ):
            assert _text(sibling) == "sibling"
            assert _text(reader) == "EOF"
        _wait_workers(url, 1, exits=0)


LINGER = """
    from pathlib import Path
    import time
    import palier as p

    kind = p.state("", url="kind")

    @p.query
    def slow():
        Path("reading").touch()
        time.sleep(1.5)
        return 1

    @p.view
    def page():
        if kind() == "query":
            p.text(str(slow()))
        else:
            Path("computing").touch()
            time.sleep(0.9)  # cannot be cancelled: still running after control EOF
            p.text("late")
"""


def test_control_eof_with_a_running_session_leaves_clean_logs(tmp_path, capfd):
    with _worker(tmp_path, LINGER, isolate=False) as client:
        client.send("open", "a", query={"kind": ["query"]})
        client.send("open", "b", query={"kind": ["compute"]})
        for sid in ("a", "b"):
            client.until(lambda op: op["op"] == "run" and op["busy"], sid)
        deadline = time.monotonic() + 5
        while not all((tmp_path / marker).exists() for marker in ("reading", "computing")):
            assert time.monotonic() < deadline, "session did not start"
            time.sleep(0.01)
    logs = capfd.readouterr().err
    assert "Traceback" not in logs, logs


def test_control_eof_does_not_wait_for_a_peer_that_stopped_reading(tmp_path):
    app = tmp_path / "main.py"
    app.write_text(
        'import palier as p\np.text("x" * 4_000_000)\n',
        encoding="utf-8",
    )
    env = dict(
        os.environ,
        PYTHONPATH=str(ROOT / "python"),
        PALIER_ISOLATE_SESSIONS="0",
        PALIER_WORKER_HELLO="0",
    )
    with subprocess.Popen(
        [sys.executable, "-B", "-m", "palier.worker", str(app)],
        cwd=tmp_path,
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
    ) as process:
        Pipe(process.stdin).send({"type": "open", "sid": "a"})
        try:
            # Stop inside one frame larger than any pipe buffer. Its writer is then
            # certainly blocked; stopping between small frames would be a race.
            size = 0
            while size < 1_000_000:
                process.stdout.read(size)
                header = process.stdout.read(HEADER.size)
                assert len(header) == HEADER.size, "worker ended before the large frame"
                size, blob = HEADER.unpack(header)
                assert blob == 0
            process.stdin.close()
            assert process.wait(timeout=5) == 0
        finally:
            process.kill()


@pytest.mark.parametrize("isolated", [False, True])
def test_app_print_reaches_stderr_before_worker_exit(tmp_path, isolated):
    import json
    import select

    app = tmp_path / "main.py"
    app.write_text(
        'import palier as p\nprint("LIVE_STDOUT_LINE")\np.text("ready")\n',
        encoding="utf-8",
    )
    env = {k: v for k, v in os.environ.items() if k != "PYTHONUNBUFFERED"}
    env.update(
        PYTHONPATH=str(ROOT / "python"),
        PALIER_ISOLATE_SESSIONS="1" if isolated else "0",
        PALIER_WORKER_HELLO="0",
        PALIER_WATCH="0",
    )
    with subprocess.Popen(
        [sys.executable, "-B", "-m", "palier.worker", str(app)],
        cwd=tmp_path,
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    ) as proc:
        try:
            Pipe(proc.stdin).send({"type": "open", "sid": "s1"})
            frames = []
            while True:
                header = proc.stdout.read(HEADER.size)
                assert len(header) == HEADER.size
                jlen, blen = HEADER.unpack(header)
                payload = json.loads(proc.stdout.read(jlen).decode("utf-8"))
                if blen:
                    proc.stdout.read(blen)
                frames.append(payload)
                if payload.get("op") == "run" and payload.get("busy") is False:
                    break
            assert any(f.get("kind") == "text" and f["props"]["body"] == "ready" for f in frames)
            # Without closing stdin (worker still running), print() must arrive on stderr.
            # Use a reader thread rather than select.select(), which only accepts sockets on Windows.
            import threading

            captured: list[str] = []
            found = threading.Event()

            def _drain_stderr() -> None:
                assert proc.stderr is not None
                while chunk := os.read(proc.stderr.fileno(), 4096):
                    captured.append(chunk.decode("utf-8", "replace"))
                    if "LIVE_STDOUT_LINE" in "".join(captured):
                        found.set()

            reader = threading.Thread(target=_drain_stderr, daemon=True)
            reader.start()
            assert found.wait(timeout=2.0), "".join(captured)
            assert proc.poll() is None
            proc.stdin.close()
            assert proc.wait(timeout=5) == 0
            reader.join(timeout=2.0)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()
