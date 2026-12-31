"""Mount once and fold native wire operations into a standalone, settled view."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from time import monotonic
from typing import Any

from ..config import Project
from .screen import Props
from .session import Program, ReactiveSession


class SnapshotError(RuntimeError):
    """The selected screen could not settle to a usable snapshot."""


def _control_value(element: Props, raw: list[str]) -> Any:
    kind = element["kind"]
    if kind in ("multiselect", "date_range"):
        return raw
    if len(raw) != 1:
        raise ValueError("Only multiple selects accept repeated parameters.")
    value = raw[0]
    if kind in ("selectbox", "text_input", "text_area", "date_input"):
        return value
    if kind in ("toggle", "number_input", "slider"):
        return json.loads(value)
    if kind == "tabs" and "active_index" in element["props"]:
        return element["props"]["labels"].index(value)
    raise ValueError("Expected a keyed input or lazy tab, never a command.")


def capture(
    source: str,
    path: str,
    project: Project,
    emit: Callable[[Props], None],
    parameters: dict[str, list[str]] | None,
    timeout: float,
) -> list[Props]:
    # Compile the supplied text, not a second read of a potentially changed file.
    program = Program(Path(path), project, compile(source, path, "exec", dont_inherit=True))
    elements: dict[str, Props] = {}
    buffers: dict[str, Props] = {}

    def receive(op: Props) -> None:
        kind = op["op"]
        if kind == "set":
            elements[op["id"]] = op
        elif kind == "del":
            elements.pop(op["id"], None)
        elif kind == "table":
            buffers[op["ref"]] = op
        elif kind == "page":
            emit(op)

    app = ReactiveSession(program, receive, exporting=True)
    try:
        app.run()
        deadline = monotonic() + timeout

        def settle() -> None:
            try:
                app.settle(max(0, deadline - monotonic()))
            except TimeoutError as exc:
                raise SnapshotError(f"Native reads did not settle within {timeout:g}s.") from exc
            # A cascade may replace a large table at every parameter. Retain
            # only the buffers still referenced by the settled screen.
            live = {op["props"]["ref"] for op in elements.values() if op["kind"] == "dataframe"}
            for ref in buffers.keys() - live:
                del buffers[ref]

        settle()
        # Apply parameters in declaration order. The first can change the
        # options or even mount the next input. Never synthesize an intent.
        for key, raw in (parameters or {}).items():
            ident = "k:" + key
            if ident not in elements:
                raise ValueError(f"Unknown control for --param: {key!r}.")
            try:
                changes = app.prepare({ident: _control_value(elements[ident], raw)})
            except ValueError as exc:
                raise ValueError(f"Invalid --param {key!r}: {exc}") from exc
            app.update(changes)
            settle()
        for element in elements.values():
            if element["kind"] == "error":
                raise SnapshotError(element["props"]["body"])
            if element["kind"] == "spinner":
                raise SnapshotError("An input is still pending with no active query.")
            if element["kind"] == "dataframe":
                ref = element["props"]["ref"]
                if ref in buffers:
                    emit(buffers.pop(ref))
        return list(elements.values())
    finally:
        app.close()
