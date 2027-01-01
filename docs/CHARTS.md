# Native and Plotly charts

[Français](fr/CHARTS.md) · [Run the gallery](../examples/reactive/charts.py)

Install the `data` extra. Run `palier run examples/reactive/charts.py`, or create an offline copy with `palier export html examples/reactive/charts.py --strict -o charts.html`. The gallery uses only public APIs and sample data.

1. **Overview.** November revenue of €1,174,000 plus €86,000 and €35,000, less €46,000 and €18,000, equals December revenue of €1,231,000. The four products reconcile with that total. The matrix explains the €31,000 difference from budget. Bullet markers represent targets, not ceilings.
2. **Channels.** Pick a quarter in either bar chart. Both selections use the same key even when bars sort differently. The table follows the selection; the area charts keep the full year.
3. **Invoices.** Select a histogram bin and then a bubble. The table shows the invoice, not an arbitrary row with the same age. Bubble size represents units sold. This independent sample contains 120 invoices.
4. **Limits.** Compare missing and zero cells, signed shifts, a waterfall crossing zero, six close line endpoints and a two-day gap.

| Question | Native API |
|---|---|
| How does a measure evolve? | `p.line` with `cadence="day"` for expected daily data |
| How does a total split over time? | `p.area`; use `stacked="percent"` for shares |
| Which categories lead? | `p.bar` with `order="value"` or horizontal bars |
| Which points are related? | `p.scatter` with a stable selection key, optional color and size |
| What explains a change? | `p.waterfall` with an explicit starting amount |
| Where are values concentrated? | `p.heatmap` with two dimensions and a value |
| Which categories hit their targets? | `p.bullet` with a target column |
| How are observations distributed? | `p.histogram` with bins and a quantitative column |

Finite NumPy scalars, including pandas aggregates, work as `y_ref`, `start`, `target` and point `size`. `bins` requires an integer from 1 to 200. Booleans, arrays and durations are not numbers here.

On `p.bar`, `p.line` and `p.area`, `order="data"` preserves first-appearance row order for local datasets (use a `polars.Enum` column when you need a fixed domain order across filtered subsets). By default, `p.line` and `p.area` sort numeric and temporal x-axes ascending while keeping string categories in input order; `p.bar` accepts `order="label"`, `"value"` or `"data"`. `p.metric(..., format=...)` supports `"EUR"`, `"USD"`, `"GBP"`, `"percent"` or any Python format specifier, displaying `NaN` as `"—"` and normalizing `-0.0` to `0`.

Pass signals or datasets, not a repeatedly reconstructed component tree. `select=` names the logical value; use the returned selection or filtered dataset in the detail view. Hover is not a committed filter. Use a shared selection state when views should stay linked. Do not identify a row by the position of a sampled point. A stale selection must be checked against its data version.

Missing values and gaps in a declared cadence break a line. Sampling preserves gap boundaries and extrema across series. A budget too small for mandatory points must not silently join segments. The inspector and strict export are useful when checking dense charts. A day without records may mean zero in a complete register, but the chart cannot infer that assumption; express it in the source.

## Reading a metric change

For `p.metric(delta=...)`, the arrow follows the sign of the first displayed amount or duration, both live and in HTML. A rounded zero (`−0.00 %`), `0:00` and text without a leading number stay neutral. `-0:15` points down and `+0h30` points up. Colons and the short units `d`, `j`, `h`, `min` can join duration components. A comparison such as `0 vs 120` does not change direction. `delta_color="inverse"` swaps the colors; `"off"` removes color, not the arrow.

## Link chart selections to a table

`.selection` is a signal containing typed keys. `.filtered` is the original set of matching rows, not the bars or aggregate points. A heatmap selects a pair of dimension keys. A histogram selects a lower bound, upper bound and last-bin flag. Let the view apply the interval, including the final upper bound.

```python
import palier as p

invoices = p.data([
    {"invoice": "A", "amount": 100, "month": 3},
    {"invoice": "B", "amount": 150, "month": 3},
    {"invoice": "C", "amount": 200, "month": 9},
])
band = p.histogram(invoices, x="amount", bins=2, format="EUR", select="amount")
point = p.scatter(band.filtered, x="month", y="amount", select="invoice",
                  format="EUR", y_ref=150, label="Budget")
p.table(point.filtered)
```

Click a mark again to clear its filter. The point reader lets you move through a line with the keyboard before committing. Press Enter on a legend item to hide or restore a series; Shift-click isolates a series. These visibility changes do not filter the source. SVG and PNG downloads reflect the visible series and window, without the hover cursor. A standalone HTML file retains those local interactions but cannot recompute Python views.

## What reaches the runtime

Filters and source permissions apply before aggregation. A SQL `max_rows` setting bounds the returned result, not warehouse bytes scanned or query cost.

| View | Result |
|---|---|
| Heatmap | One sum or mean per observed pair. A null category selects nulls. |
| Histogram | Bin counts and bounds in one query, with missing bins filled with zeros. |
| Scatter | Up to 4,000 points or the lower SQL result limit. Sampling is without replacement; the full population must have unique selection keys. |
| Waterfall | One row per movement with its running total. Sort on an unambiguous key before charting a SQL source. |
| Bullet | One record per comparison. Aggregate to the target level first if necessary. |

## Plotly

Install `plotly` and pass a figure or a JSON-compatible dictionary:

```python
import palier as p

p.plotly({"data": [{"type": "bar", "x": ["A", "B"], "y": [2, 5]}],
          "layout": {"height": 420}})
```

The renderer reserves the figure's layout height before the JavaScript bundle loads. Otherwise it uses the component height. Serialization does not revalidate a graph object or add a default template to a dictionary. Non-finite values become null. The HTML export includes the required Plotly runtime when used. It cannot turn a remote resource referenced by a user figure into a local file.

## Checks from a checkout

Test native rendering with `python -m pytest tests/test_chart_gallery.py tests/test_chart_fidelity.py tests/test_chart_pushdown.py`.

With Plotly, Playwright, Chromium and WebKit installed, run:

```sh
cargo build --release --locked --manifest-path server/Cargo.toml
python -m tools.native.browser --cases charts --repeats 1 --report server/target/charts.json
```

This checks keyboard and pointer selections, gaps, SVG and PNG downloads, label spacing and both live and offline Plotly heights. Add `--chart-captures server/target/captures` to keep screenshots. Offline tests also open the native chart fallbacks with JavaScript disabled.
