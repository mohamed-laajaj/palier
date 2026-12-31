# Migrating to Palier 1.0

[Français](fr/MIGRATION.md) · [Runtime guide](REACTIVITY.txt)

## From a development build

1. Set `locale = "fr"` under `[ui]` in `palier.toml` if your app depends on French controls or separators. English is now the fallback. An explicit `p.page(locale=...)` wins. Numeric styles in a saved theme still override number presentation, not currency, data types or language. Use `p.locale()` for app labels.
2. If your theme preset is no longer available, use `"contrast"` in Python and TOML, or use `themes.CONTRAST` from `palier.design`. Use an existing CSS file to preserve your own design. Studio can still import the versioned profiles it previously exported. It saves to a new `theme.css` or numbered sibling; it does not edit your existing design or browser storage.
3. The [source examples](../examples/reactive/) have English names and synthetic data. Update any launch commands, column references and query parameters that target those demos. The comparison example now remembers invoice columns as `billing.invoices`. No stored preferences are erased. The renamed chat history demo uses a database next to `chat_history.py`. If you have existing conversations, point its store at the original SQLite file rather than copying or deleting a running database.
4. Existing navigation keeps its original lifetime. To opt in to suspension, set `keep_alive=True` on `p.navigation` or on lazy `p.tabs`. Give each retained control a distinct key, including controls on different pages. A hidden panel is not an authorization boundary.
5. For Plotly dictionaries, explicitly set the template if you depend on one. Raw dictionaries are serialized without constructing a figure. Set `layout.height` or the `height` fallback on `p.plotly`. Test both the live app and a strict HTML export.

## From rerun-based applications or prototypes

Palier is not a drop-in Streamlit runtime. Remove obsolete `api` settings and import `palier` directly. Start with one tested workflow, not a bulk substitution of imports. A top-level statement runs on mount. A signal holds a value; pass it directly to an output, or read it inside a tracked calculation.

```python
import palier as p

quantity = p.slider("Quantity", 1, 100, 4, key="n")
price = p.number("Price", 25, min=0, key="price")
total = p.derived(lambda: quantity() * price())
p.metric("Amount", total, format="EUR")
details = p.toggle("Show calculation", key="details")

@p.view
def calculation():
    if details():
        p.text(p.derived(lambda: f"{quantity()} × {price()}"))
```

With quantity 7 the amount is 175.00 €. Toggling details changes the structure, not the metric. In `--inspect`, the metric depends on price and quantity only.

| Existing pattern | Replacement |
|---|---|
| Mutable session variable | Declare `p.state` above consumers; use `bind=` and write in commands. |
| Conditional output | Read structural guards in `@p.view`. Do not mount the guard inside the branch it controls. |
| Layout columns | Place children in `with p.grid(2):`. |
| Eager tabs | Use a context for each tab. Use decorated render functions for lazy tabs. |
| Cached network call | Declare `@p.query` with explicit inputs, scope, freshness and cancellation. |
| Button side effect | Bind a `p.command`. Invalidate the affected query on success. |
| Export | Bind `p.download` to `table.filtered` to follow search and sort. |

## Keep one filter plan

For offline HTML, replace `remote=True` or `remote="auto"` with an ordinary bounded projection such as `p.table(orders.limit(5000))`. Remove automatic paging options. `--max-table-rows` limits the embedded copy, not the SQL query.

Install the data extra and place [sales.csv](../examples/reactive/sales.csv) next to this script.

```python
import palier as p

sales = p.data("sales.csv")
region = p.select("Region", sales.distinct("region"), key="region")
local = sales.where(region=region)
product = p.select("Product", local.distinct("product"), key="product")
orders = local.where(product=product)
p.metric("Revenue", orders.sum("revenue"), format="EUR")
table = p.table(orders)
p.download("Download", data=table.filtered)
```

South and Stool select two orders worth 900.00 €. Compare counts, totals, empty selections and exported IDs before switching. Test a failed write, a retry, separate users and a reconnect. Never run old and new write paths together against the same production record.
