"""Built-in interactive Palier demo runnable directly from the base wheel (pyarrow only)."""

from __future__ import annotations

from typing import TypedDict

import palier as p


class _RawRow(TypedDict):
    sku: str
    product: str
    region: str
    channel: str
    revenue: float
    cost: float
    target_pct: int
    trend: str


class _ScopedRow(TypedDict):
    sku: str
    product: str
    region: str
    channel: str
    revenue: float
    margin: float
    target_pct: int
    trend: str


_RAW_ROWS: tuple[_RawRow, ...] = (
    {"sku": "DESK-01", "product": "Standing Desk", "region": "North", "channel": "Direct", "revenue": 48200.0, "cost": 26500.0, "target_pct": 94, "trend": "[62,68,74,79,85,94]"},
    {"sku": "DESK-02", "product": "Standing Desk", "region": "South", "channel": "Partner", "revenue": 31400.0, "cost": 18200.0, "target_pct": 81, "trend": "[45,50,53,58,61,66]"},
    {"sku": "DESK-03", "product": "Standing Desk", "region": "West", "channel": "Online", "revenue": 54900.0, "cost": 29100.0, "target_pct": 100, "trend": "[70,76,82,88,92,99]"},
    {"sku": "DESK-04", "product": "Standing Desk", "region": "Central", "channel": "Direct", "revenue": 39600.0, "cost": 22900.0, "target_pct": 88, "trend": "[55,58,62,67,71,75]"},
    {"sku": "CHAIR-01", "product": "Task Chair", "region": "North", "channel": "Online", "revenue": 29800.0, "cost": 15400.0, "target_pct": 91, "trend": "[40,42,46,51,54,58]"},
    {"sku": "CHAIR-02", "product": "Task Chair", "region": "South", "channel": "Direct", "revenue": 22600.0, "cost": 12800.0, "target_pct": 74, "trend": "[38,37,39,40,42,44]"},
    {"sku": "CHAIR-03", "product": "Task Chair", "region": "West", "channel": "Partner", "revenue": 35100.0, "cost": 19100.0, "target_pct": 86, "trend": "[48,52,55,60,63,68]"},
    {"sku": "CHAIR-04", "product": "Task Chair", "region": "Central", "channel": "Online", "revenue": 27400.0, "cost": 14600.0, "target_pct": 83, "trend": "[41,44,45,49,52,54]"},
    {"sku": "LAMP-01", "product": "Desk Lamp", "region": "North", "channel": "Partner", "revenue": 16400.0, "cost": 7900.0, "target_pct": 96, "trend": "[22,25,27,29,31,34]"},
    {"sku": "LAMP-02", "product": "Desk Lamp", "region": "South", "channel": "Online", "revenue": 14900.0, "cost": 7400.0, "target_pct": 79, "trend": "[21,23,22,25,27,29]"},
    {"sku": "LAMP-03", "product": "Desk Lamp", "region": "West", "channel": "Direct", "revenue": 19200.0, "cost": 8900.0, "target_pct": 92, "trend": "[26,28,31,33,36,39]"},
    {"sku": "LAMP-04", "product": "Desk Lamp", "region": "Central", "channel": "Partner", "revenue": 12800.0, "cost": 6500.0, "target_pct": 72, "trend": "[20,21,21,22,24,25]"},
    {"sku": "DOCK-01", "product": "USB-C Dock", "region": "North", "channel": "Direct", "revenue": 24300.0, "cost": 11200.0, "target_pct": 89, "trend": "[32,34,37,41,43,47]"},
    {"sku": "DOCK-02", "product": "USB-C Dock", "region": "South", "channel": "Partner", "revenue": 18500.0, "cost": 9400.0, "target_pct": 77, "trend": "[28,29,30,32,34,35]"},
    {"sku": "DOCK-03", "product": "USB-C Dock", "region": "West", "channel": "Online", "revenue": 28900.0, "cost": 13100.0, "target_pct": 95, "trend": "[39,42,46,49,53,57]"},
    {"sku": "DOCK-04", "product": "USB-C Dock", "region": "Central", "channel": "Direct", "revenue": 21100.0, "cost": 10300.0, "target_pct": 84, "trend": "[30,32,33,36,38,41]"},
)

_MONTHS: tuple[tuple[str, float], ...] = (
    ("2026-07", 0.84),
    ("2026-08", 0.89),
    ("2026-09", 0.94),
    ("2026-10", 0.97),
    ("2026-11", 1.03),
    ("2026-12", 1.00),
)

