"""JSON scalar conversion shared by component validation and the worker pipe."""

import re
from typing import Any

_SURROGATE_RE = re.compile(r"[\ud800-\udfff]")


def _plain(value: Any) -> Any:
    """JSON for what widgets and metrics may carry: numpy numbers, dates..."""
    raw = value.item() if hasattr(value, "item") else str(value)
    return _clean_utf8(raw)


def _clean_utf8(value: Any) -> Any:
    """Replace each lone UTF-16 surrogate with a single U+FFFD for strict UTF-8 Rust."""
    if isinstance(value, str):
        return _SURROGATE_RE.sub("\ufffd", value)
    if isinstance(value, dict):
        return {_clean_utf8(k): _clean_utf8(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_clean_utf8(item) for item in value]
    if isinstance(value, tuple):
        return tuple(_clean_utf8(item) for item in value)
    return value
