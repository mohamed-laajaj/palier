# SQL tables beyond 100,000 rows

[Français](fr/REMOTE_TABLES.md) · [Trust boundaries](THREAT_MODEL.md) · [Operating Palier](OPERATIONS.md#limits-and-quotas)

The normal SQL projection is bounded by `max_rows` (100,000 by default). For larger results choose how to serve the projection:

| Call | Behavior |
|---|---|
| `p.table(data)` | Bounded local projection unless a source budget is configured. |
| `p.table(data, remote=True)` | Page the result even when small. |
| `p.table(data, remote="auto")` | Use local Arrow only when both the estimate and the serialized IPC fit the default 16 MiB budget. |
| `p.table(data, max_local_bytes=8 << 20)` | Automatic mode with an 8 MiB budget. Zero forces remote mode. |

The budget concerns transfer to Rust. It does not bound total process memory or bytes scanned by a database. Apply permissions before the projection. Untrusted grid filters must never substitute for authorization.

## Try it locally

Install the `duckdb` extra and run `palier run examples/reactive/orders_sql.py` from the repository. This creates three million synthetic orders in memory. Change the minimum amount, search, sort and compare a CSV with the visible rows. For an existing local database:

```python
from pathlib import Path

import palier as p

database = Path(__file__).with_name("sales.duckdb")
source = p.sql.duckdb("orders", database=str(database))
orders = p.data(source).select("id", "region", "amount")
minimum = p.number("Minimum amount", 0, min=0)
visible = orders.where(amount=p.gte(minimum)).sort("amount", "id", descending=True)
table = p.table(visible, remote="auto", row_key="id", searchable=True)
p.metric("Selected", p.derived(lambda: len(table.selection().keys)))
p.download("Download CSV", data=table.filtered, format="csv")
```

A table's search and sort affect its export, not other outputs. Checking a row does not limit the download. For an offline snapshot, expose a bounded ordinary projection such as `p.table(visible.limit(5000))`.

Remove `remote=True`, `remote="auto"` and automatic paging options, including `max_local_bytes` on the source. `--max-table-rows` caps the rows embedded in HTML, not the rows fetched from SQL.

## Result lifetime and disk use

Each result has an opaque session version. Pages, selections and exports reference that version. A new projection clears the selection. A running export can finish reading its original result after the grid moves on. Expired results (`result_ttl`, 300 s by default) return HTTP 410 on new pages or exports and must be refreshed, not silently rebuilt from changing source data; an already open reader keeps its lease until closed, then releases storage.

The default temporary result budget is **2 GiB per Python process**. Set `PALIER_RESULT_MAX_BYTES` in bytes. This includes Parquet results, sort/search variants, open readers and writes in progress inside that interpreter. Over-budget writes are interrupted and cleaned up without deleting live results. Identical immutable bytes can be shared within one Python process (not across isolated child processes), never arbitrary SQL results or access rights; storage is freed when the last reader closes.

Plan disk capacity according to the process model:

- **Shared workers** (`--workers N`, session isolation off): disk scales with up to **`N × PALIER_RESULT_MAX_BYTES`**.
- **Isolated sessions** (`--isolate-sessions` or any `--run-timeout > 0`, which turns isolation on): each live session runs in its own child Python process with its own temporary directory and `PALIER_RESULT_MAX_BYTES` budget. Sizing from `--workers` alone underestimates disk use: worst-case disk scales with **active sessions (up to `PALIER_MAX_SESSIONS`, default 500) × `PALIER_RESULT_MAX_BYTES`**. When an isolated child stops or expires (`PALIER_SESSION_TTL_S`), the supervisor removes its temporary `session-*` directory.

## Limits by scope (request, session, Python process, instance)

Local materialized tables and remote paged tables do not share every quota. See [Operating Palier](OPERATIONS.md#limits-and-quotas) for server-wide deployment settings.

| Scope | Control or limit | Default | Applies to |
|---|---|---|---|
| Request / query / job | `max_rows` / `max_local_bytes` | `100,000` rows / `16 MiB` | Local SQL projections (`remote=False`) and `remote="auto"` local-to-remote threshold |
| Request / query / job | Remote page and export frames | `500` rows/page; `1 MiB` target (`2 MiB` hard) per Arrow frame | Remote paged tables |
| Request / query / job | Remote pull and consumer idle timeouts | `60 s` per batch pull; `PALIER_EXPORT_IDLE_MS=30000` ms | Remote paged reads and exports |
| Request / query / job | `PALIER_RUN_TIMEOUT_S` (`--run-timeout`) | `0` (off; enables session isolation when > 0) | Per reactive run |
| Request / query / job | `maximum_bytes_billed` | unset (opt-in) | BigQuery, per SQL job (not cumulative across a session) |
| Session | `result_ttl`, cached variants, selection | `300 s`; `2` recent variants/result; `256` keys / `16,384` positions | Remote paged grids |
| Session | Concurrent remote paged exports | `2` per session (HTTP 429 beyond) | Remote paged exports only (not local materialized exports) |
| Session | `PALIER_SESSION_TTL_S` | `600 s` | Disconnected session retention before cleanup (including isolated child teardown) |
| Python process | `PALIER_RESULT_MAX_BYTES` | `2 GiB` per Python process | Parquet spool, variants, open readers and active writes (`--workers` in shared mode; up to `PALIER_MAX_SESSIONS` in isolated mode) |
| Python process | PostgreSQL connection pool | `min_size=1`, `max_size=8` per loop (+1 connection per live keyed direct result) | PostgreSQL driver |
| Instance (Rust server) | `PALIER_MAX_SESSIONS` / `PALIER_MAX_CONNECTIONS` | `500` sessions / `2048` connections (`/health` and `/ready` exempt) | All sessions and HTTP/WS connections |
| Instance (Rust server) | Concurrent remote reads | `8` page slots, `4` export slots (`active_remote_exports` in `/metrics`, HTTP 429 beyond) | Remote paged tables only |
| Instance (Rust server) | `PALIER_RATE_LIMIT_RPS` | `0` (off); burst `max(10, 2 × rps)`, HTTP 429 with `Retry-After` | Local and remote table pages/exports, plus uploads, per user/IP/session |
| Instance (Rust server) | Uploads | `10 MiB` per file (max `100 MiB`), `200 MiB`/session, `512 MiB`/instance | File uploads |

**Local vs. paged budget notes:**

- Local materialized table exports (`/export`, `/arrow`) do not consume the `4`-instance / `2`-session remote export semaphore; they are bounded by the materialized projection (`max_rows` or `max_local_bytes`), `PALIER_MAX_CONNECTIONS`, and `PALIER_RATE_LIMIT_RPS`. Because `PALIER_RATE_LIMIT_RPS` is `0` by default, enable it in shared deployments when exposing large local tables.
- The Rust server enforces a 15-second HTTP header read timeout (`header_read_timeout`); enforce end-to-end request body timeouts and slow-client limits at the reverse proxy.
- For PostgreSQL, remote streaming, keyed direct reads, and the `remote="auto"` data cursor run inside `REPEATABLE READ READ ONLY`: a small `remote="auto"` result still reads through that read-only cursor (after an `EXPLAIN` estimate outside an explicit transaction) and only its destination is local Arrow. Simple materialized reads (`remote=False`) run outside a read-only transaction. No PostgreSQL path sets a client `command_timeout`; use a read-only database role and configure server-side `statement_timeout`.
- For BigQuery, `maximum_bytes_billed` is unset by default and applies per job; set it explicitly on billed sources.

### DuckDB

Use `p.table(p.data(p.sql.duckdb("orders", database="orders-v42.duckdb")), remote=True, row_key="id")`. Each query borrows a read-only cursor. `PALIER_DUCKDB_MAX_PATHS` limits the process to 16 pooled paths by default. Idle handles expire after `PALIER_DUCKDB_IDLE_S` (15 s; 0 closes on last release). A retired generation blocks reopening the same path until its last reader finishes.

On Windows, even an idle DuckDB connection can block file replacement. To replace a file at the same path immediately after use, set `PALIER_DUCKDB_IDLE_S=0` and wait for all readers to finish.

With `snapshot=False`, only unqualified physical tables without generated columns, column defaults, explicit sort, limit or custom SQL can use direct paging. Palier checks that the key is non-null and strictly increasing in source order. This avoids an application Parquet file, not database work or temporary sort files. Otherwise it preserves source order in a private snapshot; invalid row keys are rejected.

Prefer immutable versioned files. A change detected through inode, modification time or size expires a direct reference (HTTP 410), not a silent rerun. Metadata cannot prove immutability. Choose `snapshot=True` for mutable inputs. Direct XLSX exports preflight relevant columns across **all filtered rows** before sending headers, on the same cursor. CSV does not require this pass.

Automatic mode estimates with `EXPLAIN`. An unusable estimate takes the remote path. If the estimate is too low, the reader preserves the rows already fetched and spills rather than rerunning the query.

Palier marks DuckDB `TIMESTAMP_NS` fields so the grid, CSV and local HTML show `infinity` and `-infinity` rather than dates in 2262 or 1677. XLSX rejects a view containing either value before sending the file. Use `CAST(ts AS VARCHAR)` to keep the literal or `WHERE isfinite(ts)` to omit those rows. Ordinary Arrow timestamps at the same endpoints remain dates. If you convert the data yourself, preserve the field metadata or cast in SQL first.

### PostgreSQL

With a row key, the driver deliberately keeps one dedicated `REPEATABLE READ READ ONLY` transaction per live direct result and exports its MVCC snapshot (`pg_export_snapshot()`). Counting also checks for null or duplicate keys. Page and export readers import that snapshot on pooled connections so pagination and exports remain consistent even while concurrent writes change the table. Successive pages use the last sort tuple and a deterministic tie-breaker. Without a stable key, the worker freezes rows to private Parquet.

Plan PostgreSQL `max_connections` for **one extra snapshot connection per live keyed direct result** in addition to each Python process's reader pool (up to 8 connections per DSN and worker, multiplied by `PALIER_WORKERS` or active sessions under `--isolate-sessions`). Keep `result_ttl` short (300 s by default) and point write-heavy OLTP workloads at a **read replica** because open `REPEATABLE READ` snapshots hold back the MVCC `xmin` horizon and delay `VACUUM` cleanup. Palier closes the snapshot connection after expiration, replacement or session close and release of the last reader. Cancelling an export releases its reader, not the snapshot still in use by the table. The snapshot transaction has a local `idle_in_transaction_session_timeout` backstop (~`result_ttl + 5 s`, never loosening a stricter database setting) on servers with this setting. This limits idle time, not query time. If the database closes the snapshot early, subsequent page or export requests fail closed as expired (HTTP 410) instead of silently mixing snapshots.

In `remote="auto"`, after an `EXPLAIN` estimate outside an explicit transaction, a result estimated within `max_local_bytes` is still read through a `REPEATABLE READ READ ONLY` cursor and materialized as local Arrow only if the serialized IPC also fits that budget (otherwise the same cursor spills to private Parquet). Simple materialized queries (`remote=False`) run outside a read-only transaction. No PostgreSQL path sets a client `command_timeout`; enforce a read-only database role and server-side `statement_timeout`.

When the cursor does not supply a fixed precision and scale for `NUMERIC`, the worker sends the digits as text with a logical decimal type. Comparisons and ordering stay decimal in the Arrow and Parquet paths; text identifiers such as `00123` remain text. Search case sensitivity depends on database collation. A separate KPI is not part of this snapshot. MVCC cannot freeze a random generator or another external system.

### BigQuery

The base job runs once. The driver uses its destination size (`num_bytes`), not scanned source bytes, to choose the transfer strategy. A private sort column can survive projection without appearing in displayed, searched or exported data. Pages request ranges from the completed job. Export reads the destination with Storage Read when available (the `bigquery-storage` extra), or REST. Use `read_api="rest"` to force REST. A partially consumed Storage stream never restarts in REST.

A new grid search or sort can launch a new job on the destination. The two most recent variants can be reused. `maximum_bytes_billed` is unset by default and applies per job, not across the whole session. The inspector separates loads, variants and reuse. It counts a job once by project, region and ID. Missing billing or slot metrics are not zero. The SDK tests use simulated data and transport. They do **not** validate production permissions, anonymous destinations, billing, physical stream ordering or cancellation in Google Cloud.

## Page and export contracts

- `q` searches public columns. `filter=0:>=200` compares column zero numerically; `filter=2:=00123` preserves leading zeros for a text column. Without an operator the filter is a substring search. Unsupported predicates are rejected rather than ignored. The legacy HTTP syntax reserves commas and `;;`; use parameterized SQL for those literal values.
- No row key means a read-only remote grid. Keys are unique, non-null integers or strings. The worker checks version and served positions, remembering up to 16,384 positions plus selected keys. Up to 256 explicit keys are selectable.
- A page contains at most 500 rows. The default export target is 1 MiB per Arrow frame including its envelope. One indivisible row can exceed the target but not the 2 MiB hard limit. Oversized pages and rows fail rather than being truncated.
- Rust requests one batch at a time outside graph execution. HTTP consumption grants the next credit. Disconnecting cancels the export. Eight slots are reserved for remote pages and four for remote exports, with at most **two remote exports per session** (HTTP 429 beyond; `active_remote_exports` in `/metrics`). If the HTTP client stops reading for 30 s (`PALIER_EXPORT_IDLE_MS=30000`), the server cancels the stream and frees the slot. Local materialized exports do not use these remote export slots (use `PALIER_RATE_LIMIT_RPS` and reverse-proxy limits when needed).
- CSV includes raw text, including a leading `=`. Import untrusted columns as text or use XLSX (single sheet, up to **1,048,575 data rows** plus header, 16,384 columns, 32,767 UTF-16 units per cell). Review typed values in the final file, not just the screen.
