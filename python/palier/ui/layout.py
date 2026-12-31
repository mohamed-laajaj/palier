"""Static structure is declared once. Children bind independently of their parent."""

from __future__ import annotations

import inspect
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, contextmanager
from typing import Any, Literal

from ..config import resolve_locale
from ..design import Theme
from ..reactive import Signal, State
from ..reactive.owner import current_owner
from ..validation import _numeric_scalar
from . import outputs
from .screen import Control, current
from .view import retained_panel, view


def locale() -> str:
    """Return the active language tag for application-authored labels."""
    return current().locale


def page(
    *, title: str = "Palier", layout: str = "centered", theme: Theme | str | None = None, locale: str | None = None
) -> None:
    """Set the window title, width, theme and language of the app.

    layout is "centered" or "wide". theme and locale override [ui] in palier.toml; with
    neither, the language is English.
    """
    if layout not in ("centered", "wide"):
        raise ValueError("layout must be 'centered' or 'wide'.")
    screen = current()
    if current_owner().island:
        raise ValueError("A chat block cannot replace the page.")
    screen.locale = resolve_locale(locale, screen.project.locale)
    screen.page = {
        "title": title,
        "layout": layout,
        "locale": screen.locale,
        "design_theme": screen.theme_payload(theme),
    }


class _Sidebar:
    """The side panel of the page.

    Use it without parentheses.

    Example:

        with p.sidebar:
            p.toggle("Details")
    """
    def __enter__(self) -> None:
        if current_owner().island:
            raise ValueError("A chat block cannot mount outside its slot.")
        current().parents.append("sidebar")

    def __exit__(self, *exc: object) -> None:
        current().parents.pop()

    def __call__(self, *args: object, **kwargs: object) -> None:
        raise TypeError("p.sidebar is a context manager, not a function. Use 'with p.sidebar:'.")


def _format_choices(names: Sequence[str], limit: int = 8) -> str:
    shown = ", ".join(repr(name) for name in names[:limit])
    if len(names) > limit:
        shown += f", ... ({len(names)} total)"
    return shown


sidebar = _Sidebar()


@contextmanager
def _container(kind: str, props: dict[str, Any], span: int | None) -> Iterator[None]:
    screen = current()
    screen.parents.append(screen.element(kind, props, span=span))
    try:
        yield
    finally:
        screen.parents.pop()


def grid(
    cols: int = 12,
    *,
    gap: str = "medium",
    min_width: int | None = None,
    align: Literal["start", "center", "end", "stretch"] = "stretch",
    span: int | None = None,
) -> AbstractContextManager[None]:
    """Fixed columns with spans, or up to cols single cells per row at min_width pixels."""
    cols, min_width = _numeric_scalar(cols), _numeric_scalar(min_width)
    if type(cols) is not int or not 1 <= cols <= 12:
        raise ValueError("grid expects 1 to 12 columns.")
    if align not in ("start", "center", "end", "stretch"):
        raise ValueError("grid align must be 'start', 'center', 'end' or 'stretch'.")
    props: dict[str, Any] = {"cols": cols, "gap": gap, "align": align}
    if min_width is not None:
        if type(min_width) is not int or min_width <= 0:
            raise ValueError("grid min_width expects a positive integer in pixels.")
        props["min_width"] = f"{min_width}px"
    return _container("grid", props, span)


class FilterBar:
    """Secondary controls stay mounted while the reader collapses the disclosure."""

    def __init__(self, parent: str) -> None:
        self._parent = parent

    @contextmanager
    def more(self, label: str, *, summary: str | Signal[str] = "") -> Iterator[None]:
        """A short, optionally reactive summary keeps the current criteria visible."""
        if current().parents[-1] != self._parent:
            raise ValueError("Declare more() directly inside its p.filters block.")
        if not isinstance(label, str) or not label.strip():
            raise ValueError("Give the additional filters a non-empty label.")
        with _container("grid", {"composition": "more", "label": label, "summary": summary}, None):
            yield


