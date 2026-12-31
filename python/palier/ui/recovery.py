"""Committed user state, independent of whether a browser event can be replayed."""

from __future__ import annotations

import json
import math
from collections import Counter
from datetime import date, datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from ..dataset import ALL, NULL, Selection
from ..dataset.selection import _Predicate
from ..reactive import Owner, State
from ..reactive.owner import current_owner

if TYPE_CHECKING:
    from .screen import Control, Screen

LIMIT = 65536
_SKIPPED = "!skipped"


class PackedLimitError(ValueError):
    """The typed snapshot exceeds its traversal or serialized byte budget."""


def _pack(
    value: Any, depth: int = 0, budget: list[int] | None = None, *, finite_decimals: bool = False,
) -> Any:
    """JSON with a closed type vocabulary. Never pickle app objects or files."""
    # Limit traversal too: a small graph of aliased lists can expand exponentially.
    if budget is None:
        budget = [LIMIT]
    budget[0] -= 1 + (len(value) if type(value) is str else 0)
    if budget[0] < 0:
        raise PackedLimitError("Value budget exceeded.")
    if depth > 12:
        raise ValueError
    kind = type(value)
    if (
        value is None
        or kind in (int, str, bool)
        or (kind is float and math.isfinite(value))
    ):
        return value
    if kind in (date, datetime):
        return [kind.__name__, value.isoformat()]
    if kind is Decimal:
        if finite_decimals and not value.is_finite():
            raise ValueError
        text = str(value)
        budget[0] -= len(text)
        if budget[0] < 0:
            raise PackedLimitError("Value budget exceeded.")
        return ["decimal", text]

    def child(item: Any) -> Any:
        return _pack(item, depth + 1, budget, finite_decimals=finite_decimals)

    if kind is _Predicate:
        return ["predicate", value.value]
    if kind is Selection:
        return ["selection", [child(value.keys), value.empty]]
    if kind in (tuple, list, dict):
        if len(value) > budget[0]:
            raise PackedLimitError("Value budget exceeded.")
        if kind is dict:
            if not all(type(k) is str for k in value):
                raise ValueError
            budget[0] -= sum(map(len, value))
            return ["dict", {k: child(v) for k, v in value.items()}]
        return [kind.__name__, [child(v) for v in value]]
    raise ValueError


def _unpack(raw: Any, depth: int = 0) -> Any:
    if depth > 12:
        raise ValueError
    if not isinstance(raw, list):
        if (
            raw is None
            or type(raw) in (str, int, bool)
            or (type(raw) is float and math.isfinite(raw))
        ):
            return raw
        raise ValueError
    tag, data = raw
    if tag == "date":
        return date.fromisoformat(data)
    if tag == "datetime":
        return datetime.fromisoformat(data)
    if tag == "decimal":
        return Decimal(data)
    if tag == "predicate":
        if data == "all":
            return ALL
        if data == "null":
            return NULL
        raise ValueError
    if tag == "selection":
        return Selection(_unpack(data[0], depth + 1), data[1])
    if tag == "dict" and isinstance(data, dict):
        return {k: _unpack(v, depth + 1) for k, v in data.items()}
    if tag in ("tuple", "list") and isinstance(data, list):
        items = [_unpack(v, depth + 1) for v in data]
        return items if tag == "list" else tuple(items)
    raise ValueError


