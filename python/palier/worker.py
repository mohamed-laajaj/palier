"""Worker protocol: sharded actor thread pool per worker, or one supervised process in isolated mode."""

from __future__ import annotations

import contextvars
import hashlib
import importlib
import importlib.machinery
import json
import os
import queue
import signal
import struct
import sys
import threading
import time
import uuid
from pathlib import Path
from types import CodeType
from typing import Any, BinaryIO
from weakref import WeakSet

from .config import load_project
from .dataset.parquet import source_revision as _file_revision
from .diagnostics import Journal, claim, observing, report, without_frames
from .errors import PalierError
from .knobs import env_bool, env_int, env_str, resolve_isolation, validate_worker_env
from .reactive.identity import APP_MODULE_PREFIX
from .ui.jobs import WorkerLoop
from .ui.session import Program, ReactiveSession
from .user import UserContext
from .wire import _clean_utf8, _plain

_PALIER_PKG_DIR = Path(__file__).parent.resolve()
HEADER = struct.Struct(">II")
MAX_FRAME = 1 << 30  # matches server/src/frames.rs MAX_FRAME (1 GiB)
WATCH_EVERY = 0.4  # seconds


class Pipe:
    """Writes frames to the server. Shared by all session threads."""

    def __init__(self, out: BinaryIO):
        self._out, self._lock = out, threading.Lock()

    def send(self, message: dict, blob: bytes = b"") -> int:
        if len(blob) > MAX_FRAME:
            raise PalierError(
                f"Output payload ({len(blob) // (1024 * 1024)} MiB) exceeds the 1 GiB server frame limit."
            )
        try:
            data = json.dumps(message, default=_plain, allow_nan=False, ensure_ascii=False).encode("utf-8")
        except UnicodeEncodeError:
            data = json.dumps(_clean_utf8(message), default=_plain, allow_nan=False, ensure_ascii=False).encode("utf-8")
        if len(data) > MAX_FRAME:
            raise PalierError(
                f"Serialized UI frame ({len(data) // (1024 * 1024)} MiB) exceeds the 1 GiB server frame limit."
            )
        view = memoryview(blob)
        with self._lock:
            self._out.write(HEADER.pack(len(data), len(view)) + data)
            chunk = 4 << 20
            for off in range(0, len(view), chunk):
                self._out.write(view[off : off + chunk])
            self._out.flush()
        return HEADER.size + len(data) + len(view)


class _ActorShard:
    """One reusable OS thread executing pinned session actors in strict FIFO slices."""

    def __init__(self, index: int) -> None:
        self.index = index
        self._ready: queue.SimpleQueue[Runner | None] = queue.SimpleQueue()
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self.load = 0

    def submit(self, runner: Runner) -> None:
        if self._thread is None:
            with self._lock:
                if self._thread is None:
                    thread = threading.Thread(
                        target=self._loop,
                        daemon=True,
                        name=f"palier-runner-{self.index}",
                    )
                    self._thread = thread
                    thread.start()
        runner._queued_at = time.monotonic()
        self._ready.put(runner)

    def _loop(self) -> None:
        while True:
            runner = self._ready.get()
            if runner is None:
                return
            try:
                runner._context.run(runner._step)
            finally:
                # A blocked get() must not keep the previous actor's context alive.
                del runner


class _ActorPool:
    """Bounded set of sharded OS threads preserving single-thread affinity per session.

    Pinning each session to one reusable shard thread guarantees:
    1. Runtime._check_thread() and thread-affine libraries (sqlite3, contextvars)
       always observe the exact same OS thread for a session's entire lifetime.
    2. Graph threads are bounded. Driver threads and native pools are separate.
    """

    def __init__(self, size: int) -> None:
        self._shards = [_ActorShard(i) for i in range(max(1, size))]
        self._lock = threading.Lock()
        self._next = 0

    def assign(self) -> _ActorShard:
        with self._lock:
            n = len(self._shards)
            start = self._next % n
            self._next += 1
            chosen = min(
                (self._shards[(start + offset) % n] for offset in range(n)),
                key=lambda s: s.load,
            )
            chosen.load += 1
            return chosen

    def release(self, shard: _ActorShard) -> None:
        with self._lock:
            shard.load = max(0, shard.load - 1)


def _default_runner_threads() -> int:
    if env_bool("PALIER_ISOLATED_CHILD"):
        return 1
    configured = env_int("PALIER_RUNNER_THREADS", default=0, minimum=0, maximum=64)
    if configured > 0:
        return configured
    return min(16, max(4, os.cpu_count() or 4))


def _event_id(stamp: Any) -> str | None:
    ident = stamp.get("id") if isinstance(stamp, dict) else None
    return ident if isinstance(ident, str) and 1 <= len(ident) <= 96 else None


