"""A failure has two audiences. Visitors read fixed text; its cause stays on the operator's side."""

from __future__ import annotations

import sys
import traceback
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import ClassVar

Observer = Callable[[BaseException, str], None]
_observer: ContextVar[Observer | None] = ContextVar("palier_failure_observer", default=None)


class Refusal(Exception):
    """Refused by Palier itself. The text belongs to the class, so no raised value can reach it."""

    public: ClassVar[str]

    def __init__(self, *_: object) -> None:
        super().__init__(self.public)


class ContainedError(RuntimeError):
    """What the readers of an asynchronous result can catch. The original is its __cause__."""


def public_message(error: BaseException, *, french: bool = False) -> str:
    """The only text about a failure that may enter a frame, a page or a report."""
    if isinstance(error, Refusal):
        return type(error).public
    return "Ce contenu n’a pas pu être chargé." if french else "This content could not be loaded."


def without_frames(error: BaseException) -> BaseException:
    """Keep the cause, not the locals of a finished call or another session."""
    pending: list[BaseException | None] = [error]
    seen: set[int] = set()
    while pending:
        item = pending.pop()
        if item is None or id(item) in seen:
            continue
        seen.add(id(item))
        item.__traceback__ = None
        pending += [item.__cause__, item.__context__]
        if isinstance(item, BaseExceptionGroup):
            pending += item.exceptions
    return error


def contain(error: BaseException) -> Exception:
    """Hand a failure over to other threads and sessions without its text or its frames."""
    without_frames(error)
    if isinstance(error, Refusal):
        return error
    contained = ContainedError(public_message(error))
    contained.__cause__ = error
    return contained


@contextmanager
def observing(observer: Observer | None) -> Iterator[None]:
    """Receive (cause, element id) in this thread. For the operator's process, never for a screen."""
    token = _observer.set(observer)
    try:
        yield
    finally:
        _observer.reset(token)


def report(error: BaseException, element: str = "") -> None:
    """Call wherever a failure replaces something a visitor was about to see."""
    if observer := _observer.get():
        observer((error.__cause__ or error) if isinstance(error, ContainedError) else error, element)


def print_details(error: BaseException, element: str = "") -> None:
    """The developer's terminal. Messages can hold application data: explicit --inspect only."""
    traceback.print_exception(error)


def print_location(error: BaseException) -> None:
    """The service journal. Types and positions only, neither messages nor source lines."""
    lines: list[str] = []
    seen: set[int] = set()
    cause: BaseException | None = error
    while cause is not None and id(cause) not in seen:
        seen.add(id(cause))
        lines.append(f"palier: {type(cause).__name__}")
        lines += [f"  {frame.f_code.co_filename}:{line} in {frame.f_code.co_name}"
                  for frame, line in traceback.walk_tb(cause.__traceback__)]
        cause = cause.__cause__ or cause.__context__
    print("\n".join(lines), file=sys.stderr, flush=True)
