"""Eight native charts, no external visualization package."""

from datetime import date
from random import Random

import palier as p

french = p.locale().startswith("fr")

p.page(title=("Graphiques" if french else "Charts"), layout="wide")

# Monthly amounts in thousands of euros. The bridge, targets and products reconcile.
revenue = [982, 1018, 1045, 1024, 1086, 1128, 1094, 1065, 1132, 1167, 1174, 1231]
base = [927, 956, 970, 997, 1012, 1023, 1043, 1019, 1062, 1084, 1097, 1120]
products = [
    ("Desks", 438, 420),
    ("Office chairs", 322, 330),
    ("Lamps", 276, 260),
    ("Installation", 195, 190),
]
movements = [("Sales", 86), ("Accessories", 35), ("Refunds", -46), ("Credits", -18)]
budget = sum(obj for _, _, obj in products)
monthly = [
    {"month": date(2026, m, 1), "Year": year, "revenue": amount * 1000}
    for year, series in [("2026", revenue), ("2025", base)]
    for m, amount in enumerate(series, 1)
]
targets = [{"product": product, "revenue": v * 1000, "target": obj * 1000} for product, v, obj in products]
bridge = [{"Reason": reason, "change": v * 1000} for reason, v in movements]

with p.grid(1, gap="none"):
    p.title(("Graphiques" if french else "Charts"))
    p.markdown(
        (
            "Facturation · Décembre 2026 · Données simulées"
            if french
            else "Billing · December 2026 · Sample data"
        )
    )

overview, mix, distribution, bounds = p.tabs(
    ["Synthèse", "Canaux", "Factures", "Limites"] if french else ["Overview", "Channels", "Invoices", "Limits"], key="tab"
)

with overview:
    with p.metrics():
        p.metric(
            ("Chiffre d’affaires" if french else "Revenue"),
            revenue[-1] * 1000,
            format="EUR",
            delta=("+4,9 % sur un mois" if french else "+4.9% month over month"),
        )
        p.metric(
            ("Écart au budget" if french else "Budget variance"),
            (revenue[-1] - budget) * 1000,
            format="EUR",
            delta="+2,6 %" if french else "+2.6%",
        )
        p.metric(("Croissance annuelle" if french else "Annual growth"), "+9,9 %" if french else "+9.9%", delta="+111 000 €" if french else "+111,000 €")
        p.metric(
            ("Produits à la cible" if french else "Products on target"),
            ("3 sur 4" if french else "3 of 4"),
            delta=("Chaises de bureau : −8\u202f000 €" if french else "Office chairs: −€8,000"),
            delta_color="off",
        )
    with p.analysis():
        p.line(
            monthly,
            x="month",
            y="revenue",
            color="Year",
            reference="2025",
            format="EUR",
            title=("Chiffre d’affaires mensuel" if french else "Monthly revenue"),
            y_ref=budget * 1000,
            label=("Budget déc." if french else "December budget"),
            height=246,
            key="revenue",
        )
        p.bullet(
            targets,
            x="product",
            y="revenue",
            target="target",
            format="EUR",
            title=("Décembre par produit" if french else "December by product"),
            height=286,
            key="products",
        )

    p.markdown(
        (
            "**Le chiffre d’affaires progresse de 57\u202f000 € en décembre.** Les ventes et les accessoires apportent 121\u202f000 €. Les retours et les avoirs en absorbent 64\u202f000 €."
            if french
            else "**December revenue grew by €57,000.** Sales and accessories added €121,000. Returns and credits offset €64,000."
        )
    )
    with p.analysis():
        p.waterfall(
            bridge,
            x="Reason",
            y="change",
            start=revenue[-2] * 1000,
            start_label="Nov.",
            end_label=("Déc." if french else "Dec"),
            format="EUR",
            title=("De novembre à décembre" if french else "November to December"),
            height=242,
            key="bridge",
        )
        differences = [[-8, -3, 7, 18], [-12, 0, -4, -8], [-7, 3, 9, 16], [2, -2, 4, 5]]
        matrix = [
            {"month": month, "product": product, "change": v * 1000}
            for (product, _, _), entry in zip(products, differences)
            for month, v in zip(["Sep", "Oct.", "Nov.", "Dec"], entry)
        ]
        p.heatmap(
            matrix,
            x="month",
            y="product",
            value="change",
            format="EUR",
            title=("Écart au budget par produit" if french else "Budget variance by product"),
            height=242,
            key="differences",
        )
    p.markdown(
        (
            "**Lecture** · Cliquez sur un nom de série pour la masquer. Maj + clic l’isole. Le bouton de téléchargement conserve le titre, la charte et les séries visibles."
            if french
            else "**Reading** · Click a series to hide it. Shift-click to isolate it. Downloads preserve the title, theme and visible series."
        )
    )

