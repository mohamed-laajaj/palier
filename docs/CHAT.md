# Native chat

[Français](fr/CHAT.md) · [Architecture](CHAT_ARCHITECTURE.md) · [Trust boundaries](THREAT_MODEL.md)

Palier provides the composer, transport, rendering, optional history and confirmations. **Your handler produces the answer.** These examples use local calculations and scripted streams, not a hosted model. No API key is required.

```python
import palier as p

assistant = p.chat("Assistant", suggestions=["Hello!"])

@assistant.on_message
def reply(turn: p.ChatTurn):
    return f"You wrote: {turn.text}"
```

Run with `palier run app.py`. Use a sync function, coroutine, generator or async generator. Return a string, or yield text, local blocks and action proposals in order. Never read a live dashboard signal from the background reply.

## Try the source examples

- [Quote](../examples/reactive/chat.py): change price and quantity; ask for the total including tax. The local handler counts attachments without reading their content.
- [Sales](../examples/reactive/chat_analytics.py), with `data`: ask which region leads. In March select North in the reply. Six orders become two, worth €5,600. Export rows downloads those two records. The dashboard stays at €12,400. Switch to February: the March block still describes March.
- [Actions](../examples/reactive/chat_actions.py): review case AT-104, apply the North filter and decline cancellation. The dashboard shows 22 reserved seats. Regenerating never repeats either decision. Ask again and confirm the cancellation; 20 seats remain reserved. No external service is contacted.
- [History](../examples/reactive/chat_history.py): start a Lille analysis, open a second thread for Lyon, then return to Lille and branch. Restart with the same local store. Old summaries remain readable, not executable.
- [Regional sales](../examples/reactive/chat_sales.py), with `duckdb`: choose a date interval and a region. The answer uses the displayed decimal total even if the filters change before it finishes.
- [Integrations](../examples/reactive/chat_integrations.py), with `data`: the demo produces SSE locally. Inspect delayed shipments, select a sector and confirm tracking. The blocked-tool example must not change the dashboard.

## Capture context on send

```python
import palier as p

quantity = p.slider("Quantity", 1, 100, 4)
bot = p.chat("Quote", key="quote")

@bot.on_message(capture={"quantity": quantity})
def quote(turn: p.ChatTurn, quantity: int):
    turn.status("Calculating…")
    turn.source("Price list", detail="Sample prices")
    yield f"{quantity} × €25 = **€{quantity * 25}**"
```

Capture is resolved by the session at the accepted revision. A retry uses the original snapshot, not today's filters. Supported values include dates, datetimes, decimals, selections and tuples. Keep captures within 8 KiB and 12 levels. Use a materialized snapshot, not a capture, to send rows to a local block.

`turn.text` is the new question; `turn.messages` includes that question and eligible history. Failed, refused or incomplete text is not context for the next answer. Files, progress, sources and mounted data are not inserted into prompts. Read `turn.files` only when explicitly enabling attachments. The bounded context includes at most 16 turns of the active branch, including the current question.

## Interactive answers

```python
import palier as p
import pyarrow as pa

bot = p.chat("Orders", key="orders")

@bot.block
def report(rows: p.ChatSnapshot):
    data = p.data(rows)
    chart = p.bar(data, x="region", y="amount", select="region")
    table = p.table(chart.filtered, row_key="id")
    p.download("Export rows", data=table.filtered, format="xlsx")

@bot.on_message()
def reply(turn: p.ChatTurn):
    rows = pa.table({"id": [1, 2, 3], "region": ["North", "South", "North"],
                     "amount": [400, 300, 150]})
    yield "Choose a bar to see its orders."
    yield turn.block(report, rows=turn.snapshot(rows), summary="Three orders, €850")
```

Install `data` for the data operations. Define the block on the same chat. A block mounts synchronously in its own local scope. Use captured values and materialized Arrow, pandas or Polars data, not live queries, parent signals, commands or page-level navigation. Choose a useful plain-text summary: it replaces the live block after eviction, on historical replay and in transcripts.

Each response is limited to eight blocks, 8 KiB of ordinary arguments per block and 8 MiB of arguments in total including snapshots. A session retains up to five interactive blocks or 16 MiB of live arguments across chats, whichever limit is reached first. These limits are not whole-process memory bounds.

