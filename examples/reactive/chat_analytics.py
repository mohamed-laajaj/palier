"""Sample sales. No model, secret, file or external service."""

import palier as p
import pyarrow as pa

french = p.locale().startswith("fr")

ORDERS = (
    ("March", "M01", "North", "Acacia", 3200),
    ("March", "M02", "West", "Maple", 2100),
    ("March", "M03", "South", "Elm", 1600),
    ("March", "M04", "North", "Linden", 2400),
    ("March", "M05", "East", "Oak", 1800),
    ("March", "M06", "West", "Beech", 1300),
    ("February", "F01", "South", "Elm", 3500),
    ("February", "F02", "East", "Oak", 1900),
    ("February", "F03", "West", "Maple", 1500),
    ("February", "F04", "North", "Acacia", 2300),
)


def register(month=None):
    columns = ("month", "ID", "region", "customer", "revenue")
    return pa.Table.from_pylist(
        [dict(zip(columns, entry, strict=True)) for entry in ORDERS if month is None or entry[0] == month]
    )


p.page(title=("Ventes régionales" if french else "Regional sales"), layout="wide")
with p.grid(12):
    p.title(("Ventes régionales" if french else "Regional sales"), span=9)
    period = p.select(("Mois" if french else "Month"), ["March", "February"], key="month", span=3)

sales = p.data(register()).where(month=period)
with p.metrics():
    p.metric(("Chiffre d’affaires" if french else "Revenue"), sales.sum("revenue"), format="EUR")
    p.metric(("Commandes du mois" if french else "Monthly orders"), sales.count())
    p.metric(("Panier moyen" if french else "Average order"), sales.mean("revenue"), format="EUR")

bot = p.chat(
    ("Analyse des ventes" if french else "Sales analysis"),
    key="assistant",
    height=720,
    suggestions=[
        ("Quelle région arrive en tête ?" if french else "Which region leads?"),
        ("Comparer les régions" if french else "Compare regions"),
    ],
)


@bot.block
def summary(orders: p.ChatSnapshot, month: str) -> None:
    dataset = p.data(orders)
    with p.analysis():
        regions = p.bar(
            dataset,
            x="region",
            y="revenue",
            select="region",
            order="value",
            format="EUR",
            title=(f"CA par région · {month}" if french else f"Revenue by region · {month}"),
            height=232,
            key="regions",
        )
        detail = regions.filtered
        order_table = p.table(
            detail.select("ID", "region", "customer", "revenue"), row_key="ID", height=232, key="orders"
        )
    with p.grid(12):
        with p.metrics(span=8):
            p.metric(("CA retenu" if french else "Selected revenue"), detail.sum("revenue"), format="EUR")
            p.metric(("Commandes retenues" if french else "Selected orders"), detail.count())
        p.download(
            ("Exporter les lignes" if french else "Export rows"),
            data=order_table.filtered,
            format="xlsx",
            span=4,
        )


@bot.on_message(capture={"month": period})
def reply(turn: p.ChatTurn, month: str):
    turn.status((f"Comparaison des régions · {month}…" if french else f"Regional comparison · {month}…"))
    if turn.cancel_token.wait(0.45):  # Simulate a cancellable local read.
        return
    orders = register(month)
    totals: dict[str, int] = {}
    for entry in orders.to_pylist():
        region = entry["region"]
        totals[region] = totals.get(region, 0) + entry["revenue"]
    first = max(totals, key=totals.__getitem__)
    amount = f"{totals[first]:,}".replace(",", " " if french else ",")
    overview_text = (
        f"{month} · {first} en tête avec {amount} € sur {len(orders)} commandes au total."
        if french
        else f"{month} · {first} leads with {amount} € across {len(orders)} orders in total."
    )
    yield (
        f"**{first}** arrive en tête en {month} avec **{amount} €**. Cliquez sur une barre pour isoler ses commandes."
        if french
        else f"**{first}** leads in {month} with **{amount} €**. Select a bar to isolate its orders."
    )
    yield turn.block(summary, orders=turn.snapshot(orders), month=month, summary=overview_text)
    turn.source(
        ("Registre des commandes" if french else "Order register"),
        detail=(
            f"{month} 2026 · {len(orders)} ventes fictives"
            if french
            else f"{month} 2026 · {len(orders)} sample sales"
        ),
    )