class Runner:
    """Actor owning one session, pinned to a single reusable shard thread."""

    _SLICE_LIMIT = 4
    _SLICE_SECONDS = 0.008

    def __init__(
        self,
        sid: str,
        program: Program,
        pipe: Pipe,
        user: UserContext | None = None,
        on_watch_file=None,
        telemetry_log: str = "",
        trace_id: str | None = None,
        on_exit=None,
        restore=None,
        query=None,
        journal: Journal | None = None,
        stopping: threading.Event | None = None,
        pool: _ActorPool | None = None,
    ):
        self.sid, self.pipe = sid, pipe
        self._on_exit = on_exit
        self._closed = threading.Event()
        self._stopping = stopping or threading.Event()
        self._telemetry_log = telemetry_log
        self.trace_id: str | None = trace_id
        self.inbox: queue.Queue = queue.Queue(maxsize=512)
        self._journal = journal
        self._pool = pool if pool is not None else _ActorPool(1)
        self._shard = self._pool.assign()
        self._context = contextvars.Context()
        self._queued_at = time.monotonic()
        self._wait_us = 0
        self._state_lock = threading.Lock()
        self._started = False
        self._scheduled = False
        self._mounted = False
        self._finalized = False
        self._draining = False
        self._done = threading.Event()
        # Loopback alone does not prove development: a proxy can sit in front.
        self._inspect = env_bool("PALIER_INSPECT")
        self.session = ReactiveSession(
            program, self._emit, user=user, on_watch_file=on_watch_file,
            wake=self._wake, inspect=self._inspect, restore=restore, query=query,
        )
        # Rust reserves a fresh pipe identity on restore. Isolated children
        # can also be restarted in-place by the supervisor.
        self.generation = (
            sid.partition(":")[2] if not env_bool("PALIER_ISOLATED_CHILD") else ""
        ) or uuid.uuid4().hex
        self.revision = 0
        self._restoring = restore is not None
        self._background = False
        self._input_floor = 0
        self._event_id: str | None = None
        from .ui.remote import RemoteReads
        self.reads = RemoteReads(self._emit, self._observe)

    def start(self) -> None:
        with self._state_lock:
            self._started = True
        self._schedule()

    def join(self, timeout: float | None = None) -> None:
        self._done.wait(timeout)

    def is_alive(self) -> bool:
        return not self._done.is_set()

    def _schedule(self) -> None:
        with self._state_lock:
            if not self._started or self._finalized or self._scheduled:
                return
            self._scheduled = True
        self._shard.submit(self)

    def _has_pending_work(self) -> bool:
        return not self.inbox.empty() or (self.session.ready and not self._closed.is_set())

    def _wake(self) -> None:
        self.enqueue("ready", None)

    def _emit(self, op: dict) -> int:
        blob = op.get("blob") or b""
        return self.pipe.send({**{k: v for k, v in op.items() if k != "blob"}, "sid": self.sid}, blob)

    def _observe(self, error: BaseException, element: str = "") -> None:
        """Once per failure, whatever the number of elements that show it."""
        failure = claim(error)
        if failure is None:
            return
        if self._journal is not None:
            self._journal.record(**failure.record)
        if failure.detail:
            print(failure.detail, end="", file=sys.stderr, flush=True)
        # The server only counts it. The supervisor of isolated sessions also
        # writes the line, so that one failure does not fill the journal per visitor.
        self._emit({"op": "app_error", **failure.record})

    def enqueue(self, kind: str, payload: Any) -> bool:
        """Bound queued work. Never merge intents with different revisions."""
        accepted = False
        with self.inbox.mutex:
            q = self.inbox.queue
            cap = self.inbox.maxsize
            # One shutdown fence per session, always behind admitted events.
            if cap <= 0 or len(q) < cap or (len(q) == cap and kind == "drain"):
                q.append((kind, payload))
                self.inbox.unfinished_tasks += 1
                self.inbox.not_empty.notify()
                accepted = True
            elif kind == "resume" and payload is None and any(k in ("resume", "events") for k, _ in q):
                accepted = True
            else:
                # Shed a redundant 'resume' slot to make room while keeping all discrete actions intact.
                for idx, (k, _v) in enumerate(q):
                    if k == "resume" and _v is None:
                        del q[idx]
                        q.append((kind, payload))
                        self.inbox.not_empty.notify()
                        accepted = True
                        break
        if accepted:
            self._schedule()
        return accepted

    def _decode_events(self, payload: Any) -> dict:
        if isinstance(payload, tuple):
            payload, trace_id = payload
            if trace_id:
                self.trace_id = trace_id
        return payload

    def _native(self) -> dict:
        stamp = {"v": 1, "generation": self.generation, "revision": self.revision, "event": self._event_id}
        if self._background:
            stamp["background"] = True
        if self.session.pending:
            stamp["pending"] = True
        return stamp

    def _events(self, values: dict) -> None:
        stamp = values.pop("__palier_event__", None) if isinstance(values, dict) else None
        self._event_id = _event_id(stamp)
        try:
            if not isinstance(stamp, dict):
                self._reject("stale_view")
                return
            if type(stamp.get("v")) is not int or stamp.get("v") != 1:
                self._reject("protocol_version")
                return
            base = stamp.get("base")
            if not (
                self._event_id is not None
                and (not self.session.last_cancelled or self.session.replayable(values))
                and stamp.get("generation") == self.generation
                and type(base) is int
                and (base == self.revision or
                     (self._input_floor <= base < self.revision and self.session.replayable(values)))
            ):
                self._reject("stale_view")
                return
            try:
                changes = self.session.prepare(values, intent=self._event_id)
            except ValueError:
                self._reject("invalid_input")
                return
            self._timed(self.session.update, changes)
        finally:
            self._event_id = None

    def _reject(self, reason: str) -> None:
        self._emit({"op": "run", "busy": False, "native": self._native(), "rejected": reason})

    def mark_closed(self) -> None:
        """Immediately stop processing any queued events after eviction/close."""
        self._closed.set()
        self.session.cancel()
        try:
            self.inbox.put_nowait(("close", None))
        except queue.Full:
            # Evict queued events so the shutdown sentinel is never blocked.
            while True:
                try:
                    self.inbox.get_nowait()
                except queue.Empty:
                    break
            try:
                self.inbox.put_nowait(("close", None))
            except queue.Full:
                pass  # ok: runner will observe self._closed on next wakeup
        self._schedule()

    def _pop_next(self) -> tuple[str, Any] | None:
        try:
            return self.inbox.get_nowait()
        except queue.Empty:
            if self.session.ready and not self._closed.is_set():
                return ("ready", None)
            return None

    def _dispatch(self, kind: str, value: Any) -> None:
        if kind == "events":
            self._events(self._decode_events(value))
        elif kind == "upload" and isinstance(value, tuple):
            self._upload(*value)
        elif kind == "ready" and self.session.ready:
            self._background = True
            try:
                if self.session.pump_chat():
                    self._timed(self.session.mount_blocks, chat_mount=True)
                if self.session.screen and self.session.screen.jobs.ready:
                    self._timed(self.session.drain)
            finally:
                self._background = False
        elif kind == "pause":
            self.session.pause()
        elif kind == "resume" and (value is not None or self.session.last_cancelled or self.session.paused):
            self._timed(self.session.resume, value)
        elif kind == "reload" and not self._stopping.is_set():
            self._timed(self.session.reload, value)
        elif kind == "drain":
            self._draining = True

    def _finalize(self) -> None:
        with self._state_lock:
            if self._finalized:
                return
            self._finalized = True
        try:
            try:
                self.session.program.broker.worker.submit(self.reads.close)
                self.session.close()
            finally:
                self._pool.release(self._shard)
                if self._on_exit is not None:
                    self._on_exit(self.sid, self)
        finally:
            self._done.set()

    def _run(self) -> None:
        if not self._mounted:
            self._mounted = True
            if not self._closed.is_set():
                self._timed(self.session.run)
        processed = 0
        deadline = time.monotonic() + self._SLICE_SECONDS
        while not self._closed.is_set() and processed < self._SLICE_LIMIT:
            if processed and time.monotonic() >= deadline:
                break
            item = self._pop_next()
            if item is None:
                break
            processed += 1
            kind, value = item
            if kind == "close":
                self._closed.set()
                break
            self._dispatch(kind, value)
            if self._draining and not self._effects():
                # The normal ready path delivers async results before this
                # acknowledgement. It is not a receipt for a remote effect.
                self._emit({"op": "drained"})
                self._draining = False

    def _step(self) -> None:
        self._wait_us = max(0, int((time.monotonic() - self._queued_at) * 1_000_000))
        with observing(self._observe):
            try:
                self._run()
                if self._closed.is_set():
                    self._finalize()
            except BaseException as exc:  # noqa: BLE001 - the default thread hook would print the message
                report(exc)
                self._closed.set()
                self._finalize()
            finally:
                requeue = False
                with self._state_lock:
                    if self._finalized:
                        self._scheduled = False
                    elif self._closed.is_set() or self._has_pending_work():
                        requeue = True
                    else:
                        self._scheduled = False
                if requeue:
                    self._shard.submit(self)

    def _effects(self) -> list[str]:
        screen = self.session.screen
        if screen is None:
            return []
        with screen.jobs.lock:
            return [
                ticket.flight.ctx.intent_id for ticket in screen.jobs.active
                if ticket.flight is not None and ticket.flight.ctx.intent_id is not None
            ]

    def _upload(self, message: dict, blob: bytes) -> None:
        from .ui.extras import UploadedFile

        ident = message["id"]
        token = ident.partition("-")[0]
        screen = self.session.screen
        freed_bytes = len(blob)
        try:
            if "path" in message:
                path = Path(message["path"])
                try:
                    freed_bytes = path.stat().st_size
                except OSError:
                    pass
                blob = path.read_bytes()
                freed_bytes = len(blob)
            if screen and (stage := screen.uploads.get(token)):
                stage(ident, UploadedFile(message["name"], message["mime"], blob))
        except OSError:
            pass  # The session was evicted and its spool file has been removed.
        finally:
            self._emit({"op": "upload_freed", "bytes": freed_bytes, "file_id": ident})

    def _timed(self, action, *args, chat_mount: bool = False) -> None:
        self.session.begin_run()
        stamp = self._native()
        if self._event_id and args and callable(args[0]):
            stamp["command"] = True
        if chat_mount:
            stamp["chat_mount"] = True
        self._emit({"op": "run", "busy": True, "native": stamp})
        start = time.perf_counter()
        try:
            action(*args)
        except Exception as exc:  # noqa: BLE001 - contain app failures in this session
            self.session.last_cancelled = True
            report(exc)
        finally:
            elapsed = time.perf_counter() - start
            base = self.revision
            if not self.session.last_cancelled:
                self.revision += 1
                if not self._background:
                    self._input_floor = self.revision
            done = {
                "op": "run",
                "busy": False,
                "cancelled": self.session.last_cancelled,
                "ms": round(elapsed * 1000, 1),
                "native": {**self._native(), "base": base},
                **self.session.stats(),
            }
            if self._restoring:
                done["restored"] = not self.session.last_cancelled
                self._restoring = False
            done["native"]["effects"] = self._effects()
            done["native"]["queue_us"], self._wait_us = self._wait_us, 0
            if not self.session.last_cancelled and env_bool("PALIER_WORKER_CHECKPOINT"):
                saved = self.session.checkpoint()
                size = len(json.dumps(saved, ensure_ascii=False).encode("utf-8"))
                screen = self.session.screen
                if (size <= 65536 and not saved.get("!skipped") and screen
                        and screen.chat is None and screen.fatal is None):
                    done["native"]["checkpoint_revision"] = self.revision
                self._emit({"op": "checkpoint", "state": saved if size <= 65536 else None})
            self._emit(done)
            if (
                elapsed >= 2.0
                and not self._background
                and not self.session.last_cancelled
                and os.environ.get("_PALIER_LOCAL_TERMINAL") == "1"
                and sys.stderr is not None
                and sys.stderr.isatty()
            ):
                try:
                    print(
                        f"palier: slow synchronous turn ({elapsed:.1f}s) blocks other sessions in this worker; "
                        "move blocking I/O to @p.query / @p.command or increase --workers.",
                        file=sys.stderr,
                        flush=True,
                    )
                except (OSError, ValueError):
                    pass
            if self._telemetry_log:
                self._log_telemetry(done)

    def _log_telemetry(self, done: dict[str, Any]) -> None:
        """Append local FinOps JSONL line (mode 0600, O_NOFOLLOW, 10 MiB rotation)."""
        try:
            log_path = Path(self._telemetry_log)
            try:
                st_info = os.lstat(log_path)
                if os.path.islink(log_path):
                    return  # refuse symlink target
                if st_info.st_size >= 10 * 1024 * 1024:
                    os.replace(log_path, log_path.with_name(log_path.name + ".1"))
            except FileNotFoundError:
                pass  # ok: first telemetry write creates the file
            entry = {
                "ts": round(time.time(), 3),
                "sid": self.sid[:8],
                "user": self.session.user.id or None,
                "ms": done["ms"],
                "ran": done["ran"],
                "visited": done["visited"],
                "total": done["total"],
                "cancelled": self.session.last_cancelled,
            }
            if self.trace_id:
                entry["trace_id"] = self.trace_id
            flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0)
            fd = os.open(self._telemetry_log, flags, 0o600)
            try:
                if hasattr(os, "fchmod"):
                    os.fchmod(fd, 0o600)
                os.write(fd, (json.dumps(entry, separators=(",", ":")) + "\n").encode("utf-8"))
            finally:
                os.close(fd)
        except OSError:
            pass  # deliberate: telemetry logging is best-effort and never breaks runs


