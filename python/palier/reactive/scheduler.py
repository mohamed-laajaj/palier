"""One synchronous writer per session. A background result enters as a new tick."""

from __future__ import annotations

from collections.abc import Callable, Container, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from itertools import count
from threading import get_ident
from typing import Any

from .._cleanup import finish_all
from ..diagnostics import report
from .owner import Owner, ReactiveError, current_owner, evaluating, mounting
from .signal import Derived, Signal, State, StructuralUpdate, structural_reads
from .trace import Tick, Work, snapshot

_Writes = dict[Signal[Any], tuple[object, Exception | None]]
_Binding = tuple[int, Signal[Any], Owner, Callable[[], None], bool]
_Rule = tuple[Owner, State[Any], Derived[Any], Callable[[], Any]]
_Stamp = tuple[int, str, bool]


@dataclass(slots=True)
class _Turn:
    """Work discovered while mounting a screen or updating it in a single commit."""

    domains: set[int] = field(default_factory=set)
    origins: dict[int, int] = field(default_factory=dict)
    rendering: int | None = None
    mounts: dict[int, Callable[[], None]] = field(default_factory=dict)
    deferred_structures: dict[int, tuple[Owner, StructuralUpdate]] = field(default_factory=dict)
    writes: _Writes = field(default_factory=dict)
    initial: dict[int, _Binding] = field(default_factory=dict)
    resumed: dict[int, _Binding] = field(default_factory=dict)
    # Copy only the metadata of touched nodes, never application values.
    undo: dict[Signal[Any], tuple[Any, ...]] = field(default_factory=dict)
    structural: bool = False
    publishing: bool = False

    def record_origin(self, key: int) -> None:
        # A remounted nested view gets a new ID, but shares its outer guard's
        # feedback budget. Its own key still decides its lifetime.
        if self.rendering is not None:
            self.origins[key] = self.origins.get(self.rendering, self.rendering)

    def remember(self, node: Signal[Any]) -> None:
        if node in self.undo or self.publishing:
            return
        before: tuple[Any, ...] = (node._value, node._error, node.version, node._stale)
        if isinstance(node, Derived):
            before += (node._inputs, node._dirty, node.executions, node.last_ns)
        self.undo[node] = before

    def rollback(self) -> None:
        for node, before in self.undo.items():
            if node.owner.disposed:
                continue
            node._value, node._error, node.version, node._stale = before[:4]
            if isinstance(node, Derived):
                previous = before[4]
                for source in node._inputs.keys() - previous.keys():
                    source._users.discard(node)
                for source in previous.keys() - node._inputs.keys():
                    source._users.add(node)
                node._inputs, node._dirty, node.executions, node.last_ns = before[4:]