@contextmanager
def filters(
    title: str | Signal[str] | None = None, *, subtitle: str | Signal[str] | None = None, span: int | None = None
) -> Iterator[FilterBar]:
    """Group filters with an optional page heading. Use 'as f' and f.more() for secondary criteria."""
    with _container("grid", {"composition": "filters"}, span):
        if title is not None or subtitle is not None:
            with grid(1, gap="none"):
                if title is not None:
                    outputs.title(title)
                if subtitle is not None:
                    outputs.markdown(subtitle)
        yield FilterBar(current().parents[-1])


def metrics(*, span: int | None = None) -> AbstractContextManager[None]:
    """A band of KPIs. Its rows follow the available width and number of metrics."""
    return _container("grid", {"composition": "metrics"}, span)


def analysis(*, span: int | None = None) -> AbstractContextManager[None]:
    """Pair a trend with a breakdown, or give sibling charts equal space."""
    return _container("grid", {"composition": "analysis"}, span)


def card(
    title: str | None = None, *, subtitle: str | None = None, span: int | None = None
) -> AbstractContextManager[None]:
    """Group content in a card, with an optional title and subtitle.

    Use it as a context manager; span counts columns of the enclosing p.grid.

    Example:

        with p.card("Revenue"):
            p.metric("Total", 1200, format="EUR")
    """
    return _container("card", {"title": title, "subtitle": subtitle}, span)


def expander(
    label: str | Signal[str], *, expanded: bool = False, span: int | None = None
) -> AbstractContextManager[None]:
    """Collapsible section using a native disclosure. expanded sets its initial open state."""
    if type(expanded) is not bool:
        raise TypeError("expanded must be a boolean.")
    if isinstance(label, str) and not label.strip():
        raise ValueError("Give the expander a non-empty label.")
    if not isinstance(label, (str, Signal)):
        raise TypeError("expander label must be a string or a signal.")
    return _container("expander", {"label": label, "expanded": expanded}, span)


class Tab:
    """Eager panels are context managers. Decorated panels can also mount lazily."""

    def __init__(
        self, ident: str, index: int, active: State[int] | None, *, keep_alive: bool = False
    ) -> None:
        self.owner = current_owner()
        self.ident, self.index, self.active = ident, index, active
        self.keep_alive = keep_alive

    def __enter__(self) -> None:
        current_owner()._check_source(self.owner)
        if self.active is not None:
            raise TypeError("Use @panel or pass a mapping of render functions to p.tabs(lazy=True).")
        current().parents.append(self.ident)

    def __exit__(self, *exc: object) -> None:
        current().parents.pop()

    def __call__(self, render: Callable[[], None]) -> Callable[[], None]:
        current_owner()._check_source(self.owner)
        if not callable(render) or inspect.iscoroutinefunction(render) or inspect.isasyncgenfunction(render):
            raise TypeError("Tabs require synchronous render functions.")
        screen = current()
        screen.parents.append(self.ident)
        try:
            if self.active is not None and self.keep_alive and not screen.exporting:
                retained_panel(render, self.active, self.index)
            else:
                def panel() -> None:
                    if self.active is None or self.active() == self.index:
                        render()

                view(panel)
        finally:
            screen.parents.pop()
        return render


def tabs(
    labels: Sequence[str] | Mapping[str, Callable[[], None]],
    *,
    default: str | int = 0,
    lazy: bool = False,
    keep_alive: bool = False,
    key: str | None = None,
    span: int | None = None,
) -> tuple[Tab, ...]:
    """Declare accessible panels. Lazy panels mount on first visit; keep_alive suspends hidden ones."""
    if type(lazy) is not bool or type(keep_alive) is not bool:
        raise TypeError("lazy and keep_alive must be booleans.")
    if keep_alive and not lazy:
        raise ValueError("keep_alive=True requires lazy=True.")
    return _panels(labels, default=default, lazy=lazy, keep_alive=keep_alive, key=key, span=span, pages=False)


