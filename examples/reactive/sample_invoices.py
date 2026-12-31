"""Reproducible, entirely synthetic invoices. No network or customer data."""

from __future__ import annotations

import os
import tempfile
from pathlib import Path

import polars as pl

ROWS = 500_000
MONTHS = ["September 2026", "August 2026", "July 2026", "June 2026"]
REGIONS = ["North", "West", "South", "East", "Central", "Island"]


def invoices(n: int = ROWS, *, territories: bool = False) -> pl.DataFrame:
    """Optionally expose the original territory, before the August reassignment."""
    i = pl.col("i")
    month = i * 4 // n
    area = (i * 197 + 11) % 1009 % 20
    territory = (
        pl.when(area < 5)
        .then(0)
        .when(area < 9)
        .then(1)
        .when(area < 13)
        .then(2)
        .when(area < 16)
        .then(3)
        .when(area < 19)
        .then(4)
        .otherwise(5)
    )
    region = pl.when((month == 1) & (territory == 5)).then(4).otherwise(territory)
    wholesale = (i * 43 % 251) < 70
    units = 1 + (i * 71 % 997) % pl.when(wholesale).then(24).otherwise(5)
    returns = ((i * 37 % 991) < 11 + region).cast(pl.Int32)
    return pl.DataFrame({"i": pl.int_range(0, n, eager=True)}).select(
        (pl.lit("P") + (i + 1).cast(pl.String).str.zfill(6)).alias("customer_id"),
        pl.lit(pl.Series(MONTHS)).gather(month).alias("month"),
        pl.date(
            2026, 9 - month, 1 + (i * 83 % 1013) % pl.when(month.is_in([0, 3])).then(30).otherwise(31)
        ).alias("invoice_date"),
        pl.when(wholesale).then(pl.lit("Wholesale")).otherwise(pl.lit("Retail")).alias("segment"),
        pl.lit(pl.Series(REGIONS)).gather(region).alias("region"),
        (units * (19 + (i * 29 % 971) % 17) + 35 + (i * 53 % 1019) % 120).cast(pl.Int32).alias("revenue"),
        units.cast(pl.Int32).alias("units"),
        returns.alias("returns"),
        *([pl.lit(pl.Series(REGIONS)).gather(territory).alias("territory")] if territories else []),
    )


def demo_file() -> Path:
    """Publish a complete file even if two workers start together."""
    dest = Path(__file__).with_name("sample_invoices.parquet")
    if not dest.exists():
        # Do not reopen an existing NamedTemporaryFile on Windows.
        with tempfile.TemporaryDirectory(dir=dest.parent) as tmp:
            staged = Path(tmp) / dest.name
            invoices().write_parquet(staged)
            try:
                os.link(staged, dest)
            except FileExistsError:
                pass  # Another worker published first.
    return dest
