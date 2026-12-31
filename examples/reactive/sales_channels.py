"""Sample sales. Navigate the line and press Enter to select a month."""

from datetime import date

import palier as p

french = p.locale().startswith("fr")

p.page(title=("Ventes par canal" if french else "Sales by channel"), layout="wide")

# January to June, with December for the first comparison.
sales = {
    "Store": [456, 480, 530, 501, 540, 535, 576],
    "Online": [281, 270, 350, 335, 326, 350, 328],
    "Phone": [115, 142, 175, 139, 128, 132, 154],
}
month = (
    ["janvier", "février", "mars", "avril", "mai", "juin"] if french
    else ["January", "February", "March", "April", "May", "June"]
)
totals = [sum(column) for column in zip(*sales.values())]
d = p.data(
    [
        {"month": date(2026, i, 1), "channel": channel, "Sales": values[i]}
        for channel, values in sales.items()
        for i in range(1, 7)
    ]
)

# Metrics, line and rankings share one state.
choice = p.state(p.Selection())
index = p.derived(lambda: choice().keys[0].month if choice() else len(month))
period = p.derived(lambda: month[index() - 1] + " 2026")

with p.grid(12, align="center"):
    p.title(("Ventes par canal" if french else "Sales by channel"), span=9)
    p.badge(("Données simulées" if french else "Sample data"), span=3)
p.markdown(
    p.derived(
        lambda: (
            f"**Bilan de {period()}** · Évolution par rapport au mois précédent"
            if french
            else f"**Summary for {period()}** · Change from the previous month"
        )
    )
)


def variation(values):
    i = index()
    return f"{values[i] / values[i - 1] - 1:+.1%}".replace(".", "," if french else ".").replace(
        "%", " %" if french else "%"
    )


def by_channel(channel, values):
    p.metric(channel, p.derived(lambda: values[index()]), delta=p.derived(lambda: variation(values)))


with p.grid(4):
    p.metric(
        ("Total des ventes" if french else "Total sales"),
        p.derived(lambda: f"{totals[index()]:,}".replace(",", " " if french else ",")),
        delta=p.derived(lambda: variation(totals)),
        sparkline=p.derived(lambda: totals[: index() + 1]),
    )
    for channel, values in sales.items():
        by_channel(channel, values)

with p.grid(2, min_width=420):
    p.line(
        d,
        x="month",
        y="Sales",
        color="channel",
        select="month",
        bind=choice,
        title=("Évolution au premier semestre" if french else "First-half trend"),
        height=234,
        zero=True,
    )
    ranking = d.where(month=p.derived(lambda: date(2026, index(), 1)))
    p.bar(
        ranking,
        x="channel",
        y="Sales",
        order="value",
        horizontal=True,
        title=p.derived(lambda: ("Ventes en " if french else "Sales in ") + period()),
        height=234,
    )

p.callout(
    (
        "Choisissez un mois sur la courbe pour comparer les canaux. Sans filtre, le bilan porte sur juin."
        if french
        else "Select a month on the line to compare channels. The summary shows June by default."
    )
)
