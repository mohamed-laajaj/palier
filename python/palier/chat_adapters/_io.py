"""One owner per open stream. Check Stop on both sides of each potentially blocking read."""

from __future__ import annotations

import inspect
import sys
from collections.abc import AsyncIterator, Iterator, Mapping
from contextlib import (
    AbstractAsyncContextManager,
    AbstractContextManager,
    AsyncExitStack,
    ExitStack,
    asynccontextmanager,
    contextmanager,
    suppress,
)
from typing import Any

from ..ui.jobs import CancelToken

_END = object()


def field(item: Any, name: str, default: Any = None) -> Any:
    return item.get(name, default) if isinstance(item, Mapping) else getattr(item, name, default)


def cancelled(token: CancelToken | None) -> bool:
    return token is not None and token.cancelled


def _close(source: Any) -> None:
    # Cleanup must not hide a provider/validation error or convert Stop into a failure.
    with suppress(Exception):
        if callable(close := getattr(source, "close", None)):
            close()


async def _aclose(source: Any) -> None:
    with suppress(Exception):
        close = getattr(source, "aclose", None) or getattr(source, "close", None)
        if callable(close) and inspect.isawaitable(result := close()):
            await result


def _open(stack: ExitStack, source: Any) -> Any:
    if isinstance(source, AbstractContextManager):
        return stack.enter_context(source)
    stack.callback(_close, source)
    return source


async def _aopen(stack: AsyncExitStack, source: Any) -> Any:
    if isinstance(source, AbstractAsyncContextManager):
        return await stack.enter_async_context(source)
    if isinstance(source, AbstractContextManager):
        return stack.enter_context(source)
    stack.push_async_callback(_aclose, source)
    return source


@contextmanager
def reader(source: Any, token: CancelToken | None, *, text_stream: bool = False) -> Iterator[Iterator[Any]]:
    """Also own a separate iterator and, for Anthropic, a nested text stream."""
    stack = ExitStack()
    try:
        if cancelled(token):
            stack.callback(_close, source)
            yield iter(())
            return
        stream = _open(stack, source)
        if text_stream and (texts := getattr(stream, "text_stream", None)) is not None and texts is not stream:
            stream = _open(stack, texts)
        it = iter(stream)
        if it is not stream:
            stack.callback(_close, it)

        def items() -> Iterator[Any]:
            while not cancelled(token):
                item = next(it, _END)
                if item is _END or cancelled(token):
                    return
                yield item

        yield items()
    finally:
        # A provider manager may suppress exceptions or fail on exit. Give
        # it the exception for cleanup, never control over protocol errors.
        with suppress(Exception):
            stack.__exit__(*sys.exc_info())


@asynccontextmanager
async def areader(
    source: Any, token: CancelToken | None, *, text_stream: bool = False
) -> AsyncIterator[AsyncIterator[Any]]:
    stack = AsyncExitStack()
    try:
        if cancelled(token):
            stack.push_async_callback(_aclose, source)
            stream: Any = ()
        else:
            stream = await _aopen(stack, source)
            if text_stream and (texts := getattr(stream, "text_stream", None)) is not None and texts is not stream:
                stream = await _aopen(stack, texts)
        asynchronous = hasattr(stream, "__aiter__")
        it: Any = aiter(stream) if asynchronous else iter(stream)
        if it is not stream:
            stack.push_async_callback(_aclose, it)

        async def items() -> AsyncIterator[Any]:
            while not cancelled(token):
                item = await anext(it, _END) if asynchronous else next(it, _END)
                if item is _END or cancelled(token):
                    return
                yield item

        yield items()
    finally:
        with suppress(Exception):
            await stack.__aexit__(*sys.exc_info())
