"""Application code and its subprocesses must never read worker frames."""

import pytest
from test_isolation import _worker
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
