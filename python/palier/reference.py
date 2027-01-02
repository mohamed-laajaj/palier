"""Generate the compact Palier contract from the installed public API."""

from __future__ import annotations

import inspect
import json
from collections.abc import Callable
from typing import Any

import palier as p

from .dataset import Dataset
from .ui.warehouse import Warehouse

_RULES = """Use import palier as p. Run: palier demo or palier run app.py. On loopback, palier run --inspect app.py traces dependencies, waits, SQL and cache decisions.
Mount controls once per session. A top-level if is not reactive: pass x to outputs, read x() in @p.derived or @p.view.
Write x.set(value) in a synchronous command. Bind a stored p.state with bind= to share a value.
Reload restores compatible fields and simple changed states. Use stable key= on repeated controls and p.state in helpers.
@p.derived is pure, synchronous and takes no args. Return new frames from @p.derived / @p.query; pass the signal to p.data.
Use @p.view for structure. Declare its guards outside; pass local signals to leaves or nested views. Unbound children reset on unmount.
Use with p.sidebar: (no parentheses), with p.grid(2):, with p.card("Title"):; span is in grid columns.
Use with p.filters("Title") as f: and optionally with f.more("More", summary=signal): inside it.
Use with p.metrics(): to group KPIs and with p.analysis(): for related charts. Children need no spans.
p.grid(3, min_width=260) fits up to three cells per row without spans. Use p.badge for a short status, p.callout for a message, p.code/p.progress/p.image/p.expander for content, p.input(..., secret=True) for masked secrets.
a,b=p.tabs(["A","B"]); use with a: / with b:. For lazy=True use @a / @b on render functions; keep_alive=True suspends hidden panels.
Declare shared state above p.navigation({"Sales":sales,"Orders":orders},keep_alive=False) at root. Optional labels={"Orders":"Commandes"} leaves p.page_link("Orders") and --param page=Orders unchanged.
Use distinct keys for mounted controls. p.select expects a list, signal or zero-argument options function.
A live select returns the effective signal. Empty/loading disables only this control. Empty single choice means None (NULL).
multiple=True yields p.Selection with .keys. Reset with p.Selection(); empty means all unless empty="none".
p.ALL passes all, p.NULL matches null; Python [] always matches zero rows. Filters are not permissions.
Install palier[data] for CSV, Parquet, Arrow, pandas, Polars or LazyFrame. Live Parquet plans share worker buffers, not filters or selections.
d.where(region=region) accepts signals. d.distinct("city") feeds a cascading p.select directly.
d.count(), d.sum("v") are signals; use the same d to fuse. d.aggregate(rows=p.count(), revenue=p.sum("v")) maps names to signals for p.metric.
d.group_by("country").agg(revenue="sum") returns a new plan. In @p.derived use d.to_polars() for custom work.
Linked charts expose .filtered (source rows) and .selection. Use bind=p.state(p.Selection()) to share a selection.
Use select=x for bar/line/area/bullet/waterfall/histogram, select=(x,y) for heatmap, select=unique_id for scatter.
Use format="EUR" or "0.1%", unit="kg", y_ref=100, label="Budget". Bar/area stacked=False or "percent".
Use p.line(..., cadence="day") for missing days. Sampling preserves gaps; all-null groups stay null. zero=True includes zero (always for areas).
Use p.line(..., color="period", reference="prior") for a dashed comparison. p.metric(delta_color="inverse") for cost increases.
A metric with bind=state and key="revenue" sets the string state to "revenue" on activation. Otherwise it is read-only.
Use palier theme app.py to preview and save a project brand; palier theme alone stays offline. Page theme and locale override [ui] in palier.toml. p.locale() defaults to 'en'; set locale='fr' for French.
Direct d.where(city=chart.selection) filters show their scope on tables, charts and measures. No extra widget is needed.
Use agg="count" with y omitted to count categories. order="value" sorts bars descending; order="data" preserves input order on local Dataset (line/area preserve string category order by default).
A selectable table requires a unique row_key. p.download(data=t.filtered,...) uses its live sorted/search view (safe_formulas=True, excel_types="native"); or pass raw bytes/str/callable/signal with filename= and mime=.
p.table: highlight=bar previews a local horizontal bar's x selection; remember_columns="app.table" saves hidden columns; columns={"col":{"label","format","type","help"}} formats cells.
SQL: install palier[duckdb], palier[postgres] or palier[bigquery]. Use p.data(p.sql.duckdb(...)) or a name from palier.toml [warehouses.name] (driver, table); [sources] maps names to local files.
SQL cache keywords: scope="session"|"user"|"global", ttl=0, swr=0 (seconds or "5m"). SQL d.refresh() invalidates.
Row rules: user_column (= user ID), role_column (one of the roles) in palier.toml, or policy=lambda user: {column: values} in p.sql.duckdb/postgres/bigquery, which ignore palier.toml. With a rule, anonymous gets no rows. Files and where() are not permissions. max_rows bounds each result, not warehouse processing or billing.
Use p.table(sql_data, remote=True, row_key="id") for a paged result. CSV or single-sheet XLSX; 256 selected keys.
remote="auto" uses a byte budget (max_local_bytes=16777216) before transfer. target_batch_bytes controls export frames.
After result_ttl (default 300s), reconnecting or d.refresh() replaces expired SQL results and clears their selections.
BigQuery named tables use a shared time cut with remote views. Sort/search may run new jobs; set maximum_bytes_billed.
Tuples/lists mean IN. Use p.between(lo,hi) for inclusive ranges or p.gt/lt/gte/lte/ne; d.with_columns(total=p.col("a")*2).
with_columns replaces existing fields in place. Expressions in the same call all read the original input.
Use p.sql.query(source, "SELECT ...", params=[...]) for trusted SQL; bind ?, $1 or @p1 according to dialect.
url="region" publishes this filter in the URL. Share only non-sensitive values. A date pair feeds p.between(dates).
with p.form("Save",on_submit=save): ... sends the @p.command one dict of fields by key or label.
p.component("local.mjs",props=signal): trusted mount(node,props,send). p.plotly needs plotly; layout.height wins over height=, also offline.
@p.query(inputs={"n":n}) decorates async def read(n,ctx). Only listed inputs are tracked; no signal reads from async code.
For blocking I/O use def: threads are separate from SQL. Use SDK timeouts and ctx.cancel_token.wait(seconds) for backoff.
Queries expose .loading, .stale, .error, .refresh(). Default scope=session; user needs trusted identity; global is PUBLIC (anonymous ctx.user).
Reuse and invalidation stay in one worker, even for global scope. ttl controls reuse per revision; stale_while_revalidate retains old data. Objects share by instance: cache_key only for equivalent clients.
@p.stream(inputs=...) wraps an async generator of complete snapshots. Unmounting releases owned subscriptions.
Accepted @p.command(invalidates=[read]) writes survive navigation. p.button("Save",command=save,args=(n,)) binds the displayed value.
Commands read ready q() at dispatch (or raise p.QueryUnavailable); use args=(q,) for pending deps and ctx.intent_id for durable DB idempotency. Commands expose .pending/.error/.result.
bot=p.chat("Assistant"); @bot.on_message(capture={"n":n}) decorates sync/async reply(turn,n). Return or yield text, blocks or proposals.
p.chat(store=p.chat_store("chat.palier.sqlite3")) or p.ChatStore: shared if anonymous. No replay. Failed, incomplete or refused text stays out of the next turn.
turn.messages includes turn.text, not turn.files (attachments=True), data, progress or sources. Call turn.status("Reading…"); turn.source("Sales").
Decorate sync report(rows) with @bot.block; use p.data(rows) inside. Yield turn.block(report, rows=turn.snapshot(frame), summary="Sales").
Use materialized Arrow/pandas/Polars (8 MiB per answer). Blocks have local controls only: use captured values, never live dashboard data.
capture freezes date, datetime, Decimal, Selection and tuples (8 KiB); retries keep filters and never rearm actions.
Yield turn.propose("Save", command=save, args=(n,), key="save") (p.ChatProposal) for confirmation. See message.get("actions", ()) in turn.messages.
Optional: from palier import chat_adapters as a. Use a.openai_messages(turn.messages,context=...), a.anthropic_messages or a.gemini_contents.
Yield from a.stream_openai(stream,turn) or a.bridge_agui(a.iter_sse(lines),turn,tools=...,custom=...). Allowlist local handlers only; propose writes, never run them.
palier export html app.py -o app.html --param n=4 --strict freezes mounted panels and first stream frames. SQL may run, commands do not.
"""

