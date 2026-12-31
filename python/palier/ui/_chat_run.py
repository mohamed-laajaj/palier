"""Lossless, byte-bounded output; one producer per turn, one reader (session)."""

from __future__ import annotations

import asyncio
import inspect
import threading
from collections.abc import Callable, Iterator, Mapping
from contextlib import aclosing
from dataclasses import dataclass, field, replace
from io import StringIO
from typing import Any
from uuid import uuid4

import pyarrow as pa

from ..tables import ipc_buffer, to_arrow
from ..user import UserContext
from ._chat_actions import (
    MAX_PROPOSALS,
    ChatProposal,
    Detail,
    MessageField,
    Tone,
    preview,
    validate,
)
from ._chat_meta import MAX_SOURCES, Source, _freeze, _thaw, check_text
from .command import Command
from .extras import UploadedFile
from .jobs import CancelToken, Context, Jobs, Result, Ticket, WorkerLoop

MAX_TEXT = 128 << 10
MAX_DATA = 8 << 20
MAX_BLOCKS = 8
FLUSH_SECONDS = 0.04


class ResponseError(RuntimeError):
    """A provider terminal event; never carry provider payloads into the transcript."""

    def __init__(self, status: str):
        self.status = status if status in ("incomplete", "refused") else "failed"
        super().__init__("Provider response " + self.status + ".")


@dataclass(frozen=True, eq=False)
class ChatSnapshot:
    """Immutable Arrow input created by turn.snapshot(), consumed by p.data() in its block."""
    _data: bytes = field(repr=False)
    _origin: object = field(repr=False)
    _slot: str = field(default="", repr=False)

    def _table(self, slot: str) -> pa.Table:
        if not slot or self._slot != slot:
            raise ValueError("Pass this snapshot explicitly to the current chat block.")
        return pa.ipc.open_stream(self._data).read_all()


@dataclass(frozen=True, eq=False)
class ChatBlock:
    """A reserved renderer and its frozen arguments. Yield the result of turn.block()."""
    _renderer: Callable[..., None] = field(repr=False)
    _fields: str = field(repr=False)
    _tables: tuple[tuple[str, ChatSnapshot], ...] = field(repr=False)
    summary: str
    _origin: object = field(repr=False)

    @property
    def size(self) -> int:
        return len(self._fields.encode()) + sum(len(table._data) for _, table in self._tables)

    def _mount(self, slot: str) -> None:
        # A local @view can remount in this slot, but no other block can
        # smuggle the data in via a closure and evade its own byte budget.
        inputs = {k: replace(v, _slot=slot) for k, v in self._tables}
        self._renderer(**_thaw(self._fields), **inputs)


