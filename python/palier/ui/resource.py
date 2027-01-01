"""Process-shared worker resources with single-flight initialization and signal isolation."""

from __future__ import annotations

import atexit
import inspect
import threading
from collections.abc import Callable
from contextlib import suppress
from contextvars import Context
from typing import Any, Generic, TypeVar, overload

from ..reactive.owner import ReactiveError, building_shared, evaluating
from ..reactive.signal import Signal, structural_reads
from .screen import _active

T = TypeVar("T")

_REGISTRY_LOCK = threading.Condition()
_REGISTRY: dict[Any, _ResourceEntry] = {}


class _ResourceEntry:
    """One generation. Retiring it is separate from releasing the last screen."""

    def __init__(self, close: Callable[[Any], Any] | None = None) -> None:
        self.initialized = self.building = self.retired = False
        self.users = 0
        self.value: Any = None
        self.close = close

    def borrow(self) -> Any:
        # Called under the registry lock. A screen can use a value repeatedly.
        screen = _active.get()
        if screen is not None and self not in screen.resources:
            screen.resources.add(self)
            self.users += 1
        return self.value

    def retain(self) -> None:
        with _REGISTRY_LOCK:
            self.users += 1

    def release(self) -> None:
        with _REGISTRY_LOCK:
            self.users -= 1
        self.dispose()

    def dispose(self, *, force: bool = False) -> None:
        with _REGISTRY_LOCK:
            if not self.retired or not self.initialized or (self.users and not force):
                return
            value, self.value, self.initialized = self.value, None, False
        if self.close is not None:
            Context().run(self.close, value)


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
    # Do not inherit application ContextVars, command privileges or mounted owners.
    def initialize() -> T:
        building_shared.set(True)
        value = factory()
        if isinstance(value, Signal):
            raise ReactiveError("@p.resource cannot return a session signal.")
        if inspect.isawaitable(value):
            if inspect.iscoroutine(value):
                value.close()
            raise TypeError("@p.resource factories must be synchronous.")
        return value

    return Context().run(initialize)


def clear_resources(*, force: bool = False) -> None:
    """Unpublish immediately. Old screens keep their leases until disposal."""
    with _REGISTRY_LOCK:
        entries = list(_REGISTRY.values())
        _REGISTRY.clear()
        for entry in entries:
            entry.retired = True
        _REGISTRY_LOCK.notify_all()
    for entry in entries:
        with suppress(Exception):
            entry.dispose(force=force)


atexit.register(clear_resources, force=True)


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
        if inspect.iscoroutinefunction(factory) or inspect.iscoroutinefunction(close):
            raise TypeError("@p.resource factory and close must be synchronous.")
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

    def __call__(self) -> T:
        with _REGISTRY_LOCK:
            entry = _REGISTRY.get(self._key)
            if entry is None:
                entry = _ResourceEntry(self._close)
                _REGISTRY[self._key] = entry
            elif entry.close is None:
                entry.close = self._close
            if entry.building and building_shared.get():
                raise ReactiveError("Recursive or concurrent @p.resource dependency.")
            _REGISTRY_LOCK.wait_for(lambda: not entry.building or entry.retired)
            if entry.retired:
                raise ReactiveError("@p.resource was cleared during initialization.")
            if entry.initialized:
                return entry.borrow()  # type: ignore[no-any-return]
            entry.building = True
        try:
            value = _call_factory(self._factory)
        except BaseException:
            with _REGISTRY_LOCK:
                entry.building = False
                _REGISTRY_LOCK.notify_all()
            raise
        with _REGISTRY_LOCK:
            entry.value, entry.initialized, entry.building = value, True, False
            _REGISTRY_LOCK.notify_all()
            if not entry.retired:
                return entry.borrow()  # type: ignore[no-any-return]
        entry.dispose()
        raise ReactiveError("@p.resource was cleared during initialization.")

    def clear(self) -> None:
        """Unpublish this generation. Close it once its last screen releases it."""
        with _REGISTRY_LOCK:
            entry = _REGISTRY.pop(self._key, None)
            if entry is None:
                return
            entry.retired = True
            _REGISTRY_LOCK.notify_all()
        entry.dispose()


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