class Recovery:
    def __init__(self) -> None:
        self.pending: dict[str, Any] = {}
        self.unvisited: set[str] = set()
        self._deferred: set[str] = set()
        self.fields: dict[str, tuple[Owner, str, Control]] = {}
        self.states: dict[State[Any], tuple[str, type]] = {}
        self.unnamed: set[State[Any]] = set()
        self.paths: dict[Owner, str] = {}
        self.ordinals: dict[Owner, Counter[str]] = {}
        self.warning = False

    def discard_unmatched(self) -> None:
        """At idle, keep only fields of a declared, not-yet-mounted retained panel."""
        if not self.pending:
            return
        prefixes = tuple(self.unvisited)
        for key in list(self.pending):
            if key.startswith(prefixes):
                self._deferred.add(key)
            else:
                self.pending.pop(key)
                self._deferred.discard(key)
                self.warning = True

    def begin(self, owner: Owner, path: str) -> None:
        self.paths[owner] = path
        self.ordinals[owner] = Counter()
        owner._bindings.callback(self.paths.pop, owner, None)
        owner._bindings.callback(self.ordinals.pop, owner, None)

    def identity(self, kind: str, label: str, key: str | None = None) -> str:
        owner = current_owner()
        path = self.paths[owner]
        if key is not None and not path and kind != "state":
            return "k:" + key
        base = json.dumps([kind, key, label if key is None else ""], ensure_ascii=False)
        counts = self.ordinals[owner]
        if kind == "state" and key is not None and counts[base]:
            raise ValueError(f"Duplicate state key: {key!r}.")
        counts[base] += 1
        return f"{path}/{base}:{counts[base]}"

    def field(self, ident: str, kind: str, ctrl: Control) -> None:
        if ctrl.disabled or current_owner().island:
            return
        owner = current_owner()
        self.fields[ident] = (owner, kind, ctrl)
        owner._bindings.callback(self.fields.pop, ident, None)

    def state(self, source: State[Any], key: str | None, url: str | None) -> None:
        if key is not None and (not isinstance(key, str) or not key.strip()):
            raise ValueError("State key must be a non-empty string.")
        owner = current_owner()
        if owner.island:
            return
        name = self.identity("state", url or "", key)
        if not self.paths[owner] and key is None and not url:
            self.unnamed.add(source)
        self.states[source] = (name, type(source.peek()))
        owner._bindings.callback(self.states.pop, source, None)

    def names(self, namespace: dict[str, Any]) -> None:
        # A top-level variable name survives insertions/reordering. A user key
        # takes precedence. No namespace or frame is retained.
        for name, value in namespace.items():
            if type(value) is State and value in self.unnamed:
                self.states[value] = ("s:" + name, self.states[value][1])
                self.unnamed.remove(value)
        self.unnamed.clear()

    def save(self) -> dict[str, Any]:
        saved: dict[str, Any] = {}
        used = 64

        def add(key: str, item: Any) -> None:
            nonlocal used
            size = len(json.dumps({key: item}, allow_nan=False))
            if used + size > LIMIT:
                saved[_SKIPPED] = True
                return
            used += size
            saved[key] = item

        # A SQL-dependent branch may not be mounted yet when the worker
        # publishes its first checkpoint. Keep the unconsumed committed fields.
        for key, item in self.pending.items():
            add(key, item)
        represented: set[State[Any]] = set()
        for key, (owner, kind, control) in self.fields.items():
            try:
                raw = control.encode(control.state.peek())
                if raw is not None:
                    add(key, [kind, raw])
                    if control.state.owner is owner:
                        represented.add(control.state)
            except (TypeError, ValueError, RuntimeError, OverflowError):
                saved[_SKIPPED] = True
        for state, (name, default) in self.states.items():
            # A control in a child cannot restore a parent guard before
            # that guard decides whether the child will be mounted.
            if state in represented or not state.version:
                continue
            try:
                add(name, ["state", default.__name__, _pack(state.peek())])
            except (TypeError, ValueError, RuntimeError, OverflowError):
                saved[_SKIPPED] = True
        return saved

    def apply(self, screen: Screen, owner: Owner) -> None:
        # Inside the mounting owner's turn. In particular, restore the
        # parent guard before its child controls even exist.
        if not self.pending and not screen.urls.initial:
            return
        if self.pending.pop(_SKIPPED, False):
            self.warning = True
        initial = screen.urls.initial_values()
        for state, (name, default) in self.states.items():
            if state.owner is not owner or name not in self.pending:
                continue
            record = self.pending.pop(name)
            try:
                marker, typename, raw = record
                if marker != "state" or typename != default.__name__:
                    raise ValueError
                value = _unpack(raw)
                for check in screen.active_bindings(state):
                    check(value)
                initial[state] = value
            except (ValueError, TypeError, IndexError, ArithmeticError, RuntimeError):
                self.warning = True
        for name, (field_owner, kind, ctrl) in self.fields.items():
            if field_owner is not owner or name not in self.pending:
                continue
            try:
                old_kind, raw = self.pending.pop(name)
                if name in self._deferred:
                    self._deferred.discard(name)
                    # A hidden field may share a parent state that has since
                    # been restored or edited from another page.
                    if ctrl.state.owner is not owner and ctrl.state.version:
                        continue
                if old_kind != kind:
                    raise ValueError
                value = ctrl.decode(raw)
                for check in screen.active_bindings(ctrl.state):
                    check(value)
                initial[ctrl.state] = value
            except (ValueError, TypeError, IndexError, ArithmeticError, RuntimeError):
                self.warning = True
        if initial:
            with screen.runtime.batch():
                for state, value in initial.items():
                    state.set(value)
