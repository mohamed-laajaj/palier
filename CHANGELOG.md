# Release notes

[Français](docs/fr/CHANGELOG.md) · [Getting started](README.md)

## Unreleased

- Upgraded `palier run --inspect` for data analysts: displays Python function names and `file:line` locations (basename only, O(1)), parameterized SQL queries (without bound values), per-query BigQuery billed bytes, DuckDB Parquet fallback reasons, and actionable hints when sibling `where()` filters are duplicated instead of shared.
- Added `palier demo` (Provisional) to launch a built-in interactive sales workbench directly from the minimal base wheel (`pyarrow` only, no clone or extra packages required) and added the [Streamlit / Shiny transition guide](docs/FROM_STREAMLIT_SHINY.md).
- Added optional `columns=` formatting and cell-type configuration to `p.table` (Provisional): per-column `label`, `format` (`euro`, `dollar`, `percent`, `compact`, `plain`, `distance`, printf/date patterns), `help`, `display_text`, and `type` (`progress`, `checkbox`, `link`, `image`, `line_chart`, `area_chart`, `bar_chart`) across local tables, remote SQL tables and HTML export headers, with strict `http:`/`https:` URL validation.
- Exported `p.QueryUnavailable` in `palier.__all__` for handling refreshing/unavailable `@p.query` reads without importing internal modules.
- Fixed browser event queue ordering in `Views.send()` so queued `p.button(..., queue=True)` clicks stay in chronological FIFO order ahead of later filter edits, drop safely with user feedback if the button's bound target changes before dispatch (`A -> B -> A`), and never replay across disconnects.
- Added descriptive tooltips (`disabled_reason`) on command buttons while waiting on pending or stale query arguments.

## 1.3.0 — 2027-01-01

