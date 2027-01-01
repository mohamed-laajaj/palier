# Operating Palier

[Français](fr/OPERATIONS.md) · [Runtime configuration](CONFIGURATION.md) · [Application errors](ERRORS.md) · [Compatibility](COMPATIBILITY.md) · [Trust boundaries](THREAT_MODEL.md) · [Remote tables](REMOTE_TABLES.md) · [Chat](CHAT.md)

For whoever deploys a Palier application: install, identify users, bound resources, read logs, stop, back up, recover and roll back.

The library behaviour described here was replayed on macOS, over loopback, with synthetic data. No real reverse proxy, identity provider, container platform, Windows or Linux host took part. Run [the deployment checks](#check-your-deployment) on your own setup. Commands assume a POSIX shell.

## Who does what

| Concern | Palier | You |
|---|---|---|
| Code | Runs your script | Review it: it has the rights of its process. See [application code](THREAT_MODEL.md#application-code) |
| TLS and login | Serves plain HTTP; reads identity from trusted headers or a JWT | TLS, authentication, security headers, request limits |
| Authorization | Provides `ctx.user` | Row and action checks in the data source and in every command |
| Resources | Budgets for sessions, connections, uploads and results | CPU, memory and disk limits; database timeouts and cost caps |
| Logs | Writes to standard output and error | Collection, redaction, access, retention |
| Data | In-memory sessions; optional SQLite chat history | Backups, transactions, reconciliation, restore tests |

## Install from a wheel file

Use one virtual environment per release, so the previous one remains available to [roll back](#roll-back). Point `WHEEL` at the file you built or were given. A candidate build is not on the package index, even if a release with the same version number is.

```sh
WHEEL=/path/to/palier-VERSION-py3-none-PLATFORM.whl
RELEASE=/srv/palier/releases/candidate-1
shasum -a 256 "$WHEEL"            # sha256sum on Linux
python3 -m venv "$RELEASE"
"$RELEASE/bin/python" -m pip install "${WHEEL}[data]"
"$RELEASE/bin/python" -m pip freeze > "$RELEASE/requirements.txt"
ln -sfn "$RELEASE" /srv/palier/current
```

- The last command makes this release current. For an upgrade, run it only at step 4 of [stop and upgrade](#stop-and-upgrade).
- Keep the checksum with the release: two builds can carry the same version number.
- List the extras your app needs between the brackets (`data`, `duckdb`, `postgres`, `bigquery`, `plotly`). See [installation](../README.md#installation). pip fetches the dependencies from your configured index.
- Installing a wheel over the same version number changes nothing unless you add `--force-reinstall`. A new environment avoids the question.

Check which copy runs, without a source checkout in the way:

```sh
unset PYTHONPATH PALIER_SERVER
/srv/palier/current/bin/palier --version
/srv/palier/current/bin/python -I -c "import palier; print(palier.__file__)"
```

## Run the service

Deploy this throwaway app first, as `app.py`. It shows the identity Palier receives from your proxy.

```python
import palier as p

p.page(title="Deployment check")
quantity = p.slider("Quantity", 1, 100, 4, key="n")
p.metric("Amount", p.derived(lambda: quantity() * 25), format="EUR")

@p.query(inputs={})
async def identity(ctx):
    return f"user={ctx.user.id or '(anonymous)'} roles={','.join(ctx.user.roles)}"

p.text(identity)
```

```sh
cd /srv/palier/app
PALIER_WATCH=0 TMPDIR=/srv/palier/tmp /srv/palier/current/bin/palier run --no-uv --port 8600 app.py
```

- `--no-uv` keeps your pinned environment. Otherwise `uv` can resolve PEP 723 dependencies at startup. On POSIX, send one `SIGTERM` to the outer `palier run` only: `uv` forwards it to the inner launcher. Signalling the whole group can force shutdown. Test your supervisor and launcher together.
- `PALIER_WATCH=0` stops an edited file from reloading every session (by default, file watching is enabled on loopback and disabled on non-loopback hosts). Workers ignore queued reloads once they receive the shutdown request, but cannot undo a reload already in progress. This does not freeze code. A restarted worker, and every new session with `--isolate-sessions` or `--run-timeout`, reads the files again. Keep one immutable directory per version to avoid serving two versions at once.
- Give each instance a private, existing `TMPDIR` (`TMP` or `TEMP` on Windows). A missing directory stops startup with an `upload_dir` error.
- `palier run` creates a private root for uploads and paged results. It removes only that root when `palier-server` exits, even after `SIGKILL`. It never scans `TMPDIR` or guesses dead PIDs. For a separate supervisor, use `tools/operations/instance_tmp.py` or a systemd service with `PrivateTmp=yes` and `KillMode=control-group`:

```sh
cd /srv/palier/app
PALIER_WATCH=0 python3 tools/operations/instance_tmp.py --parent /srv/palier/tmp -- \
  /srv/palier/current/bin/palier run --no-uv --port 8600 app.py
```

  `instance_tmp.py` creates one `0700` directory under `--parent`, refuses missing or symlink parents, forwards `SIGTERM`/`SIGINT`, and removes only the directory it created (verified by device and inode) after its child exits. Limits: if `instance_tmp.py` itself is killed by `SIGKILL` or power loss, its cleanup cannot run; if `palier run` itself is killed with `SIGKILL`, `palier-server` stays in its own session (use `SIGTERM` or a cgroup supervisor such as systemd `KillMode=control-group`).
- Use a dedicated system account that owns only what the app needs. Process isolation does not change that account.
- `palier run --help` lists the process options. `--isolate-sessions`, `--run-timeout` and `--cancel-grace-ms` are explained under [application code](THREAT_MODEL.md#application-code).

## Identity and proxy

| `PALIER_AUTH_MODE` | Who names the user | Use it when |
|---|---|---|
| `none` (default) | Nobody | One trusted person on loopback |
| `headers` | Headers set by your proxy | A proxy or identity gateway signs users in |
| `jwt` | `Authorization: Bearer` or the `palier_token` cookie | Your platform issues tokens |

The trust rules are in [identity and access](THREAT_MODEL.md#identity-and-access) and [HTTP deployment](THREAT_MODEL.md#http-deployment).

### Where to listen

Bound to a loopback address, Palier answers only to the `Host` names `localhost`, `127.0.0.1` and `[::1]`. A proxy that keeps the public `Host` gets `403 unknown host`. Prefer a private address that only the proxy can reach, enforced by a firewall or a container network:

```sh
PALIER_AUTH_MODE=headers \
PALIER_TRUSTED_PROXIES=10.0.0.5/32 \
PALIER_PROXY_SECRET="$(cat /run/secrets/palier-proxy)" \
/srv/palier/current/bin/palier run --no-uv --host 10.0.0.10 --port 8600 app.py
```

- Set both trust settings when you can. On a non-loopback address, `headers` mode refuses to start without at least one.
- On loopback with neither, any local process can claim any identity.
- IPv4-mapped IPv6 addresses (such as `::ffff:10.0.0.5` when listening on `::`) are normalized to IPv4 before matching `PALIER_TRUSTED_PROXIES`.
- If the proxy has to reach Palier over loopback, it must send `Host: 127.0.0.1:8600` and a matching `Origin`. Palier's origin check then protects nothing: the proxy must refuse foreign origins itself.

### What the proxy must do

1. Require a login. A request that passes the trust check without identity headers is accepted as **anonymous**, not refused. Check `ctx.user.authenticated` before showing private data.
2. Remove every identity header sent by the browser, then set the ones you use. Palier takes the first non-empty header of each row, so an earlier name left in place lets the browser win over your value.

| Value | Headers, in order of precedence |
|---|---|
| User ID | `X-Forwarded-User`, `X-Auth-Request-User` |
| Email, also the ID when no user header is present | `X-Forwarded-Email`, `X-Auth-Request-Email` |
| Display name | `X-Forwarded-Preferred-Username`, `X-Auth-Request-Preferred-Username`, `X-Forwarded-Name` |
| Roles, separated by commas or semicolons | `X-Forwarded-Groups`, `X-Auth-Request-Groups`, `X-Forwarded-Roles` |

3. Send `X-Palier-Proxy-Secret` when a secret is configured.
4. Keep the browser's `Host` and `Origin`, and forward the WebSocket upgrade on `/ws`.
5. Replace `X-Forwarded-For` instead of appending to it. When `PALIER_TRUSTED_PROXIES` is configured, Palier walks `X-Forwarded-For` right-to-left skipping trusted proxy addresses to identify the client IP for rate limiting and per-IP session caps.
6. Block `/metrics`, or set `PALIER_METRICS_TOKEN`.

An nginx starting point, **not executed** as part of this guide. `$login` must come from your authentication module. nginx omits a header whose value is empty.

```nginx
map $http_upgrade $connection_upgrade { default upgrade; '' close; }

# Inside your authenticated TLS server block.
location = /metrics { return 404; }
location / {
    client_max_body_size 10m;  # p.upload takes 10 MiB per file unless max_bytes says otherwise
    proxy_pass http://10.0.0.10:8600;
    proxy_http_version 1.1;
    proxy_set_header Upgrade $http_upgrade;
    proxy_set_header Connection $connection_upgrade;
    proxy_set_header Host $http_host;
    proxy_set_header X-Forwarded-For $remote_addr;
    proxy_set_header X-Palier-Proxy-Secret "replace-with-your-secret";
    proxy_set_header X-Forwarded-User $login;
    proxy_set_header X-Auth-Request-User "";
    proxy_set_header X-Forwarded-Email "";
    proxy_set_header X-Auth-Request-Email "";
    proxy_set_header X-Forwarded-Preferred-Username "";
    proxy_set_header X-Auth-Request-Preferred-Username "";
    proxy_set_header X-Forwarded-Name "";
    proxy_set_header X-Forwarded-Groups "";
    proxy_set_header X-Auth-Request-Groups "";
    proxy_set_header X-Forwarded-Roles "";
}
```

### Tokens and revocation

In `jwt` mode set one of `PALIER_JWT_SECRET` or `PALIER_JWKS_FILE`, with `PALIER_JWT_ISSUER` and `PALIER_JWT_AUDIENCE`. Issue short-lived tokens **with `exp`**: RS256 always requires `exp`, while HS256 accepts tokens without `exp` by default (emitting a startup warning) unless `PALIER_JWT_REQUIRE_EXP=1` is set. The service that sets the `palier_token` cookie is responsible for `Secure`, `HttpOnly` and `SameSite`.

Identity is checked when a connection or an HTTP request arrives. In `jwt` mode, an open WebSocket authenticated by a token with `exp` is closed per connection at `exp` (close code `4401`, reason `token expired`), blocking further events and updates on that connection; reconnecting with a renewed token for the same identity and roles resumes the session without replaying commands. Enforcing `exp` does not perform online IdP revocation before `exp`, and in `headers` mode proxy headers carry no expiration claim so an open WebSocket stays live until closed by the proxy or server restart. If access must end at once, check current rights in the data source on every read and command, and close the connection at the proxy or restart the instance.

A different account cannot resume a session (403). After an abnormal disconnect, the browser checks `GET /session-check`. Forward the same identity and path prefix as for the WebSocket. A confirmed owner mismatch clears the old session and its edits. A network failure alone does not establish a mismatch.

A queued local edit can resume when both identity and control match. An edit already sent but not acknowledged might have been applied: check the value after reconnecting. Always resending it could overwrite a later edit from another tab. Commands are never retried automatically.

## Limits and quotas

| What | Default | Setting |
|---|---|---|
| Sessions per instance. Evict the oldest eligible detached session, otherwise 503 | 500 | `PALIER_MAX_SESSIONS` |
| Sessions per client IP (0 disables the per-IP cap) | 0 (off) | `PALIER_MAX_SESSIONS_PER_IP` |
| Time a disconnected session is kept | 600 s | `PALIER_SESSION_TTL_S` |
| Minimum grace before conditional hibernation (0 disables hibernation) | 30 s | `PALIER_DETACH_LIVE_S` |
| Concurrent connections. `/health` and `/ready` are **exempt** so probes still succeed at saturation | 2048 | `PALIER_MAX_CONNECTIONS` |
| HTTP request header read timeout (slowloris protection) | 15 s | fixed |
| Table cache byte budget in Rust (0 disables admission limit) | 0 (off) | `PALIER_MAX_TABLE_BYTES` |
| Requests per second for table pages, table exports, assets and uploads, per user, client IP or session. Burst: twice the rate, at least 10 | unlimited | `PALIER_RATE_LIMIT_RPS` |
| WebSockets open at once on one session. The next one gets 503 | 16 | fixed |
| One uploaded file | 10 MiB, at most 100 MiB | `p.upload(max_bytes=...)` |
| Uploads held at once | 200 MiB per session, 512 MiB per instance | fixed |
| Paged SQL results on disk | 2 GiB per Python process | `PALIER_RESULT_MAX_BYTES` |
| Concurrent PostgreSQL snapshot transactions per worker | 16 | `PALIER_MAX_PG_SNAPSHOTS` |
| Concurrent exports of paged tables | 4 per instance, 2 per session | `PALIER_MAX_REMOTE_EXPORTS` |
| Concurrent paged table page requests | 8 per instance | `PALIER_MAX_REMOTE_PAGES` |
| Chat text and attachments | see [files and export](CHAT.md#files-and-export) | |

Admission never drops a detached session with outstanding events, uploads or remote readers to make space. A local table that exceeds the Rust cache budget is refused **before** its URL is published; the worker and other sessions remain available. Sort indexes, live projections, IPC buffers and driver memory still need headroom.

After the grace period, inspect `hibernation_blocked` on `/metrics`: `event`, `reader`, `upload`, `work`, `recovery` or `checkpoint`. A missing, partial or outdated checkpoint cannot authorize hibernation. Hard TTL expiry still applies. `outstanding_events` counts admitted events and ongoing command effects. An increase in `lost_events` means outcomes need reconciliation, not automatic retries. `stale_worker_frames` counts ignored obsolete replies; `publication_failures` counts refused local table references. `table_ipc_bytes` counts whole-table payloads before deduplication, not resident memory.

Palier does not bound CPU, total memory, the number of clicks, the duration of a run without `--run-timeout`, the bytes a database scans, or the size of chat and telemetry files. Use operating system or container limits, proxy rate limits, database statement timeouts and, for BigQuery, `maximum_bytes_billed`. With `--isolate-sessions` each session is a process: size `PALIER_MAX_SESSIONS` to your memory. For CPU-bound synchronous Python code, run multiple `--workers` (each worker is a separate Python process) and keep slow blocking I/O inside `@p.query` or `@p.command`.

## Settings

Yes/no settings read `1`, `true`, `yes`, `on` and `0`, `false`, `no`, `off`. Any other word stops the server at start, and so does an invalid number or choice. An unknown `PALIER_*` name only prints a warning: read it, a misspelt limit is a missing limit. Exact rules: [runtime configuration](CONFIGURATION.md#parsing-rules).

### Access

| Variable | Default | Meaning |
|---|---|---|
| `PALIER_AUTH_MODE` | `none` | `none`, `headers` or `jwt` |
| `PALIER_TRUSTED_PROXIES` | empty | Comma-separated IP addresses or CIDR ranges allowed to send identity headers |
| `PALIER_PROXY_SECRET` | unset | Required value of `X-Palier-Proxy-Secret` |
| `PALIER_JWT_SECRET` | unset | HS256 key. `jwt` mode needs this or the JWKS file, not both |
| `PALIER_JWKS_FILE` | unset | Local RS256 public keys, read at start. Restart to rotate |
| `PALIER_JWT_ISSUER` | unset | Required `iss` claim |
| `PALIER_JWT_AUDIENCE` | unset | Required `aud` claim |
| `PALIER_JWT_REQUIRE_EXP` | off | Require `exp` on HS256 JWTs (RS256/JWKS always requires `exp`) |
| `PALIER_JWT_LEEWAY_S` | 0 | Clock-skew tolerance in seconds for JWT `exp` and `nbf`, 0 to 300 |
| `PALIER_METRICS_TOKEN` | unset | Bearer token for `/metrics`. Without it, only direct loopback requests |
| `PALIER_BASE_PATH` | root | Prefix such as `/reports/`: letters, digits, `-` and `_` |
| `PALIER_FRAME_ANCESTORS` | none | Space-separated `'self'` or origins allowed to embed the app |

### Capacity

| Variable | Default | Meaning |
|---|---|---|
| `PALIER_WORKERS` | 1 | Python worker processes, 1 to 32. Same as `--workers` |
| `PALIER_RUNNER_THREADS` | 0 (auto) | Reusable actor shard threads per worker, 0 (`min(16, max(4, cpu_count))`) to 64 |
| `PALIER_MAX_SESSIONS` | 500 | 1 to 100000 |
| `PALIER_MAX_SESSIONS_PER_IP` | 0 (off) | Maximum sessions per client IP, 0 to 100000 |
| `PALIER_MAX_CONNECTIONS` | 2048 | 1 to 100000 (`/health` and `/ready` exempt) |
| `PALIER_MAX_TABLE_BYTES` | 0 (off) | Byte budget for cached local tables in Rust (0 disables admission limit) |
| `PALIER_MAX_REMOTE_EXPORTS` | 4 | Concurrent streaming remote exports per instance, 1 to 256 |
| `PALIER_MAX_REMOTE_PAGES` | 8 | Concurrent remote table page requests per instance, 1 to 256 |
| `PALIER_MAX_PG_SNAPSHOTS` | 16 | Concurrent PostgreSQL snapshot transactions per worker, 1 to 1024 |
| `PALIER_SESSION_TTL_S` | 600 | Seconds, at least 1 |
| `PALIER_DETACH_LIVE_S` | 30 | Minimum seconds before hibernation with a complete checkpoint (0 disables hibernation) |
| `PALIER_DUCKDB_IDLE_S` | 15 | Seconds an idle pooled read-only DuckDB connection stays open before releasing its file lock (0 disables pooling) |
| `PALIER_DUCKDB_MAX_PATHS` | 16 | Maximum pooled DuckDB file paths per process; reclaim idle paths first |
| `PALIER_IPC_BUDGET_BYTES` | 67108864 | Logical byte budget for concurrent large Arrow encodes; one oversize encode runs alone |
| `PALIER_RATE_LIMIT_RPS` | 0 (off) | Zero or more |
| `PALIER_RESULT_MAX_BYTES` | 2147483648 | Bytes per Python process, at least 1 |

### Runs and connections

| Variable | Default | Meaning |
|---|---|---|
| `PALIER_ISOLATE_SESSIONS` | unset | Unset: isolation only with a run timeout. Yes: on. No: off, and the server refuses to start if a run timeout is also set without `--isolate-sessions` |
| `PALIER_RUN_TIMEOUT_S` | 0 (off) | Whole seconds. Same as `--run-timeout` |
| `PALIER_CANCEL_GRACE_MS` | 2000 | 0 to 60000, isolated sessions. Same as `--cancel-grace-ms` |
| `PALIER_CANCEL_ON_DISCONNECT` | on | Cancels pending work when the last browser leaves |
| `PALIER_WS_PING_S` | 20 | Seconds between WebSocket pings, at least 1 |
| `PALIER_EXPORT_IDLE_MS` | 30000 | Cuts a paged export whose client stops reading |
| `PALIER_SHUTDOWN_GRACE_S` | 5 | Seconds, at least 1. See [stop and upgrade](#stop-and-upgrade) |

### Files and process

| Variable | Default | Meaning |
|---|---|---|
| `PALIER_WATCH` | on on loopback, off otherwise | Reloads sessions when the script, `palier.toml` or a local import changes |
| `PALIER_WORKER_CHECKPOINT` | on | Restores controls after a worker crash |
| `PALIER_TELEMETRY_LOG` | unset | Path of a per-run log. See [logs](#logs-and-redaction) |
| `PALIER_SERVER` | bundled server | Path of another server executable. Leave it unset |

### Not for operators

- Internal, set by Palier itself: `PALIER_INSPECT` (use `--inspect`), `PALIER_ISOLATED_CHILD`, `PALIER_RESULT_DIR`, `PALIER_STUDIO_ORIGIN`, `PALIER_STUDIO_ORIGINAL`, `PALIER_TABLE_SLICES`, `PALIER_WORKER_HELLO`.
- Build and test only: `PALIER_PREBUILT_SERVER`, `PALIER_TEST_BROWSER_LOCALE`, `PALIER_TEST_DSN`, `PALIER_TEST_PG_BIN`.

## Logs and redaction

- Standard output carries the listening address. Standard error carries `palier:` messages and whatever your code prints.
- There is no access log. An application failure prints its reference, exception type and source location, not the exception message. Repeated lines are throttled per worker. Alert on `palier_app_errors_total` in Prometheus or `app_errors` in JSON.
- Visitors see a fixed text, never the exception: see [application errors](ERRORS.md). Do not use `--inspect` on a service whose output is collected: tracebacks can contain data.
- `PALIER_TELEMETRY_LOG` appends one JSON line per run: time, shortened session ID, user ID, duration, node counts and trace ID. The file is created with mode 0600 and rotated at 10 MiB, keeping one previous file. It is personal data.
- Proxy logs usually record `/ws?sid=...` and `/table/SESSION/...`. Treat a session ID as a secret: in `none` mode it is enough to resume the session. Do not log `Authorization`, cookies or the proxy secret.

Palier does not redact, and no pattern finds every secret. Do not share a raw log. Share only lines whose form is known, without their free text. Save as `share_log.py`:

```python
import re
import sys

MESSAGE = (r"palier: (?:worker \d+ failed|cannot restart worker \d+|cache invalidation for worker \d+ failed"
           r"|could not close evicted session|could not cancel session run|could not close a session"
           r"|the Python worker is not answering|unreadable table|unreadable table slice)")
KEEP = [  # the form of a whole line, and what is copied from it
    (r"(palier: E-[0-9A-F]{8}) \S+.*", r"\1"),
    (r"palier: worker \d+ stopped; restarting", r"\g<0>"),
    (r"palier: (?:shutdown grace expired|forced shutdown); pending command outcomes unknown\. Check application receipts before retrying\.", r"\g<0>"),
    (rf"({MESSAGE}): .*", r"\1"),
    (r"(palier: warning: unrecognized environment variable\(s\)).*", r"\1"),
    (r"(palier: warning: PALIER_AUTH_MODE=(?:none on a non-loopback address|jwt with HS256 accepts tokens without an 'exp' claim)).*", r"\1"),
    (r"((?:palier run|palier worker|Error): \"?invalid PALIER_)\w+\b.*", r"\1SETTING"),
    (r"(palier run: conflicting configuration): .*", r"\1"),
    (r"(Error: Os \{ code: \d+),.*", r"\1 }"),
]

sys.stdout.reconfigure(encoding="utf-8")
left_out = 0
for line in open(sys.argv[1], encoding="utf-8", errors="replace"):
    for form, copied in KEEP:
        if found := re.fullmatch(form, line.strip()):
            print(found.expand(copied))
            break
    else:
        left_out += 1
print(f"{left_out} line(s) left out", file=sys.stderr)
```

```sh
python3 share_log.py palier.log > palier.shared.log
```

Copied: error references, fixed supervision messages and configuration error categories, without values, application names or paths. Other lines are omitted and counted. A program can imitate a service line: review the result before sharing. The script does not read proxy logs: from those, export only time, method and status, because paths carry session IDs.

## Health and monitoring

| Route, under `PALIER_BASE_PATH` | Meaning |
|---|---|
| `/health` | The server process answers |
| `/ready` | 200 when a Python worker is ready, 503 while starting or stopping |
| `/metrics` | JSON, or Prometheus text with `?format=prometheus` |

`/ready` stays 200 while your app raises on every page. Add a check that opens the page and reads a known value. Watch `worker_exits`, `total_sessions` against `max_sessions`, `rate_limited_requests` and `upload_bytes`. A probe of a loopback-bound instance must use a loopback `Host`.

## Stop and upgrade

To decide whether to take a new release, follow [deciding whether to upgrade](COMPATIBILITY.md#deciding-whether-to-upgrade).

**The shutdown grace is a deadline, not a receipt.** On the first `SIGTERM` (POSIX) or Ctrl+C, the native server stops admitting events and closes WebSockets. Open HTTP requests and commands already admitted share up to `PALIER_SHUTDOWN_GRACE_S` seconds to finish. This includes synchronous and `async` commands, with or without session isolation. Worker cleanup can take another grace period. Allow more than twice that setting before your orchestrator forces an exit. A second signal forces shutdown and may leave the upload folder.

1. Stop sending users to the instance at the proxy.
2. Check your application's records for outstanding writes and their intent IDs.
3. Send `SIGTERM` to `palier run` itself, not the whole process group. Wait for exit.
4. Point `current` at the new release and start it.
5. Run the [checks](#check-your-deployment), then let users back in.

An explicit rejection before admission means the command did not run. A closed socket, an idle view or exit code 0 tells you nothing about a write. If the deadline expires (`outcomes unknown`), a worker dies or a reply is lost, check the application's durable receipt for the same account, operation and `ctx.intent_id`. Store it in the transaction that makes the change, as in [reservations](../examples/reactive/reservations.py). If there is no receipt, check the system that performs the write: it may still complete. Do not click again to find out; a new click creates a new intent.

## Back up and restore

Back up:

- the application folder: script, local modules, `palier.toml`, CSS, components and data files;
- the wheel, its checksum and `requirements.txt`;
- your settings, with secrets kept in your secret manager rather than in the backup;
- the chat database, if you use `p.chat_store`;
- your business databases, with their own tools.

Sessions and recovery checkpoints live in memory and cannot be backed up. `TMPDIR` holds nothing to keep.

The chat database uses SQLite write-ahead logging: copying the main file alone can lose recent messages. Take an online backup. Save as `backup_chat.py`:

```python
import sqlite3
import sys
from pathlib import Path

source, target = Path(sys.argv[1]), Path(sys.argv[2])
if not source.is_file() or target.exists():
    sys.exit("Need an existing database and a new backup path.")
database, copy = sqlite3.connect(source), sqlite3.connect(target)
database.backup(copy)
print(copy.execute("PRAGMA integrity_check").fetchone()[0])
copy.close()
database.close()
```

```sh
umask 077
python3 backup_chat.py chat.palier.sqlite3 "/backups/chat-$(date +%Y%m%d-%H%M).sqlite3"
```

To restore:

1. Stop the service.
2. Move the database and its `-wal` and `-shm` files aside **together**. An old `-wal` must not be applied to a restored file.
3. Copy the backup to the original name, owned by the service account, with mode 0600.
4. Start, open the history and find the last conversation you expect.

The SQLite chat database records schema version `PRAGMA user_version = 1`; still keep the backup taken before each upgrade. A custom `p.ChatStore` needs its own procedure.

## Recover after an incident

| Event | What happens | What to do |
|---|---|---|
| A worker crashes | It restarts. A checkpoint may restore simple states. Even with `PALIER_WORKER_CHECKPOINT=0`, the same tab may restore compatible controls if identity still matches; not commands, forms, uploads or table selections | Check `worker_exits` and standard error |
| The server or host restarts | All sessions are lost; browsers get new ones | Reconcile writes that were in progress |
| The server is killed (`SIGKILL`, out of memory) | A surviving `palier run` cleans its private root. A direct server or a killed launcher may leave files behind. | Use systemd `PrivateTmp=yes` and `KillMode=control-group`. Never delete a directory still in use. |
| `palier run` itself is killed (`kill -9`, out of memory) | Its server runs in its own process group and keeps serving; the next start fails with `Address already in use` | Find `palier-server` with `ps`, send it `SIGTERM`, then start. A supervisor that kills by process group does not reach it |
| A write has an unknown outcome | A lost response is not proof of failure | Check the system of record before repeating. See [changes and retries](THREAT_MODEL.md#changes-and-retries) |
| Several instances run behind one address | They do not share sessions | Use session affinity; a reconnection elsewhere starts a new session |

## Roll back

```sh
ln -sfn /srv/palier/releases/PREVIOUS /srv/palier/current
```

Restart the service, compare the recorded checksum and run the checks. The version number alone may not tell the two builds apart. Sessions are lost. Restore data only if the newer release changed it.

## Container image

The repository `Dockerfile` listens on `0.0.0.0` with `PALIER_AUTH_MODE=none` (file watching is disabled by default on non-loopback hosts, and `docker_healthcheck.py` respects `PALIER_BASE_PATH`). Set `PALIER_AUTH_MODE` (`headers` or `jwt`) and trust settings before exposing it. The image was not built or run for this guide.

## Check your deployment

Adapt the public URL and the private address. The last value of each command is the status to expect.

```sh
APP=https://app.example.org
ws_upgrade() {
  curl -s -o /dev/null -w '%{http_code}\n' --max-time 3 --http1.1 \
    -H 'Connection: Upgrade' -H 'Upgrade: websocket' -H 'Sec-WebSocket-Version: 13' \
    -H 'Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==' "$@"
}
curl -s -o /dev/null -w '%{http_code}\n' "$APP/metrics"                      # 403 or 404, or your login's refusal
ws_upgrade -H 'Origin: https://elsewhere.example' "$APP/ws"                     # 403, or your login's refusal
# From the proxy host, straight to Palier, pretending to be a user:
ws_upgrade -H 'X-Forwarded-User: intruder' http://10.0.0.10:8600/ws             # 403 with a proxy secret
```

Then, in order:

1. From any other machine, the private address must not be reachable at all.
2. Sign in through the proxy: the check app shows your own ID and roles.
3. Send your own `X-Forwarded-User` header through the proxy, with a browser extension or a signed-in `curl`: the app must still show your ID.
4. Move the slider to 7: the amount reads 175.00 € (175,00 € with `[ui] locale = "fr"` in `palier.toml`). This proves the WebSocket works end to end.
5. Stop and start once, and restore one backup.

Repeat these checks after each upgrade and each proxy change.
