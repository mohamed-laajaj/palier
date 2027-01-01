# Runtime configuration

[Français](fr/CONFIGURATION.md) · [Execution and trust boundaries](THREAT_MODEL.md)

Palier validates its runtime settings at startup in the CLI (`palier run`), the Rust server (`palier-server`), and the Python worker (`palier.worker`). Invalid boolean or numeric values are rejected before accepting sessions rather than silently falling back to defaults.

## Parsing rules

- **Booleans** (case-insensitive after trimming):
  - True: `1`, `true`, `yes`, `on`
  - False: `0`, `false`, `no`, `off`
  - Unset or whitespace-only: uses the setting's default.
  - Any other token (such as `enabled`, `disabled`, or `2`) fails startup with an error naming the variable.
- **Integers and numbers**:
  - Unset or whitespace-only: uses the default.
  - Non-integer text, decimals (for integer knobs), or out-of-range values fail startup.
- **CLI precedence**: explicit `palier run` options (`--workers`, `--run-timeout`, `--isolate-sessions`, `--cancel-grace-ms`, `--inspect`) override the corresponding environment variables.
- **Unrecognized `PALIER_*` variables**: Palier emits a warning on `stderr` listing **variable names only** (never values) and still starts. Application-owned variables such as `dsn_env` targets remain permitted. Sensitive values (`PALIER_JWT_SECRET`, `PALIER_PROXY_SECRET`, `PALIER_METRICS_TOKEN`, or unrecognized variables) are never written to logs.
- **Permissive authentication warnings**: Palier logs an explicit warning on `stderr` (with no secret or token values) at startup when `PALIER_AUTH_MODE=none` binds to a non-loopback address (including the default `Dockerfile` command on `0.0.0.0`), when `PALIER_AUTH_MODE=jwt` uses HS256 (`PALIER_JWT_SECRET`) without `PALIER_JWT_REQUIRE_EXP=1`, or when an HS256 secret is shorter than 32 bytes. Authentication secrets (`PALIER_JWT_SECRET`, `PALIER_PROXY_SECRET`, `PALIER_METRICS_TOKEN`, `PALIER_JWKS_FILE`) are stripped from Python worker and isolated session environments.

## Execution, isolation, and timeout policy

A positive `--run-timeout` / `PALIER_RUN_TIMEOUT_S` requires per-session interpreter isolation so a blocked synchronous call can be forcibly terminated after the cancellation grace period.

| `--run-timeout` / `PALIER_RUN_TIMEOUT_S` | `PALIER_ISOLATE_SESSIONS` (env) | `--isolate-sessions` (CLI) | Startup result & effective mode |
|---|---|---|---|
| unset or `0` | unset / empty / `0` | absent | Starts in **shared** worker mode |
| unset or `0` | `1` / `true` | absent | Starts in **isolated** session mode |
| unset or `0` | any valid value | present | Starts in **isolated** session mode |
| `> 0` | unset / empty | absent | Starts in **isolated** session mode (auto-enabled) |
| `> 0` | `1` / `true` | absent | Starts in **isolated** session mode |
| `> 0` | `0` / `false` / `no` / `off` | absent | **Rejected at startup** (conflicting configuration) |
| `> 0` | `0` / `false` / `no` / `off` | present | Starts in **isolated** session mode (CLI overrides env) |
| any | invalid token (e.g. `enabled`) | absent | **Rejected at startup** (invalid boolean) |

To resolve a timeout/isolation conflict, choose one of:

1. Unset `PALIER_ISOLATE_SESSIONS` so positive timeouts enable isolation automatically.
2. Pass `--isolate-sessions` (or set `PALIER_ISOLATE_SESSIONS=1`) to confirm isolated execution.
3. Pass `--run-timeout 0` (or unset `PALIER_RUN_TIMEOUT_S`) if you explicitly want shared workers without hard run timeouts.

**Recursion prevention**: the supervisor identifies each session child by a private command-line argument, without changing isolation policy. An inherited `PALIER_ISOLATED_CHILD=1` marker never disables validation or isolation on a fresh launch.

## Environment variables reference

### Runtime and supervision

