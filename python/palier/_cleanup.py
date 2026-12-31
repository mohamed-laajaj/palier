"""Complete independent steps without hiding a failure from the caller."""
from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any

from .diagnostics import report


@contextmanager
def finish_all() -> Iterator[Callable[..., None]]:
    """Run each requested step once. Raise the first failure after the batch."""
    first: Exception | None = None

    def step(fn: Callable[..., Any], /, *args: Any, **kwargs: Any) -> None:
        nonlocal first
        try:
            fn(*args, **kwargs)
        except Exception as exc:  # noqa: BLE001 - unrelated resources still need cleanup
            if first is None:
                first = exc
            else:
                report(exc)

    try:
        yield step
    except BaseException:
        # Never turn an abort or a failed commit into an ordinary cleanup error.
        if first is not None:
            report(first)
        raise
    if first is not None:
        raise first
