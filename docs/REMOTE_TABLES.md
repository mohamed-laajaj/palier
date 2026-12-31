# SQL tables beyond 100,000 rows

[Français](fr/REMOTE_TABLES.md) · [Trust boundaries](THREAT_MODEL.md)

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

## Result lifetime and disk use

Each result has an opaque session version. Pages, selections and exports reference that version. A new projection clears the selection. A running export can finish reading its original result after the grid moves on. Expired results must be refreshed, not silently rebuilt from changing source data.

The default temporary result budget is **2 GiB per Python worker**. Set `PALIER_RESULT_MAX_BYTES` in bytes. This includes Parquet results, sort/search variants, open readers and writes in progress. Over-budget writes are interrupted and cleaned up. Identical immutable bytes can be shared, not arbitrary SQL results or access rights. Plan capacity for concurrent workers.

### DuckDB

Automatic mode estimates with `EXPLAIN`. An unusable estimate takes the remote path. If the estimate is too low, the reader preserves the rows already fetched and spills rather than rerunning the query. A private Parquet result supplies subsequent reads and variants.

### PostgreSQL

With a row key, the driver deliberately keeps one dedicated `REPEATABLE READ READ ONLY` transaction per live direct result and exports its MVCC snapshot (`pg_export_snapshot()`). Counting also checks for null or duplicate keys. Page and export readers import that snapshot on pooled connections so pagination and exports remain consistent even while concurrent writes change the table. Successive pages use the last sort tuple and a deterministic tie-breaker. Without a stable key, the worker freezes rows to private Parquet.

Plan PostgreSQL `max_connections` for **one extra snapshot connection per live keyed direct result** in addition to each Python process's reader pool (up to 8 connections per DSN and worker, multiplied by `PALIER_WORKERS` or active sessions under `--isolate-sessions`). Keep `result_ttl` short (300 s by default) on write-heavy databases because open snapshots delay MVCC vacuum cleanup. Palier closes the snapshot connection after expiration, replacement or session close and release of the last reader. Cancelling an export releases its reader, not the snapshot still in use by the table. The snapshot transaction has a local `idle_in_transaction_session_timeout` backstop (~`result_ttl + 5 s`, never loosening a stricter database setting) on servers with this setting. This limits idle time, not query time. If the database closes the snapshot early, subsequent page or export requests fail closed as expired (HTTP 410) instead of silently mixing snapshots.

When the cursor does not supply a fixed precision and scale for `NUMERIC`, the worker sends the digits as text with a logical decimal type. Comparisons and ordering stay decimal in the Arrow and Parquet paths; text identifiers such as `00123` remain text. Search case sensitivity depends on database collation. A separate KPI is not part of this snapshot. MVCC cannot freeze a random generator or another external system.

### BigQuery

The base job runs once. The driver uses its destination size (`num_bytes`), not scanned source bytes, to choose the transfer strategy. A private sort column can survive projection without appearing in displayed, searched or exported data. Pages request ranges from the completed job. Export reads the destination with Storage Read when available (the `bigquery-storage` extra), or REST. Use `read_api="rest"` to force REST. A partially consumed Storage stream never restarts in REST.

A new grid search or sort can launch a new job on the destination. The two most recent variants can be reused. `maximum_bytes_billed` applies per job, not across the whole session. The inspector separates loads, variants and reuse. It counts a job once by project, region and ID. Missing billing or slot metrics are not zero. The SDK tests use simulated data and transport. They do **not** validate production permissions, anonymous destinations, billing, physical stream ordering or cancellation in Google Cloud.

## Page and export contracts

- `q` searches public columns. `filter=0:>=200` compares column zero numerically; `filter=2:=00123` preserves leading zeros for a text column. Without an operator the filter is a substring search. Unsupported predicates are rejected rather than ignored. The legacy HTTP syntax reserves commas and `;;`; use parameterized SQL for those literal values.
- No row key means a read-only remote grid. Keys are unique, non-null integers or strings. The worker checks version and served positions, remembering up to 16,384 positions plus selected keys. Up to 256 explicit keys are selectable.
- A page contains at most 500 rows. The default export target is 1 MiB per Arrow frame including its envelope. One indivisible row can exceed the target but not the 2 MiB hard limit. Oversized pages and rows fail rather than being truncated.
- Rust requests one batch at a time outside graph execution. HTTP consumption grants the next credit. Disconnecting cancels the export. CSV includes raw text, including a leading `=`. Import untrusted columns as text or use XLSX. Review typed values in the final file, not just the screen.