| Variable | CLI option | Accepted values | Default | Purpose |
|---|---|---|---|---|
| `PALIER_WORKERS` | `--workers` | integer `1..=32` | `1` | Number of Rust-supervised Python worker slots |
| `PALIER_RUNNER_THREADS` | — | integer `0..=64` (`0` = auto) | `0` (`min(16, max(4, cpus))`) | Maximum sharded session actor threads per Python worker |
| `PALIER_DUCKDB_IDLE_S` | — | finite float `>= 0` (`0` disables pool) | `15.0` | Idle seconds before closing a pooled read-only DuckDB master handle |
| `PALIER_DUCKDB_MAX_PATHS` | — | integer `1..=1024` | `16` | Maximum pooled DuckDB file paths per process; reclaim idle paths first |
| `PALIER_IPC_BUDGET_BYTES` | — | integer `1..=1073741824` | `67108864` | Logical byte budget for concurrent large Arrow encodes; one oversize encode runs alone |
| `PALIER_ISOLATE_SESSIONS` | `--isolate-sessions` | boolean | auto (`true` if timeout `> 0`, else `false`) | Run each session in a dedicated Python child process |
| `PALIER_RUN_TIMEOUT_S` | `--run-timeout` | integer `>= 0` (`0` disables) | `0` | Maximum seconds per run before cancellation |
| `PALIER_CANCEL_GRACE_MS` | `--cancel-grace-ms` | integer `0..=60000` | `2000` | Milliseconds before forcibly terminating a blocked isolated interpreter |
| `PALIER_CANCEL_ON_DISCONNECT` | — | boolean | `true` | Cancel in-flight work when the last browser tab disconnects |
| `PALIER_WORKER_CHECKPOINT` | — | boolean | `true` (server) / `false` (standalone worker) | Retain bounded 64 KiB recovery state across worker restarts |
| `PALIER_WATCH` | — | boolean | `true` on loopback, `false` otherwise | Reload sessions when script, `palier.toml`, or local imports change |
| `PALIER_INSPECT` | `--inspect` | boolean | `false` | Emit reactive graph inspection metadata (`palier run` strips inherited `PALIER_INSPECT` and restricts `--inspect` to loopback) |
| `PALIER_RESULT_MAX_BYTES` | — | integer `>= 1` | `2147483648` (2 GiB) | Per-Python-process disk budget in bytes for remote SQL Parquet snapshots |
| `PALIER_MAX_PG_SNAPSHOTS` | — | integer `1..=1024` | `16` | Maximum concurrent PostgreSQL snapshot transactions per Python worker |
| `PALIER_TELEMETRY_LOG` | — | file path | unset | Optional JSONL run-timing log path (mode `0600`, non-symlink) |

### Server capacity, HTTP, and authentication

