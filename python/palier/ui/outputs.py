"""Native presentation primitives using the server's existing wire kinds."""

from __future__ import annotations

from decimal import Decimal
from numbers import Integral
from typing import Any, Literal

from ..dataset import MeasureValue
from ..reactive import State
from ..validation import _numeric_scalar
from .screen import Control, Props, current


def _body(fields: Props) -> Props:
    fields["body"] = str(fields["body"])
    return fields


def title(body: Any, *, level: int = 1, span: int | None = None) -> None:
    """Heading with inline Markdown; level=1 is the largest. Pass a signal to keep it live."""
    current().element("title", {"body": body, "level": _numeric_scalar(level)}, render=_body, span=span)


def text(body: Any, *, span: int | None = None) -> None:
    """Literal monospaced text: line breaks are kept and Markdown is not interpreted.

    Pass a signal, p.text(n), or a p.derived formula to follow changes. Reading n() at the
    top level raises.
    """
    current().element("text", {"body": body}, render=_body, span=span)


def markdown(body: Any, *, span: int | None = None) -> None:
    """Markdown block: headings, lists, tables, code, quotes and links.

    Raw HTML is shown as text. Pass a signal to keep it live.
    """
    current().element("markdown", {"body": body}, render=_body, span=span)


def _formatted(value: Any, spec: str | None) -> str:
    if value is None:
        return "—"
    if spec == "EUR":
        # The fixed-point format on int otherwise goes through a float.
        if isinstance(value, Integral):
            value = Decimal(int(value))
        return format(value, ".2f") + " €"
    return format(value, spec) if spec else str(value)


def metric(
    label: str,
    value: Any,
    *,
    format: str | None = None,
    delta: Any = None,
    delta_color: Literal["normal", "inverse", "off"] = "normal",
    sparkline: Any = None,
    chart_type: str = "line",
    span: int | None = None,
    bind: State[str] | None = None,
    key: str | None = None,
) -> None:
    """A read-only value unless bound to a choice. Activation sets the stable key, never the displayed text."""
    props: Props = {"label": label, "value": value, "delta": delta}
    if delta_color not in ("normal", "inverse", "off"):
        raise ValueError("Expected delta_color='normal', 'inverse' or 'off'.")
    if delta_color != "normal":
        props["delta_color"] = delta_color
    if chart_type not in ("line", "area", "bar"):
        raise ValueError("Expected line, area or bar.")
    if sparkline is not None:
        props.update(chart_data=sparkline, chart_type=chart_type)
    control = None
    if bind is not None:
        if not isinstance(bind, State) or not isinstance(bind.peek(), str) or not key:
            raise TypeError("An interactive metric needs a string state and a stable key.")

        def choose(raw: Any) -> str:
            if raw is not True:
                raise ValueError("Expected a metric activation.")
            return key

        props["choice"] = bind
        control = Control(bind, choose, lambda choice: choice == key, False, replayable=False)

    def render(fields: Props) -> Props:
        fields["value"] = _numeric_scalar(fields["value"])
        if "chart_data" in fields:
            import math

            points = [float(v) if v is not None else None for v in fields["chart_data"]]
            fields["chart_data"] = [v if v is not None and math.isfinite(v) else None for v in points]
        if "choice" in fields:
            fields["active"] = fields.pop("choice") == key
        if (format in (None, "EUR") and isinstance(fields["value"], (Integral, float, Decimal))
                and not isinstance(fields["value"], bool)):
            fields["number_kind"] = format or "plain"
        fields["value"] = _formatted(fields["value"], format)
        if fields["delta"] is not None:
            fields["delta"] = str(fields["delta"])
        return fields

    current().element("metric", props, render=render, span=span, control=control, key=key,
                      filter_inputs=value.filter_inputs if isinstance(value, MeasureValue) else frozenset())


def callout(body: Any, *, tone: str = "info", span: int | None = None) -> None:
    """Message box. tone is info, success, warning or error; the body accepts inline Markdown."""
    if tone not in ("info", "success", "warning", "error"):
        raise ValueError("Expected info, success, warning or error.")
    current().element("callout", {"body": body, "tone": tone}, render=_body, span=span)


def badge(body: Any, *, tone: str = "neutral", span: int | None = None) -> None:
    """A short, non-interactive status. Include the meaning in the text, not just its colour."""
    if tone not in ("neutral", "info", "success", "warning", "error", "accent"):
        raise ValueError("Expected neutral, info, success, warning, error or accent.")
    current().element("badge", {"body": body, "tone": tone}, render=_body, span=span)
