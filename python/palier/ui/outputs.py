"""Native presentation primitives using the server's existing wire kinds."""

from __future__ import annotations

import hashlib
import math
from decimal import Decimal
from numbers import Integral
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

from ..dataset import MeasureValue
from ..reactive import State
from ..validation import _numeric_scalar
from .screen import Control, Props, current

_MAX_IMAGE_BYTES = 20 << 20


def _image_mime(raw: bytes) -> str:
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if raw.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if raw.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "image/webp"
    raise ValueError("image expects PNG, JPEG, GIF or WebP bytes (SVG is refused).")


def _validate_image_url(url: str) -> str:
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in url):
        raise ValueError("Image URL contains control characters.")
    parsed = urlsplit(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError("Image URL must use http:// or https:// with a host.")
    return url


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
    if isinstance(value, float):
        if math.isnan(value):
            return "—"
        if value == 0.0:
            value = 0.0
    elif isinstance(value, Decimal):
        if value.is_nan():
            return "—"
        if value == 0:
            value = Decimal(0)
    if spec in ("EUR", "USD", "GBP"):
        # The fixed-point format on int otherwise goes through a float.
        if isinstance(value, Integral):
            value = Decimal(int(value))
        formatted = format(value, ".2f")
        if spec == "EUR":
            return formatted + " €"
        if spec == "USD":
            return "$" + formatted
        return "£" + formatted
    if spec == "percent":
        if isinstance(value, Integral):
            value = Decimal(int(value))
        return format(value, ".1%")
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
        if (format in (None, "EUR", "USD", "GBP", "percent") and isinstance(fields["value"], (Integral, float, Decimal))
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


def code(body: Any, *, language: str = "", span: int | None = None) -> None:
    """Monospaced code block with a copy button. Pass a signal to keep it live."""
    if not isinstance(language, str):
        raise TypeError("language must be a string.")

    def render(fields: Props) -> Props:
        fields["body"] = str(fields["body"])
        fields["language"] = str(fields.get("language") or "").strip()
        return fields

    current().element("code", {"body": body, "language": language}, render=render, span=span)


def progress(value: Any = None, *, label: Any = "", span: int | None = None) -> None:
    """Progress bar from 0 to 1, or indeterminate when value is None. Pass a signal to keep it live."""

    def render(fields: Props) -> Props:
        raw = _numeric_scalar(fields["value"])
        if raw is None:
            fields["value"] = None
        else:
            if type(raw) is bool or not isinstance(raw, (int, float, Decimal)):
                raise TypeError("progress value must be a number between 0 and 1, or None.")
            num = float(raw)
            if not math.isfinite(num) or not 0.0 <= num <= 1.0:
                raise ValueError("progress value must be between 0 and 1.")
            fields["value"] = num
        fields["label"] = "" if fields["label"] is None else str(fields["label"])
        return fields

    current().element("progress", {"value": value, "label": label}, render=render, span=span)


def image(
    source: Any,
    *,
    alt: str = "",
    caption: Any = None,
    width: int | None = None,
    span: int | None = None,
) -> None:
    """Display a PNG, JPEG, GIF or WebP image from bytes, a local path or an http(s) URL."""
    if not isinstance(alt, str):
        raise TypeError("alt must be a string.")
    width = _numeric_scalar(width)
    if width is not None and (type(width) is not int or not 1 <= width <= 4096):
        raise ValueError("width must be an integer between 1 and 4096.")
    screen = current()

    def render(fields: Props) -> Props:
        raw_source = fields.pop("source")
        out: Props = {"alt": str(fields.get("alt") or "")}
        cap = fields.get("caption")
        if cap is not None:
            out["caption"] = str(cap)
        if width is not None:
            out["width"] = width
        if isinstance(raw_source, str) and raw_source.startswith(("http://", "https://")):
            out["src"] = _validate_image_url(raw_source)
            return out
        if isinstance(raw_source, (bytes, bytearray, memoryview)):
            blob = bytes(raw_source)
        elif isinstance(raw_source, (Path, str)):
            path = Path(raw_source)
            if not path.is_file():
                raise ValueError(f"Image file not found: {raw_source!r}.")
            size = path.stat().st_size
            if size > _MAX_IMAGE_BYTES:
                raise ValueError("Image exceeds the 20 MiB limit.")
            blob = path.read_bytes()
        else:
            raise TypeError("image expects bytes, a file path, an http(s) URL or a signal.")
        if len(blob) > _MAX_IMAGE_BYTES:
            raise ValueError("Image exceeds the 20 MiB limit.")
        mime = _image_mime(blob)
        ref = "img-" + hashlib.sha256(blob).hexdigest()[:16]
        screen.stage_asset(ref, blob, mime=mime)
        out["ref"] = ref
        out["mime"] = mime
        return out

    props: Props = {"source": source, "alt": alt}
    if caption is not None:
        props["caption"] = caption
    screen.element("image", props, render=render, span=span)
