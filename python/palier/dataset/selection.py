"""Filter intent is distinct from a collection of allowed values."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from enum import Enum
from typing import Generic, Literal, TypeVar

T = TypeVar("T")


class _Predicate(Enum):
    """Filter markers: p.ALL keeps every row, p.NULL keeps the rows whose value is null."""
    ALL = "all"
    NULL = "null"

    def __repr__(self) -> str:
        return f"palier.{self.name}"

    def __str__(self) -> str:
        return "All" if self is _Predicate.ALL else "NULL"


ALL = _Predicate.ALL
NULL = _Predicate.NULL


@dataclass(frozen=True)
class Selection(Generic[T]):
    """Logical values, never positions in a sorted or filtered page."""

    keys: tuple[T, ...] = ()
    empty: Literal["all", "none"] = "all"

    def __post_init__(self) -> None:
        if self.empty not in ("all", "none") or not isinstance(self.keys, tuple):
            raise ValueError("Selection requires a tuple of keys and empty='all' or 'none'.")

    def __len__(self) -> int:
        return len(self.keys)

    def __iter__(self) -> Iterator[T]:
        return iter(self.keys)
