"""Local sample sales by scope, using the duckdb extra."""

from datetime import date
from decimal import Decimal

import palier as p

french = p.locale().startswith("fr")

p.page(title=("Ventes régionales" if french else "Regional sales"))
p.title(("Ventes régionales" if french else "Regional sales"))
p.markdown(
    (
        "Choisissez une période et cliquez sur une région pour préciser la question."
        if french
        else "Choose a period and select a region to narrow the question."
    )
)

sales = p.sql.query(
    p.sql.duckdb(database=":memory:"),
    """
    SELECT * FROM (VALUES
        (DATE '2026-01-03', 'North', 1200.10),
        (DATE '2026-01-09', 'South',   860.05),
        (DATE '2026-01-16', 'North',  300.20),
        (DATE '2026-01-24', 'South',   420.00)
    ) AS sales(day, region, revenue)
    """,
)
period = p.date(("Période" if french else "Period"), (date(2026, 1, 1), date(2026, 1, 31)), key="period")
base = sales.where(day=p.between(period))
regions = p.bar(base, x="region", y="revenue", select="region", key="regions", format="EUR")
revenue = base.where(region=regions.selection).sum("revenue")
p.metric(("Chiffre d’affaires" if french else "Revenue"), revenue, format="EUR")
bot = p.chat(
    ("Ventes" if french else "Sales"),
    key="assistant",
    suggestions=[("Quel est le chiffre d’affaires ?" if french else "What is the revenue?")],
)


@bot.on_message(capture={"region": regions.selection, "period": period, "revenue": revenue})
def reply(turn: p.ChatTurn, region: p.Selection[str], period: tuple[date, date], revenue: Decimal | None):
    start, end = period
    zone = region.keys[0] if region else ("Toutes les régions" if french else "All regions")
    amount = ("Aucune vente" if french else "No sales") if revenue is None else f"{revenue:,.2f} €"
    if french:
        amount = amount.replace(",", " ").replace(".", ",")
        return f"**{zone}** du {start:%d/%m/%Y} au {end:%d/%m/%Y} : **{amount}**."
    return f"**{zone}** from {start:%m/%d/%Y} to {end:%m/%d/%Y}: **{amount}**."