EXAMPLES = {
    "quote": """import palier as p

p.page(title="Quote")
n = p.slider("Quantity", 1, 100, 4, key="n")
price = p.number("Price", 25, min=0)
total = p.derived(lambda: n() * price())
p.metric("Total", total, format="EUR")
show = p.toggle("Show details")

@p.view
def details():
    if show():
        p.text(p.derived(lambda: f"{n()} × {price()}"))""",
    "sales": """import palier as p

# Replace with p.data("sales.csv") to load your own CSV file.
sales = p.data({"region": ["A", "A", "B"], "product": ["x", "y", "x"], "sales": [3, 4, 8]})
region = p.select("Region", sales.distinct("region"), key="region")
local = sales.where(region=region)
product = p.select("Product", local.distinct("product"), key="product")
orders = local.where(product=product)
p.metric("Revenue", orders.sum("sales"))
table = p.table(orders)
p.download("Download", data=table.filtered, format="xlsx")""",
    "async": """import asyncio
import palier as p

n = p.number("Units", 1, min=1)
@p.query(inputs={"n":n}, scope="user", ttl="30s")
async def quote(n, ctx):
    await asyncio.sleep(0.01)
    ctx.cancel_token.raise_if_cancelled()
    return n * 25

@p.command
def accept(amount):
    return f"Accepted: {amount}"

p.metric("Offer", quote)
p.button("Accept", command=accept, args=(quote,))
p.text(p.derived(lambda: accept.result() or "Not accepted"))""",
}

