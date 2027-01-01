# Production sizing and performance guide

[Français](fr/SIZING.md) · [Operations](OPERATIONS.md) · [Configuration](CONFIGURATION.md) · [Compatibility](COMPATIBILITY.md)

Choose a starting configuration, then test it against representative work, including idle sessions and large downloads.

## 1. Process and thread model

Palier runs one Rust server binary (`palier-server`) supervising `PALIER_WORKERS` (`--workers`) Python worker processes:

- **Rust** owns authentication, session routes, HTTP/WebSocket, access to published tables, Arrow deduplication and local CSV and XLSX exports. DEFLATE applies to XLSX.
- **Python** pins each session to a thread and its own `contextvars.Context`. `PALIER_RUNNER_THREADS` defaults to `min(16, max(4, cpu_count))` per shared worker. The scheduler yields after four messages or 8 ms between messages. A blocking call can still delay its neighbours. This cap excludes native libraries and background tasks.
- **Polars / Rayon oversubscription**: when `--workers > 1` and `POLARS_MAX_THREADS` is unset, Palier automatically caps `POLARS_MAX_THREADS` to `max(2, cpu_count // workers)`. On container limits (e.g. 4 vCPU Kubernetes pods on a 64-core host), set `POLARS_MAX_THREADS` explicitly to match the pod's CPU quota.

### Starting points, not user capacity guarantees

| Workload profile | `--workers` | `PALIER_RUNNER_THREADS` | `POLARS_MAX_THREADS` | Notes |
|---|---|---|---|---|
| Light charts / SQL | `1` | auto | unset or pod vCPU | Measure a baseline |
| Parallel dashboard trials | `2` | `4..8` | fit CPU quota | Compare queue wait and RSS |
| Slow synchronous scripts (`--run-timeout > 0`) | `1..2` | isolated | fit CPU quota | One interpreter per session, not a sandbox |

## 2. Two-tier detached session lifecycle

Browser tabs frequently disconnect on laptop sleep, mobile switches or navigation. Keeping full Python screens and Arrow frames alive for 10 minutes bloats memory during endurance runs, whereas dropping state after 30 seconds loses unsaved filters.

Palier splits detached retention into two tiers:

1. **Live grace (`PALIER_DETACH_LIVE_S`, default `30` s)**: keeps the live Python session and Rust screen intact for instant reconnects on page reloads or brief Wi-Fi drops.
2. **Conditional hibernation**: after grace, Rust releases the route and view only on proof of a complete JSON checkpoint (≤64 KiB) for the last committed revision, with no active run, pending work, chat, upload, remote reader or unresolved event. Otherwise the session stays warm until expiry or capacity eviction. Reconnects share one restore, never replay a command. `PALIER_SESSION_TTL_S` (600 s) is a hard expiry for detached sessions, not durable storage.

Set `PALIER_DETACH_LIVE_S=0` to disable hibernation (single-tier live retention). Monitor `palier_hibernated_sessions`, `palier_restored_sessions_total` and `palier_table_cas_bytes` on `/metrics`.

## 3. Sharing read-only data across sessions

Every session runs `app.py` in its own `AppModule`. Imported modules, mutable globals and thread-local state are not private. Reading a CSV at the top level can allocate a frame per session.

To reduce duplication:

- **Parquet**: pass the path to `p.data("sales.parquet")`. Rust deduplicates identical local Arrow tables after each screen sends its first copy. Access remains bound to the published view.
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

`@p.resource` initializes synchronously once per key and generation in a worker. A failed initialization can be retried. Call it at mount, never capture a user, credentials or mutable session data. Use a thread-safe value. Clearing or reloading retires the generation immediately; `close=` runs once the last borrowing screen and its jobs have finished. A reference kept outside the screen does not extend its lifetime.

## 4. Separating `@p.query` leaves and reactive equality

- **Keep `@p.query` leaves independent**: an unread or pending `@p.query` suspends only the `@p.derived` or `@p.view` that reads it (`_Pending`). Avoid combining unrelated slow queries inside one shared `@p.derived` unless they genuinely depend on each other; otherwise one slow source stalls fast sibling KPIs.
- **Equality**: distinct small dictionaries with the same supported values, key types and order can stop propagation. Aliased dictionaries notify. Use `equals=False` to always notify, or a comparator that covers every observable change.

## 5. DuckDB and large SQL tables

- **Read-only pool**: `PALIER_DUCKDB_MAX_PATHS` (16) caps open paths per process. Idle paths are reclaimed first. If all slots are leased, a new path is refused. `PALIER_DUCKDB_IDLE_S` (15 s, 0 to close after last use) and `.refresh()` never close a cursor mid-query.
- **Direct when eligible**: `p.table(p.data(p.sql.duckdb("orders", database="orders-v42.duckdb")), remote=True, row_key="id")`. Use an immutable versioned file with strictly increasing keys. Other cases can require a [private snapshot](REMOTE_TABLES.md#duckdb).
- **Arrow**: `PALIER_MAX_TABLE_BYTES` limits admission of local tables in the Rust cache. `PALIER_IPC_BUDGET_BYTES` defaults to 64 MiB per Python process for concurrent encodes ≥4 MiB (logical bytes). An oversize encode runs alone; this is not an RSS ceiling.

## 6. Reproducible benchmarks and CI guards

Measure the Rust baseline, each warm worker, unique tables, the incremental cost of warm and sleeping sessions, concurrent exports and headroom. Sample RSS and temporary disk at steady load and after release. Neither checkpoint bytes nor `table_cas_bytes` represent total memory.

1. **Regression contracts**: `tests/test_runtime_contracts.py` and `tests/test_perf_invariants.py` cover isolation, admission, live table reads, release, exact calculations and recovery. The thread probe counts Python threads, not all OS threads.
2. **Reproducible wall-clock suite** (`python -m tools.native.bench_suite`): run on dedicated hardware before releases to track CLI import latency, 500k Arrow histogram latency, DuckDB 10× query latency, and 30-session open p50/p95 latency and thread count.

Use `python -m tools.native.load --workers 2 --sessions 2 12 --waves 2 --repeats 6 --report load.json`. Each wave checks real HTTP table pages outside the WebSocket timing window and verifies release. `queue_wait_max_us` and `run_max_us` are high-water marks since startup, not percentiles. Investigate `publication_failures` and `lost_events`; reconcile unknown outcomes with the application's own idempotency receipts before retrying.
