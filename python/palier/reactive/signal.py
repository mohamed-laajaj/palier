"""Typed callable references. Only reads during a calculation create edges."""

from __future__ import annotations

import os
import sys
from collections.abc import Callable, Iterator
from contextvars import ContextVar
from copy import copy
from datetime import date, datetime
from decimal import Decimal
from inspect import (
    isasyncgen,
    isasyncgenfunction,
    isawaitable,
    iscoroutine,
    iscoroutinefunction,
)
from pathlib import Path
from struct import pack
from time import perf_counter_ns
from typing import Any, Generic, Literal, TypeVar, cast

from ..diagnostics import Failure, Refusal, follow, freeze_failure
from .owner import Owner, ReactiveError, current_owner, evaluating

_PALIER_PKG_PREFIX = os.path.normpath(str(Path(__file__).resolve().parents[1])) + os.sep


def _caller_label(fn: Callable[..., Any] | None) -> tuple[str | None, str | None]:
    """Capture user function name and basename:line in O(1) without stack walks or full paths."""
    code = getattr(fn, "__code__", None)
    if code is None:
        return None, None
    filename = code.co_filename
    if not filename or os.path.normpath(filename).startswith(_PALIER_PKG_PREFIX):
        return None, None
    base = filename if filename.startswith("<") else os.path.basename(filename)
    location = f"{base}:{code.co_firstlineno}"
    raw_name = (getattr(fn, "__qualname__", None) or code.co_name or "").split("<locals>.")[-1]
    name = None if raw_name in ("", "<lambda>", "<module>") else raw_name
    return name, location

T = TypeVar("T")
_EMPTY = object()
_PENDING = object()
_COLD_UNWIND_DEPTH = 80


class _ColdPullNeeded(BaseException):
    """Unwind a deep cold-evaluation chunk so the outer trampoline runs iteratively."""

    __slots__ = ("suspended", "target")

    def __init__(self, target: Derived[Any]) -> None:
        self.target = target
        self.suspended: list[Derived[Any]] = []
structural_reads: ContextVar[tuple[Owner, dict[Signal[Any], int]] | None] = ContextVar(
    "palier_structure", default=None
)
# Only the synchronous command dispatcher may read without subscribing.
command_runtime: ContextVar[Any] = ContextVar("palier_command_runtime", default=None)
# Set while an async @p.command coroutine runs outside the session thread.
async_command: ContextVar[bool] = ContextVar("palier_async_command", default=False)
StructuralUpdate = Callable[[], Callable[[], None] | None]

_SIGNAL_TEXT = (
    "A signal is a reference, not a value. Pass it to an output, "
    "read signal() inside @p.derived or @p.view, or use repr(signal) for debugging."
)
_ASYNC_COMMAND_READ = (
    "An async @p.command cannot read live signals or state. "
    "Pass values via p.button(..., args=(...)), read a ready @p.query with query(), "
    "return a value for command.result, or use a synchronous @p.command."
)
_ASYNC_COMMAND_WRITE = (
    "An async @p.command cannot mutate state. "
    "Return a value to expose it via command.result, refresh reads with "
    "@p.command(invalidates=[...]), or use a synchronous @p.command."
)


class ValuePending(Refusal, ReactiveError):
    public = "This value is pending."


class _Pending(BaseException):
    """Suspend a formula without falling into an application's except Exception."""


class _LiveGuardRead(BaseException):
    """Retry an effectful structural read outside a prospective menu snapshot."""


def _safe_scalar_types() -> tuple[type, ...]:
    sel_mod = sys.modules.get("palier.dataset.selection")
    pred_cls = getattr(sel_mod, "_Predicate", None)
    if pred_cls is None:
        return (bool, int, str, bytes, date, type(None))
    return (bool, int, str, bytes, date, pred_cls, type(None))


