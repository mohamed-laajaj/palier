"""Supervise restartable session processes without killing unrelated work."""

from __future__ import annotations

import atexit
import os
import queue
import signal
import subprocess
import sys
import tempfile
import threading
from collections import deque
from pathlib import Path

from .diagnostics import Journal
from .knobs import DEFAULT_CANCEL_GRACE_MS, MAX_CANCEL_GRACE_MS, env_bool, env_int
from .worker import Pipe, read_frame


class Supervisor:
    """One routing process. Child workers retain a live incremental Session across events."""

    def __init__(self, path: Path, pipe: Pipe):
        self.path, self.pipe = path, pipe
        self.checkpointing = env_bool("PALIER_WORKER_CHECKPOINT")
        self.grace = (
            env_int(
                "PALIER_CANCEL_GRACE_MS",
                default=DEFAULT_CANCEL_GRACE_MS,
                minimum=0,
                maximum=MAX_CANCEL_GRACE_MS,
            )
            / 1000
        )
        self.children: dict[str, _Child] = {}
        self._without_events: set[str] = set()
        self.journal = Journal()  # a child per visitor cannot tell that a failure repeats
        self.lock = threading.Lock()
        atexit.register(self.close)

    def invalidate(self, origin=None):
        with self.lock:
            targets = tuple(self.children.values())
        for child in targets:
            if child is not origin:
                child.send({"type": "invalidate", "sid": "*"})

    def handle(self, message: dict, blob: bytes = b"") -> None:
        kind, sid = message["type"], message["sid"]
        if kind == "invalidate":
            self.invalidate()
            return
        if kind == "open":
            with self.lock:
                if "restore" in message:
                    self._without_events.discard(sid)
                else:
                    self._without_events.add(sid)
                previous = self.children.pop(sid, None)
                opened = self.children[sid] = _Child(self, message)
            if previous:
                previous.close()
            opened.start()
            return
        with self.lock:
            if kind in ("events", "close"):
                self._without_events.discard(sid)
            child = self.children.pop(sid, None) if kind == "close" else self.children.get(sid)
            idle_stop = kind == "drain" and child is None and sid in self._without_events
        # A failed mount cannot have started a command. After even one
        # event, neither a missing child nor an idle view proves completion.
        if idle_stop:
            self.pipe.send({"op": "drained", "sid": sid})
        elif child:
            if kind == "close":
                child.close()
            else:
                child.send(message, blob)

    def close(self) -> None:
        with self.lock:
            children = tuple(self.children.values())
            self.children.clear()
            self._without_events.clear()
        for child in children:
            child.close()


def _terminate(proc: subprocess.Popen) -> None:
    if proc.poll() is None:
        try:
            if sys.platform != "win32" and os.name == "posix":
                # Only this session and its own descendants share this group.
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except PermissionError:
                    # Some hosts allow signalling a direct child only.
                    proc.kill()
            else:
                proc.kill()
        except ProcessLookupError:
            pass  # ok: process already exited


class _Outbox:
    """Bounded FIFO with independent seats for the four possible chat stops."""

    def __init__(self) -> None:
        self.available = threading.Condition()
        self.regular: deque[tuple[dict, bytes] | None] = deque()
        self.stops: dict[str, tuple[dict, bytes]] = {}

    def put_nowait(self, frame: tuple[dict, bytes] | None) -> None:
        with self.available:
            if frame and frame[0]["type"] == "chat_stop":
                key = frame[0]["conversation"]
                # clear() rotates conversation IDs. Prefer the latest requests
                # over stale runs queued while the child pipe was saturated.
                self.stops.pop(key, None)
                if len(self.stops) == 4:
                    del self.stops[next(iter(self.stops))]
                self.stops[key] = frame
            elif len(self.regular) < 256 or (
                len(self.regular) == 256 and frame and frame[0]["type"] == "drain"
            ):
                self.regular.append(frame)
            else:
                raise queue.Full
            self.available.notify()

    def get(self) -> tuple[dict, bytes] | None:
        with self.available:
            self.available.wait_for(lambda: self.stops or self.regular)
            if self.stops:
                return self.stops.pop(next(iter(self.stops)))
            return self.regular.popleft()

    def retire_stop(self, conversation: str) -> None:
        # A rotated ID must not take a priority seat from another live chat.
        with self.available:
            self.stops.pop(conversation, None)


