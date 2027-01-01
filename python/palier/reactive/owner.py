"""Lifetimes of mounted subtrees, independent of the UI and the worker."""

from __future__ import annotations

from collections.abc import Callable
from contextvars import ContextVar
from functools import partial
from typing import TYPE_CHECKING, Any

from .._cleanup import finish_all

if TYPE_CHECKING:
    from .scheduler import Runtime, _Turn
    from .signal import Derived, StructuralUpdate


class ReactiveError(RuntimeError):
    """A violation of the reactive execution contract."""


building_shared: ContextVar[bool] = ContextVar("palier_building_shared", default=False)
acting: ContextVar[Owner | None] = ContextVar("palier_acting", default=None)
mounting: ContextVar[Owner | None] = ContextVar("palier_mounting", default=None)
evaluating: ContextVar[Derived[Any] | None] = ContextVar("palier_evaluating", default=None)


def current_owner() -> Owner:
    owner = mounting.get()
    if owner is None or not owner._mounting:
        raise ReactiveError("Declare reactive values inside a Runtime.mount() scope.")
    owner.runtime._check_idle()
    owner._check_live()
    return owner


class _Callbacks:
    """Detach once, then run in reverse registration order."""

    def __init__(self) -> None:
        self._items: list[Callable[[], Any]] = []

    def callback(self, fn: Callable[..., Any], /, *args: Any, **kwargs: Any) -> None:
        self._items.append(partial(fn, *args, **kwargs))

    def close(self) -> None:
        items, self._items = self._items, []
        with finish_all() as step:
            for fn in reversed(items):
                step(fn)


class Owner:
    """A mounted scope lives until disposal, not just until the end of its block."""

    def __init__(self, runtime: Runtime, parent: Owner | None) -> None:
        self.runtime = runtime
        self.parent = parent
        self.island: str = parent.island if parent is not None else ""
        self.id = next(runtime._ids)
        self.guards: tuple[int, ...] = ()
        self.disposed = False
        self._mounting = True
        self._suspended = False
        self._pause_count: int = parent._pause_count if parent is not None else 0
        self._children: dict[int, Owner] = {}
        self._bindings = _Callbacks()
        self._cleanup = _Callbacks()
        self._on_suspend_hooks: list[Callable[[], None]] = []
        self._on_resume_hooks: list[Callable[[], None]] = []
        self._deferred_sinks: dict[int, tuple[Any, ...]] = {}
        self._deferred_structures: dict[int, tuple[Owner, StructuralUpdate]] = {}
        self._domain_rules: set[int] = set()
        if parent is not None:
            parent._children[self.id] = self
        if runtime._turn is not None:
            runtime._turn.structural = True
        runtime._owners[self.id] = self

    @property
    def suspended(self) -> bool:
        return self._pause_count > 0

    def _check_live(self) -> None:
        if self.disposed:
            raise ReactiveError("This reactive scope has been disposed.")

    def _check_access(self) -> None:
        if building_shared.get():
            raise ReactiveError("@p.resource cannot access session state.")
        # A command has no mounting owner. Its callback still belongs to the
        # island which declared it, including for non-tracking reads.
        reader = evaluating.get()
        caller = reader.owner if reader is not None else mounting.get() or acting.get()
        if caller is not None and caller.island != self.island:
            raise ReactiveError("A chat block cannot access external state. Capture a value instead.")

    def _check_source(self, source: Owner) -> None:
        """A longer-lived node must never cache a value from a removed branch."""
        source._check_live()
        if self.runtime is not source.runtime:
            raise ReactiveError("Reactive values cannot cross sessions.")
        if self.island != source.island:
            raise ReactiveError("A chat block cannot depend on external state. Capture a value instead.")
        scope: Owner | None = self
        while scope is not None:
            if scope is source:
                return
            scope = scope.parent
        raise ReactiveError("Declare shared state in a common parent scope.")

    def on_cleanup(self, callback: Callable[[], None]) -> None:
        self.runtime._check_idle()
        self._check_live()
        self._cleanup.callback(callback)

    def on_suspend(self, callback: Callable[[], None]) -> None:
        self.runtime._check_idle()
        self._check_live()
        self._on_suspend_hooks.append(callback)

    def on_resume(self, callback: Callable[[], None]) -> None:
        self.runtime._check_idle()
        self._check_live()
        self._on_resume_hooks.append(callback)

    def _suspend(self) -> None:
        if self.disposed or self._suspended:
            return
        self._suspended = True
        if self.runtime._turn is not None:
            self.runtime._turn.structural = True
        hooks: list[Callable[[], None]] = []

        def walk(node: Owner) -> None:
            node._pause_count += 1
            if node._pause_count == 1:
                hooks.extend(node._on_suspend_hooks)
            for child in tuple(node._children.values()):
                walk(child)

        walk(self)
        for callback in hooks:
            callback()

    def _resume(self, turn: _Turn) -> None:
        if self.disposed or not self._suspended:
            return
        self._suspended = False
        if self.runtime._turn is not None:
            self.runtime._turn.structural = True
        hooks: list[Callable[[], None]] = []

        def walk(node: Owner) -> None:
            node._pause_count -= 1
            if node._pause_count == 0:
                if node._deferred_sinks:
                    turn.resumed.update(node._deferred_sinks)
                    node._deferred_sinks.clear()
                if node._deferred_structures:
                    turn.deferred_structures.update(node._deferred_structures)
                    node._deferred_structures.clear()
                if node._domain_rules:
                    turn.domains.update(node._domain_rules)
                hooks.extend(node._on_resume_hooks)
            for child in tuple(node._children.values()):
                walk(child)

        walk(self)
        for callback in hooks:
            callback()

    def dispose(self) -> None:
        if self.disposed:
            return
        self.runtime._check_idle()
        self._dispose()

    def _dispose(self) -> None:
        # A cancellation hook may itself change a still-mounted ancestor.
        # Detach the entire subtree before calling any bindings or hooks.
        detached: list[Owner] = []
        self._detach(detached)
        with finish_all() as step:
            for node in reversed(detached):
                step(node._bindings.close)
            for node in reversed(detached):
                step(node._cleanup.close)

    def _detach(self, detached: list[Owner]) -> None:
        if self.disposed:
            return
        if self.runtime._turn is not None:
            self.runtime._turn.structural = True
        self.disposed = True
        del self.runtime._owners[self.id]
        if self.parent is not None:
            del self.parent._children[self.id]
            self.parent = None
        detached.append(self)
        for child in tuple(self._children.values()):
            child._detach(detached)
        self._deferred_sinks.clear()
        self._deferred_structures.clear()
        self._domain_rules.clear()
        self._on_suspend_hooks.clear()
        self._on_resume_hooks.clear()
