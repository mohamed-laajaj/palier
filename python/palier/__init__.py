"""Palier: build reactive Python data apps."""

from __future__ import annotations

import importlib
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, TypeVar, overload

from ._version import __version__ as __version__
from .chat_store import ChatStore as ChatStore
from .chat_store import chat_store as chat_store

if TYPE_CHECKING:
    from .dataset import ALL, NULL, Selection, sql
    from .dataset.expressions import between, col, gt, gte, lt, lte, ne
    from .dataset.measures import (
        count,
        count_distinct,
        max,
        mean,
        median,
        min,
        quantile,
        sum,
    )
    from .design import Theme
    from .reactive import Derived, State
    from .reactive.signal import EqualsFn
    from .ui._chat_actions import ChatProposal
    from .ui._chat_run import ChatBlock, ChatSnapshot, ChatTurn
    from .ui.chat import ChatView, chat
    from .ui.command import Command, button, command
    from .ui.data import area, bar, data, download, line, table
    from .ui.extras import UploadedFile, component, form, plotly, upload
    from .ui.inputs import date, input, number, select, slider, textarea, toggle
    from .ui.jobs import CancelToken, Context
    from .ui.layout import (
        analysis,
        card,
        expander,
        filters,
        grid,
        locale,
        metrics,
        navigation,
        page,
        page_link,
        sidebar,
        tabs,
    )
    from .ui.outputs import badge, callout, code, image, markdown, metric, progress, text, title
    from .ui.plots import bullet, heatmap, histogram, scatter, waterfall
    from .ui.query import Query, query, stream
    from .ui.resource import Resource, resource
    from .ui.view import view

T = TypeVar("T")

# Defer heavy runtime imports (pyarrow, polars, sql, ui) until first attribute access
# so `palier run` / `palier --version` never pay ~60 MiB of Arrow memory in the CLI launcher.
_LAZY_EXPORTS: dict[str, tuple[str, str]] = {
    "ALL": (".dataset", "ALL"),
    "NULL": (".dataset", "NULL"),
    "Selection": (".dataset", "Selection"),
    "sql": (".dataset", "sql"),
    "between": (".dataset.expressions", "between"),
    "col": (".dataset.expressions", "col"),
    "gt": (".dataset.expressions", "gt"),
    "gte": (".dataset.expressions", "gte"),
    "lt": (".dataset.expressions", "lt"),
    "lte": (".dataset.expressions", "lte"),
    "ne": (".dataset.expressions", "ne"),
    "count": (".dataset.measures", "count"),
    "count_distinct": (".dataset.measures", "count_distinct"),
    "max": (".dataset.measures", "max"),
    "mean": (".dataset.measures", "mean"),
    "median": (".dataset.measures", "median"),
    "min": (".dataset.measures", "min"),
    "quantile": (".dataset.measures", "quantile"),
    "sum": (".dataset.measures", "sum"),
    "Theme": (".design", "Theme"),
    "Derived": (".reactive", "Derived"),
    "State": (".reactive", "State"),
    "ChatProposal": (".ui._chat_actions", "ChatProposal"),
    "ChatBlock": (".ui._chat_run", "ChatBlock"),
    "ChatSnapshot": (".ui._chat_run", "ChatSnapshot"),
    "ChatTurn": (".ui._chat_run", "ChatTurn"),
    "ChatView": (".ui.chat", "ChatView"),
    "chat": (".ui.chat", "chat"),
    "Command": (".ui.command", "Command"),
    "button": (".ui.command", "button"),
    "command": (".ui.command", "command"),
    "area": (".ui.data", "area"),
    "bar": (".ui.data", "bar"),
    "data": (".ui.data", "data"),
    "download": (".ui.data", "download"),
    "line": (".ui.data", "line"),
    "table": (".ui.data", "table"),
    "UploadedFile": (".ui.extras", "UploadedFile"),
    "component": (".ui.extras", "component"),
    "form": (".ui.extras", "form"),
    "plotly": (".ui.extras", "plotly"),
    "upload": (".ui.extras", "upload"),
    "date": (".ui.inputs", "date"),
    "input": (".ui.inputs", "input"),
    "number": (".ui.inputs", "number"),
    "select": (".ui.inputs", "select"),
    "slider": (".ui.inputs", "slider"),
    "textarea": (".ui.inputs", "textarea"),
    "toggle": (".ui.inputs", "toggle"),
    "CancelToken": (".ui.jobs", "CancelToken"),
    "Context": (".ui.jobs", "Context"),
    "analysis": (".ui.layout", "analysis"),
    "card": (".ui.layout", "card"),
    "expander": (".ui.layout", "expander"),
    "filters": (".ui.layout", "filters"),
    "grid": (".ui.layout", "grid"),
    "locale": (".ui.layout", "locale"),
    "metrics": (".ui.layout", "metrics"),
    "navigation": (".ui.layout", "navigation"),
    "page": (".ui.layout", "page"),
    "page_link": (".ui.layout", "page_link"),
    "sidebar": (".ui.layout", "sidebar"),
    "tabs": (".ui.layout", "tabs"),
    "badge": (".ui.outputs", "badge"),
    "callout": (".ui.outputs", "callout"),
    "code": (".ui.outputs", "code"),
    "image": (".ui.outputs", "image"),
    "markdown": (".ui.outputs", "markdown"),
    "metric": (".ui.outputs", "metric"),
    "progress": (".ui.outputs", "progress"),
    "text": (".ui.outputs", "text"),
    "title": (".ui.outputs", "title"),
    "bullet": (".ui.plots", "bullet"),
    "heatmap": (".ui.plots", "heatmap"),
    "histogram": (".ui.plots", "histogram"),
    "scatter": (".ui.plots", "scatter"),
    "waterfall": (".ui.plots", "waterfall"),
    "Query": (".ui.query", "Query"),
    "query": (".ui.query", "query"),
    "Resource": (".ui.resource", "Resource"),
    "resource": (".ui.resource", "resource"),
    "stream": (".ui.query", "stream"),
    "view": (".ui.view", "view"),
}

