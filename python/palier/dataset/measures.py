"""Small, backend-independent descriptions; no execution or implicit Python analysis."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

Operation = Literal["count", "sum", "mean", "min", "max", "count_distinct", "median", "quantile"]


@dataclass(frozen=True)
class Measure:
    operation: Operation
    column: str | None
    fraction: float = 0.5
    # Charts must distinguish an unobserved group from a measured zero.
    preserve_null: bool = False

    def __post_init__(self) -> None:
        if self.operation not in ("count", "sum", "mean", "min", "max", "count_distinct", "median", "quantile"):
            raise ValueError("Unknown aggregation.")
        if type(self.fraction) not in (int, float) or not 0 <= self.fraction <= 1:
            raise ValueError("Expected a quantile in [0, 1].")
        if self.column is None and self.operation == "count":
            return
        if not isinstance(self.column, str) or not self.column:
            raise ValueError("Expected a column name.")


def count() -> Measure:
    return Measure("count", None)


def sum(column: str) -> Measure:
    return Measure("sum", column)


def mean(column: str) -> Measure:
    return Measure("mean", column)


def min(column: str) -> Measure:
    return Measure("min", column)


def max(column: str) -> Measure:
    return Measure("max", column)


def count_distinct(column: str) -> Measure:
    return Measure("count_distinct", column)


def median(column: str) -> Measure:
    return Measure("median", column)


def quantile(column: str, q: float) -> Measure:
    return Measure("quantile", column, q)