@dataclass(frozen=True)
class ChatTurn:
    """One accepted question. Files belong to this turn, never to the model history."""

    text: str
    messages: tuple[Mapping[str, MessageField], ...]
    ctx: Context
    _renderers: frozenset[Callable[..., None]] = field(repr=False)
    _output: Output = field(repr=False)
    files: tuple[UploadedFile, ...] = ()

    @property
    def user(self) -> UserContext:
        return self.ctx.user

    @property
    def cancel_token(self) -> CancelToken:
        return self.ctx.cancel_token

    def status(self, message: str) -> None:
        """Replace the temporary progress message. It disappears when this attempt ends."""
        check_text(message, 512)
        self._output.progress(message)

    def source(self, label: str, *, detail: str = "", url: str | None = None) -> None:
        """Cite a source below the answer without adding it to the model's history."""
        self._output.cite(Source(label, detail, url))

    def propose(
        self, label: str, *, command: Command, args: tuple[Any, ...] = (), title: str = "",
        detail: Detail = "", tone: Tone = "default", key: str | None = None,
    ) -> ChatProposal:
        """Return or yield a decision card. Only a separate, accepted click can run the command."""
        validate(command, self._output.jobs, args)
        check_text(label, 256)
        check_text(title, 256, optional=True)
        if key is not None:
            check_text(key, 128)
        if type(tone) is not str or tone not in ("default", "danger"):
            raise ValueError("Expected proposal tone 'default' or 'danger'.")
        return ChatProposal(label, title, preview(detail), tone, key, command, _freeze(args), self._output.origin)

    def snapshot(self, table: Any) -> ChatSnapshot:
        """Freeze an Arrow table/batch or a materialized pandas or Polars DataFrame."""
        kind = type(table)
        frame = kind.__name__ == "DataFrame" and kind.__module__.partition(".")[0] in ("pandas", "polars")
        if not frame and not isinstance(table, (pa.Table, pa.RecordBatch)):
            raise ValueError("Materialize a DataFrame or Arrow table before taking a chat snapshot.")
        data = to_arrow(table, index=False)
        if data.nbytes > MAX_DATA:
            raise ValueError("Chat snapshot too large.")
        _, payload = ipc_buffer(data)
        if len(payload) > MAX_DATA:
            raise ValueError("Chat snapshot too large.")
        return ChatSnapshot(payload.to_pybytes(), self._output.origin)

    def block(self, renderer: Callable[..., None], *, summary: str = "", **kwargs: Any) -> ChatBlock:
        """Prepare a registered renderer with typed, frozen values and explicit snapshots."""
        if renderer not in self._renderers or not isinstance(summary, str) or len(summary.encode()) > 2048:
            raise ValueError("Unknown chat block or oversized summary.")
        inspect.signature(renderer).bind(**kwargs)
        tables = tuple((k, v) for k, v in kwargs.items() if isinstance(v, ChatSnapshot))
        if any(v._origin is not self._output.origin for _, v in tables):
            raise ValueError("A chat snapshot belongs to its original turn.")
        fields = _freeze({k: v for k, v in kwargs.items() if not isinstance(v, ChatSnapshot)})
        return ChatBlock(renderer, fields, tables, summary, self._output.origin)


Item = str | ChatBlock | ChatProposal | Source


