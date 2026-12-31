from __future__ import annotations

import os
import queue
import subprocess
import sys
import textwrap
import threading
import time
from contextlib import contextmanager
from pathlib import Path

import pytest
from palier.worker import Pipe, _isolate_sessions, read_frame

ROOT = Path(__file__).resolve().parents[1]


def test_isolation_policy(monkeypatch):
    monkeypatch.delenv("PALIER_ISOLATED_CHILD", raising=False)
    monkeypatch.delenv("PALIER_ISOLATE_SESSIONS", raising=False)
    monkeypatch.setenv("PALIER_RUN_TIMEOUT_S", "0")
    assert not _isolate_sessions()
    monkeypatch.setenv("PALIER_RUN_TIMEOUT_S", "3")
    assert _isolate_sessions()
    # Conflicting top-level policy must fail rather than silently disabling isolation.
    monkeypatch.setenv("PALIER_ISOLATE_SESSIONS", "0")
    with pytest.raises(ValueError, match="conflicting configuration"):
        _isolate_sessions()
    # Supervised isolated children rely on the internal anti-recursion marker,
    # never on disabling top-level timeout/isolation conflict validation.
    monkeypatch.setenv("PALIER_ISOLATED_CHILD", "1")
    assert not _isolate_sessions()
    monkeypatch.delenv("PALIER_ISOLATED_CHILD", raising=False)
    monkeypatch.setenv("PALIER_ISOLATE_SESSIONS", "1")
    assert _isolate_sessions()
    monkeypatch.setenv("PALIER_RUN_TIMEOUT_S", "0")
    monkeypatch.setenv("PALIER_ISOLATE_SESSIONS", "0")
    assert not _isolate_sessions()
    monkeypatch.setenv("PALIER_ISOLATE_SESSIONS", "enabled")
    with pytest.raises(ValueError, match="PALIER_ISOLATE_SESSIONS"):
        _isolate_sessions()


class Client:
    def __init__(self, process):
        self.pipe = Pipe(process.stdin)
        self.frames = queue.Queue()
        self.pending = []

        def read():
            while (frame := read_frame(process.stdout)) is not None:
                self.frames.put(frame[0])

        threading.Thread(target=read, daemon=True).start()

    def send(self, kind, sid="a", **fields):
        self.pipe.send({"type": kind, "sid": sid, **fields})

    def until(self, condition, sid="a"):
        deadline = time.monotonic() + 15
        result = []
        while time.monotonic() < deadline:
            for i, op in enumerate(self.pending):
                if op["sid"] == sid:
                    self.pending.pop(i)
                    break
            else:
                op = self.frames.get(timeout=max(deadline - time.monotonic(), .01))
                if op["sid"] != sid:
                    self.pending.append(op)
                    continue
            result.append(op)
            if condition(op):
                return result
        pytest.fail(f"worker did not complete: {result}")

    def done(self, sid="a"):
        return self.until(lambda m: m["op"] == "run" and not m["busy"], sid)

@contextmanager
def _worker(tmp_path, source, isolate=True, grace=150, checkpoints=True):
    app = tmp_path / "main.py"
    app.write_text(textwrap.dedent(source), encoding="utf-8")
    env = dict(os.environ, PYTHONPATH=str(ROOT / "python"),
               PALIER_WORKER_HELLO="0", PALIER_WORKER_CHECKPOINT=str(int(checkpoints)),
               PALIER_CANCEL_GRACE_MS=str(grace), PALIER_ISOLATE_SESSIONS=str(int(isolate)))
    with subprocess.Popen([sys.executable, "-B", "-m", "palier.worker", str(app)],
                          cwd=tmp_path, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as process:
        try:
            yield Client(process)
        finally:
            process.stdin.close()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
    assert process.returncode == 0, "worker did not exit cleanly on control EOF"


def test_cancel_before_first_busy_frame(tmp_path):
    with _worker(tmp_path, "import threading\nthreading.Event().wait(45)", grace=100) as client:
        client.send("open")
        client.send("cancel")
        done = client.done()[-1]
        assert done["cancelled"] and not done["restored"]


def test_isolated_worker_respects_checkpoint_opt_out(tmp_path):
    with _worker(tmp_path, 'import os, palier as p\np.text(os.environ["PALIER_WORKER_CHECKPOINT"])',
                 checkpoints=False) as client:
        client.send("open")
        frames = client.done()
        assert not any(m["op"] == "checkpoint" for m in frames)
        assert [m["props"]["body"] for m in frames if m.get("kind") == "text"] == ["0"]