- Shared workers now use a bounded thread pool instead of a thread per session. Each session keeps its thread affinity and its own Python context. Use `@p.resource` to share a thread-safe value across sessions in one worker.
- After 30 seconds offline, Palier can release an idle session’s Python runtime and Rust view if it has a complete, current checkpoint. Reconnecting clients share one restore without replaying commands. See the [sizing guide](docs/SIZING.md).
- Eligible remote DuckDB tables now page directly from the database file without a private Parquet copy. A detected file change expires the reference (HTTP 410). Use `snapshot=True` to freeze a result. Read-only connections are pooled by file.
- Added `equals=` to `p.state` and `p.derived`. Equal small dictionaries can now avoid downstream work without losing changes to key order or types. The CLI defers loading PyArrow, and histograms use vectorized Arrow operations when they preserve bin counts.
- The server checks table and asset availability before publishing a view. Direct DuckDB XLSX exports check all filtered rows for unsupported timestamps before sending headers. New metrics report blocked hibernation, failed publications and events with uncertain outcomes. See the [migration notes](docs/MIGRATION.md#from-palier-12-to-13).

## 1.2.0 — 2027-01-01

- Added `p.code`, `p.progress`, `p.image`, `p.expander` and `p.input(..., secret=True)` for masked secrets (excluded from browser storage and URL parameters).
- Extended `p.download` to accept raw `bytes`, `str`, callables or signals with `filename=` and `mime=`, optional CSV formula neutralization (`safe_formulas=True`) and native Excel cell types (`excel_types="native"`).
- Hardened the Rust server: DEFLATE-compressed streaming XLSX exports, 15-second HTTP header read timeout, `/health` and `/ready` exempt from connection limits, and operator quotas `PALIER_MAX_SESSIONS_PER_IP`, `PALIER_MAX_TABLE_BYTES`, `PALIER_MAX_REMOTE_EXPORTS`, `PALIER_MAX_REMOTE_PAGES`, `PALIER_JWT_LEEWAY_S` and `PALIER_MAX_PG_SNAPSHOTS`.
- Stripped authentication secrets (`PALIER_JWT_SECRET`, `PALIER_PROXY_SECRET`, `PALIER_METRICS_TOKEN`, `PALIER_JWKS_FILE`) from Python worker and isolated session environments, added startup warnings for short HS256 secrets, defaulted `PALIER_WATCH` to `false` on non-loopback binds, and tightened CSS and Markdown URI sanitization in both live views and HTML exports.
- Switched reactive pull evaluation to an iterative loop so deep dependency chains do not hit Python recursion limits, fixed Arrow/Dataset edge cases, and improved worker crash recovery, mobile layout and accessibility (`prefers-reduced-motion`, `<header>`/`<main>` landmarks and focus indicators).
- Added official Linux ARM64 (`manylinux_2_28_aarch64`) binary wheels, adopted the explicit 1.x stability policy in [compatibility](docs/COMPATIBILITY.md), and enforced `ruff`, `mypy`, `cargo fmt`, `cargo clippy` and target-aware third-party notice checks in CI. See the [migration notes](docs/MIGRATION.md#from-palier-11-to-12).

## 1.1.0 — 2026-12-31

- Commands no longer use a quote invalidated while a panel was hidden. A pending or stale quote can refuse the action: wait for a fresh value and check the receipt before retrying.
- Export refuses source aliases and ambiguous column names instead of overwriting a source or merging columns. Strict HTML also refuses missing component fallbacks and unresolved Markdown destinations. Pass a text `fallback=` to `p.component` for offline reports.
- Browser recovery checks identity before restoring edits. After switching accounts or losing continuity, expect a clean session. An expiring JWT now closes its open socket at expiry. Set `PALIER_JWT_REQUIRE_EXP=1` to require an expiry for HS256 too.
- Visitor errors carry a reference rather than private exception details. Use local inspection to diagnose them. On forced shutdown verify business receipts; in-flight writes are not retried.
- Signals refuse accidental string interpolation. Read a signal inside a view or derived calculation; pass command inputs explicitly. The package now includes `py.typed`. Review the [compatibility notes](docs/COMPATIBILITY.md) and [dependency floors](docs/DEPENDENCIES.md) before upgrading, including PyArrow 26.0.1.
- DuckDB `TIMESTAMP_NS` provenance is preserved across `.limit()` and XLSX export. Finite NumPy and Pandas numeric scalars are normalized across controls, charts and metrics, and large integer EUR amounts keep exact decimal precision.
- Dynamic sliders keep DOM focus across bound updates, multiselect controls improve accessible labels and `Escape` dismissal, and Rust table search handles Unicode case folding and typed values. `palier run` cleans up temporary upload directories after abrupt server exits, app mounts run in isolated modules, and `dev` and floor profiles include `hatchling`.
- Updated chart labels, keyboard navigation, narrow layouts and report accessibility. New checks cover wheels, native notices, offline use and rollback. See the [migration notes](docs/MIGRATION.md#from-palier-10-to-11) and [operator guide](docs/OPERATIONS.md).

## 1.0.1 — 2026-12-31

- Install Palier from PyPI with `python -m pip install palier`. The release includes native wheels for macOS, Windows and Linux, plus a source archive.
- Include the full Apache License 2.0 text in the source archive and wheels.

## 1.0.0 — 2026-12-31

First public release of Palier, a reactive Python framework for data applications.

- Build views with signals, derived values and commands. Use `keep_alive=True` to retain visited pages and lazy tabs while suspending hidden views.
- Explore Arrow, Polars and SQL data through linked filters, charts and tables. Export the filtered rows to CSV or XLSX.
- Use eight native chart types or Plotly, including interactive figures in standalone HTML snapshots.
- Add chat with streamed replies, interactive blocks, action confirmations and optional conversation history.
- Set presentation defaults in Palier Studio. The interface defaults to English; choose French per project or page.

See the [migration guide](docs/MIGRATION.md) for projects built with earlier prototypes.
