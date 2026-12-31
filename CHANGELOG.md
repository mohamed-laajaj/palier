# Release notes

[Français](docs/fr/CHANGELOG.md) · [Getting started](README.md)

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
