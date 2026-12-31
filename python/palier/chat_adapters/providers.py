"""Incremental text only. No raw tools, reasoning tokens, usage or final snapshots."""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable, Iterator
from typing import Any

from ..ui._chat_run import ChatTurn, ResponseError
from ._io import areader, field, reader

Extractor = Callable[[Any], Iterator[str]]


def _text(value: Any) -> Iterator[str]:
    if isinstance(value, str) and value:
        yield value


def _openai(event: Any) -> Iterator[str]:
    kind = field(event, "type")
    if kind in ("response.failed", "response.cancelled", "error"):
        raise ResponseError("failed")
    if kind == "response.incomplete":
        raise ResponseError("incomplete")
    if kind in ("response.refusal.delta", "response.refusal.done"):
        raise ResponseError("refused")
    if kind == "response.output_text.delta":
        yield from _text(field(event, "delta"))
    elif kind in (None, "chat.completion.chunk") and (choices := field(event, "choices")):
        reason = field(choices[0], "finish_reason")
        if reason == "content_filter" or field(field(choices[0], "delta"), "refusal"):
            raise ResponseError("refused")
        yield from _text(field(field(choices[0], "delta"), "content"))
        if reason == "length":
            raise ResponseError("incomplete")


def _anthropic(event: Any) -> Iterator[str]:
    if isinstance(event, str):
        yield from _text(event)
    elif field(event, "type") == "content_block_delta":
        delta = field(event, "delta")
        if field(delta, "type") == "text_delta":
            yield from _text(field(delta, "text"))


def _answer_part(part: Any) -> Iterator[str]:
    if not field(part, "thought") and field(part, "function_call") is None and field(part, "functionCall") is None:
        yield from _text(field(part, "text"))


def _gemini(event: Any) -> Iterator[str]:
    # Prefer the typed parts over the SDK's aggregate .text property: the
    # latter may raise for empty candidates, or include non-answer content.
    candidates = field(event, "candidates")
    if candidates:
        for part in field(field(candidates[0], "content"), "parts") or ():
            yield from _answer_part(part)
    elif candidates is None:
        yield from _answer_part(event)


def _stream(stream: Any, turn: ChatTurn, extract: Extractor) -> Iterator[str]:
    token = turn.cancel_token
    with reader(stream, token, text_stream=extract is _anthropic) as events:
        for event in events:
            for delta in extract(event):
                if token.cancelled:
                    return
                yield delta


async def _astream(stream: Any, turn: ChatTurn, extract: Extractor) -> AsyncIterator[str]:
    token = turn.cancel_token
    async with areader(stream, token, text_stream=extract is _anthropic) as events:
        async for event in events:
            for delta in extract(event):
                if token.cancelled:
                    return
                yield delta


def stream_openai(stream: Any, turn: ChatTurn) -> Iterator[str]:
    """Read Chat Completions or Responses text deltas, closing the supplied stream."""
    return _stream(stream, turn, _openai)


def astream_openai(stream: Any, turn: ChatTurn) -> AsyncIterator[str]:
    """Async equivalent of stream_openai."""
    return _astream(stream, turn, _openai)


def stream_anthropic(stream: Any, turn: ChatTurn) -> Iterator[str]:
    """Read a stream manager, text_stream, or text_delta events."""
    return _stream(stream, turn, _anthropic)


def astream_anthropic(stream: Any, turn: ChatTurn) -> AsyncIterator[str]:
    """Async equivalent of stream_anthropic."""
    return _astream(stream, turn, _anthropic)


def stream_gemini(stream: Any, turn: ChatTurn) -> Iterator[str]:
    """Read text from the first candidate of each chunk."""
    return _stream(stream, turn, _gemini)


def astream_gemini(stream: Any, turn: ChatTurn) -> AsyncIterator[str]:
    """Async equivalent of stream_gemini."""
    return _astream(stream, turn, _gemini)
