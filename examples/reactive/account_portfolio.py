"""Three pages, shared filters and 500,000 sample invoices."""

import palier as p
from sample_invoices import MONTHS, demo_file

french = p.locale().startswith("fr")

p.page(title=("Portefeuille clients" if french else "Account portfolio"), layout="wide")
source = p.data(demo_file())
combined = "June to September 2026"

with p.grid(12):
    with p.grid(1, gap="none", span=6):
        p.title(("Portefeuille clients" if french else "Account portfolio"))
        p.markdown(
            ("Facturation · 500 000 factures simulées" if french else "Billing · 500,000 sample invoices")
        )
    month = p.select(("Période" if french else "Period"), [combined, *MONTHS], key="month", span=3)
    segments = p.select("Segment", source.distinct("segment"), multiple=True, key="segment", span=3)

# Keep the three choices across page unmounts.
region = p.state(p.Selection())
day = p.state(p.Selection())
measure = p.state("revenue")
period = source.where(month=p.derived(lambda: p.ALL if month() == combined else month()), segment=segments)
sector = period.where(region=region)
detail = sector.where(invoice_date=day)
volume = detail.count()


def integer(n):
    return f"{n:,}".replace(",", " " if french else ",")


@p.derived
def scope():
    zone = region().keys[0] if region() else ("Toutes les régions" if french else "All regions")
    date = (
        day().keys[0].strftime("%d/%m/%Y" if french else "%m/%d/%Y")
        if day()
        else ("Toute la période" if french else "All months")
    )
    return f"**{zone}** · {date}"


@p.command
def all_regions():
    region.set(p.Selection())


@p.command
def all_days():
    day.set(p.Selection())


def filters():
    @p.view
    def active():
        if not region() and not day():
            p.markdown(scope)
            return
        with p.grid(2):
            if region():
                p.button(
                    (f"Région : {region().keys[0]}  ×" if french else f"Region: {region().keys[0]}  ×"),
                    command=all_regions,
                )
            if day():
                p.button(f"Jour : {day().keys[0]:%d/%m/%Y}  ×" if french else f"Day: {day().keys[0]:%m/%d/%Y}  ×", command=all_days)


def indicators(data, *, interactive=False):
    choice = measure if interactive else None
    with p.grid(4):
        for key, title, total in [
            ("revenue", ("Chiffre d’affaires" if french else "Revenue"), data.sum("revenue")),
            ("customers", ("Clients facturés" if french else "Billed customers"), data.count()),
            ("units", ("Unités vendues" if french else "Units sold"), data.sum("units")),
            ("returns", ("Unités retournées" if french else "Units returned"), data.sum("returns")),
        ]:

            def show(total=total, key=key):
                return integer(total()) + (" €" if key == "revenue" else "")

            p.metric(title, p.derived(show), bind=choice, key=key)


def overview():
    indicators(sector, interactive=True)
    titles = {
        "revenue": ("Chiffre d’affaires par jour (€)" if french else "Daily revenue (€)"),
        "customers": ("Clients facturés par jour" if french else "Customers billed per day"),
        "units": ("Unités vendues par jour" if french else "Units sold per day"),
        "returns": ("Unités retournées par jour" if french else "Units returned per day"),
    }
    daily = sector.group_by("invoice_date").summarize(
        {
            "revenue": p.sum("revenue"),
            "customers": p.count(),
            "units": p.sum("units"),
            "returns": p.sum("returns"),
        }
    )

    @p.derived
    def series():
        return daily.to_polars().select("invoice_date", value=measure())

    with p.grid(12):
        p.line(
            p.data(series),
            x="invoice_date",
            y="value",
            cadence="day",
            title=p.derived(lambda: titles[measure()]),
            select="invoice_date",
            bind=day,
            key="day",
            span=8,
            height=236,
        )
        p.bar(
            period,
            x="region",
            y="revenue",
            title=("CA par région (€)" if french else "Revenue by region (€)"),
            horizontal=True,
            order="value",
            select="region",
            bind=region,
            key="region",
            span=4,
            height=236,
        )

    with p.grid(12):
        p.markdown(scope, span=8)

        @p.derived
        def link():
            n = volume()
            if not n:
                return "Aucune facture · Voir le détail" if french else "No invoices · View details"
            return (
                ("Voir la facture" if french else "View invoice")
                if n == 1
                else (f"Voir les {integer(n)} factures" if french else f"View {integer(n)} invoices")
            )

        p.page_link("Invoices", label=link, span=4)
    p.markdown(
        (
            "Le jour filtre le détail et les segments. Les indicateurs restent ceux de la période."
            if french
            else "Day filters the details and segments. Metrics still cover the whole period."
        )
    )


def invoice_rows():
    filters()
    indicators(detail)
    units = detail.select("customer_id", "invoice_date", "segment", "region", "revenue", "units", "returns")
    table = p.table(units, row_key="customer_id", key="invoice_rows", height=440)
    with p.grid(12):
        p.markdown(
            p.derived(
                lambda: (
                    f"**Sélection : {len(table.selection())}** · L’export reprend la recherche et le tri."
                    if french
                    else f"**Selection: {len(table.selection())}** · Exports follow the search and sort order."
                )
            ),
            span=9,
        )
        p.download(("Exporter en XLSX" if french else "Export XLSX"), data=table.filtered, span=3)


def by_segment():
    filters()
    p.title(("Répartition par segment" if french else "Breakdown by segment"), level=2)
    with p.grid(2):
        p.bar(
            detail,
            x="segment",
            y="revenue",
            title=("Chiffre d’affaires (€)" if french else "Revenue (€)"),
            height=180,
        )
        p.bar(
            detail,
            x="segment",
            y="returns",
            title=("Unités retournées" if french else "Units returned"),
            height=180,
        )
    summary = detail.group_by("segment").summarize(
        {
            "customers": p.count(),
            "revenue": p.sum("revenue"),
            "units": p.sum("units"),
            "returns": p.sum("returns"),
        }
    )
    p.table(summary.sort("segment"), searchable=False)
    p.page_link("Invoices", label=("Voir les factures du périmètre" if french else "View matching invoices"))


p.navigation(
    {"Overview": overview, "Invoices": invoice_rows, "Segments": by_segment},
    labels={"Overview": "Synthèse", "Invoices": "Factures"} if french else None,
)