__all__ = [
    "ALL",
    "NULL",
    "CancelToken",
    "ChatBlock",
    "ChatProposal",
    "ChatSnapshot",
    "ChatStore",
    "ChatTurn",
    "ChatView",
    "Command",
    "Context",
    "Derived",
    "Query",
    "Resource",
    "Selection",
    "State",
    "Theme",
    "UploadedFile",
    "analysis",
    "area",
    "badge",
    "bar",
    "between",
    "bullet",
    "button",
    "callout",
    "card",
    "chat",
    "chat_store",
    "code",
    "col",
    "command",
    "component",
    "count",
    "count_distinct",
    "data",
    "date",
    "derived",
    "download",
    "expander",
    "filters",
    "form",
    "grid",
    "gt",
    "gte",
    "heatmap",
    "histogram",
    "image",
    "input",
    "line",
    "locale",
    "lt",
    "lte",
    "markdown",
    "max",
    "mean",
    "median",
    "metric",
    "metrics",
    "min",
    "navigation",
    "ne",
    "number",
    "page",
    "page_link",
    "plotly",
    "progress",
    "quantile",
    "query",
    "resource",
    "scatter",
    "select",
    "sidebar",
    "slider",
    "sql",
    "state",
    "stream",
    "sum",
    "table",
    "tabs",
    "text",
    "textarea",
    "title",
    "toggle",
    "upload",
    "view",
    "waterfall",
]


def __getattr__(name: str) -> Any:
    target = _LAZY_EXPORTS.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module_name, attr_name = target
    value = getattr(importlib.import_module(module_name, __name__), attr_name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__))


def _prewarm_public_api() -> None:
    """Resolve core UI/data modules once in a worker so session 1 pays no lazy-import cost."""
    for mod in (".reactive", ".dataset", ".tables", ".ui.inputs", ".ui.outputs", ".ui.data", ".ui.layout", ".ui.plots"):
        importlib.import_module(mod, __name__)


def state(
    value: T,
    *,
    url: str | None = None,
    key: str | None = None,
    equals: EqualsFn = None,
) -> State[T]:
    """Declare session state owned by the current subtree."""
    from .reactive import State as _State
    from .ui.screen import _active

    result = _State(value, equals=equals)
    screen = _active.get()
    if screen is not None:
        screen.recovery.state(result, key, url)
    if url is not None:
        from .ui.urls import bind_state
        bind_state(url, result, value)
    return result


@overload
def derived(
    compute: Callable[[], T],
    /,
    *,
    equals: EqualsFn = None,
) -> Derived[T]: ...


@overload
def derived(
    compute: None = None,
    /,
    *,
    equals: EqualsFn = None,
) -> Callable[[Callable[[], T]], Derived[T]]: ...


def derived(
    compute: Callable[[], T] | None = None,
    /,
    *,
    equals: EqualsFn = None,
) -> Derived[T] | Callable[[Callable[[], T]], Derived[T]]:
    """Declare a lazy, synchronous formula over the signals it actually reads."""
    from .reactive import Derived as _Derived

    if compute is None:
        return lambda fn: _Derived(fn, equals=equals)
    return _Derived(compute, equals=equals)
