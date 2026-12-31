"""Explicit UI extensions: local modules are code shipped by the app, not by the browser."""

from __future__ import annotations

import hashlib
import json
import secrets
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any

from ..reactive import Signal, State
from ..reactive.owner import current_owner
from ..wire import _plain
from .command import Command
from .screen import Control, Props, current


class _DefaultLabel(str):
    """Internal str sentinel distinguishing an omitted form label from explicit text."""


_DEFAULT_FORM_LABEL: str = _DefaultLabel("Submit")


@contextmanager
def form(
    label: str = _DEFAULT_FORM_LABEL,
    *,
    on_submit: Command,
    key: str | None = None,
    span: int | None = None,
) -> Iterator[None]:
    """Collect changes in the browser. The command receives one typed dict by key or label.

    The default submit label follows the page locale; an explicit label is used verbatim.
    """
    screen = current()
    if (
        screen.form
        or not isinstance(on_submit, Command)
        or on_submit.jobs is not screen.jobs
    ):
        raise ValueError("Forms cannot nest and need a local @p.command.")
    current_owner()._check_source(on_submit.pending.owner)
    ident = screen.element("form", {}, span=span)
    screen.form = ident
    screen.forms[ident] = {}
    screen.parents.append(ident)
    try:
        yield
        resolved_label = (
            ("Valider" if screen.french else "Submit")
            if label is _DEFAULT_FORM_LABEL
            else label
        )
        submit = screen.element(
            "button",
            {
                "label": resolved_label,
                "command": True,
                "type": "primary",
                "submit": ident,
                "pending": on_submit.pending,
                "disabled": on_submit.pending,
                "error": on_submit.error,
            },
            key=key,
            action=True,
        )
        screen.submits[submit] = (ident, on_submit)
    finally:
        screen.parents.pop()
        screen.form = None


@dataclass(frozen=True)
class UploadedFile:
    """A file received by p.upload, held in memory.

    name and type are declared by the browser; size is in bytes and read() returns the content.
    """
    name: str
    type: str
    data: bytes

    @property
    def size(self) -> int:
        return len(self.data)

    def read(self) -> bytes:
        return self.data


def upload(
    label: str,
    *,
    key: str | None = None,
    max_bytes: int = 10 << 20,
    span: int | None = None,
    disabled: bool = False,
) -> State[UploadedFile | None]:
    """File picker. Returns a state holding None, then a p.UploadedFile.

    max_bytes can be set from 1 byte to 100 MiB. The name and type are what the browser
    declares: check the content before using it.

    Example:

        file = p.upload("Receipt", max_bytes=2 * 1024**2)
        p.text(p.derived(lambda: file().name if file() else "No file"))
    """
    if type(max_bytes) is not int or not 1 <= max_bytes <= 100 << 20:
        raise ValueError("Upload size must be between 1 byte and 100 MiB.")
    screen = current()
    state = State[UploadedFile | None](None)
    token = secrets.token_hex(16)
    pending: tuple[str, UploadedFile] | None = None

    def stage(ident: str, file: UploadedFile) -> None:
        nonlocal pending
        pending = (ident, file)

    screen.uploads[token] = stage
    current_owner()._bindings.callback(screen.uploads.pop, token, None)

    def decode(raw: Any) -> UploadedFile | None:
        if raw is None:
            return None
        if not pending or pending[0] != raw or pending[1].size > max_bytes:
            raise ValueError("Expired or invalid upload.")
        return pending[1]

    def render(fields: Props) -> Props:
        item = fields.pop("file")
        fields["name"] = item.name if item else None
        return fields

    screen.element(
        "upload",
        {
            "label": label,
            "token": token,
            "max_bytes": max_bytes,
            "disabled": disabled,
            "file": state,
            "replayable": False,
        },
        control=Control(state, decode, lambda v: None, disabled, False),
        key=key,
        span=span,
        render=render,
    )
    return state


def component(
    js: str | Path,
    *,
    props: Any = None,
    fallback: str | Signal[str] | Signal[None] | Signal[str | None] | None = None,
    key: str | None = None,
    span: int | None = None,
) -> State[Any]:
    """A trusted project ES module exporting mount(node, props, send) -> {update, destroy}.

    Give fallback= text (or a text signal) to represent this component in offline HTML.
    Without it, export warns and strict export fails.
    """
    screen = current()
    root = Path(screen.project.root).resolve()
    path = (root / js).resolve(strict=True)
    if not path.is_relative_to(root) or path.suffix not in (".js", ".mjs"):
        raise ValueError("Expected a trusted JS module inside the application.")
    if fallback is not None and not isinstance(fallback, (str, Signal)):
        raise TypeError("Component fallback must be a string, signal, or None.")
    screen.watch_file(path)
    state = State[Any](None)
    content = path.read_bytes()
    ref = hashlib.sha256(content).hexdigest()

    def decode(raw: Any) -> Any:
        if len(json.dumps(raw)) > 65536:
            raise ValueError("Component event exceeds 64 KiB.")
        return raw

    def render(fields: Props) -> Props:
        # Validate while the leaf still owns its error boundary, rather than
        # letting a nested NaN poison every send on the worker pipe.
        fields["data"] = json.loads(json.dumps(fields["data"], default=_plain, allow_nan=False))
        text = fields.get("fallback")
        if text is not None and not isinstance(text, str):
            raise TypeError("Component fallback must be a string or None.")
        return fields

    element_props: Props = {"ref": ref, "data": props, "replayable": False}
    if screen.exporting and fallback is not None:
        element_props["fallback"] = fallback
    screen.element(
        "component",
        element_props,
        key=key,
        span=span,
        control=Control(state, decode, lambda v: v, False, False),
        render=render,
        asset=ref,
    )
    screen.stage_asset(ref, content)
    return state


@lru_cache(maxsize=1)
def _plotly_asset() -> tuple[str, bytes]:
    from plotly.offline import get_plotlyjs

    content = get_plotlyjs().encode()
    return hashlib.sha256(content).hexdigest(), content


def plotly(
    fig: Any, *, height: int = 360, span: int | None = None, key: str | None = None
) -> None:
    """Load Plotly from the installed Python package, never a CDN or user-supplied script."""
    from plotly.io import to_json
    screen = current()
    ref, content = _plotly_asset()

    def render(fields: Props) -> Props:
        # Graph objects are already validated at construction; validate=False
        # avoids re-validating and stops raw figure dicts from being wrapped in
        # a Figure with the full default template.
        figure = json.loads(to_json(fields["figure"], validate=False))
        fields["figure"] = figure
        # Reserve the actual height before the asynchronous JS bundle loads.
        layout = figure.get("layout") if isinstance(figure, dict) else None
        fields["height"] = (layout.get("height") if isinstance(layout, dict) else None) or height
        return fields

    screen.element(
        "plotly",
        {"ref": ref, "figure": fig, "height": height},
        span=span,
        key=key,
        render=render,
        asset=ref,
    )
    screen.stage_asset(ref, content)
