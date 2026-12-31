# Decision: native chat, views and intent

[Français](fr/CHAT_ARCHITECTURE.md) · [Public API](CHAT.md)

**Accepted · 2026-12-31 · internal protocol v1.** Changes to the invariants below require a new decision and a regression test. The internal frames are not the public Python API.

## Ownership

The Python session owns chat history, authorization, captures and local mounts. A producer may yield text, data and proposals but cannot mutate the DOM or drive the reactive graph. Rust holds a bounded projection for authenticated browsers in that session. It is not the model's memory. The browser renders the projection and submits intent, never command objects or a trusted identity.

## Two clocks, one connection

Dashboard generations and revisions protect interactions with the displayed graph. Conversation sequence numbers protect ordered streaming on the same connection. Sending binds a question to a particular displayed revision. A later token must not republish a dashboard, and a delayed upload must not silently move a question to a newer revision.

Each turn owns its run, cancellation token and ordered parts. The session serializes publication. Text can stream before the final dashboard commit; a block occupies a stable slot only after its insertion is known. A late view cannot revive an evicted or deleted slot. A reconnect obtains a consistent projection and subsequent deltas, not another call to the handler. A bounded transport overflow recovers from the projection. Unread progress may coalesce; citations and receipts retain their order.

## Context and lifetime

An accepted request freezes typed captures. Retry retains the original inputs. Only eligible dialogue is sent as history: incomplete, failed, refused and interrupted output is not new context. Upload bytes, transient status, citations, Python objects and snapshots are not model messages. A stopped producer must release its transport and cannot publish late results under a newer run. A provider failure is not a normal end-of-stream.

Interactive blocks mount in a child scope. Data comes from materialized snapshots, not borrowed live controls or a new privileged read. A block supports local filtering and downloads without invalidating the surrounding dashboard. Its summary survives eviction and transcript export; controls, row buffers and subscriptions do not. Retaining a dashboard panel does not make hidden chat controls interactive.

## Decisions and recovery

Proposals are scoped to a chat, a run and a local action identity. A server-owned command and its frozen arguments never cross the wire. The visible card contains presentation and decision state. Confirmation and decline compete for one transition. Accepted commands can complete after navigation. A durable mutation and its idempotency receipt belong in the application's own transaction; the chat store cannot guarantee another system's result.

A regenerated answer cannot rearm prior decisions. When a result cannot be established, the receipt is unknown rather than successful or safe to retry. A failed dashboard commit can leave a read-only transcript with the original locale and no surviving controls. Reconnection, hot reload, branching and restart preserve receipts without replay. Client-provided IDs are never sufficient authority.

## Durable history

The optional [store](../python/palier/chat_store.py) receives the server's scope on every method. Reads are paged. Versioned writes reject stale histories; a decision must compare its prior state. SQLite uses short transactions, WAL and immediate write transactions. A branch copies a prefix through a completed answer and retains a parent reference, not the source's live work. Anonymous sessions share an identity. Applications must configure authentication and their own data retention.

## Adapter boundary and limits

Adapters transform a supplied stream; they neither open an unrequested model connection nor implicitly forward attachments. Event text remains text. Named events and tools require an allowlist and validated arguments. Reads produce summaries or scoped blocks; writes produce proposals. Unknown tools cannot execute.

The projection holds at most four chats per session, 16 turns per window and 128 KiB of text per response. A response permits eight blocks and 8 MiB of arguments; a session permits five live blocks or 16 MiB of live arguments. Rust's event channel holds 64 events. The [public guide](CHAT.md) describes the user-facing limits.

## Regression checks

Run `python -m pytest -q tests/test_chat*.py tests/test_keep_alive.py` and `python -m tools.native.browser --cases chat chat_analytics chat_actions chat_history chat_ecosystem --repeats 1 --report server/target/chat.json` after building the release server. Verify cancellation, slow consumers, partial provider errors, stale inputs, cross-session isolation, six-to-two linked filtering, independent receipts, branching, transcript redaction and no replay after restart. Simulated provider streams are not evidence of live service availability.
