"""Process-shared worker resources with single-flight initialization and signal isolation."""

from __future__ import annotations

import atexit
import threading
from collections.abc import Callable
from contextlib import suppress
from typing import Any, Generic, TypeVar, overload

from ..reactive.owner import ReactiveError, acting, evaluating, mounting
from ..reactive.signal import command_runtime, structural_reads
from .screen import _active

T = TypeVar("T")

_REGISTRY_LOCK = threading.Lock()
_REGISTRY: dict[Any, _ResourceEntry] = {}


class _ResourceEntry:
    __slots__ = ("close", "initialized", "lock", "value")

    def __init__(self, close: Callable[[Any], Any] | None = None) -> None:
        self.lock = threading.Lock()
        self.initialized = False
        self.value: Any = None
        self.close = close


def shared_object_ids() -> set[int]:
    """Return object IDs currently owned by @p.resource entries (for --inspect diagnostics)."""
    with _REGISTRY_LOCK:
        return {id(entry.value) for entry in _REGISTRY.values() if entry.initialized}


def _call_factory(factory: Callable[[], T]) -> T:
    """Invoke factory outside any session UI/reactive context to prevent cross-user leaks."""
    if evaluating.get() is not None or structural_reads.get() is not None:
        raise ReactiveError(
            "@p.resource factories are shared across sessions and cannot be initialized "
            "inside a reactive calculation or @p.view guard; call the resource at mount."
        )
    # Detach active screen, owner, and command runtime while running the factory so
    # reading a session signal or mounting UI inside the factory fails loudly.
    screen_tok = _active.set(None)
    mount_tok = mounting.set(None)
    act_tok = acting.set(None)
    cmd_tok = command_runtime.set(None)
    try:
        return factory()
    finally:
        command_runtime.reset(cmd_tok)
        acting.reset(act_tok)
        mounting.reset(mount_tok)
        _active.reset(screen_tok)


def clear_resources() -> None:
    """Dispose all cached worker resources (called on hot reload and worker exit)."""
    with _REGISTRY_LOCK:
        entries = list(_REGISTRY.values())
        _REGISTRY.clear()
    for entry in entries:
        with entry.lock:
            if entry.initialized:
                val, close_fn = entry.value, entry.close
                entry.value = None
                entry.initialized = False
                if close_fn is not None:
                    with suppress(Exception):
                        close_fn(val)


atexit.register(clear_resources)


class Resource(Generic[T]):
    """A worker-scoped singleton shared across all sessions in the same Python process.

    Initialized at most once under a per-key single-flight lock (preventing cold-start
    stampedes). Factories cannot read session signals or mount UI elements.
    """

    def __init__(
        self,
        factory: Callable[[], T],
        *,
        key: str | None = None,
        close: Callable[[T], Any] | None = None,
    ) -> None:
        if not callable(factory):
            raise TypeError("@p.resource expects a zero-argument callable.")
        if key is not None and (not isinstance(key, str) or not key.strip()):
            raise ValueError("key must be a non-empty string.")
        if close is not None and not callable(close):
            raise TypeError("close must be a callable accepting the resource value.")
        self._factory = factory
        self._close = close
        if key is not None:
            self._key: Any = ("key", key)
        else:
            code = getattr(factory, "__code__", None)
            if code is not None:
                # AppModule assigns a fresh palier._app_N module name per session,
                # so key by source location + qualname to share across all sessions.
                self._key = ("fn", code.co_filename, code.co_firstlineno, getattr(factory, "__qualname__", ""))
            else:
                self._key = ("obj", type(factory).__qualname__, id(factory))

    def _entry(self) -> _ResourceEntry:
        with _REGISTRY_LOCK:
            entry = _REGISTRY.get(self._key)
            if entry is None:
                entry = _ResourceEntry(close=self._close)
                _REGISTRY[self._key] = entry
            elif self._close is not None and entry.close is None:
                entry.close = self._close
            return entry

    def __call__(self) -> T:
        entry = self._entry()
        if entry.initialized:
            return entry.value  # type: ignore[no-any-return]
        with entry.lock:
            if not entry.initialized:
                entry.value = _call_factory(self._factory)
                entry.initialized = True
            return entry.value  # type: ignore[no-any-return]

    def clear(self) -> None:
        """Evict and close this resource so the next call re-runs its factory."""
        with _REGISTRY_LOCK:
            entry = _REGISTRY.pop(self._key, None)
        if entry is None:
            return
        with entry.lock:
            if entry.initialized:
                val, close_fn = entry.value, entry.close
                entry.value = None
                entry.initialized = False
                if close_fn is not None:
                    close_fn(val)


@overload
def resource(
    factory: Callable[[], T],
    /,
    *,
    key: str | None = None,
    close: Callable[[T], Any] | None = None,
) -> Resource[T]: ...


@overload
def resource(
    factory: None = None,
    /,
    *,
    key: str | None = None,
    close: Callable[[Any], Any] | None = None,
) -> Callable[[Callable[[], T]], Resource[T]]: ...


def resource(
    factory: Callable[[], T] | None = None,
    /,
    *,
    key: str | None = None,
    close: Callable[[Any], Any] | None = None,
) -> Resource[T] | Callable[[Callable[[], T]], Resource[T]]:
    """Share a read-only dataset, model, or client across all sessions in one worker.

    Example:

        @p.resource
        def rates():
            return {"EUR": 1.0, "USD": 1.1}

        p.metric("USD rate", rates()["USD"])
    """
    if factory is None:
        return lambda fn: Resource(fn, key=key, close=close)
    return Resource(factory, key=key, close=close)
