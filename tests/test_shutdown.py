"""Shutdown waits for admitted commands, not for another browser action."""

import os
import signal
import subprocess
import time

import pytest
from palier.worker import WATCH_EVERY
from test_isolation import _worker
from test_runtime_config import _cli_server, _recv_run
from test_server_boundaries import _run, _send
from websockets.exceptions import ConnectionClosed
from websockets.sync.client import connect

APP = """
import asyncio, time
from pathlib import Path
import palier as p

@p.command
{kind}def approve(ctx):
    with open("starts", "a") as out:
        print(ctx.intent_id, file=out)
    for _ in range(600):
        if Path("release").exists():
            break
        {wait}
    else:
        raise TimeoutError("test gate did not open")
    with open("receipts", "a") as out:
        print(ctx.intent_id, 75, file=out)

p.button("Approve", command=approve, key="approve")
"""


@pytest.mark.parametrize("isolated", [False, True])
def test_drain_follows_queued_commands_but_not_unrelated_reads(tmp_path, isolated):
    source = (
        APP.format(kind="async ", wait="await asyncio.sleep(0.01)")
        + """
@p.query
async def background():
    await asyncio.Event().wait()

p.text(background)
"""
    )
    with _worker(tmp_path, source, isolate=isolated) as client:
        client.send("open")
        view = client.done()[-1]["native"]
        event = {
            "id": "admitted",
            "v": 1,
            "base": view["revision"],
            "generation": view["generation"],
        }
        client.send("events", values={"k:approve": True, "__palier_event__": event})
        client.send("drain")
        assert client.done()[-1]["native"]["event"] == "admitted"
        (tmp_path / "release").touch()
        ops = client.until(lambda op: op["op"] == "drained")
        result = next(
            op["native"] for op in ops if op["op"] == "run" and not op["busy"]
        )
        assert result["background"] and result["pending"]
        assert (tmp_path / "receipts").read_text().splitlines() == ["admitted 75"]


@pytest.mark.skipif(os.name != "posix", reason="requires POSIX signal delivery")
@pytest.mark.parametrize("isolated", [False, True])
@pytest.mark.parametrize("asynchronous", [False, True])
@pytest.mark.parametrize("finish", [True, False], ids=["completed", "unknown"])
def test_shutdown_does_not_replay_or_assume_an_outcome(
    tmp_path, isolated, asynchronous, finish
):
    _check_shutdown(tmp_path, isolated, asynchronous, finish, edit=False)


@pytest.mark.skipif(os.name != "posix", reason="requires POSIX signal delivery")
@pytest.mark.parametrize("isolated", [False, True])
def test_watch_does_not_reload_during_drain(tmp_path, isolated):
    _check_shutdown(tmp_path, isolated, asynchronous=True, finish=True, edit=True)


def _check_shutdown(tmp_path, isolated, asynchronous, finish, edit):
    app = APP.format(
        kind="async " if asynchronous else "",
        wait="await asyncio.sleep(.01)" if asynchronous else "time.sleep(.01)",
    )
    env = {
        "PALIER_ISOLATE_SESSIONS": str(int(isolated)),
        "PALIER_CANCEL_GRACE_MS": "0",
        "PALIER_SHUTDOWN_GRACE_S": "4" if finish else "1",
        "PALIER_WATCH": str(int(edit)),
    }
    with _cli_server(tmp_path, app, env_overrides=env) as (proc, url, ready):
        assert ready
        with connect(url.replace("http:", "ws:") + "/ws") as ws:
            _run(ws)
            intent = f"test-{ws.palier_view['revision']}"
            _send(ws, {"k:approve": True})
            if asynchronous:
                # The foreground view is already idle; the write is not.
                ops, _ = _run(ws)
                assert any(op["props"].get("pending") for op in ops)
            starts = tmp_path / "starts"
            deadline = time.monotonic() + 5
            while not starts.exists() or not starts.stat().st_size:
                assert time.monotonic() < deadline, "command did not start"
                time.sleep(0.01)
            stopping = time.monotonic()
            proc.send_signal(signal.SIGINT if asynchronous else signal.SIGTERM)
            # Only let the command finish once the server has stopped admission.
            with pytest.raises(ConnectionClosed):
                while True:
                    ws.recv(timeout=3)
            if edit:
                # A deployment during the drain must not replace the live screen.
                (tmp_path / "app.py").write_text(app + "\n# edit\n")
                with pytest.raises(subprocess.TimeoutExpired):
                    proc.wait(timeout=WATCH_EVERY * 2)
            if finish:
                (tmp_path / "release").touch()
            assert proc.wait(timeout=6) == 0
        assert starts.read_text().splitlines() == [intent]
        receipts = tmp_path / "receipts"
        if finish:
            assert receipts.read_text().splitlines() == [f"{intent} 75"]
        else:
            assert time.monotonic() - stopping >= 0.9
            assert not receipts.exists()
        assert ("outcomes unknown" in proc.stderr.read().lower()) is not finish


@pytest.mark.skipif(os.name != "posix", reason="requires POSIX signal delivery")
@pytest.mark.parametrize("submitted", [False, True])
def test_stopped_session_is_idle_only_if_no_event_was_sent(tmp_path, submitted):
    source = "import os\nos._exit(3)\n"
    if submitted:
        source = "import os\n" + APP.format(kind="", wait="os._exit(3)")
    env = {
        "PALIER_ISOLATE_SESSIONS": "1",
        "PALIER_WORKER_CHECKPOINT": "0",
        "PALIER_SHUTDOWN_GRACE_S": "1",
    }
    with _cli_server(tmp_path, source, env_overrides=env) as (proc, url, ready):
        assert ready
        with connect(url.replace("http:", "ws:") + "/ws") as ws:
            if submitted:
                _run(ws)
                _send(ws, {"k:approve": True})
            events, _ = _recv_run(ws)
            assert any(op["id"] == "session-stopped" for op in events)
            proc.terminate()
            assert proc.wait(timeout=4) == 0
        assert (tmp_path / "starts").exists() is submitted
        assert ("outcomes unknown" in proc.stderr.read().lower()) is submitted
