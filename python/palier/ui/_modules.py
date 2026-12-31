"""Classes and functions declared in the app script belong to one mount, not to an importable module."""

from __future__ import annotations

import hashlib
import io
import pickle
import sys
import warnings
from collections import UserDict
from collections.abc import Mapping
from itertools import count
from types import CodeType, FunctionType, ModuleType
from typing import Any

from ..reactive.identity import APP_MODULE_PREFIX, _Instance

_mount_ids = count()


class _ScriptLocals(UserDict[str, Any]):
    """Top-level guards see __main__; class bodies resolve the real module in globals."""

    def __init__(self, namespace: dict[str, Any]) -> None:
        self.data = namespace

    def __getitem__(self, key: str) -> Any:
        return "__main__" if key == "__name__" else self.data[key]


class AppModule:
    def __init__(self, code: CodeType) -> None:
        self.name = f"{APP_MODULE_PREFIX}{next(_mount_ids)}"
        self.module = ModuleType(self.name)
        self.module.__file__ = code.co_filename
        sys.modules[self.name] = self.module

    def execute(self, code: CodeType) -> dict[str, Any]:
        namespace = self.module.__dict__
        exec(code, namespace, _ScriptLocals(namespace))  # noqa: S102 - trusted local script
        return namespace

    def close(self) -> None:
        if sys.modules.get(self.name) is self.module:
            del sys.modules[self.name]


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
        if not isinstance(item, (type, FunctionType)):
            return NotImplemented
        module = getattr(item, "__module__", "") or ""
        if module.startswith(APP_MODULE_PREFIX) or (module == "__main__" and not _importable(item)):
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
