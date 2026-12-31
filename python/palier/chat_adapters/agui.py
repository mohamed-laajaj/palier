"""AG-UI is an input protocol, never a renderer, a command dispatcher or model history."""

from __future__ import annotations

import inspect
import json
import math
from collections.abc import (
    AsyncIterable,
    AsyncIterator,
    Callable,
    Iterable,
    Iterator,
    Mapping,
)
from dataclasses import dataclass
from enum import Enum
from typing import Any

from ..ui._chat_actions import ChatProposal
from ..ui._chat_run import ChatBlock, ChatTurn
from ._io import areader, field, reader

Item = str | ChatBlock | ChatProposal
Tools = Mapping[str, Callable[[ChatTurn, dict[str, Any]], Any]]
Custom = Mapping[str, Callable[[ChatTurn, Any], Any]]


class AGUIError(RuntimeError):
    """The remote run reported an error. Never relay its diagnostic payload."""


def _number(text: str) -> float:
    value = float(text)
    if not math.isfinite(value):
        raise ValueError("Non-finite JSON number.")
    return value


def _object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    value = dict(pairs)
    if len(value) != len(pairs):
        raise ValueError("Duplicate JSON key.")
    return value


def _decode(text: str) -> dict[str, Any]:
    try:
        data = json.loads(text, parse_constant=_number, parse_float=_number, object_pairs_hook=_object)
    except (ValueError, RecursionError):
        raise ValueError("Invalid AG-UI JSON object.") from None
    if not isinstance(data, dict):
        raise ValueError("AG-UI requires a JSON object.")  # noqa: TRY004 - a malformed wire value
    return data


def _identifier(name: Any) -> str:
    if not isinstance(name, str) or len(name) > 256 or not name.strip() or len(name.encode()) > 256:
        raise ValueError("Invalid AG-UI name or call ID.")
    return name


def _step(name: Any, finished: bool) -> str:
    text = "".join(c if c.isprintable() else " " for c in name[:512]) if isinstance(name, str) else ""
    text = " ".join(text.split())
    message = ("✓ " if finished else "") + text
    return message.encode()[:512].decode(errors="ignore").strip() or "…"


@dataclass
class _Call:
    handler: Callable[[ChatTurn, Any], Any]
    value: Any


class _Bridge:
    """One bounded state machine per response. Call IDs may interleave, never repeat."""

    def __init__(
        self, turn: ChatTurn, tools: Tools | None, custom: Custom | None, max_tool_calls: int, max_args_bytes: int
    ):
        if any(type(n) is not int or n < 0 for n in (max_tool_calls, max_args_bytes)):
            raise ValueError("Expected non-negative integer AG-UI limits.")
        self.turn = turn
        self.tools = dict(tools or {})
        self.custom = dict(custom or {})
        self.max_calls, self.max_bytes = max_tool_calls, max_args_bytes
        self.seen: set[str] = set()
        self.pending: dict[str, tuple[str, bytearray]] = {}

    def finish(self) -> None:
        if self.pending and not self.turn.cancel_token.cancelled:
            raise ValueError("Incomplete AG-UI tool call.")

    def feed(self, event: Any) -> str | _Call | None:
        kind = field(event, "type")
        if kind is None and isinstance(event, Mapping) and "event" in event and "data" in event:
            # Accept the parser's SSE envelope directly, not arbitrary nested RAW events.
            if not isinstance(event["data"], str):
                raise ValueError("Invalid AG-UI SSE data.")
            name = event["event"]
            event = _decode(event["data"])
            kind = event.get("type", name)
            if name not in ("message", kind):
                raise ValueError("Conflicting AG-UI event types.")
        if isinstance(kind, Enum):
            kind = kind.value
        if kind == "RUN_ERROR":
            raise AGUIError("AG-UI run failed.")
        if kind == "TEXT_MESSAGE_CONTENT":
            text = field(event, "delta")
            return text if isinstance(text, str) and text else None
        if kind in ("STEP_STARTED", "STEP_FINISHED"):
            self.turn.status(_step(field(event, "stepName", field(event, "step_name")), kind == "STEP_FINISHED"))
        elif kind == "CUSTOM":
            name = _identifier(field(event, "name"))
            if name not in self.custom:
                raise ValueError("Unknown AG-UI custom event.")
            return _Call(self.custom[name], field(event, "value"))
        elif kind in ("TOOL_CALL_START", "TOOL_CALL_ARGS", "TOOL_CALL_END"):
            ident = _identifier(field(event, "toolCallId", field(event, "tool_call_id")))
            if kind == "TOOL_CALL_START":
                name = _identifier(field(event, "toolCallName", field(event, "tool_call_name")))
                if name not in self.tools:
                    raise ValueError("Unknown AG-UI tool.")
                if ident in self.seen:
                    raise ValueError("Duplicate AG-UI tool call.")
                if len(self.seen) >= self.max_calls:
                    raise ValueError("AG-UI stream exceeds max_tool_calls.")
                self.seen.add(ident)
                self.pending[ident] = name, bytearray()
            elif ident not in self.pending:
                raise ValueError("AG-UI tool event without a matching start.")
            elif kind == "TOOL_CALL_ARGS":
                _, buffer = self.pending[ident]
                delta = field(event, "delta")
                remaining = self.max_bytes - len(buffer)
                if not isinstance(delta, str):
                    raise ValueError("Expected an AG-UI tool argument fragment.")
                if len(delta) > remaining or len(fragment := delta.encode()) > remaining:
                    raise ValueError("AG-UI tool call exceeds max_args_bytes.")
                buffer.extend(fragment)
            else:
                name, buffer = self.pending.pop(ident)
                return _Call(self.tools[name], _decode(buffer.decode()) if buffer else {})
        elif kind == "RUN_FINISHED":
            self.finish()
        # Message boundaries, raw tool results, state, snapshots and other
        # protocol metadata are not user-visible text or application actions.
        return None


