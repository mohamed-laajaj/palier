# Production sizing and performance guide

[Français](fr/SIZING.md) · [Operations](OPERATIONS.md) · [Configuration](CONFIGURATION.md) · [Compatibility](COMPATIBILITY.md)

This guide covers how Palier uses CPU, memory, threads and disk under multi-user load, and lists the exact patterns that avoid surprises in production.

## 1. Process and thread model

Palier runs one Rust server binary (`palier-server`) supervising `PALIER_WORKERS` (`--workers`) Python worker processes:

- **Rust data plane**: handles HTTP/WebSocket I/O, authentication, content-addressed Arrow table deduplication (`table_cas`), virtual scrolling, sorting, filtering and DEFLATE-compressed streaming CSV/XLSX exports.
- **Python workers**: each worker runs a **sharded actor pool** of at most `PALIER_RUNNER_THREADS` reusable OS threads (default `min(16, max(4, cpu_count))`). Each session is pinned to one shard thread for its lifetime, preserving strict FIFO event order, `sqlite3`/contextvar thread affinity, and bounded `mimalloc`/`jemalloc` allocator arenas even with hundreds of concurrent sessions.
- **Polars / Rayon oversubscription**: when `--workers > 1` and `POLARS_MAX_THREADS` is unset, Palier automatically caps `POLARS_MAX_THREADS` to `max(2, cpu_count // workers)`. On container limits (e.g. 4 vCPU Kubernetes pods on a 64-core host), set `POLARS_MAX_THREADS` explicitly to match the pod's CPU quota.

### Recommended worker sizing

| Workload profile | `--workers` | `PALIER_RUNNER_THREADS` | `POLARS_MAX_THREADS` | Notes |
|---|---|---|---|---|
| 1–15 users, light charts / SQL | `1` | default (`4..8`) | unset or pod vCPU | Minimal RAM footprint |
| 15–60 users, Polars / Arrow dashboards | `2..4` | `4..8` | `max(2, vCPU // workers)` | Breaks Python GIL cleanly |
| Untrusted or slow sync scripts (`--run-timeout > 0`) | `1..2` | `1` (auto) | `2` | Isolated child interpreter per session (~100–130 MiB/session) |

## 2. Two-tier detached session lifecycle

Browser tabs frequently disconnect on laptop sleep, mobile switches or navigation. Keeping full Python screens and Arrow frames alive for 10 minutes bloats memory during endurance runs, whereas dropping state after 30 seconds loses unsaved filters.

Palier splits detached retention into two tiers:

1. **Live grace (`PALIER_DETACH_LIVE_S`, default `30` s)**: keeps the live Python session and Rust screen intact for instant reconnects on page reloads or brief Wi-Fi drops.
2. **Checkpoint hibernation (`PALIER_DETACH_LIVE_S` .. `PALIER_SESSION_TTL_S`, default `30 s .. 600 s`)**: closes the Python session and frees its Rust tables/assets immediately (unless a `@p.command` with an active `intent_id` is still running), keeping only the bounded 64 KiB JSON checkpoint in Rust. Reconnecting within `PALIER_SESSION_TTL_S` restores the session transparently on the least-loaded worker.

Set `PALIER_DETACH_LIVE_S=0` to disable hibernation (single-tier live retention). Monitor `palier_hibernated_sessions`, `palier_restored_sessions_total` and `palier_table_cas_bytes` on `/metrics`.

## 3. Sharing read-only data across sessions

Palier executes `app.py` in an isolated `AppModule` per session so user state never leaks across sessions. As a consequence, calling `pl.read_parquet(...)` or `pd.read_csv(...)` at top level reloads and duplicates the frame for every connected user.

Use one of two zero-duplication patterns:

- **Parquet / CSV files**: pass the path directly to `p.data("sales.parquet")`, which shares worker Parquet buffers and Rust CAS tables across sessions.
- **Custom frames, ML models or thread-safe clients**: wrap initialization in `@p.resource`:

```python
from pathlib import Path

import polars as pl
import palier as p

@p.resource
def load_sales():
    return pl.read_csv(Path(__file__).with_name("sales.csv"))

sales = p.data(load_sales())
p.table(sales)
```

`@p.resource` initializes at most once per worker under a single-flight lock (no cold-start stampede), rejects reading session signals inside the factory (no cross-user leaks), and supports an optional `close=` teardown hook called on hot reload and worker exit. In `palier run --inspect`, Palier warns on `stderr` when a top-level variable allocates more than 16 MiB per session outside `p.data()` or `@p.resource`.

## 4. Separating `@p.query` leaves and reactive equality

- **Keep `@p.query` leaves independent**: an unread or pending `@p.query` suspends only the `@p.derived` or `@p.view` that reads it (`_Pending`). Avoid combining unrelated slow queries inside one shared `@p.derived` unless they genuinely depend on each other; otherwise one slow source stalls fast sibling KPIs.
- **Short-circuit KPI dicts and custom objects**: `p.derived` and `p.state` automatically short-circuit downstream updates on distinct equal scalar-keyed `dict`s (while preserving notifications on in-place `d["k"] = v; s.set(d)` mutations). For custom objects or noisy timestamps, pass `equals=` explicitly (for example `@p.derived(equals=lambda a, b: a.version == b.version)` or `equals=False` to always notify).

## 5. DuckDB and large SQL tables

- **Read-only cursor pooling (`PALIER_DUCKDB_IDLE_S`, default `15` s)**: file-backed `p.sql.duckdb(...)` sources reuse one read-only master connection per path and spawn a lightweight `.cursor()` per concurrent query, avoiding repeated catalog-open overhead. After `PALIER_DUCKDB_IDLE_S` seconds with no active cursors (or on `.refresh()`), the master handle closes automatically so external ETL/dbt writers can acquire the file lock without `IOException`. Set `PALIER_DUCKDB_IDLE_S=0` to close immediately after every query.
- **Zero-spool remote tables**: `p.table(p.sql.duckdb("orders", database="orders.duckdb"), remote=True, row_key="id")` pages, sorts, filters and streams exports directly through DuckDB cursors with **zero Parquet spooling on disk**. Arbitrary `p.sql.query(...)` statements and `:memory:` databases continue to spool a point-in-time Parquet snapshot so expensive joins are never re-executed on every scroll page.
- **Always bound analytical frames**: prefer `remote=True` / `remote="auto"` or `.limit(...)` on multi-million-row sources; set `PALIER_MAX_TABLE_BYTES` to bound total Rust local table memory.

## 6. Reproducible benchmarks and CI guards

Wall-clock timing on shared CI runners carries 5–20% noise. Palier separates continuous verification into two layers:

1. **Deterministic CI invariants** (`tests/test_perf_invariants.py`): enforced on every PR without timing flakiness — CLI zero-`pyarrow` import, vectorized histogram exactness against the `bisect` oracle, bounded OS thread count across 30 sessions, 2-tier hibernation freeing `table_cas_bytes == 0` with full checkpoint restore, DuckDB idle lock release and zero-spool paging/export, `@p.resource` single-flight isolation, and zero-copy `fast_table_ref` semantics.
2. **Reproducible wall-clock suite** (`python -m tools.native.bench_suite`): run on dedicated hardware before releases to track CLI import latency, 500k Arrow histogram latency, DuckDB 10× query latency, and 30-session open p50/p95 latency and thread count.