def _project_path(path: Path, project_root: Path) -> bool:
    """Apply the same exclusions to module files and package search paths."""
    try:
        rp = path.resolve()
        rr = project_root.resolve()
        if not rp.is_relative_to(rr) or rp.is_relative_to(_PALIER_PKG_DIR):
            return False
        excluded = {".venv", "venv", "site-packages", "dist-packages", "__pycache__", ".git"}
        if excluded.intersection(rp.relative_to(rr).parts):
            return False
        # A project may contain several virtual environments of arbitrary names.
        folder = rp if rp.is_dir() else rp.parent
        while folder != rr and folder != folder.parent:
            if (folder / "pyvenv.cfg").is_file():
                return False
            folder = folder.parent
        return True
    except (OSError, RuntimeError):
        return False


def is_local_project_file(path: Path, project_root: Path) -> bool:
    return path.suffix == ".py" and path.is_file() and _project_path(path, project_root)


_DIGEST_MAX_BYTES = 256 * 1024
_Meta = tuple[int, int, int, int, int]
_Revision = tuple[_Meta, bytes | None] | None
_UNSTABLE_META: _Meta = (-1, -1, -1, -1, -1)


def _is_local_py(path: Path, project_root: Path) -> bool:
    return path.suffix == ".py" and _project_path(path, project_root)


