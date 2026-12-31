"""Palier · 500,000 sample invoices, no external connection."""

import palier as p
from sample_invoices import MONTHS, demo_file

french = p.locale().startswith("fr")

p.page(title=("Tableau de facturation" if french else "Billing dashboard"), layout="wide")
invoice_rows = p.data(demo_file())
period = "June to September 2026"

with p.grid(12):
    with p.grid(1, gap="none", span=6):
        p.title(("Tableau de facturation" if french else "Billing dashboard"))
        p.markdown(
            (
                "Juin – septembre 2026 · 500 000 factures simulées"
                if french
                else "June–September 2026 · 500,000 sample invoices"
            )
        )
    month = p.select(("Période" if french else "Period"), [*MONTHS, period], key="month", span=3)
    segments = p.select("Segment", invoice_rows.distinct("segment"), multiple=True, key="segment", span=3)

condition = p.derived(lambda: p.ALL if month() == period else month())
base = invoice_rows.where(month=condition, segment=segments).select(
    "customer_id", "invoice_date", "segment", "region", "revenue", "units", "returns"
)


def integer(size):
    return f"{size:,}".replace(",", " " if french else ",")


# All metrics share a scope. Only the line changes measure.
measure = p.state("revenue")
titles = {
    "revenue": ("Chiffre d’affaires par jour (€)" if french else "Daily revenue (€)"),
    "customer_count": ("Clients facturés par jour" if french else "Customers billed per day"),
    "units": ("Unités vendues par jour" if french else "Units sold per day"),
    "returns": ("Unités retournées par jour" if french else "Units returned per day"),
}


@p.view
def indicators():
    with p.grid(4):
        p.metric(
            ("Chiffre d’affaires" if french else "Revenue"),
            p.derived(lambda: integer(revenue()) + " €"),
            bind=measure,
            key="revenue",
        )
        p.metric(
            ("Clients facturés" if french else "Billed customers"),
            p.derived(lambda: integer(customers())),
            bind=measure,
            key="customer_count",
        )
        p.metric(
            ("Unités vendues" if french else "Units sold"),
            p.derived(lambda: integer(units())),
            bind=measure,
            key="units",
        )
        p.metric(
            ("Unités retournées" if french else "Units returned"),
            p.derived(lambda: integer(returns())),
            bind=measure,
            key="returns",
        )


@p.derived
def series():
    # Switching measures reuses the daily aggregates.
    return daily.to_polars().select("invoice_date", value=measure())


with p.grid(12):
    days = p.line(
        p.data(series),
        x="invoice_date",
        y="value",
        title=p.derived(lambda: titles[measure()]),
        cadence="day",
        select="invoice_date",
        key="day",
        span=8,
        height=208,
    )
    regions = p.bar(
        base,
        x="region",
        y="revenue",
        select="region",
        order="value",
        title=("CA par région (€)" if french else "Revenue by region (€)"),
        horizontal=True,
        key="region",
        span=4,
        height=208,
    )
    dataset_view = base.where(region=regions.selection)
    revenue = dataset_view.sum("revenue")
    customers = dataset_view.count()
    units = dataset_view.sum("units")
    returns = dataset_view.sum("returns")

daily = dataset_view.group_by("invoice_date").summarize(
    {
        "revenue": p.sum("revenue"),
        "customer_count": p.count(),
        "units": p.sum("units"),
        "returns": p.sum("returns"),
    }
)


@p.derived
def verdict():
    parts = regions.data()
    total = parts["revenue"].sum()
    if regions.selection() and not customers():
        return (
            f"**{regions.selection().keys[0]}** : aucune facture sur cette période."
            if french
            else f"**{regions.selection().keys[0]}**: no invoices in this period."
        )
    if not total:
        return "Aucune facture sur ce périmètre." if french else "No invoices match these filters."
    if regions.selection():
        region, amount = regions.selection().keys[0], revenue()
    else:
        region, amount = parts.row(0)
    share = f"{amount / total:.1%}".replace(".", "," if french else ".").replace("%", " %" if french else "%")
    if regions.selection():
        return (
            f"**{region}** : {share} du CA de la période."
            if french
            else f"**{region}** : {share} of period revenue."
        )
    return (
        f"**{region}** en tête avec {share} du CA de la période."
        if french
        else f"**{region}** leads with {share} of period revenue."
    )


p.markdown(verdict)
p.title(
    p.derived(
        lambda: (
            ("Factures clients" if french else "Customer invoices")
            + (
                days.selection().keys[0].strftime(" · %d/%m/%Y" if french else " · %m/%d/%Y")
                if days.selection()
                else ""
            )
        )
    ),
    level=2,
)
# Project the same published source, including when all filters are cleared.
detail = base.where(region=regions.selection, invoice_date=days.selection)
table = p.table(detail, row_key="customer_id", key="customers", height=400)
with p.grid(12):
    p.markdown(
        p.derived(
            lambda: (
                f"**Sélection : {len(table.selection())}** · L’export reprend la recherche et le tri du tableau."
                if french
                else f"**Selection: {len(table.selection())}** · Exports follow the current search and sort order."
            )
        ),
        span=9,
    )
    p.download(("Exporter en XLSX" if french else "Export XLSX"), data=table.filtered, span=3)

p.markdown(
    (
        "Une facture par client. Les retours comptent les unités retournées, pas les clients perdus."
        if french
        else "One invoice per customer. Returns count units, not lost customers."
    )
)
