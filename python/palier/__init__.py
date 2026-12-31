"""Palier: build reactive Python data apps."""

from __future__ import annotations

from collections.abc import Callable
from typing import TypeVar

from .chat_store import ChatStore, chat_store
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
from .ui.view import view

__version__ = "1.1.0"

T = TypeVar("T")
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


def state(value: T, *, url: str | None = None, key: str | None = None) -> State[T]:
    """Declare session state owned by the current subtree."""
    from .ui.screen import _active

    result = State(value)
    screen = _active.get()
    if screen is not None:
        screen.recovery.state(result, key, url)
    if url is not None:
        from .ui.urls import bind_state
        bind_state(url, result, value)
    return result


def derived(compute: Callable[[], T]) -> Derived[T]:
    """Declare a lazy, synchronous formula over the signals it actually reads."""
    return Derived(compute)