## Progress, sources and cancellation

Call these methods directly without `yield` or `await`:

| Call | Rendering and UTF-8 byte limits |
|---|---|
| `turn.status("Calculating…")` | Latest transient progress replaces the previous one until completion, stop or error. 512 bytes. |
| `turn.source("Sales", detail="March", url="https://example.org/sales")` | Ordered citation below the reply. At most 8 sources. Label: 256 bytes, optional detail: 1,024, optional absolute HTTP(S) ASCII URL without credentials: 2,048. |

Status, labels and details are single-line plain text; invalid arguments raise `ValueError`. Neither progress nor sources change the dashboard revision or enter `turn.messages`. Use timeouts and respect `turn.cancel_token` (`.cancelled`, `.raise_if_cancelled()`, `.wait(seconds)`) while waiting. Stopping a reply is cooperative for blocking SDKs and never rolls back an accepted command.

## Propose a change

A proposal freezes its arguments, not the reads performed later by the command. If the reader changes plans between a quote and confirmation, a query may now describe another plan. Pass the quote ID and version as arguments, then revalidate them at the source before charging. Refuse confirmation on mismatch.

```python
import palier as p

region = p.state("All")
p.select("Region", ["All", "North", "South"], bind=region)
bot = p.chat("Assistant")

@p.command
def choose(value: str):
    if value not in ("North", "South"):
        raise ValueError("Unknown region")
    region.set(value)

@bot.on_message()
def reply(turn: p.ChatTurn):
    yield turn.propose("Show North", command=choose, args=("North",), key="north")
```

A proposal is not an execution. The user must confirm. Arguments (8 KiB typed snapshot) and command objects stay on the server; `label` and `title` are capped at 256 bytes, `detail` at 2,048 bytes (text or up to 12 key/value pairs of 128/512 bytes), `key` at 128 bytes, and at most 8 distinct proposals per turn. Verify permissions, current business conditions and arguments in the command. Use `ctx.intent_id` and an atomic database write for durable idempotency.

| Card status | Meaning |
|---|---|
| `proposed` | Waiting for user confirmation or decline. |
| `rejected` | User declined; the command never ran. |
| `expired` | Target unmounted, or the reply failed, stopped, regenerated or cleared before a decision. |
| `running` | Confirmation accepted; a second confirmation is refused. |
| `done` | Command succeeded and the reactive update settled. |
| `failed` | Command reported a failure; private exception details stay out of the card. |
| `unknown` | Outcome uncertain (timeout, lost connection, worker stop). Reconcile with the system of record before retrying. |

Reloading, retrying or branching preserves receipts without rearming buttons or authorizing another write. See `message.get("actions", ())` for immutable historical receipts (`label`, `key`, `status`).

## Persistent histories and branches

By default, history ends with the session. Use `p.chat("Assistant", store=p.chat_store("chat.palier.sqlite3"))` to opt in to a local SQLite store. Protect the file, its SQLite sidecars and backups: messages, titles, summaries, filenames, sources and proposal previews are stored as plaintext (never attachment bytes, Arrow tables, `capture` values or command arguments). Anonymous sessions share one local identity; authenticate (`headers` or `jwt`) before storing private conversations.

| After restart | What the reader sees |
|---|---|
| Completed answer | Text, sources, filenames, summaries and receipts, in order. |
| Interactive block | Frozen summary only, without the live table or current dashboard data. |
| Running answer | Last saved text marked `interrupted`; no automatic re-execution. |
| Undecided proposal | `expired`, with no confirmation button. |
| Running command | `unknown`. Reconcile against the business record; never auto-retried. |

Search and rename threads (24 threads per page; case-insensitive literal search, `%` and `_` are literal; 256-byte titles and queries), branch through the selected answer, return to its parent, or delete a thread. A branch copies history through the chosen turn, not running work or live components. Deletion removes the thread and turns without undoing accepted writes or already-branched copies.

### Implementing a custom `p.ChatStore`

`p.ChatStore` is a synchronous structural protocol called on the session thread. Every method receives an opaque server-computed `scope` — enforce it on every key and join, including receipts, and raise `ValueError` for foreign references. Thread IDs are 1–64 characters; records are plain dicts (never pickle).

