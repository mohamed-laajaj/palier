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

Use `turn.status` for transient progress. `turn.source("Sales", detail="March", url="https://example.org/sales")` adds an ordered citation. Up to eight sources are allowed; label, optional detail and optional URL are limited to 256, 1,024 and 2,048 bytes. Use timeouts and respect `turn.cancel_token` while waiting. Stopping a reply is not a rollback of accepted commands.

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

A proposal is not an execution. The user must confirm. Arguments and command objects stay on the server. Verify permissions, current business conditions and arguments in the command. Use `ctx.intent_id` and an atomic database write for durable idempotency. A receipt can be applied, declined, expired, failed or unknown. If the result is unknown, check the external system before doing anything else. Reloading, retrying or branching does not authorize another write. See `message.get("actions", ())` for historical receipts.

## Persistent histories and branches

By default, history ends with the session. Use `p.chat("Assistant", store=p.chat_store("chat.palier.sqlite3"))` to opt in to a local SQLite store. Protect the file and sidecars. Anonymous sessions have a shared identity; authenticate before using this for private users. The application determines retention. Do not put secrets in messages, titles, summaries or receipts.

Search and rename threads, branch through the selected answer, return to its parent, or delete a thread. A branch copies history, not running work or live components. Deletion does not undo a write already accepted. Stored actions do not regain buttons. A custom `p.ChatStore` must implement scoped list, load, create, rename, delete, versioned save and compare-and-set decision transitions. See the [SQLite implementation](../python/palier/chat_store.py).

## Optional model and event adapters

Import `from palier import chat_adapters as adapters`. Prepare provider-specific inputs with `openai_messages`, `anthropic_messages` or `gemini_contents`. Supply your own client, credentials, request and timeouts. Review the exact context before sharing it with a provider. Streaming adapters consume events from an existing stream; they do not choose a service. A failed, incomplete or refused provider terminal event must not become a successful turn.

For SSE, use `iter_sse` or `aiter_sse` and bridge AG-UI events through `bridge_agui` or `abridge_agui`. Map only known tool names to local handlers. Validate arguments and permissions against the captured scope. The model cannot select arbitrary functions, load Python or run a command directly. A tool that changes data must propose a command for confirmation. See the [local integration](../examples/reactive/chat_integrations.py) for the synchronous block and asynchronous stream boundary.

## Files and export

Questions are limited to 8 KiB, answer text to 128 KiB. Chat attachments are opt-in, with a maximum combined size of 8 MiB. Treat names, types and bytes as untrusted. Do not forward uploads to a model automatically.

The conversation's Export button downloads a standalone readable transcript, including summaries and receipts rather than interactive controls. `palier export html` is different: it creates a fresh anonymous app snapshot, does not call an answer handler and does not include an open conversation.
