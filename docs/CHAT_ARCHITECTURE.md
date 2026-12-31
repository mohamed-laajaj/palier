# Decision: native chat, views and intent

[Français](fr/CHAT_ARCHITECTURE.md) · [Public API](CHAT.md)

**Accepted · 2026-12-31 · internal protocol v1.** Changes to the invariants below require a new decision and a regression test. The internal frames are not the public Python API.

## Ownership

The Python session owns chat history, authorization, captures and local mounts. A producer may yield text, data and proposals but cannot mutate the DOM or drive the reactive graph. Rust holds a bounded projection for authenticated browsers in that session. It is not the model's memory. The browser renders the projection and submits intent, never command objects or a trusted identity.

## Two clocks, one connection

Dashboard `generation`/`revision` protect atomic interactions with the displayed graph; `conversation`/`seq` (strictly increasing per conversation) protect ordered streaming on the same WebSocket connection. Sending binds a question to a displayed revision; a later token never republishes the dashboard, and a delayed upload never silently moves a question to a newer revision.

Each turn owns its logical identity, per-attempt `run`, cancellation token and ordered parts (`chat_start → (chat_delta | chat_block_reserve | chat_proposal | chat_status | chat_source)* → chat_end`, plus `chat_freeze` or `chat_decision` targeting prior turns). Fragments coalesce (40 ms target, flushed before block reservation and end). The session serializes publication; a late view cannot revive an evicted or deleted slot. On reconnect or bounded channel lag, Rust serves a consolidated `chat_snapshot` and subsequent tail under one lock without re-invoking Python.

### Internal wire contract (non-public)

| Direction | Frame | Invariant |
|---|---|---|
| Browser → session | `{action, conversation, text? or run?}` | Standard `__palier_event__` envelope (`send`, `regenerate`, `clear`). |
| Browser → session | `{action: "confirm" \| "reject", conversation, run, proposal_id}` | Same envelope, click-time revision, no extra fields or arguments. |
| Browser → session | `new`, `open`, `rename`, `delete`, `search`, `branch`, `older`, `newer` | Store-backed chats only; user identity never comes from the client payload. |
| Browser → Rust | `{op: "chat_stop", conversation, run}` / `{op: "chat_resync"}` | Out-of-band on the attached socket; stale stop is a no-op; at most one pending resync per socket. |
| Python → Rust | `{op: "chat", sid, params}` | Sequenced per conversation; `chat_clear` drops the conversation identity. |
| Event | `chat_restore`, `chat_status`, `chat_proposal`, `chat_decision`, `chat_source` | Validated against UTF-8 byte limits in both Python and Rust before broadcast (status: 512 B; 8 sources: 256 / 1,024 / 2,048 B; proposal label/title: 256 B, detail: 2,048 B / 12 pairs). Invalid events never advance `seq`. |
| Rust → browser | Event or `{op: "chat_snapshot", chats}` | Snapshot cut and broadcast subscription happen under the same lock. |
| View → slot | `set(kind="chat_slot", props={conversation, block, after_seq})` | `after_seq` pins placement independently of channel arrival order. |

## Context and lifetime

An accepted request freezes typed captures (8 KiB, 12 levels). Retry retains the original inputs. Only eligible dialogue is sent as history: incomplete, failed, refused and interrupted output is not new context (unless receipts must be preserved in `actions`). Upload bytes, transient status, citations, Python objects and snapshots are never model messages. A stopped producer releases its transport and cannot publish late results under a newer run. A provider failure is never treated as a normal end-of-stream.

Interactive blocks mount in a child scope (`island`) on the session thread. Data comes from materialized Arrow IPC snapshots (`turn.snapshot`), never borrowed live controls, LazyFrames or live warehouses. A block supports local filtering and downloads without invalidating the surrounding dashboard. Its plain-text summary (2,048 B max) survives eviction and transcript export; controls, row buffers and subscriptions do not. Retaining a dashboard panel does not make hidden chat controls interactive.

## Decisions and recovery

Proposals are scoped to a chat, a run and a local action identity (`key` up to 128 B or positional rank; max 8 distinct proposals per turn, 1,024 per session journal). A server-owned command and its frozen arguments (8 KiB) never cross the wire.

State transitions are strictly atomic on the session thread (and compare-and-set in `p.ChatStore.decide`):
- `proposed → rejected | expired | running` (arguments and command reference leave the receipt on admission).
- `running → done | failed | unknown` (command outcome settles with the reactive batch and invalidations; uncertain outcomes are never auto-replayed).

Accepted commands can complete after navigation; durable idempotency belongs in the application's transaction keyed on `ctx.intent_id = proposal_id`. A regenerated answer expires undecided cards and preserves prior receipts without rearming buttons. Reconnection, hot reload, branching and restart preserve receipts without replay. Client-provided IDs are never authority.

## Durable history

The optional [store](../python/palier/chat_store.py) receives the server's scope on every method. Reads are paged. Versioned writes reject stale histories; a decision must compare its prior state. SQLite uses short transactions, WAL and immediate write transactions. A branch copies a prefix through a completed answer and retains a parent reference, not the source's live work. Anonymous sessions share an identity. Applications must configure authentication and their own data retention.

## Adapter boundary and limits

Adapters transform a supplied stream; they neither open an unrequested model connection nor implicitly forward attachments. Event text remains text. Named events and tools require an allowlist and validated arguments. Reads produce summaries or scoped blocks; writes produce proposals. Unknown tools cannot execute.

The projection holds at most four chats per session, 16 turns per window and 128 KiB of text per response. A response permits eight blocks and 8 MiB of arguments; a session permits five live blocks or 16 MiB of live arguments. Rust's event channel holds 64 events. The [public guide](CHAT.md) describes the user-facing limits.

## Regression checks

Run `python -m pytest -q tests/test_chat*.py tests/test_keep_alive.py` and `python -m tools.native.browser --cases chat chat_analytics chat_actions chat_history chat_ecosystem --repeats 1 --report server/target/chat.json` after building the release server. Verify cancellation, slow consumers, partial provider errors, stale inputs, cross-session isolation, six-to-two linked filtering, independent receipts, branching, transcript redaction and no replay after restart. Simulated provider streams are not evidence of live service availability.
