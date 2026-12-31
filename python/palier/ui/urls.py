"""URL bindings are opt-in. The browser never supplies a Python identity or a command."""

from __future__ import annotations

import json
import math
from datetime import date
from typing import TYPE_CHECKING, Any

from ..reactive import State
from ..reactive.owner import current_owner

if TYPE_CHECKING:
    from .screen import Control, Screen


class UrlBindings:
    def __init__(self, screen: Screen) -> None:
        self.screen = screen
        self.fields: dict[str, tuple[Control, Any]] = {}
        self.initial: dict[str, Any] = {}

    def initial_values(self) -> dict[State[Any], Any]:
        # Views can mount after the root, e.g. after a loading guard.
        # Consume a link once, never on a later remount of the same field.
        registered = self.initial.keys() & self.fields.keys()
        return self.decode(
            {key: self.initial.pop(key) for key in registered}, reset=False
        )

    def add(self, name: str, control: Control) -> None:
        if current_owner().island:
            raise ValueError("A chat block cannot modify page URL bindings.")
        if (
            not isinstance(name, str)
            or not name.strip()
            or name in self.fields
            or name == "sid"
        ):
            raise ValueError("Expected a unique URL parameter, other than sid.")
        if control.disabled or self.screen.form is not None:
            raise ValueError("URL parameters require independent, enabled controls.")
        self.fields[name] = control, control.state.peek()
        current_owner()._bindings.callback(self.fields.pop, name, None)

    def decode(self, query: dict[str, Any], *, reset: bool) -> dict[State[Any], Any]:
        changes: dict[State[Any], Any] = {}
        for name, (control, default) in self.fields.items():
            raw = query.get(name)
            try:
                if raw is None:
                    if not reset:
                        continue
                    value = default
                else:
                    if not isinstance(raw, list) or not all(
                        isinstance(s, str) for s in raw
                    ):
                        continue
                    sample = control.encode(control.state.peek())
                    if isinstance(sample, list):
                        value = control.decode(raw)
                    elif len(raw) != 1:
                        continue
                    else:
                        value = control.decode(
                            json.loads(raw[0])
                            if type(sample) in (int, float, bool)
                            else raw[0]
                        )
                for check in self.screen.active_bindings(control.state):
                    check(value)
                changes[control.state] = value
            except (TypeError, ValueError, OverflowError, RuntimeError):
                continue
        return changes

    def params(self) -> dict[str, list[str]]:
        result: dict[str, list[str]] = {}
        for name, (control, _) in self.fields.items():
            try:
                value = control.encode(control.state.peek())
            except (TypeError, ValueError, RuntimeError):
                continue
            if value is not None:
                values = value if isinstance(value, list) else [value]
                result[name] = [
                    v if isinstance(v, str) else json.dumps(v) for v in values
                ]
        return result


def bind_state(name: str, state: State[Any], default: Any) -> None:
    from .screen import Control, current

    kind = type(default)
    if kind not in (int, float, bool, str, date):
        raise TypeError("URL state requires a scalar string, boolean, number or date.")

    def decode(value: Any) -> Any:
        if kind is date and isinstance(value, str):
            return date.fromisoformat(value)
        if kind is float and type(value) is int:
            value = float(value)
        if type(value) is not kind or (kind is float and not math.isfinite(value)):
            raise ValueError("Invalid URL state.")
        return value

    current().urls.add(
        name,
        Control(state, decode, lambda v: v.isoformat() if kind is date else v, False),
    )