def _source_meta(path: Path) -> _Meta | None:
    try:
        st = path.stat()
    except OSError:
        return None
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns


def _bytes_digest(data: bytes) -> bytes | None:
    if len(data) > _DIGEST_MAX_BYTES:
        return None
    return hashlib.blake2b(data, digest_size=16).digest()


def _source_digest(path: Path, size: int) -> bytes | None:
    if size > _DIGEST_MAX_BYTES:
        return None
    try:
        with path.open("rb") as source:
            data = source.read(_DIGEST_MAX_BYTES + 1)
    except OSError:
        return None
    return _bytes_digest(data)


def _compiled_revision(
    size: int,
    digest: bytes | None,
    meta_before: _Meta | None,
    meta_after: _Meta | None,
) -> _Revision:
    """Bind the watch baseline to the bytes actually compiled, even across a concurrent save."""
    if meta_before is not None and meta_before == meta_after:
        return meta_before, digest
    meta: _Meta = (-1, -1, size, -1, -1) if digest is not None else _UNSTABLE_META
    return meta, digest


def _source_revision(path: Path) -> _Revision:
    """Stat metadata plus a bounded initial digest for lazy content checks."""
    meta = _source_meta(path)
    if meta is None:
        return None
    return meta, _source_digest(path, meta[2])