p.page(title="Palier Demo — Regional Sales", layout="wide")
p.title("Regional Sales & Margin Workbench")
p.text("Built-in demo running on the minimal Palier base install (PyArrow + Rust, no extra packages required).")

with p.filters("Scope & scenario"):
    region = p.select("Region", ["All", "North", "South", "West", "Central"], key="region")
    channel = p.select("Channel", ["All", "Direct", "Partner", "Online"], key="channel")
    discount = p.slider("Scenario discount (%)", 0, 25, 0, key="discount")


@p.derived
def scoped_rows() -> list[_ScopedRow]:
    reg = region()
    ch = channel()
    factor = 1.0 - (discount() / 100.0)
    out: list[_ScopedRow] = []
    for row in _RAW_ROWS:
        if reg not in (None, "All") and row["region"] != reg:
            continue
        if ch not in (None, "All") and row["channel"] != ch:
            continue
        net = round(row["revenue"] * factor, 2)
        margin = (net - row["cost"]) / net if net > 0 else 0.0
        out.append(
            {
                "sku": row["sku"],
                "product": row["product"],
                "region": row["region"],
                "channel": row["channel"],
                "revenue": net,
                "margin": margin,
                "target_pct": row["target_pct"],
                "trend": row["trend"],
            }
        )
    return out


@p.derived
def total_revenue() -> float:
    return sum((r["revenue"] for r in scoped_rows()), 0.0)


@p.derived
def avg_margin() -> float:
    rows = scoped_rows()
    if not rows:
        return 0.0
    return sum((r["margin"] for r in rows), 0.0) / len(rows)


@p.derived
def avg_quota() -> float:
    rows = scoped_rows()
    if not rows:
        return 0.0
    return sum((r["target_pct"] for r in rows), 0) / (100.0 * len(rows))


@p.derived
def active_skus() -> int:
    return len(scoped_rows())


@p.derived
def by_product() -> dict[str, list[str] | list[float]]:
    totals: dict[str, float] = {}
    for r in scoped_rows():
        totals[r["product"]] = totals.get(r["product"], 0.0) + r["revenue"]
    return {"product": list(totals.keys()), "revenue": list(totals.values())}


@p.derived
def by_month() -> dict[str, list[str] | list[float]]:
    base = total_revenue() / 6.0
    return {
        "month": [m for m, _ in _MONTHS],
        "revenue": [round(base * mult, 2) for _, mult in _MONTHS],
    }


@p.derived
def table_columns_data() -> dict[str, list[object]]:
    rows = scoped_rows()
    return {
        "sku": [r["sku"] for r in rows],
        "product": [r["product"] for r in rows],
        "region": [r["region"] for r in rows],
        "channel": [r["channel"] for r in rows],
        "revenue": [r["revenue"] for r in rows],
        "margin": [r["margin"] for r in rows],
        "target_pct": [r["target_pct"] for r in rows],
        "trend": [r["trend"] for r in rows],
    }


with p.metrics():
    p.metric("Net revenue", total_revenue, format="EUR")
    p.metric("Average margin", avg_margin, format="percent")
    p.metric("Quota attainment", avg_quota, format="percent")
    p.metric("Active SKUs", active_skus)

with p.analysis():
    p.bar(by_product, x="product", y="revenue", format="EUR", order="value", title="Net revenue by product")
    p.line(by_month, x="month", y="revenue", format="EUR", title="Monthly revenue run-rate")

sales_table = p.table(
    table_columns_data,
    row_key="sku",
    height=340,
    columns={
        "sku": {"label": "SKU"},
        "product": {"label": "Product"},
        "region": {"label": "Region"},
        "channel": {"label": "Channel"},
        "revenue": {"label": "Net revenue", "format": "euro", "help": "Revenue after scenario discount"},
        "margin": {"label": "Margin", "format": "percent", "help": "Gross margin after discount"},
        "target_pct": {"label": "Quota", "type": "progress", "min": 0, "max": 100},
        "trend": {"label": "6M trend", "type": "line_chart", "y_min": 0},
    },
)

with p.grid(2):
    p.download("Download filtered XLSX", data=sales_table.filtered, format="xlsx", excel_types="native")
    p.text(
        p.derived(
            lambda: f"{len(sales_table.selection())} SKU(s) selected · Next step: run `palier init my_sales --template sales` to load your own CSV."
        )
    )
