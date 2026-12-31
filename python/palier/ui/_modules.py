"""Classes and functions declared in the app script belong to one mount, not to an importable module."""

from __future__ import annotations

import hashlib
import io
import pickle
import sys
import warnings
from collections.abc import Mapping
from types import FunctionType
from typing import Any

from ..reactive.identity import _Instance


def _declared(position: int) -> None:
    """Stand in for an object keyed by identity. A cache key is never unpickled."""


def _importable(item: Any) -> bool:
    found: Any = sys.modules.get("__main__")
    for name in item.__qualname__.split("."):
        found = getattr(found, name, None)
    return found is item


class _KeyPickler(pickle.Pickler):
    def __init__(self, file: io.BytesIO) -> None:
        super().__init__(file, protocol=5)
        self.local: list[Any] = []

    def reducer_override(self, item: Any) -> Any:
        # The script runs under the name __main__, but that module is the
        # process's own (the worker). Each mount also creates its own classes:
        # two sessions never hold the same one, whatever its name.
        if (
            isinstance(item, (type, FunctionType))
            and getattr(item, "__module__", None) == "__main__"
            and not _importable(item)
        ):
            self.local.append(item)
            return _declared, (len(self.local),)
        return NotImplemented


def input_key(values: Mapping[str, Any], *, shared: str = "") -> tuple[Any, ...]:
    """Identify a snapshot of inputs by type and value. ``shared`` names a reader other sessions can join."""
    buffer = io.BytesIO()
    pickler = _KeyPickler(buffer)
    pickler.dump(sorted(values.items()))
    if pickler.local and shared:
        names = ", ".join(sorted({item.__qualname__ for item in pickler.local}))
        warnings.warn(
            f"{shared}: a shared query input uses {names}, declared in the app script. Only its own "
            "session shares results; declare it in an imported module to share across sessions.",
            RuntimeWarning,
            stacklevel=2,
        )
    return (hashlib.sha256(buffer.getbuffer()).digest(), *map(_Instance, pickler.local))
