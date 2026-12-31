# Release notes

[Français](docs/fr/CHANGELOG.md) · [Getting started](README.md)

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