class _LiveSource(importlib.machinery.SourceFileLoader):
    """Load watched source even when size and mtime match a stale .pyc."""

    def get_code(self, fullname: str) -> CodeType:
        abs_path = Path(os.path.abspath(self.path))
        meta_before = _source_meta(abs_path)
        try:
            data = self.get_data(self.path)
        except OSError:
            _IMPORT_WATCHER.record_missing(abs_path)
            raise
        meta_after = _source_meta(abs_path)
        rev = _compiled_revision(len(data), _bytes_digest(data), meta_before, meta_after)
        _IMPORT_WATCHER.record_compiled(abs_path, rev)
        return self.source_to_code(data, self.path)


class _ImportWatcher:
    """Record revisions of the exact local module bytes compiled, before the first poll."""

    def __init__(self) -> None:
        self._workers: WeakSet[Worker] = WeakSet()
        self._lock = threading.Lock()
        self._local = threading.local()

    def register(self, worker: Worker) -> None:
        with self._lock:
            self._workers.add(worker)
            if self not in sys.meta_path:
                try:
                    idx = sys.meta_path.index(importlib.machinery.PathFinder)
                except ValueError:
                    idx = len(sys.meta_path)
                sys.meta_path.insert(idx, self)

    def record_compiled(self, abs_path: Path, revision: _Revision) -> None:
        with self._lock:
            workers = list(self._workers)
        for worker in workers:
            if worker.watching and _is_local_py(abs_path, worker._watch_root):
                worker._record_import(abs_path, revision)

    def record_missing(self, abs_path: Path) -> None:
        with self._lock:
            workers = list(self._workers)
        for worker in workers:
            if worker.watching and _is_local_py(abs_path, worker._watch_root):
                worker._record_missing_import(abs_path)

    def find_spec(self, fullname: str, path: Any, target: Any = None) -> Any:
        if getattr(self._local, "active", False):
            return None
        with self._lock:
            if not self._workers:
                return None
            workers = list(self._workers)
        self._local.active = True
        try:
            spec = importlib.machinery.PathFinder.find_spec(fullname, path, target)
        finally:
            self._local.active = False
        if spec is None or not spec.has_location or not spec.origin or not spec.origin.endswith(".py"):
            return spec
        abs_path = Path(os.path.abspath(spec.origin))
        matched = [w for w in workers if w.watching and is_local_project_file(abs_path, w._watch_root)]
        if not matched:
            return spec
        if type(spec.loader) is importlib.machinery.SourceFileLoader:
            spec.loader = _LiveSource(fullname, spec.origin)
        else:
            rev = _source_revision(abs_path)
            for worker in matched:
                worker._record_import(abs_path, rev)
        return spec


_IMPORT_WATCHER = _ImportWatcher()


