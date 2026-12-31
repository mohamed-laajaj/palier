"""Local SSE and AG-UI simulation. No connection or API key."""

import asyncio
import json

import palier as p
import pyarrow as pa
from palier import chat_adapters as adapters

french = p.locale().startswith("fr")

SHIPMENTS = {
    "Lille": [("L01", "North", 8), ("L02", "West", 4), ("L03", "North", 5), ("L04", "East", 3)],
    "Lyon": [("Y01", "South", 7), ("Y02", "East", 5), ("Y03", "South", 2), ("Y04", "West", 1)],
}
TEST = "Tester un outil interdit" if french else "Try a blocked tool"

p.page(title=("Retards de livraison" if french else "Late deliveries"), layout="wide")
with p.grid(12):
    p.title(("Retards de livraison" if french else "Late deliveries"), span=9)
    warehouse = p.select(("Entrepôt" if french else "Warehouse"), list(SHIPMENTS), key="warehouse", span=3)

tracking = p.state(("Aucun" if french else "None"))
with p.metrics():
    p.metric(
        ("Colis en retard" if french else "Late packages"),
        p.derived(lambda: sum(n for _, _, n in SHIPMENTS[warehouse()])),
    )
    p.metric(("Entrepôt suivi" if french else "Tracked warehouse"), tracking)

bot = p.chat(
    ("Assistant logistique" if french else "Shipping assistant"),
    key="assistant",
    height=720,
    suggestions=[("Analyser les retards" if french else "Analyze delays"), TEST],
    placeholder=("Quel secteur faut-il relancer ?" if french else "Which sector needs attention?"),
)


@p.command
def track(site: str):
    if site not in SHIPMENTS:
        raise ValueError(("Entrepôt inconnu." if french else "Unknown warehouse."))
    tracking.set(site)


@bot.block
def report(site: str, shipments: p.ChatSnapshot):
    with p.analysis():
        sectors = p.bar(
            p.data(shipments),
            x="sector",
            y="packages",
            order="value",
            select="sector",
            title=(f"Colis par secteur · {site}" if french else f"Packages by sector · {site}"),
            height=220,
        )
        table = p.table(sectors.filtered, row_key="shipment", height=220)
    p.download(("Exporter les envois" if french else "Export shipments"), data=table.filtered, format="xlsx")


def sse(kind, **fields):
    return "data: " + json.dumps({"type": kind, **fields}, ensure_ascii=False) + "\n\n"


async def local_stream(site, forbidden):
    yield sse(
        "STEP_STARTED",
        stepName=(f"Lecture des expéditions · {site}…" if french else f"Reading shipments · {site}…"),
    )
    await asyncio.sleep(0.55)  # Simulate cancellable latency.
    if forbidden:
        yield sse("TOOL_CALL_START", toolCallId="x", toolCallName="delete")
        return
    yield sse("TEXT_MESSAGE_START", messageId="m")
    yield sse(
        "TEXT_MESSAGE_CONTENT",
        messageId="m",
        delta=(f"**{site}** · Cliquez sur un secteur " if french else f"**{site}** · Select a sector "),
    )
    yield sse(
        "TEXT_MESSAGE_CONTENT",
        messageId="m",
        delta=(
            "pour isoler ses envois avant l’export."
            if french
            else "to isolate its shipments before exporting."
        ),
    )
    yield sse("TEXT_MESSAGE_END", messageId="m")
    for tool in ("analysis", "tracking"):
        yield sse("TOOL_CALL_START", toolCallId=tool, toolCallName=tool)
        yield sse("TOOL_CALL_ARGS", toolCallId=tool, delta='{"site":')
        yield sse("TOOL_CALL_ARGS", toolCallId=tool, delta=json.dumps(site) + "}")
        yield sse("TOOL_CALL_END", toolCallId=tool)
    yield sse("CUSTOM", name="register", value=site)
    yield sse("STEP_FINISHED", stepName=("Analyse terminée" if french else "Analysis complete"))
    yield "data: [DONE]\n\n"


@bot.on_message(capture={"site": warehouse})
async def reply(turn: p.ChatTurn, site: str):
    # The stream proposes a site. Only the application reads rows.
    def analysis(t, args):
        if args != {"site": site}:
            raise ValueError(("Hors périmètre." if french else "Out of scope."))
        rows = [dict(zip(("shipment", "sector", "packages"), row, strict=True)) for row in SHIPMENTS[site]]
        return t.block(
            report,
            site=site,
            shipments=t.snapshot(pa.Table.from_pylist(rows)),
            summary=(
                f"{site} · {len(rows)} envois, {sum((r['packages'] for r in rows))} colis en retard."
                if french
                else f"{site} · {len(rows)} shipments, {sum((r['packages'] for r in rows))} late packages."
            ),
        )

    def propose(t, args):
        if args != {"site": site}:
            raise ValueError(("Hors périmètre." if french else "Out of scope."))
        return t.propose(
            ("Suivre cet entrepôt" if french else "Track this warehouse"),
            command=track,
            args=(site,),
            key="tracking",
            detail={"warehouse": site, "Duration": ("Cette session" if french else "This session")},
        )

    def cite(t, value):
        if value == site:
            t.source(
                ("Registre des expéditions" if french else "Shipping register"),
                detail=(f"{site} · données fictives" if french else f"{site} · sample data"),
            )

    forbidden = turn.text == TEST
    events = adapters.aiter_sse(local_stream(site, forbidden), cancel_token=turn.cancel_token)
    try:
        async for part in adapters.abridge_agui(
            events, turn, tools={"analysis": analysis, "tracking": propose}, custom={"register": cite}
        ):
            yield part
    except ValueError:
        if not forbidden:
            raise
        yield (
            "**Suppression bloquée.** Seuls l’analyse et le suivi sont autorisés. Aucun envoi n’a été modifié."
            if french
            else "**Deletion blocked.** Only analysis and tracking are allowed. No shipments were changed."
        )
