"""Closed projections of ChatTurn.messages. Never serialize a whole message or receipt."""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from datetime import date, datetime
from decimal import Decimal
from itertools import groupby
from typing import Any

from ..dataset import Selection

Messages = Iterable[Mapping[str, Any]]
Context = str | Mapping[str, Any] | None
_CONTEXT_BYTES = 8192


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":"))


def _context(value: str | Mapping[str, Any]) -> str:
    """Bound even nested input before encoding. No repr/str fallback for application objects."""
    left = _CONTEXT_BYTES

    def plain(item: Any, depth: int) -> Any:
        nonlocal left
        if type(item) in (date, datetime):
            item = item.isoformat()
        elif type(item) is Decimal:
            if not item.is_finite():
                raise ValueError("Chat context requires finite decimals.")
            # Bound both sides of the decimal point before expanding a compact exponent.
            if (not item.is_zero() and item.adjusted() >= left) or int(item.as_tuple().exponent) < -left:
                raise ValueError("Chat context exceeds 8192 UTF-8 bytes.")
            item = format(item, "f")
        left -= max(1, len(item)) if isinstance(item, str) else 1
        if left < 0 or depth > 32:
            raise ValueError("Chat context exceeds 8192 UTF-8 bytes or 32 levels.")
        if isinstance(item, Selection):
            return {"keys": [plain(key, depth + 1) for key in item.keys], "empty": item.empty}
        if isinstance(item, Mapping):
            result: dict[str, Any] = {}
            for key, child in item.items():
                if not isinstance(key, str):
                    raise TypeError("Chat context keys must be strings.")
                result[plain(key, depth + 1)] = plain(child, depth + 1)
            return result
        if isinstance(item, (list, tuple)):
            return [plain(child, depth + 1) for child in item]
        if item is None or type(item) in (str, bool, int, float):
            return item
        raise TypeError("Pass only explicit JSON values as chat context.")

    if isinstance(value, str):
        text = value
    elif isinstance(value, Mapping):
        text = _json(plain(value, 0))
    else:
        raise TypeError("Expected text or a mapping as chat context.")
    if len(text) > _CONTEXT_BYTES or len(text.encode()) > _CONTEXT_BYTES:
        raise ValueError("Chat context exceeds 8192 UTF-8 bytes.")
    return text


def _body(message: Mapping[str, Any], summaries: bool, actions: bool) -> str:
    content = message.get("content", "")
    if not isinstance(content, str):
        raise TypeError("Expected message text.")
    pieces = [content] if content.strip() else []
    if message.get("status") == "interrupted":
        pieces.append("[Palier: response interrupted]")
    elif message.get("status") in ("failed", "incomplete", "refused"):
        pieces = [f"[Palier: response {message['status']}]"]
    if summaries and (items := message.get("summaries")):
        if not isinstance(items, (list, tuple)) or not all(isinstance(s, str) for s in items):
            raise TypeError("Expected text summaries.")
        pieces.append("[Palier summaries]\n" + _json(items))
    if actions and (receipts := message.get("actions")):
        public = []
        for receipt in receipts:
            if not isinstance(receipt, Mapping):
                raise TypeError("Expected a chat receipt.")
            label, key, status = receipt["label"], receipt.get("key"), receipt["status"]
            if (
                not isinstance(label, str)
                or not isinstance(status, str)
                or (key is not None and not isinstance(key, str))
            ):
                raise TypeError("Expected a text label, key and status.")
            public.append({"label": label, "key": key, "status": status})
        pieces.append("[Palier actions]\n" + _json(public))
    return "\n\n".join(pieces)


def _project(messages: Messages, context: Context, summaries: bool, actions: bool) -> list[dict[str, str]]:
    result = []
    for message in messages:
        role = message["role"]
        if role not in ("user", "assistant"):
            raise ValueError("Only user and assistant messages belong in a chat transcript.")
        if text := _body(message, summaries, actions):
            result.append({"role": role, "content": text})
    # Captured data is user-level context, never a system instruction. Do
    # not duplicate the current question (it is already in turn.messages).
    if context is not None and (data := _context(context)).strip():
        note = "[Palier context]\n" + data
        if result and result[-1]["role"] == "user":
            result[-1]["content"] += "\n\n" + note
        else:
            result.append({"role": "user", "content": note})
    return result


def openai_messages(
    messages: Messages,
    *,
    system: str | None = None,
    context: Context = None,
    include_summaries: bool = True,
    include_actions: bool = True,
) -> list[dict[str, str]]:
    """Project a transcript into OpenAI role/content messages, with an optional trusted system prompt."""
    result = _project(messages, context, include_summaries, include_actions)
    if system is not None:
        if not isinstance(system, str):
            raise TypeError("Expected system prompt text.")
        if system.strip():
            result.insert(0, {"role": "system", "content": system})
    return result


def anthropic_messages(
    messages: Messages,
    *,
    context: Context = None,
    include_summaries: bool = True,
    include_actions: bool = True,
) -> list[dict[str, str]]:
    """Merge adjacent equal roles. Supply a system prompt separately to the client."""
    projected = _project(messages, context, include_summaries, include_actions)
    return [
        {"role": role, "content": "\n\n".join(m["content"] for m in group)}
        for role, group in groupby(projected, key=lambda m: m["role"])
    ]


def gemini_contents(
    messages: Messages,
    *,
    context: Context = None,
    include_summaries: bool = True,
    include_actions: bool = True,
) -> list[dict[str, Any]]:
    """Project a transcript into text-only user/model contents."""
    return [
        {"role": "model" if m["role"] == "assistant" else "user", "parts": [{"text": m["content"]}]}
        for m in _project(messages, context, include_summaries, include_actions)
    ]