| Variable | Accepted values | Default | Purpose |
|---|---|---|---|
| `PALIER_MAX_SESSIONS` | integer `1..=100000` | `500` | Maximum tracked sessions (oldest eligible detached session evicted first) |
| `PALIER_MAX_SESSIONS_PER_IP` | integer `0..=100000` (`0` disables) | `0` | Maximum sessions per client IP |
| `PALIER_MAX_CONNECTIONS` | integer `1..=100000` | `2048` | Maximum concurrent HTTP/WebSocket connections (`/health` and `/ready` exempt; 15 s header read timeout) |
| `PALIER_MAX_TABLE_BYTES` | integer `>= 0` (`0` disables) | `0` | Byte budget for cached local tables in Rust |
| `PALIER_MAX_REMOTE_EXPORTS` | integer `1..=256` | `4` | Maximum concurrent streaming remote exports per instance |
| `PALIER_MAX_REMOTE_PAGES` | integer `1..=256` | `8` | Maximum concurrent remote table page requests per instance |
| `PALIER_SESSION_TTL_S` | integer `>= 1` | `600` | Seconds before an abandoned detached session expires |
| `PALIER_DETACH_LIVE_S` | integer `>= 0` (`0` disables) | `30` | Seconds a detached session stays live in Python RAM before becoming eligible for hibernation (complete checkpoint ≤ 64 KiB) |
| `PALIER_WS_PING_S` | integer `>= 1` | `20` | WebSocket heartbeat interval in seconds |
| `PALIER_SHUTDOWN_GRACE_S` | integer `>= 1` | `5` | Seconds shared by open HTTP requests and admitted commands. Worker cleanup can take another full period. |
| `PALIER_EXPORT_IDLE_MS` | integer `>= 1` | `30000` | Idle timeout in milliseconds for streaming remote exports |
| `PALIER_RATE_LIMIT_RPS` | finite float `>= 0` (`0` disables) | `0.0` | Per-key request rate limit |
| `PALIER_BASE_PATH` | `/segment/...` | empty | Mount prefix for HTTP, static assets, and WebSocket routes |
| `PALIER_FRAME_ANCESTORS` | explicit `http`/`https` origins or `'self'` | unset | CSP `frame-ancestors` policy |
| `PALIER_AUTH_MODE` | `none`, `headers`, `jwt` | `none` | Authentication mode |
| `PALIER_TRUSTED_PROXIES` | comma-separated IPs / CIDRs | empty | Trusted reverse-proxy addresses for `headers` mode |
| `PALIER_PROXY_SECRET` | opaque string (sensitive) | unset | Shared proxy header secret for `headers` mode |
| `PALIER_JWT_SECRET` | opaque string (sensitive) | unset | HS256 shared key for `jwt` mode (mutually exclusive with `PALIER_JWKS_FILE`) |
| `PALIER_JWKS_FILE` | path to non-empty JWKS JSON | unset | Local RSA public keys for RS256 `jwt` mode |
| `PALIER_JWT_ISSUER` | string | unset | Expected JWT `iss` claim |
| `PALIER_JWT_AUDIENCE` | string | unset | Expected JWT `aud` claim |
| `PALIER_JWT_REQUIRE_EXP` | boolean | `false` | Require an `exp` claim on HS256 JWTs (RS256/JWKS always requires `exp`) |
| `PALIER_JWT_LEEWAY_S` | integer `0..=300` | `0` | Clock-skew tolerance in seconds for JWT `exp` and `nbf` |
| `PALIER_METRICS_TOKEN` | opaque string (sensitive) | unset | Bearer token required on `/metrics` when set |

### Binary override and internal variables

These variables are recognized by Palier (they do not trigger unrecognized-variable warnings) and are intended for packaging, tooling, or parent-to-worker IPC:

- `PALIER_SERVER`: explicit path to the `palier-server` executable used by the CLI.
- `PALIER_PREBUILT_SERVER`: build-time path used by `hatch_build.py` when packaging a wheel.
- `PALIER_RESULT_DIR`: per-worker temporary directory owned by `palier-server` or the isolation supervisor.
- `PALIER_WORKER_HELLO`: internal handshake flag (`1` for top-level workers, `0` for isolated children).
- `PALIER_TABLE_SLICES`: internal IPC capability flag set by `palier-server`.
- `PALIER_ISOLATED_CHILD`: diagnostic marker set by the supervisor for session children and stripped on top-level launches.
- `PALIER_STUDIO_ORIGIN`, `PALIER_STUDIO_ORIGINAL`: internal frame/theme coordination set by `palier theme <script>`.

## Migration notes

Deployments upgrading from earlier 1.0.x builds should review existing shell profiles, container definitions, and service units:

1. **Previously ignored invalid values now stop startup**: replace values such as `PALIER_ISOLATE_SESSIONS=enabled`, `PALIER_WATCH=enabled`, `PALIER_CANCEL_ON_DISCONNECT=disabled`, `PALIER_WORKER_CHECKPOINT=disabled`, negative `PALIER_CANCEL_GRACE_MS`, values above `60000`, or non-positive/non-numeric `PALIER_RESULT_MAX_BYTES` with valid values from the tables above.
2. **Empty values use defaults consistently**: `PALIER_WATCH=""` now keeps watching enabled (instead of disabling it), and `PALIER_RESULT_MAX_BYTES=""` now uses the 2 GiB default (instead of failing when a remote table spools).
3. **Conflicting timeout and isolation opt-out now stops startup**: if an inherited environment sets `PALIER_ISOLATE_SESSIONS=0` alongside `--run-timeout > 0` or `PALIER_RUN_TIMEOUT_S > 0`, remove `PALIER_ISOLATE_SESSIONS=0`, pass `--isolate-sessions`, or set `--run-timeout 0`.
4. **Launch scripts**: a configuration error caught by `palier run` returns exit status 2, even where an earlier release let the server reject it with status 1.