class Runtime:
    def __init__(self) -> None:
        self._thread = get_ident()
        self._ids = count(1)
        self._owners: dict[int, Owner] = {}
        self._view_keys: dict[Owner, int] = {}
        self._nodes: dict[int, Signal[Any]] = {}
        self._path: dict[Derived[Any], None] = {}
        self._staged: _Writes | None = None
        self._turn: _Turn | None = None
        self._publishing = False
        self._domains: dict[int, _Rule] = {}
        self._sink_stamps: dict[int, _Stamp] = {}
        self._closed = False
        self.failure: str | None = None
        self.revision = 0
        self._tick = Tick()
        self.work = Work()

    def _check_thread(self) -> None:
        if get_ident() != self._thread:
            raise ReactiveError("Dispatch this operation to the session thread.")

    def _check_idle(self, *, allow_batch: bool = False) -> None:
        self._check_thread()
        if self._closed:
            raise ReactiveError("This runtime is closed.")
        if evaluating.get() is not None or self._publishing:
            raise ReactiveError("Cannot mutate the graph during calculation or publication.")
        if not allow_batch and self._staged is not None:
            raise ReactiveError("Only state writes can be batched.")

    @contextmanager
    def mount(self, *, parent: Owner | None = None) -> Iterator[Owner]:
        """Bind declarations to a persistent subtree. Roll back a failed mount."""
        self._check_idle()
        active = mounting.get()
        if parent is None and active is not None and active.runtime is self and active._mounting:
            parent = active
        if parent is not None:
            if parent.runtime is not self:
                raise ReactiveError("Owners cannot cross sessions.")
            parent._check_live()
        owner = Owner(self, parent)
        if self._turn is not None and self._turn.rendering is not None:
            self._view_keys[owner] = self._turn.rendering
            owner._bindings.callback(self._view_keys.pop, owner)
        token = mounting.set(owner)
        try:
            yield owner
        except BaseException:
            try:
                owner._dispose()
            except Exception as cleanup_exc:  # noqa: BLE001 - preserve initial mount failure; report cleanup error
                report(cleanup_exc)
            raise
        finally:
            owner._mounting = False
            mounting.reset(token)

    @contextmanager
    def _open_turn(self) -> Iterator[_Turn]:
        self._turn = turn = _Turn()
        try:
            yield turn
        finally:
            self._turn = None

    @contextmanager
    def initial_mount(self) -> Iterator[Owner]:
        """Declare the whole screen, then stabilize its first snapshot at revision zero."""
        if self._turn is not None or self._owners or self.revision:
            raise ReactiveError("An initial mount requires a fresh runtime.")
        with self.mount() as root, self._open_turn() as turn:
            yield root
            self._stabilize([], turn)

    def schedule_mount(self, key: int, render: Callable[[], None]) -> None:
        """Wait for the enclosing declaration's domains before reading structural guards."""
        turn = self._turn
        if turn is None:
            raise ReactiveError("Declare views inside a screen mount.")
        turn.mounts[key] = render
        turn.record_origin(key)

    def unsettled(self) -> set[Signal[Any]]:
        """Return states whose current value is not yet a binding default."""
        turn = self._turn
        if turn is None:
            return set()
        return turn.writes.keys() | {self._domains[key][1] for key in turn.domains if key in self._domains}

    def close(self) -> None:
        if self._closed:
            return
        self._check_idle()
        self._closed = True
        with finish_all() as step:
            for owner in reversed(tuple(self._owners.values())):
                if owner.parent is None:
                    step(owner._dispose)

    @contextmanager
    def batch(self) -> Iterator[None]:
        """Nested savepoints. Reads see the last committed snapshot until exit."""
        self._check_idle(allow_batch=True)
        outer = self._staged
        writes: _Writes = {}
        self._staged = writes
        try:
            yield
        finally:
            self._staged = outer
        # A raised exception skips this block; staged changes are then discarded.
        if outer is None:
            self._commit(writes)
        else:
            outer.update(writes)

    def _write(self, source: Signal[Any], value: object) -> None:
        self._check_idle(allow_batch=True)
        if structural_reads.get() is not None:
            raise ReactiveError("A view cannot write state during rendering. Use a command.")
        if self._staged is None:
            self._commit({source: (value, None)})
        else:
            self._staged[source] = (value, None)

    def constrain(
        self, target: State[Any], domain: Derived[Any], normalize: Callable[[Any, Any], Any]
    ) -> None:
        """Stabilize a bound state before any consumer sees a changed domain."""
        owner = current_owner()
        owner._check_source(target.owner)
        owner._check_source(domain.owner)

        def proposed() -> Any:
            domain._pull()
            old = target.peek()
            if domain.status != "ready" or domain._stale:
                return old
            return normalize(domain.peek(), old)

        key = next(self._ids)
        self._domains[key] = (owner, target, domain, proposed)
        owner._domain_rules.add(key)

        def drop_domain() -> None:
            self._domains.pop(key, None)
            owner._domain_rules.discard(key)

        owner._bindings.callback(drop_domain)
        if self._turn is not None:
            # Wait for sibling menus and for failed mounts to detach. A new
            # domain may already have been pulled by a structural read.
            self._turn.domains.add(key)
            self._turn.record_origin(key)
            return
        initial = proposed()
        if initial is not target.peek():
            self._commit({target: (initial, None)})

    def mount_batch(self, render: Callable[[], None]) -> None:
        """Mount deferred subtrees in one session transaction."""
        self._check_idle()
        if self._turn is not None:
            raise ReactiveError("Cannot nest a structural commit.")
        self._commit({}, render)

    def _commit(self, writes: _Writes, render: Callable[[], None] | None = None) -> None:
        if self._turn is not None:
            # A cleanup hook can update a surviving ancestor. Finish detaching
            # the old subtree before following any of its dependencies.
            self._turn.writes.update(writes)
            return
        previous, revision = self._tick, self.revision
        with self._open_turn() as turn:
            try:
                for node in writes:
                    turn.remember(node)
                stack = [node for node, (value, error) in writes.items() if node._replace(value, error)]
                self._tick = Tick(changed={node.id for node in stack})
                if render is not None:
                    self.schedule_mount(next(self._ids), render)
                elif not stack:
                    return
                self.revision += 1
                self._stabilize(stack, turn)
            except BaseException:
                # A listener can fail *after* observing a committed value. Do
                # not undo a published tick or run cleanup callbacks twice.
                if not turn.publishing:
                    turn.rollback()
                    self._tick, self.revision = previous, revision
                    if turn.structural:
                        self.failure = "A view could not be committed. Open a new session."
                raise

    def _domain_phase(self, targets: set[State[Any]], structures: Container[int]) -> tuple[set[State[Any]], set[int]]:
        """Settle a guard's inputs, decide its owner's lifetime, then normalize its controls."""
        if not targets or not self._view_keys or (not structures and len(targets) == 1):
            return targets, set()
        owners = {target: {owner for owner, _ in target._guards if not owner.suspended} for target in targets}
        normalizes: dict[Signal[Any], set[State[Any]]] = {}
        for owner, target, domain, _ in self._domains.values():
            if not owner.suspended:
                normalizes.setdefault(domain, set()).add(target)
                if target in owners:
                    owners[target].add(owner)
        guarded: dict[int, set[State[Any]]] = {}
        for target, scopes in owners.items():
            for scope in scopes:
                ancestor: Owner | None = scope
                while ancestor is not None:
                    key = self._view_keys.get(ancestor)
                    if key is not None:
                        guarded.setdefault(key, set()).add(target)
                    ancestor = ancestor.parent

        ready = targets.copy()
        if guarded and len(targets) > 1:
            # A correction on one selection may close a sibling's menu, even
            # when its guard has not yet been notified. Follow metadata only.
            for target in targets:
                pending: set[Signal[Any]] = {target}
                seen = pending.copy()
                while pending:
                    source = pending.pop()
                    for key in source._structures.keys() & guarded.keys():
                        ready.difference_update(guarded[key] - {target})
                    readers = (source._users | normalizes.get(source, set())) - seen
                    pending.update(readers)
                    seen.update(readers)
        # Cyclic constraints use the existing bounded correction policy.
        ready = ready or targets.copy()
        decide = {key for key, bound in guarded.items() if key in structures and not ready.isdisjoint(bound)}
        for key in decide:
            ready.difference_update(guarded[key])
        return ready, decide

    def _stabilize(self, stack: list[Signal[Any]], turn: _Turn) -> None:
        tick = self._tick
        bindings: dict[int, _Binding] = {}
        structures: dict[int, tuple[Owner, StructuralUpdate]] = {}
        corrected: dict[tuple[int, int], set[int]] = {}
        # Finish the entire push before pulling any leaf, including diamonds
        # reached by more than one source. Unobserved computations stay lazy.
        while stack or turn.domains or turn.writes or turn.mounts or turn.deferred_structures or structures:
            for node, (value, error) in turn.writes.items():
                turn.remember(node)
                if not node.owner.disposed and node._replace(value, error):
                    tick.changed.add(node.id)
                    stack.append(node)
            turn.writes.clear()
            changed = set(stack)
            while stack:
                node = stack.pop()
                for skey, (sowner, sfn) in node._structures.items():
                    if sowner.suspended:
                        sowner._deferred_structures[skey] = (sowner, sfn)
                    else:
                        structures[skey] = (sowner, sfn)
                for key, (sowner, fn, pending) in node._sinks.items():
                    binding = (key, node, sowner, fn, pending)
                    if sowner.suspended:
                        sowner._deferred_sinks[key] = binding
                    else:
                        bindings[key] = binding
                for user in node._users:
                    if not user._dirty:
                        turn.remember(user)
                        user._dirty = True
                        tick.invalidated.add(user.id)
                        stack.append(user)
            structures.update(turn.deferred_structures)
            turn.deferred_structures.clear()
            due: dict[int, _Rule] = {}
            for rule, (downer, target, domain, propose) in self._domains.items():
                if downer.suspended:
                    continue
                if rule not in turn.domains and not domain._dirty and target not in changed:
                    continue
                # A child can further narrow a still-mounted parent's domain.
                # But replacing a rule via its own guard must not reset its
                # correction budget just because it now has a fresh ID.
                slot = (turn.origins.get(rule, rule), target.id)
                previous = corrected.get(slot)
                if previous and (rule in previous or any(old not in self._domains for old in previous)):
                    continue
                due[rule] = self._domains[rule]
            ready, decide = self._domain_phase({target for _, target, _, _ in due.values()}, structures)
            turn.domains.clear()
            for rule, (_, target, _, propose) in due.items():
                if target not in ready:
                    turn.domains.add(rule)
                    continue
                turn.remember(target)
                value = propose()
                if value is not target.peek() and target._replace(value):
                    slot = (turn.origins.get(rule, rule), target.id)
                    corrected.setdefault(slot, set()).add(rule)
                    tick.changed.add(target.id)
                    stack.append(target)
            if stack or (turn.domains and not decide):
                continue
            # Release *all* old keys first: sibling branches can exchange a
            # control. Decide a constraint's lifetime before applying it, but
            # leave unrelated guards and new mounts behind stable domains.
            for key in sorted(decide or structures):
                sowner, sfn = structures.pop(key)
                if sowner.disposed:
                    continue
                if sowner.suspended:
                    sowner._deferred_structures[key] = (sowner, sfn)
                    continue
                mount = sfn()
                if mount is not None:
                    turn.mounts[key] = mount
            # A dispose or resume hook may enqueue writes or domain checks.
            # Propagate them before mounting newly active views.
            if turn.writes or turn.domains:
                continue
            # Children declared by this wave wait for their own parent domains.
            mounts, turn.mounts = turn.mounts, {}
            for key, render in sorted(mounts.items()):
                turn.rendering = key
                render()
            turn.rendering = None

        bindings.update(turn.resumed)
        bindings.update(turn.initial)
        live: list[_Binding] = []
        for b in sorted(bindings.values()):
            if b[0] not in b[1]._sinks:
                continue
            if b[2].suspended:
                b[2]._deferred_sinks[b[0]] = b
            else:
                live.append(b)
        turn.publishing = True
        turn.undo.clear()
        self._publish(live, initial=turn.initial, resumed=turn.resumed)

    def _observe(self, binding: _Binding) -> None:
        # A newly mounted leaf needs its first value even if its source did
        # not change. Do not start a query with an intermediate selection.
        if self._turn is not None:
            self._turn.initial[binding[0]] = binding
        else:
            self._publish([binding], initial=(binding[0],))

    def _publish(
        self, bindings: list[_Binding], *, initial: Container[int], resumed: Container[int] = ()
    ) -> None:
        self._publishing = True
        errors: list[Exception] = []
        failed: set[int] = set()
        try:
            for _, source, _, _, _ in bindings:
                source._pull()
            for key, source, _, publish, pending in bindings:
                stamp = (source.version, source.status, source._stale)
                if key in initial:
                    pass
                elif key in resumed:
                    if self._sink_stamps.get(key) == stamp:
                        continue
                elif source.id not in self._tick.changed:
                    continue
                if source.status == "pending" and not pending:
                    continue
                self._sink_stamps[key] = stamp
                try:
                    publish()
                    self._tick.published.add(source.id)
                except Exception as exc:  # noqa: BLE001 - re-raise after unrelated leaves have settled
                    if source.status == "failed":
                        if source.id in failed:
                            continue
                        failed.add(source.id)
                    errors.append(exc)
        finally:
            self._publishing = False
        if len(errors) == 1:
            raise errors[0]
        if errors:
            raise ExceptionGroup("Reactive publication failed", errors)

    def counts(self) -> tuple[int, int, int]:
        """Changed sources + evaluated formulas, visited nodes, live graph size."""
        tick = self._tick
        ran = len(tick.evaluated | tick.changed)
        return ran, ran + len(tick.skipped), len(self._nodes)

    def inspect(self) -> dict[str, Any]:
        """Return a detached, value-free snapshot of the live graph and last tick."""
        self._check_thread()
        return snapshot(self)
