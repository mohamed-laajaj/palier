"""Typed controls. The browser sends wire values, never Python objects or code."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from datetime import date as Date
from math import isclose, isfinite
from typing import Any, Literal, TypeVar, overload

from ..dataset import ALL, NULL, Selection
from ..reactive import Derived, Signal, State
from ..reactive.signal import _Pending
from ..validation import _between, _number, _numeric_scalar, _options, _string
from .screen import Control, Props, current

T = TypeVar("T")
Number = int | float


def _control(
    kind: str,
    label: str,
    initial: T,
    decode: Callable[[Any], T],
    props: Props,
    *,
    bind: State[T] | None,
    key: str | None,
    span: int | None,
    disabled: bool,
    encode: Callable[[T], Any] | None = None,
    url: str | None = None,
    secret: bool = False,
) -> State[T]:
    screen = current()
    if bind is not None and not isinstance(bind, State):
        raise TypeError("bind requires a writable state.")
    state = bind if bind is not None else State(initial)
    wire = encode or decode

    def checked(value: T) -> T:
        if kind == "multiselect":
            value = _reset_choice(value, initial.empty)  # type: ignore[attr-defined]
        wire(value)
        return value

    state._guard(checked)
    # A named control can be replaced by a different branch using the same
    # key. Do not replay an old event on its replacement. Secret fields never
    # persist to browser storage or server recovery checkpoints.
    replayable = not secret and not (screen.prefix and key is not None)
    control = Control(state, decode, wire, disabled, replayable=replayable)
    if not replayable:
        props["replayable"] = False
    if bind is None:
        wire(initial)

    def render(fields: Props) -> Props:
        fields["value"] = wire(fields["value"])
        return fields

    screen.element(
        kind,
        {**props, "label": label, "value": state, "disabled": disabled},
        control=control,
        render=render,
        key=key,
        span=span,
    )
    if screen.form is None and not secret:
        screen.recovery.field(screen.recovery.identity(kind, label, key), kind, control)
    if url is not None:
        screen.urls.add(url, control)
    if bind is not None:
        screen.bound_defaults.append(control)
    return state


def _numeric(
    kind: str,
    label: str,
    low: Number | None,
    high: Number | None,
    initial: Number,
    step: Number | None,
    bind: State[Any] | None,
    key: str | None,
    span: int | None,
    disabled: bool,
    url: str | None,
) -> State[Number]:
    if bind is not None:
        if not isinstance(bind, State):
            raise TypeError("bind requires a writable state.")
        initial = bind.peek()
    control = f"{'slider' if kind == 'slider' else 'number'}({label!r})"
    initial, low, high, step = map(_numeric_scalar, (initial, low, high, step))
    dtype = float if any(type(n) is float for n in (initial, low, high, step)) else int
    if low is not None:
        low = _number(low, dtype, name=f"{control} min")
    if high is not None:
        high = _number(high, dtype, name=f"{control} max")
    if low is not None and high is not None and low > high:
        raise ValueError(f"{control}: min ({low}) must be <= max ({high}).")
    if step is None:
        step = 1 if dtype is int else 0.01
    step = _number(step, dtype, name=f"{control} step")
    if step <= 0:
        raise ValueError(f"{control}: step must be positive (got {step}).")

    def decode(value: Any) -> Number:
        number: Number = _number(value, dtype, name=control)
        _between(number, low, high, name=control)
        # An HTML range input rounds off-grid values silently. A number field
        # permits manual entries off the +/- step grid.
        if kind == "slider" and low is not None:
            distance = number - low
            if dtype is int:
                aligned = distance % step == 0
            else:
                ticks = distance / step
                aligned = isfinite(ticks) and isclose(ticks, round(ticks), rel_tol=0, abs_tol=1e-8)
            if not aligned:
                raise ValueError(
                    f"{control}: value {number} is not on the slider step grid (min={low}, step={step})."
                )
        return number

    return _control(
        kind,
        label,
        decode(initial) if bind is None else initial,
        decode,
        {"min": low, "max": high, "step": step, **({"integer": True} if kind == "number_input" and dtype is int else {})},
        bind=bind,
        key=key,
        span=span,
        disabled=disabled,
        url=url,
    )


def slider(
    label: str,
    min: Number = 0,
    max: Number = 100,
    value: Number | None = None,
    step: Number | None = None,
    *,
    bind: State[Any] | None = None,
    key: str | None = None,
    span: int | None = None,
    disabled: bool = False,
    url: str | None = None,
) -> State[Number]:
    """Numeric slider. Returns a state: pass it to outputs, or read n() in p.derived.

    Without value it starts at min. It holds a float if value, min, max or step is a float,
    otherwise an int. A value outside the bounds, or off the step grid counted from min, is
    refused. With bind=, the bound state supplies the value.

    Example:

        n = p.slider("Quantity", 1, 100, 4)
        p.metric("Total", p.derived(lambda: n() * 25))
    """
    return _numeric(
        "slider", label, min, max, min if value is None else value, step, bind, key, span, disabled, url
    )


def number(
    label: str,
    value: Number | None = None,
    *,
    min: Number | None = None,
    max: Number | None = None,
    step: Number | None = None,
    bind: State[Any] | None = None,
    key: str | None = None,
    span: int | None = None,
    disabled: bool = False,
    url: str | None = None,
) -> State[Number]:
    """Numeric field for a typed value. Returns a state.

    Without value it starts at min, else at 0 (at max when max is negative). The int or float
    rule is the one of p.slider. A typed value need not fall on step, the field's increment,
    but one outside min and max is refused.
    """
    if value is None:
        value = min if min is not None else (max if max is not None and max < 0 else 0)
    return _numeric("number_input", label, min, max, value, step, bind, key, span, disabled, url)


def toggle(
    label: str,
    value: bool = False,
    *,
    bind: State[bool] | None = None,
    key: str | None = None,
    span: int | None = None,
    disabled: bool = False,
    url: str | None = None,
) -> State[bool]:
    """On/off switch. Returns a boolean state.

    To show or hide content, read it inside @p.view: reading it at the top level raises.

    Example:

        details = p.toggle("Details")

        @p.view
        def panel():
            if details():
                p.text("Shown while the switch is on.")
    """
    def decode(raw: Any) -> bool:
        if type(raw) is not bool:
            raise ValueError("Expected a boolean.")
        return raw

    return _control("toggle", label, value, decode, {}, bind=bind, key=key, span=span, disabled=disabled, url=url)


def input(
    label: str,
    value: str = "",
    *,
    placeholder: str | None = None,
    max_chars: int | None = None,
    secret: bool = False,
    bind: State[str] | None = None,
    key: str | None = None,
    span: int | None = None,
    disabled: bool = False,
    url: str | None = None,
) -> State[str]:
    """Single-line text field. Returns a string state.

    Text longer than max_chars is refused. secret=True masks input as a password field
    and never stores its value in the URL, session storage or recovery checkpoints.
    url= copies the value into the page address, so never use it for private data.
    """
    if type(secret) is not bool:
        raise TypeError("secret must be a boolean.")
    if secret and url is not None:
        raise ValueError("secret=True cannot be combined with url=.")
    props: Props = {"placeholder": placeholder, "max_chars": max_chars}
    if secret:
        props["type"] = "password"
        props["autocomplete"] = "off"
    return _control(
        "text_input",
        label,
        value,
        lambda raw: _string(raw, max_chars),
        props,
        bind=bind,
        key=key,
        span=span,
        disabled=disabled,
        url=url,
        secret=secret,
    )


def _reset_choice(value: Any, empty: Literal["all", "none"]) -> Any:
    # An empty reset takes the bound filter's policy, never broadening an
    # empty="none" menu to all rows. Non-empty policies must match.
    if isinstance(value, Selection) and not value.keys and value.empty != empty:
        return Selection((), empty)
    return _multiple_choice(value, empty)


def _multiple_choice(value: Any, empty: Literal["all", "none"]) -> Selection[Any]:
    if not isinstance(value, Selection) or value.empty != empty:
        raise ValueError("Bind a matching Selection to a multiple control.")
    return value


class _Choices:
    def __init__(
        self,
        options: Iterable[Any],
        multiple: bool,
        empty: Literal["all", "none"],
        *,
        french: bool = False,
        name: str = "",
    ) -> None:
        # Keep literal "None", "All"/"Tous" and "NULL" selectable alongside
        # None, p.ALL and p.NULL. Internal prefix markers never reach the browser.
        def tag(item: Any) -> str:
            if item is None:
                return "-"
            if item is ALL:
                return "*"
            if item is NULL:
                return "~"
            return "+" + str(item)

        self.name = name
        self.items, encoded = _options(options, tag, name=name)
        if multiple and "*" in encoded:
            raise ValueError("p.ALL is not an option of a multiple select; use an empty selection with empty='all' instead.")
        self.labels = [raw[1:] for raw in encoded]
        taken = {raw[1:] for raw in encoded if raw.startswith("+")}
        self.null_label = "None"
        if "-" in encoded:
            while self.null_label in taken:
                self.null_label = "NULL" if self.null_label == "None" else f"({self.null_label})"
            self.labels[encoded.index("-")] = self.null_label
            taken.add(self.null_label)
        self.all_label = "Tous" if french else "All"
        if "*" in encoded:
            while self.all_label in taken:
                self.all_label = f"({self.all_label})"
            self.labels[encoded.index("*")] = self.all_label
            taken.add(self.all_label)
        self.null_predicate_label = "NULL"
        if "~" in encoded:
            while self.null_predicate_label in taken:
                self.null_predicate_label = f"({self.null_predicate_label})"
            self.labels[encoded.index("~")] = self.null_predicate_label
            taken.add(self.null_predicate_label)
        self.values = dict(zip(self.labels, self.items, strict=True))
        self.multiple: bool = multiple
        self.empty: Literal["all", "none"] = empty

    def _decode(self, raw: Any) -> Any:
        if isinstance(raw, str):
            if raw in self.values:
                return self.values[raw]
            # Accept the alternate locale label ("All" <-> "Tous") for p.ALL links when unambiguous.
            if ALL in self.items and raw in ("All", "Tous") and self.all_label in self.values:
                return ALL
        prefix = f"{self.name}: " if self.name else ""
        shown = ", ".join(repr(lbl) for lbl in self.labels[:8])
        if len(self.labels) > 8:
            shown += f", ... ({len(self.labels)} total)"
        expected = f" Expected one of: {shown}." if shown else ""
        raise ValueError(f"{prefix}Unknown selection {raw!r}.{expected}")

    def _encode(self, chosen: Any) -> str:
        if chosen is None:
            raw = self.null_label
        elif chosen is ALL:
            raw = self.all_label
        elif chosen is NULL:
            raw = self.null_predicate_label
        else:
            raw = str(chosen)
        candidate = self._decode(raw)
        if candidate is not chosen and (type(candidate) is not type(chosen) or candidate != chosen):
            prefix = f"{self.name}: " if self.name else ""
            raise ValueError(f"{prefix}Invalid default selection {chosen!r}; pass one of the declared options.")
        return raw

    def decode(self, raw: Any) -> Any:
        if not self.multiple:
            return self._decode(raw)
        if not isinstance(raw, list) or not all(isinstance(item, str) for item in raw):
            raise ValueError("Expected a list of selections.")
        if len(raw) != len(set(raw)):
            raise ValueError("Duplicate selection.")
        return Selection(tuple(self._decode(item) for item in raw), self.empty)

    def encode(self, chosen: Any) -> str | list[str]:
        if not self.multiple:
            return self._encode(chosen)
        labels = [self._encode(item) for item in _multiple_choice(chosen, self.empty)]
        if len(labels) != len(set(labels)):
            raise ValueError("Duplicate selection.")
        return labels

    def _contains(self, value: Any) -> bool:
        try:
            self._encode(value)
        except ValueError:
            return False
        return True

    def reconcile(self, wanted: Any) -> Any:
        if self.multiple:
            wanted = _multiple_choice(wanted, self.empty)
            kept = tuple(x for x in wanted if self._contains(x))
            return wanted if len(kept) == len(wanted) else Selection(kept, self.empty)
        if self._contains(wanted):
            return wanted
        return self.items[0] if self.items else None


def _live_select(
    kind: str,
    props: Props,
    options: Callable[[], Iterable[Any]],
    *,
    multiple: bool,
    empty: Literal["all", "none"],
    value: Any,
    bind: State[Any] | None,
    key: str | None,
    span: int | None,
    disabled: bool,
    url: str | None,
) -> Derived[Any]:
    screen = current()
    unset = object()
    initial = unset if not multiple and value is None else value
    requested = bind if bind is not None else State(initial)
    if multiple:
        requested._guard(lambda v: _reset_choice(v, empty))
    domain = Derived(
        lambda: _Choices(options(), multiple, empty, french=screen.french, name=f"select({props['label']!r})")
    )
    domain.kind = "options"
    default = unset

    def choice() -> Any:
        nonlocal default
        menu, wanted = domain(), requested()
        if wanted is unset:
            if default is unset and menu.items:
                default = menu.items[0]
            wanted = default
        if bind is not None and menu.items and not domain._stale:
            if menu.reconcile(wanted) is not wanted:
                raise ValueError(
                    "No stable selection. Check the bound controls and their option dependencies."
                )
            return wanted
        return menu.reconcile(wanted)

    selected = Derived(choice)

    def available() -> _Choices:
        if domain.status != "ready" or domain._stale or not domain.peek().items:
            raise ValueError("Selection unavailable.")
        return domain.peek()

    def display() -> Props:
        try:
            menu, chosen = domain(), selected()
        except _Pending:
            return {
                "options": [],
                "disabled": True,
                "value": [] if multiple else None,
                "placeholder": "Chargement…" if screen.french else "Loading…",
                "loading": True,
            }
        return {
            "options": menu.labels,
            "disabled": disabled or not menu.items or domain._stale,
            "value": menu.encode(chosen) if menu.items or multiple else None,
        }

    def validate(value: Any) -> Any:
        # An empty/loading menu cannot accept input itself, but imposes no
        # restriction on another currently usable control sharing its state.
        domain._pull()
        if domain.status == "ready" and not domain._stale and domain.peek().items:
            return domain.peek().encode(value)
        return None

    def normalize(menu: _Choices, wanted: Any) -> Any:
        if not menu.items:
            return wanted
        chosen = menu.reconcile(wanted)
        active = screen.active_bindings(requested)

        def accepted(candidate: Any) -> bool:
            try:
                for check in active:
                    check(candidate)
            except ValueError:
                return False
            return True

        # A fixed sibling can exclude a value that is valid in this menu.
        if chosen is wanted and (len(active) == 1 or accepted(wanted)):
            return wanted
        if multiple:
            # Several menus can narrow in the same tick. Intersect their
            # domains, not just the first one that happened to be pulled.
            return Selection(tuple(x for x in chosen if accepted(Selection((x,), empty))), empty)
        # With no common value, report the conflict on this menu.
        return next((x for x in menu.items if accepted(x)), wanted)

    control = Control(requested, lambda raw: available().decode(raw), validate, disabled, replayable=False)
    screen.element(
        kind,
        {"menu": Derived(display)},
        key=key,
        span=span,
        control=control,
        render=lambda fields: {**props, **fields["menu"], "replayable": False},
    )
    saved = screen.recovery.identity(kind, props["label"], key)
    restoring = saved in screen.recovery.pending
    def snapshot() -> tuple[_Choices, Any] | None:
        if domain.status == selected.status == "ready":
            if domain.owner.suspended and (domain._dirty or selected._dirty):
                menu, chosen = domain._result(), selected._result()
            else:
                menu, chosen = domain.peek(), selected.peek()
            if menu.items:
                return menu, chosen
        return None

    if url is not None or restoring:
        # A URL names a label, not a Python value. Resolve it once against the
        # *new* domain (which may itself be waiting for SQL or another filter).
        # Never put unvalidated labels into the user's bound state.
        incoming = State[list[Any] | None](None)
        handoff = (url, saved, requested) if url is not None and bind is not None else None
        turn = screen.runtime._turn
        carried = turn.menu_requests.get(handoff) if turn is not None and handoff is not None else None
        original = requested.peek() if carried is None else carried[1]
        applied: object = None if carried is None else unset

        def from_url(pair: tuple[_Choices, list[Any] | None], wanted: Any, *, commit: bool = True) -> Any:
            nonlocal applied, restoring
            menu, request = pair
            if menu.items and request is not applied:
                try:
                    wanted = original if request is None else menu.decode(request[0])
                except ValueError:
                    if commit and restoring:
                        screen.recovery.warning = True  # obsolete saved label
                if commit:
                    applied, restoring = request, False
                    current_turn = screen.runtime._turn
                    if current_turn is not None and handoff is not None:
                        current_turn.menu_requests.pop(handoff, None)
            return normalize(menu, wanted) if bind is not None else wanted

        def carry_request() -> None:
            current_turn = screen.runtime._turn
            if handoff is None or current_turn is None or incoming.id not in screen.runtime._tick.changed:
                return
            request = incoming._result()
            if request is not applied:
                # Only this commit's unapplied input, for the same control and
                # bound state. A departing rule never writes to the user state.
                current_turn.menu_requests[handoff] = request, original

        def encode_url(request: list[Any] | None) -> Any:
            if (ready := snapshot()) is not None:
                menu, chosen = ready
                return menu.encode(chosen)
            return request[0] if request else [] if multiple else None

        transfer = Control(incoming, lambda raw: [raw], encode_url, disabled, False)
        if url is not None:
            screen.urls.add(url, transfer)
        if carried is not None:
            # Keep the registered reset default (None); transfer only the
            # pending event to this new, as-yet unobserved receiver.
            incoming._replace(carried[0])
        if handoff is not None:
            incoming.owner._bindings.callback(carry_request)
        screen.recovery.field(saved, kind, transfer)
        intent = Derived(lambda: (domain(), incoming()))
        screen.runtime._bind_domain(
            requested, intent, from_url,
            menu=(intent, lambda pair, wanted: from_url(pair, wanted, commit=False)) if bind is not None else None,
        )
    else:
        def checkpoint(_: Any) -> Any:
            if (ready := snapshot()) is not None:
                menu, chosen = ready
                return menu.encode(chosen)
            return None

        screen.recovery.field(saved, kind, Control(requested, control.decode, checkpoint, disabled, False))
        if bind is not None:
            screen.runtime._bind_domain(requested, domain, normalize, menu=(domain, normalize))
    return selected


@overload
def select(
    label: str,
    options: Signal[Iterable[T]] | Callable[[], Iterable[T]],
    *,
    multiple: Literal[True],
    value: Iterable[T] | None = ...,
    empty: Literal["all", "none"] = ...,
    bind: State[Selection[T]] | None = ...,
    key: str | None = ...,
    span: int | None = ...,
    disabled: bool = ...,
    url: str | None = ...,
) -> Derived[Selection[T]]: ...


@overload
def select(
    label: str,
    options: Signal[Iterable[T]] | Callable[[], Iterable[T]],
    *,
    multiple: Literal[False] = ...,
    value: T | None = ...,
    empty: Literal["all"] = ...,
    bind: State[T] | None = ...,
    key: str | None = ...,
    span: int | None = ...,
    disabled: bool = ...,
    url: str | None = ...,
) -> Derived[T | None]: ...


@overload
def select(
    label: str,
    options: Signal[Iterable[T]] | Callable[[], Iterable[T]],
    *,
    multiple: bool,
    value: None = ...,
    empty: Literal["all"] = ...,
    bind: None = ...,
    key: str | None = ...,
    span: int | None = ...,
    disabled: bool = ...,
    url: str | None = ...,
) -> Derived[Selection[T]] | Derived[T | None]: ...


@overload
def select(
    label: str,
    options: Iterable[T],
    *,
    multiple: Literal[True],
    value: Iterable[T] | None = ...,
    empty: Literal["all", "none"] = ...,
    bind: State[Selection[T]] | None = ...,
    key: str | None = ...,
    span: int | None = ...,
    disabled: bool = ...,
    url: str | None = ...,
) -> State[Selection[T]]: ...


@overload
def select(
    label: str,
    options: Iterable[T],
    *,
    multiple: Literal[False] = ...,
    value: T | None = ...,
    empty: Literal["all"] = ...,
    bind: State[T] | None = ...,
    key: str | None = ...,
    span: int | None = ...,
    disabled: bool = ...,
    url: str | None = ...,
) -> State[T]: ...


@overload
def select(
    label: str,
    options: Iterable[T],
    *,
    multiple: bool,
    value: None = ...,
    empty: Literal["all"] = ...,
    bind: None = ...,
    key: str | None = ...,
    span: int | None = ...,
    disabled: bool = ...,
    url: str | None = ...,
) -> State[T] | State[Selection[T]]: ...


def select(
    label: str,
    options: Iterable[T] | Callable[[], Iterable[T]],
    *,
    value: Any = None,
    multiple: bool = False,
    empty: Literal["all", "none"] = "all",
    bind: State[Any] | None = None,
    key: str | None = None,
    span: int | None = None,
    disabled: bool = False,
    url: str | None = None,
) -> State[T] | State[Selection[T]] | Derived[Any]:
    """Single or multiple selection control.

    In single-choice mode, omitting ``value`` or passing ``value=None`` selects
    the first available option (or ``None`` while a live option source is empty).
    Include ``p.ALL`` first or use ``multiple=True`` to start unfiltered.
    """
    if bind is not None and not isinstance(bind, State):
        raise TypeError("bind requires a writable state.")
    if not multiple and empty != "all":
        raise ValueError("empty= is only meaningful with multiple=True.")
    kind = "multiselect" if multiple else "selectbox"
    props: Props = {"label": label}
    if multiple:
        if isinstance(value, (str, bytes)):
            raise ValueError("Expected multiple values, not a single string.")
        if bind is not None:
            # Validate the type at declaration, inside the branch's error
            # boundary. Only the domain needs deferred reconciliation.
            _multiple_choice(bind.peek(), empty)
        names = ("Tous", "Aucun") if current().french else ("All", "None")
        props["placeholder"] = names[0] if empty == "all" else names[1]
        value = Selection(tuple(value) if value is not None else (), empty)
    if callable(options):
        return _live_select(
            kind,
            props,
            options,
            multiple=multiple,
            empty=empty,
            value=value,
            bind=bind,
            key=key,
            span=span,
            disabled=disabled,
            url=url,
        )
    menu = _Choices(options, multiple, empty, french=current().french, name=f"select({label!r})")
    if not menu.items and not multiple:
        raise ValueError("select requires at least one option.")
    return _control(
        kind,
        label,
        menu.items[0] if value is None else value,
        menu.decode,
        {**props, "options": menu.labels},
        bind=bind,
        key=key,
        span=span,
        disabled=disabled,
        url=url,
        encode=menu.encode,
    )


def textarea(label: str, value: str = "", *, placeholder: str | None = None, height: int = 120,
             max_chars: int | None = None, bind: State[str] | None = None, key: str | None = None,
             span: int | None = None, disabled: bool = False, url: str | None = None) -> State[str]:
    """Multi-line text field, height in pixels. Returns a string state.

    max_chars and url= behave as in p.input.
    """
    return _control("text_area", label, value, lambda raw: _string(raw, max_chars),
                    {"placeholder": placeholder, "max_chars": max_chars, "height": height},
                    bind=bind, key=key, span=span, disabled=disabled, url=url)


def date(label: str, value: Date | tuple[Date, Date] | None = None, *, min: Date | None = None,
         max: Date | None = None, range: bool = False, bind: State[Any] | None = None,
         key: str | None = None, span: int | None = None, disabled: bool = False,
         url: str | None = None) -> State[Any]:
    """Date picker; range=True or a pair of dates makes it a range. Returns a state.

    It holds a datetime.date, or a (start, end) tuple for a range. Without value it starts at
    the server's current date, moved inside min and max. Give a range to p.between to filter
    a date column.

    Example:

        period = p.date("Period", range=True)
        p.text(p.derived(lambda: f"{period()[0]} to {period()[1]}"))
    """
    initial: Any = bind.peek() if bind is not None else value
    ranged = range or isinstance(initial, (tuple, list))
    if initial is None:
        today = Date.today()
        initial = min if min and today < min else max if max and today > max else today
    if ranged and type(initial) is Date:
        initial = (initial, initial)

    if min is not None and max is not None and min > max:
        raise ValueError(f"date({label!r}): min ({min.isoformat()}) must be <= max ({max.isoformat()}).")

    def check(v: Any) -> Date:
        if type(v) is not Date:
            raise ValueError(f"date({label!r}): Date outside its domain (expected datetime.date, got {type(v).__name__}).")
        if (min and v < min) or (max and v > max):
            if min and max:
                bounds = f"[{min.isoformat()}, {max.isoformat()}]"
            elif min:
                bounds = f">= {min.isoformat()}"
            else:
                bounds = f"<= {max}"
            raise ValueError(f"date({label!r}): Date outside its domain: {v.isoformat()} (expected {bounds}).")
        return v

    def encode(v: Any) -> Any:
        if not ranged:
            return check(v).isoformat()
        if not isinstance(v, (tuple, list)) or len(v) != 2 or check(v[0]) > check(v[1]):
            raise ValueError("Expected an ordered pair of dates.")
        return [v[0].isoformat(), v[1].isoformat()]

    def decode(raw: Any) -> Any:
        if ranged and (not isinstance(raw, list) or len(raw) != 2):
            raise ValueError("Expected a date range.")
        items = raw if ranged else [raw]
        dates = tuple(Date.fromisoformat(_string(s, 10)) for s in items)
        result = dates if ranged else dates[0]
        if encode(result) != raw:
            raise ValueError("Expected ISO dates.")
        return result

    return _control("date_range" if ranged else "date_input", label, initial, decode,
                    {"min": min.isoformat() if min else None, "max": max.isoformat() if max else None},
                    bind=bind, key=key, span=span, disabled=disabled, encode=encode, url=url)
