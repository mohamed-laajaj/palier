# Migrating Palier

[Français](fr/MIGRATION.md) · [Runtime guide](REACTIVITY.txt)

## From Palier 1.2 to 1.3

The Python and dependency floors are unchanged. Check these defaults before upgrading:

1. **Session isolation.** Sessions can share a thread. Do not store user data in `threading.local()` or imported module globals. Use session state instead. Reserve `@p.resource` for thread-safe values independent of the current user. A blocking call can delay other sessions on the same thread. See [worker sizing](SIZING.md).
2. **Reconnects.** After a disconnect, Palier can release an idle session's live view after 30 seconds if the latest revision has a complete checkpoint. Mount code may run again on restore. Keep side effects in commands. Set `PALIER_DETACH_LIVE_S=0` to disable hibernation. The detached session still expires after `PALIER_SESSION_TTL_S` (600 seconds by default); a checkpoint does not survive a server restart.
3. **DuckDB files.** Prefer immutable, versioned files for [direct paging](REMOTE_TABLES.md#duckdb). Refresh a stale view after HTTP 410. If the file can change and you need a stable result, pass `snapshot=True` to `p.sql.duckdb`. Other projections, including explicit sorts and limits, may still need temporary disk space. Read-only connections stay open for 15 seconds when idle. For immediate replacement, especially on Windows, set `PALIER_DUCKDB_IDLE_S=0` and wait for all readers to finish.
4. **Reactive equality.** If your app relies on every write notifying observers, pass `equals=False` to `p.state` or `p.derived`. Distinct small dictionaries with equal supported values and matching key types and order can now suppress notifications. The existing `p.derived(compute=...)` form remains valid.
5. **Operations.** Review [limits and quotas](OPERATIONS.md#limits-and-quotas). A local table that exceeds the available cache budget can show an error instead of a broken link. Monitor `publication_failures` and `hibernation_blocked`. If `lost_events` increases, check application receipts before retrying a command.

## From Palier 1.1 to 1.2

Palier 1.2.0 keeps the 1.x stable Python API compatible while tightening runtime defaults and sanitization. Check these behavioral changes when upgrading from 1.1.0:

1. **File watching off loopback**: `PALIER_WATCH` now defaults to `false` on non-loopback binds (still `true` on loopback). Set `PALIER_WATCH=1` explicitly if you rely on hot reload outside localhost.
2. **Worker environment isolation**: server authentication secrets (`PALIER_JWT_SECRET`, `PALIER_PROXY_SECRET`, `PALIER_METRICS_TOKEN`, `PALIER_JWKS_FILE`) are no longer inherited by Python workers or isolated session processes. Startup also logs a warning if an HS256 secret is shorter than 32 bytes.
3. **Custom CSS and Markdown sanitization**: custom stylesheets now reject unsafe `@import` and `url(...)` exfiltration rules, and Markdown links/images as well as `p.image` reject unsafe URI schemes (`javascript:`, `vbscript:`, unsafe `data:`). Review custom themes or Markdown blocks if any rule is stripped.
4. **PostgreSQL snapshots and server quotas**: concurrent PostgreSQL snapshot transactions are bounded by `PALIER_MAX_PG_SNAPSHOTS` (default `16`), and new optional knobs (`PALIER_MAX_SESSIONS_PER_IP`, `PALIER_MAX_TABLE_BYTES`, `PALIER_MAX_REMOTE_EXPORTS`, `PALIER_MAX_REMOTE_PAGES`, `PALIER_JWT_LEEWAY_S`) are available in [runtime configuration](CONFIGURATION.md).
5. **Downloads**: CSV formula neutralization (`safe_formulas=True`) and native Excel cell typing (`excel_types="native"`) are opt-in on `p.download`; defaults remain backward compatible.

## From Palier 1.0 to 1.1

Palier 1.1.0 tightens dependency floors, signal handling, strict exports, startup configuration and session recovery. Check these items before upgrading from 1.0.x:

1. **Dependencies**: upgrade `pyarrow` to `>=26.0.1` (and `numpy` to `>=2.0` if NumPy is installed). For BigQuery, upgrade `google-cloud-bigquery` to `>=3.35` (`>=3.47` with `bigquery-storage`). See [dependency support](DEPENDENCIES.md).
2. **Signals in strings**: `str(signal)` and f-string interpolation such as `f"{signal}"` now raise `ReactiveError`. Pass the signal directly to an output, read `signal()` inside `@p.derived` or `@p.view`, or use `repr(signal)` for debugging.
3. **Multiple-choice controls**: `p.select(..., multiple=True)` now rejects the internal `"all"` sentinel as an option label. Use `p.ALL` or `empty="all"` for an unfiltered choice.
4. **Commands and hidden panels**: commands refuse quotes invalidated while a panel was suspended or pending. Wait for a fresh value and check durable business receipts before retrying.
5. **Exports and strict HTML**: exports refuse output paths aliasing the input script and tables with ambiguous/duplicate column names. `palier export html --strict` also refuses `p.component` without a text `fallback=` and unresolved Markdown links or images.
6. **Runtime configuration**: invalid booleans, numbers or conflicting `--run-timeout > 0` with `PALIER_ISOLATE_SESSIONS=0` now stop startup instead of falling back silently. See [runtime configuration migration notes](CONFIGURATION.md#migration-notes).
7. **Authentication and browser recovery**: expiring JWTs now close open WebSockets at `exp` (close code `4401`); set `PALIER_JWT_REQUIRE_EXP=1` to require `exp` on HS256 too. Browser replay clears unsent edits on identity changes or short/ephemeral secrets. Visitor error messages carry an `E-…` reference instead of private exception details; see [application errors](ERRORS.md).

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
