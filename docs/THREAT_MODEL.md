# Execution and trust boundaries

[Français](fr/THREAT_MODEL.md)

## Application code

A Palier script is a Python program with the rights of its process. Mount, reload and HTML export can execute top-level code, read files, load extensions and query remote systems. There is no application sandbox. Run only trusted scripts. Dependency resolution for a PEP 723 script can install and run third-party code.

`--isolate-sessions` separates Python interpreters. A positive `--run-timeout` enables this isolation. `--cancel-grace-ms` controls how long a blocked interpreter has to stop. Isolation does not provide different operating-system identities, revoke credentials or roll back an external transaction.

[Application errors](ERRORS.md) have a public reference. Restrict access to the service journal. With `--inspect`, tracebacks may include application data.

## Identity and access

- Default bind: `127.0.0.1:8600`. Inspection is loopback-only. In `PALIER_AUTH_MODE=none`, requests have no distinct authenticated identity; binding `none` to a non-loopback address logs a startup warning (including the default `Dockerfile` command on `0.0.0.0`). In `headers` and `jwt` modes, the app receives `ctx.user`. For header authentication, use a trusted proxy that strips incoming identity headers, supplies verified values and prevents direct access to Palier.
- Enforce authorization in the source and on writes. A visible filter, suspended panel, search box or list of options is not row-level security. Do not mount private values for an unauthorized user.
- Local Parquet reads use the process identity. Within a worker, buffers for the same revision and row plan can be reused between users. Controls, selections and per-session state remain distinct. Queries default to session scope. Share with `scope="user"` only if the cache identity covers all relevant permissions. Public sharing is for genuinely public results.
- Paged SQL results belong to a session. An export that already owns a reader can continue after the grid retires its result. Revoking source access cannot recall data already sent. Protect temporary storage as you protect the source. See [remote tables](REMOTE_TABLES.md).
- HTML snapshots are fresh anonymous sessions, not copies of an authenticated browser tab. They embed data. Chat transcripts are a separate download. Anonymous visitors using the same persistent chat store share an identity. Authenticate before storing private conversations.

## Changes and retries

Events carry a generation, a view revision and an intent ID. Replayable fields may be coalesced, but old actions must not be redated as new actions. A hidden panel rejects events. A write accepted before suspension can still complete; suspension is not cancellation. A lost response is not proof of failure. Validate identity, arguments and business invariants in the command. Store the intent ID and mutation in one durable transaction, as in [reservations](../examples/reactive/reservations.py). Never treat a chat proposal or restored receipt as a new authorization.

During [shutdown](OPERATIONS.md#stop-and-upgrade), Palier gives admitted commands time to finish without replaying them. A worker can report completion even if the command failed. Neither that report nor a clean exit proves that a remote system committed a write. If the outcome is unknown, reconcile it against the application's records before authorizing another attempt.

## HTTP deployment

- Forward HTTP and WebSocket upgrades, preserving any `PALIER_BASE_PATH`. With `/reports/` the health path is `/reports/health`. Use an authenticated TLS endpoint for non-local access.
- Embedding is restricted by default. `PALIER_FRAME_ANCESTORS` allows specific parents; a framing policy does not authenticate users.
- Without `PALIER_METRICS_TOKEN`, `/metrics` accepts only direct loopback requests without forwarded address headers. A proxy that strips those headers can look local. Block the route at the proxy or require a token. When configured, send `Authorization: Bearer …` even on loopback.
- For JWT verification use one of `PALIER_JWT_SECRET` (HS256) or `PALIER_JWKS_FILE` (local RSA public keys, RS256). For rotation, deploy overlapping public keys and restart the server. No token-supplied key URL is fetched. RS256 always requires a recognized key ID (`kid`) and expiration (`exp`). HS256 accepts tokens without `exp` by default for compatibility with internal tokens and logs a startup warning; set `PALIER_JWT_REQUIRE_EXP=1` to reject HS256 tokens without `exp`. Configure `PALIER_JWT_ISSUER` and `PALIER_JWT_AUDIENCE` for the expected issuer and audience.
- **Credential lifetime and limits of revocation**: in `jwt` mode, `exp` is checked on every HTTP request and WebSocket handshake (`401` at or after `exp`), and each open WebSocket authenticated by a token with `exp` is closed per connection at `exp` (close code `4401`, reason `token expired`), stopping further incoming events and outgoing updates on that connection. Another connection on the same session carrying a newer valid token stays active, and reconnecting with a renewed token for the same identity and roles resumes the session without replaying commands; foreign session IDs remain rejected (`403`). Enforcing `exp` bounds token lifetime, **not** immediate upstream revocation or identity-provider logout before `exp` (Palier performs no online revocation check). In `headers` mode, proxy headers carry no expiration claim, so an already-open WebSocket stays open until closed by the proxy or server restart. Closing a connection at `exp` does not roll back an already-admitted command or streaming HTTP export; always enforce current authorization in the data source and command transactions.

## State and content

After an abnormal WebSocket close, the browser can ask `GET /session-check` whether the old session belongs to another user. Forward this route with the same authentication and base path as the WebSocket, without redirects or caching. Redact `X-Palier-Session` in proxy logs. Only an explicit ownership mismatch clears the old session ID; a network failure alone does not. This check grants no access to the session.

Values bound with `url=` may appear in browser history, shared links and logs. Keep secrets and permissions out of URLs. Compatible controls and simple changed states can be retained in a bounded 64 KiB worker checkpoint. Disable recovery with `PALIER_WORKER_CHECKPOINT=0`. Do not store secrets in recoverable state.

Browser-side replay of edited controls in `sessionStorage` is gated by an opaque HMAC-SHA256 `replay_context` sent in `hello`, binding the effective auth mode, `base_path`, JWT issuer/audience when applicable, effective user ID, and sorted unique roles without exposing raw identity fields. If `replay_context` is missing, invalid, or changes (different account, role change, auth mode change, or unverified continuity), the client purges its local cache, queued edits, drafts, rendered elements, and focus before mounting the next screen. Replay across full restarts is available in loopback `none` mode, and with an unchanged secret of at least 32 bytes for HS256 (`PALIER_JWT_SECRET`) or headers (`PALIER_PROXY_SECRET`). Use independent, randomly generated secrets; length alone is not sufficient. In other cases, including RS256/JWKS and short secrets, the key is ephemeral and edits do not survive a server restart. Unidentified visitors in headers mode do not get replay. Opt-in browser preferences stored in `localStorage` (theme, sidebar fold, table column visibility) contain no form values or filters.

Uploads require an active session control. The default limit is 10 MiB, configurable up to 100 MiB subject to server budgets. Validate bytes, filenames and MIME types; do not turn a client-supplied name into a storage path. `p.component` executes a trusted local module in the application origin. Do not load uploaded code. Validate component events like any other request. Review names, logos and CSS before sharing a theme or exporting a page.
