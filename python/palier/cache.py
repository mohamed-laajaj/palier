"""Size estimates and lifetime parsing for the query broker."""

import datetime as dt
import itertools
import sys
from typing import Any

from .errors import PalierError


def estimate_weight_bytes(value: Any, _depth: int = 4) -> int:
    """Estimate memory weight in bytes of a cached value (DataFrame/Arrow/ndarray/bytes/containers)."""
    if value is None:
        return 0
    t = type(value)
    if t in (bytes, bytearray):
        return len(value)
    if t is memoryview:
        return value.nbytes
    if t is str:
        return sys.getsizeof(value)
    if t in (int, float, bool, complex):
        return sys.getsizeof(value)
    mod = t.__module__
    if mod.startswith("numpy") and hasattr(value, "nbytes"):
        return int(value.nbytes)
    if mod.startswith("pyarrow"):
        if hasattr(value, "nbytes"):
            return int(value.nbytes)
        if hasattr(value, "size"):
            return int(value.size)
    if mod.startswith("pandas") and hasattr(value, "memory_usage"):
        try:
            usage = value.memory_usage(deep=True)
            return int(usage.sum()) if hasattr(usage, "sum") else int(usage)
        except (TypeError, ValueError, AttributeError):
            usage = value.memory_usage(deep=False)
            return int(usage.sum()) if hasattr(usage, "sum") else int(usage)
    if mod.startswith("polars") and hasattr(value, "estimated_size"):
        try:
            return int(value.estimated_size())
        except (TypeError, ValueError, AttributeError):
            return sys.getsizeof(value)
    base = sys.getsizeof(value)
    if _depth <= 0:
        return base
    if t in (list, tuple, set, frozenset):
        n = len(value)
        if n == 0:
            return base
        limit = 64
        if n <= limit:
            return base + sum(estimate_weight_bytes(item, _depth - 1) for item in value)
        sample = list(itertools.islice(value, limit))
        sample_bytes = sum(estimate_weight_bytes(item, _depth - 1) for item in sample)
        return base + int(sample_bytes * (n / limit))
    if t is dict:
        n = len(value)
        if n == 0:
            return base
        limit = 64
        if n <= limit:
            return base + sum(
                estimate_weight_bytes(k, _depth - 1) + estimate_weight_bytes(v, _depth - 1)
                for k, v in value.items()
            )
        sample = list(itertools.islice(value.items(), limit))
        sample_bytes = sum(
            estimate_weight_bytes(k, _depth - 1) + estimate_weight_bytes(v, _depth - 1)
            for k, v in sample
        )
        return base + int(sample_bytes * (n / limit))
    return base


def _seconds(ttl: float | str | dt.timedelta | None) -> float | None:
    if ttl is None or isinstance(ttl, (int, float)):
        return ttl
    if isinstance(ttl, dt.timedelta):
        return ttl.total_seconds()
    units = {"s": 1.0, "m": 60.0, "h": 3600.0, "d": 86400.0}
    s = ttl.strip()
    if s and s[-1] in units:
        try:
            num = float(s[:-1])
        except ValueError as err:
            raise PalierError(
                f'ttl="{ttl}" is not understood. Use seconds, a timedelta, or "10m", "1h", "7d".'
            ) from err
        if num >= 0:
            return num * units[s[-1]]
    raise PalierError(f'ttl="{ttl}" is not understood. Use seconds, a timedelta, or "10m", "1h", "7d".')