class _Child:
    def __init__(self, supervisor: Supervisor, opening: dict):
        self.parent = supervisor
        self.sid = opening["sid"]
        self.opening = dict(opening)
        self.state = self.opening.pop("restore", None)
        if not supervisor.checkpointing:
            self.state = None
        self.proc: subprocess.Popen | None = None
        self.lock = threading.RLock()
        self.closed = self.busy = self.forced = False
        self.draining = False
        self.pending = False
        self.cancel: threading.Timer | None = None
        self.outbox: _Outbox | None = None

    def start(self) -> None:
        with self.lock:
            if self.closed:
                return
            env = dict(
                os.environ,
                PALIER_ISOLATED_CHILD="1",
                PALIER_WORKER_HELLO="0",
                PALIER_WORKER_CHECKPOINT="1" if self.parent.checkpointing else "0",
            )
            for secret_var in (
                "PALIER_JWT_SECRET",
                "PALIER_PROXY_SECRET",
                "PALIER_METRICS_TOKEN",
                "PALIER_JWKS_FILE",
            ):
                env.pop(secret_var, None)
            results = None
            try:
                # Own the child's result files outside the killable process.
                if directory := env.get("PALIER_RESULT_DIR"):
                    results = tempfile.TemporaryDirectory(
                        dir=directory, prefix="session-", ignore_cleanup_errors=True
                    )
                    env["PALIER_RESULT_DIR"] = results.name
                # A clean interpreter: never fork a live multithreaded worker.
                proc = subprocess.Popen(
                    [sys.executable, "-m", "palier.worker", str(self.parent.path), "--isolated-child"],
                    env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                    start_new_session=(os.name == "posix"),
                )
            except OSError:
                self._unavailable("Could not start the isolated session.")
                return
            self.proc = proc
            # Opening already owns a run, including interpreter startup,
            # source analysis and imports before the first stdout frame.
            self.busy = True
            # A stuck C call may prevent even the child's control loop from
            # reading. Keep pipe writes off the supervisor's routing thread.
            outbox = self.outbox = _Outbox()
            opening = self.opening
            if self.state is not None:
                opening = {**opening, "query": {}, "restore": self.state}
                self.state = None  # one recovery attempt, never a restart loop
            outbox.put_nowait((opening, b""))
            # The original URL and request correlation are never replayed.
            self.opening = {k: v for k, v in self.opening.items() if k not in ("query", "trace_id")}
            threading.Thread(target=self._write, args=(proc, outbox), daemon=True).start()
            threading.Thread(target=self._relay, args=(proc, outbox, results), daemon=True).start()

    @staticmethod
    def _write(proc, outbox) -> None:
        try:
            with proc.stdin:
                pipe = Pipe(proc.stdin)
                while (frame := outbox.get()) is not None:
                    pipe.send(*frame)
        except (OSError, ValueError):
            _terminate(proc)

    def send(self, message: dict, blob: bytes = b"") -> None:
        with self.lock:
            if self.closed or self.proc is None or self.outbox is None:
                return
            if message["type"] == "chat_stop":
                # Out-of-band: never arm the cancellation watchdog.
                self.outbox.put_nowait((message, blob))
                return
            if message["type"] == "events":
                self.busy = True
            if message["type"] == "drain":
                self.draining = True
            # A background native read is not a blocked script. Forward
            # cancellation without arming a process-killing run timeout.
            if message["type"] == "cancel" and not (self.pending and not self.busy):
                if self.cancel is not None or not self.busy:
                    return
                # A timer belongs to exactly one process AND one run. A late
                # callback cannot cancel a later run in a reused process.
                self.cancel = threading.Timer(self.parent.grace, self._deadline, args=(self.proc,))
                self.cancel.daemon = True
                self.cancel.start()
            try:
                self.outbox.put_nowait((message, blob))
            except queue.Full:
                # No unbounded queue behind a non-responsive script. Never
                # retry unacknowledged writes, clicks or form submissions.
                self.forced = True
                _terminate(self.proc)

    def _deadline(self, proc: subprocess.Popen) -> None:
        with self.lock:
            if (not self.closed and self.proc is proc and self.busy
                    and self.cancel is threading.current_thread()):
                self.forced = True
                _terminate(proc)

    def _settle(self) -> None:
        self.busy = False
        if self.cancel is not None:
            self.cancel.cancel()
            self.cancel = None

    def close(self) -> None:
        with self.lock:
            self.closed = True
            self.state = None
            self._settle()
            if self.proc is not None:
                _terminate(self.proc)

    def _relay(self, proc, outbox, results) -> None:
        staged = None
        rendering = False
        try:
            with proc.stdout:
                while (frame := read_frame(proc.stdout)) is not None:
                    op, blob = frame
                    if op["op"] == "invalidate":
                        self.parent.invalidate(self)
                    elif op["op"] == "app_error":
                        self.parent.journal.record(op["reference"], op["line"])
                    with self.lock:
                        if self.closed or self.proc is not proc:
                            return
                        if op["op"] == "checkpoint":
                            if not self.parent.checkpointing:
                                continue
                            staged = op["state"]
                        elif op["op"] == "chat" and op["params"]["op"] == "chat_clear":
                            outbox.retire_stop(op["params"]["conversation"])
                        elif op["op"] == "run":
                            if not op.get("rejected"):
                                self.pending = bool((op.get("native") or {}).get("pending"))
                            if op["busy"]:
                                rendering = True
                                staged = None
                                self.busy = True
                            elif op.get("rejected"):
                                if not rendering:
                                    self._settle()
                            else:
                                rendering = False
                                # A torn final frame must not advance crash recovery.
                                if not self.forced and not op.get("cancelled"):
                                    self.state = staged
                                staged = None
                                self._settle()
                                if self.forced:
                                    op.update(forced=True, cancelled=True)
                                    self.forced = False
                        self.parent.pipe.send(op, blob)
        except (OSError, ValueError):
            # deliberate: a hard stop can interrupt a frame.
            pass
        finally:
            _terminate(proc)
            proc.wait()
            if results is not None:
                results.cleanup()
            try:
                outbox.put_nowait(None)
            except queue.Full:
                pass  # ok: the writer will exit on its next write to the dead process
            with self.lock:
                if self.proc is proc:
                    self.proc = self.outbox = None
                    self._settle()
                    if not self.closed and not self.draining:
                        self.parent.pipe.send({"op": "reset", "sid": self.sid})
                        if self.state is not None:
                            self.start()
                        else:
                            self._unavailable("Session stopped before a recoverable run. Reload to try again.")

    def _unavailable(self, reason: str) -> None:
        with self.parent.lock:
            if self.parent.children.get(self.sid) is self:
                self.parent.children.pop(self.sid, None)
        self.parent.pipe.send({
            "op": "set", "sid": self.sid, "kind": "error", "id": "session-stopped",
            "parent": "main", "order": [0, 0], "props": {"body": reason}, "widget": False,
        })
        self.parent.pipe.send({
            "op": "run", "sid": self.sid, "busy": False, "cancelled": self.forced,
            "forced": self.forced, "restored": False, "ms": 0, "ran": 0, "visited": 0, "total": 0,
        })