def _same(before: object, after: object, depth: int = 0, budget: list[int] | None = None) -> bool:
    # Never ask an array, a frame or user code to compute a truth value. An
    # explicit write of an opaque payload is a new revision, even on aliasing.
    kind = type(before)
    if kind is not type(after):
        return False
    if kind is bool or kind is int or kind is str or kind is bytes or before is None:
        return before == after
    if kind is date:
        return before == after
    if kind is datetime:
        # Do not call a user-defined tzinfo. Equal instants can display differently.
        a, b = cast(datetime, before), cast(datetime, after)
        return a.tzinfo is b.tzinfo and a.fold == b.fold and a.replace(tzinfo=None) == b.replace(tzinfo=None)
    if kind is Decimal:
        return cast(Decimal, before).as_tuple() == cast(Decimal, after).as_tuple()
    sel_mod = sys.modules.get("palier.dataset.selection")
    if sel_mod is not None:
        if kind is sel_mod._Predicate:
            return before == after
        if kind is sel_mod.Selection:
            left_sel, right_sel = cast(Any, before), cast(Any, after)
            return left_sel.empty == right_sel.empty and _same(left_sel.keys, right_sel.keys, depth + 1, budget)
    if kind is tuple:
        left, right = cast(tuple[Any, ...], before), cast(tuple[Any, ...], after)
        if budget is None:
            budget = [256]
        if depth >= 8 or len(left) != len(right) or len(left) > budget[0]:
            return False
        budget[0] -= len(left)
        return all(_same(x, y, depth + 1, budget) for x, y in zip(left, right, strict=True))
    if kind is dict:
        # Never swallow in-place mutations (d["k"] = 2; s.set(d)): compare only distinct dicts.
        if before is after:
            return False
        left_map, right_map = cast(dict[Any, Any], before), cast(dict[Any, Any], after)
        if budget is None:
            budget = [256]
        if depth >= 8 or len(left_map) != len(right_map) or len(left_map) > budget[0]:
            return False
        budget[0] -= len(left_map)
        safe = _safe_scalar_types()
        if not (all(type(k) in safe for k in left_map) and all(type(k) in safe for k in right_map)):
            return False
        # Insertion order is observable (e.g. headers, serialization).
        return all(
            type(k) is type(other) and k == other and _same(v, value, depth + 1, budget)
            for (k, v), (other, value) in zip(left_map.items(), right_map.items(), strict=True)
        )
    if kind is frozenset:
        left_set, right_set = cast(frozenset[Any], before), cast(frozenset[Any], after)
        if budget is None:
            budget = [256]
        if depth >= 8 or len(left_set) != len(right_set) or len(left_set) > budget[0]:
            return False
        budget[0] -= len(left_set)
        safe = _safe_scalar_types()
        if not (all(type(x) in safe for x in left_set) and all(type(y) in safe for y in right_set)):
            return False
        return {(type(x), x) for x in left_set} == {(type(y), y) for y in right_set}
    if kind is float:
        return pack("d", before) == pack("d", after)
    return before is after and before is _PENDING


EqualsFn = Callable[[Any, Any], bool] | Literal[False] | None