class Worker:
    def __init__(self, path: Path, pipe: Pipe):
        self.path, self.pipe = path, pipe
        self.watching = env_bool("PALIER_WATCH", default=True)
        self.telemetry_log = env_str("PALIER_TELEMETRY_LOG")
        self.journal = None if env_bool("PALIER_ISOLATED_CHILD") else Journal()
        self._watch_root = self.path.parent.resolve()
        self._module_paths: dict[str, tuple[str, Path | None]] = {}
        self._watch_lock = threading.Lock()
        self._imported_revisions: dict[Path, _Revision] = {}
        self._absent_modules: set[Path] = set()
        self._extra_watched: dict[Path, tuple[int, ...] | None] = {}
        self.runners: dict[str, Runner] = {}
        self._runner_pool = _ActorPool(_default_runner_threads())
        self._stopping = threading.Event()
        self._restarting = threading.Lock()
        self._async_worker = WorkerLoop()
        self.program, self._entry_revision = self._load_program()
        if self.watching:
            _IMPORT_WATCHER.register(self)
        from . import _prewarm_public_api

        _prewarm_public_api()

    def _load_program(self) -> tuple[Program, _Revision]:
        """Compile the entry script once and bind the watch revision to those exact bytes."""
        revision: _Revision = None

        def read_source(path: Path) -> str:
            nonlocal revision
            before = _source_meta(path)
            raw = path.read_bytes()
            # Use the exact bytes, including CRLF, not a second disk read.
            revision = _compiled_revision(len(raw), _bytes_digest(raw), before, _source_meta(path))
            return raw.decode("utf-8")

        program = Program.load(self.path, worker=self._async_worker, read_source=read_source if self.watching else None)
        return program, revision

    def _record_import(self, path: Path, revision: _Revision) -> None:
        with self._watch_lock:
            self._imported_revisions[path] = revision
            self._absent_modules.discard(path)

    def _record_missing_import(self, path: Path) -> None:
        with self._watch_lock:
            self._absent_modules.add(path)

    def _snapshot_imported(self) -> list[tuple[Path, _Revision]]:
        with self._watch_lock:
            return list(self._imported_revisions.items())

    def watch_file(self, path: Path) -> None:
        if not self.watching:
            return
        try:
            # Keep the application path, not the current target of a symlink.
            candidate = path.absolute()
            self._extra_watched.setdefault(candidate, _file_revision(candidate))
        except OSError:
            pass  # ok: best-effort file watcher registration

    def _restart(self) -> None:
        """A new revision owns a fresh query broker and a new tree per session."""
        with self._restarting:
            if self._stopping.is_set():
                return
            from .ui.resource import clear_resources

            clear_resources()
            self._evict_local_modules()
            self._module_paths.clear()
            with self._watch_lock:
                self._absent_modules.update(self._imported_revisions)
                self._absent_modules = {p for p in self._absent_modules if not p.is_file()}
                self._imported_revisions.clear()
            # Adopt the current inputs before remounting. Otherwise an edit
            # to a watched data file would keep triggering the same reload.
            for path in list(self._extra_watched):
                self._extra_watched[path] = _file_revision(path)
            try:
                self.program, self._entry_revision = self._load_program()
            except (ValueError, OSError) as exc:
                # A bad edit must stop serving the old data, not the watcher.
                self.program = Program(self.path, self.program.project, None, without_frames(exc))
                self._entry_revision = _source_revision(self.path) if self.watching else None
            self.pipe.send({"op": "invalidate", "sid": "*"})
            for runner in list(self.runners.values()):
                if hasattr(runner, "enqueue"):
                    runner.enqueue("reload", self.program)
                else:
                    runner.inbox.put(("reload", self.program))

    def _on_runner_exit(self, sid: str, runner: Runner) -> None:
        if self.runners.get(sid) is runner:
            self.runners.pop(sid, None)

    def handle(self, message: dict, blob: bytes = b"") -> None:
        sid, kind = message["sid"], message["type"]
        if kind == "drain":
            # Stop reloads now, including ones already in a session queue.
            # The FIFO fence below still waits behind all admitted actions.
            self._stopping.set()
        if kind == "invalidate":
            # A sibling worker already notified Rust. Do not echo the broadcast.
            return
        if kind == "remote":
            request = message["request"]
            runner = self.runners.get(sid)
            if runner is not None:
                screen = runner.session.screen
                handle = screen.results.get(request["ref"]) if screen else None
                if runner.session.program.broker.worker.submit(runner.reads.serve, request, handle):
                    return
            # Session teardown can race an already authorized HTTP request.
            # Resolve the credit immediately instead of waiting for a timeout.
            if request["op"] != "export_cancel":
                self.pipe.send({"sid": sid, "op": "remote", "id": request["id"],
                                "params": {"error": "expired", "done": True}})
            return
        if kind == "open":
            previous = self.runners.pop(sid, None)
            if previous is not None:
                previous.mark_closed()
            user_ctx = UserContext.from_dict(message.get("user")) if message.get("user") else UserContext()
            self.runners[sid] = Runner(
                sid,
                self.program,
                self.pipe,
                user=user_ctx,
                on_watch_file=self.watch_file,
                telemetry_log=self.telemetry_log,
                trace_id=message.get("trace_id"),
                on_exit=self._on_runner_exit,
                query=message.get("query"),
                journal=self.journal,
                stopping=self._stopping,
                restore=message.get("restore") if env_bool("PALIER_WORKER_CHECKPOINT") else None,
                pool=self._runner_pool,
            )
            self.runners[sid].start()
        elif sid in self.runners:
            runner = self.runners[sid]
            if kind == "close":
                del self.runners[sid]
                runner.mark_closed()
                return
            if kind == "drain":
                runner.enqueue("drain", None)
                return
            if kind == "chat_stop":
                screen = runner.session.screen
                if screen and screen.chat:
                    screen.chat.stop(message["conversation"], message["run"])
                return
            if kind == "cancel":
                runner.session.cancel()
                runner.enqueue("pause", None)
                return
            if kind == "upload":
                if not runner.enqueue(kind, (message, blob)):
                    if "path" in message:
                        try:
                            size = Path(message["path"]).stat().st_size
                        except OSError:
                            size = 0
                    else:
                        size = len(blob)
                    runner._emit({"op": "upload_freed", "bytes": size, "file_id": message["id"]})
                return
            if kind not in ("events", "resume"):
                return
            values = message.get("values") or {}
            payload = (values, message.get("trace_id")) if kind == "events" else message.get("values")
            if not runner.enqueue(kind, payload):
                rejected = {"op": "run", "sid": sid, "busy": False, "rejected": "queue_full"}
                if kind == "events" and isinstance(values, dict):
                    rejected["native"] = {"event": _event_id(values.get("__palier_event__"))}
                runner.pipe.send(rejected)

    def _watched_snapshot(self) -> dict[Path, int | tuple[int, ...] | None]:
        """Track the project config, script, themes and local imports."""
        # Cache negative lookups too: almost all modules live in the venv.
        # Do not keep module objects alive, or accumulate unloaded names.
        root = self._watch_root
        config = root / "palier.toml"
        files: dict[Path, int | tuple[int, ...] | None] = {}
        entry_meta = _source_meta(self.path)
        if entry_meta is not None:
            files[self.path] = entry_meta
        for candidate in list(self._extra_watched):
            # Same replacement detection as named sources, including a file
            # created after the first unsuccessful mount.
            files[candidate] = _file_revision(candidate)
        # Atomic replacements can preserve size and mtime (e.g. a checkout).
        # The project file is tiny; compare its actual contents, including
        # creation/deletion, rather than relying solely on stat timestamps.
        try:
            if os.environ.get("PALIER_STUDIO_ORIGIN"):
                # The Studio frame previews the saved CSS itself. A theme
                # change must not re-run the script or discard its selection.
                # Still reload on data changes and invalid configurations.
                try:
                    project = load_project(self.path)
                    files[config] = hash((project.sources, project.warehouses))
                except ValueError:
                    files[config] = hash(config.read_bytes())
            else:
                files[config] = hash(config.read_bytes())
        except OSError:
            files[config] = -1
        modules = sys.modules.copy()
        for name in self._module_paths.keys() - modules.keys():
            del self._module_paths[name]
        for name, module in modules.items():
            if name.startswith(APP_MODULE_PREFIX):
                # The entry is watched separately and may be absent during an atomic save.
                continue
            filename = getattr(module, "__file__", None)
            if not isinstance(filename, str) or not filename:
                self._module_paths.pop(name, None)
                continue
            if not os.path.isabs(filename):
                filename = os.path.abspath(filename)
            cached = self._module_paths.get(name)
            if cached is None or cached[0] != filename:
                candidate = Path(filename)
                path = candidate if is_local_project_file(candidate, root) else None
                self._module_paths[name] = filename, path
            else:
                path = cached[1]
            if path is not None:
                files[path] = _source_meta(path)
        # Failed imports are removed from sys.modules, including syntax errors.
        with self._watch_lock:
            missing = (self._absent_modules | self._imported_revisions.keys()) - files.keys()
        for path in missing:
            files[path] = _source_meta(path)
        return files

    def _evict_local_modules(self) -> None:
        """Evict local modules, but never delete an application-provided cache path."""
        root = self.path.parent.resolve()
        to_drop: list[str] = []
        for name, mod in list(sys.modules.items()):
            if name in ("__main__", "palier") or name.startswith(("palier.", APP_MODULE_PREFIX)):
                continue
            mod_file = getattr(mod, "__file__", None)
            if isinstance(mod_file, str) and mod_file:
                abs_path = Path(os.path.abspath(mod_file))
                if _is_local_py(abs_path, root):
                    to_drop.append(name)
                continue
            # Only namespace packages lack __file__. Never evict a shared
            # namespace if one of its portions is installed outside the app.
            mod_paths = getattr(mod, "__path__", None)
            if mod_paths and all(_project_path(Path(mp), root) for mp in mod_paths):
                to_drop.append(name)
        for name in to_drop:
            sys.modules.pop(name, None)
        importlib.invalidate_caches()

    def watch(self) -> None:
        """Reload every session when the script, config, or any imported local module changes on disk."""
        def revisions():
            project = self.program.project
            return tuple(_file_revision(Path(project.root) / file) for _, file in project.sources)

        def baseline() -> tuple[
            dict[Path, int | tuple[int, ...] | None],
            dict[Path, bytes],
            dict[Path, _Revision],
        ]:
            snap = self._watched_snapshot()
            digests: dict[Path, bytes] = {}
            adopted: dict[Path, _Revision] = {}
            if self._entry_revision is not None:
                snap[self.path] = self._entry_revision[0]
                if self._entry_revision[1] is not None:
                    digests[self.path] = self._entry_revision[1]
            else:
                snap.setdefault(self.path, None)
            snap.update(self._extra_watched)
            for path, revision in self._snapshot_imported():
                if path in snap and revision is not None:
                    adopted[path] = revision
                    snap[path] = revision[0]
                    if revision[1] is not None:
                        digests[path] = revision[1]
            return snap, digests, adopted

        seen, digests, adopted = baseline()
        inputs = revisions()
        while True:
            time.sleep(WATCH_EVERY)
            if self._stopping.is_set():
                return
            try:
                now = self._watched_snapshot()
                if not now or self.path not in now:
                    continue  # editors replace files atomically: wait for it to return
                # Compare newly observed files and newly imported local modules
                # against the revision actually read/imported rather than this poll's stat.
                for path, revision in list(self._extra_watched.items()):
                    if path in now:
                        seen.setdefault(path, revision)
                for path, imported_rev in self._snapshot_imported():
                    if path in now and imported_rev is not None and adopted.get(path) != imported_rev:
                        adopted[path] = imported_rev
                        seen[path] = imported_rev[0]
                        if imported_rev[1] is not None:
                            digests[path] = imported_rev[1]
                        else:
                            digests.pop(path, None)
                changed = False
                for path, rev in list(seen.items()):
                    if path not in now:
                        changed = True
                        break
                    cur = now[path]
                    if cur == rev:
                        continue
                    old_digest = digests.get(path)
                    if old_digest is not None and isinstance(cur, tuple) and len(cur) == 5:
                        if isinstance(rev, tuple) and len(rev) == 5 and cur[2] != rev[2]:
                            changed = True
                            break
                        new_digest = _source_digest(path, cur[2])
                        if new_digest == old_digest:
                            seen[path] = cur
                            continue
                    changed = True
                    break
                latest = revisions()
                if changed or inputs != latest:
                    self._restart()
                    seen, digests, adopted = baseline()
                    inputs = revisions()
                else:
                    seen = now
            except OSError:
                continue  # editors replace files: it will be back