| Method | Contract |
|---|---|
| `list_threads(scope, query, *, limit, offset)` | Most recently updated metadata first, without turns. Parameterized literal search. |
| `load(scope, thread, *, limit, offset)` | Metadata and chronological `turns` counted from the end (`limit=0` returns metadata only). |
| `create(scope, *, parent=None, through=None)` | Return a new thread ID at version 0. When both options are set, copy atomically through `through` and reuse receipt references. |
| `rename(scope, thread, title)` | Update title and activity timestamp. |
| `delete(scope, thread)` | Remove the thread, detach children, expire undecided offers, and let running writes finish. |
| `save(scope, thread, version, turn)` | Compare version, append or replace the last turn sharing the same logical identity, insert new receipts without overwriting old ones, and return the new version atomically. |
| `decide(scope, proposal_id, previous, status)` | Atomic compare-and-set transition on the independent receipt journal; persist `running` before returning. |

Metadata keys: `id, title, created, updated, parent, fork, version`. Turn keys: `turn, run, question, status, files, sources, parts` (plus 1-based `pos` on load). See the [SQLite implementation](../python/palier/chat_store.py) as the reference backend.

## Optional model and event adapters

Import `from palier import chat_adapters as a`. Palier installs no model SDK and opens no external connection: you supply the client, credentials, request and timeouts.

| Format | Prepare messages | Stream text deltas |
|---|---|---|
| OpenAI | `a.openai_messages(turn.messages, system="…", context=…)` | `stream_openai` / `astream_openai` (Chat Completions or Responses) |
| Anthropic | `a.anthropic_messages(turn.messages, context=…)` (consecutive roles merged; pass system separately) | `stream_anthropic` / `astream_anthropic` |
| Gemini | `a.gemini_contents(turn.messages, context=…)` (`user`/`model` roles) | `stream_gemini` / `astream_gemini` |

`context=` adds user-level data (not system instructions), converting `date`/`datetime` to ISO 8601, finite `Decimal` without precision loss, and `p.Selection` to `{"keys": [...], "empty": ...}` (capped at 8 KiB UTF-8 and 32 nesting levels; Arrow tables and non-finite numbers are refused). Pass `include_summaries=False` or `include_actions=False` to omit summaries or receipts. Failed, incomplete or refused terminal provider events stay excluded from subsequent model context.

```python
import palier as p
from palier import chat_adapters as a

bot = p.chat("Adapter demo", key="adapter_demo")

def open_stream(messages):
    for chunk in ("You asked: ", messages[-1]["content"]):
        yield {"type": "response.output_text.delta", "delta": chunk}

@bot.on_message
def reply(turn):
    messages = a.openai_messages(turn.messages, system="Be concise.")
    yield from a.stream_openai(open_stream(messages), turn)
```

For SSE, use `a.iter_sse(lines, cancel_token=turn.cancel_token)` or `a.aiter_sse(...)` on text/UTF-8 byte lines (`max_event_bytes=262_144`, comments ignored, `data: [DONE]` ends the stream). Bridge AG-UI events through `a.bridge_agui(events, turn, tools=..., custom=...)` or `a.abridge_agui(...)` (`max_tool_calls=16`, `max_args_bytes=65_536`). Map only known tool names to local handlers, validate arguments and permissions against the captured scope, and propose commands for writes instead of mutating inside a tool. Unknown tools, malformed JSON or exceeded limits raise `ValueError`; `RUN_ERROR` raises `a.AGUIError`. See [chat_integrations.py](../examples/reactive/chat_integrations.py).

## Files and export

- **Turn and session limits**: 4 chat widgets per session, 16 turns per window, 8 suggestions, 8 KiB per question, 128 KiB of answer text per turn.
- **Attachments** (`attachments=True`): up to 4 files per question, 8 MiB combined maximum (`max_bytes`). Treat names, MIME types and bytes as untrusted and never forward uploads to a model automatically. Attachment bytes never enter history, exports or filter checkpoints.
- **Transcript export**: the chat's Export button downloads a standalone HTML transcript of the displayed window (summaries, citations and receipts without interactive buttons or live data). `palier export html` is separate: it mounts a fresh anonymous app snapshot without calling chat handlers or opening a store.
