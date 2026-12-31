"""Line-oriented Server-Sent Events. The caller supplies the transport, never a URL."""

from __future__ import annotations

from collections.abc import AsyncIterable, AsyncIterator, Iterable, Iterator
from typing import TypedDict

from ..ui.jobs import CancelToken
from ._io import areader, cancelled, reader


class SSEEvent(TypedDict):
    event: str
    data: str
    id: str


def _lines(raw: str | bytes, limit: int) -> Iterator[str]:
    # Both iter_lines() (no terminators) and a binary HTTP response (CRLF).
    # Avoid splitlines() allocating an unbounded list for a large input.
    if not isinstance(raw, (str, bytes)):
        raise TypeError("SSE input must be lines of text or UTF-8 bytes.")
    start = 0
    while True:
        stop = raw.find("\n", start) if isinstance(raw, str) else raw.find(b"\n", start)
        end = len(raw) if stop == -1 else stop
        if end - start > limit + 1:
            raise ValueError("SSE event exceeds max_event_bytes.")
        part = raw[start:end]
        line = part.decode("utf-8") if isinstance(part, bytes) else part
        yield line.removesuffix("\r")
        if stop == -1 or stop + 1 == len(raw):
            return
        start = stop + 1


class _Parser:
    def __init__(self, limit: int):
        if type(limit) is not int or limit <= 0:
            raise ValueError("max_event_bytes must be a positive integer.")
        self.limit = limit
        self.size = 0
        self.data: list[str] = []
        self.name = self.last_id = ""
        self.first = True
        self.done = False

    def flush(self) -> SSEEvent | None:
        record: SSEEvent | None = None
        if self.data:
            record = {"event": self.name or "message", "data": "\n".join(self.data), "id": self.last_id}
        self.size = 0
        self.data.clear()
        self.name = ""
        return record

    def feed(self, line: str) -> SSEEvent | None:
        if self.first:
            self.first = False
            line = line.removeprefix("\ufeff")
        if not line:
            return self.flush()
        # Charge the entire envelope, including comments and unknown fields.
        # Count a single LF between lines, independent of the client's CRLF handling.
        self.size += len(line.encode("utf-8")) + int(self.size != 0)
        if self.size > self.limit:
            raise ValueError("SSE event exceeds max_event_bytes.")
        key, _, value = line.partition(":")
        value = value.removeprefix(" ")
        if key == "data":
            if not self.data and value == "[DONE]":
                self.done = True
            else:
                self.data.append(value)
        elif key == "event":
            self.name = value
        elif key == "id" and "\x00" not in value:
            self.last_id = value
        return None


def iter_sse(
    lines: Iterable[str | bytes],
    *,
    cancel_token: CancelToken | None = None,
    max_event_bytes: int = 262_144,
) -> Iterator[SSEEvent]:
    """Decode lines into event/data/id mappings. Dispatch a final data record at clean EOF."""
    with reader(lines, cancel_token) as source:
        parser = _Parser(max_event_bytes)
        for raw in source:
            for line in _lines(raw, max_event_bytes):
                if cancelled(cancel_token):
                    return
                if event := parser.feed(line):
                    yield event
                if parser.done:
                    return
        if not cancelled(cancel_token) and (event := parser.flush()):
            yield event


async def aiter_sse(
    lines: AsyncIterable[str | bytes],
    *,
    cancel_token: CancelToken | None = None,
    max_event_bytes: int = 262_144,
) -> AsyncIterator[SSEEvent]:
    """Async equivalent of iter_sse; a cancelled frame is never flushed."""
    async with areader(lines, cancel_token) as source:
        parser = _Parser(max_event_bytes)
        async for raw in source:
            for line in _lines(raw, max_event_bytes):
                if cancelled(cancel_token):
                    return
                if event := parser.feed(line):
                    yield event
                if parser.done:
                    return
        if not cancelled(cancel_token) and (event := parser.flush()):
            yield event