def _read_exact(source: BinaryIO, n: int) -> bytes:
    """Read exactly `n` bytes from `source`, looping over short reads until EOF."""
    if n == 0:
        return b""
    chunks: list[bytes] = []
    remaining = n
    while remaining > 0:
        chunk = source.read(remaining)
        if not chunk:
            break
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def read_frame(source: BinaryIO) -> tuple[dict, bytes] | None:
    """Read one symmetric IPC frame (`>II` + strict UTF-8 JSON object + blob)."""
    header = _read_exact(source, HEADER.size)
    if not header:
        return None
    if len(header) < HEADER.size:
        raise EOFError("truncated frame header")
    length, blob_length = HEADER.unpack(header)
    if length > MAX_FRAME or blob_length > MAX_FRAME:
        raise ValueError("frame too large")
    data = _read_exact(source, length)
    if len(data) < length:
        raise EOFError("truncated frame payload")
    blob = _read_exact(source, blob_length) if blob_length else b""
    if len(blob) < blob_length:
        raise EOFError("truncated frame blob")
    text = data.decode("utf-8")
    parsed = json.loads(text)
    if not isinstance(parsed, dict):
        raise ValueError("frame JSON must be an object")  # noqa: TRY004 - malformed wire data
    return parsed, blob


def _isolate_sessions() -> bool:
    return resolve_isolation()