def navigation(
    pages: Mapping[str, Callable[[], None]],
    *,
    default: str | None = None,
    key: str = "page",
    keep_alive: bool = False,
    labels: Mapping[str, str] | None = None,
) -> None:
    """Mount only the current page. With keep_alive=True, visited pages stay mounted and suspend while hidden."""
    screen = current()
    if screen.prefix or screen.parents != ["main"] or screen.pages:
        raise ValueError("Declare one p.navigation at the root of the app.")
    if not isinstance(pages, Mapping) or not pages:
        raise TypeError("navigation expects a mapping of page names to synchronous functions.")
    if default is not None and default not in pages:
        raise ValueError(
            f"Unknown default page: {default!r}. Expected one of: {_format_choices(list(pages))}."
        )
    if type(keep_alive) is not bool:
        raise TypeError("keep_alive must be a boolean.")
    # URL fragments, recovery records and exports always identify pages by key.
    if labels is not None:
        if not isinstance(labels, Mapping) or any(
            key not in pages or not isinstance(text, str) or not text.strip()
            for key, text in labels.items()
        ):
            raise ValueError("Provide non-empty labels for declared page names.")
        screen.page_labels = dict(labels)
    _panels(pages, default=0 if default is None else default, lazy=True, keep_alive=keep_alive, key=key, span=None, pages=True)


def page_link(page: str, *, label: str | Signal[str] | None = None, span: int | None = None) -> None:
    """Link to a declared page without copying the session's filters into the URL."""
    if current_owner().island:
        raise ValueError("A chat block cannot navigate the dashboard.")
    screen = current()
    if page not in screen.pages:
        available = (
            f" Available pages: {_format_choices(screen.pages)}."
            if screen.pages
            else " Declare it in p.navigation first."
        )
        raise ValueError(f"Unknown page: {page!r}.{available}")
    if label is None:
        label = screen.page_labels.get(page, page)
    screen.element("page_link", {"target": page, "label": label}, span=span)


def _panels(
    labels: Sequence[str] | Mapping[str, Callable[[], None]],
    *,
    default: str | int,
    lazy: bool,
    keep_alive: bool = False,
    key: str | None,
    span: int | None,
    pages: bool,
) -> tuple[Tab, ...]:
    names = list(labels)
    if (
        isinstance(labels, str)
        or not names
        or not all(isinstance(s, str) and s.strip() for s in names)
        or len(set(names)) != len(names)
    ):
        raise ValueError("Expected distinct, non-empty tab labels.")

    kind_name = "page" if pages else "tab"

    def index(value: Any) -> int:
        value = _numeric_scalar(value)
        if type(value) is not int or not 0 <= value < len(names):
            raise ValueError(
                f"Invalid {kind_name} index: {value!r} (expected an integer from 0 to {len(names) - 1})."
            )
        return value

    if isinstance(default, str):
        if default not in names:
            raise ValueError(
                f"Unknown default {kind_name}: {default!r}. Expected one of: {_format_choices(names)}."
            )
        start = names.index(default)
    else:
        start = index(default)
    screen = current()
    props: dict[str, Any] = {"labels": names, "default_index": start}
    if pages:
        screen.pages = tuple(names)
        props["navigation"] = True
        if screen.page_labels:
            props["page_labels"] = [screen.page_labels.get(name, name) for name in names]
    control, active = None, None
    if lazy:
        active = State(start)
        props["active_index"] = active
        control = Control(active, index, index, False, replayable=False)
        screen.recovery.field(
            screen.recovery.identity("tabs", "navigation" if pages else "tabs", key), "tabs",
            Control(active, names.index, lambda i: names[i], False, False),
        )
    ident = screen.element("tabs", props, key=key, span=span, control=control)
    screen.parents.append(ident)
    try:
        panels = tuple(
            Tab(screen.element("tab", {}), i, active, keep_alive=keep_alive) for i in range(len(names))
        )
    finally:
        screen.parents.pop()
    if isinstance(labels, Mapping):
        for name, tab in zip(names, panels, strict=True):
            tab(labels[name])
    return panels