class Signal(Generic[T]):
    kind = "state"
    _label: str | None = None
    _location: str | None = None

    def __init__(self, value: object, *, equals: EqualsFn = None) -> None:
        if equals is not None and equals is not False and not callable(equals):
            raise TypeError("equals must be None, False, or a callable(before, after).")
        self.owner = current_owner()
        runtime = self.owner.runtime
        self.id = next(runtime._ids)
        self.version = 0
        self._value = value
        self._equals: EqualsFn = equals
        self._stale = False
        self._error: tuple[Exception, Failure | None, BaseException | None] | None = None
        self._users: set[Derived[Any]] = set()
        self._sinks: dict[int, tuple[Owner, Callable[[], None], bool]] = {}
        self._structures: dict[int, tuple[Owner, StructuralUpdate]] = {}
        runtime._nodes[self.id] = self
        self.owner._bindings.callback(self._release)

    def _release(self) -> None:
        del self.owner.runtime._nodes[self.id]
        self.owner.runtime._tick.forget(self.id)
        self._value, self._error = _EMPTY, None
        self._sinks.clear()
        self._structures.clear()
        self._users.clear()

    def __bool__(self) -> bool:
        raise ReactiveError("A signal is a reference. Use signal() inside @derived.")

    def __str__(self) -> str:
        raise ReactiveError(_SIGNAL_TEXT)

    def __format__(self, spec: str) -> str:
        raise ReactiveError(_SIGNAL_TEXT)

    def __call__(self) -> T:
        reader = evaluating.get()
        if reader is not None and reader in reader.owner.runtime._path:
            owner, inputs = reader.owner, reader._inputs
        elif reader is None and (structural := structural_reads.get()) is not None:
            branch, inputs = structural
            owner = current_owner()
            ancestor: Owner | None = self.owner
            while ancestor is not None:
                if ancestor is branch:
                    raise ReactiveError(
                        "A @view cannot read its own local signal to decide its structure. "
                        "Move the signal above @view, use a nested @view, or pass the reference to a leaf."
                    )
                ancestor = ancestor.parent
        elif reader is None and command_runtime.get() is self.owner.runtime:
            return self.peek()
        elif async_command.get():
            raise ReactiveError(_ASYNC_COMMAND_READ)
        else:
            raise ReactiveError("Use signal() inside @derived or @view, or signal.peek() for a snapshot.")
        owner._check_source(self.owner)
        if reader is None and (turn := owner.runtime._turn) is not None and turn.rendering is not None:
            view = turn.guard_choices.get(turn.rendering)
            if turn.rendering not in turn.checked_guards and (view is not None or owner._domain_rules):
                return owner.runtime._guard_read(self, view, lambda: self._read(inputs), owner)
        return self._read(inputs)

    def _guard_stamp(self) -> tuple[int, str, object]:
        self._pull()
        return self.version, self.status, self._value

    def _read(self, inputs: dict[Signal[Any], int]) -> T:
        self._pull()
        inputs[self] = self.version
        if self._value is _PENDING:
            raise _Pending
        return self._result()

    def peek(self) -> T:
        """Read the committed snapshot. Never silently omit a dependency."""
        if async_command.get():
            raise ReactiveError(_ASYNC_COMMAND_READ)
        self.owner._check_live()
        self.owner._check_access()
        self.owner.runtime._check_thread()
        if evaluating.get() is not None:
            raise ReactiveError("Use signal() instead of peek() inside @derived.")
        self._pull()
        if self._value is _PENDING:
            raise ValuePending
        return self._result()

    def _result(self) -> T:
        if self._error is not None:
            error, incident, cause = self._error
            # Raising the cached instance attaches the reader's traceback to
            # it, pinning even disposed children and their captured payloads.
            try:
                failure = copy(error)
            except Exception:  # noqa: BLE001 - custom exceptions need not be copyable
                failure = error
            if failure is error:
                failure, cause = ReactiveError(f"Calculation {self.id} failed."), error
            raise follow(failure, incident, cause)
        return cast(T, self._value)

    def _pull(self) -> None:
        """Sources are already current; a derived node validates its dependencies."""

    def _diagnostics(self) -> dict[str, Any]:
        """Only fixed-vocabulary metadata, never a value or exception."""
        return {}

    def _equal(self, before: object, after: object) -> bool:
        if before is _EMPTY or after is _EMPTY or before is _PENDING or after is _PENDING:
            return before is after and before is _PENDING
        if self._equals is False:
            return False
        if self._equals is not None:
            return bool(self._equals(before, after))
        return _same(before, after)

    def _replace(self, value: object, error: Exception | None = None) -> bool:
        if error is None and self._error is None and self._equal(self._value, value):
            return False
        self._value = value
        # Bind the occurrence to this revision, including through rollback.
        # Another formula may raise the same instance before our readers run.
        if error is None:
            self._error = None
        else:
            self._error = (error, freeze_failure(error), error.__cause__)
        self.version += 1
        return True

    @property
    def status(self) -> str:
        if self._error is not None:
            return "failed"
        if self._value is _PENDING:
            return "pending"
        return "cold" if self._value is _EMPTY else "ready"