def main() -> None:
    os.environ.setdefault("MPLBACKEND", "Agg")
    # Cap Polars Rayon threads across multi-worker deployments when the operator
    # has not explicitly configured POLARS_MAX_THREADS, avoiding oversubscription.
    if "POLARS_MAX_THREADS" not in os.environ:
        workers = env_int("PALIER_WORKERS", default=1, minimum=1, maximum=32)
        if workers > 1:
            cores = os.cpu_count() or 4
            os.environ["POLARS_MAX_THREADS"] = str(max(2, cores // workers))
    path = Path(sys.argv[1]).resolve()
    # Only this invocation belongs to a supervisor. An app may launch another
    # Palier process with the very same environment; it needs its own policy.
    supervised = sys.argv[2:] == ["--isolated-child"]
    if supervised:
        sys.argv.pop()
    else:
        os.environ.pop("PALIER_ISOLATED_CHILD", None)
    # Keep both frame streams private before loading any application code.
    # Redirect fd 0 itself so input() gets EOF and subprocesses do too.
    # Daemon session threads can still own the writer when control ends. Closing
    # it here would wait for them, or flush to a peer that is already gone.
    target = os.fdopen(os.dup(1), "wb")
    with os.fdopen(os.dup(0), "rb") as source:
        # Duplicates of standard handles can be inheritable on Windows.
        os.set_inheritable(source.fileno(), False)
        os.set_inheritable(target.fileno(), False)
        with open(os.devnull, "rb") as empty:
            os.dup2(empty.fileno(), 0)
        os.dup2(2, 1)  # Whatever the app prints goes to the console.
        if hasattr(sys.stdout, "reconfigure"):
            sys.stdout.reconfigure(line_buffering=True)
        _serve(path, source, Pipe(target), supervised=supervised)


def _serve(path: Path, source: BinaryIO, pipe: Pipe, *, supervised: bool) -> None:
    try:
        isolated = validate_worker_env()
    except ValueError as err:
        print(f"palier worker: {err}", file=sys.stderr, flush=True)
        sys.exit(2)
    sys.path.insert(0, str(path.parent))
    if isolated and not supervised:
        from .isolation import Supervisor

        supervisor = Supervisor(path, pipe)
        handle = supervisor.handle
    else:
        supervisor = None
        worker = Worker(path, pipe)
        handle = worker.handle
        if worker.watching:
            threading.Thread(target=worker.watch, daemon=True, name="watch").start()
    hello = env_bool("PALIER_WORKER_HELLO")
    if hello or supervised:
        # A foreground server and its workers may receive the same console
        # interrupt. Let the server order shutdown through the control pipe.
        signal.signal(signal.SIGINT, lambda *_: None)
    if hello:
        pipe.send({"op": "ready", "sid": "*"})
    try:
        while (frame := read_frame(source)) is not None:
            handle(*frame)
    finally:
        if supervisor is not None:
            supervisor.close()


if __name__ == "__main__":
    main()
