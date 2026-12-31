"""Stable identities for async readers within a compiled program revision."""

from __future__ import annotations

import hashlib
import pickle
import warnings
from collections.abc import Callable
from types import FunctionType
from typing import Any
from weakref import ref

APP_MODULE_PREFIX = "_palier_app_"


class _Instance:
    """Key by identity, not user-defined equality or an address that can be reused."""

    def __init__(self, value: Any) -> None:
        self.address = id(value)
        self.get: Callable[[], Any]
        try:
            self.get = ref(value)
        except TypeError:
            # Some clients have no weakref slot. Keep them only for the
            # lifetime of their bounded cache entry, not the helper's globals.
            self.get = lambda: value

    def __hash__(self) -> int:
        return self.address

    def __eq__(self, other: object) -> bool:
        item = self.get()
        return self is other or (isinstance(other, _Instance) and item is not None and item is other.get())


def reader_key(func: Callable[..., Any], *, cache_key: str | None = None, notify: bool = False) -> object:
    """Distinguish factory captures without retaining a session or inspecting its object graph."""
    if not isinstance(func, FunctionType):
        # A callable instance can carry a private connection. Never merge
        # different instances simply because their __call__ shares bytecode.
        return _Instance(func)
    module = func.__module__
    if module and module.startswith(APP_MODULE_PREFIX):
        module = "__main__"  # The compiled program, not its mount, owns shared readers.
    identity = (module, func.__qualname__, func.__code__)
    if cache_key is not None:
        return (*identity, "explicit", cache_key)
    try:
        cells = tuple(cell.cell_contents for cell in func.__closure__ or ())
    except ValueError:  # an enclosing variable has not been assigned yet
        return ref(func)
    defaults = func.__defaults__ or ()
    named = sorted((func.__kwdefaults__ or {}).items())
    objects = []

    def part(value: Any) -> Any:
        if type(value) in (str, bytes, int, float, bool, type(None)):
            return value
        objects.append(_Instance(value))
        return ("instance", len(objects))

    captures = pickle.dumps(
        (tuple(map(part, cells)), tuple(map(part, defaults)), [(k, part(v)) for k, v in named]), protocol=5
    )
    if objects and notify:
        warnings.warn(
            f"{func.__qualname__}: shared @query captures an object. Only the same instance "
            "shares results; use inputs= or cache_key= for equivalent clients.",
            RuntimeWarning,
            stacklevel=4,
        )
    return (*identity, hashlib.sha256(captures).digest(), *objects)