with mix:
    channels = ("Store", "Web", "Phone")
    sales = []
    for m, amount in enumerate(revenue, 1):
        branch = round(amount * (0.54 - 0.011 * m))
        web = round(amount * (0.24 + 0.014 * m))
        for channel, value in zip(channels, (branch, web, amount - branch - web)):
            sales.append(
                {
                    "month": date(2026, m, 1),
                    "quarter": (f"T{1 + (m - 1) // 3}" if french else f"Q{1 + (m - 1) // 3}"),
                    "channel": channel,
                    "Billing": value * 1000,
                }
            )
    d = p.data(sales)
    p.markdown(
        (
            "**Quel canal gagne du terrain ?** Les quatre vues portent sur le même exercice. Sélectionnez un trimestre pour lire sa contribution dans le tableau."
            if french
            else "**Which channel is growing?** All four views cover the same year. Select a quarter to see its contribution in the table."
        )
    )
    quarter = p.state(p.Selection())
    with p.analysis():
        sort_key = p.bar(
            d,
            x="quarter",
            y="Billing",
            color="channel",
            select="quarter",
            bind=quarter,
            order="value",
            format="EUR",
            horizontal=True,
            title=("Trimestres classés par total" if french else "Quarters ranked by total"),
            key="stacked",
        )
        p.bar(
            d,
            x="quarter",
            y="Billing",
            color="channel",
            select="quarter",
            bind=quarter,
            format="EUR",
            stacked=False,
            title=("Canaux côte à côte" if french else "Channels side by side"),
            key="group",
        )
    with p.analysis():
        p.area(
            d,
            x="month",
            y="Billing",
            color="channel",
            format="EUR",
            title=("Montants empilés par canal" if french else "Stacked amounts by channel"),
            key="area",
        )
        p.area(
            d,
            x="month",
            y="Billing",
            color="channel",
            stacked="percent",
            format="EUR",
            title=("Part de chaque canal" if french else "Share by channel"),
            key="parts",
        )
    p.table(sort_key.filtered.group_by("quarter", "channel").agg(Billing="sum").sort("quarter"), height=260)

with distribution:
    rng = Random(26)
    invoice_rows = []
    for i in range(120):
        units = rng.randint(2, 32)
        invoice_rows.append(
            {
                "invoice": f"F-{i + 1:03}",
                "segment": "Wholesale" if units > 14 else "Retail",
                "units": units,
                "Age": rng.randint(1, 60),
                "amount": round(units * rng.uniform(16, 29) + rng.randint(12, 65)),
            }
        )
    documents = p.data(invoice_rows)
    p.markdown(
        (
            "**120 factures simulées.** Sélectionnez une tranche pour examiner ses factures à droite, puis une bulle pour retrouver la pièce. La taille représente le nombre d’unités."
            if french
            else "**120 sample invoices.** Select a band to inspect its invoices on the right, then a bubble to find the invoice. Size represents units sold."
        )
    )
    with p.analysis():
        band = p.histogram(
            documents,
            x="amount",
            bins=10,
            format="EUR",
            select="amount",
            title=("Répartition des montants" if french else "Amount distribution"),
            key="bands",
        )
        document = p.scatter(
            band.filtered,
            x="Age",
            y="amount",
            color="segment",
            size="units",
            select="invoice",
            format="EUR",
            title=("Montant et ancienneté en mois" if french else "Amount and age in months"),
            key="bubbles",
        )
    p.table(document.filtered, height=270, key="invoice_rows")

with bounds:
    p.markdown(
        (
            "**Quand les données résistent.** Six séries se rejoignent en haut du cadre. Le 4 et le 5 janvier, la mesure manque : la courbe reste interrompue."
            if french
            else "**Difficult data.** Six series converge near the top. Missing values on January 4 and 5 leave a gap in the line."
        )
    )
    with p.analysis():
        close_values = [
            {
                "day": x,
                "Index": 100 - (6 - x) * (i + 1) + i * 0.02,
                "product": products[i % 4][0] if i < 4 else ["Lamp", "Consulting"][i - 4],
            }
            for i in range(6)
            for x in range(1, 7)
        ]
        p.line(
            close_values,
            x="day",
            y="Index",
            color="product",
            title=("Six arrivées très proches" if french else "Six close finishes"),
            points=True,
            key="close_values",
        )
        week = [
            {"invoice_date": date(2026, 1, j), "Rate": t}
            for j, t in [(1, 0.034), (2, 0.029), (3, 0.031), (6, 0.039), (7, 0.036)]
        ]
        p.line(
            week,
            x="invoice_date",
            y="Rate",
            title=("Départs · deux jours absents" if french else "Refunds · two missing days"),
            points=True,
            format="0.1%",
            cadence="day",
            y_ref=0.035,
            label=("Seuil" if french else "Threshold"),
            key="gap",
        )
    with p.analysis():
        p.waterfall(
            [{"Cause": k, "Impact": v} for k, v in [("Returns", -28), ("Sales", 6), ("Credits", 15)]],
            x="Cause",
            y="Impact",
            start=12,
            title=("Un solde qui passe sous zéro" if french else "Balance crossing zero"),
            unit="k€",
        )
        cells = [
            {"day": j, "channel": c, "Tickets": v}
            for c, entry in zip(channels, [[2, 7, 8, 6, 1], [4, 0, 3, 0, 2], [1, 2, None, 2, 6]])
            for j, v in zip(["Mon", "Tue", "Wed", "Thu", "Fri"], entry)
        ]
        p.heatmap(
            cells,
            x="day",
            y="channel",
            value="Tickets",
            title=("Tickets · zéro ou absence de mesure" if french else "Tickets · zero vs. missing"),
        )
    with p.analysis():
        p.bar(
            [{"Cause": k, "change": v} for k, v in movements],
            x="Cause",
            y="change",
            title=("Écarts signés" if french else "Signed changes"),
            unit="k€",
            y_ref=0,
            label=("Équilibre" if french else "Balance"),
        )
        p.area(
            sales,
            x="month",
            y="Billing",
            color="channel",
            stacked=False,
            title=("Montants non empilés" if french else "Unstacked amounts"),
            format="EUR",
        )
