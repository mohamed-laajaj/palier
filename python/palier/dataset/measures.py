"""Small, backend-independent descriptions; no execution or implicit Python analysis."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from ..validation import _numeric_scalar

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
        object.__setattr__(self, "fraction", _numeric_scalar(self.fraction))
        if type(self.fraction) not in (int, float) or not 0 <= self.fraction <= 1:
            raise ValueError("Expected a quantile in [0, 1].")
        if self.column is None and self.operation == "count":
            return
        if not isinstance(self.column, str) or not self.column:
            raise ValueError("Expected a column name.")


def count() -> Measure:
    """Measure counting rows, nulls included: d.aggregate(rows=p.count())."""
    return Measure("count", None)


def sum(column: str) -> Measure:
    """Measure adding up a column: d.aggregate(total=p.sum("amount"))."""
    return Measure("sum", column)


def mean(column: str) -> Measure:
    """Measure averaging a column, for d.aggregate."""
    return Measure("mean", column)


def min(column: str) -> Measure:
    """Measure of the smallest value of a column, for d.aggregate."""
    return Measure("min", column)


def max(column: str) -> Measure:
    """Measure of the largest value of a column, for d.aggregate."""
    return Measure("max", column)


def count_distinct(column: str) -> Measure:
    """Measure counting the distinct non-null values of a column."""
    return Measure("count_distinct", column)


def median(column: str) -> Measure:
    """Measure of the median of a column, for d.aggregate."""
    return Measure("median", column)


def quantile(column: str, q: float) -> Measure:
    """Measure of the q quantile of a column, q in [0, 1], interpolated linearly."""
    return Measure("quantile", column, q)