class State(Signal[T]):
    """A signal you can write: read it with x(), write x.set(value) in a command.

    p.state and the controls return one.
    """
    def __init__(self, value: T, *, equals: EqualsFn = None) -> None:
        super().__init__(value, equals=equals)
        self._guards: list[tuple[Owner, Callable[[T], T]]] = []

    def _pull(self) -> None:
        runtime = self.owner.runtime
        if (turn := runtime._turn) is not None and turn.previewing is not None:
            runtime._project_choice(self, turn, turn.previewing)

    def _guard(self, check: Callable[[T], T]) -> None:
        owner = current_owner()
        owner._check_source(self.owner)
        entry = (owner, check)
        self._guards.append(entry)
        owner._bindings.callback(self._guards.remove, entry)

    def set(self, value: T) -> None:
        if async_command.get():
            raise ReactiveError(_ASYNC_COMMAND_WRITE)
        self.owner._check_live()
        self.owner._check_access()
        if command_runtime.get() is self.owner.runtime:
            for owner, check in self._guards:
                if not owner.suspended:
                    value = check(value)
        self.owner.runtime._write(self, value)


class Derived(Signal[T]):
    """Push marks a possible change. Pull proves it before running Python."""

    kind = "derived"

    def __init__(self, compute: Callable[[], T], *, equals: EqualsFn = None) -> None:
        if iscoroutinefunction(compute) or isasyncgenfunction(compute):
            raise ReactiveError("@derived is synchronous; read an async source instead.")
        super().__init__(_EMPTY, equals=equals)
        self._compute: Callable[[], T] | None = compute
        self._label, self._location = _caller_label(compute)
        self._inputs: dict[Signal[Any], int] = {}
        self._dirty = True
        self.executions = 0
        self.last_ns = 0

    def _release(self) -> None:
        for source in self._inputs:
            source._users.discard(self)
        self._inputs.clear()
        self._compute = None
        super()._release()

    def _pull(self) -> None:
        runtime = self.owner.runtime
        turn = runtime._turn
        previewing = turn is not None and turn.previewing is not None
        if not self._dirty and not previewing:
            return
        path = runtime._path
        # Iterative post-order traversal over already-recorded inputs avoids
        # RecursionError on deep derived chains while preserving exact read order.
        frames: list[list[Any]] = []

        def raise_cycle(node: Derived[Any]) -> None:
            # Do not install the back edge. Subscribe the failed read to the
            # guards that led here so even the innermost node can recover.
            chain = list(path)
            cycle = chain[chain.index(node) :]
            reader = evaluating.get()
            if reader is not None:
                for member in cycle:
                    for source, version in member._inputs.items():
                        if source not in path:
                            reader._inputs.setdefault(source, version)
            ids = " -> ".join(str(member.id) for member in (*cycle, node))
            raise ReactiveError(f"Reactive dependency cycle: {ids}.")

        def prepare(node: Derived[Any]) -> bool:
            if previewing:
                if node.kind not in ("derived", "options"):
                    raise _LiveGuardRead
                if node not in turn.undo:  # type: ignore[union-attr]
                    turn.remember(node)  # type: ignore[union-attr]
                    node._dirty = True
            if not node._dirty:
                return False
            if turn is not None:
                turn.remember(node)
            if node in path:
                raise_cycle(node)
            return True

        def run_cold(root: Derived[Any]) -> None:
            if runtime._cold_depth >= _COLD_UNWIND_DEPTH:
                raise _ColdPullNeeded(root)
            if runtime._cold_depth > 0:
                path[root] = None
                runtime._cold_depth += 1
                try:
                    root._evaluate()
                    root._dirty = False
                except _ColdPullNeeded as exc:
                    exc.suspended.append(root)
                    raise
                except BaseException:
                    path.pop(root, None)
                    raise
                else:
                    path.pop(root, None)
                finally:
                    runtime._cold_depth -= 1
                return

            # Top-level cold trampoline: unwind deep chains in fixed-depth chunks
            # so cold pulls never hit RecursionError while preserving cycle tracking.
            work: list[tuple[Derived[Any], bool]] = [(root, False)]
            try:
                while work:
                    current, resumed = work.pop()
                    if not resumed:
                        if not prepare(current):
                            continue
                        path[current] = None
                    runtime._cold_depth = 1
                    try:
                        current._evaluate()
                        current._dirty = False
                    except _ColdPullNeeded as exc:
                        work.append((current, True))
                        for suspended in reversed(exc.suspended):
                            work.append((suspended, True))
                        work.append((exc.target, False))
                    except BaseException:
                        path.pop(current, None)
                        raise
                    else:
                        path.pop(current, None)
                    finally:
                        runtime._cold_depth = 0
            finally:
                for leftover, resumed in work:
                    if resumed:
                        path.pop(leftover, None)

        def enter(node: Derived[Any]) -> None:
            if not prepare(node):
                return
            if not node.executions:
                run_cold(node)
                return
            path[node] = None
            frames.append([node, iter(node._inputs.items()), None])

        try:
            enter(self)
            while frames:
                frame = frames[-1]
                node: Derived[Any] = frame[0]
                it: Iterator[tuple[Signal[Any], int]] = frame[1]
                pending: tuple[Signal[Any], int] | None = frame[2]
                if pending is not None:
                    frame[2] = None
                    src, expected = pending
                    if src.version != expected:
                        frames.pop()
                        try:
                            node._evaluate()
                            node._dirty = False
                        finally:
                            del path[node]
                        continue
                nxt = next(it, None)
                if nxt is None:
                    frames.pop()
                    runtime._tick.skipped.add(node.id)
                    node._dirty = False
                    del path[node]
                    continue
                source, version = nxt
                if source in path:
                    # Check the live branch, not a back edge from an older tick.
                    frames.pop()
                    try:
                        node._evaluate()
                        node._dirty = False
                    finally:
                        del path[node]
                    continue
                if isinstance(source, Derived):
                    if source._dirty or previewing:
                        frame[2] = (source, version)
                        enter(source)
                        continue
                else:
                    source._pull()
                if source.version != version:
                    frames.pop()
                    try:
                        node._evaluate()
                        node._dirty = False
                    finally:
                        del path[node]
        finally:
            while frames:
                leftover: Derived[Any] = frames.pop()[0]
                path.pop(leftover, None)

    def _read_stale(self) -> bool:
        return any(source._stale for source in self._inputs)

    def _evaluate(self) -> None:
        compute = self._compute
        if compute is None:
            raise ReactiveError("Cannot evaluate a disposed calculation.")
        previous, self._inputs = self._inputs, {}
        token = evaluating.set(self)
        start = perf_counter_ns()
        try:
            value = compute()
            if isawaitable(value) or isasyncgen(value):
                if iscoroutine(value):
                    value.close()
                raise ReactiveError("@derived must return a value, not an awaitable or async stream.")
        except _ColdPullNeeded:
            self._inputs = previous
            raise
        except _Pending:
            changed = self._replace(_PENDING)
        except Exception as exc:  # noqa: BLE001 - cache and propagate application errors to readers
            changed = self._replace(_EMPTY, exc)
        else:
            changed = self._replace(value)
        finally:
            self.last_ns = perf_counter_ns() - start
            evaluating.reset(token)
            # Even a pending or failed formula has inputs that can wake it up.
            for source in previous.keys() - self._inputs.keys():
                source._users.discard(self)
            for source in self._inputs.keys() - previous.keys():
                source._users.add(self)
        # A revalidation can return the very same scalar. Publish the end
        # of its stale state even when ordinary value equality cuts off.
        stale = self.status == "ready" and self._read_stale()
        if self._stale != stale:
            self._stale = stale
            if not changed:
                self.version += 1
                changed = True
        self.executions += 1
        tick = self.owner.runtime._tick
        tick.evaluated.add(self.id)
        if changed:
            tick.changed.add(self.id)


def watch(source: Signal[T], publish: Callable[[T], Any]) -> None:
    """Bind one leaf to the current scope; suppress pending and unchanged values."""
    observe(source, lambda: publish(source._result()))


def observe(source: Signal[Any], notify: Callable[[], None], *, pending: bool = False) -> None:
    """Schedule a renderer after stabilization, even if the new value is an error.

    Unlike a value consumer, a renderer can replace a failed leaf with an error
    and keep its binding, so a later valid input repairs that same leaf.
    """
    owner = current_owner()
    owner._check_source(source.owner)
    runtime = owner.runtime
    key = next(runtime._ids)

    def detach() -> None:
        source._sinks.pop(key, None)
        owner._deferred_sinks.pop(key, None)
        runtime._sink_stamps.pop(key, None)

    runtime._observe((key, source, owner, notify, pending))
    source._sinks[key] = (owner, notify, pending)
    owner._bindings.callback(detach)
