# Coming from Streamlit or Shiny for Python

[Français](fr/FROM_STREAMLIT_SHINY.md) · [Guides](README.md) · [Reactive model](REACTIVITY.txt) · [Templates](EXAMPLES.md)

Palier mounts your Python script **once per session** to build a reactive dependency graph. When a user moves a slider or picks a filter, only the outputs that depend on that signal recalculate — no top-to-bottom script rerun, no manual `st.session_state` plumbing, and no frontend build step.

Below are 10 concrete patterns comparing familiar Streamlit / Shiny idioms to idiomatic Palier.

## 1. Controls and derived values (no rerun)

In Streamlit, moving a widget reruns the entire file. In Shiny, you wrap outputs in `@render.*` functions. In Palier, controls return signals and outputs accept signals directly:

```python
import palier as p

qty = p.slider("Quantity", 1, 100, 4, key="qty")
price = p.number("Unit price", 25, min=0)
total = p.derived(lambda: qty() * price())
p.metric("Total", total, format="EUR")
```

## 2. Conditional UI (`@p.view` instead of top-level `if`)

A top-level Python `if` runs only once at mount. Put dynamic branches inside `@p.view` (analogous to Shiny's `@render.ui`, without manual HTML strings):

```python
import palier as p

show = p.toggle("Show breakdown", key="show")
qty = p.slider("Quantity", 1, 20, 5)

@p.view
def details():
    if show():
        p.text(p.derived(lambda: f"Line items: {qty()}"))
```

## 3. Loading a CSV and cascading filters

With `palier[data]` installed, `p.data("sales.csv")` builds a lazy plan. `distinct()` returns a reactive option list you can pass straight to a downstream `p.select()`:

```python
import palier as p

sales = p.data("sales.csv")
region = p.select("Region", sales.distinct("region"), key="region")
in_region = sales.where(region=region)
product = p.select("Product", in_region.distinct("product"), key="product")
scoped = in_region.where(product=product)
p.metric("Revenue", scoped.sum("revenue"), format="EUR")
```

## 4. Formatted tables and live CSV / XLSX exports

Instead of `st.dataframe(..., column_config=...)` plus a separate Pandas `to_excel()` buffer, pass `columns=` (Provisional) directly to `p.table()` and pass `table.filtered` to `p.download()` — Rust streams the filtered, sorted CSV or XLSX directly from Arrow:

```python
import palier as p

rows = {
    "sku": ["A1", "B2"],
    "revenue": [1250.0, 840.0],
    "margin": [0.32, 0.21],
    "quota": [88, 64],
}
t = p.table(
    rows,
    row_key="sku",
    columns={
        "revenue": {"label": "Revenue", "format": "euro"},
        "margin": {"label": "Margin", "format": "percent"},
        "quota": {"label": "Quota", "type": "progress", "min": 0, "max": 100},
    },
)
p.download("Export Excel", data=t.filtered, format="xlsx", excel_types="native")
```

## 5. Linked charts and cross-filtering

Clicking a bar in `p.bar(..., select="product")` filters downstream views via `chart.filtered` or `chart.selection`, without manually wiring callback IDs:

```python
import palier as p

sales = p.data("sales.csv")
by_product = p.bar(sales, x="product", y="revenue", agg="sum", select="product", format="EUR")
p.table(by_product.filtered)
```

## 6. Expensive reads with caching and cancellation

Replace `@st.cache_data` or Shiny's `ExtendedTask` with `@p.query`: inputs are declared explicitly, stale runs cancel cooperatively, and `scope="global"` shares results across sessions in the worker:

```python
import asyncio
import palier as p

units = p.number("Units", 10, min=1)

@p.query(inputs={"units": units}, scope="session", ttl="30s")
async def estimate(units, ctx):
    await asyncio.sleep(0.01)
    ctx.cancel_token.raise_if_cancelled()
    return units * 42

p.metric("Estimate", estimate, format="EUR")
```

## 7. Safe writes and forms (`@p.command`)

Never trigger a write from an `if st.button(...):` rerun branch. Declare writes with `@p.command`, bind displayed arguments with `args=(...)`, and use `ctx.intent_id` for database idempotency:

```python
import palier as p

units = p.number("Units", 5, min=1)

@p.command
def reserve(n, ctx: p.Context):
    return f"Booked {n} unit(s) (intent {ctx.intent_id[:8]})"

p.button("Reserve", command=reserve, args=(units,))
p.text(p.derived(lambda: reserve.result() or "Pending"))
```

## 8. Large SQL tables without loading everything into RAM

With `palier[duckdb]`, `palier[postgres]`, or `palier[bigquery]`, the same `p.data()` API pushes filters and aggregations to SQL and pages rows on demand:

```python
orders = p.data(p.sql.duckdb(database="sales.duckdb", table="orders"))
t = p.table(orders, remote=True, row_key="id")
p.download("Download CSV", data=t.filtered, format="csv")
```

See [Remote SQL tables](REMOTE_TABLES.md) for DuckDB, PostgreSQL snapshots, and BigQuery options.

## 9. Multi-page apps with shared filters

Declare shared filters above `p.navigation(...)` at the root of the script so switching pages preserves your scope:

```python
import palier as p

region = p.select("Region", ["All", "North", "South"], key="region")

def overview():
    p.text(p.derived(lambda: f"Overview for {region()}"))

def details():
    p.text(p.derived(lambda: f"Details for {region()}"))

p.navigation({"Overview": overview, "Details": details}, keep_alive=True)
```

## 10. Reproducible offline HTML reports

Freeze any app at an exact parameter combination into a single verified HTML file — ideal for executive snapshots or CI regression checks:

```sh
palier export html app.py --param region=North --strict -o report.html
```

Try the built-in interactive demo right away without cloning the repository:

```sh
palier demo
```