class Output:
    """Coalesce adjacent text, never replace unread characters with a later fragment."""

    def __init__(self, wake: Callable[[], None], jobs: Jobs | None = None) -> None:
        self.id = uuid4().hex
        self.origin = object()
        self.jobs = jobs
        self.ticket: Ticket | None = None
        self.status = "running"
        self._failure = "failed"
        self._wake = wake
        self._lock = threading.Lock()
        self._timer: asyncio.TimerHandle | None = None
        self._done = False
        self._buffer = StringIO()
        self._queue: list[Item] = []
        self._progress: str | None = None
        self._source_count = 0
        self._proposals: set[str | int] = set()
        self._bytes = self._blocks = self._data = self._buffer_bytes = 0
        self.stopped = threading.Event()

    def stop(self) -> None:
        # Called from the control reader, including while a view is being computed.
        self.stopped.set()
        # Signal the provider even if a dashboard action is occupying the runner.
        # Only the runner retires the mailbox and publishes the terminal status.
        if self.ticket is not None:
            self.ticket.interrupt()
        self._wake()

    def finish(self, result: Result) -> None:
        self.status = self._failure if result.error else "done"

    def _notify(self) -> None:
        self._timer = None
        self._wake()

    def _arm(self) -> None:
        if not self._done and self._timer is None:
            self._timer = asyncio.get_running_loop().call_later(FLUSH_SECONDS, self._notify)

    def _flush(self) -> None:
        if self._buffer.tell():
            self._queue.append(self._buffer.getvalue())
            self._buffer = StringIO()
            self._buffer_bytes = 0

    def progress(self, message: str) -> None:
        with self._lock:
            if self._done or self.stopped.is_set():
                return
            notify = self._progress is None
            self._progress = message
        if notify:
            self._wake()

    def cite(self, source: Source) -> None:
        with self._lock:
            if self._done or self.stopped.is_set():
                return
            if self._source_count >= MAX_SOURCES:
                raise ValueError("Too many sources in a chat answer.")
            self._source_count += 1
            self._flush()
            self._queue.append(source)
        self._wake()

    def take(self) -> tuple[str | None, list[Item]]:
        with self._lock:
            self._flush()
            batch, self._queue = self._queue, []
            message, self._progress = self._progress, None
        return message, batch

    def _append(self, item: str | ChatBlock | ChatProposal, loop: asyncio.AbstractEventLoop | None = None) -> None:
        if self.stopped.is_set():
            raise asyncio.CancelledError
        first = False
        if isinstance(item, str):
            if not item:
                return
            if len(item) > MAX_TEXT - self._bytes:
                raise ValueError("Chat text budget exceeded.")
            size = len(item.encode())
            self._bytes += size
            if self._bytes > MAX_TEXT:
                raise ValueError("Chat text budget exceeded.")
            with self._lock:
                first = not self._buffer_bytes
                self._buffer.write(item)
                self._buffer_bytes += size
                flush = self._buffer_bytes >= 4096
        elif isinstance(item, ChatProposal):
            if item._origin is not self.origin:
                raise ValueError("A proposal belongs to its original turn.")
            key = item.key if item.key is not None else len(self._proposals)
            if key in self._proposals or len(self._proposals) >= MAX_PROPOSALS:
                raise ValueError("Use up to eight proposals with distinct keys per answer.")
            self._proposals.add(key)
            with self._lock:
                self._flush()
                self._queue.append(item)
            flush = True
        elif isinstance(item, ChatBlock):
            if item._origin is not self.origin:
                raise ValueError("A chat block belongs to its original turn.")
            self._blocks += 1
            self._data += item.size
            if self._blocks > MAX_BLOCKS or self._data > MAX_DATA:
                raise ValueError("Chat block budget exceeded.")
            with self._lock:
                self._flush()
                self._queue.append(item)
            flush = True
        elif item is None:
            raise TypeError("Call turn.status() and turn.source() directly, without yield. "
                            "Return or yield text, turn.block() or turn.propose().")
        else:
            raise TypeError("Expected text, turn.block() or turn.propose().")
        if flush:
            self._wake()
        elif first:
            if loop is None:
                self._arm()
            else:
                loop.call_soon_threadsafe(self._arm)

    def _sync(
        self, handler: Callable[..., Any], turn: ChatTurn, captured: str, loop: asyncio.AbstractEventLoop,
    ) -> None:
        # Both calling and iterating a blocking SDK belong on the same thread.
        # Write into the bounded accumulator, not one event-loop task per token.
        turn.cancel_token.raise_if_cancelled()
        result = handler(turn, **_thaw(captured))
        if not isinstance(result, Iterator):
            turn.cancel_token.raise_if_cancelled()
            if inspect.iscoroutine(result):
                result.close()
                raise TypeError("Use async def for an asynchronous chat handler.")
            self._append(result, loop)
            return
        try:
            for item in result:
                turn.cancel_token.raise_if_cancelled()
                self._append(item, loop)
        finally:
            if callable(close := getattr(result, "close", None)):
                close()

    async def produce(
        self, handler: Callable[..., Any], turn: ChatTurn, captured: str, timeout: float,
        *, worker: WorkerLoop | None = None,
    ) -> None:
        try:
            async with asyncio.timeout(timeout):
                if self.stopped.is_set():
                    raise asyncio.CancelledError
                turn.cancel_token.raise_if_cancelled()
                if worker is not None:
                    loop = asyncio.get_running_loop()
                    await worker.sync_chat(handler, lambda: self._sync(handler, turn, captured, loop), turn.ctx)
                    return
                result = handler(turn, **_thaw(captured))
                if inspect.isawaitable(result):
                    self._append(await result)
                else:
                    count = 0
                    # Budget failures or cancellation can occur *between*
                    # yields. Close the generator without relying on GC.
                    async with aclosing(result):
                        async for item in result:
                            turn.cancel_token.raise_if_cancelled()
                            self._append(item)
                            count += 1
                            if count % 128 == 0:
                                await asyncio.sleep(0)
        except ResponseError as exc:
            self._failure = exc.status
            raise
        except TimeoutError:
            # Cancelling an asyncio future does not terminate a blocking SDK.
            turn.cancel_token._event.set()
            raise
        finally:
            # A synchronous producer may have queued _arm just before returning.
            with self._lock:
                self._done = True
            if self._timer is not None:
                self._timer.cancel()
                self._timer = None
