"""Validate control domains and untrusted wire values."""

import math
from collections.abc import Callable, Iterable
from typing import Any

from .errors import PalierError

_JS_SAFE_INTEGER = 2**53 - 1


def _numeric_scalar(value: Any) -> Any:
    """Normalize only numeric scalars, not arrays, booleans or temporal values."""
    if type(value).__module__.split(".")[0] == "numpy":
        import numpy as np

        if isinstance(value, np.generic):
            if value.dtype.kind in ("i", "u"):
                return int(value)
            if value.dtype.kind == "f":
                return float(value)
    return value


def _unwrap(value: Any) -> Any:
    if hasattr(value, "item") and not isinstance(value, (dict, list, tuple, set)):
        try:
            return value.item()
        except (ValueError, TypeError, IndexError, AttributeError):
            return value
    return value


def _raw_option_items(options: Any) -> list[Any]:
    """Extract unwrapped items in caller order (DataFrame/Polars first column or iterable)."""
    if hasattr(options, "columns") and hasattr(options, "iloc") and getattr(options, "ndim", 0) == 2:
        raw_items = options.iloc[:, 0].tolist() if len(options.columns) else []
    elif type(options).__module__.startswith("polars") and hasattr(options, "to_series") and hasattr(options, "width"):
        raw_items = options.to_series(0).to_list() if options.width else []
    elif isinstance(options, Iterable):
        raw_items = list(options)
    else:
        raw_items = []
    return [_unwrap(item) for item in raw_items]


def _options(options: Any, format_func: Callable[[Any], str], *, name: str = "") -> tuple[list, list[str]]:
    # A DataFrame supplies options from its first column, not column names.
    raw_items = _raw_option_items(options)
    values: list[Any] = []
    labels: list[str] = []
    seen: dict[str, Any] = {}
    for v in raw_items:
        lbl = str(format_func(v))
        if lbl in seen:
            # Distinct options collapsing to the same label are still an error;
            # identical duplicate values (e.g. ['a', 'a', 'b']) deduplicate cleanly.
            if seen[lbl] == v and type(seen[lbl]) is type(v):
                continue
            shown = str(v) if str(seen[lbl]) == str(v) else lbl
            prefix = f"{name}: " if name else ""
            raise PalierError(
                f"{prefix}Option labels must be distinct: {shown!r} is shared by "
                f"{type(seen[lbl]).__name__} and {type(v).__name__}. "
                "Pass values with distinct string representations."
            )
        seen[lbl] = v
        values.append(v)
        labels.append(lbl)
    return values, labels


def _need(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def _number(raw: Any, like: type, *, name: str = "") -> int | float:
    raw = _numeric_scalar(raw)
    prefix = f"{name}: " if name else ""
    if isinstance(raw, int) and not isinstance(raw, bool):
        _need(
            abs(raw) <= _JS_SAFE_INTEGER,
            f"{prefix}integer is not representable by the browser (must be within ±{_JS_SAFE_INTEGER}).",
        )
    expected = "a finite integer" if like is int else "a finite number"
    if isinstance(raw, float) and not math.isfinite(raw):
        raise ValueError(f"{prefix}not a number (expected {expected}, got non-finite float {raw}).")
    _need(
        isinstance(raw, (int, float)) and not isinstance(raw, bool),
        f"{prefix}not a number (expected {expected}, got {type(raw).__name__}; pass a Python int or float).",
    )
    if like is int:
        _need(
            abs(raw) <= _JS_SAFE_INTEGER and raw == int(raw),
            f"{prefix}not a safe integer (expected a Python int within ±{_JS_SAFE_INTEGER}, got {type(raw).__name__} {raw}).",
        )
    return int(raw) if like is int else float(raw)


def _between(value, low, high, *, name: str = ""):
    if (low is not None and value < low) or (high is not None and value > high):
        if low is not None and high is not None:
            bounds = f"[{low}, {high}]"
        elif low is not None:
            bounds = f">= {low}"
        else:
            bounds = f"<= {high}"
        prefix = f"{name}: " if name else ""
        raise ValueError(f"{prefix}value {value} is out of range (expected {bounds}).")
    return value


def _string(raw: Any, max_chars: int | None = None) -> str:
    _need(isinstance(raw, str) and (max_chars is None or len(raw) <= max_chars), "not a valid text")
    return raw