TEMPLATE_EXTRAS: dict[str, tuple[tuple[str, str, str], ...]] = {
    "quote": (),
    "sales": (("data", "polars", 'python -m pip install "palier[data]"'),),
    "async": (),
}


def _signature(fn: Callable[..., Any]) -> str:
    signature = inspect.signature(fn)
    params = [
        arg.replace(annotation=inspect.Parameter.empty)
        for name, arg in signature.parameters.items()
        if name != "self"
    ]
    return str(signature.replace(parameters=params, return_annotation=inspect.Signature.empty))


def guide(machine: bool = False) -> str:
    public = {name: getattr(p, name) for name in p.__all__}
    functions: dict[str, Callable[..., Any]] = {
        f"p.{name}": fn for name, fn in public.items() if inspect.isfunction(fn)
    }
    for name in ("duckdb", "postgres", "bigquery", "query"):
        functions[f"p.sql.{name}"] = getattr(p.sql, name)
    for name in (
        "where",
        "select",
        "distinct",
        "count_distinct",
        "median",
        "quantile",
        "with_columns",
        "sort",
        "limit",
        "group_by",
        "count",
        "sum",
        "mean",
        "min",
        "max",
        "aggregate",
        "to_arrow",
        "to_polars",
        "to_pandas",
    ):
        functions[f"d.{name}"] = getattr(Dataset, name)
    functions["sql_dataset.refresh"] = Warehouse.refresh
    for name in ("on_message", "block"):
        functions[f"bot.{name}"] = getattr(p.ChatView, name)
    for name in ("snapshot", "block", "status", "source", "propose"):
        functions[f"turn.{name}"] = getattr(p.ChatTurn, name)
    if machine:
        from . import chat_adapters

        for name in chat_adapters.__all__:
            fn = getattr(chat_adapters, name)
            if inspect.isfunction(fn):
                functions[f"chat_adapters.{name}"] = fn
        return json.dumps(
            {
                "api": "palier", "version": p.__version__,
                "exports": sorted(public),
                "signatures": {name: str(inspect.signature(fn)) for name, fn in functions.items()},
                "rules": _RULES.splitlines(),
                "examples": EXAMPLES,
            },
            ensure_ascii=False,
            indent=2,
        )
    signatures: list[str] = []
    for name, fn in functions.items():
        entry = name + _signature(fn)
        if signatures and len(signatures[-1]) + 4 + len(entry) <= 172:
            signatures[-1] += "    " + entry
        else:
            signatures.append(entry)
    fence = "```"
    return "\n".join(
        [
            f"# Palier {p.__version__} · Python 3.11+",
            _RULES.rstrip(),
            "## Signatures (d = dataset)",
            *signatures,
            *(f"\n## {name}\n{fence}python\n{code}\n{fence}" for name, code in EXAMPLES.items()),
        ]
    )