def _item(value: Any) -> Item:
    if isinstance(value, (str, ChatBlock, ChatProposal)):
        return value
    raise TypeError("AG-UI handlers may emit only text, turn.block() or turn.propose().")


def bridge_agui(
    events: Iterable[Any],
    turn: ChatTurn,
    *,
    tools: Tools | None = None,
    custom: Custom | None = None,
    max_tool_calls: int = 16,
    max_args_bytes: int = 65_536,
) -> Iterator[Item]:
    """Translate AG-UI events or iter_sse records. Only app-registered handlers may create UI."""
    token = turn.cancel_token
    with reader(events, token) as source:
        bridge = _Bridge(turn, tools, custom, max_tool_calls, max_args_bytes)
        for event in source:
            result = bridge.feed(event)
            if token.cancelled:
                return
            if isinstance(result, _Call):
                result = result.handler(turn, result.value)
            if result is None:
                continue  # e.g. a handler that only attaches a source
            if inspect.iscoroutine(result) or inspect.isasyncgen(result):
                if inspect.iscoroutine(result):
                    result.close()
                raise TypeError("Use abridge_agui for asynchronous handlers.")
            if isinstance(result, (Iterator, list, tuple)):
                with reader(result, token) as items:
                    for part in items:
                        if value := _item(part):
                            yield value
            elif not token.cancelled and (value := _item(result)):
                yield value
        bridge.finish()


async def abridge_agui(
    events: AsyncIterable[Any],
    turn: ChatTurn,
    *,
    tools: Tools | None = None,
    custom: Custom | None = None,
    max_tool_calls: int = 16,
    max_args_bytes: int = 65_536,
) -> AsyncIterator[Item]:
    """Async AG-UI bridge, also accepting synchronous application handlers."""
    token = turn.cancel_token
    async with areader(events, token) as source:
        bridge = _Bridge(turn, tools, custom, max_tool_calls, max_args_bytes)
        async for event in source:
            result = bridge.feed(event)
            if token.cancelled:
                return
            if isinstance(result, _Call):
                result = result.handler(turn, result.value)
                if inspect.isawaitable(result):
                    result = await result
            if result is None:
                continue
            if isinstance(result, (AsyncIterable, Iterator, list, tuple)):
                async with areader(result, token) as items:
                    async for part in items:
                        if value := _item(part):
                            yield value
            elif not token.cancelled and (value := _item(result)):
                yield value
        bridge.finish()
