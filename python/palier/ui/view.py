"""Structural reads remount a single owned branch, not its surrounding script."""

from __future__ import annotations

import inspect
from collections.abc import Callable
from typing import Any

from ..reactive import Owner, ReactiveError, Signal, State
from ..reactive.owner import current_owner
from ..reactive.signal import _Pending, structural_reads
from .screen import current


class _RetryGuard(BaseException):
    """Discard a provisional failed mount without emitting an incident."""


def _render_guard(render: Callable[[], None], key: int, owner: Owner, reads: dict[Signal[Any], int]) -> None:
    token = structural_reads.set((owner, reads))
    try:
        render()
    except Exception:
        if owner.runtime._retry_guard(key, owner, reads):
            raise _RetryGuard from None
        raise
    finally:
        structural_reads.reset(token)


class _Branch:
    def __init__(self, render: Callable[[], None]) -> None:
        self.screen = current()
        self.render = render
        self.parent = current_owner()
        self.child: Owner | None = None
        self.reads: dict[Signal[Any], int] = {}
        self.key = next(self.parent.runtime._ids)
        self.position = self.screen.reserve()
        self.path = self.screen.recovery.identity("view", getattr(render, "__qualname__", "view"))
        self.parents = self.screen.parents.copy()
        self.parent._bindings.callback(self.discard)

    def discard(self) -> None:
        for source in self.reads:
            source._structures.pop(self.key, None)
        self.parent._deferred_structures.pop(self.key, None)
        self.reads.clear()
        if self.child is not None:
            self.child.dispose()
            self.child = None

    def update(self) -> Callable[[], None] | None:
        if self.parent.disposed:
            return None  # An outer branch unmounted this listener in the same tick.
        runtime = self.parent.runtime
        if runtime._guard_changed(self.key, self.child, self.reads):
            self.discard()
            return self.mount
        return None

    def mount(self) -> None:
        if self.parent.disposed:
            return
        screen = self.screen
        old_prefix, old_parents = screen.prefix, screen.parents
        screen.prefix, screen.parents = self.position, self.parents.copy()
        try:
            try:
                with screen.mount(self.parent, path=self.path) as self.child:
                    _render_guard(self.render, self.key, self.child, self.reads)
            except _RetryGuard:
                self.child = None
                self.reads.clear()
                self.parent.runtime.schedule_mount(self.key, self.mount)
                return
            except (_Pending, Exception, SystemExit) as exc:  # noqa: BLE001 - replace only this branch
                # A failed mount has already disposed all partial controls and
                # jobs. Retain the live guard reads to allow a later recovery.
                self.parent.runtime._abort_guard(self.key, self.reads)
                waiting = isinstance(exc, _Pending)
                if waiting and not any(s.status == "pending" and not s.owner.disposed for s in self.reads):
                    exc = ReactiveError("Declare the pending source above @view or pass it to a leaf.")
                    waiting = False
                with screen.mount(self.parent, path=self.path) as self.child:
                    if waiting:
                        screen.element("spinner", {"body": "Chargement…" if screen.french else "Loading…"})
                    else:
                        screen.failure(exc)
            self.reads = {s: v for s, v in self.reads.items() if not s.owner.disposed}
            self.child.guards = tuple(s.id for s in self.reads)
            for source in self.reads:
                source._structures[self.key] = (self.parent, self.update)
        finally:
            screen.prefix, screen.parents = old_prefix, old_parents


class _RetainedPanel:
    """Mount a panel lazily on first visit, then suspend it while hidden."""

    def __init__(self, render: Callable[[], None], active: State[int], index: int) -> None:
        self.screen = current()
        self.render = render
        self.active = active
        self.index = index
        self.parent = current_owner()
        self.child: Owner | None = None
        self.reads: dict[Signal[Any], int] = {}
        self.failed = False
        self.key = next(self.parent.runtime._ids)
        self.position = self.screen.reserve()
        self.path = self.screen.recovery.identity("view", getattr(render, "__qualname__", "view"))
        self.screen.recovery.unvisited.add(self.path + "/")
        self.parents = self.screen.parents.copy()
        self.parent._bindings.callback(self.discard)

    def _clear_reads(self) -> None:
        for source in self.reads:
            if source is not self.active:
                source._structures.pop(self.key, None)
        self.reads.clear()

    def _dispose_child(self) -> None:
        self._clear_reads()
        self.failed = False
        if self.child is not None:
            self.child.dispose()
            self.child = None

    def discard(self) -> None:
        self.screen.recovery.unvisited.discard(self.path + "/")
        self.active._structures.pop(self.key, None)
        self.parent._deferred_structures.pop(self.key, None)
        self._dispose_child()

    def update(self) -> Callable[[], None] | None:
        if self.parent.disposed:
            return None
        self.active._pull()
        if self.active.peek() != self.index:
            if self.child is not None:
                if self.failed:
                    self._dispose_child()
                else:
                    self.child._suspend()
            return None
        if self.child is None:
            return self.mount
        runtime = self.parent.runtime
        if self.failed or runtime._guard_changed(self.key, self.child, self.reads):
            self._dispose_child()
            return self.mount
        if self.child._suspended and (turn := self.parent.runtime._turn) is not None:
            self.child._resume(turn)
        return None

    def mount(self) -> None:
        if self.parent.disposed:
            return
        self.active._pull()
        self.active._structures[self.key] = (self.parent, self.update)
        if self.active.peek() != self.index:
            return
        screen = self.screen
        screen.recovery.unvisited.discard(self.path + "/")
        old_prefix, old_parents = screen.prefix, screen.parents
        screen.prefix, screen.parents = self.position, self.parents.copy()
        self.failed = False
        try:
            try:
                with screen.mount(self.parent, path=self.path) as self.child:
                    _render_guard(self.render, self.key, self.child, self.reads)
            except _RetryGuard:
                self.child = None
                self.reads.clear()
                self.parent.runtime.schedule_mount(self.key, self.mount)
                return
            except (_Pending, Exception, SystemExit) as exc:  # noqa: BLE001 - replace only this branch
                self.parent.runtime._abort_guard(self.key, self.reads)
                waiting = isinstance(exc, _Pending)
                if waiting and not any(s.status == "pending" and not s.owner.disposed for s in self.reads):
                    exc = ReactiveError("Declare the pending source above @view or pass it to a leaf.")
                    waiting = False
                self.failed = True
                with screen.mount(self.parent, path=self.path) as self.child:
                    if waiting:
                        screen.element("spinner", {"body": "Chargement…" if screen.french else "Loading…"})
                    else:
                        screen.failure(exc)
            self.reads = {s: v for s, v in self.reads.items() if s is not self.active and not s.owner.disposed}
            self.child.guards = (self.active.id, *(s.id for s in self.reads))
            for source in self.reads:
                source._structures[self.key] = (self.parent, self.update)
        finally:
            screen.prefix, screen.parents = old_prefix, old_parents


def retained_panel(render: Callable[[], None], active: State[int], index: int) -> None:
    """Mount a panel lazily on first visit and suspend reactivity while hidden."""
    panel = _RetainedPanel(render, active, index)
    panel.parent.runtime.schedule_mount(panel.key, panel.mount)


def view(render: Callable[[], None]) -> Callable[[], None]:
    """Mount a conditional subtree. Only direct signal reads change its structure."""
    if inspect.iscoroutinefunction(render) or inspect.isasyncgenfunction(render):
        raise TypeError("@view is synchronous. Declare async work with @query or @stream.")
    branch = _Branch(render)
    branch.parent.runtime.schedule_mount(branch.key, branch.mount)
    return render
