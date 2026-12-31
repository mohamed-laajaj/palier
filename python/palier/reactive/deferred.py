"""Transport-free contract for async sources: pending, replace, settle, detach."""

from __future__ import annotations

from collections.abc import Callable
from typing import Generic, TypeVar
from weakref import ref

from .signal import _EMPTY, _PENDING, Signal

T = TypeVar("T")


class Request(Generic[T]):
    """Single-use completion. A driver holding this ticket cannot pin a session."""

    def __init__(self, source: Deferred[T]) -> None:
        self._source = ref(source)

    def resolve(self, value: T) -> bool:
        return self._finish(value, None)

    def reject(self, error: Exception) -> bool:
        return self._finish(_EMPTY, error)

    def _finish(self, value: object, error: Exception | None) -> bool:
        source = self._source()
        if source is None:
            return False
        runtime = source.owner.runtime
        runtime._check_thread()
        if source.owner.disposed or source._request is not self:
            runtime.work.discarded_results += 1
            return False
        runtime._check_idle()
        source._request = source._cancel = None
        runtime._commit({source: (value, error)})
        return True


class Deferred(Signal[T]):
    """A query adapter starts requests and returns completions on the session thread."""

    kind = "deferred"

    def __init__(self) -> None:
        super().__init__(_PENDING)
        self._request: Request[T] | None = None
        self._cancel: Callable[[], None] | None = None
        self.owner.on_cleanup(self._detach)

    def _detach(self) -> None:
        # A driver can synchronously finish in its cancel hook. Revoke first.
        cancel = self._cancel
        self._request = self._cancel = None
        if cancel is not None:
            cancel()

    def start(self, *, cancel: Callable[[], None] | None = None) -> Request[T]:
        self.owner._check_live()
        runtime = self.owner.runtime
        runtime._check_idle()
        self._detach()
        request = Request(self)
        self._request, self._cancel = request, cancel
        runtime._commit({self: (_PENDING, None)})
        return request
