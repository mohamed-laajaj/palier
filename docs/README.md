# Palier guides

[Français](fr/GUIDES.md) · [README (FR)](fr/README.md) · [Home](../README.md) · [Release notes](../CHANGELOG.md)

Start with the guide that matches what you are building or operating.

## 1. Start and learn the core model

- [Coming from Streamlit or Shiny for Python](FROM_STREAMLIT_SHINY.md) — 10 side-by-side recipes to move from full reruns or Shiny renderers to Palier's reactive graph.
- [Starter templates and Plotly extras](EXAMPLES.md) — minimal install profiles, `palier init`, switching `sales` to your CSV, and Plotly vs Express prerequisites.
- [Reactive model](REACTIVITY.txt) — signals, `@p.derived`, `@p.view`, `p.query`, `p.stream`, `p.command`, and reactive data plans.
- [Application errors](ERRORS.md) — diagnosing script errors, tracing updates with `--inspect`, and common pitfalls.

## 2. Build data applications

- [Charts](CHARTS.md) — eight native charts, linked selections, and Plotly figures.
- [Remote SQL tables](REMOTE_TABLES.md) — paging large datasets from DuckDB, PostgreSQL, and BigQuery.
- [Exports and reports](REPORTS.md) — strict HTML snapshots, CSV formula safety, and native XLSX cell types.
- [Themes and Palier Studio](STUDIO.md) — built-in themes, custom CSS, and the live/offline brand editor.
- [Reusable app modules](MODULES.md) — structuring multi-file applications cleanly.
- [Chat interfaces](CHAT.md) and [Chat architecture](CHAT_ARCHITECTURE.md) — custom handlers, confirmations, and durable history.

## 3. Deploy and operate

- [Runtime configuration](CONFIGURATION.md) — `palier.toml` (`[ui]`, `[sources]`, `[warehouses]`), locales, and themes.
- [Container deployment and notices](DEPLOYMENT.md) — Docker image, healthchecks, and third-party license notices.
- [Operations](OPERATIONS.md) — workers, sticky sessions, authentication, quotas, rollbacks, and `/metrics`.
- [Sizing and performance](SIZING.md) — worker thread pools, session hibernation, and memory budgets.
- [Threat model and trust boundaries](THREAT_MODEL.md) — execution boundaries and security assumptions.

## 4. Contracts and maintenance

- [1.x compatibility and release policy](COMPATIBILITY.md) — Stable vs Provisional vs Internal guarantees and upgrade checks.
- [Dependency support](DEPENDENCIES.md) — minimal base install (`pyarrow` only) and tested floor/current profiles.
- [Migration notes](MIGRATION.md) — changes across versions that require user action.
- [Debug-only assertions inventory](DEBUG_ONLY_CHECKS.md) — audited runtime invariants.

*Documentation cadence:* Tier 1 guides (`README.md`, `docs/README.md`, `docs/EXAMPLES.md`, `docs/COMPATIBILITY.md`, `CHANGELOG.md`) are kept in sync in English and French in the same PR. Tier 2 reference guides are updated in English first and batch-synchronized in French before releases.
